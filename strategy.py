"""Daily trend ensemble (long-only). Pure Python, closed daily candles only.

score = average of 3 independent trend forecasts:
  1) Donchian breakout ensemble (9 lookbacks)  2) momentum 14/28/56 days
  3) price above SMA 20/50/100/200
Buy only when score >= 50% AND BTC is above its 100-day average.
Position size is scaled down for volatile coins.
"""
from math import sqrt

DONCHIAN = (5, 10, 20, 30, 60, 90, 150, 250, 360)
MOMENTUM = (14, 28, 56)
SMAS = (20, 50, 100, 200)
BTC_SMA = 100
MIN_SCORE = 0.5
TARGET_VOL = 0.40   # higher = more return AND deeper drawdowns (0.6 was also tested)
MAX_WEIGHT = 0.20
MIN_DAYS = 91


def _donchian(c, n):
    """Replay one breakout model; returns its exit level if it is in a trend, else None."""
    stop = high = low = None
    for i in range(n - 1, len(c)):
        x = c[i]
        if high is None or c[i - n] == high or c[i - n] == low:   # an extreme left the window
            window = c[i - n + 1:i + 1]
            high, low = max(window), min(window)
        else:
            high, low = max(high, x), min(low, x)
        mid = (high + low) / 2
        if stop is not None:
            stop = None if x < stop else max(stop, mid)
        elif x >= high:
            stop = mid
    return stop


def analyze(daily):
    """daily: closed candles [{'t','c',...}], oldest first. None = not enough data."""
    c = [x["c"] for x in daily]
    if len(c) < MIN_DAYS:
        return None
    stops = [s for s in (_donchian(c, n) for n in DONCHIAN) if s is not None]
    donch = len(stops) / len(DONCHIAN)
    mom = sum(len(c) > n and c[-1] > c[-1 - n] for n in MOMENTUM) / len(MOMENTUM)
    sma = sum(len(c) >= n and c[-1] > sum(c[-n:]) / n for n in SMAS) / len(SMAS)
    rets = [c[i] / c[i - 1] - 1 for i in range(len(c) - 60, len(c))]
    mean = sum(rets) / len(rets)
    vol = sqrt(sum((r - mean) ** 2 for r in rets) / (len(rets) - 1) * 365)
    return {"score": (donch + mom + sma) / 3, "donchian": donch, "momentum": mom, "sma": sma,
            "vol": vol, "close": c[-1], "exit_level": max(stops) if stops else None}


def btc_filter(daily):
    """(is_up, close, average) for BTC; None = not enough data."""
    c = [x["c"] for x in daily]
    if len(c) < BTC_SMA:
        return None
    avg = sum(c[-BTC_SMA:]) / BTC_SMA
    return c[-1] > avg, c[-1], avg


def target_weights(analyses, btc_up):
    """Share of the wallet each coin should hold (0..MAX_WEIGHT, total <= 1)."""
    n = max(1, sum(a is not None for a in analyses.values()))
    w = {}
    for name, a in analyses.items():
        if a is None:
            continue
        x = 0.0
        if btc_up and a["score"] >= MIN_SCORE - 1e-9 and a["vol"] > 0:
            x = min(MAX_WEIGHT, a["score"] * min(2.0, TARGET_VOL / a["vol"]) / n)
        w[name] = x
    total = sum(w.values())
    if total > 1:
        w = {k: v / total for k, v in w.items()}
    return w
