def readiness_snapshot(engine, runtime, initializing=False, startup_error=None):
    """Return dependency-aware readiness, including the alert-delivery path."""
    database = False
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("SELECT 1")
        database = True
    except Exception:
        pass

    universe_count = 0
    universe_version = None
    universe_valid = False
    universe_error = None
    if runtime is not None and getattr(runtime, "universe", None) is not None:
        universe = runtime.universe
        universe_count = len(getattr(universe, "instruments", []))
        universe_version = getattr(universe, "version", None)
        try:
            universe.validate()
            universe_valid = True
        except Exception as exc:
            universe_error = str(exc)

    ws = getattr(runtime, "ws", None) if runtime is not None else None
    feed_connected = bool(ws is not None and ws.connected)
    feed_fresh = bool(feed_connected and ws.feed_fresh())
    tick_age = ws.tick_age_seconds() if ws is not None else None
    stale_instruments = ws.stale_keys() if ws is not None and hasattr(ws, "stale_keys") else None
    subscribed_instruments = len(getattr(ws, "keys", [])) if ws is not None else 0
    eligible_keys = ws.eligible_keys() if ws is not None and hasattr(ws, "eligible_keys") else None
    eligible_instruments = len(eligible_keys) if eligible_keys is not None else None
    unclassified_instruments = ws.unclassified_keys() if ws is not None and hasattr(ws, "unclassified_keys") else []
    fresh_instruments = (
        max(0, eligible_instruments - len(stale_instruments))
        if stale_instruments is not None and eligible_instruments is not None else None
    )
    instrument_freshness = None
    if stale_instruments is not None and eligible_instruments is not None:
        instrument_freshness = (
            bool(not unclassified_instruments) and (
                bool(getattr(ws, "market_closed", False))
                or bool(eligible_instruments > 0 and not stale_instruments)
            )
        )
    runtime_running = bool(runtime is not None and runtime.running)

    settings = getattr(runtime, "settings", None) if runtime is not None else None
    telegram_configured = bool(
        settings is not None
        and settings.telegram_bot_token
        and settings.telegram_chat_id
    )
    tasks = getattr(runtime, "tasks", []) if runtime is not None else []
    delivery_task = next(
        (task for task in tasks if task.get_name() == "telegram-outbox"),
        None,
    )
    telegram_worker_running = bool(
        delivery_task is not None and not delivery_task.done()
    )

    checks = {
        "database": database,
        "runtime": runtime_running,
        "initialization_complete": not initializing and startup_error is None,
        "universe_valid": universe_valid,
        "feed_connected": feed_connected,
        "feed_fresh": feed_fresh,
        "telegram_configured": telegram_configured,
        "telegram_worker_running": telegram_worker_running,
    }
    if instrument_freshness is not None:
        checks["instrument_freshness"] = instrument_freshness
    reasons = [name for name, passed in checks.items() if not passed]

    return {
        "ready": not reasons,
        "checks": checks,
        "not_ready_reasons": reasons,
        "initializing": bool(initializing),
        "startup_error": startup_error,
        "universe_error": universe_error,
        "universe_version": universe_version,
        "universe_instruments": universe_count,
        "feed_tick_age_seconds": tick_age,
        "feed_packet_age_seconds": ws.packet_age_seconds() if ws is not None and hasattr(ws, "packet_age_seconds") else None,
        "feed_market_status": getattr(ws, "market_status", {}) if ws is not None else {},
        "feed_cas_market_status": getattr(ws, "cas_market_status", {}) if ws is not None else {},
        "feed_pre_open_session_status": getattr(ws, "pre_open_session_status", {}) if ws is not None else {},
        "feed_market_closed": getattr(ws, "market_closed", False) if ws is not None else False,
        "feed_market_active": getattr(ws, "market_active", False) if ws is not None else False,
        "feed_market_info_received": bool(ws is not None and getattr(ws, "last_market_info_at", None)),
        "feed_initial_snapshot_received": bool(ws is not None and getattr(ws, "last_initial_snapshot_at", None)),
        "feed_live_packet_count": getattr(ws, "received_live_packets", 0) if ws is not None else 0,
        "feed_live_tick_count": getattr(ws, "received_live_ticks", 0) if ws is not None else 0,
        "feed_initial_packet_count": getattr(ws, "received_initial_packets", 0) if ws is not None else 0,
        "feed_market_info_packet_count": getattr(ws, "received_market_info_packets", 0) if ws is not None else 0,
        "feed_reconnect_count": getattr(ws, "reconnect_count", 0) if ws is not None else 0,
        "feed_stale_seconds": ws.stale_seconds if ws is not None else None,
        "feed_received_ticks": getattr(ws, "received_ticks", 0) if ws is not None else 0,
        "feed_blocked_market_ticks": getattr(ws, "blocked_market_ticks", 0) if ws is not None else 0,
        "feed_subscribed_instruments": subscribed_instruments,
        "feed_eligible_instruments": eligible_instruments,
        "feed_fresh_instruments": fresh_instruments,
        "feed_stale_instruments": len(stale_instruments) if stale_instruments is not None else None,
        "feed_stale_instrument_keys": stale_instruments,
        "feed_unclassified_instruments": len(unclassified_instruments),
        "feed_unclassified_instrument_keys": unclassified_instruments,
        "signal_suite_enabled": getattr(settings, "enable_signal_suite", False),
        "telegram_configured": telegram_configured,
        "telegram_worker_running": telegram_worker_running,
        "alert_only": True,
        "order_placement_enabled": False,
    }
