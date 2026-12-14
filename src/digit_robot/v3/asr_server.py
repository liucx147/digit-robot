"""Resident Qwen3-ASR service. Run in the qwen-asr[vllm] environment."""

import argparse
import asyncio
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path

import numpy as np
import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect


def create_app(model_path: Path, *, chunk_seconds: float, gpu_memory: float,
               max_streams: int = 1) -> FastAPI:
    if not model_path.joinpath("config.json").is_file():
        raise ValueError("A complete local Qwen3-ASR model directory is required")
    if not 0.08 <= chunk_seconds <= 2:
        raise ValueError("ASR chunks must be 0.08 to 2 seconds")
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ.setdefault("VLLM_NO_USAGE_STATS", "1")
    if not 1 <= max_streams <= 32:
        raise ValueError("ASR max streams must be between 1 and 32")
    slots = asyncio.Semaphore(max_streams)
    inference = asyncio.Lock()
    chunk_bytes = round(16_000 * chunk_seconds) * 2

    async def infer(method, *args, **kwargs):
        async with asyncio.timeout(3):
            await inference.acquire()
        try:
            task = asyncio.create_task(asyncio.to_thread(method, *args, **kwargs))
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                await asyncio.gather(task, return_exceptions=True)
                raise
        finally:
            inference.release()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        from qwen_asr import Qwen3ASRModel

        model = Qwen3ASRModel.LLM(
            model=str(model_path.resolve()), gpu_memory_utilization=gpu_memory,
            max_model_len=2048, max_num_seqs=1, max_new_tokens=128,
        )
        warm = model.init_streaming_state(language="Chinese", chunk_size_sec=chunk_seconds)
        model.streaming_transcribe(np.zeros(int(16_000 * chunk_seconds) + 1, np.float32), warm)
        app.state.model = model
        yield

    app = FastAPI(lifespan=lifespan)

    @app.get("/health")
    def health():
        return {"status": "ready", "sample_rate": 16_000, "chunk_seconds": chunk_seconds}

    @app.websocket("/stream")
    async def stream(socket: WebSocket):
        if slots.locked():
            await socket.close(code=1013)
            return
        async with slots:
            await socket.accept()
            model = app.state.model
            state = None
            stream_id = 0
            bytes_received = 0
            last_partial = ""
            pending_pcm = bytearray()
            try:
                while True:
                    event = await socket.receive()
                    if event["type"] == "websocket.disconnect":
                        return
                    pcm = event.get("bytes")
                    if pcm is not None:
                        if state is None or len(pcm) % 2 or len(pcm) > 32_000:
                            await socket.close(code=1003)
                            return
                        bytes_received += len(pcm)
                        if bytes_received > 60 * 32_000:
                            await socket.close(code=1009)
                            return
                        pending_pcm.extend(pcm)
                        if len(pending_pcm) < chunk_bytes:
                            continue
                        samples = np.frombuffer(pending_pcm, dtype="<i2").astype(np.float32) / 32768.0
                        pending_pcm.clear()
                        await infer(model.streaming_transcribe, samples, state)
                        if state.text and state.text != last_partial:
                            last_partial = state.text
                            await socket.send_json(
                                {"type": "partial", "stream": stream_id, "text": last_partial,
                                 "language": state.language}
                            )
                        continue

                    try:
                        command = json.loads(event.get("text") or "")
                        kind = command["type"]
                        if kind == "start":
                            stream_id = int(command["stream"])
                            language = {"zh": "Chinese", "en": "English", "auto": None}[
                                command.get("language", "zh")
                            ]
                            context = command.get("context", "")
                            if not isinstance(context, str) or len(context) > 256:
                                raise ValueError("Invalid STT terminology context")
                            state = await infer(
                                model.init_streaming_state, context=context, language=language,
                                chunk_size_sec=chunk_seconds,
                            )
                            bytes_received = 0
                            last_partial = ""
                            pending_pcm.clear()
                        elif kind == "reset":
                            state = None
                            pending_pcm.clear()
                        elif kind == "final" and state is not None:
                            if pending_pcm:
                                samples = np.frombuffer(pending_pcm, dtype="<i2").astype(np.float32) / 32768.0
                                pending_pcm.clear()
                                await infer(model.streaming_transcribe, samples, state)
                            await infer(model.finish_streaming_transcribe, state)
                            await socket.send_json({
                                "type": "final", "stream": stream_id,
                                "sequence": int(command["sequence"]), "text": state.text,
                                "language": state.language,
                            })
                        else:
                            raise ValueError("Unknown or out-of-order STT command")
                    except (KeyError, TypeError, ValueError):
                        await socket.close(code=1003)
                        return
            except WebSocketDisconnect:
                return
            except TimeoutError:
                await socket.close(code=1013)

    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8092)
    parser.add_argument("--chunk-seconds", type=float, default=0.24)
    parser.add_argument("--gpu-memory", type=float, default=0.16)
    parser.add_argument("--max-streams", type=int, default=1)
    args = parser.parse_args()
    uvicorn.run(
        create_app(args.model, chunk_seconds=args.chunk_seconds, gpu_memory=args.gpu_memory,
                   max_streams=args.max_streams),
        host="127.0.0.1", port=args.port, ws_max_size=65_536,
    )


if __name__ == "__main__":
    main()
