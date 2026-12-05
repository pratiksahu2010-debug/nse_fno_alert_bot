"""Live alert-only orchestration. One worker owns the market feed and serial signal pipeline."""
import asyncio, logging
from datetime import datetime,timezone
import pandas as pd
from sqlalchemy.orm import sessionmaker
from .market_data.upstox_client import UpstoxClient
from .market_data.websocket_manager import WebsocketManager
from .market_data.protobuf_decoder import decode_market_data_packet
from .market_data.candle_builder import CandleBuilder
from .market_data.models import Candle
from .market_data.gap_repair import merge_candle_history, parse_upstox_candles
from .market_data.universe import Universe
from .strategies.orb_gap import ORBGapStrategy
from .strategies.indicators import relative_volume, session_vwap
from .strategies.momentum_explosion import MomentumExplosionStrategy
from .strategies.signal_suite import SignalSuite
from .strategies.hybrid_call_put import HybridCallPutStrategy, HybridConfig
from .signals.coordinator import SignalCoordinator
from .actors.shadow_runtime import ShadowActorRegistry
from .risk.stop_loss import structural_stop
from .risk.targets import calculate_levels
from .alerts.formatter import format_signal, format_hybrid_signal
from .database.repositories import SignalRepository
from .database.models import TradeRow,SignalRow,SignalEventRow,OutboxRow,ModuleStateRow,RiskLevelRow
from sqlalchemy import update
from .signals.models import Signal

from .alerts.delivery_worker import DeliveryWorker
log=logging.getLogger(__name__)

class LiveRuntime:
    def __init__(self,settings,engine,universe_path=None):
        self.settings=settings; self.engine=engine; self.Session=sessionmaker(bind=engine,expire_on_commit=False)
        self.universe=Universe(universe_path or settings.universe_path); self.universe.validate(); self.client=None; self.ws=None; self.tasks=[]; self.running=False
        self.one=CandleBuilder(1); self.five=CandleBuilder(5); self.one_hist={}; self.hist={}; self.day_refs={}; self.open_ranges={}; self.orb_done=set()
        self._repair_lock=asyncio.Lock(); self.repair_blocked_keys=set()
        self.warmup_blocked_keys=set(); self.suite_warmup_blocked_keys=set()
        self.option_tasks=set(); self.option_enrichment_semaphore=asyncio.Semaphore(2)
        self.orb=ORBGapStrategy(settings.orb_range_minutes,settings.orb_entry_cutoff,settings.gap_min_pct)
        self.momentum=MomentumExplosionStrategy(settings.ema_fast,settings.ema_slow,settings.atr_period,settings.structure_lookback,settings.relative_volume_threshold,settings.atr_expansion_threshold,settings.momentum_entry_cutoff,settings.momentum_cooldown_minutes,settings.adx_min,settings.momentum_min_score)
        self.signal_suite=SignalSuite(
            settings.ema_fast, settings.ema_slow, settings.adx_min,
            getattr(settings, "signal_suite_rvol_min", 1.5),
            getattr(settings, "signal_suite_cooldown_minutes", 30),
            settings.momentum_entry_cutoff, settings.timezone,
        )
        self.hybrid=HybridCallPutStrategy(HybridConfig(
            enable_put=settings.enable_put, enable_call=settings.enable_call,
            adx_min=settings.hybrid_adx_min,
            rsi_put_min=settings.rsi_put_min, rsi_put_max=settings.rsi_put_max,
            rsi_call_min=settings.rsi_call_min, rsi_call_max=settings.rsi_call_max,
            ema_gap_max_pct=settings.ema_gap_max_pct, atr_pct_max=settings.atr_pct_max,
            vwap_dist_max_pct_call=settings.vwap_dist_max_pct_call,
            vwap_dist_tier_pct=settings.vwap_dist_tier_pct,
            rvol_min_call=settings.rvol_min_call, rvol_tier_min=settings.rvol_tier_min,
            window_start=settings.window_start, window_end=settings.window_end,
            sl_atr_mult=settings.hybrid_sl_atr_mult, tp_atr_mult=settings.hybrid_tp_atr_mult,
            exit_time=settings.hybrid_exit_time, paper_mode=settings.paper_mode,
        ), settings.timezone)
        self.hybrid_call_guarded=False
        self.option_expiry_cache={}
        self.option_contract_cache={}
        self.coordinator=SignalCoordinator()
        # Best-effort shadow observers; never authoritative for signals or alerts.
        self.shadow_actors=ShadowActorRegistry(mailbox_size=256,max_symbols=max(1,len(self.universe.instruments)))
    async def start(self):
        if not self.settings.upstox_access_token: raise RuntimeError('UPSTOX_ACCESS_TOKEN missing')
        self.client=UpstoxClient(self.settings.upstox_access_token)
        self.shadow_actors.start()
        self.ws=WebsocketManager(self.client,[x['instrument_key'] for x in self.universe.instruments],decode_market_data_packet,self.on_tick,stale_seconds=self.settings.websocket_stale_seconds,before_connect=self._repair_after_reconnect)
        await self._warmup()
        self._restore_module_state()
        self.tasks=[asyncio.create_task(self.ws.run(),name='upstox-v3-feed'),asyncio.create_task(DeliveryWorker(self.Session,self.settings).run(),name='telegram-outbox')]
        self.running=True
        log.info('Runtime started: universe=%s instruments=%d strategies=ORB_GAP,MOMENTUM_EXPLOSION',self.universe.version,len(self.universe.instruments))
    async def stop(self):
        self.running=False
        if self.ws:self.ws.stop()
        for t in self.tasks:t.cancel()
        for t in list(self.option_tasks): t.cancel()
        if self.tasks: await asyncio.gather(*self.tasks,return_exceptions=True)
        if self.option_tasks: await asyncio.gather(*list(self.option_tasks),return_exceptions=True)
        self.option_tasks.clear()
        await self.shadow_actors.stop()
        shadow_summary=self.shadow_actors.snapshot(); shadow_summary.pop('actors',None)
        log.info('Shadow actor summary: %s',shadow_summary)
        if self.client: await self.client.close()
    async def _repair_after_reconnect(self, now=None):
        """Backfill completed session candles before the feed resumes live subscriptions.

        Historical bars rebuild indicator context but are deliberately not replayed
        through strategy evaluation, preventing stale retroactive Telegram alerts.
        A symbol whose repair request or payload validation fails remains blocked
        from signal processing until a later reconnect repairs it successfully.
        """
        now=now or datetime.now(timezone.utc)
        if not self.universe.instruments:
            return
        async with self._repair_lock:
            semaphore=asyncio.Semaphore(4)
            repaired=0
            failed=[]
            async def repair(inst):
                nonlocal repaired
                key=inst['instrument_key']
                try:
                    async with semaphore:
                        five_response=await self.client.intraday_candles(key,'minutes',5)
                        five_data=five_response.get('data') if isinstance(five_response,dict) else None
                        if not isinstance(five_data,dict) or not isinstance(five_data.get('candles'),list):
                            raise ValueError('Upstox 5m intraday response is missing data.candles')
                        five=parse_upstox_candles(key,five_data['candles'],5,now=now,timezone_name=self.settings.timezone)
                        one=[]
                        if getattr(self.settings, "enable_signal_suite", False) or self.one_hist.get(key):
                            one_response=await self.client.intraday_candles(key,'minutes',1)
                            one_data=one_response.get('data') if isinstance(one_response,dict) else None
                            if not isinstance(one_data,dict) or not isinstance(one_data.get('candles'),list):
                                raise ValueError('Upstox 1m intraday response is missing data.candles')
                            one=parse_upstox_candles(key,one_data['candles'],1,now=now,timezone_name=self.settings.timezone)
                    # Merge by candle timestamp, not only after the newest bar: this
                    # repairs holes inside the retained session as well as the tail.
                    # Exchange history replaces partial live bars for matching times.
                    self.hist[key]=merge_candle_history(self.hist.get(key,[]),five)
                    if one or self.one_hist.get(key):
                        self.one_hist[key]=merge_candle_history(self.one_hist.get(key,[]),one)
                    self.repair_blocked_keys.discard(key)
                    self._refresh_previous_close_from_history(key, now)
                    if self.hist.get(key) and self.day_refs.get(key, {}).get('previous_close'):
                        self.warmup_blocked_keys.discard(key)
                    if len(self.one_hist.get(key, [])) >= 2:
                        self.suite_warmup_blocked_keys.discard(key)
                    repaired+=1
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.repair_blocked_keys.add(key)
                    failed.append(key)
                    log.warning('Candle gap repair failed for %s; signals remain blocked: %s',key,exc)
            await asyncio.gather(*(repair(inst) for inst in self.universe.instruments))
            completed_at=datetime.now(timezone.utc)
            for inst in self.universe.instruments:
                key=inst['instrument_key']
                if key not in self.repair_blocked_keys:
                    self._restore_opening_range_from_history(key,completed_at)
            # A cumulative daily volume counter jumps over all trades during a
            # disconnect. Discard the reconnect interval rather than attributing
            # the whole gap to one candle or creating partial OHLCV bars.
            self.one.reset_after_reconnect(completed_at)
            self.five.reset_after_reconnect(completed_at)
            log.info('Reconnect candle repair complete: repaired=%d/%d blocked=%d',repaired,len(self.universe.instruments),len(failed))

    def _restore_opening_range_from_history(self,key,now):
        """Rebuild today's ORB range and exact 09:15 open from repaired bars."""
        from datetime import time,timedelta
        from zoneinfo import ZoneInfo

        zone=ZoneInfo(self.settings.timezone)
        today=now.astimezone(zone).date()
        session_start=datetime.combine(today,time(9,15),tzinfo=zone)
        range_end=session_start+timedelta(minutes=self.settings.orb_range_minutes)
        today_bars=[]
        for candle in self.hist.get(key,[]):
            start=candle.start.astimezone(zone)
            end=candle.end.astimezone(zone)
            if start.date()==today:
                today_bars.append((start,end,candle))
        opening=next((c for start,_,c in today_bars if start.time().replace(tzinfo=None)==time(9,15)),None)
        if opening is not None:
            self.day_refs.setdefault(key,{})['open']=float(opening.open)
        range_bars=[c for start,end,c in today_bars if start>=session_start and end<=range_end]
        if range_bars:
            self.open_ranges[(key,today)]={
                'high':max(float(c.high) for c in range_bars),
                'low':min(float(c.low) for c in range_bars),
                'count':len(range_bars),
            }

    def _refresh_previous_close_from_history(self,key,now):
        """Roll the gap reference forward to the most recent completed prior session."""
        from zoneinfo import ZoneInfo

        local_day=now.astimezone(ZoneInfo(self.settings.timezone)).date()
        prior=[
            candle for candle in self.hist.get(key,[])
            if candle.end.astimezone(ZoneInfo(self.settings.timezone)).date()<local_day
        ]
        if prior:
            latest=max(prior,key=lambda candle:candle.end)
            self.day_refs.setdefault(key,{})['previous_close']=float(latest.close)

    def _remember_session_open(self,c):
        """Use the actual 09:15 five-minute candle open, never an arbitrary tick."""
        from datetime import time
        from zoneinfo import ZoneInfo

        local=c.start.astimezone(ZoneInfo(self.settings.timezone))
        if local.time().replace(tzinfo=None)==time(9,15):
            self.day_refs.setdefault(c.instrument_key,{})['open']=float(c.open)

    async def on_tick(self,tick):
        # Defense in depth: reject non-normal or unknown exchange segments even
        # if this method is invoked by a test, replay, or future alternate feed.
        if self.ws is not None and hasattr(self.ws, "instrument_market_open"):
            if not self.ws.instrument_market_open(tick.instrument_key):
                return
        # Never evaluate or alert on an instrument whose reconnect gap is unresolved.
        if tick.instrument_key in self.repair_blocked_keys:
            return
        # Non-blocking, bounded shadow fan-out. Signal processing below is unchanged.
        self.shadow_actors.submit(tick)
        self.one.add(tick); self.five.add(tick)
        now=tick.timestamp
        for c in self.one.flush_before(now): self._remember(c,1)
        for c in self.five.flush_before(now): await self._on_five(c)
    def _restore_module_state(self):
        """Restore today's deduplication and Momentum cooldown state after Render restart."""
        from datetime import datetime,timezone
        from sqlalchemy import select
        from zoneinfo import ZoneInfo
        today=datetime.now(ZoneInfo(self.settings.timezone)).date()
        with self.Session() as s:
            rows=s.scalars(select(SignalRow).where(SignalRow.timestamp>=datetime.combine(today,datetime.min.time(),tzinfo=ZoneInfo(self.settings.timezone)).astimezone(timezone.utc))).all()
            key_by_symbol={x['symbol']:x['instrument_key'] for x in self.universe.instruments}
            latest_momentum = {}
            latest_suite = {}
            for row in rows:
                stamp = row.timestamp
                # SQLite may return naive values for timezone-aware columns;
                # persisted signal timestamps are normalized to UTC.
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=timezone.utc)
                sig=Signal(row.signal_id,row.symbol,row.module,row.direction,row.setup,stamp,row.entry,{},row.relation)
                self.coordinator.ids.add(row.signal_id)
                self.coordinator.by_symbol_day.setdefault((row.symbol,stamp.date()),[]).append(sig)
                if row.module=='MOMENTUM_EXPLOSION':
                    prior = latest_momentum.get(row.symbol)
                    if prior is None or stamp > prior:
                        latest_momentum[row.symbol] = stamp
                suite = getattr(self, "signal_suite", None)
                if suite is not None and row.module in suite.MODULES:
                    suite_key = (row.module, row.symbol)
                    prior = latest_suite.get(suite_key)
                    if prior is None or stamp > prior:
                        latest_suite[suite_key] = stamp
                if row.module=='ORB_GAP' and row.symbol in key_by_symbol: self.orb_done.add((key_by_symbol[row.symbol],today))
            # Query order is not guaranteed: restore the newest persisted signal
            # per symbol so cooldown checks never compare against an older row.
            self.momentum.last_signal.update(latest_momentum)
            suite = getattr(self, "signal_suite", None)
            if suite is not None:
                suite.last_signal.update(latest_suite)
    async def _warmup(self):
        """Warm 5m indicators and prior close before accepting live entries."""
        from datetime import date,timedelta
        from zoneinfo import ZoneInfo
        from .market_data.models import Candle
        sem=asyncio.Semaphore(6); today=datetime.now(ZoneInfo(self.settings.timezone)).date(); end=today-timedelta(days=1); start=end-timedelta(days=28)
        async def load(inst):
            async with sem:
                key=inst['instrument_key']
                try:
                    hist=await self.client.historical_candles(key,'minutes',5,end.isoformat(),start.isoformat())
                    data=hist.get('data') if isinstance(hist,dict) else None
                    if not isinstance(data,dict) or not isinstance(data.get('candles'),list):
                        raise ValueError('Upstox historical 5m response is missing data.candles')
                    parsed=parse_upstox_candles(
                        key,data['candles'],5,
                        now=datetime.now(timezone.utc),
                        timezone_name=self.settings.timezone,
                    )
                    self.hist[key]=parsed[-500:]
                    # The final completed 5m candle in the historical response is the
                    # prior session close; avoid a separate daily endpoint call per symbol.
                    if parsed:
                        self.day_refs[key]={'previous_close':float(parsed[-1].close)}
                    if getattr(self.settings, "enable_signal_suite", False):
                        one_end = today - timedelta(days=1)
                        one_start = one_end - timedelta(days=5)
                        one_response = await self.client.historical_candles(
                            key, 'minutes', 1, one_end.isoformat(), one_start.isoformat()
                        )
                        one_data = one_response.get('data') if isinstance(one_response, dict) else None
                        if not isinstance(one_data, dict) or not isinstance(one_data.get('candles'), list):
                            raise ValueError('Upstox historical 1m response is missing data.candles')
                        one_parsed = parse_upstox_candles(
                            key, one_data['candles'], 1,
                            now=datetime.now(timezone.utc),
                            timezone_name=self.settings.timezone,
                        )
                        self.one_hist[key] = one_parsed[-1500:]
                except Exception as exc: log.warning('Warmup failed for %s: %s',key,exc)
        await asyncio.gather(*(load(x) for x in self.universe.instruments))
        missing = self._warmup_missing_keys()
        ready_count = len(self.universe.instruments) - len(missing)
        log.info(
            'Historical warmup complete: %d/%d instruments have usable 5m history and prior close',
            ready_count, len(self.universe.instruments),
        )
        self.warmup_blocked_keys = {
            inst['instrument_key'] for inst in self.universe.instruments
            if not self.hist.get(inst['instrument_key'])
        }
        self.suite_warmup_blocked_keys = {
            inst['instrument_key'] for inst in self.universe.instruments
            if getattr(self.settings, 'enable_signal_suite', False)
            and len(self.one_hist.get(inst['instrument_key'], [])) < 2
        }
        if self.warmup_blocked_keys or self.suite_warmup_blocked_keys:
            log.warning(
                'Warmup degraded: legacy_blocked=%d suite_blocked=%d; other instruments remain active',
                len(self.warmup_blocked_keys), len(self.suite_warmup_blocked_keys),
            )

    def _warmup_missing_keys(self):
        """Return instruments missing the minimum history required by enabled modules."""
        suite_enabled = bool(
            getattr(getattr(self, "settings", None), "enable_signal_suite", False)
        )
        one_history = getattr(self, "one_hist", {})
        return sorted(
            inst['instrument_key']
            for inst in self.universe.instruments
            if not self.hist.get(inst['instrument_key'])
            or not self.day_refs.get(inst['instrument_key'], {}).get('previous_close')
            or (suite_enabled and len(one_history.get(inst['instrument_key'], [])) < 2)
        )
    def _remember(self,c,minutes):
        target=self.one_hist if minutes==1 else self.hist
        df=target.setdefault(c.instrument_key,[])
        # Historical repair can close bars that the live builder was still holding
        # when the socket dropped. Ignore those delayed duplicates after backfill.
        if df and c.start<=df[-1].start: return
        df.append(c)
        # Retain bounded rolling history.
        if len(df)>1200: del df[:-1200]
    def _evaluate_orb(self,c,symbol,now,df=None):
        """Evaluate every completed post-range candle until a valid ORB signal or cutoff.

        This matches the backtest's scan-forward behavior. A non-breakout candle
        must not consume the day's ORB opportunity.
        """
        from datetime import timedelta
        from zoneinfo import ZoneInfo

        local=now.astimezone(ZoneInfo(self.settings.timezone))
        day=local.date()
        start=local.replace(hour=9,minute=15,second=0,microsecond=0)
        range_end=start+timedelta(minutes=self.settings.orb_range_minutes)
        day_key=(c.instrument_key,day)

        if c.start>=start and c.end<=range_end:
            state=self.open_ranges.setdefault(
                day_key,{"high":c.high,"low":c.low,"count":0}
            )
            state["high"]=max(state["high"],c.high)
            state["low"]=min(state["low"],c.low)
            state["count"]+=1
            return None

        if c.end<=range_end or day_key in self.orb_done:
            return None

        # Stop scanning after the strategy's local entry cutoff.
        if local.time().replace(tzinfo=None)>self.orb.cutoff:
            self.orb_done.add(day_key)
            return None

        state=self.open_ranges.get(day_key)
        expected=self.settings.orb_range_minutes//5
        refs=self.day_refs.get(c.instrument_key,{})
        if not state or state["count"]<expected:
            return None
        if not refs.get("open") or not refs.get("previous_close"):
            return None

        vwap = float(session_vwap(df).iloc[-1]) if df is not None and len(df) else None
        rvol = float(relative_volume(df).iloc[-1]) if df is not None and len(df) else None
        if vwap is not None and not pd.notna(vwap): vwap = None
        if rvol is not None and not pd.notna(rvol): rvol = None
        signal=self.orb.evaluate(
            symbol,refs["open"],refs["previous_close"],
            state["high"],state["low"],c,now,vwap=vwap,rvol=rvol
        )
        # Mark complete only after a real candidate is produced. A failed
        # first post-range candle leaves later completed candles eligible.
        # Candidate generation is not durable acceptance. The runtime marks
        # this day complete only after signal + outbox persistence succeeds.
        return signal

    async def _on_five(self,c):
        existing=self.hist.get(c.instrument_key,[])
        if existing and c.start<=existing[-1].start:
            return
        self._remember(c,5)
        self._remember_session_open(c)
        self._refresh_previous_close_from_history(c.instrument_key,c.end)
        rows=self.hist[c.instrument_key]
        await self._manage_trades(c, rows)
        if c.instrument_key in getattr(self, "warmup_blocked_keys", set()):
            return
        # Momentum enforces its own indicator warmup; ORB must still evaluate
        # from the first completed session candles even when historical warmup
        # for this instrument was unavailable.
        df=pd.DataFrame([{"open":x.open,"high":x.high,"low":x.low,"close":x.close,"volume":x.volume} for x in rows],index=pd.DatetimeIndex(pd.to_datetime([x.start for x in rows],utc=True)))
        inst=next((x for x in self.universe.instruments if x["instrument_key"]==c.instrument_key),None)
        if not inst:return
        symbol=inst["symbol"]; now=c.end
        if (hasattr(self,"hybrid") and hasattr(self,"Session")
                and (getattr(self.settings, "enable_put", False) or getattr(self.settings, "enable_call", False))):
            if not self._hybrid_has_open_trade(symbol) and not self._hybrid_daily_cap_reached(symbol, now):
                call_guarded=self._hybrid_call_guarded()
                candidate=self.hybrid.evaluate(symbol,df,call_guarded=False)
                if candidate:
                    await self._persist_hybrid_signal(
                        candidate,c,log_only=(candidate.direction=="CALL" and call_guarded)
                    )
        sig=self.momentum.evaluate(symbol,df)
        if sig: await self._persist_signal(sig,c)
        orb=self._evaluate_orb(c,symbol,now,df=df)
        if orb: await self._persist_signal(orb,c)
        if (getattr(self.settings, "enable_signal_suite", False)
                and c.instrument_key not in getattr(self, "suite_warmup_blocked_keys", set())):
            one_rows = self.one_hist.get(c.instrument_key, [])
            one_df = pd.DataFrame(
                [{"open":x.open,"high":x.high,"low":x.low,"close":x.close,"volume":x.volume} for x in one_rows],
                index=pd.DatetimeIndex(pd.to_datetime([x.start for x in one_rows], utc=True)),
            )
            for candidate in self.signal_suite.evaluate(symbol, df, one_df):
                if await self._persist_signal(candidate, c):
                    self.signal_suite.mark_persisted(candidate)
    def _hybrid_has_open_trade(self,symbol):
        import json
        from sqlalchemy import select
        with self.Session() as session:
            records=session.execute(select(TradeRow.state_json).join(
                SignalRow,TradeRow.signal_id==SignalRow.signal_id
            ).where(SignalRow.symbol==symbol,SignalRow.module=="HYBRID_CALL_PUT")).all()
        for (raw,) in records:
            try:
                if json.loads(raw).get("state") not in {"CLOSED","INVALIDATED","EXPIRED"}:
                    return True
            except (TypeError,ValueError):
                return True
        return False

    def _hybrid_daily_cap_reached(self,symbol,now):
        cap=int(getattr(self.settings,"max_signals_per_day",0) or 0)
        if cap<=0:
            return False
        from sqlalchemy import select
        from zoneinfo import ZoneInfo
        local=now.astimezone(ZoneInfo(self.settings.timezone))
        start=datetime.combine(local.date(),datetime.min.time(),tzinfo=local.tzinfo).astimezone(timezone.utc)
        with self.Session() as session:
            rows=session.scalars(select(SignalRow.signal_id).where(
                SignalRow.module=="HYBRID_CALL_PUT",SignalRow.timestamp>=start
            )).all()
        return len(rows)>=cap

    def _hybrid_call_guarded(self):
        if self.hybrid_call_guarded:
            return True
        import json
        with self.Session() as session:
            row=session.get(ModuleStateRow,"hybrid_call_guard")
        if row:
            try:
                self.hybrid_call_guarded=bool(json.loads(row.value_json).get("guarded"))
            except (TypeError,ValueError):
                self.hybrid_call_guarded=False
        return self.hybrid_call_guarded

    async def _persist_hybrid_signal(self,sig,candle,log_only=False):
        import json
        meta=sig.metadata
        levels={"entry":sig.entry,"sl":float(meta["sl"]),"tp1":float(meta["target"]),
                "tp2":float(meta["target"]),"rr":float(meta["rr"])}
        if sig.signal_id in self.coordinator.ids:
            return False
        self.coordinator.classify(sig)
        body=format_hybrid_signal(sig,levels)
        state={
            "state":"ENTRY_ACTIVE","strategy":"HYBRID_CALL_PUT","entry":sig.entry,
            "original_sl":levels["sl"],"trail_sl":levels["sl"],
            "tp1":levels["tp1"],"tp2":levels["tp2"],"target":levels["tp1"],
            "tier":meta["tier"],"paper_mode":bool(meta.get("paper_mode",True)),
            "signal_timestamp":sig.timestamp.isoformat(),
        }
        with self.Session() as session:
            if log_only:
                session.add(SignalRow(signal_id=sig.signal_id,symbol=sig.symbol,module=sig.module,
                    direction=sig.direction,setup=sig.setup,timestamp=sig.timestamp,entry=sig.entry,
                    metadata_json=json.dumps(sig.metadata),relation=sig.relation))
                session.flush()
                session.add(RiskLevelRow(signal_id=sig.signal_id,entry=levels["entry"],
                    stop_loss=levels["sl"],target_1=levels["tp1"],target_2=levels["tp2"]))
                session.add(TradeRow(signal_id=sig.signal_id,state_json=json.dumps(state)))
                session.add(SignalEventRow(signal_id=sig.signal_id,event="CALL_GUARD_LOG_ONLY",
                    payload_json=json.dumps({"reason":"call_performance_guard_active"})))
                session.commit()
                saved=True
            else:
                saved=SignalRepository(session).save_with_alert(sig,body,levels,state)
        if not saved:
            return False
        self.coordinator.accept(sig)
        if log_only:
            log.warning("CALL signal %s persisted log-only because performance guard is active",sig.signal_id)
        if not log_only and getattr(self.settings,"enable_option_context",False):
            task=asyncio.create_task(self._enrich_pending_option_context(sig,levels))
            self.option_tasks.add(task)
            task.add_done_callback(self.option_tasks.discard)
        return True

    async def _evaluate_hybrid_guards(self):
        import json
        from sqlalchemy import select
        from .alerts.telegram import TelegramClient
        from zoneinfo import ZoneInfo
        with self.Session() as session:
            records=session.execute(select(SignalRow.direction,TradeRow.state_json).join(
                TradeRow,TradeRow.signal_id==SignalRow.signal_id
            ).where(SignalRow.module=="HYBRID_CALL_PUT")).all()
            call_row=session.get(ModuleStateRow,"hybrid_call_guard")
        closed={"CALL":[],"PUT":[]}
        for direction,raw in records:
            try:
                state=json.loads(raw)
            except (TypeError,ValueError):
                continue
            if state.get("state")=="CLOSED" and state.get("net_r") is not None and direction in closed:
                closed[direction].append(float(state["net_r"]))
        call_values=closed["CALL"]
        guarded=self.hybrid_call_guarded
        if call_row:
            try:
                guarded=guarded or bool(json.loads(call_row.value_json).get("guarded",False))
            except (TypeError,ValueError):
                pass
        if len(call_values)>=int(self.settings.call_guard_min_signals) and sum(call_values)/len(call_values)<float(self.settings.call_guard_min_net_r):
            self.hybrid_call_guarded=True
            state={"guarded":True,"signals":len(call_values),
                   "net_r_per_trade":sum(call_values)/len(call_values),"notified":False}
            with self.Session() as session:
                row=session.get(ModuleStateRow,"hybrid_call_guard")
                if row:
                    try:
                        prior=json.loads(row.value_json)
                        state["notified"]=bool(prior.get("notified"))
                    except (TypeError,ValueError):
                        pass
                    row.value_json=json.dumps(state)
                else:
                    session.add(ModuleStateRow(key="hybrid_call_guard",value_json=json.dumps(state)))
                session.commit()
            guarded=True
        if guarded:
            with self.Session() as session:
                row=session.get(ModuleStateRow,"hybrid_call_guard")
                try:
                    state=json.loads(row.value_json) if row else {"notified":False}
                except (TypeError,ValueError):
                    state={"notified":False}
            if not state.get("notified"):
                client=TelegramClient(self.settings.telegram_bot_token,self.settings.telegram_chat_id)
                try:
                    average=sum(call_values)/len(call_values) if call_values else 0.0
                    await client.send(
                        f"CALL performance guard activated: {len(call_values)} completed calls, "
                        f"net average {average:.3f}R. New CALL signals are log-only; PUT is unchanged."
                    )
                    state.update({"guarded":True,"notified":True})
                    with self.Session() as session:
                        row=session.get(ModuleStateRow,"hybrid_call_guard")
                        if row:
                            row.value_json=json.dumps(state)
                        else:
                            session.add(ModuleStateRow(key="hybrid_call_guard",value_json=json.dumps(state)))
                        session.commit()
                except Exception as exc:
                    log.warning("CALL guard notification pending retry: %s",exc)
                finally:
                    await client.close()

        put_values=closed["PUT"]
        if len(put_values)>=int(self.settings.put_guard_min_signals) and sum(put_values)/len(put_values)<float(self.settings.put_guard_min_net_r):
            now=datetime.now(ZoneInfo(self.settings.timezone))
            iso=now.isocalendar()
            key=f"hybrid_put_week_warning_{iso.year}_{iso.week:02d}"
            with self.Session() as session:
                already=session.get(ModuleStateRow,key)
            if not already:
                client=TelegramClient(self.settings.telegram_bot_token,self.settings.telegram_chat_id)
                try:
                    average=sum(put_values)/len(put_values)
                    await client.send(
                        f"Weekly PUT performance warning: {len(put_values)} completed puts, "
                        f"net average {average:.3f}R (<{self.settings.put_guard_min_net_r:.2f}R). Review paper results."
                    )
                    with self.Session() as session:
                        session.add(ModuleStateRow(key=key,value_json=json.dumps({
                            "signals":len(put_values),"net_r_per_trade":average
                        })))
                        session.commit()
                except Exception as exc:
                    log.warning("PUT weekly warning notification failed: %s",exc)
                finally:
                    await client.close()

    async def _manage_trades(self,c,rows):
        """Advance persisted trade lifecycle from completed underlying 5m bars."""
        import json
        from sqlalchemy import select
        from .risk.trade_manager import TradeState
        prior=rows[:-1][-3:]
        hybrid_closed=False
        with self.Session() as s:
            records=s.execute(select(TradeRow,SignalRow).join(SignalRow,TradeRow.signal_id==SignalRow.signal_id).where(SignalRow.symbol==next((x['symbol'] for x in self.universe.instruments if x['instrument_key']==c.instrument_key),''))).all()
            for trade,signal in records:
                data=json.loads(trade.state_json)
                if data.get('state') in {'CLOSED','INVALIDATED','EXPIRED'}: continue
                if signal.module=="HYBRID_CALL_PUT":
                    from datetime import time as clock_time
                    from zoneinfo import ZoneInfo
                    if c.end<=signal.timestamp:
                        continue
                    side=signal.direction
                    stop=float(data["original_sl"])
                    target=float(data["target"])
                    stop_hit=(c.low<=stop) if side=="CALL" else (c.high>=stop)
                    target_hit=(c.high>=target) if side=="CALL" else (c.low<=target)
                    local_end=c.end.astimezone(ZoneInfo(self.settings.timezone))
                    if stop_hit:
                        outcome,exit_price="SL",stop
                    elif target_hit:
                        outcome,exit_price="TP",target
                    elif local_end.time().replace(tzinfo=None)>=clock_time.fromisoformat(self.settings.hybrid_exit_time):
                        outcome,exit_price="TIME",float(c.close)
                    else:
                        continue
                    entry=float(data["entry"])
                    risk=abs(entry-stop)
                    gross_points=(exit_price-entry) if side=="CALL" else (entry-exit_price)
                    gross_r=gross_points/risk if risk>0 else 0.0
                    cost_r=(entry*0.0004)/risk if risk>0 else 0.0
                    net_r=gross_r-cost_r
                    data.update({"state":"CLOSED","outcome":outcome,"exit":exit_price,
                        "exit_timestamp":c.end.isoformat(),"gross_r":gross_r,
                        "cost_r":cost_r,"net_r":net_r})
                    trade.state_json=json.dumps(data)
                    s.add(SignalEventRow(signal_id=trade.signal_id,event="TRADE_CLOSED",
                        payload_json=json.dumps({"outcome":outcome,"exit":exit_price,
                        "gross_r":gross_r,"cost_r":cost_r,"net_r":net_r,"candle_end":c.end.isoformat()})))
                    hybrid_closed=True
                    continue
                state=TradeState(status=data.get('state','ENTRY_ACTIVE'),tp1_hit=bool(data.get('tp1_hit')),stop=float(data.get('trail_sl',data.get('original_sl'))),entry=float(data['entry']),direction=signal.direction,original_stop=float(data['original_sl']))
                swing=None
                if prior: swing=min(x.low for x in prior) if signal.direction=='CALL' else max(x.high for x in prior)
                events=state.on_candle(c.high,c.low,float(data['tp1']),float(data['tp2']),swing)
                if not events and state.status==data.get('state') and state.stop==float(data.get('trail_sl',data.get('original_sl'))): continue
                data.update({'state':state.status,'tp1_hit':state.tp1_hit,'trail_sl':state.stop})
                trade.state_json=json.dumps(data)
                for event in events: s.add(SignalEventRow(signal_id=trade.signal_id,event=event,payload_json=json.dumps({'stop':state.stop,'candle_end':c.end.isoformat()})))
            s.commit()
        if hybrid_closed:
            await self._evaluate_hybrid_guards()
    async def _resolve_option_context(self, sig):
        """Resolve a verified near-ATM option quote; never submit an order."""
        from datetime import date
        from .market_data.options import resolve_nearest_option, resolve_hybrid_option_suggestions
        if not getattr(self.settings, "enable_option_context", False):
            return {"status": "UNAVAILABLE", "reason": "option_context_disabled"}
        instrument = next(
            (item for item in self.universe.instruments if item["symbol"] == sig.symbol),
            None,
        )
        if instrument is None:
            return {"status": "UNAVAILABLE", "reason": "underlying_instrument_not_found"}
        underlying_key = instrument["instrument_key"]
        today = sig.timestamp.astimezone(__import__("zoneinfo").ZoneInfo(self.settings.timezone)).date()
        cache_key = (underlying_key, today.isoformat())
        try:
            expiry = self.option_expiry_cache.get(cache_key)
            contracts = self.option_contract_cache.get(cache_key)
            if expiry is None or contracts is None:
                contracts_payload = await asyncio.wait_for(
                    self.client.option_contracts(underlying_key), timeout=5
                )
                contracts = contracts_payload.get("data") if isinstance(contracts_payload, dict) else None
                if not isinstance(contracts, list):
                    return {"status": "UNAVAILABLE", "reason": "invalid_option_contract_response"}
                expiries = set()
                for contract in contracts:
                    if not isinstance(contract, dict) or not contract.get("expiry"):
                        continue
                    try:
                        candidate = date.fromisoformat(str(contract["expiry"])[:10])
                    except ValueError:
                        continue
                    if candidate >= today:
                        expiries.add(candidate)
                if not expiries:
                    return {"status": "UNAVAILABLE", "reason": "no_valid_future_expiry"}
                expiry = min(expiries).isoformat()
                self.option_expiry_cache[cache_key] = expiry
                self.option_contract_cache[cache_key] = contracts
            chain = await asyncio.wait_for(
                self.client.option_chain(underlying_key, expiry), timeout=5
            )
            if sig.module=="HYBRID_CALL_PUT":
                return resolve_hybrid_option_suggestions(chain,sig.direction,sig.entry,expiry,contracts)
            result = resolve_nearest_option(
                chain, sig.direction, sig.entry, expiry,
                max_spread_pct=getattr(self.settings, "option_max_spread_pct", 2.0),
                min_volume=getattr(self.settings, "option_min_volume", 1),
                min_open_interest=getattr(self.settings, "option_min_open_interest", 1),
            )
            return result
        except Exception as exc:
            log.warning("Option context unavailable for %s: %s", sig.symbol, exc)
            return {"status": "UNAVAILABLE", "reason": "upstox_option_lookup_failed"}

    async def _enrich_pending_option_context(self, sig, levels):
        """Best-effort quote enrichment; update only alerts not yet leased by Telegram."""
        try:
            async with self.option_enrichment_semaphore:
                option_context = await self._resolve_option_context(sig)
            body = (format_hybrid_signal(sig, levels, options=option_context)
                    if sig.module=="HYBRID_CALL_PUT" else format_signal(sig, levels, options=option_context))

            def update_pending():
                with self.Session() as session:
                    result = session.execute(
                        update(OutboxRow)
                        .where(
                            OutboxRow.alert_id == sig.signal_id,
                            OutboxRow.status == "PENDING",
                        )
                        .values(body=body)
                        .execution_options(synchronize_session=False)
                    )
                    session.commit()
                    return result.rowcount == 1

            updated = await asyncio.to_thread(update_pending)
            if not updated:
                log.info(
                    "Option context resolved for %s after its alert was leased or sent; "
                    "keeping the already-queued alert unchanged",
                    sig.signal_id,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Asynchronous option enrichment failed for %s", sig.signal_id)

    async def _persist_signal(self,sig,candle):
        atr=float(sig.metadata.get('atr') or max(candle.high-candle.low,0))
        sl=structural_stop(sig,atr,self.settings.sl_atr_buffer)
        if sl is None: log.info('Rejected %s: structural stop unavailable',sig.signal_id); return
        levels=calculate_levels(sig.entry,sl,sig.direction,self.settings.target_1_r,self.settings.target_2_r)
        # Do not advance process-local deduplication/cooldown until the
        # signal, risk levels, trade state and alert outbox commit atomically.
        if sig.signal_id in self.coordinator.ids:
            return False
        self.coordinator.classify(sig)
        # Option-chain REST calls are enrichment only; never block feed processing.
        option_context = {
            "status": "UNAVAILABLE",
            "reason": "asynchronous_lookup_pending" if getattr(self.settings, "enable_option_context", False) else "option_context_disabled",
        }
        body=format_signal(sig,levels,options=option_context)
        with self.Session() as s:
            repo=SignalRepository(s)
            saved=repo.save_with_alert(
                sig,body,levels,
                {'state':'ENTRY_ACTIVE','entry':sig.entry,**levels,'original_sl':sl,'tp1_hit':False,'trail_sl':sl}
            )
        if not saved:
            return False
        self.coordinator.accept(sig)
        if getattr(self.settings, "enable_option_context", False):
            task = asyncio.create_task(self._enrich_pending_option_context(sig, levels))
            self.option_tasks.add(task)
            task.add_done_callback(self.option_tasks.discard)
        if sig.module == 'MOMENTUM_EXPLOSION':
            self.momentum.last_signal[sig.symbol] = sig.timestamp
        if sig.module == 'ORB_GAP':
            key = next((x['instrument_key'] for x in self.universe.instruments if x['symbol'] == sig.symbol), None)
            if key:
                self.orb_done.add((key, sig.timestamp.astimezone(__import__('zoneinfo').ZoneInfo(self.settings.timezone)).date()))
        return True
