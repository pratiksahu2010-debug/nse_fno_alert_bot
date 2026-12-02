import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from .config import Settings
from .logging_config import configure_logging
from .database.connection import make_engine
from .database.migrator import verify_migrations
from .runtime import LiveRuntime
from .market_data.universe_bootstrap import refresh_fno_universe
from .readiness import readiness_snapshot

settings = Settings()
configure_logging(settings.log_level)
log = logging.getLogger(__name__)
try:
    engine = make_engine(settings.database_url)
except Exception as exc:
    # Keep the HTTP process alive so /live remains a true liveness probe even
    # when database configuration is absent or invalid. Readiness stays false.
    engine = None
    log.error(
        "Database engine configuration unavailable (%s); liveness will remain available",
        type(exc).__name__,
    )

runtime = None
startup_task = None
startup_error = None
initializing = False


async def initialize_runtime():
    global runtime, startup_error, initializing
    if not settings.enable_live_runtime:
        startup_error = 'Live runtime disabled by ENABLE_LIVE_RUNTIME=false'
        log.warning(startup_error)
        return
    initializing = True
    startup_error = None
    candidate = None
    try:
        if engine is None:
            raise RuntimeError(
                "DATABASE_URL is missing or invalid; runtime initialization skipped"
            )
        # Schema verification is read-only; apply migrations explicitly before deployment.
        await asyncio.to_thread(verify_migrations, engine)
        # Build and validate the complete reviewed stock universe before starting signals.
        snapshot = await refresh_fno_universe(
            settings.upstox_access_token,
            "config/fno_eligible_symbols.txt",
            settings.universe_path,
        )
        log.info(
            "Validated NSE F&O universe snapshot: %s (%d stocks + 2 indices)",
            snapshot["version"],
            snapshot["stock_count"],
        )
        candidate = LiveRuntime(settings, engine)
        await candidate.start()
        runtime = candidate
        log.info("Live alert runtime initialized successfully")
    except Exception as exc:
        startup_error = (
            "DATABASE_URL is missing or invalid; runtime initialization skipped"
            if engine is None
            else f"Runtime initialization failed ({type(exc).__name__})"
        )
        log.exception("Live runtime initialization failed; health will report degraded state")
        if candidate is not None:
            try:
                await candidate.stop()
            except Exception:
                log.exception("Error stopping partially initialized runtime")
        runtime = None
    finally:
        initializing = False


@asynccontextmanager
async def lifespan(app):
    global startup_task, runtime
    # Bind the HTTP port immediately. Universe download and historical warm-up run in
    # the background so Render health checks do not wait on hundreds of broker requests.
    startup_task = asyncio.create_task(initialize_runtime(), name="runtime-initialization")
    yield
    if startup_task and not startup_task.done():
        startup_task.cancel()
        await asyncio.gather(startup_task, return_exceptions=True)
    if runtime:
        await runtime.stop()
        runtime = None


app = FastAPI(title="NSE F&O Alert Bot", version="2.2.0", lifespan=lifespan)


@app.get("/health")
async def health():
    db = False
    try:
        if engine is not None:
            with engine.connect() as connection:
                connection.exec_driver_sql("SELECT 1")
            db = True
    except Exception:
        pass
    ws = runtime.ws if runtime else None
    feed = bool(ws and ws.connected)
    feed_fresh = bool(ws and ws.feed_fresh())
    stale = ws.stale_keys() if ws else []
    eligible = ws.eligible_keys() if ws and hasattr(ws, "eligible_keys") else []
    unclassified = ws.unclassified_keys() if ws and hasattr(ws, "unclassified_keys") else []
    instrument_fresh = bool(
        ws and not unclassified and (
            ws.market_closed
            or (eligible and not stale)
        )
    )
    telegram_configured = bool(
        runtime is not None
        and runtime.settings.telegram_bot_token
        and runtime.settings.telegram_chat_id
    )
    delivery_task = next(
        (task for task in runtime.tasks if task.get_name() == "telegram-outbox"),
        None,
    ) if runtime is not None else None
    telegram_worker_running = bool(
        delivery_task is not None and not delivery_task.done()
    )
    ready = bool(
        db and runtime is not None and runtime.running and feed_fresh
        and instrument_fresh and telegram_configured and telegram_worker_running
    )
    return {
        "ok": ready,
        "database": db,
        "runtime": bool(runtime is not None and runtime.running),
        "initializing": initializing,
        "startup_error": startup_error,
        "feed_connected": feed,
        "feed_fresh": feed_fresh,
        "feed_tick_age_seconds": ws.tick_age_seconds() if ws else None,
        "feed_packet_age_seconds": ws.packet_age_seconds() if ws else None,
        "feed_market_status": ws.market_status if ws else {},
        "feed_cas_market_status": getattr(ws, "cas_market_status", {}) if ws else {},
        "feed_pre_open_session_status": getattr(ws, "pre_open_session_status", {}) if ws else {},
        "feed_market_closed": ws.market_closed if ws else False,
        "feed_market_active": ws.market_active if ws else False,
        "feed_subscribed_at": ws.subscribed_at if ws else None,
        "feed_market_info_received": bool(ws and ws.last_market_info_at),
        "feed_initial_snapshot_received": bool(ws and ws.last_initial_snapshot_at),
        "feed_live_packet_count": ws.received_live_packets if ws else 0,
        "feed_live_tick_count": ws.received_live_ticks if ws else 0,
        "feed_initial_packet_count": ws.received_initial_packets if ws else 0,
        "feed_market_info_packet_count": ws.received_market_info_packets if ws else 0,
        "feed_reconnect_count": ws.reconnect_count if ws else 0,
        "feed_received_ticks": ws.received_ticks if ws else 0,
        "stale_instruments": len(stale),
        "stale_instrument_keys": stale,
        "unclassified_instruments": len(unclassified),
        "unclassified_instrument_keys": unclassified,
        "eligible_instruments": len(eligible),
        "fresh_instruments": max(0, len(eligible) - len(stale)),
        "instrument_freshness": instrument_fresh,
        "feed_blocked_market_ticks": getattr(ws, "blocked_market_ticks", 0) if ws else 0,
        "telegram_configured": telegram_configured,
        "telegram_worker_running": telegram_worker_running,
        "universe_version": runtime.universe.version if runtime else None,
        "universe_instruments": len(runtime.universe.instruments) if runtime else 0,
        "signal_suite_enabled": settings.enable_signal_suite,
        "alert_only": True,
        "order_placement_enabled": False,
    }


@app.get("/ready")
def ready():
    snapshot = readiness_snapshot(engine, runtime, initializing, startup_error)
    return JSONResponse(
        status_code=200 if snapshot["ready"] else 503,
        content=snapshot,
    )


@app.get("/live")
def live():
    return {"live": True, "alert_only": True, "order_placement_enabled": False}


@app.get("/status")
async def status():
    return await health()


@app.get("/ping")
async def ping():
    return {"ok": True, "purpose": "keepalive_only"}


@app.get("/")
async def root():
    strategies = ["ORB_GAP", "MOMENTUM_EXPLOSION"]
    if settings.enable_signal_suite:
        strategies.extend([
            "BIG_MOMENTUM", "VOLUME_BREAKOUT", "BREAKOUT_RETEST",
            "TREND_CONTINUATION", "PULLBACK_RECOVERY", "VWAP_RECLAIM",
            "MTF_TREND_ALIGNMENT",
        ])
    return {
        "service": "NSE F&O Signal Alert Bot",
        "strategies": strategies,
        "signal_suite_enabled": settings.enable_signal_suite,
        "alert_only": True,
        "order_placement_enabled": False,
    }
