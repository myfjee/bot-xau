import os
import requests
import yfinance as yf
from google import genai

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
TES_MANUAL = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"

client = genai.Client(api_key=GEMINI_API_KEY)

def kirim_telegram(pesan):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    res = requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": pesan}, timeout=15)
    res.raise_for_status()

def ambil_data_gold():
    ticker = yf.Ticker("GC=F")
    df_h1 = ticker.history(period="5d", interval="1h")
    df_m15 = ticker.history(period="2d", interval="15m")
    if df_m15.empty:
        ticker = yf.Ticker("XAUUSD=X")
        df_h1 = ticker.history(period="5d", interval="1h")
        df_m15 = ticker.history(period="2d", interval="15m")
    return df_h1, df_m15

def jalankan_analisa():
    df_h1, df_m15 = ambil_data_gold()

    if df_m15.empty or len(df_m15) < 20:
        print("Market Gold sedang tutup / data kosong.")
        if TES_MANUAL:
            kirim_telegram("ℹ️ Tes GitHub Berhasil! Saat ini market Gold sedang tutup. Bot akan otomatis jalan saat market buka.")
        return

    h1_recent = df_h1.tail(24)
    h1_high = round(float(h1_recent["High"].max()), 2)
    h1_low = round(float(h1_recent["Low"].min()), 2)
    h1_mid = round((h1_high + h1_low) / 2, 2)
    harga_sekarang = round(float(df_m15["Close"].iloc[-1]), 2)
    zona_htf = "PREMIUM (Area Mahal / Cari Sell)" if harga_sekarang > h1_mid else "DISCOUNT (Area Murah / Cari Buy)"

    c1, c2, c3 = df_m15.iloc[-4], df_m15.iloc[-3], df_m15.iloc[-2]
    info_fvg = "Tidak ada FVG baru"
    if c3["Low"] > c1["High"] and c2["Close"] > c2["Open"]:
        info_fvg = f"BULLISH FVG di area {round(float(c1['High']), 2)} - {round(float(c3['Low']), 2)}"
    elif c3["High"] < c1["Low"] and c2["Close"] < c2["Open"]:
        info_fvg = f"BEARISH FVG di area {round(float(c3['High']), 2)} - {round(float(c1['Low']), 2)}"

    ringkasan_candle = ""
    for idx, row in df_m15.tail(12).iterrows():
        waktu = idx.strftime("%H:%M")
        ringkasan_candle += f"- {waktu} | O:{row['Open']:.2f} H:{row['High']:.2f} L:{row['Low']:.2f} C:{row['Close']:.2f}\n"

    prompt = f"""
    Kamu adalah analis trading institusional khusus XAUUSD (Gold) yang hanya memakai Smart Money Concepts (SMC) murni.
    Analisis data market Gold real-time berikut:
    - Harga Saat Ini: {harga_sekarang}
    - Range H1 (24 Jam): Low {h1_low} | Mid {h1_mid} | High {h1_high}
    - Posisi Zona HTF: {zona_htf}
    - Deteksi FVG M15: {info_fvg}
    - Data 12 Candle M15 Terakhir:
    {ringkasan_candle}

    Tugasmu:
    1. Cek apakah ada Liquidity Sweep, BOS/CHoCH, dan keselarasan zona Premium/Discount.
    2. Tentukan status sinyal: [VALID BUY] / [VALID SELL] / [WAIT / NO TRADE].
    3. Tulis laporan singkat untuk layar HP dengan format persis berikut:

    STATUS: (VALID BUY / VALID SELL / WAIT)
    HARGA: {harga_sekarang}
    ZONA H1: (Premium / Discount)
    ANALISA SMC: (Jelaskan struktur, liquidity, & FVG maksimal 3 kalimat)
    PLAN ENTRY: (Isi Entry, SL, dan TP minimal RR 1:3 jika VALID. Jika WAIT, tulis area harga yang ditunggu)
    """

    response = client.models.generate_content(model="gemini-2.5-flash", contents=prompt)
    hasil = response.text.strip()
    print(hasil)

    if TES_MANUAL or "VALID BUY" in hasil.upper() or "VALID SELL" in hasil.upper():
        kirim_telegram(f"🟡 XAUUSD SMC RADAR (24/7)\n\n{hasil}")

if __name__ == "__main__":
    jalankan_analisa()
