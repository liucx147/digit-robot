"""Project frame processors for expression and avatar control."""

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import uuid4

from pipecat.frames.frames import (
    Frame,
    InterruptionFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    SystemFrame,
    TTSAudioRawFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from ..dialogue import validate_answer


# Indices match the V3 voice prompt. Avatar events keep their named values.
EMOTION_CODES = ("happiness", "sadness", "anger", "fear", "surprise", "disgust", "neutral")
STYLE_CODES = ("gentle", "cheerful", "calm", "serious")


AVATAR = {
    "asset_id": "solid-v2",
    "manifest_path": "/assets/avatar-manifest.json",
    "supported_weights": ["jawOpen", "smile", "blink", "mouthWide", "mouthRound"],
}


@dataclass
class AvatarIntentFrame(SystemFrame):
    reply_id: str
    style: str
    intensity: float
    user_emotion: str


class ExpressionProcessor(FrameProcessor):
    """Separate the optional first metadata line from speakable reply tokens."""

    def __init__(self):
        super().__init__()
        self._buffer: str | None = ""
        self.instructions = ""
        self.reply_id: str | None = None

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if direction is not FrameDirection.DOWNSTREAM:
            await self.push_frame(frame, direction)
            return
        if isinstance(frame, (InterruptionFrame, LLMFullResponseStartFrame)):
            self._buffer = ""
            self.instructions = ""
            self.reply_id = None
        elif isinstance(frame, LLMTextFrame) and self._buffer is not None:
            self._buffer += frame.text
            await self._finish_prefix(direction)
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
        style, intensity, emotion = "calm", 0.0, "neutral"
        if reply.startswith(("{", "[")):
            try:
                value, end = json.JSONDecoder().raw_decode(reply)
            except json.JSONDecodeError:
                if not end_of_response and "\n" not in reply and len(reply) <= 512:
                    return
                _, _, reply = reply.partition("\n")
            else:
                reply = reply[end:]
                if isinstance(value, list) and len(value) == 3:
                    emotion_value, style_value, strength = value
                    if (
                        all(type(item) is int for item in value)
                        and 0 <= emotion_value < len(EMOTION_CODES)
                        and 0 <= style_value < len(STYLE_CODES)
                        and 0 <= strength <= 10
                    ):
                        emotion_value = EMOTION_CODES[emotion_value]
                        style_value = STYLE_CODES[style_value]
                        strength /= 10
                    value = {
                        "user_emotion": emotion_value,
                        "expression_intent": {"style": style_value, "intensity": strength},
                    }
                try:
                    validated = validate_answer(json.dumps({**value, "reply": "校验"}))
                    expression = validated["expression_intent"]
                    style, intensity = expression["style"], expression["intensity"]
                    emotion = validated["user_emotion"]
                except (TypeError, ValueError):
                    pass
        self._buffer = None
        reply = reply.lstrip()
        if intensity:
            self.instructions = {
                "gentle": "语气温和体贴，语速自然。",
                "cheerful": "语气轻快，语速自然。",
                "calm": "语气平和，语速自然。",
                "serious": "语气认真清晰，语速自然。",
            }[style]
        self.reply_id = uuid4().hex
        await self.push_frame(AvatarIntentFrame(self.reply_id, style, intensity, emotion), direction)
        if reply:
            await self.push_frame(LLMTextFrame(reply), direction)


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
