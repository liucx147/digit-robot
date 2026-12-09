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
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.settings import STTSettings, TTSSettings
from pipecat.services.stt_service import STTService
from pipecat.services.tts_service import TTSService, TextAggregationMode
from pipecat.transcriptions.language import Language
from pipecat.turns.user_stop.base_user_turn_stop_strategy import BaseUserTurnStopStrategy
from pipecat.turns.user_stop.turn_analyzer_user_turn_stop_strategy import TurnAnalyzerUserTurnStopStrategy
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, WebSocketException

from .asr_segments import BYTES_PER_SECOND, join_transcripts


# Keep enough headroom for deployed ASR services that reject streams over 60 seconds.
_ASR_WINDOW_AT_PAUSE = 55 * BYTES_PER_SECOND
_ASR_WINDOW_LIMIT = 58 * BYTES_PER_SECOND
_ASR_WINDOW_OVERLAP = BYTES_PER_SECOND


class StreamingSpeechTurn:
    """Correlate in-flight transcript results with the current speech and pause."""

    def __init__(self):
        self.stream = 0
        self.active = False
        self._sequence = 0
        self._pending: int | None = None
        self._partial: InterimTranscriptionFrame | None = None
        self._predicted = False
        self._continuations: dict[int, int] = {}
        self._confirmed = ""
        self._raw_segments: list[str] = []
        self._confirmed_samples: int | None = 0
        self._overlap = 0

    def start_speech(self) -> int | None:
        self._pending = None
        self._partial = None
        self._predicted = False
        if self.active:
            return None
        self.stream += 1
        self.active = True
        return self.stream

    def request_final(self, *, continuation_overlap: int | None = None) -> int | None:
        if not self.active or self._pending is not None:
            return None
        self._sequence += 1
        if continuation_overlap is None:
            self._pending = self._sequence
        else:
            self._continuations[self._sequence] = continuation_overlap
        return self._sequence

    def reset(self):
        self.active = False
        self._pending = None
        self._partial = None
        self._predicted = False
        self._continuations.clear()
        self._confirmed = ""
        self._raw_segments.clear()
        self._confirmed_samples = 0
        self._overlap = 0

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
        combined = join_transcripts(self._confirmed, text, self._overlap)
        if kind == "final" and sequence is not None:
            if sequence in self._continuations:
                details = result or {}
                self._confirmed = combined
                self._raw_segments.extend(details.get("raw_segments", [text]))
                samples = details.get("audio_samples")
                if self._confirmed_samples is not None and isinstance(samples, int):
                    self._confirmed_samples += samples - self._overlap // 2
                else:
                    self._confirmed_samples = None
                self._overlap = self._continuations.pop(sequence)
            elif sequence == self._pending:
                if self._raw_segments:
                    details = result or {}
                    result = {
                        **{key: value for key, value in details.items() if key != "audio_samples"},
                        "text": combined,
                        "raw_segments": [*self._raw_segments, *details.get("raw_segments", [text])],
                    }
                    samples = details.get("audio_samples")
                    if self._confirmed_samples is not None and isinstance(samples, int):
                        result["audio_samples"] = self._confirmed_samples + samples - self._overlap // 2
                self.reset()
                if combined:
                    return TranscriptionFrame(
                        combined, user_id, timestamp, language=Language.ZH, result=result, finalized=True,
                    )
                return None
            else:
                return None
        elif kind != "partial":
            return None
        if combined:
            self._partial = InterimTranscriptionFrame(combined, user_id, timestamp, language=Language.ZH)
            return self._partial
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
        self._preroll: deque[bytes] = deque(maxlen=24)
        self._segment_size = 0
        self._audio_tail = bytearray()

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
            self._segment_size += len(audio)
            self._audio_tail.extend(audio)
            del self._audio_tail[:-_ASR_WINDOW_OVERLAP]
            if self._segment_size >= _ASR_WINDOW_LIMIT:
                await self._continue_segment(bytes(self._audio_tail))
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
                self._segment_size = 0
                self._audio_tail.clear()
                while self._preroll:
                    audio = self._preroll.popleft()
                    self._segment_size += len(audio)
                    await self._enqueue(audio)
        if isinstance(frame, VADUserStoppedSpeakingFrame) and direction is FrameDirection.UPSTREAM:
            if self._segment_size >= _ASR_WINDOW_AT_PAUSE:
                await self._continue_segment(b"")
        await super().process_frame(frame, direction)

    async def _continue_segment(self, overlap: bytes):
        sequence = self._turn.request_final(continuation_overlap=len(overlap))
        if sequence is None:
            return
        # One ordered socket carries all segments of this logical turn.
        await self._enqueue(json.dumps({"type": "final", "sequence": sequence}))
        await self._enqueue(json.dumps({"type": "start", "stream": self._turn.stream}))
        self._segment_size = len(overlap)
        self._audio_tail = bytearray(overlap)
        if overlap:
            await self._enqueue(overlap)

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
        self._segment_size = 0
        self._audio_tail.clear()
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
        except ConnectionClosed as exc:
            await self.push_error(f"Local streaming STT connection closed ({exc})", fatal=True, exception=exc)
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
        super().__init__(params=SmartTurnParams(stop_secs=3.2))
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
        self._stop_ms = round(self.pause_timeout * 1000)
        result = super().append_audio(buffer, is_speech)
        self._silence_end = result == EndOfTurnState.COMPLETE or self._confirmed_pause
        return EndOfTurnState.COMPLETE if self._silence_end else result

    @property
    def _long_speech(self) -> bool:
        return self._voiced_samples >= 2.5 * self.sample_rate

    @property
    def pause_timeout(self) -> float:
        return 3.2 if self._long_speech else 1.15

    @property
    def _confirmed_pause(self) -> bool:
        minimum = 2.5 if self._long_speech else 0.75
        return self._semantic_end and self._quiet_samples >= minimum * self.sample_rate

    async def finalize_turn(self):
        # A resumed utterance may invalidate this request before the ASR result.
        # Keep the turn's speaking duration until Pipecat actually closes the turn.
        super().clear()
        self._quiet_samples = 0
        self._semantic_end = self._silence_end = False
        await self._stt.finalize()

    async def analyze_end_of_turn(self):
        if self._silence_end:
            await self.finalize_turn()
            return EndOfTurnState.COMPLETE, None
        if not self._long_speech:
            await self._stt.predict_end()
        # Let a positive prediction shorten the pause without clearing the
        # utterance while the user still has time to resume.
        state, metrics = await asyncio.get_running_loop().run_in_executor(
            self._model_executor, self._process_speech_segment, self._audio_buffer,
        )
        self._semantic_end = state == EndOfTurnState.COMPLETE
        if self._confirmed_pause:
            await self.finalize_turn()
            return EndOfTurnState.COMPLETE, metrics
        return EndOfTurnState.INCOMPLETE, metrics


class AdaptiveTurnStop(TurnAnalyzerUserTurnStopStrategy):
    """Finalize after a sustained pause even if WebRTC stops delivering silence."""

    def __init__(self, analyzer: StreamingSmartTurn):
        super().__init__(turn_analyzer=analyzer)
        self._speech = analyzer
        self._pause_task: asyncio.Task | None = None

    async def process_frame(self, frame: Frame):
        if isinstance(frame, VADUserStartedSpeakingFrame):
            await self._cancel_pause()
        await super().process_frame(frame)
        if isinstance(frame, VADUserStoppedSpeakingFrame) and not self._turn_complete:
            await self._cancel_pause()
            self._pause_task = self.task_manager.create_task(
                self._after_pause(self._speech.pause_timeout), f"{self}::speech_pause",
            )

    async def handle_user_turn_stopped(self):
        await self._cancel_pause()
        await super().handle_user_turn_stopped()

    async def cleanup(self):
        await self._cancel_pause()
        await super().cleanup()

    async def _cancel_pause(self):
        if self._pause_task is not None:
            await self.task_manager.cancel_task(self._pause_task)
            self._pause_task = None

    async def _after_pause(self, seconds: float):
        try:
            await asyncio.sleep(seconds)
        finally:
            self._pause_task = None
        if not self._turn_complete:
            self._turn_complete = True
            await self._speech.finalize_turn()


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
