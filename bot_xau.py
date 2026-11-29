import os
import time
import requests
import yfinance as yf
from google import genai

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
TWELVEDATA_API_KEY = os.environ.get("TWELVEDATA_API_KEY", "").strip()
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

def ambil_seri_twelvedata(interval, outputsize):
    if not TWELVEDATA_API_KEY:
        return None
    url = "https://api.twelvedata.com/time_series"
    params = {
        "symbol": "XAU/USD",
        "interval": interval,
        "outputsize": outputsize,
        "apikey": TWELVEDATA_API_KEY
    }
    res = requests.get(url, params=params, timeout=15)
    data = res.json()
    if data.get("status") != "ok" or "values" not in data:
        print(f"Info Twelve Data ({interval}): {data.get('message', 'Data kosong')}")
        return None

    values = sorted(data["values"], key=lambda x: x["datetime"])
    hasil = []
    for v in values:
        dt = v["datetime"]
        waktu_pendek = f"{dt[8:10]}/{dt[5:7]} {dt[11:16]}" if len(dt) >= 16 else dt
        jam_saja = dt[11:16] if len(dt) >= 16 else dt
        hasil.append({
            "waktu": waktu_pendek,
            "jam": jam_saja,
            "Open": float(v["open"]),
            "High": float(v["high"]),
            "Low": float(v["low"]),
            "Close": float(v["close"])
        })
    return hasil

def konversi_df_ke_list(df):
    hasil = []
    for idx, row in df.iterrows():
        hasil.append({
            "waktu": idx.strftime("%d/%m %H:%M"),
            "jam": idx.strftime("%H:%M"),
            "Open": float(row["Open"]),
            "High": float(row["High"]),
            "Low": float(row["Low"]),
            "Close": float(row["Close"])
        })
    return hasil

def ambil_data_gold():
    # Prioritas 1: Twelve Data (Harga Spot XAU/USD sama dengan TradingView & Broker)
    if TWELVEDATA_API_KEY:
        try:
            h1 = ambil_seri_twelvedata("1h", 25)
            time.sleep(1)
            m15 = ambil_seri_twelvedata("15min", 70)
            time.sleep(1)
            m5 = ambil_seri_twelvedata("5min", 30)
            if h1 and m15 and m5 and len(h1) >= 20 and len(m15) >= 64 and len(m5) >= 24:
                return h1, m15, m5, "Twelve Data Spot (XAU/USD)"
        except Exception as e:
            print(f"Gagal ambil Twelve Data, pindah ke cadangan: {e}")

    # Prioritas 2: Cadangan otomatis Yahoo Finance jika Twelve Data sedang limit/gangguan
    for simbol in ["GC=F", "XAUUSD=X"]:
        ticker = yf.Ticker(simbol)
        df_h1 = ticker.history(period="5d", interval="1h")
        df_m15 = ticker.history(period="5d", interval="15m")
        df_m5 = ticker.history(period="2d", interval="5m")
        if len(df_h1) >= 20 and len(df_m15) >= 64 and len(df_m5) >= 24:
            return (
                konversi_df_ke_list(df_h1),
                konversi_df_ke_list(df_m15),
                konversi_df_ke_list(df_m5),
                f"Yahoo Finance Cadangan ({simbol})"
            )
    return None, None, None, None

def deteksi_fvg_terbaru(candles, jumlah_cek=6):
    hasil_fvg = "Tidak ada FVG baru"
    sub = candles[-(jumlah_cek + 2):]
    for i in range(len(sub) - 2):
        c1 = sub[i]
        c2 = sub[i + 1]
        c3 = sub[i + 2]
        if c3["Low"] > c1["High"] and c2["Close"] > c2["Open"]:
            hasil_fvg = f"BULLISH FVG di area {round(c1['High'], 2)} - {round(c3['Low'], 2)}"
        elif c3["High"] < c1["Low"] and c2["Close"] < c2["Open"]:
            hasil_fvg = f"BEARISH FVG di area {round(c3['High'], 2)} - {round(c1['Low'], 2)}"
    return hasil_fvg

def format_candles(candles, pakai_tanggal=True):
    teks = ""
    for c in candles:
        label = c["waktu"] if pakai_tanggal else c["jam"]
        teks += f"- {label} | O:{c['Open']:.2f} H:{c['High']:.2f} L:{c['Low']:.2f} C:{c['Close']:.2f}\n"
    return teks

def jalankan_analisa():
    h1_all, m15_all, m5_all, sumber_data = ambil_data_gold()

    if not h1_all:
        print("Market Gold sedang tutup / data belum lengkap.")
        if TES_MANUAL:
            kirim_telegram("ℹ️ Tes GitHub Berhasil! Saat ini market Gold sedang tutup. Bot Spot XAU/USD akan otomatis jalan saat market buka.")
        return

    harga_sekarang = round(m5_all[-1]["Close"], 2)

    # 1. Analisa HTF: 20 Candle H1
    h1_20 = h1_all[-20:]
    h1_high = round(max(c["High"] for c in h1_20), 2)
    h1_low = round(min(c["Low"] for c in h1_20), 2)
    h1_mid = round((h1_high + h1_low) / 2, 2)
    zona_htf = "PREMIUM (Area Mahal / Prioritas Sell)" if harga_sekarang > h1_mid else "DISCOUNT (Area Murah / Prioritas Buy)"

    # 2. Analisa Struktur & POI: 64 Candle M15 (16 Jam)
    m15_64 = m15_all[-64:]
    prev_60 = m15_64[:-4]
    recent_4 = m15_64[-4:]

    swing_high_64 = round(max(c["High"] for c in prev_60), 2)
    swing_low_64 = round(min(c["Low"] for c in prev_60), 2)

    info_sweep_m15 = "Belum ada Liquidity Sweep signifikan di 64 candle M15"
    if max(c["High"] for c in recent_4) > swing_high_64 and recent_4[-1]["Close"] < swing_high_64:
        info_sweep_m15 = f"BEARISH SWEEP M15 (Menyapu High 16 jam di {swing_high_64} lalu tutup di bawahnya)"
    elif min(c["Low"] for c in recent_4) < swing_low_64 and recent_4[-1]["Close"] > swing_low_64:
        info_sweep_m15 = f"BULLISH SWEEP M15 (Menyapu Low 16 jam di {swing_low_64} lalu tutup di atasnya)"

    info_fvg_m15 = deteksi_fvg_terbaru(m15_64, jumlah_cek=6)

    # 3. Konfirmasi Eksekusi: 24 Candle M5 (2 Jam Terakhir)
    m5_24 = m5_all[-24:]
    info_fvg_m5 = deteksi_fvg_terbaru(m5_24, jumlah_cek=5)

    data_h1_teks = format_candles(h1_20, pakai_tanggal=True)
    data_m15_teks = format_candles(m15_64, pakai_tanggal=True)
    data_m5_teks = format_candles(m5_24, pakai_tanggal=False)

    prompt = f"""
    Kamu adalah analis trading institusional XAUUSD (Gold) berbasis Multi-Timeframe Smart Money Concepts (SMC) murni.
    Evaluasi keselarasan 3 timeframe berikut secara berurutan (Top-Down Analysis):

    === 1. TIMEFRAME H1 (20 CANDLE TERAKHIR - BIAS & ZONA) ===
    - Sumber Data: {sumber_data}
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
    SUMBER: {sumber_data}
    HARGA: {harga_sekarang}
    ZONA H1: (Premium / Discount + arah bias H1)
    SETUP M15: (Ringkas kondisi liquidity sweep & FVG/OB M15 dalam 1-2 kalimat)
    KONFIRMASI M5: (Jelaskan apakah sudah ada CHoCH/BOS/FVG di M5 atau masih menunggu dalam 1-2 kalimat)
    PLAN ENTRY: (Isi Entry, SL, dan TP minimal RR 1:3 jika VALID. Jika WAIT, tulis area harga yang ditunggu)
    """

    hasil = panggil_gemini(prompt)
    print(hasil)

    if TES_MANUAL or "VALID BUY" in hasil.upper() or "VALID SELL" in hasil.upper():
        kirim_telegram(f"🟡 XAUUSD SPOT SMC RADAR\n\n{hasil}")

if __name__ == "__main__":
    jalankan_analisa()
