from zoneinfo import ZoneInfo
IST=ZoneInfo("Asia/Kolkata")
def format_signal(signal,levels,options=None):
    d=signal.direction
    if d not in {"CALL","PUT"}: raise ValueError("Signal direction must be CALL or PUT")
    direction_label="Call" if d=="CALL" else "Put"
    if d=="CALL" and not (levels["sl"]<levels["entry"]<levels["tp1"]<=levels["tp2"]):raise ValueError("Invalid CALL price ordering")
    if d=="PUT" and not (levels["sl"]>levels["entry"]>levels["tp1"]>=levels["tp2"]):raise ValueError("Invalid PUT price ordering")
    stamp=signal.timestamp.astimezone(IST).strftime("%d-%b-%Y %H:%M IST")
    marker="🟢" if d=="CALL" else "🔴"
    opt=options or {"status":"UNAVAILABLE"}
    if opt.get("status") == "AVAILABLE":
        option_line = (
            f"Option context (quote only): {opt.get('option_type')} {opt.get('strike')} "
            f"{opt.get('expiry')} | LTP ₹{opt.get('ltp'):.2f} | "
            f"Bid/Ask ₹{opt.get('bid'):.2f}/₹{opt.get('ask'):.2f} | "
            f"Spread {opt.get('spread_pct'):.2f}% | Vol {opt.get('volume')} | OI {opt.get('open_interest')}"
        )
    else:
        option_line = f"Options context: UNAVAILABLE ({opt.get('reason', 'not_resolved')})"
    return (f"{marker} {signal.symbol} — {signal.module.replace('_',' ')} {direction_label}\nSetup: {signal.setup}\nTime: {stamp}\n\nUnderlying levels (not option premium):\nEntry: ₹{levels['entry']:.2f} | SL: ₹{levels['sl']:.2f} | TP1: ₹{levels['tp1']:.2f} | TP2: ₹{levels['tp2']:.2f}\nRisk/Reward: 1:{levels['rr']:.2f}\n{option_line}\nModule: {signal.module} | Relation: {signal.relation}\nAlert only — no order has been placed.")
