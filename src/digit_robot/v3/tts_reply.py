"""Keep the first TTS sentence immediate and smooth the joins that follow."""

import re
from collections.abc import AsyncIterator
from dataclasses import dataclass

import numpy as np
from pipecat.utils.text.base_text_aggregator import Aggregation, TextType
from pipecat.utils.text.simple_text_aggregator import SimpleTextAggregator


class ReplySentenceAggregator(SimpleTextAggregator):
    """Combine a very short follow-up with the next sentence, using Pipecat's boundaries."""

    def __init__(self, *, language: str):
        super().__init__(language=language)
        self._sent_first = False
        self._followup: Aggregation | None = None

    async def aggregate(self, text: str) -> AsyncIterator[Aggregation]:
        async for part in super().aggregate(text):
            if self._followup is not None:
                part = Aggregation(f"{self._followup.text.rstrip()} {part.text.lstrip()}", part.type)
                self._followup = None
            elif self._sent_first and len(re.findall(r"[\u3400-\u9fff]|[A-Za-z0-9]+", part.text)) <= 4:
                self._followup = part
                continue
            self._sent_first = True
            yield part

    async def flush(self) -> Aggregation | None:
        followup = self._followup
        remaining = await super().flush()
        self._sent_first = False
        self._followup = None
        if followup is not None and remaining is not None:
            return Aggregation(f"{followup.text.rstrip()} {remaining.text.lstrip()}", TextType.SENTENCE)
        return remaining or followup

    async def handle_interruption(self):
        await self.reset()

    async def reset(self):
        self._sent_first = False
        self._followup = None
        await super().reset()


_SAMPLE_RATE = 24_000
_PAUSE_SAMPLES = _SAMPLE_RATE * 200 // 1_000
_QUIET_PEAK = 160


@dataclass
class ReplyAudio:
    """Track voice parameters and the estimated PCM runway of one reply."""

    context_id: str
    reply_id: str | None
    language: str
    instructions: str
    queued_until: float | None = None
    voiced_until: float | None = None

    def join(self, pcm: bytes, now: float) -> tuple[bytes, bool]:
        if self.queued_until is None or self.voiced_until is None:
            return pcm, True
        elapsed = round((max(now, self.queued_until) - self.voiced_until) * _SAMPLE_RATE)
        budget = _PAUSE_SAMPLES - elapsed
        if budget <= 0:
            return pcm, True
        prefix = np.frombuffer(pcm, dtype="<i2")[:budget]
        audible = np.flatnonzero((prefix < -_QUIET_PEAK) | (prefix > _QUIET_PEAK))
        # A quiet chunk can continue into the following chunk. Wait for audible
        # PCM to determine whether the join needs any additional quiet.
        if not audible.size:
            return pcm, len(prefix) == budget
        return bytes((budget - int(audible[0])) * 2) + pcm, True

    def note(self, pcm: bytes, now: float):
        samples = np.frombuffer(pcm, dtype="<i2")
        tail = samples[-_PAUSE_SAMPLES:]
        audible = np.flatnonzero((tail < -_QUIET_PEAK) | (tail > _QUIET_PEAK))
        start = max(now, self.queued_until or now)
        self.queued_until = start + len(samples) / _SAMPLE_RATE
        if audible.size:
            self.voiced_until = self.queued_until - (len(tail) - 1 - int(audible[-1])) / _SAMPLE_RATE
