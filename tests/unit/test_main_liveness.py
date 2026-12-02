"""Startup/liveness behavior when the database configuration is unavailable."""
import asyncio
import importlib
import json
import sys


def test_liveness_remains_available_when_database_url_is_missing(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("ENABLE_LIVE_RUNTIME", "true")

    previous = sys.modules.pop("app.main", None)
    try:
        main = importlib.import_module("app.main")

        assert main.engine is None
        assert main.live() == {
            "live": True,
            "alert_only": True,
            "order_placement_enabled": False,
        }

        asyncio.run(main.initialize_runtime())
        assert main.runtime is None
        assert main.initializing is False
        assert main.startup_error == (
            "DATABASE_URL is missing or invalid; runtime initialization skipped"
        )

        health = asyncio.run(main.health())
        assert health["database"] is False
        assert health["ok"] is False
        assert health["order_placement_enabled"] is False

        readiness = main.ready()
        assert readiness.status_code == 503
        readiness_body = json.loads(readiness.body)
        assert readiness_body["ready"] is False
        assert "database" in readiness_body["not_ready_reasons"]
    finally:
        sys.modules.pop("app.main", None)
        if previous is not None:
            sys.modules["app.main"] = previous
