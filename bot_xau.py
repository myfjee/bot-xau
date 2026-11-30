import os
import time
import requests
import pandas as pd
import yfinance as yf
from datetime import datetime
from zoneinfo import ZoneInfo

TWELVE_DATA_KEY = (os.getenv("TWELVE_DATA_API_KEY") or os.getenv("TWELVEDATA_API_KEY") or "").strip()
GEMINI_API_KEY = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
TELEGRAM_TOKEN = (os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN") or "").strip()
TELEGRAM_CHAT_ID = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()

TIMEFRAMES = [
    {"label": "D1", "td_interval": "1day", "yf_interval": "1d", "yf_period": "60d", "limit": 30},
    {"label": "H4", "td_interval": "4h", "yf_interval": "4h", "yf_period": "30d", "limit": 35},
    {"label": "H1", "td_interval": "1h", "yf_interval": "1h", "yf_period": "10d", "limit": 35},
    {"label": "M15", "td_interval": "15min", "yf_interval": "15m", "yf_period": "5d", "limit": 35},
    {"label": "M5", "td_interval": "5min", "yf_interval": "5m", "yf_period": "2d", "limit": 35},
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


def get_market_data():
    market_summary = []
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

        if tf["label"] == "M5":
            current_price = round(float(df["Close"].iloc[-1]), 2)

        swing_high = round(float(df["High"].max()), 2)
        swing_low = round(float(df["Low"].min()), 2)

        recent_bars = df.tail(18)
        lines = []
        for _, row in recent_bars.iterrows():
            lines.append(
                f"{row['time']} | O:{row['Open']:.2f} H:{row['High']:.2f} L:{row['Low']:.2f} C:{row['Close']:.2f}"
            )

        block = (
            f"=== TIMEFRAME {tf['label']} ===\n"
            f"Range High: {swing_high} | Range Low: {swing_low} | Last Close: {df['Close'].iloc[-1]:.2f}\n"
            + "\n".join(lines)
            + "\n"
        )
        market_summary.append(block)
        time.sleep(1.2)

    if current_price is None:
        current_price = 0.0

    return "\n".join(market_summary), current_price, data_source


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


def analyze_with_gemini(market_text: str, current_price: float, wib_now: str) -> str:
    if not GEMINI_API_KEY:
        return "Error: GEMINI_API_KEY belum terpasang di GitHub Secrets."

    prompt = f"""
Kamu adalah analis institusional Smart Money Concepts (SMC) khusus XAUUSD (Gold).
Waktu analisa: {wib_now} WIB | Harga Spot saat ini: {current_price}

Berikut data candlestick OHLC terbaru untuk 5 timeframe (D1, H4, H1, M15, M5):
{market_text}

TUGAS WAJIB:
Analisa struktur market dan tentukan ARAH MARKET serta POI PENTING (Order Block, Fair Value Gap / Imbalance, atau Liquidity Pool) secara spesifik dengan angka harga presisi untuk SETIAP timeframe (D1, H4, H1, M15, dan M5).

Gunakan format output persis seperti kerangka di bawah ini (jangan pakai tabel, backtick, atau tag HTML, cukup teks rapi dan emoji agar terbaca jelas di Telegram):

📊 XAUUSD SMC MULTI-TF (D1 - M5)
🕒 {wib_now} WIB | 💰 Harga: {current_price}

1️⃣ ANALISA PER TIMEFRAME:
• D1: [BULLISH / BEARISH / SIDEWAYS] - [Alasan struktur singkat: BOS/CHoCH/HH-HL/LH-LL]
  🎯 POI D1: [Supply/Demand/OB/FVG + rentang harga presisi]

• H4: [BULLISH / BEARISH / SIDEWAYS] - [Alasan struktur singkat]
  🎯 POI H4: [Supply/Demand/OB/FVG + rentang harga presisi]

• H1: [BULLISH / BEARISH / SIDEWAYS] - [Alasan struktur singkat]
  🎯 POI H1: [Supply/Demand/OB/FVG + rentang harga presisi]

• M15: [BULLISH / BEARISH / SIDEWAYS] - [Alasan struktur singkat]
  🎯 POI M15: [Supply/Demand/OB/FVG + rentang harga presisi]

• M5: [BULLISH / BEARISH / SIDEWAYS] - [Alasan struktur singkat]
  🎯 POI M5: [Supply/Demand/OB/FVG + rentang harga presisi]

2️⃣ KESIMPULAN & RENCANA EKSEKUSI:
📌 Status Sinyal: [BUY / SELL / WAIT]
🎯 Area Entry: [Rentang harga entry atau area tunggu konfirmasi]
🛑 Stop Loss (SL): [Harga SL]
✅ Take Profit (TP): [TP1 & TP2]
💡 Catatan Konfluensi: [2-3 kalimat ringkas menjelaskan penyelarasan HTF (D1/H4) ke LTF (M15/M5) dan skenario validasi]
"""

    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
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
                    resp = requests.post(url, json=payload, timeout=45)
                    res = resp.json()
                    if "candidates" in res and res["candidates"]:
                        parts = res["candidates"][0].get("content", {}).get("parts", [])
                        if parts and "text" in parts[0]:
                            return parts[0]["text"].strip()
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


def send_telegram(message: str):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("Error: TELEGRAM_TOKEN atau TELEGRAM_CHAT_ID kosong.")
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    for i in range(0, len(message), 4000):
        chunk = message[i : i + 4000]
        payload = {"chat_id": TELEGRAM_CHAT_ID, "text": chunk}
        try:
            requests.post(url, json=payload, timeout=15)
        except Exception as e:
            print(f"Gagal kirim Telegram: {e}")


if __name__ == "__main__":
    wib_time = datetime.now(ZoneInfo("Asia/Jakarta")).strftime("%d %b %Y %H:%M")
    market_data_text, spot_price, source_used = get_market_data()
    analysis_report = analyze_with_gemini(market_data_text, spot_price, wib_time)
    final_message = f"{analysis_report}\n\n📡 Sumber Data: {source_used}"
    print(final_message)
    send_telegram(final_message)
