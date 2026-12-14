"""Local Pipecat V3 API and WebRTC session entry point."""

import argparse
import asyncio
import sys
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import uvicorn
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from loguru import logger
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker, ProcessorUnusablePolicy
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMAssistantAggregatorParams,
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.processors.frameworks.rtvi.observer import RTVIObserverParams
from pipecat.services.openai.llm import OpenAILLMService
from pipecat.transports.base_transport import TransportParams
from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection
from pipecat.transports.smallwebrtc.request_handler import (
    ConnectionMode,
    IceCandidate,
    SmallWebRTCPatchRequest,
    SmallWebRTCRequest,
    SmallWebRTCRequestHandler,
)
from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport
from pipecat.turns.user_stop.base_user_turn_stop_strategy import BaseUserTurnStopStrategy
from pipecat.turns.user_stop.eager_match_policy import ExactMatch
from pipecat.turns.user_stop.eager_user_turn_stop_strategy import EagerUserTurnStopStrategy
from pipecat.turns.user_stop.turn_analyzer_user_turn_stop_strategy import (
    TurnAnalyzerUserTurnStopStrategy,
)
from pipecat.turns.user_turn_strategies import UserTurnStrategies
from pipecat.utils.context.llm_context_summarization import (
    LLMAutoContextSummarizationConfig,
    LLMContextSummaryConfig,
)
from pipecat.workers.runner import WorkerRunner
from pydantic import BaseModel

from ..voice import VoiceError
from .bistream_tts import BistreamTTS
from .components import AVATAR, AvatarProcessor, ExpressionProcessor
from .memory import AuthorizedProfile, LocalMem0Index, Mem0MemoryProcessor, V3Profiles
from .speech import LocalStreamingSTT, LocalStreamingTTS, StreamingSmartTurn, reply_language_hint


VOICE_SYSTEM_INSTRUCTION = (
    "你是说普通话的数字人。先输出一行 JSON 数组 [情绪编号,风格编号,强度]，三项都是整数，再换行回答。"
    "情绪编号：0高兴、1悲伤、2生气、3害怕、4惊讶、5厌恶、6中性。"
    "风格编号：0温和、1轻快、2平和、3认真。强度取0到10。"
    "正文不用 Markdown，最多80字。问做法时，先用8字内的短句说一个可执行的动作，再给具体步骤。"
    "要一句文案时，遵守字数并直接说完整的一句。汇报开场白包含问候和汇报内容，用逗号连接。"
    "其他答复也用8字内的短句开头。"
)

VOICE_EXAMPLES = (
    (
        "我今晚想练习回答追问，有什么方法？",
        "[6,2,2]\n先练模拟问答。列三道可能的追问，每题限时三十秒回答。",
    ),
    (
        "写一句简短的汇报开场白。",
        "[6,2,2]\n各位好，我来汇报进展。",
    ),
)


@dataclass(frozen=True)
class V3Settings:
    asr_url: str = "ws://127.0.0.1:8092/stream"
    llm_url: str = "http://127.0.0.1:8090/v1"
    tts_url: str = "http://127.0.0.1:8091"
    llm_model: str = "digit-llm"
    tts_model: str = "digit-tts"
    profiles_db: Path | None = None
    memory_model: Path | None = None
    memory_dir: Path = Path("runs/v3/memory")
    eager_turns: bool = False
    tts_bistream: bool = False
    protect_continuations: bool = False
    bilingual: bool = False
    max_sessions: int = 1
    smooth_replies: bool = False

    def __post_init__(self):
        if not 1 <= self.max_sessions <= 32:
            raise ValueError("V3 max sessions must be between 1 and 32")
        if self.bilingual and self.tts_bistream:
            raise ValueError("Use local Qwen TTS for bilingual replies")
        for url, schemes in (
            (self.asr_url, {"ws", "wss"}),
            (self.llm_url, {"http", "https"}),
            (self.tts_url, {"http", "https"}),
        ):
            address = urlsplit(url)
            if (address.scheme not in schemes or address.hostname not in {"127.0.0.1", "::1"}
                    or address.username or address.password or address.query or address.fragment):
                raise ValueError("V3 model services must use loopback addresses")


@dataclass
class VoiceSession:
    session_id: str
    handler: SmallWebRTCRequestHandler = field(
        default_factory=lambda: SmallWebRTCRequestHandler(
            ice_servers=[], connection_mode=ConnectionMode.SINGLE,
        )
    )
    created: float = field(default_factory=time.monotonic)
    worker: PipelineWorker | None = None
    task: asyncio.Task | None = None
    pipeline_ready: asyncio.Event = field(default_factory=asyncio.Event)
    profile: AuthorizedProfile | None = None
    memory: Mem0MemoryProcessor | None = None

    async def close(self):
        if self.worker is not None:
            await self.worker.cancel(reason="session closed")
        await self.handler.close()
        if self.task is not None:
            await self.task


def _voice_worker(
    session: VoiceSession, settings: V3Settings, connection, tts_http, index: LocalMem0Index | None,
):
    transport = SmallWebRTCTransport(
        webrtc_connection=connection,
        params=TransportParams(audio_in_enabled=True, audio_out_enabled=True, audio_out_10ms_chunks=2),
    )
    stt = LocalStreamingSTT(
        settings.asr_url, eager_turns=settings.eager_turns,
        bilingual=settings.bilingual, project_terms=settings.protect_continuations,
    )
    stop: list[BaseUserTurnStopStrategy] = [
        TurnAnalyzerUserTurnStopStrategy(turn_analyzer=StreamingSmartTurn(
            stt, protect_continuations=settings.protect_continuations,
        )),
    ]
    if settings.eager_turns:
        stop.append(EagerUserTurnStopStrategy(match_policy=ExactMatch(), speculation_timeout=2.0))
    instruction = VOICE_SYSTEM_INSTRUCTION
    if settings.protect_continuations:
        instruction += ("角色名是岚。按最近的更正处理数字和否定，覆盖用户列出的条件。"
                        "项目背景以已知事实为准。按用户要求的句数作答，首句计入总句数。")
    if settings.bilingual:
        instruction = instruction.replace("说普通话的数字人", "支持中英文的数字人", 1)
        instruction += ("优先按本轮明确要求的语言回复，否则跟随本轮主要语言。"
                        "英文用简明口语，第一个完整句尽量短，用户指定句数或长度时按其要求。")
    messages = [{"role": "system", "content": instruction}]
    for question, answer in VOICE_EXAMPLES:
        messages.extend([{"role": "user", "content": question}, {"role": "assistant", "content": answer}])
    context = LLMContext(messages)
    aggregators = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(
            vad_analyzer=SileroVADAnalyzer(params=VADParams(start_secs=0.096, stop_secs=0.096)),
            user_turn_strategies=UserTurnStrategies(stop=stop),
            user_turn_stop_timeout=6.0 if settings.max_sessions > 1 else 4.0,
            empty_user_turn=None,
        ),
        assistant_params=LLMAssistantAggregatorParams(
            enable_auto_context_summarization=settings.protect_continuations,
            auto_context_summarization_config=LLMAutoContextSummarizationConfig(
                max_context_tokens=1300,
                summary_config=LLMContextSummaryConfig(
                    target_context_tokens=750, min_messages_after_summary=6,
                    summarization_prompt=(
                        "Summarize the conversation in its original languages. Preserve names, "
                        "numbers, negations, constraints and the most recent correction. "
                        "Preserve unresolved requests and references without adding facts."
                    ),
                ),
            ) if settings.protect_continuations else None,
        ),
    )
    llm = OpenAILLMService(
        base_url=settings.llm_url, api_key="local",
        settings=OpenAILLMService.Settings(
            model=settings.llm_model,
            temperature=0.25,
            max_completion_tokens=144,
            extra={"extra_body": {"chat_template_kwargs": {"enable_thinking": False}}},
        ),
    )
    async def send_business_event(event):
        await worker.rtvi.send_server_message(event)

    def language_hint():
        for message in reversed(context.get_messages()):
            if isinstance(message, dict) and message.get("role") == "user":
                prompt = message.get("content")
                if isinstance(prompt, str):
                    return reply_language_hint(prompt)
        return "Chinese"

    expression = ExpressionProcessor()
    avatar = AvatarProcessor(session.session_id, send_business_event)
    memory = Mem0MemoryProcessor(session.profile, index)
    session.memory = memory
    if settings.tts_bistream:
        endpoint = httpx.URL(settings.tts_url)
        socket_url = endpoint.copy_with(scheme="wss" if endpoint.scheme == "https" else "ws", path="/stream")
        tts = BistreamTTS(str(socket_url), instructions=lambda: expression.instructions,
                         reply_id=lambda: expression.reply_id)
    else:
        tts = LocalStreamingTTS(
            tts_http, model=settings.tts_model, instructions=lambda: expression.instructions,
            reply_id=lambda: expression.reply_id,
            bilingual=settings.bilingual,
            language_hint=language_hint,
            smooth_replies=settings.smooth_replies,
        )
    worker = PipelineWorker(
        Pipeline([
            transport.input(), stt, aggregators.user(), memory, llm, expression, tts, avatar,
            transport.output(), aggregators.assistant(),
        ]),
        params=PipelineParams(
            audio_in_sample_rate=16_000, audio_out_sample_rate=24_000,
            enable_metrics=True,
        ),
        processor_unusable_policy=ProcessorUnusablePolicy.CANCEL,
        rtvi_observer_params=RTVIObserverParams(bot_llm_enabled=False, llm_raw_text_enabled=False),
        idle_timeout_secs=120,
        conversation_id=session.session_id,
    )

    @worker.event_handler("on_pipeline_started")
    async def pipeline_started(_, __):
        session.pipeline_ready.set()

    @aggregators.user().event_handler("on_user_turn_stop_timeout")
    async def turn_timeout(_):
        await stt.reset()

    @transport.event_handler("on_client_disconnected")
    async def disconnected(_, __):
        await worker.cancel(reason="client disconnected")

    @worker.rtvi.event_handler("on_client_message")
    async def client_message(rtvi, message):
        if message.type == "stop":
            await rtvi.interrupt_bot()
        elif message.type == "audio.ready" and isinstance(message.data, dict):
            avatar.ready(message.data)
        elif message.type == "audio.started" and isinstance(message.data, dict):
            timestamp = message.data.get("performance_time_ms")
            if (
                avatar.matches_turn(message.data)
                and isinstance(timestamp, (int, float))
                and not isinstance(timestamp, bool)
                and 0 <= timestamp < 1e9
            ):
                logger.info(
                    "V3 browser playout observation session={} turn={} client_ms={:.2f}",
                    session.session_id, message.data["utterance_id"], timestamp,
                )

    @worker.rtvi.event_handler("on_client_ready")
    async def ready(_):
        await avatar.announce("session.ready", {"avatar": AVATAR})

    return worker


class OpenSession(BaseModel):
    profile_id: str | None = None


def create_app(settings: V3Settings, *, web_dir: Path | None = None) -> FastAPI:
    sessions: dict[str, VoiceSession] = {}
    profiles: V3Profiles | None = None
    index: LocalMem0Index | None = None
    index_task: asyncio.Task | None = None
    index_pending: dict[str, AuthorizedProfile] = {}
    session_lease = asyncio.Lock()
    profile_writes = asyncio.Lock()

    @asynccontextmanager
    async def lifespan(_):
        nonlocal profiles, index
        if settings.profiles_db is not None:
            profiles = await asyncio.to_thread(V3Profiles, settings.profiles_db)
        if profiles is not None and settings.memory_model is not None:
            try:
                index = await asyncio.to_thread(
                    LocalMem0Index, settings.memory_model, settings.memory_dir, settings.llm_url,
                    settings.llm_model,
                )
            except Exception:
                logger.exception("Local Mem0 unavailable; V3 will use SQLite preferences")
        yield
        for session in tuple(sessions.values()):
            await session.close()
        if index_task is not None:
            index_task.cancel()
            await asyncio.gather(index_task, return_exceptions=True)

    app = FastAPI(title="数字人 V3", lifespan=lifespan)

    @app.middleware("http")
    async def same_origin(request: Request, call_next):
        origin = request.headers.get("origin")
        if origin and request.url.path.startswith("/v3/") and origin != str(request.base_url).rstrip("/"):
            return JSONResponse(status_code=403, content={"detail": "A same-origin client is required"})
        return await call_next(request)

    @app.exception_handler(VoiceError)
    async def profile_error(_, exc: VoiceError):
        return JSONResponse(status_code=exc.status, content=exc.body)

    def profile_store() -> V3Profiles:
        if profiles is None:
            raise HTTPException(404, "Local profiles are disabled")
        return profiles

    async def reindex():
        if index is None:
            return
        while index_pending:
            _, snapshot = index_pending.popitem()
            try:
                await index.sync(snapshot)
            except Exception as exc:
                logger.warning("V3 memory index update failed ({})", type(exc).__name__)

    async def profile_changed(snapshot: AuthorizedProfile, deleted: bool = False):
        nonlocal index_task
        if index is not None:
            index.authorize(snapshot)
            index_pending[snapshot.profile_id] = snapshot
            if index_task is None or index_task.done():
                index_task = asyncio.create_task(reindex())
        for session in tuple(sessions.values()):
            if session.profile and session.profile.profile_id == snapshot.profile_id:
                session.profile = None if deleted else snapshot
                if session.memory is not None:
                    session.memory.update(session.profile)
                if session.worker is not None:
                    await session.worker.rtvi.interrupt_bot()

    @app.get("/v3/profiles")
    async def read_profiles():
        store = profile_store()
        return {
            "profiles": await asyncio.to_thread(store.list),
            "semantic_memory": index is not None,
        }

    @app.post("/v3/profiles", status_code=201)
    async def new_profile(data: dict):
        return await asyncio.to_thread(profile_store().create, data)

    @app.get("/v3/profiles/{profile_id}/note")
    async def read_note(profile_id: str):
        snapshot = await asyncio.to_thread(profile_store().snapshot, profile_id)
        return {"note": snapshot.notes[0] if snapshot.notes else None}

    @app.put("/v3/profiles/{profile_id}/note")
    async def save_note(profile_id: str, data: dict):
        store = profile_store()
        async with profile_writes:
            await asyncio.to_thread(store.save_note, profile_id, data)
            await profile_changed(await asyncio.to_thread(store.snapshot, profile_id))
        return {"status": "saved"}

    @app.patch("/v3/profiles/{profile_id}/preferences")
    async def update_preferences(profile_id: str, data: dict):
        store = profile_store()
        async with profile_writes:
            updated = await asyncio.to_thread(store.update, profile_id, data, preferences=True)
            await profile_changed(await asyncio.to_thread(store.snapshot, profile_id))
        return updated

    @app.delete("/v3/profiles/{profile_id}", status_code=204)
    async def remove_profile(profile_id: str):
        async with profile_writes:
            await asyncio.to_thread(profile_store().delete, profile_id)
            await profile_changed(AuthorizedProfile(profile_id, (), ()), deleted=True)
        return Response(status_code=204)

    @app.get("/v3/health")
    async def health():
        asr = urlsplit(settings.asr_url)
        asr_health = f"{'https' if asr.scheme == 'wss' else 'http'}://{asr.netloc}/health"
        async with httpx.AsyncClient(trust_env=False, timeout=2) as http:
            async def ready(url):
                try:
                    return (await http.get(url)).is_success
                except httpx.HTTPError:
                    return False

            asr_ok, llm_ok, tts_ok = await asyncio.gather(
                ready(asr_health),
                ready(f"{settings.llm_url.rstrip('/')}/models"),
                ready(f"{settings.tts_url.rstrip('/')}/health"),
            )
        services = {"stt": asr_ok, "llm": llm_ok, "tts": tts_ok}
        return {"status": "ready" if all(services.values()) else "warming", "services": services}

    @app.post("/v3/sessions", status_code=201)
    async def open_session(data: OpenSession | None = None):
        async with session_lease:
            now = time.monotonic()
            for previous in tuple(sessions.values()):
                if previous.task is None and now - previous.created >= 30:
                    sessions.pop(previous.session_id, None)
                    await previous.close()
            if len(sessions) >= settings.max_sessions:
                if settings.max_sessions == 1:
                    raise HTTPException(409, "A voice session is already active")
                raise HTTPException(429, "Voice service is at capacity", headers={"Retry-After": "2"})
            async with profile_writes:
                profile_id = data.profile_id if data else None
                snapshot = None
                if profile_id is not None:
                    snapshot = await asyncio.to_thread(profile_store().snapshot, profile_id)
                    if index is not None:
                        index.authorize(snapshot)
                sid = uuid4().hex
                sessions[sid] = VoiceSession(sid, profile=snapshot)
        return {"session_id": sid, "session_epoch": 0, "webrtc_url": f"/v3/sessions/{sid}/offer"}

    def get_session(sid):
        if sid not in sessions:
            raise HTTPException(404, "Voice session expired")
        return sessions[sid]

    @app.post("/v3/sessions/{sid}/offer")
    async def offer(sid: str, request: Request):
        session = get_session(sid)
        try:
            data = SmallWebRTCRequest.from_dict(await request.json())
        except (AttributeError, TypeError, ValueError) as exc:
            raise HTTPException(422, "Invalid WebRTC offer") from exc

        async def connected(connection: SmallWebRTCConnection):
            if sid not in sessions:
                await connection.disconnect()
                return

            @connection.event_handler("closed")
            async def release_closed_peer(_):
                sessions.pop(sid, None)

            async def run():
                try:
                    async with httpx.AsyncClient(
                        base_url=settings.tts_url, timeout=30, trust_env=False,
                    ) as tts_http:
                        session.worker = _voice_worker(session, settings, connection, tts_http, index)
                        runner = WorkerRunner(handle_sigint=False)
                        await runner.add_workers(session.worker)
                        await runner.run()
                except Exception:
                    logger.exception("V3 voice pipeline ended with an error")
                finally:
                    sessions.pop(sid, None)
                    await session.handler.close()

            session.task = asyncio.create_task(run(), name=f"voice:{sid}")

            # Wait for StartFrame to cross the graph before allowing a peer to send client-ready.
            started = asyncio.create_task(session.pipeline_ready.wait())
            try:
                await asyncio.wait(
                    (started, session.task), timeout=6, return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                if not started.done():
                    started.cancel()
                    await asyncio.gather(started, return_exceptions=True)

        answer = await session.handler.handle_web_request(data, connected)
        if sid not in sessions:
            raise HTTPException(404, "Voice session expired")
        if not session.pipeline_ready.is_set():
            await session.close()
            sessions.pop(sid, None)
            raise HTTPException(503, "The voice pipeline did not start")
        return answer

    @app.patch("/v3/sessions/{sid}/offer", status_code=204)
    async def patch(sid: str, request: Request):
        session = get_session(sid)
        try:
            data = await request.json()
            parsed = SmallWebRTCPatchRequest(
                data["pc_id"], [IceCandidate(**candidate) for candidate in data["candidates"]],
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise HTTPException(422, "Invalid ICE candidates") from exc
        await session.handler.handle_patch_request(parsed)
        return Response(status_code=204)

    @app.delete("/v3/sessions/{sid}", status_code=204)
    async def delete_session(sid: str, cleanup: BackgroundTasks):
        session = sessions.pop(sid, None)
        if session is not None:
            cleanup.add_task(session.close)
        return Response(status_code=204)

    if web_dir is not None:
        @app.get("/", include_in_schema=False)
        async def home_page():
            return RedirectResponse("/v3.html")

        app.mount("/", StaticFiles(directory=web_dir), name="web")
    return app


def main():
    logger.remove()
    logger.add(sys.stderr, level="INFO")
    defaults = V3Settings()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8093)
    parser.add_argument("--web", type=Path, default=Path("web"))
    parser.add_argument("--asr-url", default=defaults.asr_url)
    parser.add_argument("--llm-url", default=defaults.llm_url)
    parser.add_argument("--tts-url", default=defaults.tts_url)
    parser.add_argument("--profiles-db", type=Path, default=Path("runs/v3/profiles.sqlite3"))
    parser.add_argument("--memory-model", type=Path)
    parser.add_argument("--memory-dir", type=Path, default=defaults.memory_dir)
    parser.add_argument("--eager-turns", action="store_true")
    parser.add_argument("--tts-bistream", action="store_true")
    parser.add_argument("--protect-continuations", action="store_true")
    parser.add_argument("--bilingual", action="store_true")
    parser.add_argument("--smooth-replies", action="store_true")
    parser.add_argument("--max-sessions", type=int, default=defaults.max_sessions)
    options = parser.parse_args()
    settings = V3Settings(
        asr_url=options.asr_url, llm_url=options.llm_url, tts_url=options.tts_url,
        profiles_db=options.profiles_db, memory_model=options.memory_model, memory_dir=options.memory_dir,
        eager_turns=options.eager_turns, tts_bistream=options.tts_bistream,
        protect_continuations=options.protect_continuations, bilingual=options.bilingual,
        max_sessions=options.max_sessions,
        smooth_replies=options.smooth_replies,
    )
    uvicorn.run(create_app(settings, web_dir=options.web), host="127.0.0.1", port=options.port)


if __name__ == "__main__":
    main()
