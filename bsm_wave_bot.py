"""BSM Wave bot: Python port of BSM_Wave_Zone_EA_v5.mq5 (Windows, running MT5 terminal).

    pip install MetaTrader5 pandas
    python bsm_wave_bot.py              # signal only, never sends orders
    python bsm_wave_bot.py --history    # list past raw signals to compare with the EA
    python bsm_wave_bot.py --trade      # place orders, DEMO accounts only
"""
import argparse
import json
import os
import time
from datetime import datetime, timedelta, timezone

import pandas as pd

try:
    import MetaTrader5 as mt5
except ImportError:
    raise SystemExit("Run: pip install MetaTrader5 pandas   (Windows only)")

# ---------------- settings ----------------
SYMBOL = "XAUUSD"
FAST, SLOW, SMOOTH = 90, 1300, 2.0
SCALE, FLAT = 12.0, 0.05
CONFIRM_BARS = 2
REQUIRE_CROSS, REQUIRE_FLIP = True, True
BUY_ZONE, SELL_ZONE = 0.0, 0.0

LOT = 0.07
SL_PRICE = 20.0          # stop distance in price units ($20 on gold), 0 = none
TP_PRICE = 0.0
MAX_SPREAD_PTS = 0       # 0 = off
DEVIATION = 30
MAGIC = 253330           # differs from the EA (253329)

PROP_ALT = True
STOP_AFTER_WIN = True
MAX_DAILY_LOSS = 300.0   # account currency, 0 = off (new default)
DAILY_TARGET = 0.0       # 0 = off
MAX_LOSSES_PER_DAY = 2   # 0 = off (new, not in the EA)
TRACK_MANUAL = True      # manual trades closed on a daily limit

BARS = 12000


def log(msg):
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}", flush=True)


# ---------------- indicator ----------------
def get_bars():
    """Closed M1 bars only (position 0 is the forming bar)."""
    rates = mt5.copy_rates_from_pos(SYMBOL, mt5.TIMEFRAME_M1, 1, BARS)
    if rates is None or len(rates) < SLOW * 3:
        return None
    return pd.DataFrame(rates)


def compute_wave(df):
    close, prev = df["close"], df["close"].shift(1)
    fast = close.ewm(span=FAST, adjust=False).mean()
    slow = close.ewm(span=SLOW, adjust=False).mean()
    tr = pd.concat([df["high"] - df["low"], (df["high"] - prev).abs(),
                    (df["low"] - prev).abs()], axis=1).max(axis=1)
    atr = tr.rolling(SLOW).mean()          # MT5 iATR is a simple average

    vf = max(0.1, min(20.0, SMOOTH))
    a_wave = 2 / (max(1.0, 3 * vf) + 1)
    a_sig = 2 / (max(2.0, FAST * min(vf, 5.0) * 0.6) + 1)
    a_norm = 2 / (max(200, SLOW * 2) + 1)

    start = max(SLOW - 1, len(df) - max(1500, SLOW * 3))
    wave, sig, col, times = [], [], [], []
    abs_ema = 0.0
    for i in range(start, len(df)):
        diff, a = fast.iat[i] - slow.iat[i], atr.iat[i]
        if not wave or abs_ema <= 0:
            abs_ema = max(abs(diff), a * 0.5)
        else:
            abs_ema += a_norm * (abs(diff) - abs_ema)
        denom = max(abs_ema, a * 0.25)
        val = diff / denom * SCALE if denom > 0 else 0.0
        if not wave:
            w, s, c = val, val, 0
        else:
            w = wave[-1] + a_wave * (val - wave[-1])
            s = sig[-1] + a_sig * (w - sig[-1])
            slope = w - wave[-1]
            c = col[-1] if abs(slope) < FLAT else (0 if slope > 0 else 1)
        wave.append(w)
        sig.append(s)
        col.append(c)
        times.append(int(df["time"].iat[i]))
    return wave, sig, col, times


def signal_at(wave, sig, col, i):
    """+1 buy, -1 sell, 0 nothing, for closed bar i. colour 0 = green, 1 = red."""
    n = CONFIRM_BARS
    w, c = wave[i], col[i]
    if any(col[i - b] != c for b in range(1, n)):
        return 0
    if FLAT > 0 and abs(w - wave[i - 1]) < FLAT:
        return 0
    flip = not REQUIRE_FLIP or col[i - n] != c
    d = 1 if c == 0 else -1
    if REQUIRE_CROSS:
        if (w - sig[i]) * d <= 0:
            return 0
        if not (flip or (wave[i - 1] - sig[i]) * d <= 0):
            return 0
    elif not flip:
        return 0
    if d == 1:
        return 1 if min(w, wave[i - n]) <= BUY_ZONE else 0
    return -1 if max(w, wave[i - n]) >= SELL_ZONE else 0


# ---------------- state (survives restarts) ----------------
def load_state(path):
    state = {"day": "", "start_equity": 0.0, "halted": "", "losses": 0,
             "last_signal": 0, "next_dir": 0, "seen": None, "last_bar": 0}
    if os.path.exists(path):
        with open(path) as f:
            state.update(json.load(f))
    return state


def save_state(path, state):
    with open(path + ".tmp", "w") as f:
        json.dump(state, f)
    os.replace(path + ".tmp", path)


def server_day(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%d")


# ---------------- orders ----------------
def positions(manual=False):
    found = mt5.positions_get(symbol=SYMBOL)
    if found is None:
        raise RuntimeError(f"positions_get failed: {mt5.last_error()}")
    return [p for p in found if p.magic == MAGIC or (manual and p.magic == 0)]


def send(request):
    mode = mt5.symbol_info(SYMBOL).filling_mode
    request["type_filling"] = (mt5.ORDER_FILLING_FOK if mode & 1 else
                               mt5.ORDER_FILLING_IOC if mode & 2 else
                               mt5.ORDER_FILLING_RETURN)
    result = mt5.order_send(request)
    ok = result is not None and result.retcode == mt5.TRADE_RETCODE_DONE
    if not ok:
        log(f"Order failed: {result.comment if result else mt5.last_error()}")
    return ok


def close_position(p):
    tick = mt5.symbol_info_tick(SYMBOL)
    buy = p.type == mt5.POSITION_TYPE_BUY
    return send({"action": mt5.TRADE_ACTION_DEAL, "symbol": SYMBOL, "position": p.ticket,
                 "volume": p.volume, "magic": p.magic, "deviation": DEVIATION,
                 "type": mt5.ORDER_TYPE_SELL if buy else mt5.ORDER_TYPE_BUY,
                 "price": tick.bid if buy else tick.ask})


def open_trade(direction):
    info, tick = mt5.symbol_info(SYMBOL), mt5.symbol_info_tick(SYMBOL)
    if MAX_SPREAD_PTS and info.spread > MAX_SPREAD_PTS:
        return False
    price = tick.ask if direction == 1 else tick.bid
    min_dist = (info.trade_stops_level + 2) * info.point
    req = {"action": mt5.TRADE_ACTION_DEAL, "symbol": SYMBOL, "volume": LOT,
           "type": mt5.ORDER_TYPE_BUY if direction == 1 else mt5.ORDER_TYPE_SELL,
           "price": price, "magic": MAGIC, "deviation": DEVIATION, "comment": "BSM_py"}
    if SL_PRICE:
        req["sl"] = round(price - direction * max(SL_PRICE, min_dist), info.digits)
    if TP_PRICE:
        req["tp"] = round(price + direction * max(TP_PRICE, min_dist), info.digits)
    return send(req)


# ---------------- daily rules ----------------
def process_closed_deals(state, server_time):
    now = datetime.fromtimestamp(server_time, timezone.utc)
    deals = mt5.history_deals_get(now - timedelta(days=7), now + timedelta(days=1))
    if deals is None:
        raise RuntimeError(f"history_deals_get failed: {mt5.last_error()}")
    mine = [d for d in deals if d.symbol == SYMBOL and d.magic == MAGIC
            and d.entry == mt5.DEAL_ENTRY_OUT]
    if state["seen"] is None:                      # first ever run
        state["seen"] = [d.ticket for d in mine]
        return
    for d in mine:
        if d.ticket in state["seen"]:
            continue
        state["seen"].append(d.ticket)
        pnl = d.profit + d.swap + d.commission
        closed_dir = 1 if d.type == mt5.DEAL_TYPE_SELL else -1
        today = server_day(d.time) == state["day"]
        if pnl > 0 or d.reason == mt5.DEAL_REASON_TP:
            if PROP_ALT:
                state["next_dir"] = -closed_dir
            if STOP_AFTER_WIN and today:
                state["halted"] = f"win {pnl:+.2f}"
        else:
            if today:
                state["losses"] += 1
            if PROP_ALT:
                state["next_dir"] = 0
                if not positions():
                    state["last_signal"] = 0
        log(f"Closed trade: {pnl:+.2f}")
    state["seen"] = state["seen"][-500:]


def update_daily(state, server_time):
    equity = mt5.account_info().equity
    day = server_day(server_time)
    if day != state["day"]:
        state.update(day=day, start_equity=equity, halted="", losses=0)
    process_closed_deals(state, server_time)
    pnl = equity - state["start_equity"]
    reason = ""
    if MAX_DAILY_LOSS and pnl <= -MAX_DAILY_LOSS:
        reason = f"max daily loss {pnl:.2f}"
    elif DAILY_TARGET and STOP_AFTER_WIN and pnl >= DAILY_TARGET:
        reason = f"daily target {pnl:+.2f}"
    if reason:
        state["halted"] = reason
        for p in positions(TRACK_MANUAL):          # retried every loop until flat
            close_position(p)
    elif MAX_LOSSES_PER_DAY and state["losses"] >= MAX_LOSSES_PER_DAY and not state["halted"]:
        state["halted"] = f"{state['losses']} losses today"


def execute(state, direction):
    if direction == state["last_signal"]:
        return
    opposite = [p for p in positions() if (p.type == mt5.POSITION_TYPE_BUY) != (direction == 1)]
    closed_pnl = 0.0
    for p in opposite:
        if not close_position(p):
            return
        closed_pnl += p.profit + p.swap
    if opposite:
        # count this close before deciding whether a new entry is allowed
        time.sleep(1)
        update_daily(state, mt5.symbol_info_tick(SYMBOL).time)
        if PROP_ALT:
            if closed_pnl > 0:
                state["next_dir"], state["last_signal"] = direction, -direction
                if STOP_AFTER_WIN:
                    state["halted"] = f"win {closed_pnl:+.2f}"
                    return
            else:
                state["next_dir"] = 0
    if state["halted"] or (PROP_ALT and state["next_dir"] not in (0, direction)):
        return
    if positions():
        state["last_signal"] = direction
    elif open_trade(direction):
        state["last_signal"] = direction
        log(f"Opened {'BUY' if direction == 1 else 'SELL'} {LOT}")


# ---------------- main ----------------
def show_history():
    df = get_bars()
    if df is None:
        raise SystemExit("Not enough M1 history. Scroll back on the MT5 chart and retry.")
    wave, sig, col, times = compute_wave(df)
    # skip the warm-up stretch
    for i in range(min(500, len(wave)), len(wave)):
        d = signal_at(wave, sig, col, i)
        if d:
            t = datetime.fromtimestamp(times[i], timezone.utc)
            print(f"{t:%Y-%m-%d %H:%M}  {'BUY ' if d == 1 else 'SELL'}  wave={wave[i]:.2f}")


def run(trade):
    path = f"bsm_state_{mt5.account_info().login}_{'trade' if trade else 'signal'}.json"
    state = load_state(path)
    log(f"Running on {SYMBOL} M1 in {'DEMO TRADING' if trade else 'SIGNAL ONLY'} mode. Ctrl+C stops.")
    while True:
        try:
            tick = mt5.symbol_info_tick(SYMBOL)
            account = mt5.account_info()
            if tick is None or account is None:
                raise RuntimeError(f"no connection: {mt5.last_error()}")
            if trade:
                if account.trade_mode != mt5.ACCOUNT_TRADE_MODE_DEMO:
                    raise SystemExit("Account is not a demo. Stopping.")
                update_daily(state, tick.time)
            df = get_bars()
            if df is not None and int(df["time"].iat[-1]) != state["last_bar"]:
                wave, sig, col, times = compute_wave(df)
                i = len(wave) - 1
                d = signal_at(wave, sig, col, i)
                state["last_bar"] = times[i]
                log(f"wave={wave[i]:.2f} sig={sig[i]:.2f} "
                    f"{'GREEN' if col[i] == 0 else 'RED'} {state['halted']}")
                if d:
                    log(f"SIGNAL {'BUY' if d == 1 else 'SELL'}")
                    if trade:
                        execute(state, d)
            save_state(path, state)
        except RuntimeError as error:
            log(f"Error: {error}")
            time.sleep(5)
        time.sleep(1)


def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--trade", action="store_true", help="place orders (demo only)")
    group.add_argument("--history", action="store_true", help="list past signals")
    args = parser.parse_args()
    if not mt5.initialize():
        raise SystemExit(f"Cannot connect to MT5: {mt5.last_error()}")
    try:
        if not mt5.symbol_select(SYMBOL, True):
            raise SystemExit(f"Symbol {SYMBOL} not found")
        if args.history:
            show_history()
        else:
            run(args.trade)
    except KeyboardInterrupt:
        log("Stopped. Open positions keep their stop loss.")
    finally:
        mt5.shutdown()


if __name__ == "__main__":
    main()
