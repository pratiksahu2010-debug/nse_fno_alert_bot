import asyncio
import json
import logging
import random
import time
import uuid

import websockets

log = logging.getLogger(__name__)


class WebsocketManager:
    """Upstox V3 stream with explicit transport, snapshot and live-feed state."""
    ACTIVE_MARKET_STATES = {"NORMAL_OPEN"}

    def __init__(self, client, keys, decoder, on_tick, mode="full", stale_seconds=90, batch_size=500, before_connect=None):
        self.client = client
        self.keys = list(dict.fromkeys(keys))
        self.decoder = decoder
        self.on_tick = on_tick
        self.mode = mode
        self.stale_seconds = stale_seconds
        self.batch_size = batch_size
        self.last_seen = {}
        self.snapshot_seen = {}
        self.running = False
        self.connected = False
        self.subscribed_at = None
        self.last_packet_at = None
        self.last_market_info_at = None
        self.last_initial_snapshot_at = None
        self.last_live_packet_at = None
        self.last_live_tick_at = None
        self.last_tick_at = None
        self.market_status = {}
        self.cas_market_status = {}
        self.pre_open_session_status = {}
        self.received_packets = 0
        self.received_initial_packets = 0
        self.received_live_packets = 0
        self.received_market_info_packets = 0
        self.received_ticks = 0
        self.received_live_ticks = 0
        self.blocked_market_ticks = 0
        self.reconnect_count = 0
        self.connection_attempts = 0
        self.before_connect = before_connect

    async def _subscribe(self, ws):
        for i in range(0, len(self.keys), self.batch_size):
            msg = {"guid": str(uuid.uuid4()), "method": "sub", "data": {"mode": self.mode, "instrumentKeys": self.keys[i:i + self.batch_size]}}
            await ws.send(json.dumps(msg).encode())

    async def _handle_payload(self, payload):
        """Record protocol lifecycle separately from decoded instrument ticks."""
        if isinstance(payload, str):
            log.warning("Ignoring unexpected text frame from V3 feed")
            return
        received_at = time.time()
        self.last_packet_at = received_at
        self.received_packets += 1
        decoded = self.decoder(payload)
        if isinstance(decoded, dict):
            packet_type = decoded.get("packet_type", "unknown")
            ticks = decoded.get("ticks", [])
            market_status = decoded.get("market_status", {})
            cas_market_status = decoded.get("cas_market_status", {})
            pre_open_session_status = decoded.get("pre_open_session_status", {})
        else:
            packet_type = "live_feed" if decoded else "unknown"
            ticks = decoded
            market_status = {}
            cas_market_status = {}
            pre_open_session_status = {}
        if packet_type == "market_info":
            self.received_market_info_packets += 1
            self.last_market_info_at = received_at
            self.market_status = dict(market_status or {})
            self.cas_market_status = dict(cas_market_status or {})
            self.pre_open_session_status = dict(pre_open_session_status or {})
            if self.received_market_info_packets == 1:
                log.info("Upstox V3 market_info received: segments=%s", self.market_status)
            return
        if packet_type == "initial_feed":
            self.received_initial_packets += 1
            self.last_initial_snapshot_at = received_at
            if self.received_initial_packets == 1:
                log.info("Upstox V3 initial snapshot received")
        elif packet_type == "live_feed":
            self.received_live_packets += 1
            self.last_live_packet_at = received_at
            if self.received_live_packets == 1:
                log.info("Upstox V3 first live_feed packet received")
        else:
            log.warning("Upstox V3 packet has unrecognized type: %s", packet_type)
            return
        for tick in ticks:
            self.received_ticks += 1
            if packet_type == "initial_feed":
                self.snapshot_seen[tick.instrument_key] = received_at
                continue
            else:
                self.last_seen[tick.instrument_key] = received_at
                self.last_live_tick_at = received_at
                self.last_tick_at = received_at
                self.received_live_ticks += 1
                if self.received_live_ticks == 1:
                    log.info("Upstox V3 first live market tick received")
                # Only an explicitly NORMAL_OPEN segment may reach strategies.
                if self.instrument_market_open(tick.instrument_key):
                    await self.on_tick(tick)
                else:
                    self.blocked_market_ticks += 1

    async def run(self):
        self.running = True
        delay = 1
        while self.running:
            connected_at = None
            try:
                if self.before_connect is not None:
                    await self.before_connect()
                auth = await self.client.authorize_market_feed()
                data = auth.get("data", {})
                url = data.get("authorized_redirect_uri") or data.get("authorizedRedirectUri")
                if not url:
                    raise RuntimeError("Upstox authorize response missing authorized redirect URI")
                async with websockets.connect(url, ping_interval=20, ping_timeout=20, max_size=8000000, open_timeout=20) as ws:
                    connected_at = time.monotonic()
                    self.connection_attempts += 1
                    if self.connection_attempts > 1:
                        self.reconnect_count += 1
                    self.connected = True
                    self.subscribed_at = None
                    self.last_packet_at = None
                    self.last_market_info_at = None
                    self.last_initial_snapshot_at = None
                    self.last_live_packet_at = None
                    self.last_live_tick_at = None
                    self.last_tick_at = None
                    self.market_status = {}
                    self.cas_market_status = {}
                    self.pre_open_session_status = {}
                    self.blocked_market_ticks = 0
                    self.last_seen.clear()
                    self.snapshot_seen.clear()
                    log.info("Upstox V3 websocket connected; sending subscriptions: instruments=%d mode=%s", len(self.keys), self.mode)
                    await self._subscribe(ws)
                    self.subscribed_at = time.time()
                    log.info("Upstox V3 subscription messages sent: instruments=%d", len(self.keys))
                    async for payload in ws:
                        await self._handle_payload(payload)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Upstox V3 stream disconnected")
            finally:
                was_connected = self.connected
                self.connected = False
                if was_connected:
                    log.warning("Upstox V3 websocket transport disconnected")
                if connected_at is not None and time.monotonic() - connected_at >= 30:
                    delay = 1
            if self.running:
                await asyncio.sleep(delay + random.random())
                delay = min(delay * 2, 60)

    @property
    def market_closed(self):
        # Upstox reports CLOSING_END after the closing phase, including on
        # weekends/holidays. It is non-trading just like NORMAL_CLOSE.
        non_trading = {"NORMAL_CLOSE", "CLOSING_END"}
        return bool(self.market_status and all(
            status in non_trading for status in self.market_status.values()
        ))

    @property
    def market_active(self):
        # Pre-open, closing, CAS and unknown states are not normal trading.
        return any(
            status == "NORMAL_OPEN"
            and segment not in self.cas_market_status
            and segment not in self.pre_open_session_status
            for segment, status in self.market_status.items()
        )

    def instrument_market_open(self, instrument_key):
        """Fail closed unless this instrument's exchange segment is NORMAL_OPEN."""
        segment = str(instrument_key).split("|", 1)[0]
        if segment in self.cas_market_status or segment in self.pre_open_session_status:
            return False
        if segment in self.market_status:
            return self.market_status[segment] == "NORMAL_OPEN"
        # Synthetic keys used by isolated tests have no exchange prefix.
        return bool(self.market_active and "|" not in str(instrument_key))

    def stop(self):
        self.running = False

    def tick_age_seconds(self, now=None):
        if self.last_live_tick_at is None:
            return None
        return max(0.0, (time.time() if now is None else now) - self.last_live_tick_at)

    def packet_age_seconds(self, now=None):
        if self.last_packet_at is None:
            return None
        return max(0.0, (time.time() if now is None else now) - self.last_packet_at)

    def feed_fresh(self, now=None):
        """Require live updates in active sessions; accept a synchronized closed-market feed."""
        if not self.connected or self.subscribed_at is None:
            return False
        if self.market_closed:
            # Outside trading hours, Upstox may send market_info without any
            # instrument snapshot or live ticks. The market_info packet arrives
            # after the authenticated socket and subscription are established;
            # the separate historical warm-up validates the instrument data.
            return self.last_market_info_at is not None
        packet_age = self.packet_age_seconds(now)
        tick_age = self.tick_age_seconds(now)
        return bool(self.market_active and self.last_live_packet_at is not None and packet_age is not None and packet_age <= self.stale_seconds and tick_age is not None and tick_age <= self.stale_seconds)

    def eligible_keys(self):
        """Instrument keys whose exchange segment is explicitly NORMAL_OPEN."""
        return [key for key in self.keys if self.instrument_market_open(key)]

    def unclassified_keys(self):
        """Subscribed instruments whose exchange segment has no known market state."""
        unknown = []
        for key in self.keys:
            value = str(key)
            if "|" in value:
                segment = value.split("|", 1)[0]
                if segment not in self.market_status:
                    unknown.append(key)
            elif not self.market_status:
                unknown.append(key)
        return unknown

    def stale_keys(self):
        if self.market_closed:
            return []
        now = time.time()
        return [
            key for key in self.eligible_keys()
            if now - self.last_seen.get(key, 0) > self.stale_seconds
        ]
