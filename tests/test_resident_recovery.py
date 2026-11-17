"""A cancelled worker that never acknowledges must not disable the next turn."""
import json
import sys
import time
from pathlib import Path
from threading import Event, Timer

import pytest

from digit_robot.resident import ResidentWorker
from digit_robot.voice import VoiceError

ROOT = Path(__file__).resolve().parents[1]

WEDGED = """
import json, sys, time
print(json.dumps({"event": "ready", "role": "fake", "pid": 0, "load_count": 1}), flush=True)
for line in sys.stdin:
    request = json.loads(line)
    if request.get("op") != "call":
        continue
    print(json.dumps({"id": request["id"], "event": "text", "text": "x"}), flush=True)
    time.sleep(60)
"""

COOPERATIVE = """
import json, sys
print(json.dumps({"event": "ready", "role": "fake", "pid": 0, "load_count": 1}), flush=True)
for line in sys.stdin:
    request = json.loads(line)
    operation, request_id = request.get("op"), request.get("id")
    if operation == "call":
        print(json.dumps({"id": request_id, "event": "text", "text": "x"}), flush=True)
    elif operation == "cancel":
        print(json.dumps({"id": request_id, "event": "done"}), flush=True)
"""


def worker(tmp_path: Path, source: str, grace: float = .3) -> ResidentWorker:
    script = tmp_path / 'fake_worker.py'
    script.write_text(source, encoding='utf-8')
    return ResidentWorker([sys.executable, str(script)], ROOT, tmp_path / 'logs', 5,
                          cancel_grace_seconds=grace)


def turn(worker: ResidentWorker, cancel_after: float) -> list[str]:
    cancel = Event()
    timer = Timer(cancel_after, cancel.set)
    timer.start()
    events: list[str] = []
    try:
        for value in worker.stream({'messages': []}, cancel):
            events.append(value['event'])
    finally:
        timer.cancel()
    return events


def test_unacked_cancel_marks_worker_unhealthy(tmp_path: Path) -> None:
    current = worker(tmp_path, WEDGED)
    try:
        with pytest.raises(VoiceError) as failure:
            turn(current, .2)
        assert failure.value.status == 409
        assert current.unhealthy is True
    finally:
        current.close(force=True)


def test_cooperative_cancel_stays_healthy(tmp_path: Path) -> None:
    current = worker(tmp_path, COOPERATIVE)
    try:
        with pytest.raises(VoiceError):
            turn(current, .2)
        assert current.unhealthy is False
    finally:
        current.close(force=True)


def test_cancel_releases_the_serial_slot_even_when_worker_is_wedged(tmp_path: Path) -> None:
    current = worker(tmp_path, WEDGED)
    try:
        with pytest.raises(VoiceError):
            turn(current, .2)
        # The second turn must fail on its own cancel, not block on a leaked serial slot.
        with pytest.raises(VoiceError):
            turn(current, .2)
    finally:
        current.close(force=True)


def test_replacement_worker_answers_again(tmp_path: Path) -> None:
    wedged = worker(tmp_path, WEDGED)
    with pytest.raises(VoiceError):
        turn(wedged, .2)
    assert wedged.unhealthy is True
    wedged.close(force=True)

    replacement = worker(tmp_path, COOPERATIVE)
    try:
        stream = replacement.stream({'messages': []}, Event())
        try:
            assert next(stream)['event'] == 'text'
        finally:
            stream.close()
    finally:
        replacement.close(force=True)


def test_stale_serial_slot_marks_worker_unhealthy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import digit_robot.resident as resident

    monkeypatch.setattr(resident, 'SLOW_ADMISSION_SECONDS', .2)
    current = worker(tmp_path, COOPERATIVE)
    current.serial.acquire()  # a leaked turn still holding the slot
    try:
        with pytest.raises(VoiceError):
            turn(current, .5)
        assert current.unhealthy is True
    finally:
        current.serial.release()
        current.close(force=True)


def test_trace_records_stages_without_content(tmp_path: Path) -> None:
    current = worker(tmp_path, COOPERATIVE)
    try:
        with pytest.raises(VoiceError):
            turn(current, .2)
    finally:
        current.close(force=True)
    rows = [json.loads(line) for line in (tmp_path / 'logs' / 'worker-trace.jsonl').read_text(encoding='utf-8').splitlines()]
    events = [row['event'] for row in rows]
    assert 'admission' in events
    assert 'call_sent' in events
    assert 'cancel_acked' in events
    assert 'released' in events
    for row in rows:
        assert not {'text', 'messages', 'reply', 'payload'} & row.keys()


def test_resident_models_reloads_a_wedged_worker_and_next_turn_succeeds(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import digit_robot.resident as resident
    from digit_robot.process_models import RuntimeConfig

    script = tmp_path / 'moded_worker.py'
    script.write_text("""
import json, sys, time
mode = sys.argv[1]
print(json.dumps({"event": "ready", "role": "fake", "pid": 0, "load_count": 1}), flush=True)
for line in sys.stdin:
    request = json.loads(line)
    operation, request_id = request.get("op"), request.get("id")
    if operation == "call":
        print(json.dumps({"id": request_id, "event": "text", "text": "x"}), flush=True)
        if mode == "fast":
            print(json.dumps({"id": request_id, "event": "done"}), flush=True)
        elif mode == "wedged":
            time.sleep(60)
    elif operation == "cancel" and mode == "cooperative":
        print(json.dumps({"id": request_id, "event": "done"}), flush=True)
    elif operation == "shutdown":
        break
""", encoding='utf-8')

    created: dict[str, int] = {}

    def fake_worker(command, root, logs, timeout, **kwargs):
        role = command[command.index('--role') + 1]
        created[role] = created.get(role, 0) + 1
        mode = 'wedged' if role == 'llm' and created[role] == 1 else 'fast'
        return ResidentWorker([sys.executable, str(script), mode], root, logs, timeout,
                              cancel_grace_seconds=.3)

    monkeypatch.setattr(resident, 'ResidentWorker', fake_worker)
    config = RuntimeConfig(Path.cwd(), sys.executable, sys.executable, sys.executable,
                           'llm', 'asr', 'tts', 5)
    models = resident.ResidentModels(config, tmp_path / 'logs')
    try:
        wedged = models.workers['llm']
        cancel = Event()
        timer = Timer(.2, cancel.set)
        timer.start()
        with pytest.raises(VoiceError):
            for _ in models.stream_reply([{'role': 'system', 'content': 's'}, {'role': 'user', 'content': 'u'}], cancel):
                pass
        timer.cancel()
        assert wedged.unhealthy is True

        recovered = models._active_worker('llm')
        assert recovered is not wedged
        assert models.restart_counts['llm'] == 1

        events = list(recovered.stream({'messages': [], 'stream': True}, Event()))
        assert [value['event'] for value in events] == ['text']
    finally:
        models.close()


FAST = """
import json, sys
print(json.dumps({"event": "ready", "role": "fake", "pid": 0, "load_count": 1}), flush=True)
for line in sys.stdin:
    request = json.loads(line)
    operation, request_id = request.get("op"), request.get("id")
    if operation == "call":
        print(json.dumps({"id": request_id, "event": "text", "text": "x"}), flush=True)
        print(json.dumps({"id": request_id, "event": "done"}), flush=True)
    elif operation == "shutdown":
        break
"""


def test_watchdog_restarts_a_dead_worker_without_a_request(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import digit_robot.resident as resident
    from digit_robot.process_models import RuntimeConfig

    script = tmp_path / 'fast_worker.py'
    script.write_text(FAST, encoding='utf-8')

    def fake_worker(command, root, logs, timeout, **kwargs):
        return ResidentWorker([sys.executable, str(script)], root, logs, timeout,
                              cancel_grace_seconds=.3)

    monkeypatch.setattr(resident, 'ResidentWorker', fake_worker)
    config = RuntimeConfig(Path.cwd(), sys.executable, sys.executable, sys.executable,
                           'llm', 'asr', 'tts', 5)
    models = resident.ResidentModels(config, tmp_path / 'logs',
                                     recovery_interval_seconds=.1,
                                     restart_limit=3, restart_window_seconds=5)
    try:
        old = models.workers['llm']
        old.process.kill()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and models.restart_counts['llm'] == 0:
            time.sleep(.05)
        assert models.restart_counts['llm'] == 1
        assert models.workers['llm'] is not old
        assert models.workers['llm'].process.poll() is None
    finally:
        models.close()


def test_restart_limiter_blocks_a_storm() -> None:
    import digit_robot.resident as resident

    models = object.__new__(resident.ResidentModels)
    models.restart_window = {'llm': []}
    models.restart_limit = 2
    models.restart_window_seconds = 60
    assert models._may_restart('llm') is True
    models._note_restart('llm')
    models._note_restart('llm')
    assert models._may_restart('llm') is False
