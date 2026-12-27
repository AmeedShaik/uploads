"""Ripster EMA Clouds + BOS/CHoCH signals from MT5.  Run: python app.py"""
from datetime import datetime, timedelta, timezone
from threading import Lock

import MetaTrader5 as mt5
import pandas as pd
from flask import Flask, jsonify, request, send_from_directory

from backtest import add_levels, backtest, session_of, stats
from settings import DEFAULTS, SYMBOLS

SWING = 7            # pivot lookback
MODE = "Fast"        # "Fast" or "Strict"
BT_BARS = 20000      # candles per timeframe in the backtest
BARS = 3000          # history used to warm up EMAs and structure state
SECONDS = dict(M1=60, M5=300, M15=900, M30=1800, H1=3600, H4=14400, D1=86400)
TF = {"M1": mt5.TIMEFRAME_M1, "M5": mt5.TIMEFRAME_M5, "M15": mt5.TIMEFRAME_M15,
      "M30": mt5.TIMEFRAME_M30, "H1": mt5.TIMEFRAME_H1, "H4": mt5.TIMEFRAME_H4,
      "D1": mt5.TIMEFRAME_D1}

app = Flask(__name__)
lock = Lock()


def compute(df):
    """Bar-by-bar port of the Pine logic. df holds closed bars only."""
    src = (df.high + df.low) / 2
    ema = {n: src.ewm(span=n, adjust=False).mean() for n in (5, 12, 34, 50)}
    t, h, l, c = (df[k].tolist() for k in ("time", "high", "low", "close"))
    e5, e12, e34, e50 = (ema[n].tolist() for n in (5, 12, 34, 50))

    prev_hi = prev_lo = None
    hi_active = lo_active = False
    last_break = armed = 0
    events = []

    for i in range(len(df)):
        # 1. pivots, confirmed SWING bars after they form
        p = i - SWING
        if p >= SWING:
            if h[p] > max(h[p + 1:i + 1]) and h[p] >= max(h[p - SWING:p]):
                prev_hi, hi_active = h[p], True
            if l[p] < min(l[p + 1:i + 1]) and l[p] <= min(l[p - SWING:p]):
                prev_lo, lo_active = l[p], True

        def add(kind, side, level=None):
            events.append({"time": t[i], "kind": kind, "side": side,
                           "price": c[i], "level": level})

        # 2. structure breaks; a CHoCH arms a signal
        if hi_active and c[i] > prev_hi:
            hi_active = False
            kind = "BOS" if last_break != -1 else "CHoCH"
            if kind == "CHoCH":
                armed = 1
            add(kind, "bull", prev_hi)
            last_break = 1
        if lo_active and c[i] < prev_lo:
            lo_active = False
            kind = "BOS" if last_break != 1 else "CHoCH"
            if kind == "CHoCH":
                armed = -1
            add(kind, "bear", prev_lo)
            last_break = -1

        # 3. cloud confirmation
        top, bot = max(e34[i], e50[i]), min(e34[i], e50[i])
        buy = e5[i] > e12[i] and e5[i] > top and c[i] > top
        sell = e5[i] < e12[i] and e5[i] < bot and c[i] < bot
        if MODE == "Strict":
            buy = buy and e34[i] > e50[i]
            sell = sell and e34[i] < e50[i]
        if armed == 1 and buy:
            add("BUY", "bull")
            armed = 0
        elif armed == -1 and sell:
            add("SELL", "bear")
            armed = 0

    return ema, events, armed


def multipliers():
    own = SYMBOLS.get(request.args.get("symbol", DEFAULTS["symbol"]).strip(), DEFAULTS)
    sl = request.args.get("sl", own["sl"], type=float)
    tp = request.args.get("tp", own["tp"], type=float)
    return max(sl, 0.1), max(tp, 0.1)


@app.get("/api/settings")
def settings():
    return jsonify(**DEFAULTS, symbols=SYMBOLS)


@app.get("/report")
def report():
    return send_from_directory(app.root_path, "report.html")


@app.get("/api/trades")
def trades_in_range():
    symbol = request.args.get("symbol", DEFAULTS["symbol"]).strip()
    tf = request.args.get("tf", DEFAULTS["tf"])
    try:
        start, end = (datetime.strptime(request.args[k], "%Y-%m-%d").replace(tzinfo=timezone.utc)
                      for k in ("from", "to"))
    except (KeyError, ValueError):
        return jsonify(error="Choose both dates"), 400
    end += timedelta(days=1)  # include the whole "to" day
    if tf not in TF or start >= end:
        return jsonify(error="Check the timeframe and date order"), 400
    sessions = set(request.args.getlist("session"))
    if not sessions:
        return jsonify(error="Select at least one session"), 400
    shift = request.args.get("shift", DEFAULTS["shift"], type=float)
    seconds = SECONDS[tf]
    warmup = timedelta(seconds=max(seconds * 3000, 14 * 86400))

    with lock:
        if not mt5.initialize() or not mt5.symbol_select(symbol, True):
            return jsonify(error=f"MT5 or symbol unavailable: {mt5.last_error()}"), 503
        info = mt5.symbol_info(symbol)
        rates = mt5.copy_rates_range(symbol, TF[tf], start - warmup, end)
        forming = mt5.copy_rates_from_pos(symbol, TF[tf], 0, 1)
    if rates is None or forming is None or len(rates) == 0:
        return jsonify(error="No history for that range. Try a shorter or later one."), 404

    df = pd.DataFrame(rates)
    df["time"] = df["time"].astype(int)
    df = df[(df.time < int(forming[0]["time"])) & (df.time < end.timestamp())].reset_index(drop=True)
    shown = df[df.time >= start.timestamp()]
    if shown.empty:
        return jsonify(error="No closed candles in that range"), 404
    trades = backtest(df, compute(df)[1], *multipliers(), info.point, start.timestamp(),
                      sessions, shift)
    return jsonify(trades=trades, digits=info.digits, first=int(shown.time.iloc[0]),
                   short=bool((df.time < start.timestamp()).sum() < 200),
                   bars=shown[["time", "open", "high", "low", "close"]].to_dict("records"))


@app.get("/api/backtest")
def run_backtest():
    symbol = request.args.get("symbol", DEFAULTS["symbol"]).strip()
    sl, tp = multipliers()
    own = SYMBOLS.get(symbol, DEFAULTS)
    sessions = set(request.args.getlist("session") or own["sessions"])
    shift = request.args.get("shift", DEFAULTS["shift"], type=float)
    rows = []
    for name, code in TF.items():
        with lock:
            if not mt5.initialize() or not mt5.symbol_select(symbol, True):
                return jsonify(error=f"MT5 or symbol unavailable: {mt5.last_error()}"), 503
            point = mt5.symbol_info(symbol).point
            rates = mt5.copy_rates_from_pos(symbol, code, 1, BT_BARS)
            if rates is None:  # terminal may cap history length
                rates = mt5.copy_rates_from_pos(symbol, code, 1, 5000)
        if rates is None or len(rates) < 500:
            rows.append({"tf": name, "error": "not enough history"})
            continue
        df = pd.DataFrame(rates)
        df["time"] = df["time"].astype(int)
        # D1 candles have no intraday session, so the filter does not apply there
        trades = backtest(df, compute(df)[1], sl, tp, point,
                          sessions=None if name == "D1" else sessions, shift=shift)
        rows.append({"tf": name, "from": int(df.time.iloc[0]),
                     **stats(trades, int(len(df) * 0.7))})
    return jsonify(rows=rows)


@app.get("/")
def index():
    return send_from_directory(app.root_path, "dashboard.html")


@app.get("/api/data")
def data():
    symbol = request.args.get("symbol", DEFAULTS["symbol"]).strip()
    tf = request.args.get("tf", DEFAULTS["tf"])
    if tf not in TF:
        return jsonify(error="Unknown timeframe"), 400

    with lock:  # one MT5 call sequence at a time
        if not mt5.initialize():
            return jsonify(error=f"MT5 not connected: {mt5.last_error()}"), 503
        if not mt5.symbol_select(symbol, True):
            return jsonify(error=f"Symbol {symbol} not found. Check your broker's suffix."), 404
        info = mt5.symbol_info(symbol)
        # start at 1 to skip the forming bar, so signals don't repaint
        rates = mt5.copy_rates_from_pos(symbol, TF[tf], 1, BARS)

    if rates is None or len(rates) < 100:
        return jsonify(error="Not enough history. Open this chart in MT5 and retry."), 503

    df = pd.DataFrame(rates)
    df["time"] = df["time"].astype(int)
    ema, events, armed = compute(df)
    add_levels(events, df, *multipliers())
    sessions = SYMBOLS.get(symbol, DEFAULTS)["sessions"]
    for e in events:  # session of the entry candle, same rule as the backtest
        session = session_of(e["time"] + SECONDS[tf], DEFAULTS["shift"])
        e["allowed"] = tf == "D1" or session in sessions
    bars = df[["time", "open", "high", "low", "close"]].to_dict("records")
    clouds = {f"e{n}": [{"time": b["time"], "value": float(v)} for b, v in zip(bars, s)]
              for n, s in ema.items()}
    return jsonify(bars=bars, ema=clouds, events=events, armed=armed,
                   digits=info.digits, mode=MODE,
                   sessions=sessions)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000)
