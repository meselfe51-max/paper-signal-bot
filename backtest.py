"""Replays the REAL bot.py day by day over history (same code as live).

python backtest.py --data DIR [--fee 0.004]
DIR holds BTC.csv, ETH.csv, ... with columns t (unix seconds),o,h,l,c (hourly or daily).
"""
import argparse
import csv
import os
import time
from bisect import bisect_left
from datetime import datetime, timezone

import bot


def load(path):
    days = {}
    with open(path) as f:
        for r in csv.DictReader(f):
            t = int(float(r["t"])) // bot.DAY * bot.DAY
            if t not in days:
                days[t] = {"t": t, "o": float(r["o"]), "c": float(r["c"])}
            days[t]["c"] = float(r["c"])
    return days


def replay(data, start, end, fee):
    """data: {pair: {day_ts: candle}}. Runs bot.run_signals for every day. -> (daily equity, orders, halted)"""
    keys = {p: sorted(d) for p, d in data.items()}
    clock = [0]

    def fake_fetch(pair, interval):
        days = data[pair]
        k = keys[pair]
        i = bisect_left(k, clock[0])
        past = [days[t] for t in k[max(0, i - 719):i]]
        if clock[0] in days:       # forming candle: only its open price is known
            past.append({"t": clock[0], "c": days[clock[0]]["o"]})
        return past

    saved = bot.fetch_candles, bot.FEE, bot.API_PAUSE
    bot.fetch_candles, bot.FEE, bot.API_PAUSE = fake_fetch, fee, 0
    try:
        st = bot.new_state()
        curve, orders, prices = [], 0, {}
        for day in range(start, end + 1, bot.DAY):
            clock[0] = day
            msgs = []
            bot.run_signals(st, day + 60, msgs, prices)
            orders += sum(m.startswith(("🟢", "🟠", "🔴")) for m in msgs)
            for name in st["open"]:
                days = data[bot.NAME2PAIR[name]]
                if day in days:
                    prices[name] = days[day]["c"]
            curve.append((day, bot.equity(st, prices)))
    finally:
        bot.fetch_candles, bot.FEE, bot.API_PAUSE = saved
    return curve, orders, st["halted"]


def drawdown(values):
    peak, worst = values[0], 0.0
    for v in values:
        peak = max(peak, v)
        worst = max(worst, 1 - v / peak)
    return worst


def health_report(now, test_days=360):
    """Twice-a-month check: replay the current rules on the last 12 months of Kraken data."""
    data = {}
    for pair, _ in bot.PAIRS:
        data[pair] = {c["t"]: c for c in bot.fetch_candles(pair, 1440) if c["t"] + bot.DAY <= now}
        time.sleep(bot.API_PAUSE)
    end = max(data["XBTUSD"])
    start = end - (test_days - 1) * bot.DAY
    curve, orders, _ = replay(data, start, end, bot.FEE)
    eq = [bot.START_BALANCE] + [v for _, v in curve]
    ret, dd = eq[-1] / eq[0] - 1, drawdown(eq)
    btc = data["XBTUSD"]
    hold = btc[end]["c"] / btc[start]["o"] - 1
    warn = dd > 0.25 or ret < -0.15
    return (f"🧪 تست دوهفته‌ای منطق (۱۲ ماه آخر، با کارمزد)\n\n"
            f"بازده بات: {ret * 100:+.1f}%\nبیشترین افت: {dd * 100:.1f}%\n"
            f"نگه‌داشتن BTC: {hold * 100:+.1f}%\nتعداد سفارش: {orders}\n\n"
            + ("⚠️ خارج از محدوده‌ی تست‌های قبلی؛ منطق باید دستی بازبینی شود." if warn
               else "✅ افت و بازده در محدوده‌ی قابل‌قبول است.")
            + "\nاین تست چیزی را خودکار تغییر نمی‌دهد و روی کیف پول اثری ندارد.")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="data")
    ap.add_argument("--fee", type=float, default=bot.FEE)
    args = ap.parse_args()
    data = {pair: load(os.path.join(args.data, name.split("/")[0] + ".csv")) for pair, name in bot.PAIRS}
    start = int(datetime(2021, 1, 1, tzinfo=timezone.utc).timestamp())
    curve, orders, halted = replay(data, start, max(data["XBTUSD"]), args.fee)
    years, last = {}, bot.START_BALANCE
    for day, eq in curve:
        y = min(datetime.fromtimestamp(day, timezone.utc).year, 2025)   # 2025+2026 = one period
        first = years.get(y, (last, 0))[0]
        years[y] = (first, eq)
        last = eq
    for y, (a, z) in years.items():
        print(f"{'2025-26' if y == 2025 else y!s:8s} {(z / a - 1) * 100:+7.1f}%")
    print(f"fee {args.fee:.2%} | total {(last / bot.START_BALANCE - 1) * 100:+.0f}% | "
          f"max drawdown {drawdown([v for _, v in curve]) * 100:.0f}% | orders {orders} | halted {halted}")


if __name__ == "__main__":
    main()
