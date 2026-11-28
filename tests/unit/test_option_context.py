from app.market_data.options import resolve_nearest_option


def chain():
    return {
        "data": [
            {
                "strike_price": 100,
                "call_options": {
                    "instrument_key": "NSE_FO|CALL100",
                    "trading_symbol": "ABC100CE",
                    "market_data": {
                        "ltp": 5.0, "bid_price": 4.98, "ask_price": 5.02,
                        "volume": 1000, "oi": 5000,
                    },
                    "option_greeks": {"delta": 0.5, "iv": 20},
                },
                "put_options": {
                    "instrument_key": "NSE_FO|PUT100",
                    "trading_symbol": "ABC100PE",
                    "market_data": {
                        "ltp": 4.0, "bid_price": 3.98, "ask_price": 4.02,
                        "volume": 900, "oi": 4500,
                    },
                    "option_greeks": {"delta": -0.5, "iv": 21},
                },
            },
            {
                "strike_price": 105,
                "call_options": {
                    "instrument_key": "NSE_FO|ILLIQUID",
                    "market_data": {
                        "ltp": 1.0, "bid_price": 0.5, "ask_price": 1.5,
                        "volume": 0, "oi": 0,
                    },
                },
            },
        ]
    }


def test_resolver_selects_call_and_put_by_signal_direction():
    call = resolve_nearest_option(chain(), "CALL", 101, "2026-12-03")
    put = resolve_nearest_option(chain(), "PUT", 99, "2026-12-03")
    assert call["status"] == "AVAILABLE"
    assert call["option_type"] == "CE"
    assert call["instrument_key"] == "NSE_FO|CALL100"
    assert put["status"] == "AVAILABLE"
    assert put["option_type"] == "PE"
    assert put["instrument_key"] == "NSE_FO|PUT100"


def test_resolver_rejects_wide_spread_or_missing_liquidity():
    invalid = chain()
    invalid["data"][0]["call_options"]["market_data"]["bid_price"] = 0.5
    invalid["data"][0]["call_options"]["market_data"]["ask_price"] = 1.5
    result = resolve_nearest_option(
        invalid, "CALL", 100, "2026-12-03",
        max_spread_pct=2.0, min_volume=1, min_open_interest=1,
    )
    assert result["status"] == "UNAVAILABLE"
    assert result["reason"] == "no_contract_passed_liquidity_and_spread_checks"


def test_resolver_fails_closed_for_invalid_side_or_empty_chain():
    assert resolve_nearest_option({}, "LONG", 100, "2026-12-03")["status"] == "UNAVAILABLE"
    assert resolve_nearest_option({"data": []}, "CALL", 100, "2026-12-03")["status"] == "UNAVAILABLE"
