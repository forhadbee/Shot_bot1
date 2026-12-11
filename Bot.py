import os
import re
import json
import time
import base64
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import requests

TOKEN = os.environ["BOT_TOKEN"]
CHAT_ID = str(os.environ["CHAT_ID"])
GEMINI_KEY = os.environ["GEMINI_API_KEY"]
MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")

BD = timezone(timedelta(hours=6))
API = f"https://api.telegram.org/bot{TOKEN}"
ALLOWED_EXPIRY = [1, 2, 3, 5, 10, 15]
LEAD_SEC = int(os.environ.get("ENTRY_LEAD_SEC", "120"))

stats = {"win": 0, "loss": 0}
last = {"pending": False}

PROMPT = """You are an expert technical analyst for short-term binary options charts.
The image is a trading chart screenshot (any timeframe, any pair, real or OTC).

Do all of the following by carefully looking at the image:
1. Identify the pair/asset name and the chart timeframe if visible.
2. Decide if the market is REAL or OTC. Quotex/other brokers label OTC pairs with "OTC" in the name. If no label, answer UNKNOWN.
3. Read the visible candles: direction, body/wick sizes, momentum, last 3-5 candles.
4. Trend (short and larger), structure (higher highs/lows etc.), support/resistance, ranges, breakouts.
5. Candlestick patterns (engulfing, pin bar, doji, hammer, star, inside bar...) and chart patterns.
6. Any visible indicators (RSI, MACD, Bollinger, EMA, Stochastic...) - only use what is actually visible, never invent values.
7. Volatility and whether the market is choppy/sideways.

IMPORTANT: the trade will NOT be taken right now. It will be entered at a FUTURE candle open, a few minutes after this screenshot. The last candle on the chart may still be forming. So judge the likely direction for that upcoming period, not just the current candle, and prefer NO_TRADE if the next move is unclear.

Then for each expiry (1, 2, 5, 10, 15 minutes) give the direction (UP, DOWN, or NONE) and a confidence 0-100.
Pick the expiry with the strongest evidence as best_expiry. Max expiry is 15.
Be conservative: if the chart is unclear, sideways, cut off, or evidence conflicts, signal NO_TRADE.
Confidence is your own estimate, not a guaranteed accuracy. Never exceed 85.
For OTC charts, mention that OTC prices are broker-generated and less reliable.

Reply with ONLY valid JSON, in this exact shape (text fields in Bengali except enum values):
{
 "pair": "string",
 "market_type": "REAL|OTC|UNKNOWN",
 "chart_timeframe": "string",
 "candles_seen": "number or approx",
 "trend": "string",
 "support_resistance": "string",
 "patterns": "string",
 "indicators": "string",
 "last_candles": "string",
 "expiry_analysis": {"1": {"direction": "UP|DOWN|NONE", "confidence": 0},
                     "2": {"direction": "UP|DOWN|NONE", "confidence": 0},
                     "5": {"direction": "UP|DOWN|NONE", "confidence": 0},
                     "10": {"direction": "UP|DOWN|NONE", "confidence": 0},
                     "15": {"direction": "UP|DOWN|NONE", "confidence": 0}},
 "best_expiry": 5,
 "signal": "UP|DOWN|NO_TRADE",
 "confidence": 0,
 "reasons": ["string"],
 "risks": ["string"]
}"""


def tg(method, **params):
    r = requests.post(f"{API}/{method}", data=params, timeout=70)
    return r.json()


def send(text):
    try:
        tg("sendMessage", chat_id=CHAT_ID, text=text)
    except Exception as e:
        print("send error:", e)


def download(file_id):
    info = tg("getFile", file_id=file_id)["result"]
    url = f"https://api.telegram.org/file/bot{TOKEN}/{info['file_path']}"
    r = requests.get(url, timeout=60)
    ext = info["file_path"].rsplit(".", 1)[-1].lower()
    mime = "image/png" if ext == "png" else "image/webp" if ext == "webp" else "image/jpeg"
    return r.content, mime


def ask_gemini(img, mime):
    body = {
        "contents": [{"parts": [
            {"text": PROMPT},
            {"inline_data": {"mime_type": mime, "data": base64.b64encode(img).decode()}},
        ]}],
        "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"},
    }
    r = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent",
        headers={"x-goog-api-key": GEMINI_KEY, "Content-Type": "application/json"},
        json=body,
        timeout=120,
    )
    if r.status_code != 200:
        raise RuntimeError(f"Gemini {r.status_code}: {r.text[:300]}")
    text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
    try:
        return json.loads(text)
    except Exception:
        m = re.search(r"\{.*\}", text, re.S)
        return json.loads(m.group(0))


def entry_time(now):
    t = now + timedelta(seconds=LEAD_SEC)
    base = t.replace(minute=t.minute - t.minute % 5, second=0, microsecond=0)
    if base < t:
        base += timedelta(minutes=5)
    return base


def fmt_list(x):
    if isinstance(x, list):
        return "\n".join(f"• {i}" for i in x)
    return str(x)


def handle_image(file_id):
    got = datetime.now(BD)
    send(f"🔍 ছবি পেয়েছি ({got:%I:%M:%S %p} BD)। পুরো চার্ট বিশ্লেষণ করছি, কিছুক্ষণ অপেক্ষা করুন...")
    img, mime = download(file_id)
    d = ask_gemini(img, mime)

    market = d.get("market_type", "UNKNOWN")
    market_txt = {"REAL": "রিয়েল মার্কেট", "OTC": "OTC মার্কেট ⚠️"}.get(market, "অজানা (OTC লেখা দেখা যায়নি)")
    signal = d.get("signal", "NO_TRADE")
    conf = d.get("confidence", 0)

    head = (
        f"📊 চার্ট বিশ্লেষণ\n\n"
        f"💱 পেয়ার: {d.get('pair', '?')}\n"
        f"🏷 মার্কেট: {market_txt}\n"
        f"⏱ চার্ট টাইমফ্রেম: {d.get('chart_timeframe', '?')}\n"
        f"🕯 দেখা ক্যান্ডেল: {d.get('candles_seen', '?')}\n\n"
        f"📈 ট্রেন্ড: {d.get('trend', '-')}\n"
        f"🧱 সাপোর্ট/রেজিস্ট্যান্স: {d.get('support_resistance', '-')}\n"
        f"🔷 প্যাটার্ন: {d.get('patterns', '-')}\n"
        f"📐 ইন্ডিকেটর: {d.get('indicators', '-')}\n"
        f"🕯 শেষ ক্যান্ডেল: {d.get('last_candles', '-')}\n\n"
    )

    ea = d.get("expiry_analysis", {})
    lines = []
    for k in ["1", "2", "5", "10", "15"]:
        v = ea.get(k)
        if v:
            lines.append(f"  {k} মিনিট: {v.get('direction', '-')} ({v.get('confidence', 0)}%)")
    head += "⏳ এক্সপায়ারি অনুযায়ী:\n" + "\n".join(lines) + "\n\n"

    if signal not in ("UP", "DOWN"):
        send(head + "🚫 সিগনাল: ট্রেড নয় (NO TRADE)\n\n"
             f"কারণ:\n{fmt_list(d.get('reasons', []))}\n\n"
             f"ঝুঁকি:\n{fmt_list(d.get('risks', []))}\n\n"
             "অপেক্ষা করুন, পরিষ্কার সেটআপে নতুন স্ক্রিনশট দিন।")
        return

    try:
        exp = int(d.get("best_expiry", 5))
    except Exception:
        exp = 5
    exp = min(ALLOWED_EXPIRY, key=lambda e: abs(e - exp))

    entry = entry_time(datetime.now(BD))
    exit_ = entry + timedelta(minutes=exp)
    arrow = "📈 UP (আপ)" if signal == "UP" else "📉 DOWN (ডাউন)"
    last.update({"pending": True, "pair": d.get("pair", "?"), "signal": signal})

    send(
        head
        + f"✅ সিগনাল: {arrow}\n"
        f"💱 পেয়ার: {d.get('pair', '?')}\n"
        f"⏳ এক্সপায়ারি: {exp} মিনিট\n"
        f"📥 ছবি পাঠানো: {got:%I:%M %p} (BD)\n"
        f"🕐 এন্ট্রি: {entry:%I:%M %p} (BD) ← এই ক্যান্ডেল শুরু হওয়ার মুহূর্তে ঢুকুন\n"
        f"🕐 এক্সিট: {exit_:%I:%M %p} (BD)\n"
        f"💪 কনফিডেন্স (এআই-এর অনুমান): {conf}%\n\n"
        f"কারণ:\n{fmt_list(d.get('reasons', []))}\n\n"
        f"ঝুঁকি:\n{fmt_list(d.get('risks', []))}\n\n"
        "⚠️ এন্ট্রি টাইম মিস হলে ট্রেড নেবেন না। এন্ট্রির আগে চার্ট আবার দেখে নিন, দাম বড় লাফ দিলে সিগনাল বাতিল ধরুন।\n"
        "ট্রেড শেষে /win বা /loss পাঠান, হিসাব রাখব।"
    )


def stats_text():
    w, l = stats["win"], stats["loss"]
    t = w + l
    rate = f"{w / t * 100:.1f}%" if t else "-"
    return f"📈 আপনার রেকর্ড: উইন {w} | লস {l}\n🎯 উইন রেট: {rate}"


def handle(update):
    msg = update.get("message") or {}
    if str(msg.get("chat", {}).get("id")) != CHAT_ID:
        return
    text = (msg.get("text") or "").strip().lower()

    if text.startswith("/start") or text.startswith("/help"):
        send("👋 চার্টের স্ক্রিনশট পাঠান (যেকোনো টাইমফ্রেম, রিয়েল বা OTC)। আমি বিশ্লেষণ করে আপ/ডাউন সিগনাল, এক্সপায়ারি ও এন্ট্রি-এক্সিট সময় (BD) দেব।\n\n"
             "কমান্ড: /win /loss /stats")
        return
    if text.startswith("/win") or text.startswith("/loss"):
        if text.startswith("/win"):
            stats["win"] += 1
        else:
            stats["loss"] += 1
        send("✅ নোট করলাম।\n" + stats_text())
        return
    if text.startswith("/stats"):
        send(stats_text())
        return

    file_id = None
    if msg.get("photo"):
        file_id = msg["photo"][-1]["file_id"]
    elif msg.get("document") and str(msg["document"].get("mime_type", "")).startswith("image/"):
        file_id = msg["document"]["file_id"]

    if file_id:
        try:
            handle_image(file_id)
        except Exception as e:
            print("analyze error:", e)
            send(f"⚠️ বিশ্লেষণ করা যায়নি: {str(e)[:200]}\nআবার চেষ্টা করুন।")
    elif text:
        send("চার্টের স্ক্রিনশট (ছবি) পাঠান।")


def poll():
    offset = None
    send("✅ স্ক্রিনশট অ্যানালিস্ট বট চালু। চার্টের ছবি পাঠান।")
    while True:
        try:
            params = {"timeout": 50}
            if offset:
                params["offset"] = offset
            r = tg("getUpdates", **params)
            for u in r.get("result", []):
                offset = u["update_id"] + 1
                try:
                    handle(u)
                except Exception as e:
                    print("handle error:", e)
        except Exception as e:
            print("poll error:", e)
            time.sleep(5)


class Ping(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    threading.Thread(target=poll, daemon=True).start()
    HTTPServer(("0.0.0.0", int(os.environ.get("PORT", "10000"))), Ping).serve_forever()
