import asyncio
from types import SimpleNamespace

import pytest

from app.market_data.websocket_manager import WebsocketManager


async def noop(_):
    return None


class FakeSocket:
    def __init__(self, events, manager):
        self.events = events
        self.manager = manager
    async def send(self, payload):
        self.events.append("subscribe")
    def __aiter__(self):
        return self
    async def __anext__(self):
        self.manager.stop()
        raise StopAsyncIteration


class FakeConnect:
    def __init__(self, socket):
        self.socket = socket
    async def __aenter__(self):
        return self.socket
    async def __aexit__(self, *args):
        return False


@pytest.mark.asyncio
async def test_reconnect_callback_runs_before_socket_authorization_and_subscription(monkeypatch):
    events = []
    async def repair():
        events.append("repair")
    manager = WebsocketManager(
        client=None, keys=["NSE_EQ|X"],
        decoder=lambda _: {"packet_type": "market_info", "ticks": [], "market_status": {}},
        on_tick=noop, before_connect=repair,
    )
    async def authorize():
        events.append("authorize")
        return {"data": {"authorized_redirect_uri": "wss://example.invalid"}}
    manager.client = SimpleNamespace(authorize_market_feed=authorize)
    socket = FakeSocket(events, manager)
    monkeypatch.setattr(
        "app.market_data.websocket_manager.websockets.connect",
        lambda *a, **k: FakeConnect(socket),
    )
    await manager.run()
    assert events[:3] == ["repair", "authorize", "subscribe"]
    assert manager.connected is False


def test_initial_snapshot_does_not_count_as_live_market_data():
    manager = WebsocketManager(None, ["X"], lambda payload: payload, noop)
    manager.connected = True
    manager.subscribed_at = 100.0
    manager.market_status = {"NSE_EQ": "NORMAL_OPEN"}
    tick = SimpleNamespace(instrument_key="X")
    asyncio.run(manager._handle_payload({
        "packet_type": "initial_feed", "ticks": [tick], "market_status": {},
    }))
    assert manager.received_initial_packets == 1
    assert manager.received_ticks == 1
    assert manager.received_live_ticks == 0
    assert manager.last_live_tick_at is None
    assert manager.feed_fresh() is False


def test_live_packet_and_tick_make_active_market_feed_fresh():
    manager = WebsocketManager(None, ["X"], lambda payload: payload, noop)
    manager.connected = True
    manager.subscribed_at = 100.0
    manager.market_status = {"NSE_EQ": "NORMAL_OPEN"}
    tick = SimpleNamespace(instrument_key="X")
    asyncio.run(manager._handle_payload({
        "packet_type": "live_feed", "ticks": [tick], "market_status": {},
    }))
    assert manager.received_live_packets == 1
    assert manager.received_live_ticks == 1
    assert manager.feed_fresh()


def test_market_info_and_initial_snapshot_are_sufficient_when_all_segments_closed():
    manager = WebsocketManager(None, ["X"], lambda payload: payload, noop)
    manager.connected = True
    manager.subscribed_at = 100.0
    asyncio.run(manager._handle_payload({
        "packet_type": "market_info", "ticks": [],
        "market_status": {"NSE_EQ": "NORMAL_CLOSE", "NSE_FO": "NORMAL_CLOSE"},
    }))
    tick = SimpleNamespace(instrument_key="X")
    asyncio.run(manager._handle_payload({
        "packet_type": "initial_feed", "ticks": [tick], "market_status": {},
    }))
    assert manager.market_closed is True
    assert manager.feed_fresh() is True
    assert manager.stale_keys() == []


def test_disconnect_invalidates_feed_freshness():
    manager = WebsocketManager(None, ["X"], lambda payload: payload, noop)
    manager.connected = True
    manager.subscribed_at = 100.0
    manager.market_status = {"NSE_EQ": "NORMAL_OPEN"}
    tick = SimpleNamespace(instrument_key="X")
    asyncio.run(manager._handle_payload({
        "packet_type": "live_feed", "ticks": [tick], "market_status": {},
    }))
    manager.connected = False
    assert manager.feed_fresh() is False


def test_unknown_market_state_does_not_claim_closed_market_readiness():
    manager = WebsocketManager(None, ["X"], lambda payload: payload, noop)
    manager.connected = True
    manager.subscribed_at = 100.0
    manager.market_status = {"NSE_EQ": "UNKNOWN_99"}
    assert manager.market_closed is False
    assert manager.feed_fresh() is False


def test_closing_end_and_normal_close_are_both_non_trading_market_states():
    manager = WebsocketManager(None, ["NSE_EQ|X", "NSE_FO|Y"], lambda payload: payload, noop)
    manager.connected = True
    manager.subscribed_at = 100.0
    asyncio.run(manager._handle_payload({
        "packet_type": "market_info", "ticks": [],
        "market_status": {
            "NSE_EQ": "CLOSING_END",
            "NSE_FO": "NORMAL_CLOSE",
        },
    }))
    assert manager.market_closed is True
    assert manager.market_active is False
    assert manager.eligible_keys() == []
    assert manager.stale_keys() == []


def test_market_info_and_live_feed_snapshot_are_sufficient_when_segments_are_closed():
    manager = WebsocketManager(None, ["NSE_EQ|X"], lambda payload: payload, noop)
    manager.connected = True
    manager.subscribed_at = 100.0
    asyncio.run(manager._handle_payload({
        "packet_type": "market_info", "ticks": [],
        "market_status": {"NSE_EQ": "CLOSING_END"},
    }))
    tick = SimpleNamespace(instrument_key="NSE_EQ|X")
    asyncio.run(manager._handle_payload({
        "packet_type": "live_feed", "ticks": [tick], "market_status": {},
    }))
    assert manager.market_closed is True
    assert manager.feed_fresh() is True
    assert manager.received_live_ticks == 1
    assert manager.blocked_market_ticks == 1

