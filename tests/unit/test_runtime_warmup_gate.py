from types import SimpleNamespace

from app.runtime import LiveRuntime


def make_runtime(history, day_refs):
    runtime = LiveRuntime.__new__(LiveRuntime)
    runtime.universe = SimpleNamespace(
        instruments=[
            {"instrument_key": "NSE_EQ|AAA"},
            {"instrument_key": "NSE_EQ|BBB"},
            {"instrument_key": "NSE_EQ|CCC"},
        ]
    )
    runtime.hist = history
    runtime.day_refs = day_refs
    return runtime


def test_warmup_missing_keys_requires_history_and_previous_close():
    runtime = make_runtime(
        {
            "NSE_EQ|AAA": [object()],
            "NSE_EQ|BBB": [object()],
            "NSE_EQ|CCC": [],
        },
        {
            "NSE_EQ|AAA": {"previous_close": 100.0},
            "NSE_EQ|BBB": {},
            "NSE_EQ|CCC": {"previous_close": 300.0},
        },
    )

    assert runtime._warmup_missing_keys() == ["NSE_EQ|BBB", "NSE_EQ|CCC"]


def test_warmup_missing_keys_is_empty_when_all_symbols_have_context():
    runtime = make_runtime(
        {
            "NSE_EQ|AAA": [object()],
            "NSE_EQ|BBB": [object()],
            "NSE_EQ|CCC": [object()],
        },
        {
            "NSE_EQ|AAA": {"previous_close": 100.0},
            "NSE_EQ|BBB": {"previous_close": 200.0},
            "NSE_EQ|CCC": {"previous_close": 300.0},
        },
    )

    assert runtime._warmup_missing_keys() == []
