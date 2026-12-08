import sys
from dataclasses import dataclass
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient

from digit_robot.v3.asr_server import create_app


@dataclass
class Decode:
    text: str


class RecognitionFixture:
    """Deterministic decoder that exposes the exact audio handed to the model."""

    def __init__(self):
        self.finals = []
        self.hints = []

    def init_streaming_state(self, **kwargs):
        return SimpleNamespace(text="")

    def streaming_transcribe(self, samples, state):
        if samples.size:
            state.text = "临时结果"

    def finish_streaming_transcribe(self, state):
        pass

    def transcribe(self, audio, *, language, context):
        samples, rate = audio
        self.hints.append((language, context))
        self.finals.append((samples.copy(), rate))
        values = [int(samples[0] * 32768), int(samples[-1] * 32768)]
        return [Decode(f"起{values[0]}止{values[1]}")]


@pytest.fixture
def asr_client(tmp_path, monkeypatch):
    (tmp_path / "config.json").touch()
    model = RecognitionFixture()
    monkeypatch.setitem(sys.modules, "qwen_asr", SimpleNamespace(
        Qwen3ASRModel=SimpleNamespace(LLM=lambda **_: model),
    ))
    with TestClient(create_app(tmp_path, chunk_seconds=0.24, gpu_memory=0.16)) as client:
        yield client, model


def finalize(socket, sequence):
    socket.send_json({"type": "final", "sequence": sequence})
    while (reply := socket.receive_json())["type"] == "partial":
        pass
    return reply


@pytest.mark.parametrize("seconds", [10, 30, 60, 180])
def test_long_stream_returns_one_ordered_final_covering_every_sample(asr_client, seconds):
    client, model = asr_client
    block = 16_000
    with client.websocket_connect("/stream") as socket:
        socket.send_json({"type": "start", "stream": 1})
        for second in range(seconds):
            socket.send_bytes(np.full(block, 2_000 + second, dtype="<i2").tobytes())
        reply = finalize(socket, 7)

    assert reply["type"] == "final" and reply["sequence"] == 7
    assert reply["audio_samples"] == seconds * block
    assert all(rate == block and len(samples) <= 16 * block for samples, rate in model.finals)
    assert reply["raw_segments"][0].startswith("起2000")
    assert reply["raw_segments"][-1].endswith(f"止{1999 + seconds}")
    assert reply["text"].endswith(f"止{1999 + seconds}")
    assert len(model.finals) > 1 if seconds > 16 else len(model.finals) == 1
    # Per-second markers in all windows, including the carry-over, cover the input in order.
    covered = np.concatenate([samples for samples, _ in model.finals])
    assert np.array_equal(np.unique(covered), np.arange(2000, 2000 + seconds) / 32768)


def test_resume_after_pending_final_keeps_audio_and_no_duplicate_segments(asr_client):
    client, _ = asr_client
    with client.websocket_connect("/stream") as socket:
        socket.send_json({"type": "start", "stream": 4})
        socket.send_bytes(np.full(4000, 2400, dtype="<i2").tobytes())
        first = finalize(socket, 1)
        socket.send_bytes(np.full(4000, 2500, dtype="<i2").tobytes())
        second = finalize(socket, 2)
        socket.send_json({"type": "reset"})
        socket.send_json({"type": "start", "stream": 5})
        socket.send_bytes(np.full(4000, 2600, dtype="<i2").tobytes())
        third = finalize(socket, 3)

    assert first["raw_segments"] == ["起2400止2400"]
    assert second["raw_segments"] == ["起2400止2500"]
    assert third["raw_segments"] == ["起2600止2600"]


def test_quiet_cut_preserves_spoken_repetition_and_hard_cut_deduplicates():
    from digit_robot.v3.asr_segments import SegmentedASR

    block = 16_000
    voice = np.full(16 * block, 5000, dtype="<i2")

    def run(pcm, texts):
        model = RecognitionFixture()
        outputs = iter(texts)
        model.transcribe = lambda *_, **__: [Decode(next(outputs))]
        recognizer = SegmentedASR(model, chunk_seconds=.24, language=None, context="")
        for start in range(0, len(pcm), 2053):
            recognizer.feed(pcm[start:start + 2053].tobytes())
        return recognizer.finalize()

    gap = np.zeros(block // 3, dtype="<i2")
    quiet = np.concatenate((voice[:11 * block], gap, voice[:8 * block]))
    text, raw = run(quiet, ["他说机器人", "机器人控制。"])
    assert text == "他说机器人机器人控制。"
    assert raw == ["他说机器人", "机器人控制。"]

    hard = np.concatenate((voice, voice[:5 * block]))
    text, raw = run(hard, [" 支持机器人， ", "机器人控制。"])
    assert text == "支持机器人控制。"
    assert raw == [" 支持机器人， ", "机器人控制。"]


def test_noisy_short_turn_finishes_streaming_on_a_snapshot(asr_client):
    client, model = asr_client
    live = []
    finish = []
    track = model.streaming_transcribe

    def record(samples, state):
        track(samples, state)
        live.append(state)

    def flush(state):
        finish.append(state)
        state.text = " 空余时间。 "
        return state

    model.streaming_transcribe = record
    model.finish_streaming_transcribe = flush
    tone = np.tile(np.array([500, -500], dtype="<i2"), 8000)
    with client.websocket_connect("/stream") as socket:
        socket.send_json({"type": "start", "stream": 1})
        for gain in (1, 3, 2, 1):
            socket.send_bytes((tone * gain).tobytes())
        reply = finalize(socket, 1)

    assert reply["text"] == "空余时间。"
    assert reply["raw_segments"] == [" 空余时间。 "]
    assert not model.finals
    assert finish[0] is not live[0]
    assert live[0].text == "临时结果"


def test_language_and_domain_hints_are_passed_to_model_not_text_rewrites(tmp_path, monkeypatch):
    (tmp_path / "config.json").touch()
    model = RecognitionFixture()
    monkeypatch.setitem(sys.modules, "qwen_asr", SimpleNamespace(
        Qwen3ASRModel=SimpleNamespace(LLM=lambda **_: model),
    ))
    app = create_app(tmp_path, chunk_seconds=.24, gpu_memory=.16,
                     language=None, context="数字人、WebRTC、ESP32")
    with TestClient(app) as client, client.websocket_connect("/stream") as socket:
        socket.send_json({"type": "start", "stream": 1})
        socket.send_bytes(np.full(16000, 2600, dtype="<i2").tobytes())
        assert finalize(socket, 1)["text"] == "起2600止2600"
    assert model.hints == [(None, "数字人、WebRTC、ESP32")]
