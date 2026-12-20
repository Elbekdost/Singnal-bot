"""
Fraktal trend chizig'i + ichki fan chizig'i -> Telegram signal boti (faqat xabar yuboradi).

BUY tuzilmasi (SELL — aynan teskarisi, kod narxni ko'zguga aylantirib tekshiradi):
  1) LINE : ikkita pasayuvchi maksimum A > B (pivot nuqtalar). Narx A-B orasidagi
            minimumni yopilish bilan yangilasa -> asosiy chiziq TASDIQLANDI.
  2) ENTRY: B dan keyin hosil bo'lgan ichki pasayuvchi maksimumlar orqali B dan fan
            chiziqlari o'tkaziladi. Sham ichki chiziqdan yuqorida yopilsa -> kirish.
            Stop = B dan beri eng past nuqta, TP1 = asosiy chiziq (qisman yopish).
  3) MAIN : sham asosiy chiziqdan yuqorida yopilsa -> qolganini ushlab turish.

Ishlatish:
  python bot.py            bir marta tekshiradi (GitHub Actions uchun)
  python bot.py --loop     doimiy ishlaydi (server uchun, M5/M15 uchun shu kerak)
  python bot.py --test     Telegramga sinov xabari

Sozlamalar (muhit o'zgaruvchilari):
  TELEGRAM_TOKEN, TELEGRAM_CHAT_ID
  WATCH="XAUUSD:1h,4h;BTCUSDT:15m,1h,4h;SOLUSDT:1h"   (instrument:taymfreymlar)
  EVENT_LOOKBACK=2   (oxirgi nechta yopilgan shamdagi voqea hisobga olinadi)
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request

TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
WATCH_RAW = os.environ.get("WATCH", "XAUUSD:1h,4h;BTCUSDT:1h,4h;SOLUSDT:1h,4h")
LOOKBACK = int(os.environ.get("EVENT_LOOKBACK", "2"))
STATE_FILE = os.environ.get("STATE_FILE", "state.json")

BASE = "https://data-api.binance.vision/api/v3/klines"
# XAUUSD -> PAXGUSDT (oltin bilan ta'minlangan token, narxi XAUUSD ga juda yaqin)
ALIAS = {"XAUUSD": "PAXGUSDT", "BTCUSD": "BTCUSDT", "SOLUSD": "SOLUSDT"}
NAMES = {"PAXGUSDT": "XAUUSD", "BTCUSDT": "BTCUSD", "SOLUSDT": "SOLUSD"}
TF_MS = {"5m": 300_000, "15m": 900_000, "1h": 3_600_000, "4h": 14_400_000}
TF_NAME = {"5m": "M5", "15m": "M15", "1h": "H1", "4h": "H4"}

PIVOT_N = 3        # swing nuqta: chap/o'ngda 3 tadan sham
MIN_GAP = 5        # A va B orasida kamida shuncha sham
MAX_SPAN = 150     # A va B orasi eng ko'pi bilan shuncha sham
MIN_RR = 1.0       # TP1 (asosiy chiziq) kamida 1R bo'lmasa kirish signali yuborilmaydi
MAX_RISK_PCT = 6.0 # stop masofasi narxning 6% idan katta bo'lsa yuborilmaydi

PRICE_KEYS = ("a_price", "b_price", "ext", "line", "fan", "entry", "stop", "tp1", "close")


def parse_watch(s):
    out = []
    for part in s.split(";"):
        part = part.strip()
        if not part or ":" not in part:
            continue
        sym, tfs = part.split(":", 1)
        sym = sym.strip().upper()
        sym = ALIAS.get(sym, sym)
        for tf in tfs.split(","):
            tf = tf.strip().lower()
            if tf in TF_MS:
                out.append((sym, tf))
    return out


def get_klines(symbol, tf, limit=500):
    url = f"{BASE}?symbol={symbol}&interval={tf}&limit={limit}"
    with urllib.request.urlopen(url, timeout=20) as r:
        data = json.load(r)
    now = int(time.time() * 1000)
    return [{"t": k[0], "o": float(k[1]), "h": float(k[2]), "l": float(k[3]), "c": float(k[4])}
            for k in data if k[6] < now]  # faqat yopilgan shamlar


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


def analyze_buy(c, n=PIVOT_N, lookback=LOOKBACK):
    """Pasayuvchi asosiy chiziq (BUY tuzilmasi) bo'yicha voqealar ro'yxati."""
    last = len(c) - 1
    lo_bound = last - lookback + 1
    hi, _ = pivots(c, n)
    events = []
    for b in hi[-4:]:
        # A: B dan oldingi eng yaqin, B dan baland pivot maksimum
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

        # A-B orasida yopilish chiziqdan yuqorida bo'lmasligi kerak
        if any(c[i]["c"] > line(i) for i in range(a + 1, b + 1)):
            continue
        ext = min(c[i]["l"] for i in range(a + 1, b))  # A-B orasidagi minimum
        # minimum yangilandi: B dan keyin yopilish shu minimumdan pastda
        m = next((i for i in range(b + 1, last + 1) if c[i]["c"] < ext), None)
        if m is None:
            continue
        first_break = next((i for i in range(b + 1, last + 1) if c[i]["c"] > line(i)), None)
        if first_break is not None and first_break <= m:
            continue  # asosiy chiziq minimum yangilanishidan oldin yorilgan — tuzilma yaroqsiz
        sid = f"{c[a]['t']}-{c[b]['t']}"
        conf_line = max(m, b + n)

        # 1) LINE
        if conf_line >= lo_bound and (first_break is None or first_break > conf_line):
            events.append({"stage": "LINE", "conf": conf_line, "sid": sid,
                           "a_price": ya, "b_price": yb, "ext": ext, "line": line(conf_line)})

        # 2) ENTRY: B dan chiqadigan ichki fan chiziqlari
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
            risk_pct = (entry - stop) / abs(entry) * 100
            rr = (tp1 - entry) / (entry - stop)
            if risk_pct > MAX_RISK_PCT or rr < MIN_RR:
                continue
            cand_ev = {"stage": "ENTRY", "conf": conf, "sid": sid, "fan": fan, "entry": entry,
                       "stop": stop, "tp1": tp1, "risk_pct": risk_pct, "rr": rr}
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


def analyze(c, n=PIVOT_N, lookback=LOOKBACK):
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
                f"TP1 = asosiy chiziq: {fmt(ev['tp1'])} (~{ev['rr']:.1f}R) — shu yerda qisman yoping\n\n"
                f"Eslatma: chiziq qiya, TP1 narxi har shamda o'zgaradi. Grafikda tekshirib kiring.")
    return (f"{head}\nASOSIY chiziq proboy bo'ldi\n\n"
            f"Yopilish: {fmt(ev['close'])}, chiziq: {fmt(ev['line'])}\n"
            f"Qolgan qismni ushlab turing, stopni breakeven ga o'tkazing.")


def send(text):
    if not TOKEN or not CHAT_ID:
        print("TELEGRAM_TOKEN / TELEGRAM_CHAT_ID berilmagan. Xabar:\n" + text + "\n")
        return
    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    data = urllib.parse.urlencode({"chat_id": CHAT_ID, "text": text}).encode()
    urllib.request.urlopen(url, data, timeout=20)


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {"sent": []}


def save_state(state):
    state["sent"] = state["sent"][-1000:]
    with open(STATE_FILE, "w") as f:
        json.dump(state, f)


def process(sym, tf, c, state):
    name = NAMES.get(sym, sym)
    for ev in analyze(c):
        key = f"{sym}|{tf}|{ev['direction']}|{ev['sid']}|{ev['stage']}"
        if key in state["sent"]:
            continue
        send(build_message(ev, name, tf))
        state["sent"].append(key)
        print(f"{sym} {tf}: {ev['direction']} {ev['stage']}")


def run_once():
    watch = parse_watch(WATCH_RAW)
    state = load_state()
    errors = 0
    for sym, tf in watch:
        try:
            process(sym, tf, get_klines(sym, tf), state)
        except Exception as e:
            errors += 1
            print(f"{sym} {tf}: xato {e}")
    save_state(state)
    if watch and errors == len(watch):
        sys.exit(1)


def run_loop():
    watch = parse_watch(WATCH_RAW)
    state = load_state()
    nxt = {}
    while True:
        now = time.time() * 1000
        for sym, tf in watch:
            if nxt.get((sym, tf), 0) > now:
                continue
            try:
                c = get_klines(sym, tf)
                process(sym, tf, c, state)
                nxt[(sym, tf)] = c[-1]["t"] + 2 * TF_MS[tf] + 3000  # keyingi sham yopilishi
            except Exception as e:
                print(f"{sym} {tf}: xato {e}")
                nxt[(sym, tf)] = now + 60_000
        save_state(state)
        time.sleep(20)


if __name__ == "__main__":
    if "--test" in sys.argv:
        send("✅ Bot ishlayapti. Chiziq shakllanganda shu yerga xabar keladi.")
    elif "--loop" in sys.argv:
        run_loop()
    else:
        run_once()
