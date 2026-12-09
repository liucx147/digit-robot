"""Project frame processors for expression and avatar control."""

import asyncio
import json
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import uuid4

from pipecat.frames.frames import (
    AggregatedTextFrame,
    Frame,
    InterruptionFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    SystemFrame,
    TTSAudioRawFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.utils.text.base_text_aggregator import TextType

from ..dialogue import validate_answer


AVATAR = {
    "asset_id": "solid-v2",
    "manifest_path": "/assets/avatar-manifest.json",
    "supported_weights": ["jawOpen", "smile", "blink", "mouthWide", "mouthRound"],
}

_SPEAKING_STYLE = {
    "gentle": "语气温和体贴，语速自然。",
    "cheerful": "语气轻松亲切，语速自然。",
    "calm": "语气平和清晰，语速自然。",
    "serious": "语气认真平稳，语速自然。",
}
_REPEATED_INTENT = re.compile(
    r'\[\s*"(?:happiness|sadness|anger|fear|surprise|disgust|neutral)"\s*,'
    r'\s*"(?:gentle|cheerful|calm|serious)"\s*,\s*(?:0(?:\.\d+)?|1(?:\.0+)?)\s*\]'
)


def _validated_intent(value):
    if isinstance(value, list) and len(value) == 3:
        value = {
            "user_emotion": value[0],
            "expression_intent": {"style": value[1], "intensity": value[2]},
        }
    try:
        return validate_answer(json.dumps({**value, "reply": "校验"}))
    except (TypeError, ValueError):
        return None


@dataclass
class AvatarIntentFrame(SystemFrame):
    reply_id: str
    style: str
    intensity: float
    user_emotion: str


class ExpressionProcessor(FrameProcessor):
    """Use current expression metadata and keep one speaking style per connection."""

    def __init__(self, *, whole_reply: bool = False):
        super().__init__()
        self._whole_reply = whole_reply
        self._buffer: str | None = ""
        self.instructions = ""
        self.reply_id: str | None = None

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if direction is not FrameDirection.DOWNSTREAM:
            await self.push_frame(frame, direction)
            return
        if isinstance(frame, InterruptionFrame):
            self._buffer = None if self._whole_reply else ""
            self.reply_id = None
        elif isinstance(frame, LLMFullResponseStartFrame):
            self._buffer = ""
            self.reply_id = None
        elif isinstance(frame, LLMTextFrame) and not frame.skip_tts:
            if self._buffer is not None:
                self._buffer += frame.text
                if not self._whole_reply:
                    await self._finish_prefix(direction)
                return
            if self._whole_reply:
                return
        elif isinstance(frame, LLMFullResponseEndFrame) and self._buffer:
            await self._finish_prefix(direction, end_of_response=True)
        await self.push_frame(frame, direction)

    async def _finish_prefix(self, direction: FrameDirection, *, end_of_response: bool = False):
        reply = (self._buffer or "").lstrip()
        marker = "</think>"
        if not end_of_response and marker.startswith(reply):
            return
        reply = reply.removeprefix(marker).lstrip()
        if not reply:
            return
        validated = None
        if reply.startswith(("{", "[")):
            try:
                value, end = json.JSONDecoder().raw_decode(reply)
            except json.JSONDecodeError:
                if not end_of_response and "\n" not in reply and len(reply) <= 512:
                    return
                _, _, reply = reply.partition("\n")
            else:
                reply = reply[end:]
                validated = _validated_intent(value)
        self._buffer = None
        if self._whole_reply:
            if validated is None and (embedded := _REPEATED_INTENT.search(reply)):
                validated = _validated_intent(json.loads(embedded[0]))
            reply = _REPEATED_INTENT.sub("", reply)
        reply = reply.strip() if self._whole_reply else reply.lstrip()
        if self._whole_reply and not reply:
            return
        style, intensity, emotion = "calm", 0.0, "neutral"
        if validated is not None:
            expression = validated["expression_intent"]
            style, intensity = expression["style"], expression["intensity"]
            emotion = validated["user_emotion"]
        if not self.instructions:
            self.instructions = _SPEAKING_STYLE[style] + "保持统一的声线和音量。"
        self.reply_id = uuid4().hex
        await self.push_frame(AvatarIntentFrame(self.reply_id, style, intensity, emotion), direction)
        if reply:
            frame = AggregatedTextFrame(reply, text_type=TextType.SENTENCE) if self._whole_reply else LLMTextFrame(reply)
            await self.push_frame(frame, direction)


class AvatarProcessor(FrameProcessor):
    """Send avatar control over RTVI and pass through only the current audio."""

    def __init__(self, session_id: str, emit: Callable[[dict], Awaitable[None]]):
        super().__init__()
        self.session_id = session_id
        self.epoch = 0
        self._seq = 0
        self._emit = emit
        self._turn: str | None = None
        self._ready = asyncio.Event()
        self._audio_failed = False
        self._audio_context: str | None = None

    async def announce(self, kind: str, payload: dict):
        self._seq += 1
        await self._emit({
            "schema_version": 1, "type": kind, "session_id": self.session_id,
            "session_epoch": self.epoch, "utterance_id": self._turn,
            "seq": self._seq, "server_mono_ms": time.monotonic_ns() // 1_000_000,
            "payload": payload,
        })

    def matches_turn(self, data: dict) -> bool:
        return (
            data.get("session_id") == self.session_id
            and data.get("session_epoch") == self.epoch
            and self._turn is not None
            and data.get("utterance_id") == self._turn
        )

    def ready(self, data: dict):
        if self.matches_turn(data):
            self._ready.set()

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if direction is FrameDirection.DOWNSTREAM:
            if isinstance(frame, InterruptionFrame):
                previous = self._turn
                self.epoch += 1
                self._turn = None
                self._ready.set()
                if previous is not None:
                    await self.announce("turn.cancelled", {"cancelled_utterance_id": previous})
            elif isinstance(frame, AvatarIntentFrame):
                self._turn = frame.reply_id
                self._ready = asyncio.Event()
                self._audio_failed = False
                self._audio_context = None
                smile = {"cheerful": 0.44, "gentle": 0.2, "calm": 0.06, "serious": 0.0}
                await self.announce("expression.ready", {
                    "style": frame.style, "intensity": frame.intensity,
                    "user_emotion": frame.user_emotion,
                    "weights": {"smile": smile[frame.style] * frame.intensity},
                })
                await self.announce("audio.expect", {})
                return
            elif isinstance(frame, TTSAudioRawFrame):
                if (self._turn is None or self._audio_failed
                        or frame.metadata.get("v3_reply_id") != self._turn):
                    return
                if self._audio_context is None:
                    self._audio_context = frame.context_id
                if frame.context_id != self._audio_context:
                    return
                turn = self._turn
                try:
                    await asyncio.wait_for(self._ready.wait(), timeout=1)
                except TimeoutError:
                    if turn == self._turn:
                        self._audio_failed = True
                        await self.announce("error", {"code": "audio_ready_timeout"})
                    return
                if turn != self._turn:
                    return
        await self.push_frame(frame, direction)
