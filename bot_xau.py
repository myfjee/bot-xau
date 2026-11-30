import os
import re
import json
import time
import base64
import requests
import pandas as pd
import yfinance as yf
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

try:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.patches as patches
    import mplfinance as mpf
    CHART_ENABLED = True
except ImportError:
    CHART_ENABLED = False

TWELVE_DATA_KEY = (os.getenv("TWELVE_DATA_API_KEY") or os.getenv("TWELVEDATA_API_KEY") or "").strip()
GEMINI_API_KEY = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
TELEGRAM_TOKEN = (os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN") or "").strip()
TELEGRAM_CHAT_ID = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()

HISTORY_FILE = "history.json"
CHART_FILE = "xau_chart.png"

TIMEFRAMES = [
    {"label": "D1", "td_interval": "1day", "yf_interval": "1d", "yf_period": "60d", "limit": 30},
    {"label": "H4", "td_interval": "4h", "yf_interval": "4h", "yf_period": "30d", "limit": 35},
    {"label": "H1", "td_interval": "1h", "yf_interval": "1h", "yf_period": "10d", "limit": 45},
    {"label": "M15", "td_interval": "15min", "yf_interval": "15m", "yf_period": "5d", "limit": 45},
    {"label": "M5", "td_interval": "5min", "yf_interval": "5m", "yf_period": "2d", "limit": 45},
]

GEMINI_MODELS = [
    "gemini-3.8-flash",
    "gemini-3.8-flash-lite",
    "gemini-3.5-flash",
]


def fetch_twelvedata(interval: str, limit: int) -> pd.DataFrame | None:
    if not TWELVE_DATA_KEY:
        return None
    url = "https://api.twelvedata.com/time_series"
    params = {
        "symbol": "XAU/USD",
        "interval": interval,
        "outputsize": limit,
        "apikey": TWELVE_DATA_KEY,
    }
    try:
        res = requests.get(url, params=params, timeout=15).json()
        if "values" not in res:
            return None
        df = pd.DataFrame(res["values"])
        df = df.iloc[::-1].reset_index(drop=True)
        for col in ["open", "high", "low", "close"]:
            df[col] = df[col].astype(float)
        df.rename(
            columns={
                "datetime": "time",
                "open": "Open",
                "high": "High",
                "low": "Low",
                "close": "Close",
            },
            inplace=True,
        )
        return df[["time", "Open", "High", "Low", "Close"]]
    except Exception:
        return None


def fetch_yfinance(yf_interval: str, yf_period: str, limit: int) -> pd.DataFrame | None:
    try:
        raw_interval = "1h" if yf_interval == "4h" else yf_interval
        df = yf.download("GC=F", period=yf_period, interval=raw_interval, progress=False)
        if df is None or df.empty:
            return None
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)

        if yf_interval == "4h":
            df = (
                df.resample("4h")
                .agg({"Open": "first", "High": "max", "Low": "min", "Close": "last"})
                .dropna()
            )

        df = df.tail(limit).reset_index()
        time_col = df.columns[0]
        df["time"] = df[time_col].astype(str)
        return df[["time", "Open", "High", "Low", "Close"]]
    except Exception:
        return None


def get_dxy_context() -> str:
    try:
        dxy = yf.download("DX-Y.NYB", period="5d", interval="1h", progress=False)
        if dxy is None or dxy.empty:
            return "DXY: Data tidak tersedia"
        if isinstance(dxy.columns, pd.MultiIndex):
            dxy.columns = dxy.columns.get_level_values(0)
        last_close = float(dxy["Close"].iloc[-1])
        prev_close = float(dxy["Close"].iloc[-5]) if len(dxy) >= 5 else float(dxy["Close"].iloc[0])
        diff = last_close - prev_close
        trend = "MENGUAT (Tekanan Bearish ke XAU)" if diff > 0.05 else ("MELEMAH (Dorongan Bullish ke XAU)" if diff < -0.05 else "SIDEWAYS")
        return f"DXY Saat Ini: {last_close:.2f} ({diff:+.2f} dalam 4H) -> {trend}"
    except Exception:
        return "DXY: Data tidak tersedia"


def get_session_context(dt_wib: datetime) -> str:
    hour = dt_wib.hour
    if 7 <= hour < 14:
        return "Sesi Asia (Likuiditas rendah, rawan range & akumulasi)"
    elif 14 <= hour < 19:
        return "Sesi London (Ekspansi awal & potensi Judas Swing / Liquidity Sweep)"
    elif 19 <= hour <= 23:
        return "Sesi New York & Rilis Berita AS (Volatilitas tertinggi, waspadai fakeout & news spike)"
    else:
        return "Sesi Late NY / Rollover (Spread melebar, hindari entry agresif)"


def detect_fvg_zones(df: pd.DataFrame) -> list[dict]:
    zones = []
    if df is None or len(df) < 5:
        return zones
    for i in range(2, len(df)):
        c0_high = float(df["High"].iloc[i - 2])
        c0_low = float(df["Low"].iloc[i - 2])
        c2_high = float(df["High"].iloc[i])
        c2_low = float(df["Low"].iloc[i])

        # Bullish FVG
        if c2_low > c0_high:
            zones.append({"type": "Bullish FVG", "start": i - 1, "low": c0_high, "high": c2_low})
        # Bearish FVG
        elif c2_high < c0_low:
            zones.append({"type": "Bearish FVG", "start": i - 1, "low": c2_high, "high": c0_low})
    return zones[-3:]


def generate_smc_chart(dfs: dict[str, pd.DataFrame], wib_now: str, current_price: float) -> str | None:
    if not CHART_ENABLED:
        return None
    if "H1" not in dfs or "M15" not in dfs:
        return None

    try:
        fig, axes = plt.subplots(1, 2, figsize=(15, 6.5), facecolor="#0d1117")
        fig.suptitle(
            f"XAUUSD SMC INSTITUTIONAL RADAR | {wib_now} WIB | Spot: {current_price}",
            color="white",
            fontsize=13,
            fontweight="bold",
            y=0.97,
        )

        mc = mpf.make_marketcolors(
            up="#26a69a",
            down="#ef5350",
            edge="inherit",
            wick="inherit",
            volume="in",
        )
        s = mpf.make_mpf_style(
            marketcolors=mc,
            facecolor="#161b22",
            edgecolor="#30363d",
            figcolor="#0d1117",
            gridcolor="#21262d",
            gridstyle="--",
            rc={"axes.labelcolor": "white", "xtick.color": "#8b949e", "ytick.color": "#8b949e"},
        )

        for idx, tf_label in enumerate(["H1", "M15"]):
            ax = axes[idx]
            df_plot = dfs[tf_label].tail(35).copy().reset_index(drop=True)
            df_plot.index = pd.date_range("2026-01-01", periods=len(df_plot), freq="15min")

            mpf.plot(df_plot, type="candle", ax=ax, style=s, show_nontrading=False)
            ax.set_title(f"Timeframe {tf_label} (FVG & Liquidity Pools)", color="#58a6ff", fontsize=11, pad=8)

            # Gambar garis Swing High & Swing Low Liquidity
            liq_high = float(df_plot["High"].max())
            liq_low = float(df_plot["Low"].min())
            ax.axhline(liq_high, color="#f85149", linestyle="--", linewidth=1, alpha=0.85)
            ax.text(0.5, liq_high, f" BSL {liq_high:.2f}", color="#f85149", fontsize=8, va="bottom")

            ax.axhline(liq_low, color="#3fb950", linestyle="--", linewidth=1, alpha=0.85)
            ax.text(0.5, liq_low, f" SSL {liq_low:.2f}", color="#3fb950", fontsize=8, va="top")

            # Gambar kotak FVG terakhir
            fvgs = detect_fvg_zones(df_plot)
            for z in fvgs:
                color = "#2ea043" if "Bullish" in z["type"] else "#da3633"
                width = len(df_plot) - z["start"]
                rect = patches.Rectangle(
                    (z["start"], z["low"]),
                    width,
                    z["high"] - z["low"],
                    linewidth=0.8,
                    edgecolor=color,
                    facecolor=color,
                    alpha=0.25,
                )
                ax.add_patch(rect)
                ax.text(
                    z["start"] + 0.3,
                    (z["low"] + z["high"]) / 2,
                    f"{z['type']} ({z['low']:.1f}-{z['high']:.1f})",
                    color="white",
                    fontsize=7,
                    va="center",
                )

        plt.tight_layout(rect=[0, 0, 1, 0.93])
        plt.savefig(CHART_FILE, dpi=150, facecolor="#0d1117")
        plt.close(fig)
        return CHART_FILE
    except Exception as e:
        print(f"Gagal render chart: {e}")
        return None


# ================= SELF-LEARNING MEMORY =================
def load_history() -> list[dict]:
    if not os.path.exists(HISTORY_FILE):
        return []
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception:
        return []


def save_history(history: list[dict]):
    try:
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(history[-30:], f, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"Gagal simpan history: {e}")


def evaluate_past_signals(history: list[dict], df_m5: pd.DataFrame | None) -> tuple[list[dict], str]:
    if not history:
        return history, "Belum ada riwayat sinyal tersimpan (siklus awal)."

    if df_m5 is not None and not df_m5.empty:
        recent_high = float(df_m5.tail(12)["High"].max())
        recent_low = float(df_m5.tail(12)["Low"].min())

        for item in history:
            if item.get("status") != "OPEN":
                continue
            direction = item.get("direction")
            sl = item.get("sl")
            tp = item.get("tp")
            if not (direction and sl and tp):
                continue

            if direction == "BUY":
                if recent_low <= sl:
                    item["status"] = "LOSS"
                    item["result_note"] = f"Kena SL {sl} (Low menyentuh {recent_low:.2f})"
                elif recent_high >= tp:
                    item["status"] = "WIN"
                    item["result_note"] = f"Kena TP {tp} (High menyentuh {recent_high:.2f})"
            elif direction == "SELL":
                if recent_high >= sl:
                    item["status"] = "LOSS"
                    item["result_note"] = f"Kena SL {sl} (High menyentuh {recent_high:.2f})"
                elif recent_low <= tp:
                    item["status"] = "WIN"
                    item["result_note"] = f"Kena TP {tp} (Low menyentuh {recent_low:.2f})"

    closed = [h for h in history if h.get("status") in ("WIN", "LOSS")]
    wins = sum(1 for h in closed if h.get("status") == "WIN")
    losses = sum(1 for h in closed if h.get("status") == "LOSS")
    win_rate = f"{(wins / len(closed) * 100):.0f}%" if closed else "N/A"

    recent_lessons = []
    for h in history[-5:]:
        recent_lessons.append(
            f"- [{h.get('time')}] {h.get('direction')} @ {h.get('entry')} | SL:{h.get('sl')} TP:{h.get('tp')} -> {h.get('status')} ({h.get('result_note', 'Masih berjalan')}) | Alasan: {h.get('reason', '-')}"
        )

    summary = (
        f"Statistik Evaluasi Mandiri: {wins} WIN / {losses} LOSS (Win Rate: {win_rate})\n"
        + "\n".join(recent_lessons)
    )
    return history, summary


def record_new_signal(history: list[dict], report_text: str, wib_now: str):
    sig_match = re.search(r"Status Sinyal:\s*(BUY|SELL|WAIT)", report_text, re.IGNORECASE)
    if not sig_match:
        return
    direction = sig_match.group(1).upper()
    if direction == "WAIT":
        return

    entry_match = re.search(r"Area Entry:\s*([0-9]+(?:\.[0-9]+)?)", report_text)
    sl_match = re.search(r"Stop Loss.*?:\s*([0-9]+(?:\.[0-9]+)?)", report_text)
    tp_match = re.search(r"Take Profit.*?:\s*([0-9]+(?:\.[0-9]+)?)", report_text)
    reason_match = re.search(r"Keputusan Risk Manager:\s*(.+)", report_text)

    if not (entry_match and sl_match and tp_match):
        return

    entry_val = float(entry_match.group(1))
    sl_val = float(sl_match.group(1))
    tp_val = float(tp_match.group(1))

    # Hindari duplikasi sinyal yang sama persis
    for h in history[-3:]:
        if h.get("status") == "OPEN" and h.get("direction") == direction and abs(h.get("entry", 0) - entry_val) < 2.0:
            return

    history.append(
        {
            "time": wib_now,
            "direction": direction,
            "entry": entry_val,
            "sl": sl_val,
            "tp": tp_val,
            "status": "OPEN",
            "reason": reason_match.group(1).strip()[:140] if reason_match else "Multi-TF Confluence",
        }
    )


def get_market_data():
    market_summary = []
    dfs = {}
    current_price = None
    data_source = "Twelve Data (Spot)"

    for tf in TIMEFRAMES:
        df = fetch_twelvedata(tf["td_interval"], tf["limit"])
        if df is None or df.empty:
            df = fetch_yfinance(tf["yf_interval"], tf["yf_period"], tf["limit"])
            if df is not None and not df.empty:
                data_source = "Yahoo Finance (Backup)"

        if df is None or df.empty:
            market_summary.append(f"=== TIMEFRAME {tf['label']} ===\nData tidak tersedia.\n")
            continue

        dfs[tf["label"]] = df
        if tf["label"] == "M5":
            current_price = round(float(df["Close"].iloc[-1]), 2)

        swing_high = round(float(df["High"].max()), 2)
        swing_low = round(float(df["Low"].min()), 2)
        fvgs = detect_fvg_zones(df)
        fvg_str = ", ".join([f"{z['type']} [{z['low']:.2f}-{z['high']:.2f}]" for z in fvgs]) or "Tidak ada FVG baru"

        recent_bars = df.tail(15)
        lines = [
            f"{row['time']} | O:{row['Open']:.2f} H:{row['High']:.2f} L:{row['Low']:.2f} C:{row['Close']:.2f}"
            for _, row in recent_bars.iterrows()
        ]

        block = (
            f"=== TIMEFRAME {tf['label']} ===\n"
            f"Range High: {swing_high} | Range Low: {swing_low} | Last Close: {df['Close'].iloc[-1]:.2f}\n"
            f"FVG Terdeteksi Otomatis: {fvg_str}\n"
            + "\n".join(lines)
            + "\n"
        )
        market_summary.append(block)
        time.sleep(1.1)

    if current_price is None:
        current_price = 0.0

    return "\n".join(market_summary), dfs, current_price, data_source


def discover_flash_models() -> list[str]:
    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models?key={GEMINI_API_KEY}"
        res = requests.get(url, timeout=15).json()
        models = []
        for m in res.get("models", []):
            name = m.get("name", "").replace("models/", "")
            methods = m.get("supportedGenerationMethods", [])
            if "generateContent" in methods and "flash" in name.lower():
                models.append(name)
        return sorted(models, reverse=True)
    except Exception:
        return []


def analyze_with_gemini(
    market_text: str,
    current_price: float,
    wib_now: str,
    dxy_info: str,
    session_info: str,
    memory_summary: str,
    chart_path: str | None,
) -> str:
    if not GEMINI_API_KEY:
        return "Error: GEMINI_API_KEY belum terpasang di GitHub Secrets."

    prompt = f"""
Kamu adalah sistem AI Trading Institusional XAUUSD yang terdiri dari 3 Agen Spesialis yang saling berdebat sebelum mengeluarkan keputusan final.
Waktu: {wib_now} WIB | Harga Spot: {current_price}
Kondisi Makro: {dxy_info}
Sesi Market: {session_info}

MEMORI EVALUASI DIRI (Belajar dari sinyal sebelumnya agar tidak mengulangi kesalahan):
{memory_summary}

DATA OHLC & FVG 5 TIMEFRAME (D1, H4, H1, M15, M5):
{market_text}

INSTRUKSI DEBAT 3 AGEN & VISION:
1. Periksa gambar chart visual H1 & M15 yang dilampirkan (jika ada) untuk memvalidasi posisi candlestick terhadap kotak FVG dan garis BSL/SSL.
2. AGEN 1 (SMC Multi-TF Analyst): Petakan arah market & POI penting (OB/FVG/Liquidity) di D1, H4, H1, M15, dan M5.
3. AGEN 2 (Contrarian & Trap Hunter): Kritik analisa Agen 1! Cari potensi liquidity sweep/inducement, pertentangan DXY, atau risiko sesi news yang bisa membuat sinyal kena SL.
4. AGEN 3 (Chief Risk Manager): Timbang argumen Agen 1 vs Agen 2 serta evaluasi memori masa lalu. Hanya keluarkan BUY/SELL jika arah HTF (D1/H4) selaras dengan konfirmasi LTF (M15/M5) dan minimal Risk:Reward 1:2. Jika masih rawan jebakan, wajib putuskan WAIT.

Gunakan format output persis seperti kerangka berikut (tanpa tabel markdown, backtick, atau tag HTML):

🏛️ XAUUSD INSTITUTIONAL AI (VISION + MULTI-AGENT)
🕒 {wib_now} WIB | 💰 Spot: {current_price}
🌐 {dxy_info}

1️⃣ PETA STRUKTUR & POI (AGEN 1 - SMC):
• D1: [BULLISH/BEARISH/SIDEWAYS] | 🎯 POI: [Area harga]
• H4: [BULLISH/BEARISH/SIDEWAYS] | 🎯 POI: [Area harga]
• H1: [BULLISH/BEARISH/SIDEWAYS] | 🎯 POI: [Area harga]
• M15: [BULLISH/BEARISH/SIDEWAYS] | 🎯 POI: [Area harga]
• M5: [BULLISH/BEARISH/SIDEWAYS] | 🎯 POI: [Area harga]

2️⃣ DEBAT INTERNAL AI:
⚔️ Argumen Eksekusi (Agen 1): [1-2 kalimat konfluensi terkuat dari chart & data]
🛡️ Peringatan Jebakan (Agen 2): [1-2 kalimat risiko fakeout/liquidity sweep/DXY]

3️⃣ KEPUTUSAN RISK MANAGER (AGEN 3):
📌 Status Sinyal: [BUY / SELL / WAIT]
🎯 Area Entry: [Angka harga spesifik]
🛑 Stop Loss (SL): [Angka harga spesifik]
✅ Take Profit (TP): [Angka TP1 / TP2]
🧠 Keputusan Risk Manager: [Alasan final + pelajaran dari memori evaluasi]
"""

    parts = [{"text": prompt}]
    if chart_path and os.path.exists(chart_path):
        try:
            with open(chart_path, "rb") as img_f:
                b64_img = base64.b64encode(img_f.read()).decode("utf-8")
            parts.append({"inline_data": {"mime_type": "image/png", "data": b64_img}})
        except Exception as e:
            print(f"Gagal lampirkan gambar ke Gemini: {e}")

    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": {"temperature": 0.2},
    }

    last_error = "Unknown error"
    tried = set()

    def try_models(model_list: list[str]) -> str | None:
        nonlocal last_error
        for model in model_list:
            if model in tried:
                continue
            tried.add(model)
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_API_KEY}"
            for _ in range(2):
                try:
                    resp = requests.post(url, json=payload, timeout=55)
                    res = resp.json()
                    if "candidates" in res and res["candidates"]:
                        res_parts = res["candidates"][0].get("content", {}).get("parts", [])
                        if res_parts and "text" in res_parts[0]:
                            return res_parts[0]["text"].strip()
                    err_info = res.get("error", {})
                    last_error = f"[{model}] {err_info.get('code', resp.status_code)}: {err_info.get('message', str(res)[:200])}"
                except Exception as e:
                    last_error = f"[{model}] {e}"
                time.sleep(2)
        return None

    result = try_models(GEMINI_MODELS)
    if result:
        return result

    discovered = discover_flash_models()
    if discovered:
        result = try_models(discovered)
        if result:
            return result

    return f"Gagal memproses analisa Gemini: {last_error}"


def send_telegram_report(message: str, chart_path: str | None, caption: str):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("Error: TELEGRAM_TOKEN atau TELEGRAM_CHAT_ID kosong.")
        return

    if chart_path and os.path.exists(chart_path):
        photo_url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendPhoto"
        try:
            with open(chart_path, "rb") as photo_file:
                requests.post(
                    photo_url,
                    data={"chat_id": TELEGRAM_CHAT_ID, "caption": caption[:1000]},
                    files={"photo": photo_file},
                    timeout=25,
                )
        except Exception as e:
            print(f"Gagal kirim foto chart ke Telegram: {e}")

    msg_url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    for i in range(0, len(message), 4000):
        chunk = message[i : i + 4000]
        try:
            requests.post(msg_url, json={"chat_id": TELEGRAM_CHAT_ID, "text": chunk}, timeout=15)
        except Exception as e:
            print(f"Gagal kirim teks Telegram: {e}")


if __name__ == "__main__":
    now_dt = datetime.now(ZoneInfo("Asia/Jakarta"))
    wib_time = now_dt.strftime("%d %b %Y %H:%M")

    market_data_text, dfs_map, spot_price, source_used = get_market_data()
    dxy_status = get_dxy_context()
    session_status = get_session_context(now_dt)

    # 1. Evaluasi memori sinyal masa lalu
    trade_history = load_history()
    trade_history, mem_summary = evaluate_past_signals(trade_history, dfs_map.get("M5"))

    # 2. Render chart visual H1 & M15 dengan kotak FVG + BSL/SSL
    rendered_chart = generate_smc_chart(dfs_map, wib_time, spot_price)

    # 3. Jalankan debat 3 Agen AI + Vision
    analysis_report = analyze_with_gemini(
        market_data_text,
        spot_price,
        wib_time,
        dxy_status,
        session_status,
        mem_summary,
        rendered_chart,
    )

    # 4. Catat sinyal baru jika status BUY/SELL & simpan ke history.json
    record_new_signal(trade_history, analysis_report, wib_time)
    save_history(trade_history)

    final_message = f"{analysis_report}\n\n🧠 {mem_summary.splitlines()[0]}\n📡 Sumber: {source_used}"
    chart_caption = f"📊 Chart SMC H1 & M15 | {wib_time} WIB | Spot: {spot_price}\n{dxy_status}"

    print(final_message)
    send_telegram_report(final_message, rendered_chart, chart_caption)
