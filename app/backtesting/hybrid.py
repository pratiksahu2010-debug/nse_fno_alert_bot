"""Underlying-only Hybrid CALL/PUT replay using the exact live strategy evaluator."""
from datetime import time
from zoneinfo import ZoneInfo
import pandas as pd

from ..strategies.hybrid_call_put import HybridCallPutStrategy, HybridConfig


ROUND_TRIP_COST_PCT = 0.0004


def _local_index(index, timezone_name="Asia/Kolkata"):
    return index.tz_localize(timezone_name) if index.tz is None else index.tz_convert(timezone_name)


def simulate_hybrid_trade(df, signal, signal_index, config=None, cost_pct=ROUND_TRIP_COST_PCT,
                          timezone_name="Asia/Kolkata"):
    cfg = config or HybridConfig()
    entry = float(signal.entry)
    atr = float(signal.metadata["atr"])
    risk = cfg.sl_atr_mult * atr
    stop = float(signal.metadata["sl"])
    target = float(signal.metadata["target"])
    direction = signal.direction
    local = _local_index(df.index, timezone_name)
    signal_day = signal.timestamp.astimezone(ZoneInfo(timezone_name)).date() if signal.timestamp.tzinfo else signal.timestamp.date()
    future_positions = range(signal_index + 1, len(df))
    exit_price = None
    exit_stamp = None
    outcome = None

    for j in future_positions:
        bar = df.iloc[j]
        bar_end = df.index[j] + pd.Timedelta(minutes=5)
        bar_end_local = (bar_end.tz_localize(timezone_name) if bar_end.tzinfo is None else bar_end.tz_convert(timezone_name))
        if bar_end_local.date() != signal_day:
            break
        if direction == "CALL":
            stop_hit = float(bar.low) <= stop
            target_hit = float(bar.high) >= target
        else:
            stop_hit = float(bar.high) >= stop
            target_hit = float(bar.low) <= target
        if stop_hit:  # Conservative: SL wins if both levels are touched.
            exit_price, outcome, exit_stamp = stop, "SL", bar_end
            break
        if target_hit:
            exit_price, outcome, exit_stamp = target, "TP", bar_end
            break
        if bar_end_local.time().replace(tzinfo=None) >= time.fromisoformat(cfg.exit_time):
            exit_price, outcome, exit_stamp = float(bar.close), "TIME", bar_end
            break

    if exit_price is None:
        return None
    gross_points = exit_price - entry if direction == "CALL" else entry - exit_price
    gross_r = gross_points / risk
    cost_r = (entry * cost_pct) / risk
    net_r = gross_r - cost_r
    return {
        "signal_id": signal.signal_id, "symbol": signal.symbol, "module": signal.module,
        "direction": direction, "tier": signal.metadata["tier"], "timestamp": signal.timestamp,
        "exit_timestamp": exit_stamp, "entry": entry, "sl": stop, "target": target,
        "exit": exit_price, "exit_index": j, "outcome": outcome, "gross_r": gross_r, "cost_r": cost_r,
        "net_r": net_r, "holding_minutes": (exit_stamp - signal.timestamp).total_seconds() / 60,
        **{key: signal.metadata[key] for key in (
            "atr", "ema9", "ema21", "vwap", "rsi", "adx", "plus_di", "minus_di",
            "rvol", "ema_gap_pct", "atr_pct", "vwap_dist_pct"
        )},
    }


class HybridBacktestEngine:
    def __init__(self, config=None, timezone_name="Asia/Kolkata", cost_pct=ROUND_TRIP_COST_PCT):
        self.config = config or HybridConfig()
        self.timezone_name = timezone_name
        self.cost_pct = cost_pct
        self.strategy = HybridCallPutStrategy(self.config, timezone_name)

    def run(self, frame, symbol):
        history = frame.sort_index().copy()
        if not isinstance(history.index, pd.DatetimeIndex):
            raise ValueError("Hybrid replay requires a DatetimeIndex")
        if history.index.has_duplicates:
            raise ValueError("Hybrid replay rejects duplicate timestamps")
        rows = []
        last_exit = -1
        for i in range(39, len(history)):
            if i <= last_exit:
                continue
            signal = self.strategy.evaluate(symbol, history.iloc[:i + 1])
            if signal is None:
                continue
            trade = simulate_hybrid_trade(
                history, signal, i, self.config, self.cost_pct, self.timezone_name
            )
            if trade is None:
                continue
            rows.append(trade)
            if trade["exit_timestamp"] is not None:
                last_exit = int(trade["exit_index"])
        return pd.DataFrame(rows)


def summarize_hybrid(trades, timezone_name="Asia/Kolkata", session_days=None):
    if trades is None or trades.empty:
        return {"trades": 0, "tp_count": 0, "sl_count": 0, "time_count": 0,
                "win_pct": 0.0, "net_r_per_trade": 0.0, "total_net_r": 0.0,
                "profit_factor_r": None, "max_drawdown_r": 0.0, "signals_per_day": 0.0,
                "active_days": 0, "tier_a_trades": 0, "tier_b_trades": 0}
    ordered = trades.sort_values(["exit_timestamp", "symbol"]).reset_index(drop=True)
    net = ordered.net_r.astype(float)
    equity = net.cumsum()
    drawdown = equity - equity.cummax().clip(lower=0)
    local_dates = pd.to_datetime(ordered.timestamp, utc=True).dt.tz_convert(timezone_name).dt.date
    days = max(1, len(session_days) if session_days is not None else local_dates.nunique())
    return {
        "trades": int(len(ordered)),
        "tp_count": int((ordered.outcome == "TP").sum()),
        "sl_count": int((ordered.outcome == "SL").sum()),
        "time_count": int((ordered.outcome == "TIME").sum()),
        "win_pct": round(float((net > 0).mean() * 100), 2),
        "net_r_per_trade": round(float(net.mean()), 4),
        "total_net_r": round(float(net.sum()), 4),
        "profit_factor_r": round(float(net[net > 0].sum() / abs(net[net < 0].sum())), 4) if (net < 0).any() else None,
        "max_drawdown_r": round(float(abs(drawdown.min())), 4),
        "signals_per_day": round(len(ordered) / days, 3),
        "active_days": int(local_dates.nunique()),
        "tier_a_trades": int((ordered.tier == "A").sum()),
        "tier_b_trades": int((ordered.tier == "B").sum()),
    }


def build_hybrid_report(trades, timezone_name="Asia/Kolkata", session_days=None):
    report = {}
    for side in ("CALL", "PUT"):
        side_trades = trades[trades.direction == side] if not trades.empty else trades
        report[side] = {"ALL": summarize_hybrid(side_trades, timezone_name, session_days)}
        for tier in ("A", "B"):
            group = side_trades[side_trades.tier == tier] if not side_trades.empty else side_trades
            report[side][f"TIER_{tier}"] = summarize_hybrid(group, timezone_name, session_days)
            if not group.empty:
                group_local = pd.to_datetime(group.timestamp, utc=True).dt.tz_convert(timezone_name)
                report[side][f"TIER_{tier}_BEFORE_2026_11_09"] = summarize_hybrid(
                    group[group_local.dt.date < pd.Timestamp("2026-11-09").date()], timezone_name, session_days
                )
                report[side][f"TIER_{tier}_FROM_2026_11_09"] = summarize_hybrid(
                    group[group_local.dt.date >= pd.Timestamp("2026-11-09").date()], timezone_name, session_days
                )
        if not side_trades.empty:
            local = pd.to_datetime(side_trades.timestamp, utc=True).dt.tz_convert(timezone_name)
            before = side_trades[local.dt.date < pd.Timestamp("2026-11-09").date()]
            after = side_trades[local.dt.date >= pd.Timestamp("2026-11-09").date()]
            report[side]["BEFORE_2026_11_09"] = summarize_hybrid(before, timezone_name, session_days)
            report[side]["FROM_2026_11_09"] = summarize_hybrid(after, timezone_name, session_days)
        else:
            report[side]["BEFORE_2026_11_09"] = summarize_hybrid(side_trades, timezone_name, session_days)
            report[side]["FROM_2026_11_09"] = summarize_hybrid(side_trades, timezone_name, session_days)
    report["COMBINED"] = {"ALL": summarize_hybrid(trades, timezone_name, session_days)}
    if not trades.empty:
        local = pd.to_datetime(trades.timestamp, utc=True).dt.tz_convert(timezone_name)
        for tier in ("A", "B"):
            report["COMBINED"][f"TIER_{tier}"] = summarize_hybrid(trades[trades.tier == tier], timezone_name, session_days)
        report["COMBINED"]["BEFORE_2026_11_09"] = summarize_hybrid(trades[local.dt.date < pd.Timestamp("2026-11-09").date()], timezone_name, session_days)
        report["COMBINED"]["FROM_2026_11_09"] = summarize_hybrid(trades[local.dt.date >= pd.Timestamp("2026-11-09").date()], timezone_name, session_days)
    put_all = report["PUT"]["ALL"]
    report["WARNINGS"] = {
        "put_below_0_10r_after_50": bool(put_all["trades"] >= 50 and put_all["net_r_per_trade"] < 0.10),
        "same_period_used_for_strategy_selection": True,
        "call_side_not_validated": True,
        "call_note": "CALL rules are experimental and must remain behind the per-side performance guard.",
        "overfit_note": "The requested six-week sample was used during strategy selection; these results are in-sample and require a later untouched out-of-sample period.",
    }
    return report
