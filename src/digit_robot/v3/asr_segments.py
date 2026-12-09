"""Bounded audio windows for a single continuous Qwen3-ASR turn."""

from copy import copy

import numpy as np


SAMPLE_RATE = 16_000
BYTES_PER_SECOND = SAMPLE_RATE * 2
MAX_TURN_SECONDS = 300
_FRAME = BYTES_PER_SECOND // 50  # 20 ms of PCM16
_QUIET_FRAMES = 8
_MIN_CUT = 10 * BYTES_PER_SECOND
_MAX_CUT = 16 * BYTES_PER_SECOND
_OVERLAP = BYTES_PER_SECOND


def _cut(pcm: bytearray) -> tuple[int, int]:
    """Return a midpoint in a quiet run, or a bounded cut with one second of overlap."""
    first = _MIN_CUT - _QUIET_FRAMES * _FRAME // 2
    stop = min(len(pcm), _MAX_CUT)
    size = (stop - first) // _FRAME * _FRAME
    if size >= _QUIET_FRAMES * _FRAME:
        frames = np.frombuffer(pcm, dtype="<i2", count=size // 2, offset=first)
        frames = frames.reshape(-1, _FRAME // 2).astype(np.float32)
        quiet = np.mean(frames * frames, axis=1) < (0.009 * 32768) ** 2
        runs = np.lib.stride_tricks.sliding_window_view(quiet, _QUIET_FRAMES).all(axis=1)
        if (starts := np.flatnonzero(runs)).size:
            return first + (int(starts[0]) + _QUIET_FRAMES // 2) * _FRAME, 0
    if len(pcm) >= _MAX_CUT:
        return _MAX_CUT, _OVERLAP
    return 0, 0


def join_transcripts(left: str, right: str, overlap: int) -> str:
    right = right.strip()
    if not left or not right:
        return left or right
    if overlap:
        # Compare only a short exact match across audio that was actually repeated.
        tail = [(i, c.casefold()) for i, c in enumerate(left) if c.isalnum()][-12:]
        head = [(i, c.casefold()) for i, c in enumerate(right) if c.isalnum()][:12]
        left_keys = [key for _, key in tail]
        right_keys = [key for _, key in head]
        for n in range(min(len(tail), len(head)), 1, -1):
            if left_keys[-n:] == right_keys[:n]:
                return left[:tail[-1][0] + 1] + right[head[n - 1][0] + 1:]
    separator = " " if left[-1].isascii() and left[-1].isalnum() and right[0].isascii() and right[0].isalnum() else ""
    return left + separator + right


def _has_steady_floor(pcm: bytearray) -> bool:
    # Screen for persistent noise with the range of 20 ms frame energies.
    full_bytes = len(pcm) // _FRAME * _FRAME
    frames = np.frombuffer(pcm, dtype="<i2", count=full_bytes // 2)
    frames = frames.reshape(-1, _FRAME // 2).astype(np.float32)
    low, high = np.percentile(np.mean(frames * frames, axis=1), (15, 90))
    return low > 0 and high <= low * 10 ** (18 / 10)


class SegmentedASR:
    """Stream a provisional window; re-decode completed windows from their PCM."""

    def __init__(self, model, *, chunk_seconds: float, language: str | None, context: str):
        self._model = model
        self._chunk_seconds = chunk_seconds
        self._language = language
        self._context = context
        self._pcm = bytearray()
        self._fed = 0
        self._overlap = 0
        self._committed = ""
        self._raw: list[str] = []
        self._stream = self._new_stream()

    def _new_stream(self):
        # The first window retains the short-turn cadence.
        seconds = max(self._chunk_seconds, 0.48) if self._raw else self._chunk_seconds
        return self._model.init_streaming_state(
            language=self._language, context=self._context, chunk_size_sec=seconds,
        )

    @staticmethod
    def _samples(pcm) -> np.ndarray:
        return np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0

    def _decode(self, pcm) -> str:
        audio = self._samples(pcm)
        if not audio.any():
            return ""
        # Fresh decoding uses the full bounded window without a speculative prefix.
        return self._model.transcribe(
            (audio, SAMPLE_RATE), language=self._language, context=self._context,
        )[0].text

    def feed(self, pcm: bytes) -> str:
        self._pcm.extend(pcm)
        while (boundary := _cut(self._pcm))[0]:
            end, overlap = boundary
            raw = self._decode(self._pcm[:end])
            self._committed = join_transcripts(self._committed, raw, self._overlap)
            self._raw.append(raw)
            del self._pcm[:end - overlap]
            self._overlap = overlap
            self._fed = 0
            self._stream = self._new_stream()
        if self._fed < len(self._pcm):
            self._model.streaming_transcribe(self._samples(self._pcm[self._fed:]), self._stream)
            self._fed = len(self._pcm)
        return join_transcripts(self._committed, self._stream.text, self._overlap)

    def finalize(self) -> tuple[str, list[str]]:
        # A pause decision can be withdrawn. Keep this snapshot out of the committed prefix.
        if len(self._pcm) <= self._overlap:
            return self._committed, self._raw.copy()
        raw = ""
        if (
            not self._raw and 3 * BYTES_PER_SECOND <= len(self._pcm) < _MIN_CUT
            and self._stream.text and _has_steady_floor(self._pcm)
        ):
            # Short noisy speech benefits from its streaming prefix. Qwen replaces
            # the snapshot's buffer on flush, leaving the active stream intact.
            raw = self._model.finish_streaming_transcribe(copy(self._stream)).text
        if not raw.strip():
            raw = self._decode(self._pcm)
        return join_transcripts(self._committed, raw, self._overlap), [*self._raw, raw]
