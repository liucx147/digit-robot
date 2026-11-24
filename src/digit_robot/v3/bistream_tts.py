"""Pipecat adapter for a local TTS stream with incrementally appended text."""

import asyncio
import json
from collections.abc import AsyncGenerator, Callable

from pipecat.frames.frames import Frame, TTSAudioRawFrame, TTSStoppedFrame
from pipecat.services.settings import TTSSettings
from pipecat.services.tts_service import TTSService, TextAggregationMode
from pipecat.transcriptions.language import Language
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed


class BistreamTTS(TTSService):
    def __init__(self, url: str, *, instructions: Callable[[], str], reply_id: Callable[[], str | None]):
        super().__init__(
            sample_rate=24_000,
            text_aggregation_mode=TextAggregationMode.TOKEN,
            push_start_frame=True,
            settings=TTSSettings(model="cosyvoice3", voice="local-reference", language=Language.ZH),
        )
        self._url = url
        self._instructions = instructions
        self._reply_id = reply_id
        self._streams: dict[str, tuple[ClientConnection, asyncio.Task]] = {}
        self._failed_context: str | None = None

    def can_generate_metrics(self) -> bool:
        return True

    async def run_tts(self, text: str, context_id: str) -> AsyncGenerator[Frame | None, None]:
        if context_id == self._failed_context:
            yield None
            return
        try:
            stream = self._streams.get(context_id)
            if stream is None:
                socket = await connect(self._url, proxy=None, open_timeout=2, close_timeout=0.3)
                reader = asyncio.create_task(
                    self._receive(socket, context_id, self._reply_id()), name=f"tts:{context_id}",
                )
                self._streams[context_id] = socket, reader
                await socket.send(json.dumps({"type": "start", "instructions": self._instructions()}))
            else:
                socket = stream[0]
            await socket.send(json.dumps({"type": "text", "text": text}, ensure_ascii=False))
        except Exception as exc:
            self._failed_context = context_id
            await self.on_audio_context_interrupted(context_id)
            await self.push_error("Local streaming TTS could not accept text", exception=exc)
            await self._end_context(context_id)
        yield None

    async def flush_audio(self, context_id: str | None = None):
        if context_id is not None and (stream := self._streams.get(context_id)):
            try:
                await stream[0].send('{"type":"end"}')
            except ConnectionClosed:
                # The receive task reports the provider failure and closes the context.
                pass

    async def on_audio_context_interrupted(self, context_id: str):
        if stream := self._streams.pop(context_id, None):
            socket, reader = stream
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
            await socket.close()

    async def cleanup(self):
        for context_id in tuple(self._streams):
            await self.on_audio_context_interrupted(context_id)
        await super().cleanup()

    async def _receive(self, socket: ClientConnection, context_id: str, reply_id: str | None):
        try:
            while True:
                message = await asyncio.wait_for(socket.recv(), timeout=20)
                if isinstance(message, str):
                    if json.loads(message).get("type") == "done":
                        break
                    raise ValueError("Expected local TTS PCM or completion")
                if len(message) % 2 or not message:
                    raise ValueError("Invalid local TTS PCM block")
                await self.stop_ttfb_metrics()
                frame = TTSAudioRawFrame(message, 24_000, 1, context_id=context_id)
                if reply_id is not None:
                    frame.metadata["v3_reply_id"] = reply_id
                await self.append_to_audio_context(context_id, frame)
        except Exception as exc:
            self._failed_context = context_id
            await self.push_error("Local streaming TTS did not finish", exception=exc)
        finally:
            if context_id in self._streams:
                self._streams.pop(context_id)
                await self._end_context(context_id)
                await socket.close()

    async def _end_context(self, context_id: str):
        if self.audio_context_available(context_id):
            await self.append_to_audio_context(context_id, TTSStoppedFrame(context_id=context_id))
            await self.remove_audio_context(context_id)
