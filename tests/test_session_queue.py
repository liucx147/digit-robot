import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
import time

import pytest
from fastapi.testclient import TestClient
from digit_robot.server import create_app
from digit_robot.voice import VoicePipeline
from digit_robot.sentence_pipeline import SentencePipeline
from test_voice_api import ModelFixture

class Models(ModelFixture):
    def __init__(self):
        self.inputs = []
    def generate(self, messages, output_dir, cancel):
        self.inputs.append(messages)
        time.sleep(.01)
        return super().generate(messages, output_dir, cancel)
    def stream_reply(self, messages, cancel):
        self.inputs.append(messages)
        time.sleep(.01)
        yield '{"type":"meta","user_emotion":"neutral","expression_intent":{"style":"calm","intensity":0.5}}\n'
        yield '{"type":"sentence","text":"这轮请求正常完成。"}\n'

@pytest.mark.parametrize('version', ['v1','v2'])
def test_sessions_interleave_and_one_session_completes_100_turns(tmp_path: Path, version):
    models = Models()
    pipeline = SentencePipeline(models,tmp_path) if version=='v2' else VoicePipeline(models,tmp_path)
    with TestClient(create_app(pipeline)) as client:
        sessions=[client.post('/v1/sessions').json()['session_id'] for _ in range(3)]
        def send(index):
            sid=sessions[index]
            response=client.post(f'/{version}/sessions/{sid}/text',json={'text':f'ONLY_SESSION_{index}','session_epoch':0})
            assert response.status_code==200
            result=json.loads(response.text.splitlines()[-1]) if version=='v2' else response.json()
            assert result.get('type')=='done' if version=='v2' else result['status']=='ok'
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(send,[0,1,2]*10))
        for _ in range(90): send(0)
        assert sum(m[-1]['content']=='ONLY_SESSION_0' for m in models.inputs)==100
        for messages in models.inputs:
            own=messages[-1]['content']
            assert all(m['content']==own for m in messages if m['role']=='user')
        assert all(len(s.history)<=24 for s in pipeline.sessions.values())

def test_queued_turn_is_cancelled_and_does_not_block_another_session(tmp_path: Path):
    models=Models(); pipeline=SentencePipeline(models,tmp_path)
    a,b,c=[pipeline.create_session()['session_id'] for _ in range(3)]
    owner=pipeline.stream_turn(a,0,text='a'); assert next(owner)['type']=='start'
    waiter=pipeline.stream_turn(b,0,text='b'); assert next(waiter)['type']=='queued'
    pipeline.invalidate(b,reset=False)
    assert list(waiter)[-1]['code']=='turn_cancelled'
    owner.close()
    assert list(pipeline.stream_turn(c,0,text='c'))[-1]['type']=='done'

def test_closed_waiter_and_queue_limits_do_not_leave_tickets(tmp_path: Path):
    import gc
    pipeline=SentencePipeline(Models(),tmp_path)
    a,b,c=[pipeline.create_session()['session_id'] for _ in range(3)]
    owner=pipeline.stream_turn(a,0,text='a');next(owner)
    pipeline.queue_limit=1
    waiter=pipeline.stream_turn(b,0,text='b');assert next(waiter)['position']==1
    assert list(pipeline.stream_turn(c,0,text='c'))[-1]['code']=='queue_full'
    enabled=gc.isenabled();gc.disable()
    try:
        waiter.close()
        third=pipeline.stream_turn(c,0,text='c');assert next(third)['position']==1
        pipeline.queue_timeout=.01;time.sleep(.02)
        assert list(third)[-1]['code']=='queue_timeout'
    finally:
        owner.close()
        if enabled:gc.enable()
    assert list(pipeline.stream_turn(c,0,text='c'))[-1]['type']=='done'

def test_profile_preferences_and_long_history_remain_isolated(tmp_path: Path):
    models=Models();pipeline=SentencePipeline(models,tmp_path)
    sessions=[]
    for name in ['PRIVATE_A','PRIVATE_B']:
        profile=pipeline.profiles.create({'display_name':name})
        pipeline.profiles.update(profile['profile_id'],{'preferred_name':name},preferences=True)
        sessions.append(pipeline.create_session(profile['profile_id'])['session_id'])
    for index in range(10):
        own=index%2
        assert list(pipeline.stream_turn(sessions[own],0,text=('AB'[own]*1900)))[-1]['type']=='done'
        system=models.inputs[-1][0]['content']
        assert ['PRIVATE_A','PRIVATE_B'][own] in system
        assert ['PRIVATE_A','PRIVATE_B'][1-own] not in system
    assert all(sum(len(m['content']) for m in s.history)<=8000 for s in pipeline.sessions.values())

def test_v1_queue_cannot_starve_stop_control_threads(tmp_path: Path):
    import anyio.to_thread
    import httpx
    from test_sentence_api import serve
    entered, release = Event(), Event()
    class Slow(Models):
        def generate(self, messages, output_dir, cancel):
            entered.set()
            while not cancel.is_set() and not release.wait(.01):
                pass
            return super().generate(messages, output_dir, cancel)
    pipeline=VoicePipeline(Slow(),tmp_path)
    app=create_app(pipeline)
    async def small_control_pool():
        anyio.to_thread.current_default_thread_limiter().total_tokens=2
    app.add_event_handler('startup',small_control_pool)
    with serve(app) as base, httpx.Client(base_url=base,timeout=5) as client, ThreadPoolExecutor(max_workers=2) as pool:
        a,b=[client.post('/v1/sessions').json()['session_id'] for _ in range(2)]
        first=pool.submit(client.post,f'/v1/sessions/{a}/text',json={'text':'a','session_epoch':0})
        assert entered.wait(2)
        second=pool.submit(client.post,f'/v1/sessions/{b}/text',json={'text':'b','session_epoch':0})
        time.sleep(.2)
        responded=False
        try:
            result=client.post(f'/v1/sessions/{a}/stop',timeout=.7)
            responded=result.status_code==200 and result.json()['session_epoch']==1
        except httpx.ReadTimeout:
            pass
        finally:
            release.set()
            first.result(timeout=3); second.result(timeout=3)
        assert responded, 'queued inference exhausted the Stop control thread pool'

def test_v1_waiters_cannot_starve_v2_iteration_and_gpu_release(tmp_path: Path):
    import asyncio
    import httpx
    from test_sentence_api import serve, StreamingFixture
    models=StreamingFixture();pipeline=SentencePipeline(models,tmp_path)
    app=create_app(pipeline)
    async def small_stream_pool():
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=2))
    app.add_event_handler('startup',small_stream_pool)
    with serve(app) as base, httpx.Client(base_url=base,timeout=5) as client, ThreadPoolExecutor(max_workers=2) as pool:
        a,b,c=[client.post('/v1/sessions').json()['session_id'] for _ in range(3)]
        with client.stream('POST',f'/v2/sessions/{a}/text',json={'text':'a','session_epoch':0},timeout=.7) as response:
            events=response.iter_lines()
            for line in events:
                if json.loads(line)['type']=='audio_ready':break
            waiting=[pool.submit(client.post,f'/v1/sessions/{sid}/text',json={'text':'b','session_epoch':0}) for sid in [b,c]]
            time.sleep(.2)
            client.post(f'/v1/sessions/{a}/stop')
            ended=False
            try:
                list(events);ended=True
            except httpx.ReadTimeout:
                pass
            finally:
                for sid in [b,c]:client.post(f'/v1/sessions/{sid}/stop')
                models.release.set()
                for future in waiting:future.result(timeout=3)
            assert ended, 'v1 waiters blocked the v2 iterator needed to release GPU'

def test_disconnected_limiter_waiter_returns_http_capacity(tmp_path: Path,monkeypatch):
    import socket
    import httpx
    from anyio import CapacityLimiter
    import digit_robot.server as server
    from test_sentence_api import serve
    monkeypatch.setattr(server,'CapacityLimiter',lambda _:CapacityLimiter(1))
    entered, release=Event(), Event()
    class Slow(Models):
        def generate(self,messages,output_dir,cancel):
            entered.set()
            while not cancel.is_set() and not release.wait(.01):pass
            return super().generate(messages,output_dir,cancel)
    pipeline=SentencePipeline(Slow(),tmp_path);pipeline.queue_limit=1
    with serve(create_app(pipeline)) as base,httpx.Client(base_url=base,timeout=5) as client,ThreadPoolExecutor(max_workers=1) as pool:
        a,b,c=[client.post('/v1/sessions').json()['session_id'] for _ in range(3)]
        first=pool.submit(client.post,f'/v1/sessions/{a}/text',json={'text':'a','session_epoch':0});assert entered.wait(2)
        sock=socket.create_connection(('127.0.0.1',int(base.rsplit(':',1)[1])))
        body=b'{"text":"b","session_epoch":0}'
        sock.sendall(f'POST /v1/sessions/{b}/text HTTP/1.1\r\nHost: localhost\r\nContent-Length: {len(body)}\r\nContent-Type: application/json\r\n\r\n'.encode()+body)
        time.sleep(.2);sock.close();admitted=False
        try:
            deadline=time.monotonic()+1
            while time.monotonic()<deadline:
                with client.stream('POST',f'/v2/sessions/{c}/text',json={'text':'c','session_epoch':0}) as response:
                    event=json.loads(next(response.iter_lines()))
                    if event['type']=='queued':admitted=True;break
                time.sleep(.05)
        finally:
            release.set();first.result(timeout=3)
        assert admitted, 'disconnected v1 request retained the HTTP admission slot while waiting for a limiter'

def test_history_uses_the_requested_output_protocol_across_versions(tmp_path: Path):
    from digit_robot.reply_stream import reply_records
    models=Models();pipeline=SentencePipeline(models,tmp_path)
    sid=pipeline.create_session()['session_id']
    for version in ['v1','v2','v1','v2']:
        if version=='v1':pipeline.turn(sid,0,text='你好')
        else:assert list(pipeline.stream_turn(sid,0,text='你好'))[-1]['type']=='done'
        for message in models.inputs[-1]:
            if message['role']=='assistant':
                if version=='v1':assert 'reply' in json.loads(message['content'])
                else:assert list(reply_records([message['content']]))[0]['type']=='meta'
