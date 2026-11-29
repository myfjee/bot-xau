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

def panggil_gemini(prompt):
    kandidat = ["gemini-3-flash-preview", "gemini-3.0-flash", "gemini-2.5-flash"]
    for nama_model in kandidat:
        try:
            res = client.models.generate_content(model=nama_model, contents=prompt)
            return res.text.strip()
        except Exception as e:
            if "404" in str(e) or "NOT_FOUND" in str(e):
                continue
            raise e

    for m in client.models.list():
        nama = getattr(m, "name", "")
        aksi = getattr(m, "supported_actions", None) or []
        if "flash" in nama.lower() and (not aksi or "generateContent" in aksi):
            if not any(x in nama.lower() for x in ["image", "tts", "audio", "embedding"]):
                try:
                    res = client.models.generate_content(model=nama, contents=prompt)
                    return res.text.strip()
                except Exception:
                    continue
    raise RuntimeError("Tidak ditemukan model Gemini Flash yang aktif pada API key ini.")

def ambil_data_gold():
    for simbol in ["GC=F", "XAUUSD=X"]:
        ticker = yf.Ticker(simbol)
        df_h1 = ticker.history(period="5d", interval="1h")
        df_m15 = ticker.history(period="5d", interval="15m")
        df_m5 = ticker.history(period="2d", interval="5m")
        if len(df_h1) >= 20 and len(df_m15) >= 64 and len(df_m5) >= 20:
            return df_h1, df_m15, df_m5
    return None, None, None

def deteksi_fvg_terbaru(df, jumlah_cek=6):
    hasil_fvg = "Tidak ada FVG baru"
    sub = df.tail(jumlah_cek + 2)
    for i in range(len(sub) - 3):
        c1 = sub.iloc[i]
        c2 = sub.iloc[i + 1]
        c3 = sub.iloc[i + 2]
        if c3["Low"] > c1["High"] and c2["Close"] > c2["Open"]:
            hasil_fvg = f"BULLISH FVG di area {round(float(c1['High']), 2)} - {round(float(c3['Low']), 2)}"
        elif c3["High"] < c1["Low"] and c2["Close"] < c2["Open"]:
            hasil_fvg = f"BEARISH FVG di area {round(float(c3['High']), 2)} - {round(float(c1['Low']), 2)}"
    return hasil_fvg

def format_candles(df, format_waktu="%d/%m %H:%M"):
    teks = ""
    for idx, row in df.iterrows():
        waktu = idx.strftime(format_waktu)
        teks += f"- {waktu} | O:{row['Open']:.2f} H:{row['High']:.2f} L:{row['Low']:.2f} C:{row['Close']:.2f}\n"
    return teks

def jalankan_analisa():
    df_h1, df_m15, df_m5 = ambil_data_gold()

    if df_h1 is None:
        print("Market Gold sedang tutup / data belum lengkap.")
        if TES_MANUAL:
            kirim_telegram("ℹ️ Tes GitHub Berhasil! Saat ini market Gold sedang tutup. Bot MTF (H1-M15-M5) akan otomatis jalan saat market buka.")
        return

    harga_sekarang = round(float(df_m5["Close"].iloc[-1]), 2)

    # 1. Analisa HTF: 20 Candle H1
    df_h1_20 = df_h1.tail(20)
    h1_high = round(float(df_h1_20["High"].max()), 2)
    h1_low = round(float(df_h1_20["Low"].min()), 2)
    h1_mid = round((h1_high + h1_low) / 2, 2)
    zona_htf = "PREMIUM (Area Mahal / Prioritas Sell)" if harga_sekarang > h1_mid else "DISCOUNT (Area Murah / Prioritas Buy)"

    # 2. Analisa Struktur & POI: 64 Candle M15 (16 Jam)
    df_m15_64 = df_m15.tail(64)
    prev_60 = df_m15_64.iloc[:-4]
    recent_4 = df_m15_64.iloc[-4:]

    swing_high_64 = round(float(prev_60["High"].max()), 2)
    swing_low_64 = round(float(prev_60["Low"].min()), 2)

    info_sweep_m15 = "Belum ada Liquidity Sweep signifikan di 64 candle M15"
    if recent_4["High"].max() > swing_high_64 and recent_4["Close"].iloc[-1] < swing_high_64:
        info_sweep_m15 = f"BEARISH SWEEP M15 (Menyapu High 16 jam di {swing_high_64} lalu tutup di bawahnya)"
    elif recent_4["Low"].min() < swing_low_64 and recent_4["Close"].iloc[-1] > swing_low_64:
        info_sweep_m15 = f"BULLISH SWEEP M15 (Menyapu Low 16 jam di {swing_low_64} lalu tutup di atasnya)"

    info_fvg_m15 = deteksi_fvg_terbaru(df_m15_64, jumlah_cek=6)

    # 3. Konfirmasi Eksekusi: 24 Candle M5 (2 Jam Terakhir)
    df_m5_24 = df_m5.tail(24)
    info_fvg_m5 = deteksi_fvg_terbaru(df_m5_24, jumlah_cek=5)

    data_h1_teks = format_candles(df_h1_20, "%d/%m %H:%M")
    data_m15_teks = format_candles(df_m15_64, "%d/%m %H:%M")
    data_m5_teks = format_candles(df_m5_24, "%H:%M")

    prompt = f"""
    Kamu adalah analis trading institusional XAUUSD (Gold) berbasis Multi-Timeframe Smart Money Concepts (SMC) murni.
    Evaluasi keselarasan 3 timeframe berikut secara berurutan (Top-Down Analysis):

    === 1. TIMEFRAME H1 (20 CANDLE TERAKHIR - BIAS & ZONA) ===
    - Harga Saat Ini: {harga_sekarang}
    - Range 20 Candle H1: Low {h1_low} | Mid {h1_mid} | High {h1_high}
    - Posisi Zona H1: {zona_htf}
    {data_h1_teks}

    === 2. TIMEFRAME M15 (64 CANDLE TERAKHIR - LIQUIDITY & POI) ===
    - High/Low 64 Candle M15: Low {swing_low_64} | High {swing_high_64}
    - Deteksi Sweep M15: {info_sweep_m15}
    - Deteksi FVG M15: {info_fvg_m15}
    {data_m15_teks}

    === 3. TIMEFRAME M5 (24 CANDLE TERAKHIR - KONFIRMASI ENTRY) ===
    - Deteksi FVG M5: {info_fvg_m5}
    {data_m5_teks}

    Aturan Validasi Ketat:
    1. H1 harus mendukung arah bias dan posisi zona (Discount untuk Buy, Premium untuk Sell).
    2. M15 harus memiliki narasi yang jelas (Liquidity Sweep sesi sebelumnya dan/atau reaksi di Order Block / FVG M15).
    3. M5 WAJIB sudah menunjukkan konfirmasi perubahan karakter (CHoCH / BOS searah H1 & M15, atau muncul M5 FVG baru setelah menyentuh POI M15).
    4. Jika salah satu dari 3 syarat di atas belum terpenuhi, status WAJIB [WAIT].

    Tulis laporan singkat untuk layar HP dengan format persis berikut:

    STATUS: (VALID BUY / VALID SELL / WAIT)
    HARGA: {harga_sekarang}
    ZONA H1: (Premium / Discount + arah bias H1)
    SETUP M15: (Ringkas kondisi liquidity sweep & FVG/OB M15 dalam 1-2 kalimat)
    KONFIRMASI M5: (Jelaskan apakah sudah ada CHoCH/BOS/FVG di M5 atau masih menunggu dalam 1-2 kalimat)
    PLAN ENTRY: (Isi Entry, SL, dan TP minimal RR 1:3 jika VALID. Jika WAIT, tulis area harga yang ditunggu)
    """

    hasil = panggil_gemini(prompt)
    print(hasil)

    if TES_MANUAL or "VALID BUY" in hasil.upper() or "VALID SELL" in hasil.upper():
        kirim_telegram(f"🟡 XAUUSD SMC MTF RADAR (H1-M15-M5)\n\n{hasil}")

if __name__ == "__main__":
    jalankan_analisa()
