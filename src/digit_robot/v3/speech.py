"""Pipecat speech adapters for model processes on the same machine."""

import asyncio
import json
from collections import deque
from collections.abc import AsyncIterator, Callable
from datetime import datetime, timezone
from typing import Any

import httpx
import numpy as np
from pipecat.audio.turn.base_turn_analyzer import EndOfTurnState
from pipecat.audio.turn.smart_turn.base_smart_turn import SmartTurnParams
from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import LocalSmartTurnAnalyzerV3
from pipecat.frames.frames import (
    EagerTranscriptionFrame,
    Frame,
    InterimTranscriptionFrame,
    ProposedUserStoppedSpeakingFrame,
    StartFrame,
    TranscriptionFrame,
    TTSAudioRawFrame,
    UserTurnResponseCancelFrame,
    VADUserStartedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.settings import STTSettings, TTSSettings
from pipecat.services.stt_service import STTService
from pipecat.services.tts_service import TTSService, TextAggregationMode
from pipecat.transcriptions.language import Language
from pipecat.turns.user_stop.base_user_turn_stop_strategy import BaseUserTurnStopStrategy
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import WebSocketException


class StreamingSpeechTurn:
    """Correlate in-flight transcript results with the current speech and pause."""

    def __init__(self):
        self.stream = 0
        self.active = False
        self._sequence = 0
        self._pending: int | None = None
        self._partial: InterimTranscriptionFrame | None = None
        self._predicted = False

    def start_speech(self) -> int | None:
        self._pending = None
        self._partial = None
        self._predicted = False
        if self.active:
            return None
        self.stream += 1
        self.active = True
        return self.stream

    def request_final(self) -> int | None:
        if not self.active or self._pending is not None:
            return None
        self._sequence += 1
        self._pending = self._sequence
        return self._pending

    def reset(self):
        self.active = False
        self._pending = None
        self._partial = None
        self._predicted = False

    def predict(self) -> EagerTranscriptionFrame | None:
        frame = self._partial
        if frame is None or self._predicted:
            return None
        self._predicted = True
        return EagerTranscriptionFrame(frame.text, frame.user_id, frame.timestamp, language=frame.language)

    def withdraw_prediction(self) -> bool:
        predicted = self._predicted
        self._partial = None
        self._predicted = False
        return predicted

    def transcript(
        self, kind: str, stream: int, sequence: int | None, text: str, user_id: str = "",
        *, result: dict[str, Any] | None = None,
    ) -> InterimTranscriptionFrame | TranscriptionFrame | None:
        if not self.active or stream != self.stream:
            return None
        timestamp = datetime.now(timezone.utc).isoformat()
        if kind == "partial" and text:
            self._partial = InterimTranscriptionFrame(text, user_id, timestamp, language=Language.ZH)
            return self._partial
        if kind == "final" and sequence is not None and sequence == self._pending:
            self.reset()
            if text:
                return TranscriptionFrame(
                    text, user_id, timestamp, language=Language.ZH, result=result, finalized=True,
                )
        return None


class LocalStreamingSTT(STTService):
    """Send continuous PCM to a resident Qwen3-ASR process off the frame loop."""

    def __init__(self, url: str, *, eager_turns: bool = False, manual_end: bool = False):
        super().__init__(
            sample_rate=16_000, audio_passthrough=True,
            settings=STTSettings(model="Qwen3-ASR-0.6B", language=Language.ZH),
            ttfs_p99_latency=0.8,
        )
        self._url = url
        self._eager_turns = eager_turns
        self._manual_end = manual_end
        self._manual_final = asyncio.Event()
        self._connection: ClientConnection | None = None
        self._failed = False
        self._sender: asyncio.Task | None = None
        self._receiver: asyncio.Task | None = None
        self._outgoing: asyncio.Queue[str | bytes] = asyncio.Queue(maxsize=128)
        self._turn = StreamingSpeechTurn()
        self._preroll: deque[bytes] = deque(maxlen=12)

    async def start(self, frame: StartFrame):
        await super().start(frame)
        self._connection = await connect(
            self._url, open_timeout=3, close_timeout=0.5, proxy=None,
        )
        self._receiver = self.create_task(self._receive(self._connection))
        self._sender = self.create_task(self._send(self._connection))

    async def cleanup(self):
        if self._sender is not None:
            await self.cancel_task(self._sender)
        if self._receiver is not None:
            await self.cancel_task(self._receiver)
        if self._connection is not None:
            await self._connection.close()
        await super().cleanup()

    async def _enqueue(self, item: str | bytes):
        if self._connection is None or self._failed:
            return
        try:
            self._outgoing.put_nowait(item)
        except asyncio.QueueFull:
            self._failed = True
            self._turn.reset()
            await self.push_error("The local streaming STT queue is full", fatal=True)

    async def run_stt(self, audio: bytes) -> AsyncIterator[Frame | None]:
        if self._turn.active:
            await self._enqueue(audio)
        else:
            self._preroll.append(audio)
        yield None

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        if isinstance(frame, VADUserStartedSpeakingFrame) and direction is FrameDirection.UPSTREAM:
            if self._eager_turns and self._turn.withdraw_prediction():
                await self.push_frame(UserTurnResponseCancelFrame())
            stream = self._turn.start_speech()
            if stream is not None:
                await self._enqueue(json.dumps({"type": "start", "stream": stream}))
                while self._preroll:
                    await self._enqueue(self._preroll.popleft())
        await super().process_frame(frame, direction)

    async def predict_end(self):
        if self._eager_turns and (frame := self._turn.predict()) is not None:
            await self.push_frame(frame)

    async def finalize(self) -> bool:
        sequence = self._turn.request_final()
        if sequence is not None:
            await self._enqueue(json.dumps({"type": "final", "sequence": sequence}))
            return True
        return False

    async def finish_manual(self) -> bool:
        # The mic and its stop message travel over different WebRTC channels.
        await asyncio.sleep(0.20)
        self._manual_final.clear()
        if await self.finalize():
            try:
                await asyncio.wait_for(self._manual_final.wait(), timeout=12)
            except TimeoutError:
                await self.reset()
                return False
        return True

    async def reset(self):
        self._turn.reset()
        self._preroll.clear()
        await self._enqueue(json.dumps({"type": "reset"}))

    async def _send(self, connection: ClientConnection):
        try:
            while True:
                await connection.send(await self._outgoing.get())
        except (OSError, WebSocketException) as exc:
            await self.push_error("Local streaming STT disconnected", fatal=True, exception=exc)

    async def _receive(self, connection: ClientConnection):
        try:
            async for raw in connection:
                message = json.loads(raw)
                was_active = self._turn.active
                frame = self._turn.transcript(
                    message["type"], message["stream"], message.get("sequence"),
                    message["text"], self._user_id,
                    result=message if message["type"] == "final" else None,
                )
                if frame is not None:
                    await self.push_frame(frame)
                    if self._eager_turns and isinstance(frame, TranscriptionFrame):
                        await self.push_frame(ProposedUserStoppedSpeakingFrame())
                if self._manual_end and was_active and not self._turn.active:
                    if frame is None:
                        await self.push_frame(ProposedUserStoppedSpeakingFrame())
                    self._manual_final.set()
        except (KeyError, ValueError, OSError, WebSocketException) as exc:
            await self.push_error("Local streaming STT failed", fatal=True, exception=exc)


class ManualTurnStop(BaseUserTurnStopStrategy):
    """Commit the submitted ASR result, including an empty recording."""

    @property
    def resolves_proposed_turn_stop_frames(self) -> bool:
        return True

    async def process_frame(self, frame: Frame):
        if isinstance(frame, ProposedUserStoppedSpeakingFrame) or (
            isinstance(frame, TranscriptionFrame) and frame.finalized
        ):
            await self.report_user_turn_stopped()


class StreamingSmartTurn(LocalSmartTurnAnalyzerV3):
    """Ask for a final STT result after the local turn analyzer confirms an end."""

    def __init__(self, stt: LocalStreamingSTT):
        super().__init__(params=SmartTurnParams(stop_secs=1.45))
        self._stt = stt
        self._voiced_samples = 0
        self._quiet_samples = 0
        self._semantic_end = False
        self._silence_end = False

    def clear(self):
        super().clear()
        self._voiced_samples = self._quiet_samples = 0
        self._semantic_end = self._silence_end = False

    def _predict_endpoint(self, audio_array: np.ndarray) -> dict[str, Any]:
        result = super()._predict_endpoint(audio_array)
        # Clause pauses can score near the default boundary in Mandarin.
        result["prediction"] = int(result["probability"] >= 0.80)
        return result

    def append_audio(self, buffer: bytes, is_speech: bool) -> EndOfTurnState:
        samples = len(buffer) // 2
        if is_speech:
            self._voiced_samples += samples
            self._quiet_samples = 0
            self._semantic_end = False
        elif self.speech_triggered:
            self._quiet_samples += samples
        self._stop_ms = 1450 if self._long_speech else 800
        result = super().append_audio(buffer, is_speech)
        self._silence_end = result == EndOfTurnState.COMPLETE or self._confirmed_pause
        return EndOfTurnState.COMPLETE if self._silence_end else result

    @property
    def _long_speech(self) -> bool:
        return self._voiced_samples >= 8 * self.sample_rate

    @property
    def _confirmed_pause(self) -> bool:
        return self._semantic_end and self._quiet_samples >= self.sample_rate

    async def analyze_end_of_turn(self):
        if self._silence_end:
            self.clear()
            await self._stt.finalize()
            return EndOfTurnState.COMPLETE, None
        await self._stt.predict_end()
        if not self._long_speech:
            state, metrics = await super().analyze_end_of_turn()
            if state == EndOfTurnState.COMPLETE:
                self.clear()
                await self._stt.finalize()
            return state, metrics
        # The base analyzer clears the buffered speech immediately on a positive
        # prediction. For longer speech, wait for a sustained pause.
        state, metrics = await asyncio.get_running_loop().run_in_executor(
            self._model_executor, self._process_speech_segment, self._audio_buffer,
        )
        self._semantic_end = state == EndOfTurnState.COMPLETE
        if self._confirmed_pause:
            self.clear()
            await self._stt.finalize()
            return EndOfTurnState.COMPLETE, metrics
        return EndOfTurnState.INCOMPLETE, metrics


class LocalStreamingTTS(TTSService):
    """Stream vLLM-Omni's raw little-endian, 24 kHz mono PCM."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        model: str,
        voice: str = "vivian",
        instructions: Callable[[], str] | None = None,
        reply_id: Callable[[], str | None] | None = None,
    ):
        super().__init__(
            sample_rate=24_000,
            text_aggregation_mode=TextAggregationMode.SENTENCE,
            push_start_frame=True,
            push_stop_frames=True,
            settings=TTSSettings(model=model, voice=voice, language=Language.ZH),
        )
        self._http = http
        self._model = model
        self._voice = voice
        self._instructions = instructions
        self._reply_id = reply_id

    def can_generate_metrics(self) -> bool:
        return True

    async def run_tts(self, text: str, context_id: str) -> AsyncIterator[TTSAudioRawFrame]:
        reply_id = self._reply_id() if self._reply_id is not None else None
        request = {
            "model": self._model,
            "input": text,
            "voice": self._voice,
            "language": "Chinese",
            "task_type": "CustomVoice",
            "response_format": "pcm",
            "stream": True,
            "initial_codec_chunk_frames": 2,
        }
        if self._instructions is not None and (instructions := self._instructions()):
            request["instructions"] = instructions
        tail = b""
        # Qwen3-TTS starts with one silent codec frame. Keep some lead-in and
        # remove at most 60 ms of zero samples, including across HTTP chunks.
        trim_bytes = 24_000 * 60 // 1000 * 2
        async with self._http.stream("POST", "/v1/audio/speech", json=request) as response:
            response.raise_for_status()
            if response.headers.get("content-type", "").split(";", 1)[0] not in {
                "audio/pcm", "application/octet-stream",
            }:
                raise ValueError("TTS returned an unexpected audio format")
            async for chunk in response.aiter_bytes():
                pcm = tail + chunk
                sample_end = len(pcm) - len(pcm) % 2
                tail = pcm[sample_end:]
                if sample_end:
                    await self.stop_ttfb_metrics()
                    prefix = pcm[:min(sample_end, trim_bytes)]
                    leading_zeros = len(prefix) - len(prefix.lstrip(b"\x00"))
                    trimmed = leading_zeros // 2 * 2
                    trim_bytes = trim_bytes - trimmed if leading_zeros == len(prefix) else 0
                    if trimmed == sample_end:
                        continue
                    frame = TTSAudioRawFrame(
                        audio=pcm[trimmed:sample_end], sample_rate=24_000, num_channels=1,
                        context_id=context_id,
                    )
                    if reply_id is not None:
                        frame.metadata["v3_reply_id"] = reply_id
                    yield frame
        if tail:
            raise ValueError("TTS ended with an incomplete PCM sample")
