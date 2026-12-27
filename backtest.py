"""ATR-based SL/TP levels and backtest. Results are in R (multiples of initial risk)."""
from bisect import bisect_right

import pandas as pd

ATR_LEN = 14
WARMUP = 200  # skip signals while EMAs and structure are still settling


# session start times in New York minutes, same boundaries as the Pine script
STARTS = [0, 60, 180, 240, 510, 570, 690, 900, 960, 1080, 1140, 1410]
NAMES = ["Sake Time", "No Session", "Asia/London", "London", "Pre-London/NY", "London/NY",
         "NY", "NY Power Hour", "NY End", "Sydney", "Asia", "Sake Time"]


def session_of(server_time, shift):
    """shift = hours the broker's server clock is ahead of New York."""
    minute = (server_time - int(shift * 3600)) % 86400 // 60
    return NAMES[bisect_right(STARTS, minute) - 1]


def atr(df):
    pc = df.close.shift()
    tr = pd.concat([df.high - df.low, (df.high - pc).abs(), (df.low - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / ATR_LEN, adjust=False).mean()


def add_levels(events, df, sl_mult, tp_mult):
    """Indicative SL/TP on the chart, measured from the signal candle's close."""
    at = dict(zip(df.time, atr(df)))
    for e in events:
        if e["kind"] in ("BUY", "SELL"):
            d = 1 if e["kind"] == "BUY" else -1
            e["sl"] = e["price"] - d * sl_mult * at[e["time"]]
            e["tp"] = e["price"] + d * tp_mult * at[e["time"]]


def backtest(df, events, sl_mult, tp_mult, point, start=0, sessions=None, shift=7):
    """One trade at a time, entry at the next candle's open, spread included."""
    a = atr(df).tolist()
    o, h, l = (df[k].tolist() for k in ("open", "high", "low"))
    spread = (df.spread * point).tolist()  # MT5 candles are bid prices
    index = {t: i for i, t in enumerate(df.time)}
    trades, free_from = [], 0

    for e in events:
        if e["kind"] not in ("BUY", "SELL"):
            continue
        s = index[e["time"]]
        i = s + 1
        if e["time"] < start or s < WARMUP or i >= len(df) or i < free_from:
            continue
        session = session_of(int(df.time.iat[i]), shift)  # judged at entry
        if sessions and session not in sessions:
            continue
        d = 1 if e["kind"] == "BUY" else -1
        entry = o[i] + (spread[i] if d == 1 else 0)
        risk = sl_mult * a[s]
        sl, tp = entry - d * risk, entry + d * tp_mult * a[s]

        for j in range(i, len(df)):
            add = 0 if d == 1 else spread[j]  # shorts close at the ask
            op, hi, lo = o[j] + add, h[j] + add, l[j] + add
            hit_sl = lo <= sl if d == 1 else hi >= sl
            hit_tp = hi >= tp if d == 1 else lo <= tp
            if hit_sl:  # if one candle touches both, count the loss
                exit_price = min(op, sl) if d == 1 else max(op, sl)  # gaps fill worse
            elif hit_tp:
                exit_price = tp
            else:
                continue
            trades.append({"i": i, "session": session, "side": e["kind"], "entry_time": int(df.time.iat[i]), "entry": float(entry),
                           "sl": float(sl), "tp": float(tp), "exit_time": int(df.time.iat[j]),
                           "exit": float(exit_price), "hit": "SL" if hit_sl else "TP",
                           "r": float(d * (exit_price - entry) / risk)})
            free_from = j + 1
            break
        else:
            break  # last trade still open, not counted
    return trades


def stats(trades, cutoff):
    r = [t["r"] for t in trades]
    gain = sum(x for x in r if x > 0)
    loss = -sum(x for x in r if x < 0)
    equity = peak = dd = 0.0
    for x in r:
        equity += x
        peak = max(peak, equity)
        dd = max(dd, peak - equity)
    n = len(r)
    return {"trades": n, "win": 100 * sum(x > 0 for x in r) / n if n else None,
            "pf": gain / loss if loss else None, "net": equity,
            "avg": equity / n if n else None, "dd": dd, "recent": sum(t["r"] for t in trades if t["i"] >= cutoff)}
