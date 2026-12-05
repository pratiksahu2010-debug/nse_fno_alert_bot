"""Strict Upstox option-chain selection for signal context (never order execution)."""
from math import isfinite


def resolve_nearest_option(chain_payload, direction, spot_price, expiry,
                           max_spread_pct=2.0, min_volume=1, min_open_interest=1):
    """Select the nearest-ATM liquid CE/PE quote; return UNAVAILABLE on ambiguity."""
    if direction not in {"CALL", "PUT"}:
        return {"status": "UNAVAILABLE", "reason": "invalid_direction"}
    try:
        spot = float(spot_price)
    except (TypeError, ValueError, OverflowError):
        return {"status": "UNAVAILABLE", "reason": "invalid_underlying_price"}
    if not isfinite(spot) or spot <= 0:
        return {"status": "UNAVAILABLE", "reason": "invalid_underlying_price"}

    data = chain_payload.get("data") if isinstance(chain_payload, dict) else None
    if not isinstance(data, list) or not data:
        return {"status": "UNAVAILABLE", "reason": "empty_option_chain"}

    side_key = "call_options" if direction == "CALL" else "put_options"
    candidates = []
    for row in data:
        if not isinstance(row, dict):
            continue
        try:
            strike = float(row.get("strike_price"))
        except (TypeError, ValueError, OverflowError):
            continue
        option = row.get(side_key)
        if not isinstance(option, dict):
            continue
        market = option.get("market_data") or {}
        if not isinstance(market, dict):
            continue
        try:
            ltp = float(market.get("ltp"))
            bid = float(market.get("bid_price"))
            ask = float(market.get("ask_price"))
            volume = float(market.get("volume") or 0)
            oi = float(market.get("oi") or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        if not all(isfinite(x) for x in (strike, ltp, bid, ask, volume, oi)):
            continue
        if ltp <= 0 or bid <= 0 or ask < bid or volume < min_volume or oi < min_open_interest:
            continue
        spread_pct = ((ask - bid) / ((ask + bid) / 2)) * 100
        if spread_pct > max_spread_pct:
            continue
        instrument_key = option.get("instrument_key")
        if not instrument_key:
            continue
        greeks = option.get("option_greeks")
        if not isinstance(greeks, dict):
            greeks = {}
        candidates.append((
            abs(strike - spot), spread_pct, -volume,
            {
                "status": "AVAILABLE",
                "instrument_key": instrument_key,
                "trading_symbol": option.get("trading_symbol"),
                "option_type": "CE" if direction == "CALL" else "PE",
                "strike": strike,
                "expiry": expiry,
                "ltp": ltp,
                "bid": bid,
                "ask": ask,
                "spread_pct": round(spread_pct, 3),
                "volume": int(volume),
                "open_interest": int(oi),
                "delta": greeks.get("delta"),
                "iv": greeks.get("iv"),
                "underlying_spot": spot,
                "note": "Option quote context only; underlying risk levels are not option-premium targets.",
            },
        ))
    if not candidates:
        return {"status": "UNAVAILABLE", "reason": "no_contract_passed_liquidity_and_spread_checks"}
    candidates.sort(key=lambda item: item[:3])
    return candidates[0][3]


def resolve_hybrid_option_suggestions(chain_payload, direction, spot_price, expiry, contracts=None):
    """Return ATM plus one OTM contract suggestion; quotes are display-only, never executable."""
    if direction not in {"CALL", "PUT"}:
        return {"status": "UNAVAILABLE", "reason": "invalid_direction", "suggestions": []}
    try:
        spot = float(spot_price)
    except (TypeError, ValueError, OverflowError):
        return {"status": "UNAVAILABLE", "reason": "invalid_underlying_price", "suggestions": []}
    data = chain_payload.get("data") if isinstance(chain_payload, dict) else None
    if not isinstance(data, list) or not data:
        return {"status": "UNAVAILABLE", "reason": "empty_option_chain", "suggestions": []}
    side_key = "call_options" if direction == "CALL" else "put_options"
    type_label = "CE" if direction == "CALL" else "PE"
    contract_by_key = {
        row.get("instrument_key"): row for row in (contracts or [])
        if isinstance(row, dict) and row.get("instrument_key")
    }
    parsed = []
    for row in data:
        if not isinstance(row, dict):
            continue
        try:
            strike = float(row.get("strike_price"))
        except (TypeError, ValueError, OverflowError):
            continue
        option = row.get(side_key)
        if not isinstance(option, dict) or not option.get("instrument_key"):
            continue
        market = option.get("market_data") or {}
        try:
            ltp = float(market.get("ltp")) if market.get("ltp") is not None else None
        except (TypeError, ValueError, OverflowError):
            ltp = None
        contract = contract_by_key.get(option.get("instrument_key"), {})
        parsed.append({
            "strike": strike, "option_type": type_label, "expiry": expiry,
            "instrument_key": option.get("instrument_key"),
            "trading_symbol": option.get("trading_symbol") or contract.get("trading_symbol"),
            "ltp": ltp, "lot_size": contract.get("lot_size"),
        })
    if not parsed:
        return {"status": "UNAVAILABLE", "reason": "no_contracts_for_side", "suggestions": []}
    atm = min(parsed, key=lambda item: abs(item["strike"] - spot))
    if direction == "CALL":
        otm_candidates = [item for item in parsed if item["strike"] > atm["strike"]]
        otm = min(otm_candidates, key=lambda item: item["strike"]) if otm_candidates else None
    else:
        otm_candidates = [item for item in parsed if item["strike"] < atm["strike"]]
        otm = max(otm_candidates, key=lambda item: item["strike"]) if otm_candidates else None
    suggestions = []
    for label, item in (("ATM / near-ATM", atm), ("One strike OTM", otm)):
        if item is not None:
            suggestions.append({"label": label, **item})
    return {"status": "AVAILABLE", "expiry": expiry, "suggestions": suggestions,
            "note": "Option quotes are informational only; no orders are placed."}
