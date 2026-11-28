import pandas as pd

from app.backtesting.engine import BacktestEngine
from app.backtesting.metrics import summarize_by_module


class CaptureSuite:
    def __init__(self):
        self.max_seen_end = None
        self.calls = 0

    def evaluate(self, symbol, five, one):
        self.calls += 1
        if len(one):
            self.max_seen_end = one.index[-1] + pd.Timedelta(minutes=1)
            assert self.max_seen_end <= five.index[-1] + pd.Timedelta(minutes=5)
        return []

    def mark_persisted(self, signal):
        raise AssertionError("no candidates expected in this test")


def test_signal_suite_backtest_never_passes_future_one_minute_bars():
    five_index = pd.date_range("2026-11-02 03:45:00+00:00", periods=35, freq="5min")
    one_index = pd.date_range("2026-11-02 03:45:00+00:00", periods=175, freq="1min")
    five = pd.DataFrame({
        "open": 100.0, "high": 101.0, "low": 99.0,
        "close": 100.5, "volume": 1000.0,
    }, index=five_index)
    one = pd.DataFrame({
        "open": 100.0, "high": 100.5, "low": 99.5,
        "close": 100.2, "volume": 100.0,
    }, index=one_index)
    suite = CaptureSuite()
    engine = BacktestEngine(signal_suite=suite)
    result = engine.run_signal_suite(five, one, "ABC")
    assert result.empty
    assert suite.calls > 0


def test_per_module_summary_keeps_strategy_results_separate():
    trades = pd.DataFrame([
        {"module": "A", "net_pnl": 10.0, "gross_pnl": 12.0, "entry": 100.0, "entry_exec": 100.0, "sl": 95.0, "holding_minutes": 5},
        {"module": "A", "net_pnl": -5.0, "gross_pnl": -3.0, "entry": 100.0, "entry_exec": 100.0, "sl": 95.0, "holding_minutes": 10},
        {"module": "B", "net_pnl": 8.0, "gross_pnl": 9.0, "entry": 100.0, "entry_exec": 100.0, "sl": 95.0, "holding_minutes": 7},
    ])
    summary = summarize_by_module(trades)
    assert summary["A"]["total_trades"] == 2
    assert summary["A"]["wins"] == 1
    assert summary["B"]["total_trades"] == 1
    assert summary["B"]["win_rate"] == 100.0
    assert summary["A"]["average_loss_pct"] == 5.0
