"""Places the dashboard's BUY/SELL signals on an MT5 DEMO account.  Run: python autotrader.py
Stop with Ctrl+C. Open trades keep their SL and TP at the broker."""
import math
import time
from datetime import datetime, timedelta, timezone

import MetaTrader5 as mt5
import pandas as pd

from app import BARS, SECONDS, TF, compute
from backtest import atr, session_of
from settings import DEFAULTS, MAX_DAILY_LOSS, SYMBOLS

MAGIC = 20261222  # marks this script's orders
MAX_DELAY = 30    # seconds after a candle opens during which an entry is still allowed


def log(symbol, text):
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {symbol}: {text}", flush=True)


def today_pnl(server_now):
    """Closed profit and loss of this script's trades since server midnight."""
    start = datetime.fromtimestamp(server_now - server_now % 86400, timezone.utc)
    deals = mt5.history_deals_get(start, start + timedelta(days=2))
    if deals is None:
        return None
    return sum(d.profit + d.commission + d.swap + d.fee for d in deals if d.magic == MAGIC)


def lot_size(info, order_type, price, sl):
    """Largest volume that loses no more than the risk amount at the SL."""
    loss = mt5.order_calc_profit(order_type, info.name, 1.0, price, sl)
    if not loss:
        return 0
    lots = math.floor(DEFAULTS["risk"] / abs(loss) / info.volume_step + 1e-9) * info.volume_step
    return round(min(lots, info.volume_max), 8) if lots >= info.volume_min else 0


def enter(symbol, side, atr_value):
    info, tick = mt5.symbol_info(symbol), mt5.symbol_info_tick(symbol)
    positions = mt5.positions_get()
    pnl = today_pnl(tick.time)
    if positions is None or pnl is None:
        return log(symbol, f"skipped, cannot read account: {mt5.last_error()}")
    if any(p.symbol == symbol for p in positions):
        return log(symbol, f"{side} skipped, a position is already open")
    open_risk = DEFAULTS["risk"] * sum(p.magic == MAGIC for p in positions)
    if -pnl + open_risk + DEFAULTS["risk"] > MAX_DAILY_LOSS:
        return log(symbol, f"{side} skipped, daily loss limit (today {pnl:.2f})")

    d = 1 if side == "BUY" else -1
    order_type = mt5.ORDER_TYPE_BUY if d == 1 else mt5.ORDER_TYPE_SELL
    price = tick.ask if d == 1 else tick.bid
    sl = round(price - d * SYMBOLS[symbol]["sl"] * atr_value, info.digits)
    tp = round(price + d * SYMBOLS[symbol]["tp"] * atr_value, info.digits)
    lots = lot_size(info, order_type, price, sl)
    if not lots:
        return log(symbol, f"{side} skipped, minimum lot would risk more than {DEFAULTS['risk']}")

    filling = (mt5.ORDER_FILLING_FOK if info.filling_mode & 1 else
               mt5.ORDER_FILLING_IOC if info.filling_mode & 2 else mt5.ORDER_FILLING_RETURN)
    result = mt5.order_send({
        "action": mt5.TRADE_ACTION_DEAL, "symbol": symbol, "volume": lots, "type": order_type,
        "price": price, "sl": sl, "tp": tp, "deviation": 30, "magic": MAGIC,
        "comment": "ripster-auto", "type_time": mt5.ORDER_TIME_GTC, "type_filling": filling,
    })
    if result is None or result.retcode != mt5.TRADE_RETCODE_DONE:
        why = mt5.last_error() if result is None else f"{result.retcode} {result.comment}"
        return log(symbol, f"{side} order FAILED: {why}")
    log(symbol, f"{side} {lots} lots at {result.price}, SL {sl}, TP {tp}")


def check(symbol, seen):
    """Act once per new candle, on the signal from the candle that just closed."""
    if not mt5.symbol_select(symbol, True):
        return
    tf = DEFAULTS["tf"]
    rates = mt5.copy_rates_from_pos(symbol, TF[tf], 0, BARS + 1)
    if rates is None or len(rates) < 500:
        return
    opened = int(rates[-1]["time"])
    previous, seen[symbol] = seen.get(symbol), opened
    if previous is None or previous == opened:
        return  # never trade a signal that was there before the script started
    df = pd.DataFrame(rates[:-1])
    df["time"] = df["time"].astype(int)
    last = int(df.time.iat[-1])
    sides = [e["kind"] for e in compute(df)[1] if e["time"] == last and e["kind"] in ("BUY", "SELL")]
    if not sides:
        return
    if tf != "D1" and session_of(opened, DEFAULTS["shift"]) not in SYMBOLS[symbol]["sessions"]:
        return
    if mt5.symbol_info_tick(symbol).time - opened > min(MAX_DELAY, SECONDS[tf]):
        return log(symbol, f"{sides[0]} skipped, signal is too old")
    enter(symbol, sides[0], float(atr(df).iat[-1]))


def is_demo():
    account = mt5.account_info()
    return account is not None and account.trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO


def main():
    if not mt5.initialize():
        raise SystemExit(f"MT5 not connected: {mt5.last_error()}")
    if not is_demo():
        raise SystemExit("Stopped: this script only trades on a demo account.")
    for symbol in SYMBOLS:
        if not mt5.symbol_select(symbol, True):
            raise SystemExit(f"Symbol {symbol} not found. Fix the name in settings.py.")
    for symbol, own in SYMBOLS.items():
        print(f"Auto trading {symbol} on {DEFAULTS['tf']}, sessions {own['sessions']}")
    seen = {}
    while True:
        if is_demo():  # checked again in case the terminal switches account
            for symbol in SYMBOLS:
                check(symbol, seen)
        time.sleep(2)


if __name__ == "__main__":
    main()
