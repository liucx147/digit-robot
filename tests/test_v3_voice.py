import asyncio
import importlib.util
import json
from contextlib import aclosing
from unittest.mock import AsyncMock

import httpx
import pytest


pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("pipecat") is None, reason="requires the V3 runtime"
)


def test_tts_emits_pcm_before_http_response_finishes():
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
            tts = LocalStreamingTTS(http, model="local-test")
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


def test_smart_turn_waits_through_natural_pauses_in_long_speech():
    from pipecat.audio.turn.base_turn_analyzer import EndOfTurnState
    from digit_robot.v3.speech import StreamingSmartTurn

    class STT:
        finals = 0

        async def predict_end(self):
            pass

        async def finalize(self):
            self.finals += 1

    async def exercise():
        stt = STT()
        turn = StreamingSmartTurn(stt)
        turn.set_sample_rate(16000)
        turn._predict_endpoint = lambda _: {"probability": 0.98, "prediction": 1}
        pcm = bytes(640)  # 20 ms of valid PCM frames with scripted VAD decisions.
        try:
            for _ in range(50):
                assert turn.append_audio(pcm, True) is EndOfTurnState.INCOMPLETE
            assert (await turn.analyze_end_of_turn())[0] is EndOfTurnState.INCOMPLETE
            for _ in range(37):
                assert turn.append_audio(pcm, False) is EndOfTurnState.INCOMPLETE
            assert turn.append_audio(pcm, False) is EndOfTurnState.COMPLETE
            assert (await turn.analyze_end_of_turn())[0] is EndOfTurnState.COMPLETE
            assert stt.finals == 1
            turn.clear()
            for _ in range(500):
                assert turn.append_audio(pcm, True) is EndOfTurnState.INCOMPLETE
            assert (await turn.analyze_end_of_turn())[0] is EndOfTurnState.INCOMPLETE
            for _ in range(110):
                assert turn.append_audio(pcm, False) is EndOfTurnState.INCOMPLETE
            assert stt.finals == 1
            for _ in range(49):
                assert turn.append_audio(pcm, True) is EndOfTurnState.INCOMPLETE
            assert (await turn.analyze_end_of_turn())[0] is EndOfTurnState.INCOMPLETE
            for _ in range(124):
                assert turn.append_audio(pcm, False) is EndOfTurnState.INCOMPLETE
            assert turn.append_audio(pcm, False) is EndOfTurnState.COMPLETE
            assert (await turn.analyze_end_of_turn())[0] is EndOfTurnState.COMPLETE
            assert stt.finals == 2
        finally:
            await turn.cleanup()

    asyncio.run(exercise())


def test_turn_stops_without_silence_packets_and_cancels_a_pause_if_speech_resumes():
    from pipecat.audio.turn.base_turn_analyzer import EndOfTurnState
    from pipecat.clocks.system_clock import SystemClock
    from pipecat.frames.frames import VADUserStartedSpeakingFrame, VADUserStoppedSpeakingFrame
    from pipecat.processors.frame_processor import FrameProcessorSetup
    from pipecat.utils.asyncio.task_manager import TaskManager

    from digit_robot.v3.speech import AdaptiveTurnStop

    class Analyzer:
        pause_timeout = 0.025
        finals = 0

        def __init__(self):
            self.finalized = asyncio.Event()

        def set_sample_rate(self, rate):
            assert rate == 16_000

        def update_vad_start_secs(self, _):
            pass

        async def analyze_end_of_turn(self):
            return EndOfTurnState.INCOMPLETE, None

        async def finalize_turn(self):
            self.finals += 1
            self.finalized.set()

        async def cleanup(self):
            pass

    async def exercise():
        analyzer = Analyzer()
        strategy = AdaptiveTurnStop(analyzer)
        await strategy.setup(FrameProcessorSetup(
            clock=SystemClock(), task_manager=TaskManager(), pipeline_worker=None,
        ))
        try:
            await strategy.process_frame(VADUserStartedSpeakingFrame(start_secs=0.096))
            await strategy.process_frame(VADUserStoppedSpeakingFrame(stop_secs=0.096))
            await strategy.process_frame(VADUserStartedSpeakingFrame(start_secs=0.096))
            await asyncio.sleep(2 * analyzer.pause_timeout)
            assert analyzer.finals == 0
            await strategy.process_frame(VADUserStoppedSpeakingFrame(stop_secs=0.096))
            await asyncio.wait_for(analyzer.finalized.wait(), timeout=1)
            assert analyzer.finals == 1
        finally:
            await strategy.cleanup()

    asyncio.run(exercise())


def test_final_transcript_keeps_decoder_output_and_rejects_late_partial():
    from digit_robot.v3.speech import StreamingSpeechTurn

    turn = StreamingSpeechTurn()
    stream = turn.start_speech()
    sequence = turn.request_final()
    event = {"raw_segments": ["他说机器人", "机器人在运行。"], "audio_samples": 16_000}
    frame = turn.transcript("final", stream, sequence, "他说机器人在运行。", result=event)
    assert frame.finalized
    assert frame.result == event
    assert turn.transcript("partial", stream, None, "旧内容") is None


def test_stt_rolls_over_before_wire_limit_and_submits_one_complete_turn():
    from pipecat.frames.frames import InterimTranscriptionFrame, TranscriptionFrame

    from digit_robot.v3.asr_segments import BYTES_PER_SECOND, SAMPLE_RATE
    from digit_robot.v3.speech import LocalStreamingSTT

    async def exercise():
        class Capture(LocalStreamingSTT):
            def __init__(self):
                super().__init__("ws://127.0.0.1:8092/stream")
                self.outgoing = []

            async def _enqueue(self, item):
                self.outgoing.append(item if isinstance(item, bytes) else json.loads(item))

        stt = Capture()
        stream = stt._turn.start_speech()
        voiced = [second.to_bytes(2, "little") * SAMPLE_RATE for second in range(1, 61)]
        for audio in voiced:
            async for _ in stt.run_stt(audio):
                pass
        assert await stt.finalize()
        seam, start, *rest = stt.outgoing[58:]
        assert stt.outgoing[:58] == voiced[:58]
        assert seam["type"] == "final"
        assert start == {"type": "start", "stream": stream}
        assert rest[:-1] == voiced[57:]
        assert sum(map(len, rest[:-1])) == 3 * BYTES_PER_SECOND

        early = {"raw_segments": ["项目背景。", "人工智能"], "audio_samples": 58 * SAMPLE_RATE}
        intermediate = stt._turn.transcript("final", stream, seam["sequence"], "项目背景。人工智能", result=early)
        assert isinstance(intermediate, InterimTranscriptionFrame)
        partial = stt._turn.transcript("partial", stream, None, "人工智能数字人")
        assert partial.text == "项目背景。人工智能数字人"
        last = {"raw_segments": ["人工智能数字人。"], "audio_samples": 3 * SAMPLE_RATE}
        final = stt._turn.transcript("final", stream, rest[-1]["sequence"], "人工智能数字人。", result=last)
        assert isinstance(final, TranscriptionFrame) and final.finalized
        assert final.text == "项目背景。人工智能数字人。"
        assert final.result["raw_segments"] == [*early["raw_segments"], *last["raw_segments"]]
        assert final.result["audio_samples"] == 60 * SAMPLE_RATE
        assert stt._turn.transcript("partial", stream, None, "旧段") is None

    asyncio.run(exercise())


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


def test_one_voice_is_kept_for_whole_replies_and_a_cancelled_reply_stays_silent():
    from pipecat.frames.frames import (
        AggregatedTextFrame, InterruptionFrame, LLMFullResponseEndFrame,
        LLMFullResponseStartFrame, LLMTextFrame,
    )
    from pipecat.processors.frame_processor import FrameDirection

    from digit_robot.v3.components import AvatarIntentFrame, ExpressionProcessor

    async def exercise():
        class Capture(ExpressionProcessor):
            def __init__(self):
                super().__init__(whole_reply=True)
                self.frames = []

            async def push_frame(self, frame, direction=FrameDirection.DOWNSTREAM):
                self.frames.append(frame)

        reply = Capture()
        direction = FrameDirection.DOWNSTREAM
        await reply.process_frame(LLMFullResponseStartFrame(), direction)
        await reply.process_frame(LLMTextFrame('["anger","serious",1]这句已停止。'), direction)
        await reply.process_frame(InterruptionFrame(), direction)
        await reply.process_frame(LLMFullResponseEndFrame(), direction)
        assert not any(isinstance(frame, AggregatedTextFrame) for frame in reply.frames)

        await reply.process_frame(LLMFullResponseStartFrame(), direction)
        await reply.process_frame(LLMTextFrame('["sadness","gentle",0.8]\n我听到了。'), direction)
        await reply.process_frame(LLMTextFrame('["sadness","gentle",0.8]我们慢慢说。'), direction)
        assert not any(isinstance(frame, AggregatedTextFrame) for frame in reply.frames)
        await reply.process_frame(LLMFullResponseEndFrame(), direction)
        voice = reply.instructions
        assert "温和" in voice

        await reply.process_frame(LLMFullResponseStartFrame(), direction)
        await reply.process_frame(LLMTextFrame('["happiness","cheerful",0.7]\n太好了。'), direction)
        await reply.process_frame(LLMFullResponseEndFrame(), direction)
        spoken = [frame.text for frame in reply.frames if isinstance(frame, AggregatedTextFrame)]
        styles = [frame.style for frame in reply.frames if isinstance(frame, AvatarIntentFrame)]
        assert spoken == ["我听到了。我们慢慢说。", "太好了。"]
        assert styles == ["gentle", "cheerful"]
        assert reply.instructions == voice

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


def test_v3_can_request_a_manual_long_input_session():
    from fastapi.testclient import TestClient
    from digit_robot.v3.server import V3Settings, create_app

    with TestClient(create_app(V3Settings())) as client:
        response = client.post("/v3/sessions", json={"long_input": True})
        assert response.status_code == 201
        assert response.json()["long_input"] is True


def test_manual_long_input_only_stops_for_the_submitted_final(monkeypatch):
    from pipecat.frames.frames import (
        InterimTranscriptionFrame,
        ProposedUserStoppedSpeakingFrame,
        TranscriptionFrame,
        VADUserStoppedSpeakingFrame,
    )

    from digit_robot.v3.speech import ManualTurnStop

    async def exercise():
        strategy = ManualTurnStop()
        report = AsyncMock()
        monkeypatch.setattr(strategy, "report_user_turn_stopped", report)
        await strategy.process_frame(InterimTranscriptionFrame("前半句", "", ""))
        await strategy.process_frame(VADUserStoppedSpeakingFrame())
        await strategy.process_frame(TranscriptionFrame("尚未结束", "", "", finalized=False))
        report.assert_not_awaited()
        await strategy.process_frame(TranscriptionFrame("完整长句", "", "", finalized=True))
        report.assert_awaited_once()
        report.reset_mock()
        await strategy.process_frame(ProposedUserStoppedSpeakingFrame())
        report.assert_awaited_once()

    asyncio.run(exercise())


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
