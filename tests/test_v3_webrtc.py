"""Browser-to-Pipecat smoke tests with explicit model doubles."""

import importlib.util
import math
import os
import socket
import struct
import threading
import time
import wave
from contextlib import contextmanager
from pathlib import Path

import pytest


WEB = Path(__file__).resolve().parents[1] / "web"
pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("pipecat") is None
    or importlib.util.find_spec("playwright") is None
    or not (WEB / "dist" / "v3-sdk.js").exists(),
    reason="requires V3 runtime, Playwright and the built V3 browser SDK",
)


@contextmanager
def listening(app):
    import uvicorn

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=2))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 8
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    raise RuntimeError("The test server failed to start")
                time.sleep(0.02)
            yield port
        finally:
            server.should_exit = True
            thread.join(timeout=8)


@pytest.mark.parametrize("input_mode,avatar_available", [("text", True), ("microphone", True), ("text", False)])
def test_browser_generates_web_rtc_audio(input_mode, avatar_available, tmp_path):
    import asyncio
    import json

    from fastapi import FastAPI, WebSocket
    from fastapi.responses import StreamingResponse
    from playwright.sync_api import expect, sync_playwright

    from digit_robot.v3.server import V3Settings, create_app

    models = FastAPI()

    @models.get("/health")
    @models.get("/v1/models")
    async def healthy():
        return {"status": "ready"}

    @models.websocket("/stream")
    async def asr(socket: WebSocket):
        await socket.accept()
        stream_id = None
        partial_sent = False
        while True:
            event = await socket.receive()
            if event["type"] == "websocket.disconnect":
                return
            if event.get("bytes") is not None:
                if not partial_sent and stream_id is not None:
                    await socket.send_json({"type": "partial", "stream": stream_id, "text": "你"})
                    partial_sent = True
                continue
            command = json.loads(event["text"])
            if command["type"] == "start":
                stream_id = command["stream"]
                partial_sent = False
            elif command["type"] == "final":
                await socket.send_json({
                    "type": "final", "stream": stream_id,
                    "sequence": command["sequence"], "text": "你好。",
                })

    @models.post("/v1/chat/completions")
    async def llm():
        return StreamingResponse(
            [
                'data: {"choices":[{"delta":{"content":"你好。"},"index":0}]}\n\n',
                'data: {"choices":[{"delta":{},"index":0,"finish_reason":"stop"}]}\n\n',
                "data: [DONE]\n\n",
            ],
            media_type="text/event-stream",
        )

    @models.post("/v1/audio/speech")
    async def tts():
        pcm = b"".join(struct.pack("<h", round(7000 * math.sin(i * math.pi / 36))) for i in range(960))

        async def chunks():
            for _ in range(16):
                yield pcm
                await asyncio.sleep(0.02)

        return StreamingResponse(chunks(), media_type="audio/pcm")

    with listening(models) as model_port:
        base = f"http://127.0.0.1:{model_port}"
        settings = V3Settings(
            asr_url=f"ws://127.0.0.1:{model_port}/stream", llm_url=base + "/v1", tts_url=base,
        )
        with listening(create_app(settings, web_dir=WEB)) as port, sync_playwright() as p:
            options = {}
            if input_mode == "microphone":
                fixture = tmp_path / "microphone.wav"
                with wave.open(str(WEB / "assets" / "nihao-cc0.wav"), "rb") as source:
                    with wave.open(str(fixture), "wb") as target:
                        target.setparams(source.getparams())
                        second = bytes(source.getframerate() * source.getsampwidth() * source.getnchannels())
                        target.writeframes(second + source.readframes(source.getnframes()) + second * 4)
                options["args"] = [
                    "--use-fake-device-for-media-stream",
                    f"--use-file-for-fake-audio-capture={fixture}",
                ]
            if executable := os.getenv("V3_CHROME"):
                options["executable_path"] = executable
            args = options.setdefault("args", [])
            if "--use-fake-device-for-media-stream" not in args:
                args.append("--use-fake-device-for-media-stream")
            args.extend(["--use-angle=swiftshader", "--enable-unsafe-swiftshader"])
            browser = p.chromium.launch(headless=True, **options)
            try:
                page = browser.new_page(permissions=["microphone"] if input_mode == "microphone" else [])
                if not avatar_available:
                    page.route("**/assets/avatar-manifest.json", lambda route: route.abort())
                page.add_init_script("""
                  window.receivedSpeech = false;
                  const Peer = RTCPeerConnection;
                  window.RTCPeerConnection = class extends Peer {
                    constructor(...args) {
                      super(...args);
                      window.testPeer = this;
                    }
                  };
                  const createAnalyser = AudioContext.prototype.createAnalyser;
                  AudioContext.prototype.createAnalyser = function () {
                    window.testAudioContext = this;
                    const analyser = createAnalyser.call(this);
                    const buffer = new Float32Array(512);
                    const check = () => {
                      analyser.getFloatTimeDomainData(buffer);
                      if (buffer.some(sample => Math.abs(sample) > 0.01)) window.receivedSpeech = true;
                      else setTimeout(check, 10);
                    };
                    setTimeout(check, 10);
                    return analyser;
                  };
                """)
                page.goto(f"http://127.0.0.1:{port}/")
                page.get_by_role("button", name="连接", exact=True).click()
                expect(page.locator("#status")).to_contain_text("已连接", timeout=18000)
                avatar_status = "本地头像已就绪" if avatar_available else "本地头像不可用"
                expect(page.locator("#avatar-status")).to_contain_text(avatar_status, timeout=8000)
                if input_mode == "microphone":
                    page.get_by_role("button", name="打开麦克风", exact=True).click()
                    expect(page.locator("#transcript")).to_contain_text("你好。", timeout=15000)
                else:
                    page.get_by_label("发送文字").fill("请打个招呼")
                    page.get_by_role("button", name="发送", exact=True).click()
                expect(page.locator("#reply")).to_contain_text("你好", timeout=16000)
                try:
                    page.wait_for_function("window.receivedSpeech", timeout=8000)
                except Exception as error:
                    observed = page.evaluate("""async () => {
                      const audio = document.getElementById('voice-audio');
                      const track = audio.srcObject?.getAudioTracks()[0];
                      const stats = await window.testPeer?.getStats();
                      return {
                        paused: audio.paused, time: audio.currentTime,
                        state: window.testAudioContext?.state, track: track?.readyState,
                        muted: track?.muted,
                        rtp: [...(stats?.values() || [])].filter(item => item.kind === 'audio' &&
                          item.type === 'inbound-rtp').map(item => ({
                            packets: item.packetsReceived, energy: item.totalAudioEnergy,
                            samples: item.totalSamplesReceived,
                          })),
                      };
                    }""")
                    raise AssertionError(f"Browser audio was silent: {observed}") from error
                page.get_by_role("button", name="断开", exact=True).click()
                expect(page.locator("#status")).to_contain_text("已断开")
            finally:
                browser.close()
