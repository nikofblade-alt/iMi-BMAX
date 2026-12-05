import os
import json
import math
import re
import time
import hmac
import hashlib
import sqlite3
import asyncio
import logging
from datetime import datetime
from urllib.parse import parse_qsl
from aiohttp import web
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.ext import Application, CommandHandler, ContextTypes
import trend
from po_live import POLive, POError, parse_ssid
try:
    from po_live import AssetError
except ImportError:
    class AssetError(POError):
        pass
import community
import secretbox

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[__import__("logging.handlers").handlers.RotatingFileHandler("bot.log", maxBytes=1_000_000, backupCount=2), logging.StreamHandler()]
)
logger = logging.getLogger(__name__)
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)

TG_TOKEN = os.getenv("TG_TOKEN", "")
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://xxx.up.railway.app")
DB_PATH = os.getenv("DB_PATH", "imi.db")
ADMIN_IDS = [int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()]
PORT = int(os.getenv("PORT", "8080"))
GAIN_NOTIFY = os.getenv("GAIN_NOTIFY", "1") != "0"
DAILY_RECAP_HOUR = int(os.getenv("DAILY_RECAP_HOUR", "21"))
BOT_USERNAME = ""

def is_admin(uid):
    return uid in ADMIN_IDS

REF_LINK = "https://u3.shortink.io/register?utm_campaign=873648&utm_source=affiliate&utm_medium=sr&a=SvDENKgyK8gU3U&al=1811306&ac=myzimindoza&cid=991602&code=MYZIMIND"

PAIR_CANDIDATES = {
    "dev": [
        ("EUR/USD OTC", ["EURUSD_otc"], 92, True),
        ("GBP/USD OTC", ["GBPUSD_otc"], 84, True),
        ("USD/JPY OTC", ["USDJPY_otc"], 85, True),
        ("AUD/CAD OTC", ["AUDCAD_otc"], 92, False),
        ("GBP/JPY OTC", ["GBPJPY_otc"], 92, False),
        ("AUD/CHF OTC", ["AUDCHF_otc"], 86, False),
        ("GBP/AUD OTC", ["GBPAUD_otc"], 84, False),
        ("CAD/JPY OTC", ["CADJPY_otc"], 81, False),
        ("EUR/TRY OTC", ["EURTRY_otc"], 92, False),
        ("USD/RUB OTC", ["USDRUB_otc"], 84, False),
        ("USD/BRL OTC", ["USDBRL_otc"], 92, False),
        ("AED/CNY OTC", ["AEDCNY_otc"], 92, False),
    ],
    "cry": [
        ("Bitcoin OTC", ["BTCUSD_otc"], 80, True),
        ("BNB OTC", ["BNBUSD_otc", "BNB_otc"], 92, False),
        ("Polkadot OTC", ["DOTUSD_otc", "Polkadot_otc"], 92, False),
        ("Litecoin OTC", ["LTCUSD_otc", "Litecoin_otc"], 92, False),
        ("Solana OTC", ["SOLUSD_otc", "Solana_otc"], 92, False),
        ("Chainlink OTC", ["LINKUSD_otc", "Chainlink_otc"], 92, False),
        ("Brent Oil OTC", ["UKBrent_otc", "Brent_otc"], 80, False),
        ("Gold OTC", ["XAUUSD_otc", "Gold_otc"], 80, False),
        ("WTI Crude Oil OTC", ["USCrude_otc", "WTI_otc"], 80, False),
        ("Ethereum OTC", ["ETHUSD_otc"], 78, False),
    ],
    "act": [
        ("Facebook OTC", ["FB_otc", "META_otc", "Facebook_otc"], 92, False),
        ("Microsoft OTC", ["MSFT_otc", "Microsoft_otc"], 92, False),
        ("Tesla OTC", ["TSLA_otc", "Tesla_otc"], 92, False),
        ("AMD OTC", ["AMD_otc"], 92, False),
        ("Coinbase OTC", ["COIN_otc", "Coinbase_otc"], 92, False),
        ("VISA OTC", ["V_otc", "VISA_otc"], 92, False),
        ("Johnson & Johnson OTC", ["JNJ_otc", "Johnson_Johnson_otc"], 89, False),
        ("Cisco OTC", ["CSCO_otc", "Cisco_otc"], 88, False),
        ("Alibaba OTC", ["BABA_otc", "Alibaba_otc"], 88, False),
        ("Apple OTC", ["AAPL_otc", "Apple_otc"], 86, False),
        ("Intel OTC", ["INTC_otc", "Intel_otc"], 86, False),
    ],
}
PROVISIONAL_PAY = 85
EXTRA_CANDIDATES = {
    "dev": [
        ("EUR/GBP OTC", ["EURGBP_otc"]), ("EUR/JPY OTC", ["EURJPY_otc"]), ("EUR/CHF OTC", ["EURCHF_otc"]),
        ("EUR/AUD OTC", ["EURAUD_otc"]), ("AUD/USD OTC", ["AUDUSD_otc"]), ("USD/CAD OTC", ["USDCAD_otc"]),
        ("USD/CHF OTC", ["USDCHF_otc"]), ("NZD/USD OTC", ["NZDUSD_otc"]), ("CHF/JPY OTC", ["CHFJPY_otc"]),
        ("AUD/JPY OTC", ["AUDJPY_otc"]), ("NZD/JPY OTC", ["NZDJPY_otc"]), ("CAD/CHF OTC", ["CADCHF_otc"]),
        ("USD/INR OTC", ["USDINR_otc"]), ("USD/MXN OTC", ["USDMXN_otc"]),
        ("EUR/NZD OTC", ["EURNZD_otc"]), ("JOD/CNY OTC", ["JODCNY_otc"]), ("NGN/USD OTC", ["NGNUSD_otc"]),
        ("OMR/CNY OTC", ["OMRCNY_otc"]), ("SAR/CNY OTC", ["SARCNY_otc"]), ("USD/COP OTC", ["USDCOP_otc"]),
        ("MAD/USD OTC", ["MADUSD_otc"]),
    ],
    "cry": [
        ("Ripple OTC", ["XRPUSD_otc", "Ripple_otc"]), ("Cardano OTC", ["ADAUSD_otc", "Cardano_otc"]),
        ("Dogecoin OTC", ["DOGEUSD_otc", "Dogecoin_otc"]), ("Avalanche OTC", ["AVAXUSD_otc", "Avalanche_otc"]),
        ("TRON OTC", ["TRXUSD_otc", "TRON_otc"]), ("Toncoin OTC", ["TONUSD_otc", "Toncoin_otc"]),
        ("Silver OTC", ["XAGUSD_otc", "Silver_otc"]), ("Natural Gas OTC", ["NGAS_otc", "Natural_Gas_otc"]),
    ],
    "act": [
        ("Amazon OTC", ["AMZN_otc", "Amazon_otc"]), ("Google OTC", ["GOOGL_otc", "Google_otc"]),
        ("Netflix OTC", ["NFLX_otc", "Netflix_otc"]), ("Boeing OTC", ["BA_otc", "Boeing_otc"]),
        ("McDonald's OTC", ["MCD_otc", "McDonalds_otc"]), ("Pfizer OTC", ["PFE_otc", "Pfizer_otc"]),
        ("American Express OTC", ["AXP_otc", "American_Express_otc"]), ("Citigroup OTC", ["C_otc", "Citigroup_otc"]),
    ],
}
for _g, _items in EXTRA_CANDIDATES.items():
    PAIR_CANDIDATES[_g] += [(n, a, PROVISIONAL_PAY, False) for n, a in _items]
PAIRS_PER_GROUP = 40
_EXTRA_NAMES = {n for _items in EXTRA_CANDIDATES.values() for n, _a in _items}
PAY_MIN, PAY_MAX = 80.0, 92.0
MENTOR_CONTACT = os.environ.get("MENTOR_CONTACT", "nikofblade").lstrip("@")
PAIR_LIVE_PAY: dict = {}

def _norm_code(x) -> str:
    return re.sub(r"[^a-z0-9]", "", str(x).lower())

def _sdk_codes():
    try:
        from pocket_option.models import Asset
        table = {}
        for a in Asset:
            val = str(getattr(a, "value", a))
            table[_norm_code(val)] = val
            table.setdefault(_norm_code(getattr(a, "name", val)), val)
        return table
    except Exception as exc:
        logger.warning("Liste des paires du SDK indisponible : %s", exc)
        return None

def build_pairs() -> list:
    codes = _sdk_codes()
    pairs = []
    for group, cands in PAIR_CANDIDATES.items():
        found = []
        for name, aliases, pay, verified in cands:
            code = aliases[0] if codes is None else next((codes[_norm_code(a)] for a in aliases if _norm_code(a) in codes), None)
            if not code:
                continue
            found.append({"n": name, "sdk": code, "g": group, "pay": pay, "verified": verified, "prov": (pay == PROVISIONAL_PAY and not verified and name in _EXTRA_NAMES)})
        if not found:
            found = [{"n": n, "sdk": a[0], "g": group, "pay": p, "verified": v, "prov": (n in _EXTRA_NAMES)} for n, a, p, v in cands]
        pairs += found
    return pairs

DEFAULT_PAIRS = build_pairs()
trend.TRACKER.register([p["sdk"] for p in DEFAULT_PAIRS])

HIDDEN: dict = {}
HIDE_TEMP_SECONDS = 6 * 3600

def hide_pair(sdk: str, permanent: bool, reason: str):
    until = 4102444800.0 if permanent else time.time() + HIDE_TEMP_SECONDS
    HIDDEN[sdk] = until
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.execute("INSERT OR REPLACE INTO hidden_pairs (sdk, until, reason) VALUES (?, ?, ?)", (sdk, until, reason[:200]))
        conn.commit(); conn.close()
    except Exception:
        pass

def unhide_pair(sdk: str):
    if HIDDEN.pop(sdk, None) is None:
        return
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.execute("DELETE FROM hidden_pairs WHERE sdk=?", (sdk,))
        conn.commit(); conn.close()
    except Exception:
        pass

def current_pay(p) -> float:
    live = trend.TRACKER.get_payout(p["sdk"])
    return live if live else PAIR_LIVE_PAY.get(p["sdk"], p["pay"])

def pay_in_band(p) -> bool:
    live = trend.TRACKER.get_payout(p["sdk"]) or PAIR_LIVE_PAY.get(p["sdk"])
    if live is None:
        if p.get("prov"):
            return False
        live = p["pay"]
    return PAY_MIN <= live <= PAY_MAX

_PP = {"t": 0.0, "v": []}

def pairs_payload() -> list:
    """Mémorisé 3 s : l'analyse de toutes les paires ne se refait plus à chaque requête."""
    if time.time() - _PP["t"] > 3:
        _PP["v"], _PP["t"] = _pairs_payload_raw(), time.time()
    return _PP["v"]

def _pairs_payload_raw() -> list:
    now, count, out = time.time(), {}, []
    for p in DEFAULT_PAIRS:
        hid = HIDDEN.get(p["sdk"], 0) > now
        if not hid:
            count[p["g"]] = count.get(p["g"], 0) + 1
            hid = count[p["g"]] > PAIRS_PER_GROUP
        try:
            tr = trend.SCALP.analyze(p["sdk"]) if not hid else {"d": "none", "s": 0}
        except Exception:
            tr = {"d": "none", "s": 0}
        out.append(dict(p, pay=current_pay(p), hide=hid, band=pay_in_band(p),
                        trend={"d": tr["d"], "s": tr["s"]}))
    return out

PAYOUT = 0.85
MAX_STAKE = 20000.0
BASE_LOCK_STAKE = 10.0
BASE_LOCK_BALANCE = 1000.0
MIN_STAKE = 1.0

def martingale_stake(base: float, series_loss: float, payout: float, balance=None) -> float:
    p = max(payout, 0.5)
    if series_loss <= 0:
        stake = base
    elif base >= 5:
        stake = math.ceil((base + series_loss / p) * 100) / 100
    else:
        stake = round((series_loss + base * (p + 0.007)) / p, 2)
    stake = min(max(MIN_STAKE, stake), MAX_STAKE)
    if balance is not None and stake > balance:
        stake = math.floor(balance * 100) / 100
    return stake

def init_db():
    db_dir = os.path.dirname(DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""CREATE TABLE IF NOT EXISTS users (
        uid INTEGER PRIMARY KEY,
        name TEXT,
        username TEXT,
        blocked INTEGER DEFAULT 0,
        affiliate_verified INTEGER DEFAULT 0,
        po_aff_id TEXT DEFAULT '',
        po_ssid TEXT DEFAULT '',
        po_uid TEXT DEFAULT '',
        ssid_updated_at REAL DEFAULT 0,
        ssid_warned INTEGER DEFAULT 0,
        bal_demo REAL,
        bal_real REAL,
        hist_demo TEXT DEFAULT '[]',
        hist_real TEXT DEFAULT '[]'
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS trades (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        uid INTEGER,
        mode TEXT,
        pair TEXT,
        dir TEXT,
        stake REAL,
        pnl REAL,
        st TEXT,
        ts REAL
    )""")
    c.execute("CREATE TABLE IF NOT EXISTS hidden_pairs (sdk TEXT PRIMARY KEY, until REAL, reason TEXT)")
    for sdk, until in c.execute("SELECT sdk, until FROM hidden_pairs").fetchall():
        if (until or 0) > time.time():
            HIDDEN[sdk] = until
    conn.commit()
    conn.close()
    community.init(DB_PATH)
    secretbox.init(DB_PATH)
    secretbox.migrate(DB_PATH)

USER_SESSIONS = {}
PENDING_NOTIFY = []
TG_APP = None

async def notify_user(uid: int, text: str):
    if TG_APP is None:
        return
    try:
        await TG_APP.bot.send_message(chat_id=uid, text=text)
    except Exception:
        pass

async def pending_notify_loop():
    while True:
        try:
            while PENDING_NOTIFY:
                uid, name, username = PENDING_NOTIFY.pop(0)
                txt = "🆕 Nouvelle inscription à valider : %s%s\n\nOuvre l'app → Admin → « Inscriptions à valider »." % (name or uid, (" (@%s)" % username) if username else "")
                for a in ADMIN_IDS:
                    await notify_user(a, txt)
        except Exception:
            pass
        await asyncio.sleep(5)

SSID_COLS = {"demo": "po_ssid_demo", "real": "po_ssid_real"}

def conn_flags(ssids: dict) -> dict:
    ok = bool(ssids.get("demo") or ssids.get("real"))   # un SSID suffit à ouvrir l'autre compte
    return {"demo": ok, "real": ok}

def save_ssid(uid: int, acct: str, raw: str):
    conn = sqlite3.connect(DB_PATH)
    conn.execute("UPDATE users SET %s=? WHERE uid=?" % SSID_COLS[acct], (secretbox.encrypt(raw) if raw else "", uid))
    conn.commit(); conn.close()

def get_session(uid: int, name: str = "Trader", username: str = ""):
    if uid not in USER_SESSIONS:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("INSERT OR IGNORE INTO users (uid, name, username, approved) VALUES (?, ?, ?, ?)", (uid, name, username, 1 if is_admin(uid) else 0))
        if c.rowcount == 1 and not is_admin(uid):
            PENDING_NOTIFY.append((uid, name, username))
        conn.commit()
        c.execute("SELECT name, username, blocked, affiliate_verified, po_aff_id, po_ssid, po_uid, ssid_updated_at, ssid_warned, bal_demo, bal_real, hist_demo, hist_real, notice_ack, approved, po_ssid_demo, po_ssid_real FROM users WHERE uid=?", (uid,))
        row = c.fetchone()
        conn.close()

        ssids = {"demo": secretbox.decrypt(row[15] or ""), "real": secretbox.decrypt(row[16] or "")}
        legacy = secretbox.decrypt(row[5] or "")
        if legacy and not ssids["demo"] and not ssids["real"]:
            try:
                ssids["demo" if int(json.loads(legacy).get("isDemo", 1)) else "real"] = legacy
            except Exception:
                pass
        USER_SESSIONS[uid] = {
            "uid": uid, "name": row[0] or name, "username": row[1] or username,
            "blocked": bool(row[2]), "affiliate_verified": bool(row[3]), "po_aff_id": row[4] or "",
            "po_ssid": secretbox.decrypt(row[5] or ""),
            "po_uid": row[6] or "", "ssid_updated_at": row[7] or 0.0, "ssid_warned": bool(row[8]),
            "bal": {"demo": row[9], "real": row[10]}, "hist": {"demo": json.loads(row[11] or "[]"), "real": json.loads(row[12] or "[]")},
            "conn": conn_flags(ssids), "ssids": ssids, "notice_ack": bool(row[13]), "alerts": community.get_alerts(DB_PATH, uid),
            "approved": bool(row[14]) or is_admin(uid), "po": None, "mode": "demo", "p": 0, "dir": "call",
            "base": 1.0, "dur": 5, "goal": 5.0, "running": False, "paused": False, "pause_req": False, "stopped": False,
            "placed": 0, "next": 1.0, "net": 0.0, "trades": [], "err": "", "task": None,
        }
    return USER_SESSIONS[uid]

def verify_init_data(init_data: str) -> dict:
    if not init_data or not TG_TOKEN:
        return {}
    parsed = dict(parse_qsl(init_data))
    hash_val = parsed.pop("hash", None)
    if not hash_val:
        return {}
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
    secret_key = hmac.new(b"WebAppData", TG_TOKEN.encode(), hashlib.sha256).digest()
    calc_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    if hmac.compare_digest(calc_hash, hash_val):
        try:
            if time.time() - int(parsed.get("auth_date", "0")) > 7 * 86400:
                return {}
        except ValueError:
            return {}
        return json.loads(parsed.get("user", "{}"))
    return {}

def is_validated(s: dict) -> bool:
    return bool(s["affiliate_verified"]) or is_admin(s["uid"])

def build_state_payload(s: dict) -> dict:
    uid = s["uid"]
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()

    tr = {"demo": {"w": 0, "l": 0, "n": 0.0}, "real": {"w": 0, "l": 0, "n": 0.0}}
    c.execute("SELECT mode, st, SUM(pnl), COUNT(*) FROM trades WHERE uid=? GROUP BY mode, st", (uid,))
    for mode, st, sum_pnl, cnt in c.fetchall():
        if mode in tr:
            if st == "win": tr[mode]["w"] += cnt
            elif st == "loss": tr[mode]["l"] += cnt
            tr[mode]["n"] += (sum_pnl or 0.0)

    pstats = {}
    c.execute("SELECT pair, st, SUM(pnl), COUNT(*) FROM trades WHERE uid=? AND mode=? GROUP BY pair, st", (uid, s["mode"]))
    for pair, st, sum_pnl, cnt in c.fetchall():
        if pair not in pstats: pstats[pair] = {"w": 0, "l": 0, "n": 0.0}
        if st == "win": pstats[pair]["w"] += cnt
        elif st == "loss": pstats[pair]["l"] += cnt
        pstats[pair]["n"] += (sum_pnl or 0.0)
    conn.close()

    return {
        "uid": uid, "name": s["name"], "alias": (s["name"] or "User")[:2] + "***",
        "is_admin": is_admin(uid), "pending_count": (len(community.pending_users(DB_PATH)) if is_admin(uid) else 0),
        "affiliate_verified": s["affiliate_verified"], "po_aff_id": s["po_aff_id"],
        "mode": s["mode"], "real_ok": True, "conn": s["conn"], "bal": s["bal"], "hist": s["hist"], "tr": tr,
        "pairs": pairs_payload(), "end_reason": s.get("end_reason", ""), "pstats": pstats, "p": s["p"], "dir": s["dir"], "base": s["base"],
        "dur": s["dur"], "goal": s["goal"], "running": s["running"], "paused": s["paused"], "pause_req": s["pause_req"], "stopped": s["stopped"],
        "placed": s["placed"], "next": s["next"], "net": s["net"], "trades": s["trades"], "err": s["err"],
        "validated": is_validated(s),
        "settings": {**community.get_settings(DB_PATH), "open": community.fmt_min(community.get_settings(DB_PATH)["open_min"]), "close": community.fmt_min(community.get_settings(DB_PATH)["close_min"])},
        "limit": community.daily_limit(DB_PATH, uid),
        "ref": community.referral_info(DB_PATH, uid, BOT_USERNAME),
        "gate": dict(zip(("ok", "reason"), community.trading_gate(DB_PATH, uid))),
        "notice_ack": s["notice_ack"], "alerts": s.get("alerts", False),
        "signal": top_signal(), "ssid": {"demo": bool(s["ssids"]["demo"]), "real": bool(s["ssids"]["real"])},
    }

async def monthly_summary_loop(tg_app):
    while True:
        try:
            await asyncio.sleep(3600)
            if not tg_app:
                continue
            t0, t1, label = community.month_bounds(-1)
            this_key = community.month_bounds(0)[2]
            conn = sqlite3.connect(DB_PATH)
            row = conn.execute("SELECT value FROM settings WHERE key='monthly_sent'").fetchone()
            if row is None:
                conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('monthly_sent', ?)", (this_key,))
                conn.commit(); conn.close()
                continue
            if row[0] == this_key:
                conn.close()
                continue
            uids = [r[0] for r in conn.execute("SELECT DISTINCT uid FROM trades WHERE ts>=? AND ts<?", (t0, t1)).fetchall()]
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('monthly_sent', ?)", (this_key,))
            conn.commit(); conn.close()
            for uid in uids:
                lines = []
                for mode, nm in (("real", "Compte réel"), ("demo", "Compte démo")):
                    m = community.month_summary(DB_PATH, uid, mode, -1)
                    if m["trades"]:
                        sign = "+" if m["net"] >= 0 else "-"
                        lines.append("%s : %d trades, %d victoires, %d pertes, résultat %s$%.2f\n%s" % (nm, m["trades"], m["wins"], m["losses"], sign, abs(m["net"]), m["verdict"]))
                if not lines:
                    continue
                try:
                    kb = InlineKeyboardMarkup([[InlineKeyboardButton("Ouvrir iMi BMAX", web_app=WebAppInfo(url=WEBAPP_URL))]])
                    await tg_app.bot.send_message(chat_id=uid, text="📊 Bilan iMi BMAX de %s\n\n%s" % (label, "\n\n".join(lines)), reply_markup=kb)
                except Exception:
                    pass
                await asyncio.sleep(0.1)
        except Exception:
            pass

def first_name(name: str) -> str:
    n = (name or "").strip().split(" ")[0]
    return n or "Trader"

def _acct_label(mode: str) -> str:
    return "compte réel" if mode == "real" else "compte démo"

def _money(v: float) -> str:
    return "%s$%.2f" % ("+" if v >= 0 else "-", abs(v))

async def notify_session_gain(s: dict):
    if not GAIN_NOTIFY or TG_APP is None or s.get("net", 0.0) <= 0:
        return
    mode = s["mode"]
    day = community.day_summary(DB_PATH, s["uid"], mode)
    text = ("🎉 Félicitations %s !\n\nTu viens d'encaisser %s sur cette séance (%s).\n"
            "Total du jour : %s · %d victoire(s), %d perte(s).\n\nContinue avec discipline, tu avances bien. 💪") % (
        first_name(s["name"]), _money(s["net"]), _acct_label(mode), _money(day["net"]), day["wins"], day["losses"])
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("Ouvrir iMi BMAX", web_app=WebAppInfo(url=WEBAPP_URL))]])
    try:
        await TG_APP.bot.send_message(chat_id=s["uid"], text=text, reply_markup=kb)
    except Exception:
        pass

async def daily_recap_loop(tg_app):
    while True:
        try:
            await asyncio.sleep(120)
            if not tg_app or not GAIN_NOTIFY:
                continue
            now = datetime.now(community.TZ)
            if now.hour < DAILY_RECAP_HOUR:
                continue
            today = now.strftime("%Y-%m-%d")
            conn = sqlite3.connect(DB_PATH)
            row = conn.execute("SELECT value FROM settings WHERE key='recap_sent'").fetchone()
            if row and row[0] == today:
                conn.close()
                continue
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('recap_sent', ?)", (today,))
            conn.commit(); conn.close()
            for uid, name in community.day_recap_users(DB_PATH):
                lines = []
                for mode in ("real", "demo"):
                    d = community.day_summary(DB_PATH, uid, mode)
                    if d["trades"] and d["net"] > 0:
                        lines.append("%s : %s · %d victoire(s), %d perte(s)" % (_acct_label(mode).capitalize(), _money(d["net"]), d["wins"], d["losses"]))
                if not lines:
                    continue
                text = "🏆 Bravo %s !\n\nVoici les gains que tu as encaissés aujourd'hui :\n%s\n\nFélicitations pour ta journée, repose-toi et reviens demain avec la même discipline. 🌙" % (first_name(name), "\n".join(lines))
                try:
                    kb = InlineKeyboardMarkup([[InlineKeyboardButton("Ouvrir iMi BMAX", web_app=WebAppInfo(url=WEBAPP_URL))]])
                    await tg_app.bot.send_message(chat_id=uid, text=text, reply_markup=kb)
                except Exception:
                    pass
                await asyncio.sleep(0.1)
        except Exception:
            pass

def _pair_index(sdk: str) -> int:
    for i, p in enumerate(DEFAULT_PAIRS):
        if p["sdk"] == sdk:
            return i
    return -1

def _sig_view(g: dict) -> dict:
    return {"i": _pair_index(g["sdk"]), "name": g["name"], "d": g["d"], "s": g["s"], "tf": g.get("tf"), "legs": g.get("legs"),
            "ext": bool(g.get("ext")), "age": int(time.time() - g.get("since", time.time()))}

def top_signal(engine=None):
    try:
        live = (engine or trend.SIGNALS_5S).live_list(1)
        return _sig_view(live[0]) if live else None
    except Exception:
        return None

ALERT_LAST: dict = {}
ALERT_DAY: dict = {}
ALERT_GAP = 30
ALERT_MAX_DAY = 60

async def send_signal_alerts(sig: dict, kind: str = "five"):
    if TG_APP is None:
        return
    uids = community.alert_users(DB_PATH)
    if not uids:
        return
    up = sig["d"] == "up"
    text = "🔔 Signal 5 s · %s\n%s %s · %d %%" % (sig["name"], "▲" if up else "▼", "Haussier" if up else "Baissier", sig["s"])
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("Aller au bouton Lancer", web_app=WebAppInfo(url=WEBAPP_URL + ("&" if "?" in WEBAPP_URL else "?") + "go=1"))]])
    today = time.strftime("%Y-%m-%d")
    now = time.time()
    for uid in uids:
        day, cnt = ALERT_DAY.get(uid, (today, 0))
        if day != today:
            cnt = 0
        if now - ALERT_LAST.get(uid, 0) < ALERT_GAP or cnt >= ALERT_MAX_DAY:
            continue
        ALERT_LAST[uid] = now
        ALERT_DAY[uid] = (today, cnt + 1)
        try:
            await TG_APP.bot.send_message(chat_id=uid, text=text, reply_markup=kb)
        except Exception as exc:
            logger.info("Alerte non envoyée à %s : %s", uid, exc)
        await asyncio.sleep(0.05)

def evaluate_signals():
    """5 s après chaque signal : le prix a-t-il bougé dans le sens annoncé ? (mesure honnête, indépendante de tes trades)"""
    for sid, ts, sdk, direction, price in community.signals_to_check(DB_PATH, 5, 60, kind="five"):
        after = trend.TRACKER.price_at(sdk, ts + 5, tolerance=2.0)
        if after is None or not price:
            continue
        hit = -1 if after == price else (1 if ((after > price) == (direction == "up")) else 0)
        community.set_signal_result(DB_PATH, sid, after, hit)

async def signal_loop():
    await asyncio.sleep(20)
    while True:
        try:
            pairs = [(p["sdk"], p["n"]) for p in pairs_payload() if not p["hide"] and p["band"]]
            for sig in trend.SIGNALS_5S.step(pairs):
                community.add_signal(DB_PATH, sig["ts"], sig["sdk"], sig["name"], sig["d"], sig["s"], sig.get("price"), "five")
                await send_signal_alerts(sig, "five")
            evaluate_signals()
        except Exception:
            logger.exception("Erreur dans la boucle des signaux")
        await asyncio.sleep(1)

async def handle_signals(request: web.Request):
    s = await get_user_from_request(request)
    out = {"live": [_sig_view(g) for g in trend.SIGNALS_5S.live_list(5)], "recent": community.recent_signals(DB_PATH, 8, "five"),
           "stats": community.signal_stats(DB_PATH, 30, "five")}
    out["alerts"] = s.get("alerts", False)
    return web.json_response(out)

async def ssid_watchdog_loop(tg_app):
    SSID_MAX_AGE = 20 * 3600
    while True:
        try:
            now = time.time()
            conn = sqlite3.connect(DB_PATH)
            c = conn.cursor()
            c.execute("SELECT uid, name, ssid_updated_at FROM users WHERE po_ssid != '' AND ssid_warned = 0")
            for uid, name, updated_at in c.fetchall():
                if updated_at > 0 and (now - updated_at) >= SSID_MAX_AGE:
                    if tg_app:
                        try:
                            kb = InlineKeyboardMarkup([[InlineKeyboardButton("Actualiser ma session iMi BMAX", web_app=WebAppInfo(url=WEBAPP_URL))]])
                            await tg_app.bot.send_message(
                                chat_id=uid,
                                text=f"🤖 Alerte iMi BMAX : Bonjour {name}, ta session Pocket Option (SSID) approche de son renouvellement automatique. Reviens brièvement sur l'application pour maintenir ta connexion active sans devoir retaper tes identifiants.",
                                reply_markup=kb
                            )
                        except Exception:
                            pass
                    conn.execute("UPDATE users SET ssid_warned = 1 WHERE uid = ?", (uid,))
                    if uid in USER_SESSIONS:
                        USER_SESSIONS[uid]["ssid_warned"] = True
            conn.commit()
            conn.close()
        except Exception:
            pass
        await asyncio.sleep(300)

async def trading_loop(s: dict):
    uid = s["uid"]
    series_loss = 0.0
    errors = 0
    s["end_reason"] = ""
    s["next"] = s["base"]
    s["net"] = 0.0
    s["placed"] = 0
    s["trades"] = []
    s["err"] = ""
    goal = s["goal"]   # objectif figé au lancement

    try:
        while not s["stopped"]:
            if s["net"] >= goal - 1e-9:
                s["end_reason"] = "Objectif de $%.2f atteint : séance terminée." % goal
                break
            if s["paused"]:
                await asyncio.sleep(0.5)
                continue
            if s["pause_req"]:
                s["paused"] = True
                s["pause_req"] = False
                continue

            ok, reason = community.trading_gate(DB_PATH, uid)
            if not ok:
                s["err"] = reason
                break

            idx = s["placed"] + 1
            stake = round(s["next"], 2)
            pair_obj = DEFAULT_PAIRS[s["p"]]
            dur = s["dur"]
            direction = s["dir"]

            trade_rec = {"i": idx, "st": "open", "stake": stake, "pnl": 0.0, "end": time.time() + dur}
            s["trades"].append(trade_rec)
            s["placed"] = idx

            try:
                status, pnl, new_bal = await s["po"].trade(pair_obj["sdk"], direction, stake, dur)
            except AssetError as exc:
                s["trades"].remove(trade_rec)
                s["placed"] = idx - 1
                hide_pair(pair_obj["sdk"], str(exc).startswith("Actif inconnu"), str(exc))
                s["err"] = "La paire %s n'est pas disponible pour ton compte : elle est retirée de la liste. Choisis-en une autre." % pair_obj["n"]
                break
            except Exception as exc:
                s["trades"].remove(trade_rec)
                s["placed"] = idx - 1
                errors += 1
                if errors >= 6:
                    raise
                try:
                    if not s["po"].connected:
                        await s["po"].connect()
                except Exception:
                    pass
                await asyncio.sleep(1.5)
                continue
            errors = 0
            unhide_pair(pair_obj["sdk"])

            trade_rec["st"] = status
            trade_rec["pnl"] = pnl
            if status == "win":
                if stake > 0 and pnl > 0 and 0.4 <= pnl / stake <= 0.95:
                    PAIR_LIVE_PAY[pair_obj["sdk"]] = round(100 * pnl / stake, 1)
                series_loss = 0.0
            elif status == "loss":
                series_loss += (-pnl) if pnl < 0 else stake

            s["net"] = round(s["net"] + pnl, 2)
            if new_bal is not None:
                s["bal"][s["mode"]] = round(new_bal, 2)
            elif s["bal"][s["mode"]] is not None:
                s["bal"][s["mode"]] = round(s["bal"][s["mode"]] + pnl, 2)
            if idx % 10 == 0:
                try:
                    real_bal = await s["po"].sync_balance()
                    if real_bal is not None:
                        s["bal"][s["mode"]] = round(real_bal, 2)
                except Exception:
                    pass
            if s["bal"][s["mode"]] is not None:
                s["hist"][s["mode"]].append(s["bal"][s["mode"]])
            pay_now = current_pay(pair_obj) / 100.0
            s["next"] = martingale_stake(s["base"], series_loss, pay_now, s["bal"][s["mode"]])

            conn = sqlite3.connect(DB_PATH)
            c = conn.cursor()
            c.execute("INSERT INTO trades (uid, mode, pair, dir, stake, pnl, st, ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                      (uid, s["mode"], pair_obj["n"], direction, stake, pnl, trade_rec["st"], time.time()))
            c.execute("UPDATE users SET bal_demo=?, bal_real=?, hist_demo=?, hist_real=? WHERE uid=?",
                      (s["bal"]["demo"], s["bal"]["real"], json.dumps(s["hist"]["demo"][-50:]), json.dumps(s["hist"]["real"][-50:]), uid))
            conn.commit()
            conn.close()
            community.after_trade(DB_PATH, uid)

            if s["net"] >= goal - 1e-9:
                s["end_reason"] = "Objectif de $%.2f atteint : séance terminée." % goal
                break

            if s["next"] < 1.0:
                s["err"] = "Solde insuffisant pour la prochaine mise : séance arrêtée."
                break

    except Exception as exc:
        logger.exception("Erreur dans la boucle de trading")
        s["err"] = "Séance interrompue : %s" % exc
    finally:
        s["running"] = False
        try:
            asyncio.create_task(notify_session_gain(s))
        except Exception:
            pass

async def get_user_from_request(request: web.Request) -> dict:
    init_data = request.headers.get("X-Init-Data", "")
    tg_user = verify_init_data(init_data)
    uid = tg_user.get("id")
    if not uid:
        raise web.HTTPUnauthorized(text=json.dumps({"error": "Ouvre l'application depuis Telegram."}), content_type="application/json")
    name = f"{tg_user.get('first_name', 'Trader')} {tg_user.get('last_name', '')}".strip()
    username = tg_user.get("username", "")
    s = get_session(uid, name, username)
    if s["blocked"] and not is_admin(uid):
        raise web.HTTPForbidden(text=json.dumps({"error": "Accès bloqué par le mentor.", "blocked": True, "contact": MENTOR_CONTACT}), content_type="application/json")
    if not s["approved"] and not is_admin(uid) and request.path != "/api/state":
        raise web.HTTPForbidden(text=json.dumps({"error": "Inscription en attente de validation par le mentor."}), content_type="application/json")
    return s

async def handle_index(request: web.Request):
    return web.FileResponse("index.html", headers={"Cache-Control": "no-store"})

async def handle_splash(request: web.Request):
    if not os.path.exists("splash.jpg"):
        raise web.HTTPNotFound()
    return web.FileResponse("splash.jpg", headers={"Cache-Control": "public, max-age=86400"})

async def handle_state(request: web.Request):
    s = await get_user_from_request(request)
    if not s["approved"] and not is_admin(s["uid"]):
        return web.json_response({"pending": True, "uid": s["uid"], "name": s["name"]})
    return web.json_response(build_state_payload(s))

async def handle_config(request: web.Request):
    s = await get_user_from_request(request)
    data = await request.json()

    if "mode" in data and data["mode"] in ("demo", "real"):
        s["mode"] = data["mode"]
    if "pair" in data:
        idx = int(data["pair"])
        if 0 <= idx < len(DEFAULT_PAIRS): s["p"] = idx
    if "dir" in data and data["dir"] in ("call", "put"): s["dir"] = data["dir"]
    if "alerts" in data:
        s["alerts"] = bool(data["alerts"])
        community.set_alerts(DB_PATH, s["uid"], s["alerts"])
    if "base" in data:
        try:
            s["base"] = max(1.0, min(float(data["base"]), 10.0))
        except (TypeError, ValueError):
            pass
    if "goal" in data and not s["running"]:
        try:
            s["goal"] = max(1.0, min(float(data["goal"]), 1000.0))
        except (TypeError, ValueError):
            pass
    if "show_photo" in data:
        pass

    return web.json_response(build_state_payload(s))

def _auth_for(s: dict, mode: str) -> dict:
    """SSID du compte demandé ; à défaut, celui de l'autre compte avec l'indicateur démo/réel changé."""
    ss = s.get("ssids") or {}
    raw = ss.get(mode) or ss.get("real" if mode == "demo" else "demo") or s.get("po_ssid") or ""
    if not raw:
        raise POError("Compte Pocket Option non connecté.")
    try:
        return dict(parse_ssid(raw), isDemo=1 if mode == "demo" else 0)
    except POError:
        raise POError("Session Pocket Option invalide : reconnecte ton compte.")

async def po_restore(s: dict, mode: str = None) -> POLive:
    live = POLive(_auth_for(s, mode or s["mode"]))
    await live.connect()
    s["po"] = live
    return live

async def po_switch(s: dict, mode: str) -> POLive:
    """Ouvre le compte démo ou réel voulu avec le SSID mémorisé."""
    async with s.setdefault("_swl", asyncio.Lock()):
        want = 1 if mode == "demo" else 0
        cur = s.get("po")
        if cur is not None and cur.connected and int(cur.is_demo) == want:
            return cur
        if cur is not None:
            await cur.close()
            s["po"] = None
            await asyncio.sleep(1.5)
        last = None
        for _ in range(2):
            try:
                live = await po_restore(s, mode)
                break
            except POError as e:
                last = e
                await asyncio.sleep(3)
        else:
            raise POError("Le compte %s n'a pas pu s'ouvrir (%s). Ajoute son SSID dans Connexion." % ("démo" if want else "réel", last))
        if live.balance is not None:
            s["bal"][mode] = live.balance
        return live

async def handle_connect(request: web.Request):
    s = await get_user_from_request(request)
    if not is_validated(s):
        return web.json_response({"error": "Ton accès au trading n'est pas encore validé par le mentor."}, status=403)
    data = await request.json()
    if not data.get("consent"):
        return web.json_response({"error": "Coche la case pour confirmer que tu as lu la notice."}, status=400)
    try:
        auth = parse_ssid(data.get("ssid", ""))
    except POError as e:
        return web.json_response({"error": str(e)}, status=400)
    acct = "demo" if auth["isDemo"] else "real"
    raw = json.dumps(auth)
    s.setdefault("ssids", {"demo": "", "real": ""})
    cur = s.get("po")
    if cur is not None and cur.connected and int(cur.is_demo) != int(auth["isDemo"]):
        # SSID de l'autre compte : on le mémorise sans toucher à la connexion en cours
        s["ssids"][acct] = raw
        save_ssid(s["uid"], acct, raw)
        s["conn"] = conn_flags(s["ssids"])
        return web.json_response(build_state_payload(s))
    try:
        live = POLive(auth)
        await live.connect()
    except POError as e:
        return web.json_response({"error": str(e)}, status=400)
    if s.get("po"):
        await s["po"].close()
    s["po"] = live
    now = time.time()
    s["po_ssid"] = raw
    s["ssids"][acct] = raw
    s["po_uid"] = str(auth["uid"])
    s["po_aff_id"] = str(auth["uid"])
    s["ssid_updated_at"] = now
    s["ssid_warned"] = False
    s["conn"] = conn_flags(s["ssids"])
    s["mode"] = acct
    if live.balance is not None:
        s["bal"][acct] = live.balance
    save_ssid(s["uid"], acct, raw)
    conn = sqlite3.connect(DB_PATH)
    conn.execute("UPDATE users SET po_aff_id=?, po_ssid=?, po_uid=?, ssid_updated_at=?, ssid_warned=0, bal_demo=?, bal_real=? WHERE uid=?",
                 (s["po_aff_id"], secretbox.encrypt(raw), s["po_uid"], now, s["bal"]["demo"], s["bal"]["real"], s["uid"]))
    conn.commit()
    conn.close()
    return web.json_response(build_state_payload(s))

async def handle_disconnect(request: web.Request):
    s = await get_user_from_request(request)
    s["stopped"] = True
    if s.get("po"):
        await s["po"].close()
        s["po"] = None
    s["po_ssid"] = ""
    s["ssids"] = {"demo": "", "real": ""}
    s["conn"] = {"demo": False, "real": False}
    conn = sqlite3.connect(DB_PATH)
    conn.execute("UPDATE users SET po_ssid='', po_ssid_demo='', po_ssid_real='' WHERE uid=?", (s["uid"],))
    conn.commit(); conn.close()
    return web.json_response(build_state_payload(s))

async def handle_start(request: web.Request):
    s = await get_user_from_request(request)
    if not is_validated(s):
        return web.json_response({"error": "Ton accès au trading n'est pas encore validé par le mentor."}, status=403)
    ok, reason = community.trading_gate(DB_PATH, s["uid"])
    if not ok:
        return web.json_response({"error": reason}, status=403)
    if s["running"]:
        return web.json_response({"error": "Une séance est déjà en cours."}, status=400)
    if not s["notice_ack"]:
        return web.json_response({"error": "Lis la notice (onglet Notice) et coche la case avant de commencer."}, status=403)
    if not (s["conn"]["demo"] or s["conn"]["real"]):
        return web.json_response({"error": "Compte Pocket Option non connecté."}, status=400)

    try:
        live = s.get("po")
        if live is None or not live.connected or bool(live.is_demo) != (s["mode"] == "demo"):
            await po_switch(s, s["mode"])
    except POError as e:
        return web.json_response({"error": str(e)}, status=400)

    s["dur"] = 5   # trades de 5 secondes uniquement
    s["running"] = True; s["paused"] = False; s["pause_req"] = False; s["stopped"] = False
    s["task"] = asyncio.create_task(trading_loop(s))
    return web.json_response(build_state_payload(s))

async def handle_pause(request: web.Request):
    s = await get_user_from_request(request)
    if s["paused"]: s["paused"] = False; s["pause_req"] = False
    else: s["pause_req"] = not s["pause_req"]
    return web.json_response(build_state_payload(s))

async def handle_stop(request: web.Request):
    s = await get_user_from_request(request)
    s["stopped"] = True; s["paused"] = False
    return web.json_response(build_state_payload(s))

async def handle_notice_ack(request: web.Request):
    s = await get_user_from_request(request)
    community.set_notice_ack(DB_PATH, s["uid"])
    s["notice_ack"] = True
    return web.json_response(build_state_payload(s))

async def handle_history(request: web.Request):
    s = await get_user_from_request(request)
    return web.json_response({m: community.history(DB_PATH, s["uid"], m) for m in ("demo", "real")})

async def check_admin(request: web.Request):
    s = await get_user_from_request(request)
    if not is_admin(s["uid"]):
        raise web.HTTPForbidden(text=json.dumps({"error": "Accès réservé aux administrateurs."}), content_type="application/json")
    return s

async def handle_pairs_refresh(request: web.Request):
    await get_user_from_request(request)
    info = trend.TRACKER.payouts_info()
    return web.json_response({"pairs": pairs_payload(), "known": info["known"], "updated": info["updated"]})

async def handle_admin_trend(request: web.Request):
    await check_admin(request)
    t = trend.TRACKER
    return web.json_response({
        "codes": len(t.codes), "subscribed": t.subscribed, "events": t.events, "received": t.received,
        "owner": bool(t.owner is not None and t.owner.connected), "last_raw": t.last_raw,
        "tracked": sum(1 for k, v in t.ticks.items() if v),
        "by": dict(t.events_by), "payouts": t.payouts_info(), "assets_raw": t.assets_raw,
    })

async def handle_admin_users(request: web.Request):
    await check_admin(request)
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT uid, name, username, blocked, affiliate_verified, po_aff_id, po_ssid, COALESCE(approved,1) FROM users")
    users = []
    for uid, name, username, blocked, aff_ver, aff_id, ssid, appr in c.fetchall():
        sess = USER_SESSIONS.get(uid)
        users.append({
            "uid": uid, "name": name, "username": username,
            "blocked": bool(blocked), "approved": bool(appr) or is_admin(uid), "admin": is_admin(uid), "affiliate_verified": bool(aff_ver),
            "po_aff_id": aff_id or "Non renseigné",
            "online": bool(ssid), "running": sess["running"] if sess else False
        })
    conn.close()
    return web.json_response({"users": users})

async def handle_admin_user_action(request: web.Request):
    await check_admin(request)
    data = await request.json()
    try:
        uid = int(data.get("uid"))
    except (TypeError, ValueError):
        return web.json_response({"error": "uid invalide."}, status=400)
    action = data.get("action", "")
    value = data.get("value")

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    sess = USER_SESSIONS.get(uid)
    reward = False
    if action == "block":
        blocked = 1 if value else 0
        c.execute("UPDATE users SET blocked=? WHERE uid=?", (blocked, uid))
        if sess:
            sess["blocked"] = bool(blocked)
            if blocked: sess["stopped"] = True
    elif action == "affiliate":
        ok = 1 if value else 0
        c.execute("UPDATE users SET affiliate_verified=? WHERE uid=?", (ok, uid))
        if sess: sess["affiliate_verified"] = bool(ok)
        reward = bool(ok)
    elif action == "reward":
        conn.close()
        try:
            n = int(value)
        except (TypeError, ValueError):
            n = 0
        if not community.give_credits(DB_PATH, uid, n):
            return web.json_response({"error": "Quantité invalide (1 à 100) ou utilisateur inconnu."}, status=400)
        return web.json_response({"ok": True})
    elif action == "approve":
        conn.close()
        community.set_approved(DB_PATH, uid, True)
        conn = sqlite3.connect(DB_PATH)
        conn.execute("UPDATE users SET blocked=0 WHERE uid=?", (uid,))
        conn.commit(); conn.close()
        if sess:
            sess["approved"] = True
            sess["blocked"] = False
        asyncio.create_task(notify_user(uid, "✅ Ton inscription est validée ! Ouvre l'application iMi BMAX pour commencer."))
        return web.json_response({"ok": True})
    elif action == "delete":
        conn.close()
        if is_admin(uid):
            return web.json_response({"error": "Un administrateur ne peut pas être supprimé."}, status=400)
        if sess:
            sess["stopped"] = True
            po = sess.get("po")
            if po is not None:
                asyncio.create_task(po.close())
            USER_SESSIONS.pop(uid, None)
        community.delete_user(DB_PATH, uid)
        return web.json_response({"ok": True})
    else:
        conn.close()
        return web.json_response({"error": "Action inconnue."}, status=400)
    conn.commit()
    conn.close()
    if reward:
        community.reward_referrer(DB_PATH, uid)
    return web.json_response({"ok": True})

async def handle_admin_settings(request: web.Request):
    await check_admin(request)
    data = await request.json()
    try:
        community.set_settings(DB_PATH, data)
    except (ValueError, TypeError) as e:
        return web.json_response({"error": str(e) or "Valeur invalide."}, status=400)
    return web.json_response({"ok": True})

async def handle_energy_exchange(request: web.Request):
    s = await get_user_from_request(request)
    data = await request.json()
    try:
        amount = int(data.get("amount"))
    except (TypeError, ValueError):
        return web.json_response({"error": "Quantité invalide."}, status=400)
    if not community.exchange_energy(DB_PATH, s["uid"], amount):
        return web.json_response({"error": "Pas assez d'énergies."}, status=400)
    return web.json_response({"ok": True, "ref": community.referral_info(DB_PATH, s["uid"], BOT_USERNAME)})

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    get_session(user.id, user.first_name or "Trader", user.username or "")
    arg = (context.args[0] if context.args else "")
    if arg.startswith("ref_") and arg[4:].isdigit():
        community.register_referral(DB_PATH, user.id, int(arg[4:]))
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("Ouvrir iMi BMAX", web_app=WebAppInfo(url=WEBAPP_URL))]])
    await update.message.reply_text(
        f"Bienvenue {user.first_name or ''} sur iMi BMAX. Appuie sur le bouton pour ouvrir l'application.",
        reply_markup=kb,
    )

def make_web_app() -> web.Application:
    app = web.Application(client_max_size=4 * 1024 * 1024)
    app.router.add_get("/", handle_index)
    app.router.add_get("/splash.jpg", handle_splash)
    app.router.add_get("/api/state", handle_state)
    app.router.add_get("/api/signals", handle_signals)
    app.router.add_post("/api/pairs/refresh", handle_pairs_refresh)
    app.router.add_post("/api/config", handle_config)
    app.router.add_post("/api/connect", handle_connect)
    app.router.add_post("/api/disconnect", handle_disconnect)
    app.router.add_post("/api/start", handle_start)
    app.router.add_post("/api/pause", handle_pause)
    app.router.add_post("/api/stop", handle_stop)
    app.router.add_get("/api/admin/users", handle_admin_users)
    app.router.add_get("/api/admin/trend", handle_admin_trend)
    app.router.add_post("/api/admin/user", handle_admin_user_action)
    app.router.add_post("/api/admin/settings", handle_admin_settings)
    app.router.add_post("/api/energy/exchange", handle_energy_exchange)
    app.router.add_post("/api/notice/ack", handle_notice_ack)
    app.router.add_get("/api/history", handle_history)
    return app

async def main():
    global BOT_USERNAME, TG_APP
    init_db()
    runner = web.AppRunner(make_web_app())
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    logger.info(f"Serveur web démarré sur le port {PORT} (base: {DB_PATH})")

    tg_app = None
    if TG_TOKEN:
        tg_app = Application.builder().token(TG_TOKEN).build()
        tg_app.add_handler(CommandHandler("start", cmd_start))
        await tg_app.initialize()
        BOT_USERNAME = tg_app.bot.username or ""
        await tg_app.start()
        await tg_app.updater.start_polling()
        logger.info("Bot Telegram démarré")
    else:
        logger.error("TG_TOKEN manquant: le bot Telegram n'est pas démarré")

    TG_APP = tg_app
    notifier = asyncio.create_task(pending_notify_loop())
    watchdog = asyncio.create_task(ssid_watchdog_loop(tg_app))
    monthly = asyncio.create_task(monthly_summary_loop(tg_app))
    recap = asyncio.create_task(daily_recap_loop(tg_app))
    signals = asyncio.create_task(signal_loop())
    try:
        await asyncio.Event().wait()
    finally:
        watchdog.cancel()
        monthly.cancel()
        recap.cancel()
        signals.cancel()
        notifier.cancel()
        if tg_app:
            await tg_app.updater.stop()
            await tg_app.stop()
            await tg_app.shutdown()
        await runner.cleanup()

if __name__ == "__main__":
    asyncio.run(main())