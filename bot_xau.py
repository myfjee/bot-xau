import os
import json
import time
import requests
import numpy as np
import pandas as pd
import yfinance as yf
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from datetime import datetime
from zoneinfo import ZoneInfo

# ==========================================
# KONFIGURASI ENV (DARI GITHUB SECRETS)
# ==========================================
OANDA_API_KEY = os.getenv("OANDA_API_KEY", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
CHAT_ID = os.getenv("CHAT_ID", "").strip()

# Gunakan api-fxpractice.oanda.com untuk akun Demo/Practice gratis
OANDA_BASE_URL = "https://api-fxpractice.oanda.com"

WIB = ZoneInfo("Asia/Jakarta")
HISTORY_FILE = "history.json"
CHART_FILE = "chart_xau.png"

# Setting Manajemen Risiko (Sesuaikan modal & akun Cent/Standard)
MODAL_BALANCE = 10000.0   # Contoh: 10,000 USC ($100 akun Cent) atau $10,000 Standard
RISK_PERCENT = 1.5        # Risiko 1.5% per entry
IS_CENT_ACCOUNT = True    # True = tampilkan lot akun Cent (USC), False = Standard USD


# ==========================================
# 1. FETCH DATA SPOT XAU_USD (OANDA V20 API)
# ==========================================
def fetch_oanda_spot(granularity: str, count: int = 70) -> pd.DataFrame | None:
    url = f"{OANDA_BASE_URL}/v3/instruments/XAU_USD/candles"
    headers = {
        "Authorization": f"Bearer {OANDA_API_KEY}",
        "Content-Type": "application/json"
    }
    params = {
        "granularity": granularity,
        "count": count,
        "price": "M"  # Midpoint price (akurat untuk analisa SMC & Chart)
    }

    for attempt in range(2):
        try:
            resp = requests.get(url, headers=headers, params=params, timeout=20)
            if resp.status_code == 200:
                data = resp.json()
                candles = data.get("candles", [])
                if not candles:
                    print(f"[OANDA {granularity}] Data candles kosong.")
                    return None

                rows = []
                for c in candles:
                    mid = c.get("mid", {})
                    rows.append({
                        "datetime": c["time"],
                        "open": float(mid["o"]),
                        "high": float(mid["h"]),
                        "low": float(mid["l"]),
                        "close": float(mid["c"]),
                        "volume": int(c.get("volume", 0))
                    })

                df = pd.DataFrame(rows)
                df["datetime"] = pd.to_datetime(df["datetime"])
                df = df.sort_values("datetime").reset_index(drop=True)
                return df

            print(f"[OANDA {granularity}] HTTP {resp.status_code} (Attempt {attempt+1}): {resp.text[:200]}")
            time.sleep(2)
        except Exception as e:
            print(f"[OANDA {granularity}] Exception: {e}")
            time.sleep(2)

    return None


# ==========================================
# 2. FETCH DATA DXY (YAHOO FINANCE - ANTI CRASH)
# ==========================================
def fetch_dxy_info() -> tuple[float, float, str]:
    try:
        df = yf.download("DX-Y.NYB", period="5d", interval="1h", progress=False, auto_adjust=False)
        if df is None or df.empty:
            return 0.0, 0.0, "NETRAL (Data DXY N/A)"

        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)

        closes = df["Close"].dropna()
        curr = float(closes.iloc[-1])
        prev_4h = float(closes.iloc[-5]) if len(closes) >= 5 else float(closes.iloc[0])
        diff = round(curr - prev_4h, 2)

        if diff > 0.03:
            status = "MENGUAT (Tekanan Bearish XAU)"
        elif diff < -0.03:
            status = "MELEMAH (Dukungan Bullish XAU)"
        else:
            status = "SIDEWAYS (Netral)"

        return round(curr, 2), diff, status
    except Exception as e:
        print(f"[DXY Error] {e}")
        return 0.0, 0.0, "NETRAL"


# ==========================================
# 3. ANALISA TEKNIKAL SMC & POI PER TIMEFRAME
# ==========================================
def analyze_smc_tf(df: pd.DataFrame) -> dict:
    df = df.copy()
    df["ema20"] = df["close"].ewm(span=20, adjust=False).mean()
    df["ema50"] = df["close"].ewm(span=50, adjust=False).mean()

    last_close = float(df["close"].iloc[-1])
    ema20 = float(df["ema20"].iloc[-1])
    ema50 = float(df["ema50"].iloc[-1])

    bias = "BULLISH" if (last_close > ema20 and ema20 >= ema50) or last_close > ema50 else "BEARISH"

    # Deteksi Fair Value Gap (FVG) terbaru
    poi_low, poi_high = None, None
    for i in range(len(df) - 2, max(2, len(df) - 25), -1):
        c_prev_high = float(df["high"].iloc[i - 2])
        c_prev_low = float(df["low"].iloc[i - 2])
        c_next_low = float(df["low"].iloc[i])
        c_next_high = float(df["high"].iloc[i])

        if bias == "BULLISH" and c_next_low > c_prev_high:
            poi_low, poi_high = c_prev_high, c_next_low
            break
        elif bias == "BEARISH" and c_next_high < c_prev_low:
            poi_low, poi_high = c_next_high, c_prev_low
            break

    # Fallback ke Order Block / Swing Zone terdekat jika FVG belum terbentuk
    if poi_low is None or poi_high is None:
        recent = df.tail(12)
        if bias == "BULLISH":
            poi_low = float(recent["low"].min())
            poi_high = round(poi_low + (float(recent["high"].max()) - poi_low) * 0.35, 2)
        else:
            poi_high = float(recent["high"].max())
            poi_low = round(poi_high - (poi_high - float(recent["low"].min())) * 0.35, 2)

    return {
        "bias": bias,
        "poi_low": round(poi_low, 2),
        "poi_high": round(poi_high, 2),
        "high": round(float(df["high"].tail(20).max()), 2),
        "low": round(float(df["low"].tail(20).min()), 2),
        "close": round(last_close, 2)
    }


# ==========================================
# 4. HISTORY.JSON & TRACKING TP / BEP / SL
# ==========================================
def load_history(today_str: str) -> dict:
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("date") == today_str:
                return data
            prev_signals = data.get("signals", [])
            lessons = [
                f"{s['direction']} @ {s['entry']} -> {s['status']} ({s.get('pips', 0):+d} pips)"
                for s in prev_signals[-5:]
            ]
            return {
                "date": today_str,
                "signals": [],
                "daily_recap_sent": False,
                "past_lessons": lessons
            }
        except Exception as e:
            print(f"[History Load Error] {e}")

    return {"date": today_str, "signals": [], "daily_recap_sent": False, "past_lessons": []}


def save_history(data: dict):
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def send_telegram_text(text: str, reply_to_id: int | None = None) -> int | None:
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True
    }
    if reply_to_id:
        payload["reply_to_message_id"] = reply_to_id

    try:
        r = requests.post(url, json=payload, timeout=20).json()
        if r.get("ok"):
            return r["result"]["message_id"]
        print(f"[Telegram Error] {r}")
    except Exception as e:
        print(f"[Telegram Exception] {e}")
    return None


def send_telegram_photo(photo_path: str, caption: str) -> int | None:
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendPhoto"
    try:
        with open(photo_path, "rb") as img:
            files = {"photo": img}
            data = {"chat_id": CHAT_ID, "caption": caption, "parse_mode": "HTML"}
            r = requests.post(url, data=data, files=files, timeout=30).json()
        if r.get("ok"):
            return r["result"]["message_id"]
        print(f"[Telegram Photo Error] {r} -> Fallback ke text")
    except Exception as e:
        print(f"[Telegram Photo Exception] {e}")

    return send_telegram_text(caption)


def track_active_signals(history: dict, df_m15: pd.DataFrame):
    recent_high = float(df_m15["high"].tail(3).max())
    recent_low = float(df_m15["low"].tail(3).min())

    for sig in history.get("signals", []):
        status = sig.get("status")
        if status not in ["OPEN", "TP1_BEP"]:
            continue

        direction = sig["direction"]
        entry = float(sig["entry"])
        sl = float(sig["sl"])
        tp1 = float(sig["tp1"])
        tp2 = float(sig["tp2"])
        msg_id = sig.get("message_id")
        sig_num = sig.get("num", 1)

        if direction == "BUY":
            if status == "OPEN":
                if recent_high >= tp1:
                    pips = int(round((tp1 - entry) * 10))
                    sig["status"] = "TP1_BEP"
                    sig["pips"] = pips
                    send_telegram_text(
                        f"{sig_num}️⃣ <b>BUY @ {entry} ➡️ TP1 + BEP (+{pips} pips) ✅</b>\n"
                        f"🛡️ SL otomatis geser ke Entry ({entry}) amankan profit!",
                        reply_to_id=msg_id
                    )
                elif recent_low <= sl:
                    pips = -int(round(abs(entry - sl) * 10))
                    sig["status"] = "SL"
                    sig["pips"] = pips
                    send_telegram_text(
                        f"{sig_num}️⃣ <b>BUY @ {entry} ➡️ HIT SL ({pips} pips) ❌</b>",
                        reply_to_id=msg_id
                    )
            elif status == "TP1_BEP":
                if recent_high >= tp2:
                    pips = int(round((tp2 - entry) * 10))
                    sig["status"] = "TP2"
                    sig["pips"] = pips
                    send_telegram_text(
                        f"{sig_num}️⃣ <b>BUY @ {entry} ➡️ FULL TP2 (+{pips} pips) ✅✅</b>",
                        reply_to_id=msg_id
                    )
                elif recent_low <= entry:
                    sig["status"] = "BEP_CLOSED"
                    send_telegram_text(
                        f"{sig_num}️⃣ <b>BUY @ {entry} ➡️ CLOSED AT BEP (+{sig.get('pips', 0)} pips) 🛡️</b>",
                        reply_to_id=msg_id
                    )

        elif direction == "SELL":
            if status == "OPEN":
                if recent_low <= tp1:
                    pips = int(round((entry - tp1) * 10))
                    sig["status"] = "TP1_BEP"
                    sig["pips"] = pips
                    send_telegram_text(
                        f"{sig_num}️⃣ <b>SELL @ {entry} ➡️ TP1 + BEP (+{pips} pips) ✅</b>\n"
                        f"🛡️ SL otomatis geser ke Entry ({entry}) amankan profit!",
                        reply_to_id=msg_id
                    )
                elif recent_high >= sl:
                    pips = -int(round(abs(sl - entry) * 10))
                    sig["status"] = "SL"
                    sig["pips"] = pips
                    send_telegram_text(
                        f"{sig_num}️⃣ <b>SELL @ {entry} ➡️ HIT SL ({pips} pips) ❌</b>",
                        reply_to_id=msg_id
                    )
            elif status == "TP1_BEP":
                if recent_low <= tp2:
                    pips = int(round((entry - tp2) * 10))
                    sig["status"] = "TP2"
                    sig["pips"] = pips
                    send_telegram_text(
                        f"{sig_num}️⃣ <b>SELL @ {entry} ➡️ FULL TP2 (+{pips} pips) ✅✅</b>",
                        reply_to_id=msg_id
                    )
                elif recent_high >= entry:
                    sig["status"] = "BEP_CLOSED"
                    send_telegram_text(
                        f"{sig_num}️⃣ <b>SELL @ {entry} ➡️ CLOSED AT BEP (+{sig.get('pips', 0)} pips) 🛡️</b>",
                        reply_to_id=msg_id
                    )


def check_and_send_daily_recap(history: dict, now_wib: datetime) -> bool:
    if now_wib.hour == 23 and not history.get("daily_recap_sent", False):
        signals = history.get("signals", [])
        lines = []
        net_pips = 0

        for s in signals:
            p = int(s.get("pips", 0))
            net_pips += p
            st = s.get("status", "OPEN")
            icon = "✅" if p > 0 else ("❌" if p < 0 else "⏳")
            lines.append(f"{s['num']}️⃣ {s['direction']} @ {s['entry']} ➡️ {st} ({p:+d} pips) {icon}")

        recap_body = "\n".join(lines) if lines else "• Tidak ada eksekusi entry hari ini (Market Sideways/High Risk)."
        msg = (
            f"📊 <b>REKAP PERFORMA HARIAN ({history['date']})</b>\n\n"
            f"{recap_body}\n\n"
            f"🏆 <b>NET PROFIT HARI INI: {net_pips:+d} PIPS</b>\n"
            f"😴 Istirahat & jaga psikologi—radar lanjut memantau otomatis besok!"
        )
        send_telegram_text(msg)
        history["daily_recap_sent"] = True
        save_history(history)
        return True
    return False


# ==========================================
# 5. DEBAT 3 AGEN AI VIA GEMINI API
# ==========================================
def run_ai_smc_debate(spot_price: float, dxy_str: str, smc_map: dict, past_lessons: list) -> dict:
    prompt = f"""
Kamu adalah sistem 3 Agen AI Institutional Trader XAUUSD (Smart Money Concepts / ICT):
- Agen 1 (Struktur & Likuiditas): Menganalisa tren D1-M5, FVG, Order Block, dan potensi Liquidity Sweep.
- Agen 2 (Makro & Risiko): Menganalisa korelasi DXY dan volatilitas sesi market.
- Agen 3 (Eksekutor VIP): Mengambil keputusan final BUY, SELL, atau WAIT secara objektif dan disiplin.

DATA REAL-TIME SPOT XAU/USD (OANDA SPOT):
- Harga Spot Sekarang: {spot_price}
- DXY: {dxy_str}
- D1: {smc_map['D1']['bias']} | POI: [{smc_map['D1']['poi_low']}-{smc_map['D1']['poi_high']}]
- H4: {smc_map['H4']['bias']} | POI: [{smc_map['H4']['poi_low']}-{smc_map['H4']['poi_high']}]
- H1: {smc_map['H1']['bias']} | POI: [{smc_map['H1']['poi_low']}-{smc_map['H1']['poi_high']}]
- M15: {smc_map['M15']['bias']} | POI: [{smc_map['M15']['poi_low']}-{smc_map['M15']['poi_high']}]
- M5: {smc_map['M5']['bias']} | POI: [{smc_map['M5']['poi_low']}-{smc_map['M5']['poi_high']}]
- Evaluasi Sinyal Sebelumnya: {past_lessons}

ATURAN WAJIB:
1. Harga "entry" WAJIB berada di sekitar harga Spot saat ini ({spot_price}), maksimal selisih 3.0 poin dari {spot_price}!
2. Jika BUY: sl < entry < tp1 < tp2 (jarak SL ideal 3.5 - 6.0 poin, TP1 minimal 3.5 poin, TP2 minimal 7.5 poin).
3. Jika SELL: sl > entry > tp1 > tp2 (jarak SL ideal 3.5 - 6.0 poin, TP1 minimal 3.5 poin, TP2 minimal 7.5 poin).
4. Jika struktur saling bertabrakan atau belum ada konfirmasi sweep/retest valid, pilih "WAIT".

Balas HANYA dalam format JSON valid tanpa markdown tambahan:
{{
  "konfluensi_utama": "penjelasan singkat 1-2 kalimat bahasa Indonesia natural",
  "peringatan_risiko": "penjelasan singkat 1 kalimat risiko DXY/sweep",
  "keputusan": "BUY atau SELL atau WAIT",
  "entry": {spot_price},
  "sl": 0.0,
  "tp1": 0.0,
  "tp2": 0.0,
  "confidence": 80
}}
"""
    models = ["gemini-3-flash-preview", "gemini-2.5-flash"]
    for model in models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_API_KEY}"
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.25, "responseMimeType": "application/json"}
        }
        try:
            res = requests.post(url, json=payload, timeout=30)
            if res.status_code != 200:
                print(f"[Gemini {model}] HTTP {res.status_code}: {res.text[:200]}")
                continue

            raw_text = res.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
            raw_text = raw_text.replace("```json", "").replace("```", "").strip()
            parsed = json.loads(raw_text)

            # Hard Guardrail: pastikan entry tidak melenceng jauh dari harga Spot
            entry_val = float(parsed.get("entry", spot_price))
            if abs(entry_val - spot_price) > 4.0:
                parsed["entry"] = spot_price

            return parsed
        except Exception as e:
            print(f"[Gemini {model} Parse Error] {e}")

    return {
        "konfluensi_utama": "Struktur multi-timeframe sedang konsolidasi menunggu konfirmasi valid.",
        "peringatan_risiko": "Waspada liquidity sweep pada area high/low M15.",
        "keputusan": "WAIT",
        "entry": spot_price,
        "sl": 0.0,
        "tp1": 0.0,
        "tp2": 0.0,
        "confidence": 50
    }


# ==========================================
# 6. RENDER CHART VISUAL DARK-MODE
# ==========================================
def render_chart(df_h1: pd.DataFrame, smc_h1: dict, ai_res: dict, spot_price: float):
    df = df_h1.tail(45).reset_index(drop=True)
    plt.style.use("dark_background")
    fig, ax = plt.subplots(figsize=(10, 5.2), dpi=130)
    fig.patch.set_facecolor("#0d1117")
    ax.set_facecolor("#0d1117")

    for i, row in df.iterrows():
        color = "#00c896" if row["close"] >= row["open"] else "#ff4d4f"
        ax.plot([i, i], [row["low"], row["high"]], color=color, linewidth=1.1)
        lower = min(row["open"], row["close"])
        height = max(abs(row["close"] - row["open"]), 0.15)
        ax.bar(i, height, bottom=lower, width=0.6, color=color, edgecolor=color)

    # Zona POI H1
    ax.axhspan(smc_h1["poi_low"], smc_h1["poi_high"], color="#3b82f6", alpha=0.18, label=f"H1 POI [{smc_h1['poi_low']}-{smc_h1['poi_high']}]")

    # Garis Sinyal jika BUY / SELL
    decision = ai_res.get("keputusan", "WAIT")
    if decision in ["BUY", "SELL"]:
        ax.axhline(ai_res["entry"], color="#facc15", linestyle="--", linewidth=1.2, label=f"ENTRY: {ai_res['entry']}")
        ax.axhline(ai_res["sl"], color="#ef4444", linestyle="--", linewidth=1.2, label=f"SL: {ai_res['sl']}")
        ax.axhline(ai_res["tp1"], color="#22c55e", linestyle="--", linewidth=1.2, label=f"TP1 (BEP): {ai_res['tp1']}")
        ax.axhline(ai_res["tp2"], color="#10b981", linestyle=":", linewidth=1.2, label=f"TP2: {ai_res['tp2']}")

    ax.set_title(f"XAU/USD SPOT • OANDA (H1) • Live: {spot_price} • Signal: {decision}", fontsize=11, fontweight="bold", color="white", pad=10)
    ax.grid(True, linestyle=":", alpha=0.2)
    ax.legend(loc="upper left", fontsize=8, framealpha=0.4)
    plt.tight_layout()
    plt.savefig(CHART_FILE)
    plt.close(fig)


# ==========================================
# MAIN EXECUTION
# ==========================================
def main():
    now_wib = datetime.now(WIB)
    today_str = now_wib.strftime("%d %b %Y")
    time_str = now_wib.strftime("%d %b %Y %H:%M WIB")

    print(f"=== MEMULAI RADAR XAUUSD OANDA SPOT ({time_str}) ===")
    history = load_history(today_str)

    if history.get("daily_recap_sent") and now_wib.hour == 23:
        print("Rekap harian sudah dikirim. Bot istirahat sampai pergantian hari.")
        return

    # Tarik data Spot XAU_USD dari OANDA v20 (Cepat & tanpa rate limit ketat)
    timeframes = {
        "D1": "D",
        "H4": "H4",
        "H1": "H1",
        "M15": "M15",
        "M5": "M5"
    }
    dfs = {}
    smc_map = {}

    for tf_label, oanda_gran in timeframes.items():
        df_tf = fetch_oanda_spot(oanda_gran, count=70)
        if df_tf is None or df_tf.empty:
            print(f"[ABORT] Gagal menarik data Spot {tf_label} dari OANDA. Cek OANDA_API_KEY di Secrets.")
            return
        dfs[tf_label] = df_tf
        smc_map[tf_label] = analyze_smc_tf(df_tf)

    spot_price = smc_map["M5"]["close"]

    # Track sinyal aktif & cek rekap jam 23:30 WIB
    track_active_signals(history, dfs["M15"])
    if check_and_send_daily_recap(history, now_wib):
        return

    # Tarik DXY & Jalankan Debat AI
    dxy_val, dxy_diff, dxy_status = fetch_dxy_info()
    dxy_str = f"{dxy_val} ({dxy_diff:+.2f} 4H) -> {dxy_status}"

    ai_res = run_ai_smc_debate(spot_price, dxy_str, smc_map, history.get("past_lessons", []))
    decision = ai_res.get("keputusan", "WAIT").upper()

    # Kalkulasi Lot Otomatis
    lot_info = "-"
    if decision in ["BUY", "SELL"]:
        sl_dist = max(abs(float(ai_res["entry"]) - float(ai_res["sl"])), 2.0)
        risk_money = MODAL_BALANCE * (RISK_PERCENT / 100.0)
        raw_lot = round(risk_money / (sl_dist * 100.0), 2)
        raw_lot = max(raw_lot, 0.01)
        unit_label = "Lot (Akun Cent USC)" if IS_CENT_ACCOUNT else "Lot (Standard)"
        lot_info = f"{raw_lot:.2f} {unit_label} (Risk {RISK_PERCENT}%)"

    # Susun Pesan Telegram VIP
    msg_lines = [
        f"👑 <b>XAUUSD VIP INSTITUTIONAL SIGNAL</b>",
        f"🕒 {time_str} | 💰 <b>Spot: {spot_price}</b> <i>(OANDA)</i>",
        f"🌐 DXY: {dxy_str}\n",
        f"1️⃣ <b>PETA STRUKTUR & POI (D1 - M5):</b>",
        f"• D1: <b>{smc_map['D1']['bias']}</b> | 🎯 POI: [{smc_map['D1']['poi_low']}-{smc_map['D1']['poi_high']}]",
        f"• H4: <b>{smc_map['H4']['bias']}</b> | 🎯 POI: [{smc_map['H4']['poi_low']}-{smc_map['H4']['poi_high']}]",
        f"• H1: <b>{smc_map['H1']['bias']}</b> | 🎯 POI: [{smc_map['H1']['poi_low']}-{smc_map['H1']['poi_high']}]",
        f"• M15: <b>{smc_map['M15']['bias']}</b> | 🎯 POI: [{smc_map['M15']['poi_low']}-{smc_map['M15']['poi_high']}]",
        f"• M5: <b>{smc_map['M5']['bias']}</b> | 🎯 POI: [{smc_map['M5']['poi_low']}-{smc_map['M5']['poi_high']}]\n",
        f"2️⃣ <b>DEBAT INTERNAL AI:</b>",
        f"⚔️ <b>Konfluensi Utama:</b> {ai_res.get('konfluensi_utama')}",
        f"🛡️ <b>Peringatan Risiko:</b> {ai_res.get('peringatan_risiko')}\n",
        f"3️⃣ <b>KEPUTUSAN EKSEKUSI VIP:</b>",
        f"📌 Status Sinyal: <b>{decision}</b> (Confidence: {ai_res.get('confidence', 75)}%)"
    ]

    if decision in ["BUY", "SELL"]:
        msg_lines.extend([
            f"🎯 Entry: <b>{ai_res['entry']}</b>",
            f"🛑 Stop Loss: <b>{ai_res['sl']}</b>",
            f"✅ TP1 (BEP): <b>{ai_res['tp1']}</b>",
            f"🚀 TP2: <b>{ai_res['tp2']}</b>",
            f"⚖️ Rekomendasi Lot: <b>{lot_info}</b>"
        ])
    else:
        msg_lines.append("⏳ <i>Belum ada konfirmasi valid di area POI. Pantau terus update berikutnya.</i>")

    full_caption = "\n".join(msg_lines)

    # Render Chart & Kirim ke Telegram
    render_chart(dfs["H1"], smc_map["H1"], ai_res, spot_price)
    sent_msg_id = send_telegram_photo(CHART_FILE, full_caption)

    # Simpan Sinyal Baru ke history.json
    if decision in ["BUY", "SELL"] and sent_msg_id:
        is_duplicate = any(
            s["status"] in ["OPEN", "TP1_BEP"]
            and s["direction"] == decision
            and abs(float(s["entry"]) - float(ai_res["entry"])) < 3.0
            for s in history["signals"]
        )
        if not is_duplicate:
            next_num = len(history["signals"]) + 1
            history["signals"].append({
                "num": next_num,
                "time": time_str,
                "direction": decision,
                "entry": float(ai_res["entry"]),
                "sl": float(ai_res["sl"]),
                "tp1": float(ai_res["tp1"]),
                "tp2": float(ai_res["tp2"]),
                "status": "OPEN",
                "pips": 0,
                "message_id": sent_msg_id
            })

    save_history(history)
    print("=== SELESAI ===")


if __name__ == "__main__":
    main()
