"""Bounded JSONL RPC to long-lived, separately installed model processes."""
import json
import os
from pathlib import Path
from queue import Empty, Queue
import subprocess
from threading import Event, Lock, Thread
import time
from typing import Any, Iterator
import uuid

from .process_models import RuntimeConfig
from .voice import VoiceError
from .dialogue import validate_answer


SLOW_ADMISSION_SECONDS = 5.0


class ResidentWorker:
    def __init__(self, command: list[str], root: Path, logs: Path, timeout: float,
                 cancel_grace_seconds: float = 10.0) -> None:
        logs.mkdir(parents=True, exist_ok=True)
        self.timeout = timeout
        self.cancel_grace_seconds = cancel_grace_seconds
        self.unhealthy = False
        self.calls: dict[str, Queue[dict[str, Any]]] = {}
        self.guard, self.writer, self.serial = Lock(), Lock(), Lock()
        self.trace_lock = Lock()
        self.trace_path = logs / 'worker-trace.jsonl'
        self.started_at = time.monotonic()
        self.startup: Queue[dict[str, Any]] = Queue()
        self.stderr = (logs / 'worker.stderr.log').open('a', encoding='utf-8')
        env = {**os.environ, 'PYTHONPATH': str(root / 'src'), 'PYTHONUTF8': '1',
               'HF_HUB_OFFLINE': '1', 'TRANSFORMERS_OFFLINE': '1', 'HF_DATASETS_OFFLINE': '1'}
        self.process = subprocess.Popen(command, cwd=root, env=env, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=self.stderr, text=True, encoding='utf-8', bufsize=1)
        Thread(target=self._read, daemon=True).start()
        try:
            self.ready = self.startup.get(timeout=timeout)
            if self.ready.get('event') != 'ready':
                raise VoiceError('worker_failed', '模型常驻进程启动失败，请查看worker日志', 502)
        except Exception:
            self.close()
            raise

    def _read(self) -> None:
        assert self.process.stdout
        try:
            for line in self.process.stdout:
                value = json.loads(line)
                if value.get('event') == 'ready':
                    self.startup.put(value)
                else:
                    with self.guard:
                        target = self.calls.get(value.get('id'))
                    if target is not None:
                        target.put(value)
        except (OSError, ValueError, AttributeError, TypeError):
            # The failure is delivered to all callers below; raw RPC is not logged.
            pass
        finally:
            self.unhealthy = True
            error = {'event': 'error', 'message': '模型常驻进程已退出'}
            self.startup.put(error)
            with self.guard:
                for target in self.calls.values():
                    target.put(error)

    def _send(self, value: dict[str, Any]) -> None:
        with self.writer:
            if self.process.poll() is not None:
                raise VoiceError('worker_failed', '模型常驻进程不可用', 502)
            assert self.process.stdin
            try:
                self.process.stdin.write(json.dumps(value, ensure_ascii=False) + '\n')
                self.process.stdin.flush()
            except (OSError, ValueError) as error:
                self.unhealthy = True
                raise VoiceError('worker_failed', '模型RPC通道不可用', 502) from error

    def _trace(self, event: str, **fields: Any) -> None:
        """Stage timings only; request IDs are opaque and no prompt/reply content is written."""
        try:
            with self.trace_lock:
                with self.trace_path.open('a', encoding='utf-8') as stream:
                    stream.write(json.dumps({'event': event, 'at_ms': round((time.monotonic() - self.started_at) * 1000, 3), **fields}, ensure_ascii=False) + '\n')
        except OSError:
            pass

    def _cancel_and_ack(self, request_id: str, inbox: Queue[dict[str, Any]]) -> bool:
        """Send cancel and wait for the worker's done. An unacked cancel means the worker is wedged."""
        try:
            self._send({'op': 'cancel', 'id': request_id})
            self._trace('cancel_sent', request=request_id)
        except (OSError, VoiceError):
            self.unhealthy = True
            self._trace('cancel_send_failed', request=request_id)
            return False
        deadline = time.monotonic() + self.cancel_grace_seconds
        while time.monotonic() < deadline:
            try:
                value = inbox.get(timeout=.05)
            except Empty:
                continue
            if value.get('event') == 'done':
                self._trace('cancel_acked', request=request_id)
                return True
            # Late text/result/error events are discarded; nothing is logged from them.
        self.unhealthy = True
        self._trace('cancel_unacked', request=request_id)
        return False

    def stream(self, payload: dict[str, Any], cancel: Event) -> Iterator[dict[str, Any]]:
        started = time.monotonic()
        while not self.serial.acquire(timeout=.05):
            waited = time.monotonic() - started
            if waited > SLOW_ADMISSION_SECONDS:
                # A single GPU turn holds this slot; a slot busy this long is stale.
                self.unhealthy = True
            if cancel.is_set() or waited > self.timeout:
                if not cancel.is_set():
                    self.unhealthy = True
                raise VoiceError('turn_cancelled' if cancel.is_set() else 'stage_timeout',
                                 '轮次已取消' if cancel.is_set() else '常驻模型阶段超时', 409 if cancel.is_set() else 504)
        self._trace('admission', wait_ms=round((time.monotonic() - started) * 1000, 3))
        try:
            request_id = str(uuid.uuid4())
            inbox: Queue[dict[str, Any]] = Queue()
            with self.guard:
                self.calls[request_id] = inbox
            finished = cancel_attempted = first_event = False
            try:
                self._send({'op': 'call', 'id': request_id, 'payload': payload})
                self._trace('call_sent', request=request_id)
                while True:
                    if cancel.is_set() or time.monotonic() - started > self.timeout:
                        if not cancel.is_set():
                            self.unhealthy = True
                        self._cancel_and_ack(request_id, inbox)
                        cancel_attempted = True
                        raise VoiceError('turn_cancelled' if cancel.is_set() else 'stage_timeout',
                                         '轮次已取消' if cancel.is_set() else '常驻模型阶段超时', 409 if cancel.is_set() else 504)
                    try:
                        value = inbox.get(timeout=.05)
                    except Empty:
                        continue
                    if value['event'] == 'done':
                        finished = True
                        self._trace('done', request=request_id)
                        return
                    if value['event'] == 'error':
                        raise VoiceError('worker_failed', value.get('message', '模型执行失败'), 502)
                    if not first_event:
                        first_event = True
                        self._trace('first_event', request=request_id, kind=value['event'])
                    yield value
            finally:
                # A closed consumer (GeneratorExit) also has to release the worker, not just the lock.
                if not finished and not cancel_attempted:
                    self._cancel_and_ack(request_id, inbox)
                with self.guard:
                    self.calls.pop(request_id, None)
                self._trace('released', request=request_id, unhealthy=self.unhealthy)
        finally:
            self.serial.release()

    def close(self, *, force: bool = False) -> None:
        if self.process.poll() is None:
            try:
                if force:
                    self.process.kill()
                else:
                    self._send({'op': 'shutdown'})
                self.process.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired, VoiceError):
                self.process.kill()
                self.process.wait()
        self.stderr.close()

    def __enter__(self) -> 'ResidentWorker':
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()


class ResidentModels:
    def __init__(self, config: RuntimeConfig, logs: Path, tts_workers: int = 1, *,
                 recovery_interval_seconds: float = 10.0, restart_limit: int = 3,
                 restart_window_seconds: float = 60.0) -> None:
        if tts_workers not in (1, 2):
            raise ValueError('TTS worker count must be one or two')
        self.config = config
        self.logs = logs
        self.recovery_lock = Lock()
        self.recovery_stop = Event()
        self.recovery_interval = recovery_interval_seconds
        self.restart_limit = restart_limit
        self.restart_window_seconds = restart_window_seconds
        self.restart_window: dict[str, list[float]] = {}
        self.recovery_thread: Thread | None = None
        self.started_at = time.monotonic()
        self.worker_commands: dict[str, list[str]] = {}
        self.restart_counts: dict[str, int] = {}
        self.workers: dict[str, ResidentWorker] = {}
        self.tts_pool: Queue[str] = Queue(maxsize=tts_workers)
        try:
            roles = [('asr', 'asr'), ('llm', 'llm'), ('tts', 'tts')]
            if tts_workers == 2:
                roles.append(('tts-next', 'tts'))
            for name, role in roles:
                self.worker_commands[name] = [getattr(config, f'{role}_python'), '-m',
                    'digit_robot.resident_worker', '--role', role, '--model-dir', getattr(config, f'{role}_model')]
                self.restart_counts[name] = 0
                self.restart_window[name] = []
                self.workers[name] = ResidentWorker(self.worker_commands[name],
                    config.project_root, logs / name, config.stage_timeout_seconds)
                if role == 'tts':
                    self.tts_pool.put(name)
            self._save_ready()
            self.recovery_thread = Thread(target=self._recover_loop, daemon=True)
            self.recovery_thread.start()
        except Exception:
            self.close()
            raise

    def _save_ready(self) -> None:
        value = {name: {**worker.ready, 'restart_count': self.restart_counts[name]} for name, worker in self.workers.items()}
        temporary = self.logs / 'ready.json.tmp'
        temporary.write_text(json.dumps(value, indent=2), encoding='utf-8')
        temporary.replace(self.logs / 'ready.json')

    def _active_worker(self, name: str) -> ResidentWorker:
        with self.recovery_lock:
            worker = self.workers[name]
            if worker.process.poll() is not None or worker.unhealthy:
                worker.close(force=worker.unhealthy)
                replacement = ResidentWorker(self.worker_commands[name], self.config.project_root,
                                             self.logs / name, self.config.stage_timeout_seconds)
                self.workers[name] = replacement
                self.restart_counts[name] += 1
                self._save_ready()
                return replacement
            return worker

    @staticmethod
    def _idle(worker: ResidentWorker) -> bool:
        with worker.guard:
            if worker.calls:
                return False
        if not worker.serial.acquire(blocking=False):
            return False
        worker.serial.release()
        return True

    def _may_restart(self, name: str) -> bool:
        now = time.monotonic()
        recent = [started for started in self.restart_window[name] if now - started < self.restart_window_seconds]
        self.restart_window[name] = recent
        return len(recent) < self.restart_limit

    def _note_restart(self, name: str) -> None:
        self.restart_window[name].append(time.monotonic())

    def _log_recovery(self, name: str, outcome: str) -> None:
        try:
            with (self.logs / 'recovery.jsonl').open('a', encoding='utf-8') as stream:
                stream.write(json.dumps({'at_ms': round((time.monotonic() - self.started_at) * 1000, 3),
                                         'worker': name, 'outcome': outcome,
                                         'restart_count': self.restart_counts.get(name, 0)}, ensure_ascii=False) + '\n')
        except OSError:
            pass

    def _recover_one(self, name: str) -> None:
        worker = self.workers[name]
        if worker.process.poll() is None and not worker.unhealthy:
            return
        if not self._idle(worker):
            return
        if not self._may_restart(name):
            self._log_recovery(name, 'throttled')
            return
        with self.recovery_lock:
            worker = self.workers[name]
            if worker.process.poll() is None and not worker.unhealthy:
                return
            if not self._idle(worker):
                return
            worker.close(force=True)
            replacement = ResidentWorker(self.worker_commands[name], self.config.project_root,
                                         self.logs / name, self.config.stage_timeout_seconds)
            self.workers[name] = replacement
            self.restart_counts[name] += 1
            self._note_restart(name)
            self._save_ready()
            self._log_recovery(name, 'restarted')

    def _recover_loop(self) -> None:
        while not self.recovery_stop.wait(self.recovery_interval):
            for name in list(self.workers):
                try:
                    self._recover_one(name)
                except Exception:
                    self._log_recovery(name, 'error')

    def _result(self, role: str, payload: dict[str, Any], cancel: Event) -> dict[str, Any]:
        result = None
        for value in self._active_worker(role).stream(payload, cancel):
            if value['event'] == 'result':
                result = value
        if result is None:
            raise VoiceError('worker_failed', '模型未返回结果', 502)
        return result

    def transcribe(self, audio: Path, output_dir: Path, cancel: Event) -> str:
        result = self._result('asr', {'audio': str(audio)}, cancel)
        (output_dir / 'resident-asr.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
        return str(result['text'])

    def generate(self, messages: list[dict[str, str]], output_dir: Path, cancel: Event) -> str:
        short = messages[0]['content'] + '\n回复最多80字、1至3句，首句12至20字，禁止冗长重复。'
        result = self._result('llm', {'messages': [{'role': 'system', 'content': short}, *messages[1:]]}, cancel)
        text = str(result['text'])
        if len(validate_answer(text)['reply']) > 80:
            raise VoiceError('dialogue_failed', '短回复超出80字限制', 502)
        return text

    def stream_reply(self, messages: list[dict[str, str]], cancel: Event) -> Iterator[str]:
        for value in self._active_worker('llm').stream({'messages': messages, 'stream': True}, cancel):
            if value['event'] == 'text':
                yield str(value['text'])

    def synthesize(self, text: str, intent: dict[str, Any], output_dir: Path, cancel: Event) -> Path:
        output_dir.mkdir(parents=True, exist_ok=True)
        while True:
            if cancel.is_set():
                raise VoiceError('turn_cancelled', '轮次已取消', 409)
            try:
                worker = self.tts_pool.get(timeout=.05)
                break
            except Empty:
                continue
        try:
            result = self._result(worker, {'text': text, 'intent': intent, 'output_dir': str(output_dir)}, cancel)
            result.update(worker=worker, worker_pid=self.workers[worker].ready['pid'])
        finally:
            self.tts_pool.put(worker)
        (output_dir / 'resident-tts.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
        return Path(result['audio_path'])

    def close(self) -> None:
        self.recovery_stop.set()
        thread = self.recovery_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2)
        for worker in self.workers.values():
            worker.close()
