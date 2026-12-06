import os
import re
import json
import time
import base64
import random
import string
import requests
import websocket
import pandas as pd
from datetime import datetime
from zoneinfo import ZoneInfo
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

try:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.patches as patches
    import mplfinance as mpf
    CHART_ENABLED = True
except ImportError:
    CHART_ENABLED = False

# ================= PENGATURAN VIP MODE AGRESIF =================
ACCOUNT_BALANCE = 500.0        # Modal akun dalam USD (ubah sesuai saldo kamu)
RISK_PERCENT = 1.0             # Risiko maksimal per sinyal dalam % (misal 1.0 = 1%)
MAX_SIGNALS_PER_DAY = 99       # Bebas batas sinyal harian (mode agresif)
MAX_CONCURRENT_SIGNALS = 5     # Maksimal sinyal aktif/pending berjalan bersamaan
COOLDOWN_MINUTES_AFTER_SL = 0  # Tanpa jeda waktu setelah kena SL
PREALERT_PIPS_RADIUS = 20      # Jarak pips dari POI untuk kirim Pre-Alert (20 pips = $2.00)

# ================= API KEYS & SECRETS =================
GEMINI_API_KEY = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
TELEGRAM_TOKEN = (os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN") or "").strip()
TELEGRAM_CHAT_ID = (os.getenv("TELEGRAM_CHAT_ID") or os.getenv("CHAT_ID") or "").strip()

HISTORY_FILE = "history.json"
CHART_FILE = "xau_chart.png"

TIMEFRAMES = [
    {"label": "D1", "tv_res": "1D", "limit": 30},
    {"label": "H4", "tv_res": "240", "limit": 35},
    {"label": "H1", "tv_res": "60", "limit": 45},
    {"label": "M15", "tv_res": "15", "limit": 45},
    {"label": "M5", "tv_res": "5", "limit": 45},
]

XAU_EXCHANGES = ["OANDA", "FOREXCOM", "CAPITALCOM"]

GEMINI_MODELS = [
    "gemini-3.8-flash",
    "gemini-3.8-flash-lite",
    "gemini-3.5-flash",
]


def build_http_session() -> requests.Session:
    session = requests.Session()
    retry_cfg = Retry(
        total=4,
        connect=4,
        read=4,
        backoff_factor=1.5,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET", "POST"],
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry_cfg)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


HTTP = build_http_session()


# ================= KONEKSI LANGSUNG TRADINGVIEW WEBSOCKET =================
class TradingViewClient:
    WS_URL = "wss://data.tradingview.com/socket.io/websocket"

    @staticmethod
    def _prepend_header(st: str) -> str:
        return f"~m~{len(st)}~m~{st}"

    @classmethod
    def _construct_msg(cls, func: str, params: list) -> str:
        payload = json.dumps({"m": func, "p": params}, separators=(",", ":"))
        return cls._prepend_header(payload)

    @staticmethod
    def _gen_session(prefix: str) -> str:
        chars = "".join(random.choices(string.ascii_lowercase, k=12))
        return f"{prefix}_{chars}"

    def get_hist(self, symbol: str, exchange: str, resolution: str, n_bars: int = 45) -> pd.DataFrame | None:
        ws = None
        try:
            ws = websocket.create_connection(
                self.WS_URL,
                header={"Origin": "https://data.tradingview.com"},
                timeout=15,
            )
            chart_session = self._gen_session("cs")
            quote_session = self._gen_session("qs")
            full_symbol = f"{exchange}:{symbol}"

            messages = [
                self._construct_msg("set_auth_token", ["unauthorized_user_token"]),
                self._construct_msg("chart_create_session", [chart_session, ""]),
                self._construct_msg("quote_create_session", [quote_session]),
                self._construct_msg(
                    "quote_set_fields",
                    [
                        quote_session,
                        "ch", "chp", "current_session", "description",
                        "local_description", "language", "exchange", "fractional",
                        "is_tradable", "lp", "lp_time", "minmov", "minmove2",
                        "original_name", "pricescale", "pro_name", "short_name",
                        "type", "update_mode", "volume", "currency_code", "rchp", "rtc",
                    ],
                ),
                self._construct_msg("quote_add_symbols", [quote_session, full_symbol, {"flags": ["force_permission"]}]),
                self._construct_msg("quote_fast_symbols", [quote_session, full_symbol]),
                self._construct_msg(
                    "resolve_symbol",
                    [chart_session, "symbol_1", f'={{"symbol":"{full_symbol}","adjustment":"splits","session":"regular"}}'],
                ),
                self._construct_msg("create_series", [chart_session, "s1", "s1", "symbol_1", resolution, n_bars]),
                self._construct_msg("switch_timezone", [chart_session, "exchange"]),
            ]

            for msg in messages:
                ws.send(msg)

            bars_dict = {}
            for _ in range(45):
                raw = ws.recv()
                if not raw:
                    continue
                parts = re.split(r"~m~\d+~m~", raw)
                for part in parts:
                    if not part:
                        continue
                    if part.startswith("~h~"):
                        ws.send(self._prepend_header(part))
                        continue
                    try:
                        pkt = json.loads(part)
                    except Exception:
                        continue

                    m_type = pkt.get("m")
                    if m_type in ("timescale_update", "du"):
                        p_list = pkt.get("p", [])
                        if len(p_list) >= 2 and isinstance(p_list[1], dict):
                            for series_data in p_list[1].values():
                                if isinstance(series_data, dict) and "s" in series_data:
                                    for item in series_data["s"]:
                                        v = item.get("v", [])
                                        if len(v) >= 5:
                                            ts = int(v[0])
                                            bars_dict[ts] = {
                                                "ts": ts,
                                                "Open": float(v[1]),
                                                "High": float(v[2]),
                                                "Low": float(v[3]),
                                                "Close": float(v[4]),
                                            }
                    elif m_type == "series_completed":
                        if bars_dict:
                            break
                if "series_completed" in raw and bars_dict:
                    break

            if not bars_dict:
                return None

            rows = [bars_dict[k] for k in sorted(bars_dict.keys())]
            df = pd.DataFrame(rows).tail(n_bars).reset_index(drop=True)
            df["time"] = df["ts"].apply(
                lambda t: datetime.fromtimestamp(t, tz=ZoneInfo("Asia/Jakarta")).strftime("%Y-%m-%d %H:%M")
            )
            return df[["time", "Open", "High", "Low", "Close"]]
        except Exception as e:
            print(f"Gagal ambil {exchange}:{symbol} ({resolution}): {e}")
            return None
        finally:
            if ws:
                try:
                    ws.close()
                except Exception:
                    pass


def calc_pips(price_a: float, price_b: float) -> int:
    return int(round(abs(price_a - price_b) * 10))


def calc_lot_size(avg_entry: float, sl: float) -> tuple[float, float]:
    sl_dollars = abs(avg_entry - sl)
    if sl_dollars < 0.5:
        sl_dollars = 2.0
    risk_usd = ACCOUNT_BALANCE * (RISK_PERCENT / 100.0)
    total_lot = max(0.01, round(risk_usd / (sl_dollars * 100.0), 2))
    layer_lot = max(0.01, round(total_lot / 2.0, 2))
    return total_lot, layer_lot


# ================= DATA MARKET & INDIKATOR SMC =================
def fetch_tv_hist(
    tv: TradingViewClient,
    symbol: str,
    exchanges: list[str],
    resolution: str,
    limit: int,
) -> tuple[pd.DataFrame | None, str]:
    for ex in exchanges:
        for _ in range(2):
            df = tv.get_hist(symbol=symbol, exchange=ex, resolution=resolution, n_bars=limit)
            if df is not None and not df.empty:
                return df, f"TradingView ({ex}:{symbol})"
            time.sleep(0.6)
    return None, "TradingView (Unavailable)"


def get_dxy_context(tv: TradingViewClient) -> str:
    df_dxy, _ = fetch_tv_hist(tv, "DXY", ["TVC", "CAPITALCOM"], "60", 10)
    if df_dxy is None or df_dxy.empty:
        return "DXY: Data tidak tersedia"
    last_close = float(df_dxy["Close"].iloc[-1])
    prev_close = float(df_dxy["Close"].iloc[-5]) if len(df_dxy) >= 5 else float(df_dxy["Close"].iloc[0])
    diff = last_close - prev_close
    trend = (
        "MENGUAT (Tekanan Bearish XAU)"
        if diff > 0.05
        else ("MELEMAH (Dorongan Bullish XAU)" if diff < -0.05 else "SIDEWAYS")
    )
    return f"DXY: {last_close:.2f} ({diff:+.2f} 4H) -> {trend}"


def get_session_context(dt_wib: datetime) -> str:
    hour = dt_wib.hour
    if 7 <= hour < 14:
        return "Sesi Asia (Akumulasi & pembentukan range likuiditas)"
    elif 14 <= hour < 19:
        return "Sesi London Killzone (Ekspansi awal & potensi Judas Swing)"
    elif 19 <= hour <= 23:
        return "Sesi New York & Berita AS (Volatilitas tertinggi, waspadai sweep)"
    else:
        return "Sesi Late NY / Rollover (Spread melebar, kurangi agresivitas)"


def detect_fvg_zones(df: pd.DataFrame) -> list[dict]:
    zones = []
    if df is None or len(df) < 5:
        return zones
    for i in range(2, len(df)):
        c0_high = float(df["High"].iloc[i - 2])
        c0_low = float(df["Low"].iloc[i - 2])
        c2_high = float(df["High"].iloc[i])
        c2_low = float(df["Low"].iloc[i])

        if c2_low > c0_high:
            zones.append({"type": "Bullish FVG", "start": i - 1, "low": c0_high, "high": c2_low})
        elif c2_high < c0_low:
            zones.append({"type": "Bearish FVG", "start": i - 1, "low": c2_high, "high": c0_low})
    return zones[-3:]


def generate_smc_chart(dfs: dict[str, pd.DataFrame], wib_now: str, current_price: float) -> str | None:
    if not CHART_ENABLED or "H1" not in dfs or "M15" not in dfs:
        return None

    try:
        fig, axes = plt.subplots(1, 2, figsize=(15, 6.5), facecolor="#0d1117")
        fig.suptitle(
            f"XAUUSD VIP SMC RADAR | {wib_now} WIB | Spot: {current_price}",
            color="white",
            fontsize=13,
            fontweight="bold",
            y=0.97,
        )

        mc = mpf.make_marketcolors(up="#26a69a", down="#ef5350", edge="inherit", wick="inherit", volume="in")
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

            liq_high = float(df_plot["High"].max())
            liq_low = float(df_plot["Low"].min())
            ax.axhline(liq_high, color="#f85149", linestyle="--", linewidth=1, alpha=0.85)
            ax.text(0.5, liq_high, f" BSL {liq_high:.2f}", color="#f85149", fontsize=8, va="bottom")

            ax.axhline(liq_low, color="#3fb950", linestyle="--", linewidth=1, alpha=0.85)
            ax.text(0.5, liq_low, f" SSL {liq_low:.2f}", color="#3fb950", fontsize=8, va="top")

            for z in detect_fvg_zones(df_plot):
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


# ================= TELEGRAM MESSENGER & REPLY ENGINE (WITH RETRY) =================
def send_telegram_msg(text: str, reply_to_id: int | None = None, silent: bool = False) -> int | None:
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        raise RuntimeError("Secret Telegram kosong! Periksa TELEGRAM_BOT_TOKEN dan TELEGRAM_CHAT_ID.")

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    first_msg_id = None

    for i in range(0, len(text), 4000):
        chunk = text[i : i + 4000]
        payload = {
            "chat_id": TELEGRAM_CHAT_ID,
            "text": chunk,
            "disable_notification": silent,
        }
        if reply_to_id and i == 0:
            payload["reply_to_message_id"] = reply_to_id
            payload["allow_sending_without_reply"] = True

        sent_ok = False
        last_err = None
        for attempt in range(4):
            try:
                resp = HTTP.post(url, json=payload, timeout=20)
                if resp.ok:
                    res_json = resp.json()
                    if first_msg_id is None:
                        first_msg_id = res_json.get("result", {}).get("message_id")
                    sent_ok = True
                    break
                last_err = f"HTTP {resp.status_code}: {resp.text}"
            except Exception as e:
                last_err = e
            time.sleep(2 * (attempt + 1))

        if not sent_ok:
            print(f"Peringatan gagal kirim Telegram setelah 4x percobaan: {last_err}")
        time.sleep(0.5)

    return first_msg_id


def send_telegram_photo(chart_path: str | None, caption: str, silent: bool = False):
    if not chart_path or not os.path.exists(chart_path):
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendPhoto"
    for attempt in range(4):
        try:
            with open(chart_path, "rb") as photo_file:
                resp = HTTP.post(
                    url,
                    data={
                        "chat_id": TELEGRAM_CHAT_ID,
                        "caption": caption[:1000],
                        "disable_notification": str(silent).lower(),
                    },
                    files={"photo": photo_file},
                    timeout=30,
                )
                if resp.ok:
                    time.sleep(0.5)
                    return
                print(f"Gagal kirim foto (attempt {attempt + 1}): {resp.status_code}")
        except Exception as e:
            print(f"Error koneksi foto (attempt {attempt + 1}): {e}")
        time.sleep(2 * (attempt + 1))


# ================= VIP SIGNAL MANAGER & SELF-LEARNING MEMORY =================
def load_state() -> dict:
    default_state = {"signals": [], "meta": {}}
    if not os.path.exists(HISTORY_FILE):
        return default_state
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, list):
                return {"signals": data, "meta": {}}
            if isinstance(data, dict):
                data.setdefault("signals", [])
                data.setdefault("meta", {})
                return data
            return default_state
    except Exception:
        return default_state


def save_state(state: dict):
    try:
        state["signals"] = state["signals"][-40:]
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"Gagal simpan state: {e}")


def manage_live_vip_signals(state: dict, df_m5: pd.DataFrame | None, current_price: float, wib_now: str) -> str:
    signals = state["signals"]
    if df_m5 is not None and not df_m5.empty:
        recent_high = float(df_m5.tail(6)["High"].max())
        recent_low = float(df_m5.tail(6)["Low"].min())
    else:
        recent_high = current_price
        recent_low = current_price

    for sig in signals:
        status = sig.get("status")
        if status not in ("PENDING", "ACTIVE"):
            continue

        direction = sig.get("direction")
        e1 = float(sig.get("entry1", 0))
        e2 = float(sig.get("entry2", e1))
        sl = float(sig.get("sl", 0))
        tp1 = float(sig.get("tp1", 0))
        tp2 = float(sig.get("tp2", tp1))
        tp3 = float(sig.get("tp3", tp2))
        msg_id = sig.get("message_id")

        if not (direction and e1 and sl and tp1):
            continue

        if status == "PENDING":
            if direction == "BUY":
                if recent_high >= tp1 or recent_low <= sl:
                    sig["status"] = "CANCELLED"
                    sig["pips"] = 0
                    sig["result_note"] = "Setup batal sebelum menjemput area limit"
                    send_telegram_msg(
                        f"🚫 CANCEL LIMIT / SETUP INVALID ({wib_now} WIB)\n"
                        f"Harga bergerak tanpa menjemput area BUY LIMIT ({e1:.2f} - {e2:.2f}). Hapus pending order!",
                        reply_to_id=msg_id,
                    )
                    continue
                if recent_low <= e1:
                    sig["status"] = "ACTIVE"
                    sig["entry1_filled"] = True
                    layer_note = "Layer 1 & Layer 2 AKTIF!" if recent_low <= e2 else "Layer 1 AKTIF (Layer 2 standby)"
                    if recent_low <= e2:
                        sig["entry2_filled"] = True
                    send_telegram_msg(
                        f"⚡ ORDER ACTIVATED ({wib_now} WIB)\n"
                        f"BUY XAUUSD masuk zona entry! ({layer_note})\n"
                        f"🛑 SL tetap di {sl:.2f} | 🎯 Target TP1: {tp1:.2f}",
                        reply_to_id=msg_id,
                    )

            elif direction == "SELL":
                if recent_low <= tp1 or recent_high >= sl:
                    sig["status"] = "CANCELLED"
                    sig["pips"] = 0
                    sig["result_note"] = "Setup batal sebelum menjemput area limit"
                    send_telegram_msg(
                        f"🚫 CANCEL LIMIT / SETUP INVALID ({wib_now} WIB)\n"
                        f"Harga bergerak tanpa menjemput area SELL LIMIT ({e1:.2f} - {e2:.2f}). Hapus pending order!",
                        reply_to_id=msg_id,
                    )
                    continue
                if recent_high >= e1:
                    sig["status"] = "ACTIVE"
                    sig["entry1_filled"] = True
                    layer_note = "Layer 1 & Layer 2 AKTIF!" if recent_high >= e2 else "Layer 1 AKTIF (Layer 2 standby)"
                    if recent_high >= e2:
                        sig["entry2_filled"] = True
                    send_telegram_msg(
                        f"⚡ ORDER ACTIVATED ({wib_now} WIB)\n"
                        f"SELL XAUUSD masuk zona entry! ({layer_note})\n"
                        f"🛑 SL tetap di {sl:.2f} | 🎯 Target TP1: {tp1:.2f}",
                        reply_to_id=msg_id,
                    )

        if sig.get("status") == "ACTIVE":
            avg_entry = round((e1 + e2) / 2.0, 2) if sig.get("entry2_filled") else e1
            bep_active = sig.get("tp1_hit", False)

            if direction == "BUY":
                if not sig.get("entry2_filled") and recent_low <= e2 and recent_low > sl:
                    sig["entry2_filled"] = True
                    avg_entry = round((e1 + e2) / 2.0, 2)
                    send_telegram_msg(
                        f"➕ LAYER 2 EXECUTED @ {e2:.2f}\n"
                        f"Kedua layer aktif dengan rata-rata entry {avg_entry:.2f}. SL aman di {sl:.2f}.",
                        reply_to_id=msg_id,
                    )

                if not bep_active and recent_low <= sl:
                    loss_pips = -calc_pips(avg_entry, sl)
                    sig["status"] = "LOSS"
                    sig["pips"] = loss_pips
                    sig["closed_at"] = wib_now
                    sig["result_note"] = f"SL Hit @ {sl:.2f} ({loss_pips} pips)"
                    send_telegram_msg(
                        f"❌ SL HIT ({loss_pips} Pips) | {wib_now} WIB\n"
                        f"Posisi BUY ditutup di {sl:.2f}.",
                        reply_to_id=msg_id,
                    )
                    continue
                elif bep_active and recent_low <= avg_entry:
                    locked_pips = calc_pips(avg_entry, tp1) // 2
                    sig["status"] = "WIN"
                    sig["pips"] = locked_pips
                    sig["closed_at"] = wib_now
                    sig["result_note"] = f"TP1 + BEP (+{locked_pips} pips)"
                    send_telegram_msg(
                        f"🛡️ BEP TOUCHED (+{locked_pips} Pips Partial Locked)\n"
                        f"Sisa posisi BUY tertutup aman di titik Entry {avg_entry:.2f} (Risk-Free).",
                        reply_to_id=msg_id,
                    )
                    continue

                if recent_high >= tp3:
                    win_pips = calc_pips(avg_entry, tp3)
                    sig["status"] = "WIN"
                    sig["tp1_hit"] = True
                    sig["tp2_hit"] = True
                    sig["tp3_hit"] = True
                    sig["pips"] = win_pips
                    sig["closed_at"] = wib_now
                    sig["result_note"] = f"TP3 FULL TARGET (+{win_pips} pips)"
                    send_telegram_msg(
                        f"🏆 BOOOM!! TP3 FULL TARGET HIT (+{win_pips} Pips) 🚀\n"
                        f"Seluruh target BUY XAUUSD tercapai sempurna di {tp3:.2f}!",
                        reply_to_id=msg_id,
                    )
                elif recent_high >= tp2 and not sig.get("tp2_hit"):
                    pips_now = calc_pips(avg_entry, tp2)
                    sig["tp1_hit"] = True
                    sig["tp2_hit"] = True
                    sig["pips"] = pips_now
                    send_telegram_msg(
                        f"🔥 TP2 HIT (+{pips_now} Pips) @ {tp2:.2f}!\n"
                        f"Amankan 75% profit, tahan sisa runner menuju TP3 ({tp3:.2f}) dengan SL di {tp1:.2f}.",
                        reply_to_id=msg_id,
                    )
                elif recent_high >= tp1 and not sig.get("tp1_hit"):
                    pips_now = calc_pips(avg_entry, tp1)
                    sig["tp1_hit"] = True
                    sig["pips"] = pips_now
                    send_telegram_msg(
                        f"✅ TP1 HIT (+{pips_now} Pips) @ {tp1:.2f}!\n"
                        f"Close 50% lot sekarang & WAJIB geser SL ke Entry ({avg_entry:.2f}) -> SET BEP (Risk-Free)!",
                        reply_to_id=msg_id,
                    )

            elif direction == "SELL":
                if not sig.get("entry2_filled") and recent_high >= e2 and recent_high < sl:
                    sig["entry2_filled"] = True
                    avg_entry = round((e1 + e2) / 2.0, 2)
                    send_telegram_msg(
                        f"➕ LAYER 2 EXECUTED @ {e2:.2f}\n"
                        f"Kedua layer SELL aktif dengan rata-rata entry {avg_entry:.2f}. SL aman di {sl:.2f}.",
                        reply_to_id=msg_id,
                    )

                if not bep_active and recent_high >= sl:
                    loss_pips = -calc_pips(avg_entry, sl)
                    sig["status"] = "LOSS"
                    sig["pips"] = loss_pips
                    sig["closed_at"] = wib_now
                    sig["result_note"] = f"SL Hit @ {sl:.2f} ({loss_pips} pips)"
                    send_telegram_msg(
                        f"❌ SL HIT ({loss_pips} Pips) | {wib_now} WIB\n"
                        f"Posisi SELL ditutup di {sl:.2f}.",
                        reply_to_id=msg_id,
                    )
                    continue
                elif bep_active and recent_high >= avg_entry:
                    locked_pips = calc_pips(avg_entry, tp1) // 2
                    sig["status"] = "WIN"
                    sig["pips"] = locked_pips
                    sig["closed_at"] = wib_now
                    sig["result_note"] = f"TP1 + BEP (+{locked_pips} pips)"
                    send_telegram_msg(
                        f"🛡️ BEP TOUCHED (+{locked_pips} Pips Partial Locked)\n"
                        f"Sisa posisi SELL tertutup aman di titik Entry {avg_entry:.2f} (Risk-Free).",
                        reply_to_id=msg_id,
                    )
                    continue

                if recent_low <= tp3:
                    win_pips = calc_pips(avg_entry, tp3)
                    sig["status"] = "WIN"
                    sig["tp1_hit"] = True
                    sig["tp2_hit"] = True
                    sig["tp3_hit"] = True
                    sig["pips"] = win_pips
                    sig["closed_at"] = wib_now
                    sig["result_note"] = f"TP3 FULL TARGET (+{win_pips} pips)"
                    send_telegram_msg(
                        f"🏆 BOOOM!! TP3 FULL TARGET HIT (+{win_pips} Pips) 🚀\n"
                        f"Seluruh target SELL XAUUSD tercapai sempurna di {tp3:.2f}!",
                        reply_to_id=msg_id,
                    )
                elif recent_low <= tp2 and not sig.get("tp2_hit"):
                    pips_now = calc_pips(avg_entry, tp2)
                    sig["tp1_hit"] = True
                    sig["tp2_hit"] = True
                    sig["pips"] = pips_now
                    send_telegram_msg(
                        f"🔥 TP2 HIT (+{pips_now} Pips) @ {tp2:.2f}!\n"
                        f"Amankan 75% profit, tahan sisa runner menuju TP3 ({tp3:.2f}) dengan SL di {tp1:.2f}.",
                        reply_to_id=msg_id,
                    )
                elif recent_low <= tp1 and not sig.get("tp1_hit"):
                    pips_now = calc_pips(avg_entry, tp1)
                    sig["tp1_hit"] = True
                    sig["pips"] = pips_now
                    send_telegram_msg(
                        f"✅ TP1 HIT (+{pips_now} Pips) @ {tp1:.2f}!\n"
                        f"Close 50% lot sekarang & WAJIB geser SL ke Entry ({avg_entry:.2f}) -> SET BEP (Risk-Free)!",
                        reply_to_id=msg_id,
                    )

    closed = [h for h in signals if h.get("status") in ("WIN", "LOSS")]
    wins = sum(1 for h in closed if h.get("status") == "WIN")
    losses = sum(1 for h in closed if h.get("status") == "LOSS")
    total_pips = sum(int(h.get("pips", 0)) for h in closed)
    win_rate = f"{(wins / len(closed) * 100):.0f}%" if closed else "N/A"

    recent_lessons = []
    for h in signals[-5:]:
        recent_lessons.append(
            f"- [{h.get('time')}] {h.get('direction')} @ {h.get('entry1')} -> {h.get('status')} ({h.get('result_note', 'Berjalan')}) | {h.get('reason', '-')}"
        )

    return (
        f"Rekam Jejak VIP: {wins}W / {losses}L (WR: {win_rate} | Net: {total_pips:+d} Pips)\n"
        + ("\n".join(recent_lessons) if recent_lessons else "Belum ada riwayat sinyal.")
    )


def check_guardrails(state: dict, now_dt: datetime) -> tuple[bool, str]:
    today_str = now_dt.strftime("%Y-%m-%d")
    signals = state["signals"]

    today_signals = [
        s for s in signals if s.get("date") == today_str and s.get("status") != "CANCELLED"
    ]
    if len(today_signals) >= MAX_SIGNALS_PER_DAY:
        return False, f"Kuota sinyal harian penuh ({MAX_SIGNALS_PER_DAY}/{MAX_SIGNALS_PER_DAY} sinyal tercapai)."

    if COOLDOWN_MINUTES_AFTER_SL > 0:
        for s in reversed(signals):
            if s.get("status") == "LOSS" and s.get("closed_at"):
                try:
                    closed_dt = datetime.strptime(s["closed_at"], "%d %b %Y %H:%M").replace(tzinfo=ZoneInfo("Asia/Jakarta"))
                    mins_passed = (now_dt - closed_dt).total_seconds() / 60.0
                    if 0 <= mins_passed < COOLDOWN_MINUTES_AFTER_SL:
                        sisa = int(COOLDOWN_MINUTES_AFTER_SL - mins_passed)
                        return False, f"Mode Cooldown pasca-SL aktif (tunggu {sisa} menit lagi)."
                except Exception:
                    pass
                break

    active_count = sum(1 for s in signals if s.get("status") in ("PENDING", "ACTIVE"))
    if active_count >= MAX_CONCURRENT_SIGNALS:
        return False, f"Maksimal {MAX_CONCURRENT_SIGNALS} sinyal VIP aktif/pending sedang berjalan bersamaan."

    return True, "OK"


def check_prealert_proximity(state: dict, dfs: dict[str, pd.DataFrame], current_price: float, wib_now: str):
    if current_price <= 0:
        return
    meta = state["meta"]
    last_pa_time = meta.get("last_prealert_ts", 0)
    if time.time() - last_pa_time < 3600:
        return

    for tf_label in ["H1", "M15"]:
        df = dfs.get(tf_label)
        if df is None or df.empty:
            continue
        for z in detect_fvg_zones(df):
            dist_low = calc_pips(current_price, z["low"])
            dist_high = calc_pips(current_price, z["high"])
            min_pips = min(dist_low, dist_high)
            if 2 <= min_pips <= PREALERT_PIPS_RADIUS:
                zone_id = f"{tf_label}_{z['type']}_{z['low']:.1f}"
                if meta.get("last_prealert_zone") == zone_id:
                    return
                meta["last_prealert_zone"] = zone_id
                meta["last_prealert_ts"] = time.time()
                send_telegram_msg(
                    f"👀 VIP WATCHLIST PRE-ALERT ({wib_now} WIB)\n"
                    f"Harga XAUUSD ({current_price:.2f}) tinggal ±{min_pips} pips mendekati area {z['type']} {tf_label} ({z['low']:.2f} - {z['high']:.2f}).\n"
                    f"⚡ Siapkan MT4/MT5 dan pantau konfirmasi M5!",
                    silent=False,
                )
                return


def maybe_send_daily_vip_briefings(state: dict, now_dt: datetime, wib_now: str, spot_price: float, dxy_status: str):
    meta = state["meta"]
    today_str = now_dt.strftime("%Y-%m-%d")

    if now_dt.hour == 13 and now_dt.minute < 15 and meta.get("last_outlook_date") != today_str:
        meta["last_outlook_date"] = today_str
        send_telegram_msg(
            f"☀️ VIP MORNING BRIEFING & LONDON OUTLOOK\n"
            f"🗓️ {wib_now} WIB | 💰 Spot XAUUSD: {spot_price:.2f}\n"
            f"🌐 {dxy_status}\n\n"
            f"📋 ATURAN EKSEKUSI HARI INI:\n"
            f"• Mode Eksekusi: Agresif (Hingga {MAX_CONCURRENT_SIGNALS} posisi aktif bersamaan)\n"
            f"• Risiko Terukur: {RISK_PERCENT}% per trade (Modal ${ACCOUNT_BALANCE:.0f})\n"
            f"• Fokus Sesi: Sapuan Likuiditas Asia (14:00 WIB) & Ekspansi New York (19:30 WIB)\n"
            f"🔔 Aktifkan notifikasi grup—sinyal akan otomatis di-reply saat TP1/BEP tercapai!",
            silent=False,
        )

    if now_dt.hour == 23 and 30 <= now_dt.minute < 45 and meta.get("last_recap_date") != today_str:
        meta["last_recap_date"] = today_str
        today_closed = [
            s for s in state["signals"] if s.get("date") == today_str and s.get("status") in ("WIN", "LOSS")
        ]
        if not today_closed:
            recap_body = "Tidak ada posisi yang tutup hari ini."
            net_pips = 0
        else:
            lines = []
            net_pips = 0
            for idx, s in enumerate(today_closed, 1):
                pips = int(s.get("pips", 0))
                net_pips += pips
                icon = "✅" if pips > 0 else "❌"
                lines.append(f"{idx}️⃣ {s.get('direction')} @ {s.get('entry1')} ➔ {s.get('result_note')} {icon}")
            recap_body = "\n".join(lines)

        send_telegram_msg(
            f"📊 REKAP SINYAL VIP XAUUSD HARI INI\n"
            f"🗓️ {now_dt.strftime('%d %b %Y')}\n\n"
            f"{recap_body}\n\n"
            f"🏆 NET PROFIT HARI INI: {net_pips:+d} PIPS\n"
            f"😴 Istirahat & jaga psikologi—radar lanjut memantau otomatis besok!",
            silent=False,
        )


def get_market_data(tv: TradingViewClient):
    market_summary = []
    dfs = {}
    current_price = None
    data_source = "TradingView (WebSocket)"

    for tf in TIMEFRAMES:
        df, src = fetch_tv_hist(tv, "XAUUSD", XAU_EXCHANGES, tf["tv_res"], tf["limit"])
        if df is None or df.empty:
            market_summary.append(f"=== TIMEFRAME {tf['label']} ===\nData tidak tersedia.\n")
            continue

        data_source = src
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
            f"FVG Terdeteksi: {fvg_str}\n"
            + "\n".join(lines)
            + "\n"
        )
        market_summary.append(block)
        time.sleep(0.5)

    if current_price is None and dfs:
        last_df = list(dfs.values())[-1]
        current_price = round(float(last_df["Close"].iloc[-1]), 2)
    elif current_price is None:
        current_price = 0.0

    return "\n".join(market_summary), dfs, current_price, data_source


def discover_flash_models() -> list[str]:
    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models?key={GEMINI_API_KEY}"
        res = HTTP.get(url, timeout=15).json()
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
    guardrail_ok: bool,
    guardrail_reason: str,
    chart_path: str | None,
) -> str:
    if not GEMINI_API_KEY:
        return "Error: GEMINI_API_KEY belum terpasang di GitHub Secrets."

    guardrail_instruction = (
        "STATUS GUARDRAIL: TERBUKA (Mode Agresif Aktif — segera keluarkan sinyal BUY atau SELL jika ada setup Grade A+ atau Grade B intraday/scalping di H1/M15/M5)."
        if guardrail_ok
        else f"STATUS GUARDRAIL TERKUNCI ({guardrail_reason}) -> WAJIB PUTUSKAN Status Sinyal: WAIT!"
    )

    prompt = f"""
Kamu adalah Head Analyst Channel Sinyal VIP XAUUSD Institusional yang menggabungkan analisa visual chart, SMC 5 Timeframe (D1-M5), dan Debat 3 Agen.
Waktu: {wib_now} WIB | Harga Spot: {current_price}
Makro: {dxy_info} | Sesi: {session_info}
{guardrail_instruction}

MEMORI & WIN RATE VIP:
{memory_summary}

DATA OHLC & FVG 5 TIMEFRAME (D1, H4, H1, M15, M5) DARI TRADINGVIEW:
{market_text}

ATURAN FORMAT VIP:
- Jika menemukan peluang struktur/FVG/OB/Liquidity Sweep di H1, M15, atau M5, keluarkan sinyal BUY atau SELL (baik Grade A+ maupun Grade B intraday/scalping).
- Wajib berikan 2 titik entry (Layer 1 di batas luar POI/FVG atau harga running, Layer 2 di area extreme OB/FVG) dengan jarak wajar ($1.5 - $3.0), 1 titik Stop Loss (SL), serta 3 target (TP1 untuk BEP +30-50 pips, TP2 intraday, TP3 swing).
- Jangan gunakan simbol tabel markdown, backtick, atau tag HTML.

Gunakan format output persis seperti kerangka ini:

👑 XAUUSD VIP INSTITUTIONAL SIGNAL
🕒 {wib_now} WIB | 💰 Spot: {current_price}
🌐 {dxy_info}

1️⃣ PETA STRUKTUR & POI (D1 - M5):
• D1: [BULLISH/BEARISH/SIDEWAYS] | 🎯 POI: [Area harga]
• H4: [BULLISH/BEARISH/SIDEWAYS] | 🎯 POI: [Area harga]
• H1: [BULLISH/BEARISH/SIDEWAYS] | 🎯 POI: [Area harga]
• M15: [BULLISH/BEARISH/SIDEWAYS] | 🎯 POI: [Area harga]
• M5: [BULLISH/BEARISH/SIDEWAYS] | 🎯 POI: [Area harga]

2️⃣ DEBAT INTERNAL AI:
⚔️ Konfluensi Utama: [1-2 kalimat alasan terkuat dari chart & struktur]
🛡️ Peringatan Risiko: [1-2 kalimat risiko liquidity sweep / DXY / sesi]

3️⃣ KEPUTUSAN EKSEKUSI VIP:
📌 Status Sinyal: [BUY / SELL / WAIT]
🏅 Setup Grade: [GRADE A+ / GRADE B / NO SETUP]
🎯 Entry Layer 1: [Angka harga spesifik, misal 3652.50]
🎯 Entry Layer 2: [Angka harga spesifik, misal 3650.00]
🛑 Stop Loss (SL): [Angka harga spesifik, misal 3646.00]
✅ TP1 (Set BEP): [Angka harga spesifik]
✅ TP2 (Target Utama): [Angka harga spesifik]
✅ TP3 (Runner): [Angka harga spesifik]
🧠 Catatan Admin VIP: [2 kalimat instruksi eksekusi & manajemen risiko]
"""

    parts = [{"text": prompt}]
    if chart_path and os.path.exists(chart_path):
        try:
            with open(chart_path, "rb") as img_f:
                b64_img = base64.b64encode(img_f.read()).decode("utf-8")
            parts.append({"inline_data": {"mime_type": "image/png", "data": b64_img}})
        except Exception as e:
            print(f"Gagal lampirkan gambar: {e}")

    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": {"temperature": 0.25},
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
                    resp = HTTP.post(url, json=payload, timeout=55)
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


def extract_vip_order(report_text: str) -> dict | None:
    sig_match = re.search(r"Status Sinyal:\s*(BUY|SELL|WAIT)", report_text, re.IGNORECASE)
    if not sig_match:
        return None
    direction = sig_match.group(1).upper()
    if direction == "WAIT":
        return None

    e1_m = re.search(r"Entry Layer 1:\s*([0-9]+(?:\.[0-9]+)?)", report_text)
    e2_m = re.search(r"Entry Layer 2:\s*([0-9]+(?:\.[0-9]+)?)", report_text)
    sl_m = re.search(r"Stop Loss.*?:\s*([0-9]+(?:\.[0-9]+)?)", report_text)
    tp1_m = re.search(r"TP1.*?:\s*([0-9]+(?:\.[0-9]+)?)", report_text)
    tp2_m = re.search(r"TP2.*?:\s*([0-9]+(?:\.[0-9]+)?)", report_text)
    tp3_m = re.search(r"TP3.*?:\s*([0-9]+(?:\.[0-9]+)?)", report_text)
    grade_m = re.search(r"Setup Grade:\s*(GRADE A\+|GRADE B)", report_text, re.IGNORECASE)
    note_m = re.search(r"Catatan Admin VIP:\s*(.+)", report_text)

    if not (e1_m and sl_m and tp1_m):
        return None

    e1 = float(e1_m.group(1))
    e2 = float(e2_m.group(1)) if e2_m else e1
    sl = float(sl_m.group(1))
    tp1 = float(tp1_m.group(1))
    tp2 = float(tp2_m.group(1)) if tp2_m else tp1
    tp3 = float(tp3_m.group(1)) if tp3_m else tp2

    return {
        "direction": direction,
        "grade": grade_m.group(1).upper() if grade_m else "GRADE B",
        "entry1": e1,
        "entry2": e2,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "tp3": tp3,
        "reason": note_m.group(1).strip()[:140] if note_m else "Multi-TF Confluence",
    }


def is_duplicate_open_signal(signals: list[dict], new_order: dict) -> bool:
    for s in signals:
        if s.get("status") in ("PENDING", "ACTIVE") and s.get("direction") == new_order["direction"]:
            if abs(float(s.get("entry1", 0)) - new_order["entry1"]) < 2.5:
                return True
    return False


if __name__ == "__main__":
    now_dt = datetime.now(ZoneInfo("Asia/Jakarta"))
    wib_time = now_dt.strftime("%d %b %Y %H:%M")
    today_date = now_dt.strftime("%Y-%m-%d")

    tv_client = TradingViewClient()
    market_data_text, dfs_map, spot_price, source_used = get_market_data(tv_client)
    dxy_status = get_dxy_context(tv_client)
    session_status = get_session_context(now_dt)

    # 1. Load state & kelola sinyal VIP aktif
    bot_state = load_state()
    mem_summary = manage_live_vip_signals(bot_state, dfs_map.get("M5"), spot_price, wib_time)

    # 2. Cek Briefing Pagi (13:00 WIB) & Rekap Pips Malam (23:30 WIB)
    maybe_send_daily_vip_briefings(bot_state, now_dt, wib_time, spot_price, dxy_status)

    # 3. Cek Pre-Alert Watchlist jika harga mendekati area FVG H1/M15
    check_prealert_proximity(bot_state, dfs_map, spot_price, wib_time)

    # 4. Cek Guardrail Mode Agresif
    can_signal, guardrail_msg = check_guardrails(bot_state, now_dt)

    # 5. Render chart H1 & M15 + jalankan analisa AI
    rendered_chart = generate_smc_chart(dfs_map, wib_time, spot_price)
    analysis_report = analyze_with_gemini(
        market_data_text,
        spot_price,
        wib_time,
        dxy_status,
        session_status,
        mem_summary,
        can_signal,
        guardrail_msg,
        rendered_chart,
    )

    parsed_order = extract_vip_order(analysis_report) if can_signal else None
    is_wait = parsed_order is None

    lot_block = ""
    if parsed_order:
        avg_e = round((parsed_order["entry1"] + parsed_order["entry2"]) / 2.0, 2)
        total_lot, layer_lot = calc_lot_size(avg_e, parsed_order["sl"])
        sl_pips = calc_pips(avg_e, parsed_order["sl"])
        tp1_pips = calc_pips(avg_e, parsed_order["tp1"])
        tp2_pips = calc_pips(avg_e, parsed_order["tp2"])
        lot_block = (
            f"\n💼 KALKULATOR LOT VIP (Modal ${ACCOUNT_BALANCE:.0f} | Risk {RISK_PERCENT}%):\n"
            f"• Total Lot: {total_lot:.2f} Lot ({layer_lot:.2f} Layer 1 + {layer_lot:.2f} Layer 2)\n"
            f"• Jarak SL: {sl_pips} Pips | Potensi TP1: +{tp1_pips} Pips | TP2: +{tp2_pips} Pips\n"
        )

    final_message = (
        f"{analysis_report}"
        f"{lot_block}\n"
        f"📊 {mem_summary.splitlines()[0]}\n"
        f"📡 Sumber: {source_used}"
    )
    chart_caption = f"📊 VIP SMC Chart (H1 & M15) | {wib_time} WIB | Spot: {spot_price}\n{dxy_status}"

    send_telegram_photo(rendered_chart, chart_caption, silent=is_wait)
    sent_msg_id = send_telegram_msg(final_message, silent=is_wait)

    if parsed_order and sent_msg_id and not is_duplicate_open_signal(bot_state["signals"], parsed_order):
        bot_state["signals"].append(
            {
                "date": today_date,
                "time": wib_time,
                "message_id": sent_msg_id,
                "status": "PENDING",
                "direction": parsed_order["direction"],
                "grade": parsed_order["grade"],
                "entry1": parsed_order["entry1"],
                "entry2": parsed_order["entry2"],
                "sl": parsed_order["sl"],
                "tp1": parsed_order["tp1"],
                "tp2": parsed_order["tp2"],
                "tp3": parsed_order["tp3"],
                "entry1_filled": False,
                "entry2_filled": False,
                "tp1_hit": False,
                "tp2_hit": False,
                "tp3_hit": False,
                "pips": 0,
                "reason": parsed_order["reason"],
            }
        )

    save_state(bot_state)
    print(final_message)