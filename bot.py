"""Paper-trading bot v5 - daily trend ensemble, long-only spot, ONE shared wallet.

Decides once per day after the daily candle closes (00:00 UTC). Kraken prices, Telegram alerts.
Runs from GitHub Actions. Pure standard library. All trades are virtual.
"""
import json
import os
import shutil
import time
import urllib.request
from datetime import datetime, timezone

import strategy

PAIRS = [
    ("XBTUSD", "BTC/USD"), ("ETHUSD", "ETH/USD"), ("SOLUSD", "SOL/USD"), ("XRPUSD", "XRP/USD"),
    ("ADAUSD", "ADA/USD"), ("LINKUSD", "LINK/USD"), ("AVAXUSD", "AVAX/USD"), ("LTCUSD", "LTC/USD"),
    ("DOTUSD", "DOT/USD"), ("ATOMUSD", "ATOM/USD"),
]
# coins no longer traded, kept only so an old open position can be priced and closed
RETIRED = {"PAXG/USD": "PAXGUSD"}
NAME2PAIR = dict({n: p for p, n in PAIRS}, **RETIRED)

START_BALANCE = 1000.0
FEE = 0.004          # per side (Kraken Pro entry-tier maker fee)
SLIP = 0.0007
BAND = 0.03          # rebalance only if a position is off by more than 3% of the wallet
HARD_DD = 0.35       # no new buys after this drawdown from the all-time peak (manual reset)
DAY = 86400
DATA_GRACE = 6 * 3600   # wait this long for a missing coin before trading without it
DAILY_HOUR_UTC = 6
API_PAUSE = 0.7
STATE_FILE = "state.json"
BAK_FILE = STATE_FILE + ".bak"
STATE_VERSION = 3                  # unchanged, so the existing wallet and history continue
STATE_KIND = "shared-wallet-long"
REQUIRED_KEYS = ("balance", "open", "history", "pairs")
OUTBOX_MAX = 200


# ---------------- helpers ----------------
def http_json(url, data=None, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps(data).encode() if data is not None else None,
                headers={"User-Agent": "paper-signal-bot", "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode())
        except Exception as e:  # noqa
            last = e
            time.sleep(3 * (i + 1))
    raise last


def fetch_candles(pair, interval):
    url = f"https://api.kraken.com/0/public/OHLC?pair={pair}&interval={interval}"
    j = http_json(url)
    if j.get("error"):
        raise RuntimeError(str(j["error"]))
    res = j["result"]
    key = next(k for k in res if k != "last")
    return [
        {"t": int(r[0]), "o": float(r[1]), "h": float(r[2]), "l": float(r[3]),
         "c": float(r[4]), "v": float(r[6])}
        for r in res[key]
    ]


def fmt(x):
    if abs(x) >= 100:
        return f"{x:,.1f}"
    if abs(x) >= 1:
        return f"{x:,.3f}"
    return f"{x:,.5f}"


def split_text(text, limit=3900):
    parts = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut <= 0:
            cut = limit
        parts.append(text[:cut])
        text = text[cut:].lstrip("\n")
    parts.append(text)
    return parts


def send(text):
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    if not token or not chat:
        print("[DRY RUN]\n" + text + "\n")
        return
    for part in split_text(text):
        http_json(f"https://api.telegram.org/bot{token}/sendMessage",
                  {"chat_id": chat, "text": part, "disable_web_page_preview": True})


def flush_outbox(st):
    """Send queued messages in order; anything that fails stays queued for the next run."""
    while st["outbox"]:
        try:
            send(st["outbox"][0])
            st["outbox"].pop(0)
        except Exception as e:  # noqa
            print(f"[SEND ERROR] {e}")
            return False
    return True


# ---------------- state ----------------
def new_state():
    return {"v": STATE_VERSION, "kind": STATE_KIND, "balance": START_BALANCE,
            "peak_all": START_BALANCE, "open": {}, "history": [], "pairs": {}, "last_daily": "",
            "signal_day": 0, "analysis": {}, "btc": None, "halted": False, "outbox": [],
            "tg_offset": 0, "tg_commands_version": 0, "engine": ""}


def _read(path):
    with open(path) as f:
        return json.load(f)


def valid_state(st):
    return (isinstance(st, dict) and st.get("v") == STATE_VERSION and st.get("kind") == STATE_KIND
            and all(k in st for k in REQUIRED_KEYS))


def fill_defaults(st):
    for k, v in new_state().items():
        st.setdefault(k, v)
    for name, t in st["open"].items():       # convert positions opened by the old bot
        if "qty" not in t:
            st["open"][name] = {"qty": t["size"] / t["entry"], "size": t["size"], "entry": t["entry"],
                                "opened": t["opened"], "realized": -t["size"] * 0.0026}
            st["balance"] -= t["size"] * 0.0026
    return st


def load_state():
    """Returns (state, status). status: ok | fresh | restored.

    Never silently deletes or resets a wallet: a state file from another bot/version is archived
    (state_old_*.json), a corrupt one is restored from the backup, and if that fails too the bot
    stops with an error instead of starting from zero.
    """
    if not os.path.exists(STATE_FILE):
        return new_state(), "fresh"
    try:
        st = _read(STATE_FILE)
    except Exception as e:  # noqa
        print(f"[STATE ERROR] {e}")
        if os.path.exists(BAK_FILE):
            try:
                bak = _read(BAK_FILE)
                if valid_state(bak):
                    return fill_defaults(bak), "restored"
            except Exception as e2:  # noqa
                print(f"[BACKUP ERROR] {e2}")
        raise RuntimeError("state.json is corrupt and no valid backup exists; "
                           "fix or delete it manually (the bot will not reset the wallet by itself)")
    if valid_state(st):
        shutil.copyfile(STATE_FILE, BAK_FILE)  # backup of the last good state
        return fill_defaults(st), "ok"
    v = st.get("v", "x") if isinstance(st, dict) else "x"
    os.replace(STATE_FILE, f"state_old_v{v}_{int(time.time())}.json")  # old/foreign format: archive it
    print("[STATE] state.json is not from this bot version; archived it and starting fresh")
    return new_state(), "fresh"


def save_state(st):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, STATE_FILE)  # atomic: never leaves a half-written file


# ---------------- wallet ----------------
def free_cash(st):
    return st["balance"] - sum(t["size"] for t in st["open"].values())


def equity(st, prices):
    return st["balance"] + sum(t["qty"] * prices.get(n, t["entry"]) - t["size"]
                               for n, t in st["open"].items())


def buy(st, name, value, price, now):
    """Buy up to `value` dollars. Returns the amount actually bought."""
    px = price * (1 + SLIP)
    value = min(value, free_cash(st) / (1 + FEE))
    if value < 1:
        return 0.0
    t = st["open"].setdefault(name, {"qty": 0.0, "size": 0.0, "entry": px, "opened": now, "realized": 0.0})
    t["qty"] += value / px
    t["size"] += value
    t["entry"] = t["size"] / t["qty"]
    t["realized"] -= value * FEE
    st["balance"] -= value * FEE
    return value


def sell(st, name, value, price, now, why, close_all=False):
    """Sell `value` dollars (or everything). Returns (sold, net_pnl, closed_record_or_None)."""
    t = st["open"][name]
    px = price * (1 - SLIP)
    frac = 1.0 if close_all else min(1.0, value / (t["qty"] * price))
    qty, cost = t["qty"] * frac, t["size"] * frac
    proceeds = qty * px
    net = proceeds - cost - proceeds * FEE
    st["balance"] += net
    t["realized"] += net
    t["qty"] -= qty
    t["size"] -= cost
    if frac < 1.0:
        return proceeds, net, None
    rec = {"pair": name, "entry": t["entry"], "exit": px, "net": t["realized"], "why": why,
           "balance": st["balance"], "opened": int(t["opened"]), "closed": int(now)}
    st["history"].append(rec)
    del st["open"][name]
    return proceeds, net, rec


def stats(h):
    wins = sum(x["net"] > 0 for x in h)
    gain = sum(x["net"] for x in h if x["net"] > 0)
    loss = -sum(x["net"] for x in h if x["net"] <= 0)
    pf = gain / loss if loss > 0 else (float("inf") if gain > 0 else 0.0)
    return len(h), wins, len(h) - wins, pf


def wallet_text(st, prices=None):
    eq = equity(st, prices or {})
    n, w, l, pf = stats(st["history"])
    head = (f"کیف پول: {eq:.2f} دلار (آزاد: {free_cash(st):.2f})\n"
            f"بازده کل: {(eq / START_BALANCE - 1) * 100:+.2f}%")
    if n:
        pf_txt = "∞" if pf == float("inf") else f"{pf:.2f}"
        head += f"\nمعاملات بسته: {n} · {w} سود · {l} ضرر · ضریب سود: {pf_txt}"
    return head


def score_text(a):
    return (f"قدرت روند {a['score'] * 100:.0f}% (شکست {a['donchian'] * 100:.0f}% · "
            f"مومنتوم {a['momentum'] * 100:.0f}% · میانگین‌ها {a['sma'] * 100:.0f}%)")


def reason_text(st, name):
    """Why the bot does or does not want this coin."""
    a = st["analysis"].get(name)
    if not a:
        return "داده‌ی کافی نیست"
    if not st["btc"] or not st["btc"][0]:
        return "فیلتر BTC خاموش است (BTC زیر میانگین ۱۰۰ روزه)"
    if a["score"] < strategy.MIN_SCORE - 1e-9:
        return f"قدرت روند کمتر از {strategy.MIN_SCORE * 100:.0f}% است"
    return f"روند تأیید شده؛ سهم هدف {a['weight'] * 100:.1f}% کیف پول"


# ---------------- daily decision ----------------
def closed_daily(pair, now):
    return [c for c in fetch_candles(pair, 1440) if c["t"] + DAY <= now]


def run_signals(st, now, msgs, prices):
    """Once per closed daily candle: analyse every coin and rebalance. Returns True if done."""
    day = int(now // DAY) * DAY - DAY          # open time of the last closed daily candle
    analyses, btc, missing = {}, None, []
    for pair, name in PAIRS:
        try:
            raw = fetch_candles(pair, 1440)
            d = [c for c in raw if c["t"] + DAY <= now]
            if not d or d[-1]["t"] != day:
                raise RuntimeError("کندل روزانه‌ی آخر هنوز نرسیده")
            analyses[name] = strategy.analyze(d)
            prices[name] = raw[-1]["c"]
            if name == "BTC/USD":
                btc = strategy.btc_filter(d)
        except Exception as e:  # noqa
            print(f"[ERROR] {name}: {e}")
            missing.append(name)
        time.sleep(API_PAUSE)
    for name in list(st["open"]):
        if name in RETIRED:
            try:
                prices[name] = fetch_candles(RETIRED[name], 60)[-1]["c"]
            except Exception as e:  # noqa
                print(f"[ERROR] {name}: {e}")
    if btc is None or (missing and now - (day + DAY) < DATA_GRACE):
        return False                           # try again on the next run

    weights = strategy.target_weights(analyses, btc[0])
    for name, a in analyses.items():
        if a:
            a["weight"] = weights[name]
    st["analysis"], st["btc"] = analyses, list(btc)

    eq = equity(st, prices)
    st["peak_all"] = max(st["peak_all"], eq)
    if not st["halted"] and eq < st["peak_all"] * (1 - HARD_DD):
        st["halted"] = True
        msgs.append(f"🛑 افت کیف پول از {HARD_DD * 100:.0f}% گذشت. خرید جدید متوقف شد.\n"
                    f"برای ادامه در state.json مقدار halted را false و peak_all را برابر balance بگذار.")

    orders = []
    for name in set(weights) | set(st["open"]):
        if name in missing or name not in prices:
            continue
        t = st["open"].get(name)
        cur = t["qty"] * prices[name] / eq if t else 0.0
        tgt = weights.get(name, 0.0)
        if abs(tgt - cur) > BAND or (tgt == 0 and t):
            orders.append((tgt - cur, name, tgt))

    for diff, name, tgt in sorted(orders):     # sells first, so they free cash for buys
        price = prices[name]
        if diff < 0:
            if tgt == 0:
                why = ("دیگر در فهرست بات نیست" if name in RETIRED else reason_text(st, name))
                _, _, rec = sell(st, name, 0, price, now, why, close_all=True)
                msgs.append(close_msg(st, name, rec, prices))
            else:
                sold, net, _ = sell(st, name, -diff * eq, price, now, "")
                msgs.append(f"🟠 کاهش موقعیت · {name}\nفروش {sold:.2f} دلار در {fmt(price)} · "
                            f"نتیجه‌ی این بخش {net:+.2f} دلار\n{score_text(analyses[name])}")
        elif not st["halted"]:
            new = name not in st["open"]
            got = buy(st, name, diff * eq, price, now)
            if got:
                msgs.append(buy_msg(st, name, got, price, new))
    st["signal_day"] = day
    return True


def buy_msg(st, name, value, price, new):
    a = st["analysis"][name]
    title = "🟢 سیگنال خرید" if new else "🟢 افزایش موقعیت"
    exit_line = f"\nنزدیک‌ترین سطح خروج یکی از مدل‌ها: {fmt(a['exit_level'])}" if a["exit_level"] else ""
    return (f"{title} · {name}\n{score_text(a)}\n"
            f"BTC بالای میانگین ۱۰۰ روزه ✅\n\n"
            f"قیمت: {fmt(price)} · مبلغ: {value:.2f} دلار\n"
            f"سهم هدف: {a['weight'] * 100:.1f}% کیف پول (نوسان سالانه {a['vol'] * 100:.0f}%){exit_line}\n\n"
            f"خروج با بررسی روزانه اعلام می‌شود. این معامله مجازی است.")


def close_msg(st, name, rec, prices):
    win = rec["net"] > 0
    return (f"{'🟢' if win else '🔴'} معامله بسته شد · {name}\n"
            f"دلیل: {rec['why']}\n"
            f"میانگین ورود {fmt(rec['entry'])} ← خروج {fmt(rec['exit'])}\n"
            f"مدت: {max(0, rec['closed'] - rec['opened']) / DAY:.0f} روز\n"
            f"{'سود' if win else 'ضرر'}: {rec['net']:+.2f} دلار (بعد از کارمزد)\n\n{wallet_text(st, prices)}")


# ---------------- replies ----------------
FORECAST_NOTE = ("دقت پیش‌بینی: در ۲۰۱۹ تا ۲۰۲۲ با روند قوی و BTC صعودی، حدود ۵۸٪ مواقع قیمت "
                 "۱۴ روز بعد بالاتر بود؛ در ۲۰۲۳ تا ۲۰۲۶ فقط ۴۱ تا ۴۹٪. "
                 "این امتیاز «جهت فعلی روند» است، نه تضمین حرکت بعدی.")


def status_reply(st, prices, now):
    if not st["open"]:
        return "الان هیچ موقعیت بازی نیست (پول نقد).\n\n" + wallet_text(st, prices)
    lines = []
    for name, t in st["open"].items():
        line = (f"{name} · مقدار {t['size']:.2f} دلار · میانگین ورود {fmt(t['entry'])} · "
                f"{max(0, now - t['opened']) / DAY:.0f} روز")
        px = prices.get(name)
        if px:
            line += (f"\n   الان {fmt(px)} ({t['qty'] * px - t['size']:+.2f} دلار، "
                     f"{(px / t['entry'] - 1) * 100:+.2f}%)")
        lines.append(line)
    return "موقعیت‌های باز:\n" + "\n".join(lines) + "\n\n" + wallet_text(st, prices)


def stats_reply(st):
    per = []
    for name in NAME2PAIR:
        h = [x for x in st["history"] if x["pair"] == name]
        if h:
            per.append(f"{name}: {len(h)} معامله · مجموع {sum(x['net'] for x in h):+.2f} دلار")
    return wallet_text(st) + "\n\nسهم هر ارز:\n" + ("\n".join(per) or "هنوز چیزی نیست")


def plan_reply(st, prices):
    if not st["btc"]:
        return "هنوز اولین تحلیل روزانه انجام نشده."
    up, close, avg = st["btc"]
    lines = [f"رژیم بازار: {'صعودی ✅' if up else 'غیرصعودی ❌ (خرید خاموش)'}",
             f"BTC {fmt(close)} · میانگین ۱۰۰ روزه {fmt(avg)} ({(close / avg - 1) * 100:+.1f}%)"]
    order = sorted(st["analysis"].items(), key=lambda x: -(x[1] or {}).get("score", -1))
    for name, a in order:
        if not a:
            continue
        live = prices.get(name, a["close"])
        block = f"\n{name} · {fmt(live)}\n{score_text(a)}\n{reason_text(st, name)}"
        if name in st["open"] and a["exit_level"]:
            block += f"\nسطح خروج اولین مدل: {fmt(a['exit_level'])} ({(a['exit_level'] / live - 1) * 100:+.1f}%)"
        lines.append(block)
    return "\n".join(lines) + "\n\n" + FORECAST_NOTE


def diagnostics_reply(st):
    if not st["signal_day"]:
        return "هنوز اولین تحلیل روزانه انجام نشده."
    day = datetime.fromtimestamp(st["signal_day"], timezone.utc).strftime("%Y-%m-%d")
    lines = [f"آخرین کندل بررسی‌شده: {day} (UTC)" + (" · 🛑 خرید متوقف" if st["halted"] else "")]
    for _, name in PAIRS:
        lines.append(f"{name}: {reason_text(st, name)}")
    return "\n".join(lines)


# ---------------- Telegram commands ----------------
TELEGRAM_COMMANDS = (
    {"command": "start", "description": "شروع و نمایش راهنما"},
    {"command": "status", "description": "معاملات باز و قیمت فعلی"},
    {"command": "stats", "description": "وضعیت کیف پول و آمار"},
    {"command": "plan", "description": "پیش‌بینی روند و سطح‌ها"},
    {"command": "diagnostics", "description": "چرا هر ارز خریده شده یا نه"},
    {"command": "help", "description": "نمایش راهنمای دستورها"},
)
TELEGRAM_COMMANDS_VERSION = 2
HELP_TEXT = ("دستورها:\n" +
             "\n".join(f"/{item['command']} {item['description']}" for item in TELEGRAM_COMMANDS) +
             "\n\nجواب‌ها با اجرای بعدی بات می‌آیند (معمولاً ۱ تا ۲ دقیقه). همه‌ی معاملات مجازی‌اند.")


def sync_telegram_commands(st):
    """Keep Telegram's slash-command menu in sync with HELP_TEXT and the command router."""
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    if not token or st.get("tg_commands_version") == TELEGRAM_COMMANDS_VERSION:
        return
    try:
        response = http_json(
            f"https://api.telegram.org/bot{token}/setMyCommands",
            {"commands": list(TELEGRAM_COMMANDS)}, tries=1)
        if response.get("ok"):
            st["tg_commands_version"] = TELEGRAM_COMMANDS_VERSION
        else:
            print(f"[COMMAND MENU ERROR] {response}")
    except Exception as e:  # noqa
        print(f"[COMMAND MENU ERROR] {e}")




def poll_commands(st, prices, now):
    """Reads new Telegram messages from YOUR chat only and returns reply texts."""
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    if not token or not chat:
        return []
    try:
        j = http_json(f"https://api.telegram.org/bot{token}/getUpdates?offset={st.get('tg_offset', 0)}&timeout=0",
                      tries=1)
    except Exception as e:  # noqa  (for example: a webhook is active)
        print(f"[UPDATES ERROR] {e}")
        return []
    out = []
    for u in j.get("result", []):
        st["tg_offset"] = u["update_id"] + 1
        m = u.get("message") or {}
        text = (m.get("text") or "").strip()
        if str((m.get("chat") or {}).get("id")) != chat or not text.startswith("/"):
            continue
        if len(out) >= 5:
            continue
        cmd = text.split()[0].lower().split("@")[0]
        if cmd in ("/start", "/help"):
            out.append("✅ وصل است.\n\n" + HELP_TEXT)
        elif cmd == "/status":
            out.append(status_reply(st, prices, now))
        elif cmd == "/stats":
            out.append(stats_reply(st))
        elif cmd == "/plan":
            try:
                out.append(plan_reply(st, prices))
            except Exception as e:  # noqa
                out.append(f"⚠️ ساخت گزارش ناموفق بود: {str(e)[:100]}")
        elif cmd == "/diagnostics":
            out.append(diagnostics_reply(st))
        else:
            out.append("دستور ناشناخته. /help را بفرست.")
    return out


# ---------------- main ----------------
def main():
    st, status = load_state()
    sync_telegram_commands(st)
    now = time.time()
    msgs, prices = [], {}
    if status == "restored":
        msgs.append("⚠️ state.json خراب بود و از نسخه‌ی پشتیبان بازیابی شد.")
    if st.get("engine") != "v5":
        st["engine"] = "v5"
        msgs.append("✅ بات نسخه‌ی ۵ فعال شد: روند روزانه‌ی سه‌گانه + فیلتر BTC.\n"
                    "تصمیم‌ها روزی یک‌بار (بعد از 00:00 UTC) گرفته می‌شوند. کیف پول قبلی ادامه دارد.\n"
                    "برای راهنما /help")

    due = st["signal_day"] != int(now // DAY) * DAY - DAY
    now_utc = datetime.now(timezone.utc)
    today = now_utc.strftime("%Y-%m-%d")
    report_due = now_utc.hour >= DAILY_HOUR_UTC and st["last_daily"] != today

    if due:
        run_signals(st, now, msgs, prices)
    for name in st["open"]:                 # live prices for reports and commands
        if name not in prices:
            try:
                prices[name] = fetch_candles(NAME2PAIR[name], 60)[-1]["c"]
                time.sleep(API_PAUSE)
            except Exception as e:  # noqa
                print(f"[ERROR] price {name}: {e}")
    if report_due and st["btc"]:
        st["last_daily"] = today
        msgs.append("📊 گزارش روزانه\n\nBTC: " + ("صعودی ✅" if st["btc"][0] else "غیرصعودی ❌ · نقد می‌مانیم")
                    + "\n\n" + status_reply(st, prices, now))

    half = today[:7] + ("-a" if now_utc.day < 15 else "-b")    # runs on the 1st and 15th
    if st.get("health_key") != half and now_utc.hour >= DAILY_HOUR_UTC:
        try:
            import backtest
            msgs.append(backtest.health_report(now))
            st["health_key"] = half
        except Exception as e:  # noqa  (retried on the next run)
            print(f"[HEALTH ERROR] {e}")

    msgs += poll_commands(st, prices, now)

    # save first, then send (undelivered messages stay queued)
    st["outbox"] = (st["outbox"] + msgs)[-OUTBOX_MAX:]
    save_state(st)
    ok = flush_outbox(st)
    save_state(st)
    if not ok:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
