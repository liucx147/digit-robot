import asyncio
import importlib.util
import json
from contextlib import aclosing

import httpx
import pytest


pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("pipecat") is None, reason="requires the V3 runtime"
)


@pytest.mark.parametrize("smooth_replies", [False, True])
def test_tts_emits_pcm_before_http_response_finishes(smooth_replies):
    from digit_robot.v3.speech import LocalStreamingTTS

    class ResponseAudio(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"\x01"
            yield b"\x02\x03"
            await finish.wait()
            yield b"\x04"

    def serve(request):
        assert request.url.path == "/v1/audio/speech"
        assert b'"stream":true' in request.content
        assert b'"initial_codec_chunk_frames":2' in request.content
        return httpx.Response(200, stream=ResponseAudio(), headers={"content-type": "audio/pcm"})

    async def exercise():
        async with httpx.AsyncClient(
            base_url="http://127.0.0.1:8091", transport=httpx.MockTransport(serve)
        ) as http:
            tts = LocalStreamingTTS(http, model="local-test", smooth_replies=smooth_replies)
            async with aclosing(tts.run_tts("你好。", "turn-1")) as audio:
                first = await asyncio.wait_for(anext(audio), timeout=1)
                assert first.audio == b"\x01\x02"
                assert first.sample_rate == 24_000
                assert first.context_id == "turn-1"
                finish.set()
                assert [frame.audio async for frame in audio] == [b"\x03\x04"]

    finish = asyncio.Event()
    asyncio.run(exercise())


def test_tts_trims_only_startup_zeros_and_preserves_complete_samples():
    from digit_robot.v3.speech import LocalStreamingTTS

    class ResponseAudio(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield bytes(1001)
            yield bytes(2340)
            yield b"\x02" + bytes(40)

    async def exercise():
        def serve(_):
            return httpx.Response(
                200, stream=ResponseAudio(), headers={"content-type": "audio/pcm"},
            )

        async with httpx.AsyncClient(
            base_url="http://127.0.0.1:8091", transport=httpx.MockTransport(serve)
        ) as http:
            tts = LocalStreamingTTS(http, model="local-test")
            output = b"".join([frame.audio async for frame in tts.run_tts("你好。", "turn")])
        assert output == bytes(3341 - 2880) + b"\x02" + bytes(40)

    asyncio.run(exercise())


def test_qwen_tts_passes_sentence_text_without_waiting_for_reply_end(monkeypatch):
    from pipecat.frames.frames import LLMFullResponseStartFrame, LLMTextFrame
    from pipecat.processors.frame_processor import FrameDirection
    from pipecat.services.tts_service import TTSService

    from digit_robot.v3.speech import LocalStreamingTTS

    async def exercise():
        forwarded = []

        async def capture(_, frame, direction):
            assert direction is FrameDirection.DOWNSTREAM
            forwarded.append(frame)

        monkeypatch.setattr(TTSService, "process_frame", capture)
        async with httpx.AsyncClient() as http:
            tts = LocalStreamingTTS(http, model="local-test")
            direction = FrameDirection.DOWNSTREAM
            start, sentence = LLMFullResponseStartFrame(), LLMTextFrame("你好呀。")
            await tts.process_frame(start, direction)
            await tts.process_frame(sentence, direction)
            assert forwarded == [start, sentence]

    asyncio.run(exercise())


def test_bistream_tts_returns_pcm_before_end_on_the_same_context(monkeypatch):
    from pipecat.frames.frames import TTSAudioRawFrame
    from websockets.asyncio.server import serve

    from digit_robot.v3.bistream_tts import BistreamTTS

    async def exercise():
        chunks, messages = [], []
        first_pcm, finished, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def synthesize(socket):
            try:
                async for message in socket:
                    data = json.loads(message)
                    messages.append(data)
                    if data["type"] == "text":
                        await socket.send(b"\x01\x00" if data["text"] == "第一句。" else b"\x02\x00")
                    if data["type"] == "end":
                        await socket.send('{"type":"done"}')
                        return
            finally:
                if messages[-1]["type"] != "end":
                    cancelled.set()

        async with serve(synthesize, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            tts = BistreamTTS(f"ws://127.0.0.1:{port}/stream", instructions=lambda: "温和", reply_id=lambda: "r1")

            async def append(context_id, frame):
                if isinstance(frame, TTSAudioRawFrame):
                    assert frame.context_id == context_id
                    assert frame.metadata["v3_reply_id"] == "r1"
                    chunks.append(frame.audio)
                    first_pcm.set()

            async def remove(_):
                finished.set()

            monkeypatch.setattr(tts, "append_to_audio_context", append)
            monkeypatch.setattr(tts, "remove_audio_context", remove)
            monkeypatch.setattr(tts, "audio_context_available", lambda _: True)
            assert [frame async for frame in tts.run_tts("第一句。", "turn")] == [None]
            await asyncio.wait_for(first_pcm.wait(), timeout=2)
            assert chunks == [b"\x01\x00"]
            assert [item["type"] for item in messages] == ["start", "text"]
            assert messages[0]["instructions"] == "温和"
            assert [frame async for frame in tts.run_tts("第二句。", "turn")] == [None]
            await tts.flush_audio("turn")
            await asyncio.wait_for(finished.wait(), timeout=2)
            assert [item["type"] for item in messages] == ["start", "text", "text", "end"]
            assert chunks == [b"\x01\x00", b"\x02\x00"]

            first_pcm.clear()
            assert [frame async for frame in tts.run_tts("第一句。", "interrupted")] == [None]
            await asyncio.wait_for(first_pcm.wait(), timeout=2)
            await tts.on_audio_context_interrupted("interrupted")
            await asyncio.wait_for(cancelled.wait(), timeout=2)
            assert "interrupted" not in tts._streams

    asyncio.run(exercise())


def test_local_bistream_endpoint_holds_one_generator_across_text_packets():
    from fastapi.testclient import TestClient
    from digit_robot.v3.bistream_server import create_app

    starts = []

    def synthesize(text, instructions):
        starts.append(instructions)
        for chunk in text:
            yield chunk.encode("utf-8")

    with TestClient(create_app(synthesize)) as client:
        assert client.get("/health").json()["bistream"] is True
        with client.websocket_connect("/stream") as socket:
            socket.send_json({"type": "start", "instructions": "温和"})
            socket.send_json({"type": "text", "text": "第一句。"})
            assert socket.receive_bytes().decode() == "第一句。"
            socket.send_json({"type": "text", "text": "第二句。"})
            socket.send_json({"type": "end"})
            assert socket.receive_bytes().decode() == "第二句。"
            assert socket.receive_json() == {"type": "done"}
    assert starts == ["温和"]


def test_smart_turn_treats_borderline_pause_as_incomplete(monkeypatch):
    import numpy as np
    from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import LocalSmartTurnAnalyzerV3

    from digit_robot.v3.speech import StreamingSmartTurn

    results = iter([
        {"probability": 0.67, "prediction": 1},
        {"probability": 0.98, "prediction": 1},
    ])
    monkeypatch.setattr(LocalSmartTurnAnalyzerV3, "_predict_endpoint", lambda *_: next(results))
    turn = object.__new__(StreamingSmartTurn)
    audio = np.zeros(1600, dtype=np.float32)
    assert turn._predict_endpoint(audio)["prediction"] == 0
    assert turn._predict_endpoint(audio)["prediction"] == 1


def test_eager_candidate_is_used_once_and_invalidated_on_resume():
    from pipecat.frames.frames import EagerTranscriptionFrame
    from digit_robot.v3.speech import StreamingSpeechTurn

    turn = StreamingSpeechTurn()
    turn.start_speech()
    turn.transcript("partial", 1, None, "等我想想。")
    candidate = turn.predict()
    assert isinstance(candidate, EagerTranscriptionFrame)
    assert candidate.text == "等我想想。"
    turn.transcript("partial", 1, None, "等我想想")
    assert turn.predict() is None
    assert turn.withdraw_prediction()
    assert not turn.withdraw_prediction()
    turn.start_speech()
    assert turn.predict() is None
    turn.transcript("partial", 1, None, "等我想想，再回答。")
    assert turn.predict().text == "等我想想，再回答。"
    sequence = turn.request_final()
    assert turn.transcript("final", 1, sequence, "等我想想，再回答。").finalized
    assert turn.predict() is None


def test_stt_discards_final_from_a_pause_when_the_user_resumes():
    from pipecat.frames.frames import InterimTranscriptionFrame, TranscriptionFrame
    from digit_robot.v3.speech import StreamingSpeechTurn

    turn = StreamingSpeechTurn()
    assert turn.start_speech() == 1
    partial = turn.transcript("partial", 1, None, "我想")
    assert isinstance(partial, InterimTranscriptionFrame)
    stale = turn.request_final()
    assert stale is not None
    assert turn.start_speech() is None
    assert turn.transcript("final", 1, stale, "我想") is None
    current = turn.request_final()
    assert current != stale
    final = turn.transcript("final", 1, current, "我想出去走走。")
    assert isinstance(final, TranscriptionFrame)
    assert final.finalized and final.text == "我想出去走走。"
    assert turn.transcript("final", 1, current, "重复提交") is None
    assert turn.start_speech() == 2
    assert turn.transcript("partial", 1, None, "旧轮文字") is None


@pytest.mark.parametrize(("first", "rest"), [
    ('{"user_emotion":"neutral",', '"expression_intent":{"style":"calm","intensity":0.2}}'),
    ('{"user_emotion":"neutral",', '"expression_intent":{"style":"calm","intensity":0.2}}\n'),
    ('["neutral",', '"calm",0.2]'),
    ('</thi', 'nk>\n["neutral","calm",0.2]\n'),
])
def test_expression_prefix_keeps_reply_before_the_stream_ends(first, rest):
    from pipecat.frames.frames import LLMFullResponseStartFrame, LLMTextFrame
    from pipecat.processors.frame_processor import FrameDirection

    from digit_robot.v3.components import AvatarIntentFrame, ExpressionProcessor

    async def exercise():
        class Capture(ExpressionProcessor):
            def __init__(self):
                super().__init__()
                self.frames = []

            async def push_frame(self, frame, direction=FrameDirection.DOWNSTREAM):
                self.frames.append(frame)

        processor = Capture()
        direction = FrameDirection.DOWNSTREAM
        await processor.process_frame(LLMFullResponseStartFrame(), direction)
        await processor.process_frame(LLMTextFrame(first), direction)
        await processor.process_frame(LLMTextFrame(rest + "你好。"), direction)
        intent, reply = processor.frames[1:]
        assert isinstance(intent, AvatarIntentFrame) and intent.style == "calm"
        assert isinstance(reply, LLMTextFrame) and reply.text == "你好。"

    asyncio.run(exercise())


def test_v3_allocates_one_loopback_session_and_releases_it():
    from fastapi.testclient import TestClient
    from digit_robot.v3.server import V3Settings, create_app

    with pytest.raises(ValueError, match="loopback"):
        V3Settings(llm_url="https://example.com/v1")
    with TestClient(create_app(V3Settings())) as client:
        first = client.post("/v3/sessions", json={})
        first.raise_for_status()
        session = first.json()
        assert session["webrtc_url"] == f'/v3/sessions/{session["session_id"]}/offer'
        assert client.post("/v3/sessions", json={}).status_code == 409
        assert client.delete(f'/v3/sessions/{session["session_id"]}').status_code == 204
        assert client.post("/v3/sessions", json={}).status_code == 201


def test_v3_delete_releases_the_lease_while_cleanup_is_blocked(monkeypatch):
    from digit_robot.v3.server import V3Settings, VoiceSession, create_app

    async def exercise():
        closing, finish = asyncio.Event(), asyncio.Event()

        async def slow_close(_):
            closing.set()
            await finish.wait()

        monkeypatch.setattr(VoiceSession, "close", slow_close)
        app = create_app(V3Settings())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1",
        ) as client:
            first = (await client.post("/v3/sessions")).json()["session_id"]
            assert (await client.post("/v3/sessions")).status_code == 409
            deleting = asyncio.create_task(client.delete(f"/v3/sessions/{first}"))
            await asyncio.wait_for(closing.wait(), timeout=1)
            try:
                assert (await client.post("/v3/sessions")).status_code == 201
            finally:
                finish.set()
                assert (await deleting).status_code == 204

    asyncio.run(exercise())


def test_memory_injection_keeps_going_and_drops_late_deleted_memories():
    from pipecat.frames.frames import LLMContextFrame, LLMContextUserTurnFrame
    from pipecat.processors.aggregators.llm_context import LLMContext
    from pipecat.processors.frame_processor import FrameDirection

    from digit_robot.v3.memory import AuthorizedProfile, Mem0MemoryProcessor

    async def exercise():
        started, release = asyncio.Event(), asyncio.Event()

        class Index:
            async def recall(self, query, profile):
                assert query == "我喜欢什么"
                started.set()
                await release.wait()
                return ("喜欢喝茶",)

        class Capture(Mem0MemoryProcessor):
            frames = []

            async def push_frame(self, frame, direction=FrameDirection.DOWNSTREAM):
                self.frames.append(frame)

        direction = FrameDirection.DOWNSTREAM
        memory = Capture(AuthorizedProfile("p-1", ("称呼：小刘",), ("喜欢喝茶",)), Index())
        await memory.process_frame(LLMContextUserTurnFrame("我喜欢什么", "test"), direction)
        await asyncio.wait_for(started.wait(), timeout=1)
        messages = [{"role": "system", "content": "请用中文回答。"}, {"role": "user", "content": "你好。"}]
        original = LLMContextFrame(LLMContext(messages), speculation=True)
        await asyncio.wait_for(memory.process_frame(original, direction), timeout=0.1)
        augmented = memory.frames[-1]
        augmented_messages = augmented.context.get_messages()
        assert augmented.speculation
        assert [message["role"] for message in augmented_messages] == ["system", "user"]
        assert "请用中文回答。" in augmented_messages[0]["content"]
        assert "称呼：小刘" in augmented_messages[0]["content"]
        assert original.context.get_messages() == messages

        memory.update(AuthorizedProfile("p-1", (), ()))
        release.set()
        await asyncio.sleep(0)
        await memory.process_frame(original, direction)
        assert memory.frames[-1].context.get_messages() == messages

    asyncio.run(exercise())


def test_v3_profiles_keep_approved_notes_isolated_and_delete_them(tmp_path):
    from fastapi.testclient import TestClient
    from digit_robot.v3.server import V3Settings, create_app

    app = create_app(V3Settings(profiles_db=tmp_path / "profiles.sqlite3"))
    with TestClient(app) as client:
        first = client.post("/v3/profiles", json={"display_name": "小刘"}).json()["profile_id"]
        second = client.post("/v3/profiles", json={"display_name": "小梅"}).json()["profile_id"]
        note = {"note": "喜欢茉莉花茶"}
        assert client.put(f"/v3/profiles/{first}/note", json=note).status_code == 200
        assert client.get(f"/v3/profiles/{first}/note").json() == note
        assert client.get(f"/v3/profiles/{second}/note").json() == {"note": None}
        assert client.delete(f"/v3/profiles/{first}").status_code == 204
        assert client.get(f"/v3/profiles/{first}/note").status_code == 404
        assert client.post("/v3/sessions", json={"profile_id": first}).status_code == 404


def test_v3_multi_session_admission_and_release():
    from fastapi.testclient import TestClient
    from digit_robot.v3.server import V3Settings, create_app

    with TestClient(create_app(V3Settings(max_sessions=2))) as client:
        a, b = (client.post("/v3/sessions") for _ in range(2))
        assert a.status_code == b.status_code == 201
        assert a.json()["session_id"] != b.json()["session_id"]
        overloaded = client.post("/v3/sessions")
        assert overloaded.status_code == 429
        assert overloaded.headers["retry-after"] == "2"
        assert client.delete(f'/v3/sessions/{a.json()["session_id"]}').status_code == 204
        assert client.post("/v3/sessions").status_code == 201
        assert client.post("/v3/sessions").status_code == 429


def test_bilingual_tts_keeps_language_for_number_only_reply():
    from digit_robot.v3.speech import LocalStreamingTTS, reply_language_hint

    async def exercise():
        def respond(request):
            assert b'"language":"English"' in request.content
            return httpx.Response(200, content=b"\x01\x02", headers={"content-type": "audio/pcm"})

        async with httpx.AsyncClient(
            base_url="http://127.0.0.1:8091", transport=httpx.MockTransport(respond),
        ) as http:
            tts = LocalStreamingTTS(http, model="local-test", bilingual=True, language_hint=lambda: (
                reply_language_hint("请用英文只复述最后的数值")
            ))
            assert [frame async for frame in tts.run_tts("2.71", "turn")]

    assert reply_language_hint("I said English earlier. Now answer in Chinese.") == "Chinese"
    asyncio.run(exercise())


def test_local_asr_accepts_independent_streams_and_language_context(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace

    from fastapi.testclient import TestClient
    from digit_robot.v3.asr_server import create_app

    class Model:
        @classmethod
        def LLM(cls, **kwargs):
            return cls()

        def init_streaming_state(self, *, language, chunk_size_sec, context=""):
            return SimpleNamespace(language=language or "English", text="", context=context)

        def streaming_transcribe(self, samples, state):
            state.text = state.context or state.language

        def finish_streaming_transcribe(self, state):
            pass

    monkeypatch.setitem(sys.modules, "qwen_asr", SimpleNamespace(Qwen3ASRModel=Model))
    (tmp_path / "config.json").write_text("{}")
    with TestClient(create_app(tmp_path, chunk_seconds=0.24, gpu_memory=0.2, max_streams=2)) as client:
        with client.websocket_connect("/stream") as a, client.websocket_connect("/stream") as b:
            a.send_json({"type": "start", "stream": 11, "language": "auto"})
            b.send_json({"type": "start", "stream": 22, "context": "岚"})
            for socket, stream, language, text in ((a, 11, "English", "English"), (b, 22, "Chinese", "岚")):
                socket.send_bytes(bytes(7680))
                assert socket.receive_json() == {
                    "type": "partial", "stream": stream, "text": text, "language": language,
                }
                socket.send_json({"type": "final", "sequence": 1})
                assert socket.receive_json() == {
                    "type": "final", "stream": stream, "sequence": 1,
                    "text": text, "language": language,
                }


def test_followup_aggregation_keeps_first_sentence_and_clears_on_interruption():
    from digit_robot.v3.tts_reply import ReplySentenceAggregator

    async def exercise():
        aggregator = ReplySentenceAggregator(language="en")
        first = [part.text async for part in aggregator.aggregate("Ask Dr. Chen about 3.14. Yes. ")]
        assert first == ["Ask Dr. Chen about 3.14."]
        followups = [part.text async for part in aggregator.aggregate("That changes the final result. OK. ")]
        assert followups == ["Yes. That changes the final result."]
        assert (await aggregator.flush()).text == "OK."

        async for _ in aggregator.aggregate("First sentence. OK. Afterwards"):
            pass
        await aggregator.handle_interruption()
        assert await aggregator.flush() is None
        first = [part.text async for part in aggregator.aggregate("Understood. Next sentence")]
        assert first == ["Understood."]

    asyncio.run(exercise())


def test_reply_join_fills_only_the_missing_pause():
    from digit_robot.v3.tts_reply import ReplyAudio

    reply = ReplyAudio("turn", "reply", "Chinese", "温和")
    audible = b"\x00\x04" * 2_400
    quiet_50ms = bytes(2_400)
    assert reply.join(audible, 1.0) == (audible, True)
    reply.note(audible + quiet_50ms, 1.0)
    assert reply.join(quiet_50ms, 1.03) == (quiet_50ms, False)
    reply.note(quiet_50ms, 1.03)
    padded, joined = reply.join(audible, 1.08)
    assert joined and padded == bytes(4_800) + audible
    assert reply.join(audible, 1.35) == (audible, True)


def test_smooth_reply_snapshots_language_and_style_per_turn():
    from digit_robot.v3.speech import LocalStreamingTTS

    async def exercise():
        requests = []
        style = "温和"

        def serve(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, content=b"\x00\x04", headers={"content-type": "audio/pcm"})

        async with httpx.AsyncClient(
            base_url="http://127.0.0.1:8091", transport=httpx.MockTransport(serve),
        ) as http:
            tts = LocalStreamingTTS(http, model="local-test", bilingual=True,
                                    instructions=lambda: style, smooth_replies=True)
            assert [frame async for frame in tts.run_tts("First sentence.", "turn-1")]
            style = "轻快"
            assert [frame async for frame in tts.run_tts("测试术语。", "turn-1")]
            assert [frame async for frame in tts.run_tts("下一轮。", "turn-2")]
        assert [(r["voice"], r["language"], r["instructions"]) for r in requests] == [
            ("vivian", "English", "温和"), ("vivian", "English", "温和"), ("vivian", "Chinese", "轻快"),
        ]

    asyncio.run(exercise())
