"""
Fraktal trend chizig'i + ichki fan chizig'i -> Telegram signal boti (v2).
Bot bitim ochmaydi: signal yuboradi, natijani kuzatadi, jurnal yuritadi.

BUY tuzilmasi (SELL — teskarisi):
  LINE : 2 ta pasayuvchi maksimum A > B; narx oraliq minimumni yopilish bilan yangilasa
         -> asosiy chiziq tasdiqlandi.
  ENTRY: B dan ichki maksimumlar orqali fan chizig'i; sham undan yuqorida yopilsa -> kirish.
         Stop = B dan beri eng past nuqta, TP1 = asosiy chiziq (50% yopiladi, stop breakeven).
  MAIN : sham asosiy chiziqdan yuqorida yopilsa -> qolgan qism yopiladi.

Natijani kuzatish (har ENTRY uchun):
  STOP  -> -1R | TP1 -> +0.5*RR (qolgan 50% breakeven stop bilan) |
  breakeven -> faqat TP1 foydasi | asosiy chiziq proboyi -> qolgan qism shu narxda yopiladi.
  Bir shamda ham stop, ham TP1 tegsa — konservativ: stop deb hisoblanadi.

Rejimlar (MODE yoki --mode):
  (bo'sh) oddiy tekshiruv | test | backtest | report | loop

Muhit o'zgaruvchilari:
  TELEGRAM_TOKEN, TELEGRAM_CHAT_ID
  WATCH="XAUUSD:1h,4h;BTCUSDT:1h,4h;SOLUSDT:1h,4h"   (instrument:taymfreymlar, 5m/15m/1h/4h)
  EVENT_LOOKBACK  (ixtiyoriy: hamma taymfreym uchun shuncha sham, odatda o'zi tanlanadi)
  BT_CANDLES=3000 (backtest uchun nechta sham)
"""
import csv
import datetime as dt
import json
import math
import os
import sys
import time
import urllib.parse
import urllib.request

TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
WATCH_RAW = os.environ.get("WATCH", "XAUUSD:1h,4h;BTCUSDT:1h,4h;SOLUSDT:1h,4h")
MODE = os.environ.get("MODE", "").strip().lower()
STATE_FILE = os.environ.get("STATE_FILE", "state.json")
JOURNAL_FILE = os.environ.get("JOURNAL_FILE", "journal.csv")
BT_CANDLES = int(os.environ.get("BT_CANDLES", "3000") or 3000)

BASE = "https://data-api.binance.vision/api/v3/klines"
# XAUUSD -> PAXGUSDT (oltin bilan ta'minlangan token, narxi XAUUSD ga juda yaqin)
ALIAS = {"XAUUSD": "PAXGUSDT", "BTCUSD": "BTCUSDT", "SOLUSD": "SOLUSDT"}
NAMES = {"PAXGUSDT": "XAUUSD", "BTCUSDT": "BTCUSD", "SOLUSDT": "SOLUSD"}
TF_MS = {"5m": 300_000, "15m": 900_000, "1h": 3_600_000, "4h": 14_400_000}
TF_NAME = {"5m": "M5", "15m": "M15", "1h": "H1", "4h": "H4"}
# Voqea necha shamgacha "yangi" hisoblanadi (eski signal bo'yicha kirib qolmaslik uchun)
LOOKBACK_TF = {"5m": 3, "15m": 2, "1h": 2, "4h": 1}

PIVOT_N = 3          # swing nuqta: chap/o'ngda 3 tadan sham
MIN_GAP = 5          # A va B orasida kamida shuncha sham
MAX_SPAN = 150       # A va B orasi eng ko'pi bilan shuncha sham
MIN_RR = 1.0         # TP1 kamida 1R bo'lmasa kirish signali yuborilmaydi
MAX_RISK_PCT = 6.0   # stop masofasi narxning 6% idan katta bo'lsa yuborilmaydi
MAX_HOLD = 150       # bitim shuncha shamdan ko'p ochiq tursa, yopiq deb hisoblanadi

PRICE_KEYS = ("a_price", "b_price", "ext", "line", "fan", "entry", "stop", "tp1",
              "close", "line_y", "slope")


# ----------------------------------------------------------------------------- ma'lumot
def parse_watch(s):
    out = []
    for part in s.split(";"):
        part = part.strip()
        if not part or ":" not in part:
            continue
        sym, tfs = part.split(":", 1)
        sym = ALIAS.get(sym.strip().upper(), sym.strip().upper())
        for tf in tfs.split(","):
            tf = tf.strip().lower()
            if tf in TF_MS and (sym, tf) not in out:
                out.append((sym, tf))
    return out


def get_klines(symbol, tf, limit=500, end_ms=None):
    url = f"{BASE}?symbol={symbol}&interval={tf}&limit={limit}"
    if end_ms:
        url += f"&endTime={end_ms}"
    with urllib.request.urlopen(url, timeout=25) as r:
        data = json.load(r)
    now = int(time.time() * 1000)
    return [{"t": k[0], "o": float(k[1]), "h": float(k[2]), "l": float(k[3]), "c": float(k[4])}
            for k in data if k[6] < now]  # faqat yopilgan shamlar


def get_klines_long(symbol, tf, total):
    out, end = [], None
    for _ in range(math.ceil(total / 1000)):
        part = get_klines(symbol, tf, 1000, end)
        if not part:
            break
        out = part + out
        end = part[0]["t"] - 1
    return out[-total:]


def get_candles(sym, tf, cache):
    if (sym, tf) not in cache:
        cache[(sym, tf)] = get_klines(sym, tf)
    return cache[(sym, tf)]


# ----------------------------------------------------------------------------- tuzilma
def pivots(c, n=PIVOT_N):
    hi, lo = [], []
    for i in range(n, len(c) - n):
        if (all(c[i]["h"] > c[j]["h"] for j in range(i - n, i)) and
                all(c[i]["h"] >= c[j]["h"] for j in range(i + 1, i + n + 1))):
            hi.append(i)
        if (all(c[i]["l"] < c[j]["l"] for j in range(i - n, i)) and
                all(c[i]["l"] <= c[j]["l"] for j in range(i + 1, i + n + 1))):
            lo.append(i)
    return hi, lo


def analyze_buy(c, n, lookback):
    last = len(c) - 1
    lo_bound = last - lookback + 1
    hi, _ = pivots(c, n)
    events = []
    for b in hi[-4:]:
        a = None
        for cand in reversed([h for h in hi if h < b]):
            if b - cand > MAX_SPAN:
                break
            if c[cand]["h"] > c[b]["h"] and b - cand >= MIN_GAP:
                a = cand
                break
        if a is None:
            continue
        ya, yb = c[a]["h"], c[b]["h"]
        slope = (yb - ya) / (b - a)

        def line(i, ya=ya, a=a, slope=slope):
            return ya + slope * (i - a)

        if any(c[i]["c"] > line(i) for i in range(a + 1, b + 1)):
            continue
        ext = min(c[i]["l"] for i in range(a + 1, b))
        m = next((i for i in range(b + 1, last + 1) if c[i]["c"] < ext), None)
        if m is None:
            continue
        first_break = next((i for i in range(b + 1, last + 1) if c[i]["c"] > line(i)), None)
        if first_break is not None and first_break <= m:
            continue
        sid = f"{c[a]['t']}-{c[b]['t']}"
        conf_line = max(m, b + n)

        # 1) LINE
        if conf_line >= lo_bound and (first_break is None or first_break > conf_line):
            events.append({"stage": "LINE", "conf": conf_line, "sid": sid,
                           "a_price": ya, "b_price": yb, "ext": ext, "line": line(conf_line)})

        # 2) ENTRY
        best = None
        for ci in [i for i in hi if i > b and c[i]["h"] < yb]:
            fs = (c[ci]["h"] - yb) / (ci - b)
            k = next((i for i in range(ci + 1, last + 1)
                      if c[i]["c"] > yb + fs * (i - b)), None)
            if k is None:
                continue
            conf = max(k, ci + n, m + 1)
            if conf > last:
                continue
            fan = yb + fs * (conf - b)
            if c[conf]["c"] <= fan:
                continue
            if first_break is not None and conf >= first_break:
                continue
            entry = c[conf]["c"]
            tp1 = line(conf)
            stop = min(c[i]["l"] for i in range(b, conf + 1))
            if not (stop < entry < tp1):
                continue
            if not (stop < c[last]["c"] < line(last)):
                continue  # narx allaqachon stopdan o'tgan yoki TP1 ga yetib bo'lgan
            risk_pct = (entry - stop) / abs(entry) * 100
            rr = (tp1 - entry) / (entry - stop)
            if risk_pct > MAX_RISK_PCT or rr < MIN_RR:
                continue
            cand_ev = {"stage": "ENTRY", "conf": conf, "sid": sid, "fan": fan, "entry": entry,
                       "stop": stop, "tp1": tp1, "risk_pct": risk_pct, "rr": rr,
                       "line_t": c[a]["t"], "line_y": ya, "slope": slope}
            if best is None or conf < best["conf"]:
                best = cand_ev
        if best and best["conf"] >= lo_bound:
            events.append(best)

        # 3) MAIN
        if first_break is not None and first_break > m and first_break >= lo_bound:
            events.append({"stage": "MAIN", "conf": first_break, "sid": sid,
                           "line": line(first_break), "close": c[first_break]["c"]})
    return events


def flip_candles(c):
    return [{"t": x["t"], "o": -x["o"], "h": -x["l"], "l": -x["h"], "c": -x["c"]} for x in c]


def analyze(c, n=PIVOT_N, lookback=2):
    out = []
    for ev in analyze_buy(c, n, lookback):
        ev["direction"] = "BUY"
        out.append(ev)
    for ev in analyze_buy(flip_candles(c), n, lookback):
        for k in PRICE_KEYS:
            if k in ev:
                ev[k] = -ev[k]
        ev["direction"] = "SELL"
        out.append(ev)
    return out


# ----------------------------------------------------------------------------- bitim kuzatuvi
def new_trade(ev, sym, tf, c):
    entry, stop, tp1 = ev["entry"], ev["stop"], ev["tp1"]
    risk = abs(entry - stop)
    t0 = c[ev["conf"]]["t"]
    return {"id": f"{sym}|{tf}|{ev['direction']}|{ev['sid']}", "sym": sym, "tf": tf,
            "dir": ev["direction"], "entry": entry, "stop": stop, "tp1": tp1, "risk": risk,
            "rr1": abs(tp1 - entry) / risk, "line_t": ev["line_t"], "line_y": ev["line_y"],
            "slope_ms": ev["slope"] / TF_MS[tf], "opened_t": t0, "last_t": t0,
            "status": "open", "realized": 0.0}


def line_at(tr, t):
    return tr["line_y"] + tr["slope_ms"] * (t - tr["line_t"])


def close_trade(tr, k, r, result):
    tr["status"] = "closed"
    tr["R"] = round(r, 3)
    tr["result"] = result
    tr["closed_t"] = k["t"]


def step_trade(tr, k):
    """Bitta yangi yopilgan sham. Voqealar: 'TP1', 'CLOSED'."""
    d = 1 if tr["dir"] == "BUY" else -1
    tr["last_t"] = k["t"]
    if tr["status"] == "open":
        if (d == 1 and k["l"] <= tr["stop"]) or (d == -1 and k["h"] >= tr["stop"]):
            close_trade(tr, k, -1.0, "STOP")
            return ["CLOSED"]
        if (d == 1 and k["h"] >= tr["tp1"]) or (d == -1 and k["l"] <= tr["tp1"]):
            tr["status"] = "tp1"
            tr["realized"] = 0.5 * tr["rr1"]
            return ["TP1"]
        rest = 1.0
    else:
        if (d == 1 and k["l"] <= tr["entry"]) or (d == -1 and k["h"] >= tr["entry"]):
            close_trade(tr, k, tr["realized"], "TP1+BE")
            return ["CLOSED"]
        ln = line_at(tr, k["t"])
        if (d == 1 and k["c"] > ln) or (d == -1 and k["c"] < ln):
            run_r = d * (k["c"] - tr["entry"]) / tr["risk"]
            close_trade(tr, k, tr["realized"] + 0.5 * run_r, "TP1+RUNNER")
            return ["CLOSED"]
        rest = 0.5
    if (k["t"] - tr["opened_t"]) / TF_MS[tr["tf"]] > MAX_HOLD:
        run_r = d * (k["c"] - tr["entry"]) / tr["risk"]
        close_trade(tr, k, tr["realized"] + rest * run_r, "EXPIRED")
        return ["CLOSED"]
    return []


def simulate(tr, candles):
    for k in candles:
        if k["t"] <= tr["last_t"]:
            continue
        step_trade(tr, k)
        if tr["status"] == "closed":
            break
    return tr


# ----------------------------------------------------------------------------- statistika
def stats(rs):
    n = len(rs)
    if not n:
        return None
    w = [x for x in rs if x > 0.05]
    l = [x for x in rs if x < -0.05]
    gl = -sum(l)
    eq = peak = mdd = 0.0
    for x in rs:
        eq += x
        peak = max(peak, eq)
        mdd = max(mdd, peak - eq)
    return {"n": n, "w": len(w), "l": len(l), "f": n - len(w) - len(l),
            "wr": len(w) / n * 100, "total": sum(rs), "avg": sum(rs) / n,
            "pf": (sum(w) / gl) if gl > 0 else None, "mdd": mdd}


def fmt_stats(st):
    if not st:
        return "bitimlar yo'q"
    pf = f"{st['pf']:.2f}" if st["pf"] is not None else "—"
    return (f"{st['n']} ta bitim: {st['w']} foyda / {st['l']} zarar / {st['f']} nol\n"
            f"Yutuq foizi: {st['wr']:.0f}%  |  Jami: {st['total']:+.2f}R  |  O'rtacha: {st['avg']:+.2f}R\n"
            f"Profit factor: {pf}  |  Eng katta pasayish: {st['mdd']:.2f}R")


def read_journal():
    try:
        with open(JOURNAL_FILE, newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))
    except FileNotFoundError:
        return []


def ts(ms):
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).strftime("%Y-%m-%d %H:%M")


def append_journal(tr):
    new = not os.path.exists(JOURNAL_FILE)
    with open(JOURNAL_FILE, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["opened_utc", "closed_utc", "symbol", "tf", "direction", "entry",
                        "stop", "tp1", "result", "R"])
        w.writerow([ts(tr["opened_t"]), ts(tr["closed_t"]), NAMES.get(tr["sym"], tr["sym"]),
                    TF_NAME[tr["tf"]], tr["dir"], f"{tr['entry']:.5f}", f"{tr['stop']:.5f}",
                    f"{tr['tp1']:.5f}", tr["result"], tr["R"]])


def build_report(open_count):
    rows = read_journal()
    now = dt.datetime.now(dt.timezone.utc)
    week = []
    for r in rows:
        try:
            t = dt.datetime.strptime(r["closed_utc"], "%Y-%m-%d %H:%M").replace(tzinfo=dt.timezone.utc)
        except Exception:
            continue
        if (now - t).days < 7:
            week.append(float(r["R"]))
    groups = {}
    for r in rows:
        groups.setdefault(f"{r['symbol']} {r['tf']}", []).append(float(r["R"]))
    msg = ["📊 Hisobot", "", "Oxirgi 7 kun:", fmt_stats(stats(week)), "",
           "Barcha vaqt:", fmt_stats(stats([float(r['R']) for r in rows]))]
    if groups:
        msg += ["", "Instrument / taymfreym bo'yicha:"]
        for g, rs in sorted(groups.items()):
            st = stats(rs)
            msg.append(f"• {g}: {st['n']} ta, {st['total']:+.2f}R, yutuq {st['wr']:.0f}%")
    msg += ["", f"Hozir ochiq bitimlar: {open_count}"]
    return "\n".join(msg)


# ----------------------------------------------------------------------------- xabarlar
def fmt(x):
    return f"{x:,.2f}" if abs(x) >= 1 else f"{x:.5f}"


def build_message(ev, name, tf):
    d = ev["direction"]
    icon = "🟢" if d == "BUY" else "🔴"
    head = f"{icon} {name} {TF_NAME[tf]} — {d}"
    if ev["stage"] == "LINE":
        if d == "BUY":
            body = (f"Trend chizig'i SHAKLLANDI\n\n"
                    f"2 ta pasayuvchi maksimum: {fmt(ev['a_price'])} → {fmt(ev['b_price'])}\n"
                    f"Narx oraliq minimum {fmt(ev['ext'])} ni yopilish bilan yangiladi — chiziq tasdiqlandi.")
        else:
            body = (f"Trend chizig'i SHAKLLANDI\n\n"
                    f"2 ta ko'tariluvchi minimum: {fmt(ev['a_price'])} → {fmt(ev['b_price'])}\n"
                    f"Narx oraliq maksimum {fmt(ev['ext'])} ni yopilish bilan yangiladi — chiziq tasdiqlandi.")
        return (f"{head}\n{body}\n\nAsosiy chiziq hozir: {fmt(ev['line'])}\n"
                f"Endi ichki (fan) chiziq proboyini kutamiz.")
    if ev["stage"] == "ENTRY":
        return (f"{head}\nICHKI (fan) chiziq proboy bo'ldi — kirish signali\n\n"
                f"Kirish: {fmt(ev['entry'])}\n"
                f"Stop: {fmt(ev['stop'])} ({ev['risk_pct']:.2f}%)\n"
                f"TP1 = asosiy chiziq: {fmt(ev['tp1'])} (~{ev['rr']:.1f}R) — shu yerda 50% yoping\n\n"
                f"Natija kuzatiladi va jurnalga yoziladi. Grafikda tekshirib kiring.")
    return (f"{head}\nASOSIY chiziq proboy bo'ldi\n\n"
            f"Yopilish: {fmt(ev['close'])}, chiziq: {fmt(ev['line'])}\n"
            f"Ochiq bitimingiz bo'lsa, qolgan qismni yopish payti.")


def result_message(tr, e):
    name = NAMES.get(tr["sym"], tr["sym"])
    head = f"{name} {TF_NAME[tr['tf']]} {tr['dir']}"
    if e == "TP1":
        return (f"✅ {head}: TP1 urildi ({fmt(tr['tp1'])}).\n"
                f"50% yoping, stopni kirish narxiga ({fmt(tr['entry'])}) o'tkazing.\n"
                f"Yopilgan qism: {tr['realized']:+.2f}R")
    res, r = tr["result"], tr["R"]
    if res == "STOP":
        return f"❌ {head}: stop urildi ({fmt(tr['stop'])}).\nNatija: {r:+.2f}R"
    if res == "TP1+BE":
        return f"🟡 {head}: qolgan qism kirish narxida yopildi.\nJami: {r:+.2f}R"
    if res == "TP1+RUNNER":
        return f"🏁 {head}: asosiy chiziq proboy bo'ldi, qolgan qism yopildi.\nJami: {r:+.2f}R"
    return f"⌛ {head}: bitim muddati tugadi, yopiq deb hisoblandi.\nJami: {r:+.2f}R"


def send(text):
    """True qaytaradi, agar xabar yetkazilgan bo'lsa."""
    if not TOKEN or not CHAT_ID:
        print("TELEGRAM_TOKEN / TELEGRAM_CHAT_ID berilmagan. Xabar:\n" + text + "\n")
        return True
    try:
        url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
        data = urllib.parse.urlencode({"chat_id": CHAT_ID, "text": text}).encode()
        urllib.request.urlopen(url, data, timeout=20)
        return True
    except Exception as e:
        print(f"Telegram xato: {e}")
        return False


# ----------------------------------------------------------------------------- holat
def load_state():
    try:
        with open(STATE_FILE) as f:
            s = json.load(f)
    except Exception:
        s = {}
    s.setdefault("sent", [])
    s.setdefault("trades", [])
    s.setdefault("last_report", "")
    return s


def save_state(state):
    state["sent"] = state["sent"][-1500:]
    with open(STATE_FILE, "w") as f:
        json.dump(state, f)


def lookback_for(tf):
    env = os.environ.get("EVENT_LOOKBACK", "").strip()
    return int(env) if env.isdigit() else LOOKBACK_TF[tf]


def process(sym, tf, c, state):
    name = NAMES.get(sym, sym)
    for ev in analyze(c, PIVOT_N, lookback_for(tf)):
        key = f"{sym}|{tf}|{ev['direction']}|{ev['sid']}|{ev['stage']}"
        if key in state["sent"]:
            continue
        if not send(build_message(ev, name, tf)):
            continue  # yetkazilmadi — keyingi safar qayta uriniladi
        state["sent"].append(key)
        if ev["stage"] == "ENTRY":
            state["trades"].append(new_trade(ev, sym, tf, c))
        print(f"{sym} {tf}: {ev['direction']} {ev['stage']}")


def update_open_trades(state, cache):
    for tr in state["trades"]:
        if tr["status"] == "closed":
            continue
        try:
            c = get_candles(tr["sym"], tr["tf"], cache)
        except Exception as e:
            print(f"{tr['sym']} {tr['tf']}: xato {e}")
            continue
        for k in c:
            if k["t"] <= tr["last_t"]:
                continue
            for e in step_trade(tr, k):
                send(result_message(tr, e))
            if tr["status"] == "closed":
                break
    done = [t for t in state["trades"] if t["status"] == "closed"]
    for t in done:
        append_journal(t)
    state["trades"] = [t for t in state["trades"] if t["status"] != "closed"]


def maybe_weekly_report(state):
    now = dt.datetime.now(dt.timezone.utc)
    week = now.strftime("%G-W%V")
    if now.weekday() == 0 and now.hour >= 2 and state.get("last_report") != week:
        if send(build_report(len(state["trades"]))):
            state["last_report"] = week


def run_cycle(watch, state):
    cache = {}
    errors = 0
    for sym, tf in watch:
        try:
            process(sym, tf, get_candles(sym, tf, cache), state)
        except Exception as e:
            errors += 1
            print(f"{sym} {tf}: xato {e}")
    update_open_trades(state, cache)
    maybe_weekly_report(state)
    return errors


def run_once():
    watch = parse_watch(WATCH_RAW)
    state = load_state()
    errors = run_cycle(watch, state)
    save_state(state)
    if watch and errors == len(watch):
        sys.exit(1)


def run_loop():
    watch = parse_watch(WATCH_RAW)
    state = load_state()
    while True:
        run_cycle(watch, state)
        save_state(state)
        time.sleep(60)


# ----------------------------------------------------------------------------- backtest
def backtest():
    watch = parse_watch(WATCH_RAW)
    lines = ["🧪 Backtest (tarixiy ma'lumotda strategiya qanday ishlagan bo'lardi)", ""]
    all_r = []
    for sym, tf in watch:
        name = f"{NAMES.get(sym, sym)} {TF_NAME[tf]}"
        try:
            c = get_klines_long(sym, tf, BT_CANDLES)
        except Exception as e:
            lines.append(f"• {name}: ma'lumot olinmadi ({e})")
            continue
        seen, rs = set(), []
        for i in range(120, len(c)):
            win = c[max(0, i - 350): i + 1]
            for ev in analyze(win, PIVOT_N, 1):
                if ev["stage"] != "ENTRY":
                    continue
                key = f"{ev['direction']}|{ev['sid']}"
                if key in seen:
                    continue
                seen.add(key)
                tr = simulate(new_trade(ev, sym, tf, win), c[i + 1:])
                if tr["status"] == "closed":
                    rs.append(tr["R"])
        days = len(c) * TF_MS[tf] / 86_400_000
        st = stats(rs)
        if st:
            lines.append(f"• {name} (~{days:.0f} kun): {st['n']} ta, {st['total']:+.2f}R, "
                         f"yutuq {st['wr']:.0f}%, PF "
                         f"{('%.2f' % st['pf']) if st['pf'] is not None else '—'}")
        else:
            lines.append(f"• {name} (~{days:.0f} kun): signal bo'lmadi")
        all_r += rs
    lines += ["", "Jami:", fmt_stats(stats(all_r)), "",
              "Eslatma: bu tarixiy hisob, kelajakni kafolatlamaydi. Komissiya va slippage hisobga olinmagan."]
    send("\n".join(lines))


def main():
    mode = MODE
    for a in sys.argv[1:]:
        if a.startswith("--"):
            mode = a[2:].lower()
    if mode == "test":
        send("✅ Bot ishlayapti. Chiziq shakllanganda shu yerga xabar keladi.")
    elif mode == "backtest":
        backtest()
    elif mode == "report":
        send(build_report(len(load_state()["trades"])))
    elif mode == "loop":
        run_loop()
    else:
        run_once()


if __name__ == "__main__":
    main()
