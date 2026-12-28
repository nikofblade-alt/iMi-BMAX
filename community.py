"""Paramètres, limites quotidiennes, horaires, niveaux, parrainage, alertes, historique et stats par paire (SQLite WAL)."""
import json
import random
import secrets
import sqlite3
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Africa/Kinshasa")  # heure de Kinshasa (UTC+1)
DEFAULTS = {
    "trading_enabled": "1",
    "open_min": "0",
    "close_min": "0",
    "base_daily": "5",
    "elite_daily": "20",
    "notice": "",
}
ELITE_MAX = 50
ENERGY_PER_REFERRAL = 5


def connect(db: str) -> sqlite3.Connection:
    """Connexion SQLite sécurisée pour accès concurrents (mode WAL + timeout)."""
    conn = sqlite3.connect(db, timeout=15.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=15000")
    except sqlite3.Error:
        pass
    return conn


def init(db: str):
    conn = connect(db)
    c = conn.cursor()
    c.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS lessons (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, body TEXT, ts REAL)")
    c.execute("""CREATE TABLE IF NOT EXISTS lesson_views (
        uid INTEGER, lesson_id INTEGER, seconds REAL DEFAULT 0, first_seen REAL, last_seen REAL,
        PRIMARY KEY (uid, lesson_id))""")
    c.execute("CREATE TABLE IF NOT EXISTS chat (id INTEGER PRIMARY KEY AUTOINCREMENT, uid INTEGER, name TEXT, text TEXT, is_admin INTEGER DEFAULT 0, ts REAL)")
    c.execute("CREATE TABLE IF NOT EXISTS signals (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, sdk TEXT, name TEXT, dir TEXT, score INTEGER, price REAL, price_after REAL, hit INTEGER, kind TEXT DEFAULT 'trend')")
    c.execute("CREATE TABLE IF NOT EXISTS game_plays (id INTEGER PRIMARY KEY AUTOINCREMENT, uid INTEGER, prize TEXT, forced INTEGER DEFAULT 0, ts REAL)")
    c.execute("CREATE TABLE IF NOT EXISTS photos (id INTEGER PRIMARY KEY AUTOINCREMENT, token TEXT, caption TEXT, data BLOB, ts REAL, by_uid INTEGER)")
    c.execute("CREATE TABLE IF NOT EXISTS photo_reactions (photo_id INTEGER, uid INTEGER, mood TEXT, PRIMARY KEY (photo_id, uid))")

    sig_cols = {r[1] for r in c.execute("PRAGMA table_info(signals)").fetchall()}
    if "kind" not in sig_cols:
        c.execute("ALTER TABLE signals ADD COLUMN kind TEXT DEFAULT 'trend'")

    cols = {r[1] for r in c.execute("PRAGMA table_info(users)").fetchall()}
    for name, ddl in (
        ("elite", "INTEGER DEFAULT 0"),
        ("referred_by", "INTEGER"),
        ("ref_rewarded", "INTEGER DEFAULT 0"),
        ("energy", "INTEGER DEFAULT 0"),
        ("credits", "INTEGER DEFAULT 0"),
        ("sub_admin", "INTEGER DEFAULT 0"),
        ("level_unlock", "INTEGER DEFAULT 0"),
        ("game_last", "REAL DEFAULT 0"),
        ("unlimited_until", "REAL DEFAULT 0"),
        ("notice_ack", "INTEGER DEFAULT 0"),
        ("alerts", "INTEGER DEFAULT 0"),
        ("approved", "INTEGER DEFAULT 1"),
        ("mg", "TEXT DEFAULT 'x2'"),
        ("dur", "INTEGER DEFAULT 5"),
        ("sig_off", "TEXT DEFAULT ''"),
    ):
        if name not in cols:
            c.execute("ALTER TABLE users ADD COLUMN %s %s" % (name, ddl))

    conn.commit()
    conn.close()


def fmt_min(m: int) -> str:
    return "%02d:%02d" % (m // 60, m % 60)


def get_settings(db: str) -> dict:
    conn = connect(db)
    rows = dict(conn.execute("SELECT key, value FROM settings").fetchall())
    conn.close()
    v = {**DEFAULTS, **rows}
    return {
        "trading_enabled": v["trading_enabled"] == "1",
        "open_min": int(v["open_min"]),
        "close_min": int(v["close_min"]),
        "base_daily": int(v["base_daily"]),
        "elite_daily": int(v["elite_daily"]),
        "notice": v["notice"],
    }


def set_settings(db: str, data: dict):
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
    if "elite_daily" in data:
        n = int(data["elite_daily"])
        if not 0 <= n <= 500:
            raise ValueError("Limite élite invalide (0 à 500).")
        out["elite_daily"] = str(n)
    if "notice" in data:
        out["notice"] = str(data["notice"])[:300]
    conn = connect(db)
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


def day_start_ts(offset: int = 0) -> float:
    """Minuit (heure de Kinshasa) du jour courant, décalé de `offset` jours (-1 = hier)."""
    return datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp() + offset * 86400


def lesson_required(body: str) -> int:
    return max(15, min(180, len(body or "") // 20))


def challenges(db: str, uid: int):
    conn = connect(db)
    c = conn.cursor()
    c.execute(
        """SELECT l.body, COALESCE(v.seconds, 0) FROM lessons l
           LEFT JOIN lesson_views v ON v.lesson_id = l.id AND v.uid = ?""",
        (uid,),
    )
    read = sum(1 for body, sec in c.fetchall() if sec >= lesson_required(body))
    chat_n = c.execute("SELECT COUNT(*) FROM chat WHERE uid=?", (uid,)).fetchone()[0]
    demo_n = c.execute("SELECT COUNT(*) FROM trades WHERE uid=? AND mode='demo' AND st IN ('win','loss','draw')", (uid,)).fetchone()[0]
    demo_w = c.execute("SELECT COUNT(*) FROM trades WHERE uid=? AND mode='demo' AND st='win'", (uid,)).fetchone()[0]
    demo_l = c.execute("SELECT COUNT(*) FROM trades WHERE uid=? AND mode='demo' AND st='loss'", (uid,)).fetchone()[0]
    conn.close()
    wl = demo_w + demo_l
    rate_ok = wl >= 20 and demo_w / wl >= 0.5
    defs = [
        ("read_3", "Lecteur assidu", "Lis 3 leçons du cours en entier.", read, 3, 2),
        ("read_10", "Élève sérieux", "Lis 10 leçons du cours en entier.", read, 10, 3),
        ("chat_3", "Esprit d'équipe", "Écris 3 messages dans la discussion.", chat_n, 3, 1),
        ("demo_10", "Entraînement", "Fais 10 trades en mode démo.", demo_n, 10, 2),
        ("demo_30", "Régularité", "Fais 30 trades en mode démo.", demo_n, 30, 3),
        ("demo_rate", "Discipline", "Atteins 50 % de victoires sur 20 trades démo.", 20 if rate_ok else min(wl, 19), 20, 3),
    ]
    out, bonus = [], 0
    for cid, title, desc, prog, target, reward in defs:
        done = prog >= target
        if done:
            bonus += reward
        out.append({"id": cid, "title": title, "desc": desc, "progress": min(prog, target), "target": target, "reward": reward, "done": done})
    return out, bonus


def user_flags(db: str, uid: int):
    conn = connect(db)
    row = conn.execute("SELECT elite, energy, credits FROM users WHERE uid=?", (uid,)).fetchone()
    conn.close()
    return (bool(row[0]), row[1] or 0, row[2] or 0) if row else (False, 0, 0)


def unlimited_until(db: str, uid: int) -> float:
    conn = connect(db)
    row = conn.execute("SELECT unlimited_until FROM users WHERE uid=?", (uid,)).fetchone()
    conn.close()
    t = (row[0] or 0) if row else 0
    return t if t > time.time() else 0


def daily_limit(db: str, uid: int, settings: dict = None, force_elite: bool = False) -> dict:
    settings = settings or get_settings(db)
    elite, _, credits = user_flags(db, uid)
    elite = elite or force_elite
    base, bonus = (settings["elite_daily"] if elite else settings["base_daily"]), 0
    conn = connect(db)
    used = conn.execute("SELECT COUNT(*) FROM trades WHERE uid=? AND ts>=?", (uid, day_start_ts())).fetchone()[0]
    conn.close()
    limit = base + bonus
    unl = unlimited_until(db, uid)
    remaining = 10 ** 6 if unl else max(0, limit - used) + credits
    return {
        "used": used,
        "base": base,
        "bonus": bonus,
        "limit": limit,
        "credits": credits,
        "elite": elite,
        "remaining": remaining,
        "unlimited_until": unl,
    }


def trading_gate(db: str, uid: int, force_elite: bool = False):
    s = get_settings(db)
    if not s["trading_enabled"]:
        return False, "Le trading est suspendu par le mentor." + ((" " + s["notice"]) if s["notice"] else "")
    if not window_open(s):
        return False, "Trading fermé. Ouvert de %s à %s (heure de Kinshasa)." % (fmt_min(s["open_min"]), fmt_min(s["close_min"]))
    lim = daily_limit(db, uid, s, force_elite)
    if lim["remaining"] <= 0:
        hint = "" if lim["elite"] else " Joue au Super 7, ou échange des énergies de parrainage, pour en débloquer plus."
        return False, "Limite de %d trades atteinte pour aujourd'hui.%s" % (lim["limit"], hint)
    return True, ""


def after_trade(db: str, uid: int, force_elite: bool = False):
    """Appelé après l'insertion d'un trade : au-delà de la limite quotidienne, utilise un crédit."""
    lim = daily_limit(db, uid, None, force_elite)
    if lim["unlimited_until"]:
        return
    if lim["used"] > lim["limit"] and lim["credits"] > 0:
        conn = connect(db)
        conn.execute("UPDATE users SET credits = credits - 1 WHERE uid=? AND credits > 0", (uid,))
        conn.commit()
        conn.close()


# --- Élite et parrainage ---
def set_elite(db: str, uid: int, value: bool):
    conn = connect(db)
    try:
        if value:
            n = conn.execute("SELECT COUNT(*) FROM users WHERE elite=1 AND uid<>?", (uid,)).fetchone()[0]
            if n >= ELITE_MAX:
                raise ValueError("Maximum de %d membres élite atteint." % ELITE_MAX)
            conn.execute("UPDATE users SET elite=1, affiliate_verified=1 WHERE uid=?", (uid,))
        else:
            conn.execute("UPDATE users SET elite=0 WHERE uid=?", (uid,))
        conn.commit()
    finally:
        conn.close()


def elite_count(db: str) -> int:
    conn = connect(db)
    n = conn.execute("SELECT COUNT(*) FROM users WHERE elite=1").fetchone()[0]
    conn.close()
    return n


def register_referral(db: str, uid: int, ref_uid: int) -> bool:
    if uid == ref_uid:
        return False
    conn = connect(db)
    me = conn.execute("SELECT referred_by, affiliate_verified FROM users WHERE uid=?", (uid,)).fetchone()
    ref = conn.execute("SELECT 1 FROM users WHERE uid=?", (ref_uid,)).fetchone()
    ok = bool(me and ref and me[0] is None and not me[1])
    if ok:
        conn.execute("UPDATE users SET referred_by=? WHERE uid=?", (ref_uid, uid))
        conn.commit()
    conn.close()
    return ok


def reward_referrer(db: str, uid: int):
    """Quand le mentor valide `uid`, le parrain reçoit des énergies (une seule fois)."""
    conn = connect(db)
    row = conn.execute("SELECT referred_by, ref_rewarded FROM users WHERE uid=?", (uid,)).fetchone()
    ref = None
    if row and row[0] and not row[1]:
        ref = row[0]
        conn.execute("UPDATE users SET energy = energy + ? WHERE uid=?", (ENERGY_PER_REFERRAL, ref))
        conn.execute("UPDATE users SET ref_rewarded=1 WHERE uid=?", (uid,))
        conn.commit()
    conn.close()
    return ref


def referral_info(db: str, uid: int, bot_username: str = ""):
    conn = connect(db)
    total = conn.execute("SELECT COUNT(*) FROM users WHERE referred_by=?", (uid,)).fetchone()[0]
    ok = conn.execute("SELECT COUNT(*) FROM users WHERE referred_by=? AND ref_rewarded=1", (uid,)).fetchone()[0]
    pocket = conn.execute("SELECT COUNT(*) FROM users WHERE referred_by=? AND affiliate_verified=1", (uid,)).fetchone()[0]
    conn.close()
    _, energy, credits = user_flags(db, uid)
    return {
        "link": ("https://t.me/%s?start=ref_%d" % (bot_username, uid)) if bot_username else "",
        "referred": total,
        "validated": ok,
        "pocket_verified": pocket,
        "energy": energy,
        "credits": credits,
        "per_referral": ENERGY_PER_REFERRAL,
    }


def exchange_energy(db: str, uid: int, amount: int) -> bool:
    if amount <= 0:
        return False
    conn = connect(db)
    cur = conn.execute("UPDATE users SET energy = energy - ?, credits = credits + ? WHERE uid=? AND energy >= ?", (amount, amount, uid, amount))
    conn.commit()
    ok = cur.rowcount == 1
    conn.close()
    return ok


# --- Admins supplémentaires ---
SUB_ADMIN_MAX = 3


def sub_admin_ids(db: str) -> set:
    conn = connect(db)
    ids = {r[0] for r in conn.execute("SELECT uid FROM users WHERE sub_admin=1").fetchall()}
    conn.close()
    return ids


def set_sub_admin(db: str, uid: int, value: bool):
    conn = connect(db)
    try:
        if value:
            n = conn.execute("SELECT COUNT(*) FROM users WHERE sub_admin=1 AND uid<>?", (uid,)).fetchone()[0]
            if n >= SUB_ADMIN_MAX:
                raise ValueError("Maximum de %d admins supplémentaires atteint." % SUB_ADMIN_MAX)
            conn.execute("UPDATE users SET sub_admin=1, affiliate_verified=1 WHERE uid=?", (uid,))
        else:
            conn.execute("UPDATE users SET sub_admin=0 WHERE uid=?", (uid,))
        conn.commit()
    finally:
        conn.close()


def give_credits(db: str, uid: int, n: int) -> bool:
    if not 1 <= n <= 100:
        return False
    conn = connect(db)
    cur = conn.execute("UPDATE users SET credits = credits + ? WHERE uid=?", (n, uid))
    conn.commit()
    conn.close()
    return cur.rowcount == 1


def team_report(db: str):
    conn = connect(db)
    rows = conn.execute("SELECT uid, name, username, energy, credits FROM users WHERE sub_admin=1").fetchall()
    out = []
    for uid, name, username, energy, credits in rows:
        trades = conn.execute("SELECT COUNT(*), SUM(CASE WHEN st='win' THEN 1 ELSE 0 END) FROM trades WHERE uid=?", (uid,)).fetchone()
        secs = conn.execute("SELECT COALESCE(SUM(seconds),0) FROM lesson_views WHERE uid=?", (uid,)).fetchone()[0]
        refs = conn.execute("SELECT COUNT(*) FROM users WHERE referred_by=? AND ref_rewarded=1", (uid,)).fetchone()[0]
        chat_n = conn.execute("SELECT COUNT(*) FROM chat WHERE uid=?", (uid,)).fetchone()[0]
        ch, _ = challenges(db, uid)
        out.append({
            "uid": uid,
            "name": name,
            "username": username,
            "energy": energy or 0,
            "credits": credits or 0,
            "trades": trades[0] or 0,
            "wins": trades[1] or 0,
            "minutes": int(secs / 60),
            "referrals": refs,
            "messages": chat_n,
            "challenges_done": sum(1 for x in ch if x["done"]),
            "challenges_total": len(ch),
        })
    conn.close()
    return out


# --- Niveaux ---
LEVELS = [(0, "Débutant"), (1, "Bronze"), (2, "Argent"), (3, "Or"), (4, "Diamant")]
LEVEL_THRESHOLDS = [0, 15, 35, 60, 90]
_lv_cache = {"t": 0.0, "v": {}}


def level_name(n: int) -> str:
    return LEVELS[max(0, min(4, n))][1]


def _compute_levels(db: str) -> dict:
    conn = connect(db)
    users = conn.execute("SELECT uid, level_unlock FROM users").fetchall()
    bodies = {i: b for i, b in conn.execute("SELECT id, body FROM lessons").fetchall()}
    read = {}
    for uid, lid, sec in conn.execute("SELECT uid, lesson_id, seconds FROM lesson_views").fetchall():
        if lid in bodies and sec >= lesson_required(bodies[lid]):
            read[uid] = read.get(uid, 0) + 1
    chat = dict(conn.execute("SELECT uid, COUNT(*) FROM chat GROUP BY uid").fetchall())
    demo = {
        u: (n or 0, w or 0, l or 0)
        for u, n, w, l in conn.execute(
            "SELECT uid, COUNT(*), SUM(CASE WHEN st='win' THEN 1 ELSE 0 END), SUM(CASE WHEN st='loss' THEN 1 ELSE 0 END) "
            "FROM trades WHERE mode='demo' AND st IN ('win','loss','draw') GROUP BY uid"
        ).fetchall()
    }
    refs = dict(conn.execute("SELECT referred_by, COUNT(*) FROM users WHERE referred_by IS NOT NULL AND ref_rewarded=1 GROUP BY referred_by").fetchall())
    conn.close()
    out = {}
    for uid, unlock in users:
        n, w, l = demo.get(uid, (0, 0, 0))
        score = read.get(uid, 0) * 6 + min(chat.get(uid, 0), 30) * 0.5 + min(n, 100) * 0.3 + refs.get(uid, 0) * 10
        if w + l >= 20 and w / (w + l) >= 0.5:
            score += 10
        computed = max(i for i, t in enumerate(LEVEL_THRESHOLDS) if score >= t)
        unlock = unlock or 0
        out[uid] = {"score": round(score, 1), "computed": computed, "unlock": unlock, "level": unlock}
    return out


def levels(db: str) -> dict:
    now = time.time()
    if now - _lv_cache["t"] > 15:
        _lv_cache["v"] = _compute_levels(db)
        _lv_cache["t"] = now
    return _lv_cache["v"]


def set_level_unlock(db: str, uid: int, n: int):
    if not 0 <= n <= 4:
        raise ValueError("Niveau invalide (0 à 4).")
    conn = connect(db)
    conn.execute("UPDATE users SET level_unlock=? WHERE uid=?", (n, uid))
    conn.commit()
    conn.close()
    _lv_cache["t"] = 0.0


# --- Super 7 : jeu de prix (en trades) ---
GAME_COOLDOWN = 20 * 3600
MYZI_SECONDS = 3600
GAME_PRIZES = [
    ("3", 3, 22.0), ("6", 6, 20.0), ("9", 9, 16.0), ("12", 12, 14.0), ("15", 15, 10.0),
    ("24", 24, 8.0), ("44", 44, 5.0), ("100", 100, 2.5), ("200", 200, 1.5), ("myzi", 0, 0.5),
]
GAME_KEYS = [p[0] for p in GAME_PRIZES]


def prize_label(key: str) -> str:
    if key == "myzi":
        return "MyziMind : 1 h de trading"
    if key == "0":
        return "0 trade cette fois"
    return "+%s trades" % key


def get_game_queue(db: str) -> list:
    conn = connect(db)
    row = conn.execute("SELECT value FROM settings WHERE key='game_queue'").fetchone()
    conn.close()
    try:
        q = json.loads(row[0]) if row else []
    except ValueError:
        q = []
    return [k for k in q if k in GAME_KEYS or k == "rand"][:3]


def set_game_queue(db: str, queue: list):
    q = [str(k) for k in (queue or []) if str(k) in GAME_KEYS or str(k) == "rand"][:3]
    conn = connect(db)
    conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('game_queue', ?)", (json.dumps(q),))
    conn.commit()
    conn.close()
    return q


def game_status(db: str, uid: int) -> dict:
    conn = connect(db)
    row = conn.execute("SELECT game_last FROM users WHERE uid=?", (uid,)).fetchone()
    last = conn.execute("SELECT prize FROM game_plays WHERE uid=? ORDER BY id DESC LIMIT 1", (uid,)).fetchone()
    conn.close()
    gl = (row[0] or 0) if row else 0
    next_at = gl + GAME_COOLDOWN if gl else 0
    return {
        "can_play": (not gl) or time.time() >= next_at,
        "next_at": next_at,
        "last": ({"prize": last[0], "label": prize_label(last[0])} if last else None),
        "unlimited_until": unlimited_until(db, uid),
    }


def play_game(db: str, uid: int) -> dict:
    st = game_status(db, uid)
    if not st["can_play"]:
        left = int(st["next_at"] - time.time())
        raise ValueError("Le jeu se débloque dans %dh%02d." % (left // 3600, (left % 3600) // 60))
    queue = get_game_queue(db)
    forced = 0
    if queue:
        key = queue.pop(0)
        set_game_queue(db, queue)
        forced = 0 if key == "rand" else 1
    else:
        key = "rand"
    if key == "rand":
        key = random.choices(GAME_KEYS, weights=[p[2] for p in GAME_PRIZES])[0]
    trades = dict((p[0], p[1]) for p in GAME_PRIZES)[key]
    now = time.time()
    conn = connect(db)
    if trades:
        conn.execute("UPDATE users SET credits = credits + ? WHERE uid=?", (trades, uid))
    if key == "myzi":
        row = conn.execute("SELECT unlimited_until FROM users WHERE uid=?", (uid,)).fetchone()
        start = max(now, (row[0] or 0) if row else 0)
        conn.execute("UPDATE users SET unlimited_until=? WHERE uid=?", (start + MYZI_SECONDS, uid))
    conn.execute("UPDATE users SET game_last=? WHERE uid=?", (now, uid))
    conn.execute("INSERT INTO game_plays (uid, prize, forced, ts) VALUES (?, ?, ?, ?)", (uid, key, forced, now))
    conn.commit()
    conn.close()
    return {"prize": key, "label": prize_label(key), "trades": trades, "myzi": key == "myzi", "next_at": now + GAME_COOLDOWN}


def recent_plays(db: str, n: int = 8) -> list:
    conn = connect(db)
    rows = conn.execute(
        "SELECT u.name, g.prize, g.forced, g.ts FROM game_plays g LEFT JOIN users u ON u.uid = g.uid ORDER BY g.id DESC LIMIT ?",
        (n,),
    ).fetchall()
    conn.close()
    return [{"name": r[0] or "?", "label": prize_label(r[1]), "forced": bool(r[2]), "ts": r[3]} for r in rows]


def set_notice_ack(db: str, uid: int):
    conn = connect(db)
    conn.execute("UPDATE users SET notice_ack=1 WHERE uid=?", (uid,))
    conn.commit()
    conn.close()


# --- Photos du mentor (conservées pour compatibilité avec le dépôt existant) ---
MOODS = ["❤️", "🔥", "👏", "😮", "😢"]
PHOTO_MAX_BYTES = 900_000


def add_photo(db: str, uid: int, data: bytes, caption: str) -> int:
    if not data or len(data) > PHOTO_MAX_BYTES:
        raise ValueError("Photo trop lourde ou vide.")
    if not (data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n" or data[:4] == b"RIFF"):
        raise ValueError("Format de photo non reconnu.")
    conn = connect(db)
    cur = conn.execute(
        "INSERT INTO photos (token, caption, data, ts, by_uid) VALUES (?, ?, ?, ?, ?)",
        (secrets.token_hex(10), (caption or "").strip()[:300], data, time.time(), uid),
    )
    conn.commit()
    pid = cur.lastrowid
    conn.close()
    return pid


def list_photos(db: str, uid: int, limit: int = 30) -> list:
    conn = connect(db)
    rows = conn.execute("SELECT id, token, caption, ts FROM photos ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    out = []
    for pid, token, caption, ts in rows:
        counts = {m: 0 for m in MOODS}
        for mood, n in conn.execute("SELECT mood, COUNT(*) FROM photo_reactions WHERE photo_id=? GROUP BY mood", (pid,)).fetchall():
            if mood in counts:
                counts[mood] = n
        mine = conn.execute("SELECT mood FROM photo_reactions WHERE photo_id=? AND uid=?", (pid, uid)).fetchone()
        out.append({"id": pid, "url": "/photo/" + token, "caption": caption, "ts": ts, "counts": counts, "mine": mine[0] if mine else None})
    conn.close()
    return out


def delete_photo(db: str, pid: int):
    conn = connect(db)
    conn.execute("DELETE FROM photo_reactions WHERE photo_id=?", (pid,))
    conn.execute("DELETE FROM photos WHERE id=?", (pid,))
    conn.commit()
    conn.close()


def react_photo(db: str, uid: int, pid: int, mood: str):
    if mood not in MOODS:
        raise ValueError("Humeur inconnue.")
    conn = connect(db)
    if not conn.execute("SELECT 1 FROM photos WHERE id=?", (pid,)).fetchone():
        conn.close()
        raise ValueError("Photo introuvable.")
    cur = conn.execute("SELECT mood FROM photo_reactions WHERE photo_id=? AND uid=?", (pid, uid)).fetchone()
    if cur and cur[0] == mood:
        conn.execute("DELETE FROM photo_reactions WHERE photo_id=? AND uid=?", (pid, uid))
    else:
        conn.execute("INSERT OR REPLACE INTO photo_reactions (photo_id, uid, mood) VALUES (?, ?, ?)", (pid, uid, mood))
    conn.commit()
    conn.close()


def photo_data(db: str, token: str):
    conn = connect(db)
    row = conn.execute("SELECT data FROM photos WHERE token=?", (token,)).fetchone()
    conn.close()
    return row[0] if row else None


# --- Transactions : détail des trades + stats par paire + 7 jours + bilan du mois ---
MONTHS_ABBR = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."]
DAYS_FR = ["Lun", "Mar", "Mer", "Jeu", "Ven", "Sam", "Dim"]
MONTHS_FR = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre", "décembre"]


def _sum_range(conn, uid: int, mode: str, t0: float, t1: float) -> dict:
    r = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(st='win'),0), COALESCE(SUM(st='loss'),0), COALESCE(SUM(pnl),0) "
        "FROM trades WHERE uid=? AND mode=? AND ts>=? AND ts<?",
        (uid, mode, t0, t1),
    ).fetchone()
    return {"trades": r[0], "wins": int(r[1]), "losses": int(r[2]), "net": round(r[3], 2)}


def recent_trades(db: str, uid: int, mode: str, limit: int = 120) -> list:
    """Retourne les derniers trades détaillés (onglet Transactions)."""
    conn = connect(db)
    total = conn.execute("SELECT COUNT(*) FROM trades WHERE uid=? AND mode=?", (uid, mode)).fetchone()[0]
    rows = conn.execute(
        "SELECT id, pair, dir, stake, pnl, st, ts FROM trades WHERE uid=? AND mode=? ORDER BY id DESC LIMIT ?",
        (uid, mode, limit),
    ).fetchall()
    conn.close()
    out = []
    for idx, (tid, pair, direction, stake, pnl, st, ts) in enumerate(rows):
        if pair == "AUD/CAD OTC":
            continue
        out.append({
            "id": tid,
            "i": max(1, total - idx),
            "pair": pair or "—",
            "dir": direction or "call",
            "stake": round(float(stake or 0), 2),
            "pnl": round(float(pnl or 0), 2),
            "st": st or "draw",
            "ts": ts or 0,
            "mode": mode,
        })
    return out


def pair_stats(db: str, uid: int, mode: str) -> dict:
    """Statistiques agrégées par paire pour un compte donné (démo ou réel)."""
    conn = connect(db)
    rows = conn.execute(
        "SELECT pair, st, COALESCE(SUM(pnl),0), COUNT(*) FROM trades WHERE uid=? AND mode=? GROUP BY pair, st",
        (uid, mode),
    ).fetchall()
    conn.close()
    out = {}
    for pair, st, sum_pnl, cnt in rows:
        if not pair or pair == "AUD/CAD OTC":
            continue
        p = out.setdefault(pair, {"w": 0, "l": 0, "d": 0, "n": 0.0})
        if st == "win":
            p["w"] += cnt
        elif st == "loss":
            p["l"] += cnt
        else:
            p["d"] += cnt
        p["n"] = round(p["n"] + (sum_pnl or 0.0), 2)
    return out


def month_bounds(offset: int = 0):
    now = datetime.now(TZ)
    y, m = now.year, now.month + offset
    while m < 1:
        m += 12
        y -= 1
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


def month_summary(db: str, uid: int, mode: str, offset: int = 0) -> dict:
    t0, t1, label = month_bounds(offset)
    conn = connect(db)
    r = _sum_range(conn, uid, mode, t0, t1)
    conn.close()
    r["label"] = label
    r["verdict"] = month_verdict(r["wins"], r["losses"])
    return r


def history(db: str, uid: int, mode: str, days: int = 7) -> dict:
    d0 = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    conn = connect(db)
    out = []
    for i in range(days):
        d = d0 - timedelta(days=i)
        r = _sum_range(conn, uid, mode, d.timestamp(), (d + timedelta(days=1)).timestamp())
        r["label"] = "Aujourd'hui" if i == 0 else "%s %d %s" % (DAYS_FR[d.weekday()], d.day, MONTHS_ABBR[d.month - 1])
        out.append(r)
    conn.close()
    return {
        "days": out,
        "month": month_summary(db, uid, mode, 0),
        "trades": recent_trades(db, uid, mode, 120),
        "pstats": pair_stats(db, uid, mode),
    }


# --- Inscriptions à valider / suppression ---
def pending_users(db: str) -> list:
    conn = connect(db)
    rows = conn.execute(
        "SELECT uid, name, username FROM users WHERE COALESCE(approved,1)=0 AND COALESCE(blocked,0)=0 ORDER BY rowid DESC"
    ).fetchall()
    conn.close()
    return [{"uid": r[0], "name": r[1] or "", "username": r[2] or ""} for r in rows]


def set_approved(db: str, uid: int, value: bool):
    conn = connect(db)
    conn.execute("UPDATE users SET approved=? WHERE uid=?", (1 if value else 0, uid))
    conn.commit()
    conn.close()


def delete_user(db: str, uid: int):
    conn = connect(db)
    for table in ("trades", "lesson_views", "chat", "game_plays", "photo_reactions"):
        try:
            conn.execute("DELETE FROM %s WHERE uid=?" % table, (uid,))
        except sqlite3.Error:
            pass
    try:
        conn.execute("UPDATE users SET referred_by=NULL WHERE referred_by=?", (uid,))
    except sqlite3.Error:
        pass
    conn.execute("DELETE FROM users WHERE uid=?", (uid,))
    conn.commit()
    conn.close()


# --- Alertes & journal des signaux ---
def set_alerts(db: str, uid: int, on: bool):
    conn = connect(db)
    conn.execute("UPDATE users SET alerts=? WHERE uid=?", (1 if on else 0, uid))
    conn.commit()
    conn.close()


def get_alerts(db: str, uid: int) -> bool:
    conn = connect(db)
    row = conn.execute("SELECT alerts FROM users WHERE uid=?", (uid,)).fetchone()
    conn.close()
    return bool(row and row[0])


def alert_users(db: str) -> list:
    conn = connect(db)
    rows = conn.execute("SELECT uid FROM users WHERE alerts=1 AND approved=1 AND blocked=0").fetchall()
    conn.close()
    return [r[0] for r in rows]


def add_signal(db: str, ts, sdk, name, direction, score, price, kind="trend"):
    conn = connect(db)
    conn.execute(
        "INSERT INTO signals (ts, sdk, name, dir, score, price, kind) VALUES (?,?,?,?,?,?,?)",
        (ts, sdk, name, direction, int(score), price, kind),
    )
    conn.commit()
    conn.close()


def signals_to_check(db: str, horizon=60, max_age=900, kinds=None):
    now = time.time()
    conn = connect(db)
    q = "SELECT id, ts, sdk, dir, price FROM signals WHERE hit IS NULL AND ts<=? AND ts>=?"
    args = [now - horizon, now - max_age]
    if kinds:
        q += " AND COALESCE(kind,'trend') IN (%s)" % ",".join("?" * len(kinds))
        args += list(kinds)
    rows = conn.execute(q, args).fetchall()
    conn.execute("UPDATE signals SET hit=-2 WHERE hit IS NULL AND ts<?", (now - max_age,))
    conn.commit()
    conn.close()
    return rows


def set_signal_result(db: str, sid, price_after, hit):
    conn = connect(db)
    conn.execute("UPDATE signals SET price_after=?, hit=? WHERE id=?", (price_after, hit, sid))
    conn.commit()
    conn.close()


def recent_signals(db: str, n=15, kind="trend"):
    conn = connect(db)
    rows = conn.execute(
        "SELECT ts, name, dir, score, hit FROM signals WHERE COALESCE(kind,'trend')=? ORDER BY id DESC LIMIT ?",
        (kind, n),
    ).fetchall()
    conn.close()
    return [{"ts": r[0], "name": r[1], "d": r[2], "s": r[3], "hit": r[4]} for r in rows]


def signal_stats(db: str, days=30, kind="trend"):
    t0 = time.time() - days * 86400
    conn = connect(db)
    q = "SELECT COUNT(*) FROM signals WHERE ts>=? AND COALESCE(kind,'trend')=?"
    tot = conn.execute(q, (t0, kind)).fetchone()[0]
    good = conn.execute(q + " AND hit=1", (t0, kind)).fetchone()[0]
    bad = conn.execute(q + " AND hit=0", (t0, kind)).fetchone()[0]
    conn.close()
    judged = good + bad
    return {
        "total": tot,
        "judged": judged,
        "good": good,
        "bad": bad,
        "rate": round(100.0 * good / judged, 1) if judged else None,
        "days": days,
    }


def day_summary(db: str, uid: int, mode: str, offset: int = 0) -> dict:
    t0 = day_start_ts(offset)
    conn = connect(db)
    r = _sum_range(conn, uid, mode, t0, t0 + 86400)
    conn.close()
    return r


def day_recap_users(db: str, offset: int = 0) -> list:
    t0 = day_start_ts(offset)
    conn = connect(db)
    rows = conn.execute(
        "SELECT DISTINCT t.uid, COALESCE(u.name, '') FROM trades t LEFT JOIN users u ON u.uid = t.uid WHERE t.ts>=? AND t.ts<?",
        (t0, t0 + 86400),
    ).fetchall()
    conn.close()
    return [(r[0], r[1]) for r in rows]


def _wilson_lb(w: int, n: int, z: float = 1.64) -> float:
    if n <= 0:
        return 0.0
    p = w / n
    den = 1 + z * z / n
    centre = p + z * z / (2 * n)
    marge = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5)
    return max(0.0, (centre - marge) / den)


def my_setups(db: str, uid: int, mode: str, min_n: int = 10) -> dict:
    hour_now = datetime.now(TZ).hour
    conn = connect(db)
    rows = conn.execute(
        "SELECT pair, dir, st, pnl, ts FROM trades WHERE uid=? AND mode=? AND st IN ('win','loss')",
        (uid, mode),
    ).fetchall()
    conn.close()
    agg = {}
    for pair, d, st, pnl, ts in rows:
        if pair == "AUD/CAD OTC":
            continue
        a = agg.setdefault((pair, d), {"n": 0, "w": 0, "net": 0.0, "hn": 0, "hw": 0})
        a["n"] += 1
        a["w"] += 1 if st == "win" else 0
        a["net"] += pnl or 0.0
        try:
            if datetime.fromtimestamp(ts, TZ).hour == hour_now:
                a["hn"] += 1
                a["hw"] += 1 if st == "win" else 0
        except Exception:
            pass
    out = []
    for (pair, d), a in agg.items():
        if a["n"] < min_n:
            continue
        out.append({
            "pair": pair,
            "d": "up" if d == "call" else "down",
            "n": a["n"],
            "w": a["w"],
            "net": round(a["net"], 2),
            "rate": round(100.0 * a["w"] / a["n"], 1),
            "lb": round(100.0 * _wilson_lb(a["w"], a["n"]), 1),
            "hn": a["hn"],
            "hr": round(100.0 * a["hw"] / a["hn"], 1) if a["hn"] else None,
        })
    best = sorted([x for x in out if x["net"] > 0 and x["rate"] >= 54.0], key=lambda x: (-x["lb"], -x["net"]))
    avoid = sorted([x for x in out if x["net"] < 0], key=lambda x: x["net"])
    return {"best": best, "avoid": avoid, "total": len(rows), "min_n": min_n, "hour": hour_now}
