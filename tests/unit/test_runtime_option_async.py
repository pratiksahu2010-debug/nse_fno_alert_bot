import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace, MethodType

from app.runtime import LiveRuntime
from app.signals.models import Signal


class FakeCoordinator:
    def __init__(self):
        self.ids = set()

    def classify(self, signal):
        return None

    def accept(self, signal):
        self.ids.add(signal.signal_id)


class FakeSession:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeRepository:
    def __init__(self, session):
        pass

    def save_with_alert(self, *args, **kwargs):
        return True


def test_persist_signal_does_not_wait_for_option_chain(monkeypatch):
    import app.runtime as runtime_module

    monkeypatch.setattr(runtime_module, "SignalRepository", FakeRepository)
    monkeypatch.setattr(runtime_module, "structural_stop", lambda *args: 95.0)
    monkeypatch.setattr(runtime_module, "calculate_levels", lambda *args: {
        "entry": 100.0, "sl": 95.0, "tp1": 105.0, "tp2": 110.0, "rr": 2.0,
    })
    monkeypatch.setattr(runtime_module, "format_signal", lambda *args, **kwargs: "underlying alert")

    runtime = object.__new__(LiveRuntime)
    runtime.settings = SimpleNamespace(
        sl_atr_buffer=0.2, target_1_r=1.0, target_2_r=2.0,
        enable_option_context=True, timezone="Asia/Kolkata",
    )
    runtime.coordinator = FakeCoordinator()
    runtime.Session = FakeSession
    runtime.option_tasks = set()
    runtime.momentum = SimpleNamespace(last_signal={})
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_enrichment(self, signal, levels):
        started.set()
        await release.wait()

    runtime._enrich_pending_option_context = MethodType(slow_enrichment, runtime)
    signal = Signal.create(
        "ABC", "BIG_MOMENTUM", "CALL", "BULLISH", datetime.now(timezone.utc),
        100.0, {"atr": 1.0},
    )
    candle = SimpleNamespace(high=101.0, low=99.0)

    async def run():
        saved = await runtime._persist_signal(signal, candle)
        assert saved is True
        await asyncio.sleep(0)
        assert started.is_set()
        assert len(runtime.option_tasks) == 1
        for task in list(runtime.option_tasks):
            task.cancel()
        await asyncio.gather(*list(runtime.option_tasks), return_exceptions=True)

    asyncio.run(run())
