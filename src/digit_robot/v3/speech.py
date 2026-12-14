"""Pipecat speech adapters for model processes on the same machine."""

import asyncio
import json
import re
import time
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
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import WebSocketException

from .tts_reply import ReplyAudio, ReplySentenceAggregator


def normalize_project_terms(text: str) -> str:
    text = re.sub(r"((?:我们这个项目|这位数字人)(?:叫|名叫|叫做))蓝(?=[，。！？、\s]|$)", r"\1岚", text)
    return re.sub(r"(项目名[是叫])蓝([，、\s]*山字头的)[蓝岚]", r"\1岚\2岚", text)


def reply_language_hint(prompt: str) -> str:
    explicit = re.findall(
        r"(?:用|以)(中文|汉语|普通话|英文|英语)|\bin\s+(English|Chinese)\b",
        prompt, flags=re.IGNORECASE,
    )
    if explicit:
        requested = "".join(explicit[-1]).lower()
        return "English" if requested in {"英文", "英语", "english"} else "Chinese"
    return "English" if re.search(r"[A-Za-z]", prompt) and not re.search(r"[\u3400-\u9fff]", prompt) else "Chinese"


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

    def expects_continuation(self) -> bool:
        if self._partial is None:
            return False
        text = self._partial.text.rstrip(" ，、：。！？,.!?…")
        return bool(re.search(r"(?:但是|因为|例如|比如|以及|分别是|包括|第一点|[\s](?:because|and|but|including))$", text,
                              flags=re.IGNORECASE))

    def withdraw_prediction(self) -> bool:
        predicted = self._predicted
        self._partial = None
        self._predicted = False
        return predicted

    def transcript(
        self, kind: str, stream: int, sequence: int | None, text: str, user_id: str = "",
        language: Language | None = Language.ZH,
    ) -> InterimTranscriptionFrame | TranscriptionFrame | None:
        if not self.active or stream != self.stream:
            return None
        timestamp = datetime.now(timezone.utc).isoformat()
        if kind == "partial" and text:
            self._partial = InterimTranscriptionFrame(text, user_id, timestamp, language=language)
            return self._partial
        if kind == "final" and sequence is not None and sequence == self._pending:
            self.reset()
            if text:
                return TranscriptionFrame(
                    text, user_id, timestamp, language=language, finalized=True,
                )
        return None


class LocalStreamingSTT(STTService):
    """Send continuous PCM to a resident Qwen3-ASR process off the frame loop."""

    def __init__(self, url: str, *, eager_turns: bool = False, bilingual: bool = False,
                 project_terms: bool = False):
        super().__init__(
            sample_rate=16_000, audio_passthrough=True,
            settings=STTSettings(model="Qwen3-ASR-0.6B", language=Language.ZH),
            ttfs_p99_latency=0.8,
        )
        self._url = url
        self._eager_turns = eager_turns
        self._bilingual = bilingual
        self._project_terms = project_terms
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
                command = {"type": "start", "stream": stream}
                if self._bilingual:
                    command["language"] = "auto"
                await self._enqueue(json.dumps(command))
                while self._preroll:
                    await self._enqueue(self._preroll.popleft())
        await super().process_frame(frame, direction)

    async def predict_end(self):
        if self._eager_turns and (frame := self._turn.predict()) is not None:
            await self.push_frame(frame)

    async def finalize(self):
        sequence = self._turn.request_final()
        if sequence is not None:
            await self._enqueue(json.dumps({"type": "final", "sequence": sequence}))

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
                text = message["text"]
                if self._project_terms:
                    text = normalize_project_terms(text)
                frame = self._turn.transcript(
                    message["type"], message["stream"], message.get("sequence"),
                    text, self._user_id,
                    {"English": Language.EN, "Chinese": Language.ZH}.get(
                        message.get("language"), None if self._bilingual else Language.ZH
                    ),
                )
                if frame is not None:
                    await self.push_frame(frame)
                    if self._eager_turns and isinstance(frame, TranscriptionFrame):
                        await self.push_frame(ProposedUserStoppedSpeakingFrame())
        except (KeyError, ValueError, OSError, WebSocketException) as exc:
            await self.push_error("Local streaming STT failed", fatal=True, exception=exc)


class StreamingSmartTurn(LocalSmartTurnAnalyzerV3):
    """Ask for a final STT result after the local turn analyzer confirms an end."""

    def __init__(self, stt: LocalStreamingSTT, *, protect_continuations: bool = False):
        super().__init__(params=SmartTurnParams(stop_secs=0.80))
        self._stt = stt
        self._silence_end = False
        self._protect_continuations = protect_continuations

    def _predict_endpoint(self, audio_array: np.ndarray) -> dict[str, Any]:
        result = super()._predict_endpoint(audio_array)
        # Clause pauses can score near the default boundary in Mandarin.
        result["prediction"] = int(result["probability"] >= 0.80)
        return result

    def append_audio(self, buffer: bytes, is_speech: bool) -> EndOfTurnState:
        # Only extend the fallback when streamed text ends with a continuation cue.
        if self._protect_continuations:
            self._stop_ms = 1300 if self._stt._turn.expects_continuation() else 800
        result = super().append_audio(buffer, is_speech)
        self._silence_end = result == EndOfTurnState.COMPLETE
        return result

    async def analyze_end_of_turn(self):
        if self._silence_end:
            self._silence_end = False
            await self._stt.finalize()
            return EndOfTurnState.COMPLETE, None
        await self._stt.predict_end()
        if self._protect_continuations and self._stt._turn.expects_continuation():
            return EndOfTurnState.INCOMPLETE, None
        state, metrics = await super().analyze_end_of_turn()
        if state == EndOfTurnState.COMPLETE:
            await self._stt.finalize()
        return state, metrics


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
        bilingual: bool = False,
        language_hint: Callable[[], str] | None = None,
        smooth_replies: bool = False,
    ):
        super().__init__(
            sample_rate=24_000,
            text_aggregation_mode=TextAggregationMode.SENTENCE,
            push_start_frame=True,
            push_stop_frames=True,
            settings=TTSSettings(model=model, voice=voice, language=Language.EN if bilingual else Language.ZH),
        )
        self._http = http
        self._model = model
        self._voice = voice
        self._instructions = instructions
        self._reply_id = reply_id
        self._bilingual = bilingual
        self._language_hint = language_hint
        self._smooth_replies = smooth_replies
        self._reply_audio: ReplyAudio | None = None
        if smooth_replies:
            self._text_aggregator = ReplySentenceAggregator(language=self.text_aggregation_language)

    def can_generate_metrics(self) -> bool:
        return True

    async def run_tts(self, text: str, context_id: str) -> AsyncIterator[TTSAudioRawFrame]:
        reply_id = self._reply_id() if self._reply_id is not None else None
        language = "Chinese"
        if self._bilingual and not re.search(r"[\u3400-\u9fff]", text):
            if re.search(r"[A-Za-z]", text):
                language = "English"
            elif self._language_hint is not None:
                language = self._language_hint()
        instructions = self._instructions() if self._instructions is not None else ""
        reply = None
        if self._smooth_replies:
            reply = self._reply_audio
            if reply is None or (reply.context_id, reply.reply_id) != (context_id, reply_id):
                reply = self._reply_audio = ReplyAudio(context_id, reply_id, language, instructions)
            language, instructions = reply.language, reply.instructions
        joining = reply is not None and reply.queued_until is not None
        request = {
            "model": self._model,
            "input": text,
            "voice": self._voice,
            "language": language,
            "task_type": "CustomVoice",
            "response_format": "pcm",
            "stream": True,
            "initial_codec_chunk_frames": 2,
        }
        if instructions:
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
                    audio = pcm[trimmed:sample_end]
                    if reply is not None:
                        now = time.monotonic()
                        if joining:
                            audio, joined = reply.join(audio, now)
                            joining = not joined
                        reply.note(audio, now)
                    frame = TTSAudioRawFrame(
                        audio=audio, sample_rate=24_000, num_channels=1,
                        context_id=context_id,
                    )
                    if reply_id is not None:
                        frame.metadata["v3_reply_id"] = reply_id
                    yield frame
        if tail:
            raise ValueError("TTS ended with an incomplete PCM sample")
