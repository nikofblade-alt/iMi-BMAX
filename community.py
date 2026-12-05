"""Settings, daily limits, trading hours, stored in SQLite."""
import json
import sqlite3
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Africa/Kinshasa")  # heure de Kinshasa (UTC+2)
DEFAULTS = {"trading_enabled": "1", "open_min": "0", "close_min": "0", "base_daily": "5", "notice": ""}
ENERGY_PER_REFERRAL = 5


def init(db):
    conn = sqlite3.connect(db)
    c = conn.cursor()
    c.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS signals (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, sdk TEXT, name TEXT, dir TEXT, score INTEGER, price REAL, price_after REAL, hit INTEGER)")
    sig_cols = {r[1] for r in c.execute("PRAGMA table_info(signals)").fetchall()}
    if "kind" not in sig_cols:
        c.execute("ALTER TABLE signals ADD COLUMN kind TEXT DEFAULT 'trend'")
    cols = {r[1] for r in c.execute("PRAGMA table_info(users)").fetchall()}
    for name, ddl in (("referred_by", "INTEGER"), ("ref_rewarded", "INTEGER DEFAULT 0"),
                      ("energy", "INTEGER DEFAULT 0"), ("credits", "INTEGER DEFAULT 0"),
                      ("notice_ack", "INTEGER DEFAULT 0"), ("alerts", "INTEGER DEFAULT 0"),
                      ("po_ssid_demo", "TEXT DEFAULT ''"), ("po_ssid_real", "TEXT DEFAULT ''"),
                      ("approved", "INTEGER DEFAULT 1")):
        if name not in cols:
            c.execute("ALTER TABLE users ADD COLUMN %s %s" % (name, ddl))
    conn.commit()
    conn.close()


def fmt_min(m: int) -> str:
    return "%02d:%02d" % (m // 60, m % 60)


def get_settings(db) -> dict:
    conn = sqlite3.connect(db)
    rows = dict(conn.execute("SELECT key, value FROM settings").fetchall())
    conn.close()
    v = {**DEFAULTS, **rows}
    return {
        "trading_enabled": v["trading_enabled"] == "1",
        "open_min": int(v["open_min"]),
        "close_min": int(v["close_min"]),
        "base_daily": int(v["base_daily"]),
        "notice": v["notice"],
    }


def set_settings(db, data: dict):
    out = {}
    if "trading_enabled" in data:
        out["trading_enabled"] = "1" if data["trading_enabled"] else "0"
    for k in ("open_min", "close_min"):
        if k in data:
            m = int(data[k])
            if not 0 <= m < 1440:
                raise ValueError("Heure invalide.")
            out[k] = str(m)
    if "base_daily" in data:
        n = int(data["base_daily"])
        if not 0 <= n <= 200:
            raise ValueError("Limite journalière invalide (0 à 200).")
        out["base_daily"] = str(n)
    if "notice" in data:
        out["notice"] = str(data["notice"])[:300]
    conn = sqlite3.connect(db)
    for k, val in out.items():
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (k, val))
    conn.commit()
    conn.close()


def window_open(s: dict, now=None) -> bool:
    now = now or datetime.now(TZ)
    m = now.hour * 60 + now.minute
    o, c = s["open_min"], s["close_min"]
    if o == c:
        return True
    return o <= m < c if o < c else (m >= o or m < c)


def day_start_ts() -> float:
    return datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def user_flags(db, uid: int):
    conn = sqlite3.connect(db)
    row = conn.execute("SELECT energy, credits FROM users WHERE uid=?", (uid,)).fetchone()
    conn.close()
    return (row[0] or 0, row[1] or 0) if row else (0, 0)


def daily_limit(db, uid: int, settings: dict = None) -> dict:
    settings = settings or get_settings(db)
    _, credits = user_flags(db, uid)
    base = settings["base_daily"]
    conn = sqlite3.connect(db)
    used = conn.execute("SELECT COUNT(*) FROM trades WHERE uid=? AND ts>=?", (uid, day_start_ts())).fetchone()[0]
    conn.close()
    limit = base
    remaining = max(0, limit - used) + credits
    return {"used": used, "base": base, "limit": limit, "credits": credits, "remaining": remaining}


def trading_gate(db, uid: int):
    s = get_settings(db)
    if not s["trading_enabled"]:
        return False, "Le trading est suspendu par le mentor." + ((" " + s["notice"]) if s["notice"] else "")
    if not window_open(s):
        return False, "Trading fermé. Ouvert de %s à %s (heure de Kinshasa)." % (fmt_min(s["open_min"]), fmt_min(s["close_min"]))
    lim = daily_limit(db, uid, s)
    if lim["remaining"] <= 0:
        hint = " Échange des énergies de parrainage pour en débloquer plus."
        return False, "Limite de %d trades atteinte pour aujourd'hui.%s" % (lim["limit"], hint)
    return True, ""


def after_trade(db, uid: int):
    lim = daily_limit(db, uid)
    if lim["used"] > lim["limit"] and lim["credits"] > 0:
        conn = sqlite3.connect(db)
        conn.execute("UPDATE users SET credits = credits - 1 WHERE uid=? AND credits > 0", (uid,))
        conn.commit()
        conn.close()


def register_referral(db, uid: int, ref_uid: int) -> bool:
    if uid == ref_uid:
        return False
    conn = sqlite3.connect(db)
    me = conn.execute("SELECT referred_by, affiliate_verified FROM users WHERE uid=?", (uid,)).fetchone()
    ref = conn.execute("SELECT 1 FROM users WHERE uid=?", (ref_uid,)).fetchone()
    ok = bool(me and ref and me[0] is None and not me[1])
    if ok:
        conn.execute("UPDATE users SET referred_by=? WHERE uid=?", (ref_uid, uid))
        conn.commit()
    conn.close()
    return ok


def reward_referrer(db, uid: int):
    conn = sqlite3.connect(db)
    row = conn.execute("SELECT referred_by, ref_rewarded FROM users WHERE uid=?", (uid,)).fetchone()
    ref = None
    if row and row[0] and not row[1]:
        ref = row[0]
        conn.execute("UPDATE users SET energy = energy + ? WHERE uid=?", (ENERGY_PER_REFERRAL, ref))
        conn.execute("UPDATE users SET ref_rewarded=1 WHERE uid=?", (uid,))
        conn.commit()
    conn.close()
    return ref


def referral_info(db, uid: int, bot_username: str = ""):
    conn = sqlite3.connect(db)
    total = conn.execute("SELECT COUNT(*) FROM users WHERE referred_by=?", (uid,)).fetchone()[0]
    ok = conn.execute("SELECT COUNT(*) FROM users WHERE referred_by=? AND ref_rewarded=1", (uid,)).fetchone()[0]
    pocket = conn.execute("SELECT COUNT(*) FROM users WHERE referred_by=? AND affiliate_verified=1", (uid,)).fetchone()[0]
    conn.close()
    energy, credits = user_flags(db, uid)
    return {"link": ("https://t.me/%s?start=ref_%d" % (bot_username, uid)) if bot_username else "",
            "referred": total, "validated": ok, "pocket_verified": pocket, "energy": energy, "credits": credits, "per_referral": ENERGY_PER_REFERRAL}


def exchange_energy(db, uid: int, amount: int) -> bool:
    if amount <= 0:
        return False
    conn = sqlite3.connect(db)
    cur = conn.execute("UPDATE users SET energy = energy - ?, credits = credits + ? WHERE uid=? AND energy >= ?", (amount, amount, uid, amount))
    conn.commit()
    ok = cur.rowcount == 1
    conn.close()
    return ok


def give_credits(db, uid: int, n: int) -> bool:
    if not 1 <= n <= 100:
        return False
    conn = sqlite3.connect(db)
    cur = conn.execute("UPDATE users SET credits = credits + ? WHERE uid=?", (n, uid))
    conn.commit()
    conn.close()
    return cur.rowcount == 1


def set_notice_ack(db, uid: int):
    conn = sqlite3.connect(db)
    conn.execute("UPDATE users SET notice_ack=1 WHERE uid=?", (uid,))
    conn.commit()
    conn.close()


MONTHS_ABBR = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."]
DAYS_FR = ["Lun", "Mar", "Mer", "Jeu", "Ven", "Sam", "Dim"]
MONTHS_FR = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre", "décembre"]


def _sum_range(conn, uid, mode, t0, t1):
    r = conn.execute("SELECT COUNT(*), COALESCE(SUM(st='win'),0), COALESCE(SUM(st='loss'),0), COALESCE(SUM(pnl),0) FROM trades WHERE uid=? AND mode=? AND ts>=? AND ts<?",
                     (uid, mode, t0, t1)).fetchone()
    return {"trades": r[0], "wins": int(r[1]), "losses": int(r[2]), "net": round(r[3], 2)}


def month_bounds(offset: int = 0):
    now = datetime.now(TZ)
    y, m = now.year, now.month + offset
    while m < 1:
        m += 12; y -= 1
    start = datetime(y, m, 1, tzinfo=TZ)
    ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
    return start.timestamp(), datetime(ny, nm, 1, tzinfo=TZ).timestamp(), "%s %d" % (MONTHS_FR[m - 1], y)


def month_verdict(w: int, l: int) -> str:
    if w + l == 0:
        return ""
    if l > w:
        return "Les pertes ont dominé ce mois-ci : pense à baisser ta mise de départ ou à faire une pause."
    if w > l:
        return "Plus de victoires que de pertes ce mois-ci, bravo !"
    return "Victoires et pertes à égalité ce mois-ci."


def month_summary(db, uid: int, mode: str, offset: int = 0) -> dict:
    t0, t1, label = month_bounds(offset)
    conn = sqlite3.connect(db)
    r = _sum_range(conn, uid, mode, t0, t1)
    conn.close()
    r["label"] = label
    r["verdict"] = month_verdict(r["wins"], r["losses"])
    return r


def history(db, uid: int, mode: str, days: int = 7) -> dict:
    d0 = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    conn = sqlite3.connect(db)
    out = []
    for i in range(days):
        d = d0 - timedelta(days=i)
        r = _sum_range(conn, uid, mode, d.timestamp(), (d + timedelta(days=1)).timestamp())
        r["label"] = "Aujourd'hui" if i == 0 else "%s %d %s" % (DAYS_FR[d.weekday()], d.day, MONTHS_ABBR[d.month - 1])
        out.append(r)
    conn.close()
    return {"days": out, "month": month_summary(db, uid, mode, 0)}


def pending_users(db) -> list:
    conn = sqlite3.connect(db)
    rows = conn.execute("SELECT uid, name, username FROM users WHERE COALESCE(approved,1)=0 AND COALESCE(blocked,0)=0 ORDER BY rowid DESC").fetchall()
    conn.close()
    return [{"uid": r[0], "name": r[1] or "", "username": r[2] or ""} for r in rows]


def set_approved(db, uid: int, value: bool):
    conn = sqlite3.connect(db)
    conn.execute("UPDATE users SET approved=? WHERE uid=?", (1 if value else 0, uid))
    conn.commit()
    conn.close()


def delete_user(db, uid: int):
    conn = sqlite3.connect(db)
    try:
        conn.execute("DELETE FROM trades WHERE uid=?", (uid,))
    except sqlite3.Error:
        pass
    try:
        conn.execute("UPDATE users SET referred_by=NULL WHERE referred_by=?", (uid,))
    except sqlite3.Error:
        pass
    conn.execute("DELETE FROM users WHERE uid=?", (uid,))
    conn.commit()
    conn.close()


def set_alerts(db, uid: int, on: bool):
    conn = sqlite3.connect(db)
    conn.execute("UPDATE users SET alerts=? WHERE uid=?", (1 if on else 0, uid))
    conn.commit()
    conn.close()


def get_alerts(db, uid: int) -> bool:
    conn = sqlite3.connect(db)
    row = conn.execute("SELECT alerts FROM users WHERE uid=?", (uid,)).fetchone()
    conn.close()
    return bool(row and row[0])


def alert_users(db) -> list:
    conn = sqlite3.connect(db)
    rows = conn.execute("SELECT uid FROM users WHERE alerts=1 AND approved=1 AND blocked=0").fetchall()
    conn.close()
    return [r[0] for r in rows]


def add_signal(db, ts, sdk, name, direction, score, price, kind="trend"):
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO signals (ts, sdk, name, dir, score, price, kind) VALUES (?,?,?,?,?,?,?)", (ts, sdk, name, direction, int(score), price, kind))
    conn.commit()
    conn.close()


def signals_to_check(db, horizon=60, max_age=900):
    now = time.time()
    conn = sqlite3.connect(db)
    rows = conn.execute("SELECT id, ts, sdk, dir, price FROM signals WHERE hit IS NULL AND ts<=? AND ts>=?", (now - horizon, now - max_age)).fetchall()
    conn.execute("UPDATE signals SET hit=-2 WHERE hit IS NULL AND ts<?", (now - max_age,))
    conn.commit()
    conn.close()
    return rows


def set_signal_result(db, sid, price_after, hit):
    conn = sqlite3.connect(db)
    conn.execute("UPDATE signals SET price_after=?, hit=? WHERE id=?", (price_after, hit, sid))
    conn.commit()
    conn.close()


def recent_signals(db, n=15, kind="trend"):
    conn = sqlite3.connect(db)
    rows = conn.execute("SELECT ts, name, dir, score, hit FROM signals WHERE COALESCE(kind,'trend')=? ORDER BY id DESC LIMIT ?", (kind, n)).fetchall()
    conn.close()
    return [{"ts": r[0], "name": r[1], "d": r[2], "s": r[3], "hit": r[4]} for r in rows]


def signal_stats(db, days=30, kind="trend"):
    t0 = time.time() - days * 86400
    conn = sqlite3.connect(db)
    q = "SELECT COUNT(*) FROM signals WHERE ts>=? AND COALESCE(kind,'trend')=?"
    tot = conn.execute(q, (t0, kind)).fetchone()[0]
    good = conn.execute(q + " AND hit=1", (t0, kind)).fetchone()[0]
    bad = conn.execute(q + " AND hit=0", (t0, kind)).fetchone()[0]
    conn.close()
    judged = good + bad
    return {"total": tot, "judged": judged, "good": good, "bad": bad, "rate": round(100.0 * good / judged, 1) if judged else None, "days": days}


def day_summary(db, uid: int, mode: str) -> dict:
    t0 = day_start_ts()
    conn = sqlite3.connect(db)
    r = _sum_range(conn, uid, mode, t0, t0 + 86400)
    conn.close()
    return r


def day_recap_users(db) -> list:
    t0 = day_start_ts()
    conn = sqlite3.connect(db)
    rows = conn.execute("SELECT DISTINCT t.uid, COALESCE(u.name, '') FROM trades t LEFT JOIN users u ON u.uid = t.uid WHERE t.ts>=? AND t.ts<?",
                        (t0, t0 + 86400)).fetchall()
    conn.close()
    return [(r[0], r[1]) for r in rows]
