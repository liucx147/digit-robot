"""Measure real browser playout on a shared 48 kHz PulseAudio device clock."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import time

import numpy as np


RATE = 48_000
FRAME = RATE // 100
THRESHOLD = 160
RTC_TRACE = """
window.v3AudioTrace = [];
const original = RTCPeerConnection.prototype.createDataChannel;
RTCPeerConnection.prototype.createDataChannel = function (...args) {
  const channel = original.apply(this, args);
  function note(raw, outgoing) {
    if (typeof raw !== 'string' || !raw.startsWith('{')) return;
    let message;
    try { message = JSON.parse(raw); } catch { return; }
    const data = message.data ?? {};
    if (message.label !== 'rtvi-ai') return;
    let kind = message.type;
    if (kind === 'server-message') kind = data.type;
    if (outgoing && kind === 'client-message') kind = data.t;
    if (['user-transcription','expression.ready','audio.expect','audio.started',
         'audio.ready','turn.cancelled','bot-tts-text','bot-started-speaking',
         'bot-stopped-speaking','metrics'].includes(kind)) {
      window.v3AudioTrace.push({type: kind, milliseconds: performance.now(),
        final: data.final ?? null,
        ...(kind === 'metrics' ? {ttfb: data.ttfb, processing: data.processing} : {})});
    }
  }
  channel.addEventListener('message', event => note(event.data, false));
  const oldSend = channel.send;
  channel.send = function (payload) { note(payload, true); return oldSend.call(this, payload); };
  return channel;
};
"""


def play(sink, source):
    subprocess.run(["paplay", f"--device={sink}", str(source)], check=True, timeout=25)


def read_capture(path, first=0):
    size = path.stat().st_size
    with path.open("rb") as file:
        file.seek(first * 4)
        data = file.read(max(0, size - first * 4) // 4 * 4)
    return np.frombuffer(data, dtype="<i2").reshape(-1, 2)


def audible_windows(channel):
    count = len(channel) // FRAME
    frames = channel[:count * FRAME].astype(np.float32).reshape(count, FRAME)
    return np.flatnonzero(np.sqrt(np.mean(frames * frames, axis=1)) > THRESHOLD)


def first_sample(channel, window):
    first = window * FRAME
    samples = channel[first:first + FRAME].astype(np.int32)
    offsets = np.flatnonzero(np.abs(samples) > THRESHOLD)
    return int(first + offsets[0]) if offsets.size else int(first)


def last_sample(channel, window):
    start = window * FRAME
    samples = channel[start:start + FRAME].astype(np.int32)
    offsets = np.flatnonzero(np.abs(samples) > THRESHOLD)
    return int(start + offsets[-1]) if offsets.size else int(start)


def calibration(output, fixture):
    log = output / "calibration.pcm"
    with log.open("wb") as file:
        process = capture(file)
        try:
            time.sleep(0.35)
            play("v3_reference", fixture)
            time.sleep(0.35)
            play("v3_speaker", fixture)
            time.sleep(0.35)
        finally:
            process.terminate()
            process.wait(timeout=5)
    record = read_capture(log)
    left, right = (audible_windows(record[:, index]) for index in (0, 1))
    if not left.size or not right.size or left[-1] >= right[0]:
        raise RuntimeError("The reference and speaker channels are not isolated")
    overlap = (set(left) & set(right))
    if overlap:
        raise RuntimeError(f"Detected cross-channel signal in {len(overlap)} windows")
    print(f"Calibrated separate reference and speaker channels ({RATE} Hz)", flush=True)


def capture(file):
    return subprocess.Popen(
        ["parec", "--raw", "--format=s16le", f"--rate={RATE}", "--channels=2",
         "--device=v3_duplex.monitor", "--latency-msec=20"],
        stdout=file,
    )


def round_trip(capture_file, fixture, timeout, page):
    first = capture_file.stat().st_size // 4
    play("v3_reference", fixture)
    deadline = time.monotonic() + timeout
    last_input = None
    first_output = None
    early_output = False
    while time.monotonic() < deadline:
        result = read_capture(capture_file, first)
        input_windows = audible_windows(result[:, 0])
        if input_windows.size:
            last_input = last_sample(result[:, 0], int(input_windows[-1]))
            output_windows = audible_windows(result[:, 1])
            during_input = output_windows[(output_windows >= input_windows[0])
                                          & ((output_windows + 1) * FRAME <= last_input)]
            early_output = bool(np.any(np.diff(during_input) == 1))
            eligible = output_windows[output_windows * FRAME > last_input]
            sustained = eligible[:-1][np.diff(eligible) == 1]
            if sustained.size:
                first_output = first_sample(result[:, 1], int(sustained[0]))
                if (len(result) - ((eligible[-1] + 1) * FRAME) >= RATE * 0.65
                        and page.evaluate("window.v3AudioTrace.some(e => e.type === 'bot-stopped-speaking')")):
                    break
        time.sleep(0.06)
    return {
        "last_input_sample": first + last_input if last_input is not None else None,
        "first_output_sample": first + first_output if first_output is not None and not early_output else None,
        "early_output": early_output,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="http://127.0.0.1:8093")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--rounds", type=int, default=20)
    parser.add_argument("--warmup", type=int, default=0)
    parser.add_argument("--session-rounds", type=int, default=20)
    parser.add_argument("--profile")
    parser.add_argument("--timeout", type=float, default=12)
    parser.add_argument("--chromium", type=Path)
    parser.add_argument("--calibrate-only", action="store_true")
    parser.add_argument("fixtures", nargs="+", type=Path)
    args = parser.parse_args()
    if args.rounds < 1 or args.warmup < 0 or args.session_rounds < 1:
        parser.error("Check the round and warm-up counts")
    if not os.environ.get("PULSE_SERVER"):
        parser.error("Point PULSE_SERVER to the isolated benchmark server")
    args.out.mkdir(parents=True, exist_ok=True)
    calibration(args.out, args.fixtures[0])
    if args.calibrate_only:
        return
    from playwright.sync_api import sync_playwright

    raw = args.out / "client-playout.pcm"
    output = args.out / "annotated-capture.json"
    annotated = {
        "sample_rate": RATE, "rounds": [], "warmup_rounds": [],
        "capture_method": "Chromium final playback at a two-channel PulseAudio device monitor",
        "environment": "Same 5090 host, virtual audio device",
    }
    with sync_playwright() as playwright, raw.open("wb") as record:
        capture_process = capture(record)
        browser = None
        try:
            options = {"executable_path": args.chromium} if args.chromium else {}
            browser = playwright.chromium.launch(
                headless=True, ignore_default_args=["--mute-audio"],
                args=["--enable-unsafe-swiftshader", "--use-angle=swiftshader"],
                **options,
            )
            annotated["browser"] = browser.version
            page = None
            for index in range(args.warmup + args.rounds):
                if page is None or index % args.session_rounds == 0 or not page.locator("#disconnect").is_enabled():
                    if page is not None:
                        if page.locator("#disconnect").is_enabled():
                            page.locator("#disconnect").click()
                        page.close()
                    page = browser.new_page(permissions=["microphone"])
                    page.add_init_script(RTC_TRACE)
                    page.goto(args.base, wait_until="networkidle")
                    if args.profile:
                        page.locator("#profiles > summary").click()
                        page.locator("#profile").select_option(value=args.profile)
                    page.get_by_role("button", name="连接", exact=True).click()
                    page.locator("#status", has_text="已连接").wait_for(timeout=18_000)
                    page.locator("#avatar-status", has_text="本地头像已就绪").wait_for(timeout=15_000)
                    page.locator("#microphone").click()
                    page.locator('#microphone[aria-pressed="true"]').wait_for(timeout=10_000)
                    time.sleep(0.8)
                page.evaluate("window.v3AudioTrace.length = 0")
                fixture = args.fixtures[index % len(args.fixtures)]
                row = round_trip(raw, fixture, args.timeout, page)
                row.update(utterance_id=f"bench-{index + 1:04d}", fixture=fixture.name)
                events = page.evaluate("window.v3AudioTrace.slice()")
                row["browser_events"] = events
                finals = [event["milliseconds"] for event in events if event.get("final") is True]
                row["final_transcriptions"] = len(finals)
                if len(finals) != 1 or not any(event["type"] == "audio.started"
                                               and event["milliseconds"] >= finals[0] for event in events):
                    row["first_output_sample"] = None
                warmup = index < args.warmup
                annotated["warmup_rounds" if warmup else "rounds"].append(row)
                output.write_text(json.dumps(annotated, ensure_ascii=False, indent=2), encoding="utf-8")
                start, end = row["last_input_sample"], row["first_output_sample"]
                elapsed = 1000 * (end - start) / RATE if start is not None and end is not None else None
                round_number = index + 1 if warmup else index + 1 - args.warmup
                print(json.dumps({"round": round_number, "warmup": warmup, "latency_ms": elapsed}), flush=True)
                if elapsed is None or not any(event["type"] == "bot-stopped-speaking" for event in events):
                    if page.locator("#stop").is_enabled():
                        page.locator("#stop").click()
                    time.sleep(0.9)
                else:
                    time.sleep(0.3)
            if page is not None and page.locator("#disconnect").is_enabled():
                page.locator("#disconnect").click()
        finally:
            if browser is not None:
                browser.close()
            capture_process.terminate()
            capture_process.wait(timeout=5)


if __name__ == "__main__":
    main()
