"""Default settings for the pages, backtests and auto trader.
Edit here, then restart app.py and autotrader.py."""

# Use your broker's exact symbol names, for example "NAS100.r" or "USTEC".
SYMBOLS = {
    "XAUUSD": {"sl": 2.0, "tp": 1.3, "sessions": ["Asia", "NY"]},  # 19:00-23:30 and 11:30-15:00 New York
    "NAS100": {"sl": 2.5, "tp": 2.1, "sessions": ["Asia"]},  # 19:00-23:30 New York
}

DEFAULTS = {
    "symbol": "XAUUSD",   # shown when a page opens
    "tf": "M5",
    **SYMBOLS["XAUUSD"],
    "risk": 100,          # money risked per trade, in account currency
    "shift": 7,           # broker server hours ahead of New York
}

# Auto trader only: no new trade if it could take today's loss past this.
MAX_DAILY_LOSS = 300
