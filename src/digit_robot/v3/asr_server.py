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

from .asr_segments import BYTES_PER_SECOND, MAX_TURN_SECONDS, SAMPLE_RATE, SegmentedASR


def create_app(
    model_path: Path, *, chunk_seconds: float, gpu_memory: float,
    language: str | None = "Chinese", context: str = "",
) -> FastAPI:
    if not model_path.joinpath("config.json").is_file():
        raise ValueError("A complete local Qwen3-ASR model directory is required")
    if not 0.08 <= chunk_seconds <= 2:
        raise ValueError("ASR chunks must be 0.08 to 2 seconds")
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ.setdefault("VLLM_NO_USAGE_STATS", "1")
    busy = asyncio.Lock()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        from qwen_asr import Qwen3ASRModel

        model = Qwen3ASRModel.LLM(
            model=str(model_path.resolve()), gpu_memory_utilization=gpu_memory,
            max_model_len=2048, max_num_seqs=1, max_new_tokens=128,
        )
        warm = model.init_streaming_state(language=language, context=context, chunk_size_sec=chunk_seconds)
        model.streaming_transcribe(np.zeros(int(SAMPLE_RATE * chunk_seconds) + 1, np.float32), warm)
        app.state.model = model
        yield

    app = FastAPI(lifespan=lifespan)

    @app.get("/health")
    def health():
        return {"status": "ready", "sample_rate": SAMPLE_RATE, "chunk_seconds": chunk_seconds}

    @app.websocket("/stream")
    async def stream(socket: WebSocket):
        if busy.locked():
            await socket.close(code=1013)
            return
        async with busy:
            await socket.accept()
            model = app.state.model
            state = None
            stream_id = 0
            bytes_received = 0
            last_partial = ""
            try:
                while True:
                    event = await socket.receive()
                    if event["type"] == "websocket.disconnect":
                        return
                    pcm = event.get("bytes")
                    if pcm is not None:
                        if state is None or len(pcm) % 2 or len(pcm) > BYTES_PER_SECOND:
                            await socket.close(code=1003)
                            return
                        bytes_received += len(pcm)
                        if bytes_received > MAX_TURN_SECONDS * BYTES_PER_SECOND:
                            await socket.close(code=1009)
                            return
                        partial = await asyncio.to_thread(state.feed, pcm)
                        if partial and partial != last_partial:
                            last_partial = partial
                            await socket.send_json(
                                {"type": "partial", "stream": stream_id, "text": last_partial}
                            )
                        continue

                    try:
                        command = json.loads(event.get("text") or "")
                        kind = command["type"]
                        if kind == "start":
                            stream_id = int(command["stream"])
                            state = SegmentedASR(
                                model, language=language, context=context, chunk_seconds=chunk_seconds,
                            )
                            bytes_received = 0
                            last_partial = ""
                        elif kind == "reset":
                            state = None
                        elif kind == "final" and state is not None:
                            text, raw_segments = await asyncio.to_thread(state.finalize)
                            await socket.send_json({
                                "type": "final", "stream": stream_id,
                                "sequence": int(command["sequence"]), "text": text,
                                "raw_segments": raw_segments, "audio_samples": bytes_received // 2,
                            })
                        else:
                            raise ValueError("Unknown or out-of-order STT command")
                    except (KeyError, TypeError, ValueError):
                        await socket.close(code=1003)
                        return
            except WebSocketDisconnect:
                return

    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8092)
    parser.add_argument("--chunk-seconds", type=float, default=0.24)
    parser.add_argument("--gpu-memory", type=float, default=0.16)
    parser.add_argument("--language", choices=["Chinese", "auto"], default="Chinese")
    parser.add_argument("--context-file", type=Path, help="Optional local UTF-8 ASR context or domain terms")
    args = parser.parse_args()
    context = args.context_file.read_text(encoding="utf-8-sig").strip() if args.context_file else ""
    if len(context) > 512:
        parser.error("ASR context must be at most 512 characters")
    uvicorn.run(
        create_app(
            args.model, chunk_seconds=args.chunk_seconds, gpu_memory=args.gpu_memory,
            language=None if args.language == "auto" else args.language, context=context,
        ),
        host="127.0.0.1", port=args.port, ws_max_size=65_536,
    )


if __name__ == "__main__":
    main()
