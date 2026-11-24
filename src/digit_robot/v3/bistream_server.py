"""Loopback CosyVoice service with one streaming synthesis per WebSocket."""

import argparse
import asyncio
import logging
from collections.abc import Callable, Generator, Iterator
from pathlib import Path
from queue import Queue
from threading import Event

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
import uvicorn


Synthesize = Callable[[Generator[str, None, None], str], Iterator[bytes]]
logger = logging.getLogger(__name__)


def create_app(synthesize: Synthesize) -> FastAPI:
    app = FastAPI()
    synthesis_lock = asyncio.Lock()

    @app.get("/health")
    async def health():
        return {"status": "ready", "sample_rate": 24_000, "bistream": True}

    @app.websocket("/stream")
    async def stream(socket: WebSocket):
        await socket.accept()
        try:
            config = await asyncio.wait_for(socket.receive_json(), timeout=5)
            instructions = config.get("instructions", "")
            if config.get("type") != "start" or not isinstance(instructions, str) or len(instructions) > 512:
                await socket.close(code=1008)
                return
        except (TimeoutError, ValueError, AttributeError, WebSocketDisconnect):
            return

        incoming: Queue[str | None] = Queue()
        outgoing: asyncio.Queue[bytes | Exception | None] = asyncio.Queue()
        aborted = Event()
        loop = asyncio.get_running_loop()
        text_ready = asyncio.Event()
        has_text = False

        def text_stream():
            while not aborted.is_set():
                chunk = incoming.get()
                if chunk is None or aborted.is_set():
                    return
                yield chunk

        async def read_text():
            nonlocal has_text
            length = 0
            try:
                while True:
                    message = await asyncio.wait_for(socket.receive_json(), timeout=20)
                    if message.get("type") == "end":
                        return
                    chunk = message.get("text")
                    if message.get("type") != "text" or not isinstance(chunk, str) or not chunk:
                        raise ValueError("Invalid text packet")
                    length += len(chunk)
                    if length > 2048:
                        raise ValueError("Too much text in one turn")
                    incoming.put(chunk)
                    has_text = True
                    text_ready.set()
            except (ValueError, AttributeError, TimeoutError, WebSocketDisconnect):
                aborted.set()
            finally:
                incoming.put(None)
                text_ready.set()

        def render():
            try:
                for pcm in synthesize(text_stream(), instructions):
                    if pcm and not aborted.is_set():
                        loop.call_soon_threadsafe(outgoing.put_nowait, pcm)
            except Exception as exc:
                loop.call_soon_threadsafe(outgoing.put_nowait, exc)
            finally:
                loop.call_soon_threadsafe(outgoing.put_nowait, None)

        async def generate():
            await text_ready.wait()
            # After cancellation, let the generator release its internal model state.
            async with synthesis_lock:
                if aborted.is_set() or not has_text:
                    outgoing.put_nowait(None)
                else:
                    await asyncio.to_thread(render)

        reader = asyncio.create_task(read_text())
        worker = asyncio.create_task(generate())
        try:
            while (packet := await outgoing.get()) is not None and not aborted.is_set():
                if isinstance(packet, Exception):
                    logger.error("Streaming TTS failed: %s", packet)
                    await socket.send_json({"type": "error"})
                    return
                await socket.send_bytes(packet)
            if not aborted.is_set():
                await socket.send_json({"type": "done"})
        except WebSocketDisconnect:
            pass
        finally:
            aborted.set()
            reader.cancel()
            incoming.put(None)
            await asyncio.gather(reader, worker, return_exceptions=True)

    return app


def load_cosyvoice(model_dir: Path, reference: Path) -> Synthesize:
    from cosyvoice.cli.cosyvoice import AutoModel

    model = AutoModel(model_dir=str(model_dir), fp16=True)
    if model.sample_rate != 24_000:
        raise ValueError("V3 expects 24 kHz PCM")
    initial_hop = model.model.token_hop_len

    def prepare_style(instructions: str):
        style = instructions or "语气自然。"
        prompt = f"You are a helpful assistant. 请用普通话，{style}<|endofprompt|>"
        if prompt not in model.frontend.spk2info:
            model.add_zero_shot_spk(prompt, str(reference), prompt)
        return prompt

    def synthesize(text: Generator[str, None, None], instructions: str):
        prompt = prepare_style(instructions)
        # The upstream streaming decoder grows the hop during playback.
        model.model.token_hop_len = initial_hop
        for result in model.inference_instruct2(
            text, prompt, str(reference), zero_shot_spk_id=prompt, stream=True, text_frontend=False,
        ):
            audio = result["tts_speech"].detach().cpu().numpy()
            yield (audio.clip(-1, 1) * 32767).astype("<i2").tobytes()

    # The warmed service is ready to start from the first text fragments.
    for style in ("", "语气温和体贴，语速自然。", "语气轻快，语速自然。",
                  "语气平和，语速自然。", "语气认真清晰，语速自然。"):
        prepare_style(style)
    for _ in synthesize((text for text in ("你好，", "请问今天想聊些什么？")), ""):
        pass
    return synthesize


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True, type=Path)
    parser.add_argument("--reference", required=True, type=Path)
    parser.add_argument("--port", type=int, default=8101)
    args = parser.parse_args()
    if not (args.model / "cosyvoice3.yaml").is_file() or not args.reference.is_file():
        parser.error("Supply local CosyVoice3 weights and a reference WAV")
    uvicorn.run(create_app(load_cosyvoice(args.model, args.reference)), host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
