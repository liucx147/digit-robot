"""Browser-to-Pipecat smoke tests with explicit model doubles."""

import importlib.util
import math
import os
import socket
import struct
import threading
import time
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


@pytest.mark.parametrize("input_mode,avatar_available", [
    ("text", True), ("microphone", True), ("long", True), ("text", False), ("dialogue", True),
    ("long_text", True),
])
def test_browser_generates_web_rtc_audio(input_mode, avatar_available, monkeypatch):
    import asyncio
    import json

    from fastapi import FastAPI, Request, WebSocket
    from fastapi.responses import StreamingResponse
    from playwright.sync_api import expect, sync_playwright

    from digit_robot.v3.server import V3Settings, create_app

    if input_mode == "microphone":
        from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import LocalSmartTurnAnalyzerV3

        # This wiring test needs a confirmed end, regardless of how the model
        # classifies the short prerecorded greeting.
        monkeypatch.setattr(
            LocalSmartTurnAnalyzerV3, "_predict_endpoint",
            lambda *_: {"probability": 1.0, "prediction": 1},
        )

    models = FastAPI()
    final_seen = threading.Event()
    heard_second_phrase = threading.Event()
    llm_messages = []
    tts_requests = []
    final_text = (
        "我在做面向访客的语音导览。展厅背景噪声很大，怎么采集测试录音？"
        "我只有一个小时，想分别测试人声和风机干扰。请根据这些限制给一个能直接执行的安排。"
        if input_mode in ("long", "long_text") else "你好。"
    )
    dialogue = [
        "我正在研究资源受限环境下的语音交互模型压缩与推理优化。",
        "我现在使用 Qwen3-ASR 和 Qwen3-TTS。",
        "我希望降低端侧推理延迟，同时提高长语句识别准确率。",
        "你觉得我现在最应该优先优化哪个部分？",
    ]
    second_transcript = "请接着讲下一段。"

    @models.get("/health")
    @models.get("/v1/models")
    async def healthy():
        return {"status": "ready"}

    @models.websocket("/stream")
    async def asr(socket: WebSocket):
        await socket.accept()
        stream_id = None
        partial_sent = False
        last_audible_at = None
        while True:
            event = await socket.receive()
            if event["type"] == "websocket.disconnect":
                return
            if (pcm := event.get("bytes")) is not None:
                if stream_id is not None and any(abs(sample) > 450 for (sample,) in struct.iter_unpack("<h", pcm)):
                    now = time.monotonic()
                    if last_audible_at is not None and now - last_audible_at >= 1.0:
                        heard_second_phrase.set()
                    last_audible_at = now
                    if not partial_sent:
                        await socket.send_json({"type": "partial", "stream": stream_id, "text": "你"})
                        partial_sent = True
                continue
            command = json.loads(event["text"])
            if command["type"] == "start":
                stream_id = command["stream"]
                partial_sent = False
            elif command["type"] == "final":
                text = second_transcript if input_mode == "microphone" and final_seen.is_set() else final_text
                final_seen.set()
                await socket.send_json({
                    "type": "final", "stream": stream_id,
                    "sequence": command["sequence"], "text": text,
                })

    @models.post("/v1/chat/completions")
    async def llm(request: Request):
        llm_messages.append((await request.json())["messages"])
        if input_mode == "dialogue":
            emotion = '["sadness","gentle",0.8]' if len(llm_messages) == 1 else '["happiness","cheerful",0.8]'
            parts = [emotion + "\n", f"你好，第{len(llm_messages)}轮。", "我们接着聊。"]
        else:
            parts = ["你好。"]
        events = [{"choices": [{"delta": {"content": part}, "index": 0}]} for part in parts]
        return StreamingResponse(
            [
                *(f"data: {json.dumps(event, ensure_ascii=False)}\n\n" for event in events),
                'data: {"choices":[{"delta":{},"index":0,"finish_reason":"stop"}]}\n\n',
                "data: [DONE]\n\n",
            ],
            media_type="text/event-stream",
        )

    @models.post("/v1/audio/speech")
    async def tts(request: Request):
        tts_requests.append(await request.json())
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
            options = {"args": [
                "--use-fake-device-for-media-stream",
                "--autoplay-policy=no-user-gesture-required",
                "--use-angle=swiftshader",
                "--enable-unsafe-swiftshader",
            ]}
            if executable := os.getenv("V3_CHROME"):
                options["executable_path"] = executable
            browser = p.chromium.launch(headless=True, **options)
            try:
                page = browser.new_page(permissions=["microphone"] if input_mode in ("microphone", "long") else [])
                if not avatar_available:
                    page.route("**/assets/avatar-lan-manifest.json", lambda route: route.abort())
                if input_mode in ("microphone", "long"):
                    # Deliver real speech over the browser's RTP audio track. Starting it
                    # on demand avoids fake-device file playback racing mic enable.
                    page.add_init_script("""
                      const originalMic = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
                      navigator.mediaDevices.getUserMedia = async constraints => {
                        if (!constraints.audio || constraints.video) return originalMic(constraints);
                        const context = new AudioContext();
                        const destination = context.createMediaStreamDestination();
                        window.playTestSpeech = async repeats => {
                          const audio = await fetch('/assets/nihao-cc0.wav');
                          const buffer = await context.decodeAudioData(await audio.arrayBuffer());
                          await context.resume();
                          const start = context.currentTime + 0.25;
                          let lastSource;
                          for (let index = 0; index < repeats; index++) {
                            const source = context.createBufferSource();
                            source.buffer = buffer;
                            source.connect(destination);
                            source.start(start + index * (buffer.duration + 2));
                            lastSource = source;
                          }
                          await new Promise(resolve => { lastSource.onended = resolve; });
                        };
                        return destination.stream;
                      };
                    """)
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
                if input_mode == "long":
                    page.get_by_text("语音选项", exact=True).click()
                    page.get_by_role("checkbox", name="长句录入", exact=False).check()
                page.get_by_role("button", name="连接", exact=True).click()
                expect(page.locator("#status")).to_contain_text("已连接", timeout=18000)
                if avatar_available:
                    expect(page.get_by_label("二维数字人半身立绘")).to_be_visible(timeout=8000)
                else:
                    expect(page.locator("#avatar-status")).to_contain_text("本地头像不可用", timeout=8000)
                if input_mode == "microphone":
                    expect(page.get_by_role("button", name="暂停麦克风", exact=True)).to_be_visible(timeout=8000)
                    page.wait_for_function("typeof window.playTestSpeech === 'function'")
                    page.evaluate("window.playTestSpeech(1)")
                    expect(page.locator("#transcript")).to_contain_text("你好。", timeout=15000)
                elif input_mode == "long":
                    page.get_by_role("button", name="开始长句", exact=True).click()
                    expect(page.get_by_role("button", name="结束长句", exact=True)).to_be_visible()
                    page.wait_for_function("typeof window.playTestSpeech === 'function'")
                    page.evaluate("window.playTestSpeech(2)")
                    expect(page.locator("#transcript")).to_contain_text("你", timeout=12000)
                    assert heard_second_phrase.wait(timeout=8)
                    assert not final_seen.is_set()
                    assert not llm_messages
                    page.get_by_role("button", name="结束长句", exact=True).click()
                    expect(page.locator("#transcript")).to_have_text(final_text, timeout=15000)
                    expect(page.get_by_role("button", name="开始长句", exact=True)).to_be_enabled()
                elif input_mode == "dialogue":
                    for index, utterance in enumerate(dialogue, start=1):
                        page.get_by_label("发送文字").fill(utterance)
                        page.get_by_role("button", name="发送", exact=True).click()
                        expect(page.locator("#reply")).to_have_text(f"你好，第{index}轮。我们接着聊。", timeout=16000)
                else:
                    page.get_by_label("发送文字").fill(final_text if input_mode == "long_text" else "请打个招呼")
                    page.get_by_role("button", name="发送", exact=True).click()
                expect(page.locator("#reply")).to_contain_text("你好", timeout=16000)
                messages = llm_messages[-1]
                system_text = next(message["content"] for message in messages if message["role"] == "system")
                user_text = next(message["content"] for message in reversed(messages) if message["role"] == "user")
                if input_mode == "dialogue":
                    assert len(llm_messages) == len(dialogue)
                    assert user_text == dialogue[-1]
                    for fact in ("资源受限", "Qwen3-ASR", "Qwen3-TTS", "端侧推理延迟", "长语句识别准确率"):
                        assert fact in system_text
                    assert [row["input"] for row in tts_requests] == [
                        f"你好，第{index}轮。我们接着聊。" for index in range(1, len(dialogue) + 1)
                    ]
                    assert {row["voice"] for row in tts_requests} == {"vivian"}
                    assert "温和" in tts_requests[0]["instructions"]
                    assert len({row["instructions"] for row in tts_requests}) == 1
                else:
                    assert user_text == ("请打个招呼" if input_mode == "text" else final_text)
                if input_mode in ("long", "long_text"):
                    assert "结合用户明确提到的具体信息" in system_text
                    assert "不超过8字" not in system_text
                else:
                    assert "不超过8字" in system_text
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
                if input_mode == "microphone":
                    page.get_by_role("button", name="暂停麦克风", exact=True).click()
                    expect(page.get_by_role("button", name="打开麦克风", exact=True)).to_be_visible()
                    page.get_by_role("button", name="打开麦克风", exact=True).click()
                    expect(page.get_by_role("button", name="暂停麦克风", exact=True)).to_be_visible(timeout=8000)
                    page.evaluate("window.playTestSpeech(1)")
                    expect(page.locator("#transcript")).to_have_text(
                        "你好。\n\n" + second_transcript, timeout=15000,
                    )
                page.get_by_role("button", name="断开", exact=True).click()
                expect(page.locator("#status")).to_contain_text("已断开")
            finally:
                browser.close()
