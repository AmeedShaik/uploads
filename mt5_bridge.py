"""MT5 bridge for the Key Levels and Volume Profile dashboard.

Serves mt5_dashboard.html with MT5 candles and trades the arrow, zone retest or solid dot of the candle that has just closed.
A faded (filtered) dot never opens a trade; it only closes an opposite one.
SL comes from 15m swing structure; TP from the trade's higher timeframe (--tp-tf). Partial profits and stop moves are
managed here (STAGES for the symbols in PLANS, LADDER for any other). An opposite signal closes the whole
position of the same timeframe.
Symbol and timeframes can be changed from the page (--symbol/--tf/--htf are only the starting values).
Every change pauses auto trading.
Windows only, MT5 terminal open:  pip install MetaTrader5 flask

  python mt5_bridge.py --symbol XAUUSD --tf 15m            # dry run, no orders
  python mt5_bridge.py --symbol XAUUSD --tf 15m --live     # demo account orders
"""
import argparse, collections, json, logging, math, os, secrets, threading, time
from datetime import datetime, timezone

import MetaTrader5 as mt5
import numpy as np
from flask import Flask, abort, jsonify, request, send_from_directory

ap = argparse.ArgumentParser()
ap.add_argument("--symbol", default="XAUUSD")
TFS, HTFS = ["1m", "3m", "5m", "15m", "30m", "1h", "4h", "1d"], ["5m", "15m", "30m", "1h", "4h", "1d"]
ap.add_argument("--tf", default="15m", choices=TFS)
ap.add_argument("--htf", default="1h", choices=HTFS)
ap.add_argument("--utc-offset", type=float, help="broker server time minus UTC, in hours")
ap.add_argument("--lot", type=float, default=0.1, help="fixed volume")
ap.add_argument("--risk", type=float, help="%% of equity lost at the stop (replaces --lot)")
ap.add_argument("--tp-tf", default="htf", choices=["htf", "15m", "30m", "1h", "4h"],
                help="structure used for TP; htf = the trade's own higher TF")
ap.add_argument("--swing", type=int, default=10, help="15m candles on each side of a swing point")
ap.add_argument("--sl-buffer", type=float, default=0.1, help="SL distance beyond the 15m swing, x 15m ATR")
ap.add_argument("--min-rr", type=float, default=1.0, help="skip 15m targets closer than this x risk; 0 = nearest")
ap.add_argument("--max-spread", type=int, default=50, help="points")
ap.add_argument("--max-delay", type=int, default=90, help="seconds after candle close")
ap.add_argument("--max-trades", type=int, default=5, help="entries per server day")
ap.add_argument("--max-daily-loss", type=float, default=3.0, help="%% of equity")
ap.add_argument("--magic", type=int, default=261223)
ap.add_argument("--port", type=int, default=5077)
ap.add_argument("--live", action="store_true", help="send orders")
ap.add_argument("--allow-real", action="store_true", help="permit a non-demo account")
A = ap.parse_args()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                    handlers=[logging.StreamHandler(), logging.FileHandler("mt5_bridge.log")])
logging.getLogger("werkzeug").setLevel(logging.ERROR)
log = logging.getLogger("bridge").info

TF = {"1m": mt5.TIMEFRAME_M1, "3m": mt5.TIMEFRAME_M3, "5m": mt5.TIMEFRAME_M5, "15m": mt5.TIMEFRAME_M15,
      "30m": mt5.TIMEFRAME_M30, "1h": mt5.TIMEFRAME_H1, "4h": mt5.TIMEFRAME_H4,
      "1d": mt5.TIMEFRAME_D1, "1w": mt5.TIMEFRAME_W1}
SEC = {"1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "4h": 14400,
       "1d": 86400, "1w": 604800}
STATE_FILE = f"mt5_bridge_state_{A.magic}.json"
TOKEN = secrets.token_hex(16)
LOCK = threading.Lock()
HERE = os.path.dirname(os.path.abspath(__file__))
HISTORY = collections.deque(maxlen=50)
COOLDOWN = {}
AUTO_HTF = {"1m": "5m", "3m": "15m", "5m": "30m", "15m": "1h"}
AUTO_TFS = list(AUTO_HTF)
enabled = False  # always starts paused; switch on from the dashboard

if not mt5.initialize():
    raise SystemExit(f"MT5 initialize failed: {mt5.last_error()}")
if not mt5.symbol_select(A.symbol, True):
    raise SystemExit(f"Symbol {A.symbol} not found. Use the exact Market Watch name.")
ACC = mt5.account_info()
if A.live and ACC.trade_mode != mt5.ACCOUNT_TRADE_MODE_DEMO and not A.allow_real:
    raise SystemExit("This is not a demo account. Add --allow-real only if you mean it.")


def server_offset():
    if A.utc_offset is not None:
        return int(A.utc_offset * 3600)
    diff = mt5.symbol_info_tick(A.symbol).time - time.time()
    off = round(diff / 1800) * 1800
    if abs(diff - off) > 60 or abs(off) > 14 * 3600:
        raise SystemExit("Cannot detect server time (market closed?). Pass --utc-offset.")
    return off


OFFSET = server_offset()


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        return {"handled": {}, "day": "", "trades": 0, "equity": 0}


def save_state(s):
    with open(STATE_FILE + ".tmp", "w") as f:
        json.dump(s, f)
    os.replace(STATE_FILE + ".tmp", STATE_FILE)


def send(req):
    info = mt5.symbol_info(req["symbol"])
    req["type_filling"] = (mt5.ORDER_FILLING_FOK if info.filling_mode & 1 else
                           mt5.ORDER_FILLING_IOC if info.filling_mode & 2 else
                           mt5.ORDER_FILLING_RETURN)
    r = mt5.order_send(req)
    ok = r is not None and r.retcode == mt5.TRADE_RETCODE_DONE
    log(f"order_send {'OK' if ok else 'FAILED'}: {r.comment if r else mt5.last_error()}")
    return ok


# (share of entry-to-TP reached, share of the opening volume closed by then, SL as share of TP; None = unchanged)
LADDER = [(0.15, 0.2, None), (0.30, 0.5, 0.0), (0.60, 0.7, 0.2), (0.80, 0.9, 0.5), (1.00, 1.0, 0.5)]

# The 4-stage rule. (share of the target reached, share of the opening volume closed by then)
# The last 10% is the runner: it stays open until the stop or the trade's original TP.
STAGES = [(0.40, 0.4), (0.70, 0.7), (1.00, 0.9)]
# lot: fixed volume. buffer: MT5 points added to breakeven + spread after TP1.
# target: price distance of the 100% level for each timeframe.
PLANS = {
    "XAUUSD": dict(lot=0.1, buffer=15, target={"1m": 5.0, "3m": 7.5, "5m": 12.5, "15m": 20.0}),
    "NAS100": dict(lot=0.5, buffer=20, target={"1m": 40, "3m": 60, "5m": 100, "15m": 160}),
    "BTCUSD": dict(lot=0.1, buffer=500, target={"1m": 150, "3m": 250, "5m": 400, "15m": 600}),
}


def kept(opened, done, info):
    """Volume still open once the share `done` of the opening volume has been closed."""
    return round(round(opened * (1 - done) / info.volume_step) * info.volume_step, 8)


def stage_steps(target, lock):
    """[price move that triggers, share closed by then, stop as a move from entry] for each stage."""
    moves = [level * target for level, _ in STAGES]
    stops = [lock] + moves[:-1]  # breakeven + spread + buffer, then the TP1 price, then the TP2 price
    return [[round(m, 8), done, round(x, 8)] for m, (_, done), x in zip(moves, STAGES, stops)]


def swings(tf):
    """Closed candles of one timeframe with their confirmed swing highs and lows."""
    r = mt5.copy_rates_from_pos(A.symbol, TF[tf], 1, 1000)
    n = A.swing
    if r is None or len(r) < 2 * n + 15:
        return None
    h, l = r["high"], r["low"]
    piv = range(n, len(r) - n)
    return (r, [(i, float(h[i])) for i in piv if h[i] >= h[i - n:i + n + 1].max()],
            [(i, float(l[i])) for i in piv if l[i] <= l[i - n:i + n + 1].min()])


def structure_plan(bull, tick, info, tp_tf):
    """SL beyond the latest 15m swing against the trade; TP at the nearest untaken 15m swing in front."""
    stop_side, target_side = swings("15m"), swings(tp_tf)
    if stop_side is None or target_side is None:
        return None, f"not enough 15m or {tp_tf} history"
    r, highs, lows = stop_side
    h, l, c = r["high"], r["low"], r["close"]
    atr = float(np.mean(np.maximum(h[-14:], c[-15:-1]) - np.minimum(l[-14:], c[-15:-1])))
    spread = tick.ask - tick.bid
    price = tick.ask if bull else tick.bid
    behind = [v for _, v in (lows if bull else highs) if (v < tick.bid if bull else v > tick.bid)]
    if not behind:
        return None, "no 15m swing for the stop"
    # candles are bid prices, but a sell stops out on the ask
    sl = behind[-1] - A.sl_buffer * atr if bull else behind[-1] + A.sl_buffer * atr + spread
    r, highs, lows = target_side  # the target comes from the higher timeframe
    h, l = r["high"], r["low"]
    if bull:
        ahead = sorted(v for i, v in highs if v > price and h[i + 1:].max(initial=0) < v)
    else:
        ahead = sorted((v + spread for i, v in lows if v + spread < price and l[i + 1:].min(initial=1e18) > v),
                       reverse=True)
    risk = abs(price - sl)
    tp = next((v for v in ahead if abs(v - price) >= A.min_rr * risk), None)
    if tp is None:
        return None, f"no {tp_tf} swing target far enough"
    sl, tp = round(sl, info.digits), round(tp, info.digits)
    least = info.trade_stops_level * info.point
    if ((tick.bid - sl) if bull else (sl - tick.ask)) <= least or ((tp - tick.bid) if bull else (tick.ask - tp)) <= least:
        return None, "SL or TP too close to price"
    return (sl, tp), ""


def manage():
    """One pass over the bot's positions. Safe to repeat: it compares each position with where it should be."""
    state = load_state()
    plans = state.get("plans", {})
    for p in mt5.positions_get() or []:
        plan = plans.get(str(p.ticket))
        if p.magic != A.magic or not plan or time.time() < COOLDOWN.get(p.ticket, 0):
            continue
        tick, info = mt5.symbol_info_tick(p.symbol), mt5.symbol_info(p.symbol)
        buy = p.type == mt5.POSITION_TYPE_BUY
        price = tick.bid if buy else tick.ask
        entry, span = p.price_open, plan["tp"] - p.price_open
        if not span:
            continue
        side = 1 if buy else -1
        steps = plan.get("steps")  # set for trades on the 4-stage rule
        if not steps and plan.get("dist"):  # trade opened by the previous version: keep its rules
            d = plan["dist"]
            steps = [[d[0], 0.5, (plan["candle"] - entry) * side], [d[1], 0.8, 0.0], [d[2], 1.0, None]]
        if steps:
            moved = (price - entry) * side
            reached = sum(moved >= m - info.point / 2 for m, _, _ in steps)
        else:
            reached = sum((price - entry) / span >= level - 1e-9 for level, _, _ in LADDER)
        if reached > plan["stage"]:
            plan["stage"] = reached
            save_state(state)  # a reached level stays reached, even if price falls back
        if not plan["stage"]:
            continue
        if steps:
            _, done, offset = steps[plan["stage"] - 1]
            label = f"TP{plan['stage']}"
            new_sl = None if offset is None else entry + side * offset
        else:
            level, done, sl_share = LADDER[plan["stage"] - 1]
            label = f"{int(level * 100)}% of TP"
            new_sl = None if sl_share is None else entry + sl_share * span
        excess = round(p.volume - kept(plan["volume"], done, info), 8)
        if excess >= info.volume_min:
            ok = close(p, min(excess, p.volume))
            note(f"{p.symbol} {label}: close {excess} lot {'done' if ok else 'FAILED'}")
            if not ok:
                COOLDOWN[p.ticket] = time.time() + 5
            continue  # move the stop on the next pass, with the fresh position
        if new_sl is None:
            continue
        sl = round(new_sl, info.digits)
        if p.sl and (p.sl >= sl - info.point / 2 if buy else p.sl <= sl + info.point / 2):
            continue
        if (price <= sl) if buy else (price >= sl):
            ok = close(p)  # price is already back through the new stop
            note(f"{p.symbol} back through protected stop {sl}: close {'done' if ok else 'FAILED'}")
        else:
            r = mt5.order_send({"action": mt5.TRADE_ACTION_SLTP, "symbol": p.symbol, "position": p.ticket,
                                "sl": sl, "tp": p.tp})
            ok = r is not None and r.retcode == mt5.TRADE_RETCODE_DONE
            note(f"{p.symbol} SL to {sl} {'done' if ok else 'FAILED'}")
        if not ok:
            COOLDOWN[p.ticket] = time.time() + 5


def manage_forever():
    while True:
        try:
            with LOCK:
                manage()
        except Exception as e:  # keep managing open trades whatever happens in one pass
            log(f"manage error: {e!r}")
            time.sleep(5)
        time.sleep(0.5)


def close(p, volume=None):
    tick = mt5.symbol_info_tick(p.symbol)
    buy = p.type == mt5.POSITION_TYPE_BUY
    return send({"action": mt5.TRADE_ACTION_DEAL, "symbol": p.symbol, "volume": volume or p.volume,
                 "position": p.ticket, "magic": A.magic, "deviation": 20,
                 "type": mt5.ORDER_TYPE_SELL if buy else mt5.ORDER_TYPE_BUY,
                 "price": tick.bid if buy else tick.ask})


def volume(info, otype, price, stop, fixed=None):
    if fixed or not A.risk:
        lot = fixed or A.lot
        return lot if info.volume_min <= lot <= info.volume_max else 0
    loss = mt5.order_calc_profit(otype, A.symbol, 1.0, price, stop)
    if not loss:
        return 0
    lots = mt5.account_info().equity * A.risk / 100 / abs(loss)
    lots = math.floor(lots / info.volume_step) * info.volume_step
    return 0 if lots < info.volume_min else round(min(lots, info.volume_max), 8)


def trade(sig):
    bull = bool(sig["bull"])  # the page's own stop is not used
    side = "BUY" if bull else "SELL"
    tf = sig["tf"]
    tp_tf = AUTO_HTF[tf] if A.tp_tf == "htf" else A.tp_tf
    entry = bool(sig.get("entry", True))  # False: faded dot, close only
    bars = mt5.copy_rates_from_pos(A.symbol, TF[tf], 0, 2)
    tick = mt5.symbol_info_tick(A.symbol)
    closed, forming = int(bars[0]["time"]), int(bars[1]["time"])
    if int(sig["time"]) // 1000 + OFFSET != closed:
        return "ignored: not the candle that just closed"
    state = load_state()
    handled = state.setdefault("handled", {})  # one entry per market, survives switching back and forth
    key = f"{A.symbol}|{tf}"
    if handled.get(key) == closed:
        return "ignored: candle already handled"
    zone = sig.get("zone") and f"{A.symbol}|{tf}|{sig['zone']}"
    if zone and zone in state.get("zones", []):
        return "ignored: this zone was already traded"
    if tick.time - forming > A.max_delay:
        return "ignored: too late"

    handled[key] = closed  # saved before ordering, so a retry can never double up
    day = time.strftime("%Y-%m-%d", time.gmtime(tick.time))
    if state["day"] != day:
        state.update(day=day, trades=0, equity=mt5.account_info().equity)
    save_state(state)
    if not A.live:
        if not entry:
            return f"DRY RUN close any position against {side}, no entry"
        plan, why = structure_plan(bull, tick, mt5.symbol_info(A.symbol), tp_tf)
        return f"DRY RUN {side}, SL {plan[0]}, TP {plan[1]}" if plan else f"DRY RUN no entry: {why}"

    positions = mt5.positions_get(symbol=A.symbol)
    if positions is None:
        return "skipped: cannot read positions"
    # each timeframe manages only its own trade
    mine = [p for p in positions
            if p.magic == A.magic and state.get("plans", {}).get(str(p.ticket), {}).get("tf") == tf]
    if not entry:
        against = [p for p in mine if (p.type == mt5.POSITION_TYPE_BUY) != bull]
        if not against:
            return "faded dot: nothing to close"
        ok = all([close(p) for p in against])
        return "faded dot: closed opposite position" if ok else "faded dot: close FAILED"
    if mt5.account_info().margin_mode != mt5.ACCOUNT_MARGIN_MODE_RETAIL_HEDGING:
        return "skipped: one trade per timeframe needs a hedging account"
    for p in mine:
        if (p.type == mt5.POSITION_TYPE_BUY) == bull:
            return "skipped: already in this direction"
        if not close(p):
            return "skipped: could not close the opposite position"

    # Entry limits come after closing, so an opposite signal can always exit.
    if state["trades"] >= A.max_trades:
        return "no entry: daily trade limit"
    if mt5.account_info().equity <= state["equity"] * (1 - A.max_daily_loss / 100):
        return "no entry: daily loss limit"
    info = mt5.symbol_info(A.symbol)
    tick = mt5.symbol_info_tick(A.symbol)
    if round((tick.ask - tick.bid) / info.point) > A.max_spread:
        return "no entry: spread too wide"
    plan, why = structure_plan(bull, tick, info, tp_tf)
    if not plan:
        return f"no entry: {why}"
    stop, target = plan
    price = tick.ask if bull else tick.bid
    otype = mt5.ORDER_TYPE_BUY if bull else mt5.ORDER_TYPE_SELL
    rule = PLANS.get(A.symbol)
    lots = volume(info, otype, price, stop, rule["lot"] if rule else None)
    if lots <= 0:
        return "no entry: volume not allowed for this symbol (check --lot / --risk)"
    extra = {}
    if rule:
        lock = tick.ask - tick.bid + rule["buffer"] * info.point
        extra = dict(steps=stage_steps(rule["target"][tf], lock))
    req = {"action": mt5.TRADE_ACTION_DEAL, "symbol": A.symbol, "volume": lots, "type": otype,
           "price": price, "sl": stop, "tp": target, "magic": A.magic, "deviation": 20, "comment": f"KLVP {tf}"}
    if not send(req):
        return "entry failed"
    state["trades"] += 1
    if zone:
        state["zones"] = (state.get("zones", []) + [zone])[-200:]
    plans = state.setdefault("plans", {})
    for p in mt5.positions_get(symbol=A.symbol) or []:
        if p.magic == A.magic and str(p.ticket) not in plans:
            plans[str(p.ticket)] = dict(tp=target, volume=p.volume, stage=0, tf=tf, **extra)
    save_state(state)
    text = f"opened {side} {lots} lots, SL {stop}, TP {target}"
    if extra:
        at = ", ".join(str(round(price + (m if bull else -m), info.digits)) for m, _, _ in extra["steps"])
        text += f", TP1/TP2/TP3 near {at}"
    return text


app = Flask(__name__)


@app.before_request
def local_only():
    if request.host not in (f"127.0.0.1:{A.port}", f"localhost:{A.port}"):
        abort(403)
    if request.method == "POST" and request.headers.get("X-Token") != TOKEN:
        abort(403)


def note(text):
    log(text)
    HISTORY.appendleft((time.strftime("%d %b %H:%M:%S"), text))


@app.get("/")
def page():
    return send_from_directory(HERE, "mt5_dashboard.html")


@app.get("/config")
def config():
    return jsonify(token=TOKEN, symbol=A.symbol, tf=A.tf, htf=A.htf)


@app.get("/symbols")
def symbols():
    with LOCK:
        found = mt5.symbols_get() or []
    # Market Watch symbols first
    return jsonify([s.name for s in sorted(found, key=lambda s: (not s.visible, s.name))])


@app.post("/select")
def select():
    global enabled
    req = request.get_json()
    symbol, tf, htf = str(req["symbol"]).strip(), req["tf"], req["htf"]
    if tf not in TFS or htf not in HTFS:
        abort(400)
    with LOCK:
        if not symbol or not mt5.symbol_select(symbol, True):
            return jsonify(error=f"Symbol {symbol} not found"), 400
        if (symbol, tf, htf) != (A.symbol, A.tf, A.htf):
            changed = symbol != A.symbol
            A.symbol, A.tf, A.htf = symbol, tf, htf
            if changed:  # a timeframe change only changes the view
                enabled = False
                note(f"switched to {symbol}, auto trading paused")
    return jsonify(symbol=symbol, tf=tf, htf=htf)


@app.get("/status")
def status():
    with LOCK:
        acc = mt5.account_info()
        info = mt5.symbol_info(A.symbol)
        tick = mt5.symbol_info_tick(A.symbol)
        positions = mt5.positions_get() or []  # all symbols, so none is hidden after a switch
    state = load_state()
    today = time.strftime("%Y-%m-%d", time.gmtime(tick.time if tick else time.time() + OFFSET))
    return jsonify(
        enabled=enabled, live=A.live, account=acc.login, symbol=A.symbol, tf=A.tf, htf=A.htf,
        demo=acc.trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO,
        balance=acc.balance, equity=acc.equity,
        spread=round((tick.ask - tick.bid) / info.point) if tick else 0,
        trades=state["trades"] if state["day"] == today else 0, maxTrades=A.max_trades,
        positions=[dict(tf=state.get("plans", {}).get(str(p.ticket), {}).get("tf"), ticket=p.ticket, symbol=p.symbol, volume=p.volume, price=p.price_open, sl=p.sl, tp=p.tp,
                        profit=p.profit,
                        side="BUY" if p.type == mt5.POSITION_TYPE_BUY else "SELL")
                   for p in positions if p.magic == A.magic],
        log=list(HISTORY))


@app.post("/auto")
def auto():
    global enabled
    with LOCK:
        enabled = bool(request.get_json()["enabled"])
    note("auto trading " + ("started" if enabled else "paused"))
    return jsonify(enabled=enabled)


@app.post("/close")
def close_one():
    ticket = request.get_json()["ticket"]
    with LOCK:
        for p in mt5.positions_get() or []:
            if p.ticket == ticket and p.magic == A.magic:
                ok = A.live and close(p)
                note(f"manual close {ticket}: {'done' if ok else 'failed'}")
                return jsonify(ok=ok)
    abort(404)


@app.get("/rates")
def rates():
    symbol, tf = request.args.get("symbol", A.symbol), request.args["tf"]
    limit = int(request.args["limit"])
    end = request.args.get("end")
    with LOCK:
        data = mt5.copy_rates_from_pos(symbol, TF[tf], 0, 3000 if end else limit)
    if data is None or not len(data):
        abort(502)
    out = []
    for r in data:
        t = (int(r["time"]) - OFFSET) * 1000
        o, h, l, c = (float(r[k]) for k in ("open", "high", "low", "close"))
        v = float(r["tick_volume"])
        # MT5 has no buyer/seller volume here: estimate delta from where the bar closed.
        d = v * (2 * c - h - l) / (h - l) if h > l else 0.0
        out.append({"t": t, "o": o, "h": h, "l": l, "c": c, "v": v,
                    "end": t + SEC[tf] * 1000 - 1, "d": d})
    if end:
        out = [x for x in out if x["t"] <= int(end)]
    return jsonify(out[-limit:])


def nice_step(x):
    base = 10 ** math.floor(math.log10(x))
    return max((m for m in (1, 2, 5, 10) if m * base <= x * 1.5), default=1) * base


def order_flow(ticks, window=600):
    """Quote-rule proxy: a tick is a buy if the mid price rose, a sell if it fell. Counts ticks, not volume."""
    rows, prev = [], None
    for k in ticks:
        bid, ask = float(k["bid"]), float(k["ask"])
        if bid <= 0 or ask <= 0:
            continue
        mid = (bid + ask) / 2
        side = 0 if prev is None or abs(mid - prev) < 1e-9 else 1 if mid > prev else -1
        rows.append((int(k["time_msc"]) / 1000 - OFFSET, mid, side))
        prev = mid
    if not rows:
        return None
    now = rows[-1][0]
    recent = [r for r in rows if r[0] > now - window]
    minutes, mids = {}, {}
    for t, mid, side in rows:
        m = minutes.setdefault(int(t // 60), [0, 0])  # buys, sells
        if side:
            m[side < 0] += 1
    cvd, bars = 0, []
    for m, (b, s) in sorted(minutes.items())[-12:]:
        cvd += b - s
        bars.append(dict(t=m * 60, delta=b - s, cvd=cvd))
    step, buckets = nice_step(rows[-1][1] * 0.00014), {}
    for t, mid, side in rows:
        if side and int(t // 60) == int(now // 60):
            buckets.setdefault(math.floor(mid / step), [0, 0])[side < 0] += 1
    for t, mid, _ in recent:
        mids[int(t)] = mid  # last mid of each second
    buys, sells = sum(r[2] > 0 for r in recent), sum(r[2] < 0 for r in recent)
    return dict(last=now, ticks=len(recent), buys=buys, sells=sells, neutral=len(recent) - buys - sells,
                bars=bars, step=step, mids=list(mids.values()),
                footprint=[dict(price=i * step, buy=b, sell=s) for i, (b, s) in sorted(buckets.items(), reverse=True)],
                tape=[dict(t=t, price=mid, side=side) for t, mid, side in [r for r in rows if r[2]][-40:][::-1]])


BOOKS = set()  # symbols subscribed to market depth


@app.get("/flow")
def flow():
    with LOCK:
        symbol = A.symbol
        if symbol not in BOOKS:
            for old in BOOKS:
                mt5.market_book_release(old)
            BOOKS.clear()
            mt5.market_book_add(symbol)
            BOOKS.add(symbol)
        now = time.time() + OFFSET
        ticks = mt5.copy_ticks_range(symbol, datetime.fromtimestamp(now - 720, timezone.utc),
                                     datetime.fromtimestamp(now + 60, timezone.utc), mt5.COPY_TICKS_ALL)
        book = mt5.market_book_get(symbol)
        tick = mt5.symbol_info_tick(symbol)
        digits = mt5.symbol_info(symbol).digits
    data = order_flow(ticks if ticks is not None else [])
    levels = [dict(sell=b.type == mt5.BOOK_TYPE_SELL, price=b.price, volume=b.volume_dbl) for b in book or []]
    return jsonify(symbol=symbol, digits=digits, flow=data, age=time.time() - data["last"] if data else None,
                   l2=levels, bid=tick.bid if tick else None, ask=tick.ask if tick else None)


def column_footprint(ticks, opens, step):
    """Per candle [level, buys, sells]. Same quote rule as order_flow: counts ticks, not volume."""
    out = [[] for _ in opens]
    if ticks is None or not len(ticks):
        return out
    ticks = ticks[(ticks["bid"] > 0) & (ticks["ask"] > 0)]
    mid = (ticks["bid"] + ticks["ask"]) / 2
    move = np.diff(mid, prepend=mid[:1])
    bar = np.searchsorted(opens, ticks["time_msc"] / 1000, side="right") - 1
    keep = (np.abs(move) > 1e-9) & (bar >= 0)
    if not keep.any():
        return out
    keys = np.stack([bar[keep], np.floor(mid[keep] / step).astype(np.int64)], axis=1)
    uniq, inv = np.unique(keys, axis=0, return_inverse=True)
    inv = inv.reshape(-1)
    buys = np.bincount(inv, weights=move[keep] > 0, minlength=len(uniq))
    sells = np.bincount(inv, weights=move[keep] < 0, minlength=len(uniq))
    for (i, level), b, s in zip(uniq.tolist(), buys, sells):
        out[i].append([level, int(b), int(s)])
    return out


@app.get("/footprint")
def footprint():
    symbol, tf = request.args.get("symbol", A.symbol), request.args.get("tf", A.tf)
    if tf not in TFS:
        abort(400)
    count = min(96, max(2, 172800 // SEC[tf]))  # at most about two days of ticks
    with LOCK:
        rates = mt5.copy_rates_from_pos(symbol, TF[tf], 0, count)
        info = mt5.symbol_info(symbol)
        if rates is None or not len(rates) or info is None:
            abort(502)
        opens = rates["time"].astype(np.int64)
        ticks = mt5.copy_ticks_range(symbol, datetime.fromtimestamp(int(opens[0]), timezone.utc),
                                     datetime.fromtimestamp(int(opens[-1]) + SEC[tf], timezone.utc),
                                     mt5.COPY_TICKS_ALL)
    step = nice_step(float(rates["close"][-1]) * 0.00005)
    cols = column_footprint(ticks, opens, step)
    return jsonify(step=step, digits=info.digits,
                   bars=[dict(t=(int(t) - OFFSET) * 1000, levels=c) for t, c in zip(opens, cols)])


@app.post("/signal")
def signal():
    sig = request.get_json()
    with LOCK:
        if sig.get("symbol") != A.symbol or sig.get("tf") not in AUTO_TFS:
            result = "ignored: signal is for another symbol or an unsupported timeframe"
        else:
            result = trade(sig) if enabled else "ignored: auto trading is paused"
    note(f"{'BUY' if sig['bull'] else 'SELL'} {sig.get('symbol')} {sig.get('tf')} {sig.get('kind', '')}: {result}")
    return jsonify(result=result)


log(f"{'LIVE' if A.live else 'DRY RUN'} {A.symbol} {A.tf}/{A.htf}, account {ACC.login}, "
    f"server UTC{OFFSET / 3600:+g}h. Open http://127.0.0.1:{A.port}")
if A.live:
    threading.Thread(target=manage_forever, daemon=True).start()
app.run("127.0.0.1", A.port, threaded=True)
