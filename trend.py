"""Tendance récente des paires, calculée à partir des prix reçus du SDK Pocket Option.

C'est une lecture de la direction des dernières minutes (indicatif) : elle ne prédit pas le prochain trade.
Rien ici ne doit jamais gêner le trading : toute erreur est absorbée.
"""
import logging
import math
from decimal import Decimal
import re
import time
from collections import deque

logger = logging.getLogger(__name__)

TFS = (('c', 5, 40), ('m', 10, 40), ('l', 30, 40))   # (durée, secondes par bougie, nombre de bougies) : court, moyen, long
TF_WEIGHT = {'c': 0.3, 'm': 0.4, 'l': 0.3}
MIN_CANDLES = 20    # bougies nécessaires pour lire une durée
STALE_AFTER = 45    # sans prix depuis 45 s : tendance indisponible


def _norm(code) -> str:
    c = str(getattr(code, "value", code)).lower().lstrip("#")
    c = re.sub(r"_otc$", "", c)
    return re.sub(r"[^a-z0-9]", "", c)


class TrendTracker:
    Z_VOTE = 1.2      # force minimale de la pente pour voter
    GAP_K = 0.25      # écart moyennes mobiles / bruit
    MACD_K = 0.10
    POS_K = 0.25
    TF_DIR = 0.6      # score minimal pour qu'une durée compte comme haussière/baissière
    AGG_MIN = 0.80    # score global minimal
    RSI_EXT = 78

    def __init__(self):
        self.ticks = {}        # code normalisé -> deque[(ts, prix)]
        self.codes = {}        # code normalisé -> code SDK d'origine
        self.owner = None      # la connexion qui alimente les prix
        self.samples_logged = 0
        self._cache = {}
        self.received = 0
        self.events = 0          # évènements reçus du SDK (même si illisibles)
        self.last_raw = ""       # dernier évènement brut (pour le diagnostic admin)
        self.subscribed = 0
        self.events_by = {}
        self.payouts = {}        # code normalisé -> (pourcentage, horodatage)
        self.assets_raw = ''

    def register(self, sdk_codes):
        for c in sdk_codes:
            self.codes[_norm(c)] = c

    # ---------- réception ----------
    def add(self, code, price, ts=None):
        key = _norm(code)
        if key not in self.codes:
            return
        try:
            price = float(price)
        except (TypeError, ValueError):
            return
        if not math.isfinite(price) or price <= 0:
            return
        dq = self.ticks.setdefault(key, deque(maxlen=5000))
        dq.append((ts or time.time(), price))
        self.received += 1

    def feed(self, items, source="?"):
        """Reçoit les données d'un évènement du SDK (format inconnu : lecture tolérante, à plusieurs niveaux)."""
        self.events += 1
        self.events_by[source] = self.events_by.get(source, 0) + 1
        self.last_raw = "[%s] %s" % (source, repr(items)[:400])
        if self.samples_logged < 3:
            self.samples_logged += 1
            logger.info("TENDANCE exemple (%s) : %s", source, repr(items)[:300])
        self._walk(items, None, 0)

    @staticmethod
    def _num(v):
        return isinstance(v, (int, float, Decimal)) and not isinstance(v, bool)

    def _code_in(self, values):
        for v in values:
            c = getattr(v, "value", v)
            if isinstance(c, str) and _norm(c) in self.codes:
                return c
        return None

    @staticmethod
    def _ts(v):
        v = float(v)
        return v / 1000.0 if v > 1e11 else v

    def _walk(self, obj, code, depth):
        if depth > 3 or obj is None:
            return
        if hasattr(obj, "model_dump"):
            try:
                obj = obj.model_dump()
            except Exception:
                return
        if isinstance(obj, dict):
            c = self._code_in(obj.values()) or code
            ts, price = None, None
            floats = []
            for k, v in obj.items():
                if self._num(v):
                    kl = str(k).lower()
                    if kl in ("timestamp", "time", "ts", "t", "time_ms", "date") or float(v) >= 1e9:
                        ts = ts or self._ts(v)
                    else:
                        floats.append((kl, float(v)))
            for pref in ("close", "value", "price", "close_value", "closevalue", "last", "rate", "quote"):
                for k, v in floats:
                    if k == pref:
                        price = v
                        break
                if price is not None:
                    break
            if price is None and floats:
                price = floats[-1][1]
            if c and price is not None:
                self.add(c, price, ts)
            for v in obj.values():
                if isinstance(v, (list, tuple, dict)) or hasattr(v, "model_dump"):
                    self._walk(v, c, depth + 1)
            return
        if isinstance(obj, (list, tuple)):
            if obj and all((self._num(x) or isinstance(getattr(x, "value", x), str)) for x in obj):
                # une ligne du type ["EURUSD_otc", 1700000000.5, 1.0853] ou [ts, prix, ...]
                c = self._code_in(obj) or code
                nums = [float(x) for x in obj if self._num(x)]
                ts, price = None, None
                for i, v in enumerate(nums):
                    if v >= 1e9 and ts is None:
                        ts = self._ts(v)
                        rest = [x for x in nums[i + 1:] if 0 < x < 1e9]
                        price = rest[0] if rest else None
                        break
                if ts is None:
                    cand = [x for x in nums if 0 < x < 1e9]
                    price = cand[-1] if cand else None
                if c and price is not None:
                    self.add(c, price, ts)
                return
            for it in obj:
                self._walk(it, code, depth + 1)

    # ---------- taux de gain Pocket Option ----------
    def set_payout(self, code, pct):
        key = _norm(code)
        if key in self.codes and 20 <= pct <= 100:
            self.payouts[key] = (round(float(pct), 1), time.time())

    def get_payout(self, sdk_code, max_age=6 * 3600):
        v = self.payouts.get(_norm(sdk_code))
        return v[0] if v and time.time() - v[1] <= max_age else None

    def payouts_info(self):
        now = time.time()
        fresh = [t for (_, t) in self.payouts.values() if now - t <= 6 * 3600]
        return {"known": len(fresh), "updated": max(fresh) if fresh else 0}

    def feed_assets(self, items, source="assets"):
        """Évènements qui décrivent les actifs : on y cherche le gain (payout) de chaque paire."""
        self.events += 1
        self.events_by[source] = self.events_by.get(source, 0) + 1
        self.assets_raw = "[%s] %s" % (source, repr(items)[:500])
        self._walk_assets(items, None, 0)

    def _walk_assets(self, obj, code, depth):
        if depth > 3 or obj is None:
            return
        if hasattr(obj, "model_dump"):
            try:
                obj = obj.model_dump()
            except Exception:
                return
        if isinstance(obj, dict):
            c = self._code_in(obj.values()) or code
            pct = None
            for k, v in obj.items():
                kl = str(k).lower()
                if self._num(v) and any(w in kl for w in ("payout", "profit", "percent", "yield", "return", "rate")) and "loss" not in kl:
                    val = float(v)
                    if 0 < val <= 1.5:
                        val *= 100
                    if 20 <= val <= 100:
                        pct = val
            if c and pct is not None:
                self.set_payout(c, pct)
            for v in obj.values():
                if isinstance(v, (list, tuple, dict)) or hasattr(v, "model_dump"):
                    self._walk_assets(v, c, depth + 1)
            return
        if isinstance(obj, (list, tuple)):
            scal = [x for x in obj if not isinstance(x, (list, tuple, dict)) and not hasattr(x, "model_dump")]
            if scal and self._code_in(scal):
                c = self._code_in(scal)
                nums = [float(x) for x in scal if self._num(x)]
                pct = None
                if len(obj) > 5 and self._num(obj[5]) and 20 <= float(obj[5]) <= 100:
                    pct = float(obj[5])           # format brut Pocket Option : [id, symbole, nom, type, ..., gain, ...]
                else:
                    cand = [x for x in nums if 30 <= x <= 100]
                    pct = cand[0] if cand else None
                if c and pct is not None:
                    self.set_payout(c, pct)
                return
            for it in obj:
                self._walk_assets(it, code, depth + 1)

    # ---------- analyse multi-durées ----------
    def last_price(self, sdk_code):
        dq = self.ticks.get(_norm(sdk_code))
        return dq[-1][1] if dq else None

    def price_at(self, sdk_code, t, tolerance=8.0):
        """Prix connu le plus proche de l'instant t (None si aucun tick à moins de `tolerance` secondes)."""
        dq = self.ticks.get(_norm(sdk_code))
        if not dq:
            return None
        best = min(dq, key=lambda x: abs(x[0] - t))
        return best[1] if abs(best[0] - t) <= tolerance else None

    def analyze(self, sdk_code) -> dict:
        key = _norm(sdk_code)
        now = time.time()
        hit = self._cache.get(key)
        if hit and now - hit[0] < 2.0:
            return hit[1]
        res = self._analyze(key, now)
        self._cache[key] = (now, res)
        return res

    def _analyze(self, key, now) -> dict:
        dq = self.ticks.get(key)
        if not dq or now - dq[-1][0] > STALE_AFTER:
            return {"d": "none", "s": 0, "n": 0}
        scores, rsis = {}, {}
        for name, period, count in TFS:
            closes = self._closes(dq, period, count, now)
            if len(closes) >= MIN_CANDLES:
                scores[name], rsis[name] = self._tf_score(closes)
        n_mid = len(self._closes(dq, 10, 40, now))
        if len(scores) < 2:
            return {"d": "wait", "s": 0, "n": n_mid}
        wsum = sum(TF_WEIGHT[t] for t in scores)
        agg = sum(TF_WEIGHT[t] * sc for t, sc in scores.items()) / wsum
        tfdir = {t: ("up" if sc >= self.TF_DIR else "down" if sc <= -self.TF_DIR else "flat") for t, sc in scores.items()}
        ups = sum(1 for d in tfdir.values() if d == "up")
        downs = sum(1 for d in tfdir.values() if d == "down")
        direction = "flat"
        if agg >= self.AGG_MIN and ups >= 2 and downs == 0:
            direction = "up"
        elif agg <= -self.AGG_MIN and downs >= 2 and ups == 0:
            direction = "down"
        rsi = rsis.get("m", next(iter(rsis.values())))
        ext = (direction == "up" and max(rsis.values()) >= self.RSI_EXT) or (direction == "down" and min(rsis.values()) <= 100 - self.RSI_EXT)
        score = 0 if direction == "flat" else int(round(100 * min(1.0, abs(agg))))
        return {"d": direction, "s": score, "n": n_mid, "rsi": int(round(rsi)), "ext": bool(ext),
                "tf": [tfdir.get(t[0], "-") for t in TFS]}

    @staticmethod
    def _closes(dq, period, count, now):
        horizon = period * count
        buckets = {}
        for ts, p in dq:
            if now - ts <= horizon:
                buckets[int(ts // period)] = p
        return [buckets[k] for k in sorted(buckets)]

    @staticmethod
    def _ema_series(x, span):
        k = 2.0 / (span + 1)
        e = x[0]
        out = [e]
        for p in x[1:]:
            e = p * k + e * (1 - k)
            out.append(e)
        return out

    @staticmethod
    def _rsi(x, n=14):
        d = [b - a for a, b in zip(x, x[1:])][-n:]
        gain = sum(v for v in d if v > 0)
        loss = -sum(v for v in d if v < 0)
        if gain + loss == 0:
            return 50.0
        return 100.0 * gain / (gain + loss)

    def _tf_score(self, closes):
        diffs = [b - a for a, b in zip(closes, closes[1:])]
        mean = sum(diffs) / len(diffs)
        sigma = math.sqrt(sum((v - mean) ** 2 for v in diffs) / max(len(diffs) - 1, 1)) or 1e-12
        e_fast = self._ema_series(closes, 5)
        e_slow = self._ema_series(closes, 13)
        gap = e_fast[-1] - e_slow[-1]
        v_ema = 1 if gap > self.GAP_K * sigma else -1 if gap < -self.GAP_K * sigma else 0
        z = (closes[-1] - closes[0]) / (sigma * math.sqrt(len(diffs)))
        v_slope = 1 if z >= self.Z_VOTE else -1 if z <= -self.Z_VOTE else 0
        m1, m2 = self._ema_series(closes, 6), self._ema_series(closes, 13)
        macd = [a - b for a, b in zip(m1, m2)]
        # ligne MACD (et non l'histogramme) : un trend régulier garde une ligne MACD nette, alors que l'histogramme tombe à zéro
        v_macd = 1 if macd[-1] > self.MACD_K * sigma else -1 if macd[-1] < -self.MACD_K * sigma else 0
        rsi = self._rsi(closes)
        v_rsi = 1 if rsi >= 55 else -1 if rsi <= 45 else 0
        off = closes[-1] - e_slow[-1]
        v_pos = 1 if off > self.POS_K * sigma else -1 if off < -self.POS_K * sigma else 0
        return (v_ema + v_slope + v_macd + v_rsi + v_pos) / 5.0, rsi


class SignalEngine:
    """Repère les paires dont la tendance est nette ET confirmée sur plusieurs durées, de façon stable."""
    MIN_SCORE = 95           # score minimal pour une ALERTE d'entrée (la liste des paires, elle, montre dès 70)
    CONFIRM_STEPS = 8        # 8 contrôles de suite (~40 s) avant de signaler
    COOLDOWN = 600           # une même paire n'est re-signalée qu'après 10 minutes
    GLOBAL_GAP = 120         # au plus une alerte toutes les 2 minutes, la plus nette d'abord

    def __init__(self, tracker, analyzer=None, min_score=None, confirm_steps=None, cooldown=None, global_gap=None, accept=None):
        self.t = tracker
        self.accept = accept or (lambda r: True)
        self.fn = analyzer or tracker.analyze
        if min_score is not None:
            self.MIN_SCORE = min_score
        if confirm_steps is not None:
            self.CONFIRM_STEPS = confirm_steps
        if cooldown is not None:
            self.COOLDOWN = cooldown
        if global_gap is not None:
            self.GLOBAL_GAP = global_gap
        self.streak = {}     # code -> (sens, nombre de contrôles de suite)
        self.cool = {}       # (code, sens) -> instant du dernier signal envoyé
        self.live = {}       # code -> signal en cours
        self.last_emit = 0.0

    def step(self, pairs):
        """pairs : liste de (code sdk, nom). Retourne les NOUVEAUX signaux à annoncer."""
        now = time.time()
        fresh = []
        for sdk, name in pairs:
            r = self.fn(sdk)
            ok = r["d"] in ("up", "down") and r["s"] >= self.MIN_SCORE and self.accept(r)
            prev = self.streak.get(sdk, (None, 0))
            if ok:
                cnt = prev[1] + 1 if prev[0] == r["d"] else 1
                self.streak[sdk] = (r["d"], cnt)
            else:
                self.streak[sdk] = (None, 0)
                self.live.pop(sdk, None)
                continue
            if cnt >= self.CONFIRM_STEPS:
                sig = {"sdk": sdk, "name": name, "d": r["d"], "s": r["s"], "tf": r.get("tf"), "ext": bool(r.get("ext")), "legs": r.get("legs"), "since": self.live.get(sdk, {}).get("since", now)}
                if self.live.get(sdk, {}).get("d") != r["d"]:
                    sig["since"] = now
                self.live[sdk] = sig
                if now - self.cool.get((sdk, r["d"]), 0) > self.COOLDOWN:
                    fresh.append(dict(sig, price=self.t.last_price(sdk), ts=now))
        if fresh and now - self.last_emit >= self.GLOBAL_GAP:
            best = max(fresh, key=lambda x: x["s"])
            self.cool[(best["sdk"], best["d"])] = now
            self.last_emit = now
            return [best]
        return []

    def live_list(self, limit=5):
        return sorted(self.live.values(), key=lambda x: -x["s"])[:limit]



class ZigzagAnalyzer:
    """Analyse en zigzag : repère une suite de jambes alternées (haussier, baissier, haussier, baissier…)
    sur les derniers prix, puis propose le sens de la prochaine jambe quand le prix revient en bas ou en haut de la zone.
    Lecture indicative : elle ne prédit pas le prochain trade."""
    PERIOD = 5            # secondes par bougie
    COUNT = 90            # bougies analysées (~7 minutes)
    MIN_CANDLES = 40
    REV_K = 2.2           # un retournement compte quand il dépasse REV_K x le bruit moyen d'une bougie
    MIN_LEGS = 4          # jambes alternées nécessaires (ex. haussier, baissier, haussier, baissier)
    ENTRY_ZONE = 0.28     # le prix doit être dans les 28 % bas (achat) ou haut (vente) de la zone
    REG_MIN = 0.45        # régularité minimale des jambes (amplitudes comparables)

    def __init__(self, tracker):
        self.t = tracker
        self._cache = {}

    def analyze(self, sdk_code) -> dict:
        key = _norm(sdk_code)
        now = time.time()
        hit = self._cache.get(key)
        if hit and now - hit[0] < 2.0:
            return hit[1]
        try:
            res = self._analyze(key, now)
        except Exception:
            res = {"d": "none", "s": 0, "n": 0}
        self._cache[key] = (now, res)
        return res

    def _analyze(self, key, now) -> dict:
        dq = self.t.ticks.get(key)
        if not dq or now - dq[-1][0] > STALE_AFTER:
            return {"d": "none", "s": 0, "n": 0}
        closes = TrendTracker._closes(dq, self.PERIOD, self.COUNT, now)
        n = len(closes)
        if n < self.MIN_CANDLES:
            return {"d": "wait", "s": 0, "n": n}
        diffs = [abs(b - a) for a, b in zip(closes, closes[1:])]
        noise = (sum(diffs) / len(diffs)) or 1e-12
        thr = self.REV_K * noise
        pivots = self._pivots(closes, thr)          # [(index, prix, 'H' ou 'L')]
        if len(pivots) < 3:
            return {"d": "flat", "s": 0, "n": n, "legs": []}
        # jambes entre pivots successifs, plus la jambe en cours (dernier pivot -> prix actuel)
        legs = []
        for (i0, p0, _), (i1, p1, _) in zip(pivots, pivots[1:]):
            legs.append(("up" if p1 > p0 else "down", abs(p1 - p0)))
        price = closes[-1]
        cur_leg = abs(price - pivots[-1][1])
        # on garde les jambes terminées les plus récentes
        legs = legs[-6:]
        if len(legs) < self.MIN_LEGS - 1:
            return {"d": "flat", "s": 0, "n": n, "legs": [l[0] for l in legs]}
        amps = [a for _, a in legs]
        mean_amp = sum(amps) / len(amps)
        spread = math.sqrt(sum((a - mean_amp) ** 2 for a in amps) / len(amps))
        regularity = max(0.0, 1.0 - spread / mean_amp) if mean_amp > 0 else 0.0
        hi = max(p for _, p, _ in pivots[-6:])
        lo = min(p for _, p, _ in pivots[-6:])
        rng = hi - lo
        names = [l[0] for l in legs]
        if rng <= 0 or rng < 3 * noise:
            return {"d": "flat", "s": 0, "n": n, "legs": names[-4:]}
        # le motif doit alterner (haussier, baissier, haussier…) avec des jambes de taille comparable
        alternating = all(a != b for a, b in zip(names, names[1:]))
        last_kind = pivots[-1][2]
        piv_pos = (pivots[-1][1] - lo) / rng           # 0 = bas de la zone, 1 = haut de la zone
        fresh = cur_leg / mean_amp                     # part de la nouvelle jambe déjà parcourue
        direction = "flat"
        if alternating and regularity >= self.REG_MIN and cur_leg >= thr and fresh <= 0.6:
            if last_kind == "L" and piv_pos <= self.ENTRY_ZONE and price > pivots[-1][1]:
                direction = "up"      # jambe baissière terminée en bas de zone : la jambe haussière démarre
            elif last_kind == "H" and piv_pos >= 1 - self.ENTRY_ZONE and price < pivots[-1][1]:
                direction = "down"    # jambe haussière terminée en haut de zone : la jambe baissière démarre
        if direction == "flat":
            return {"d": "flat", "s": 0, "n": n, "legs": names[-4:]}
        extremity = (1 - piv_pos / self.ENTRY_ZONE) if direction == "up" else ((piv_pos - (1 - self.ENTRY_ZONE)) / self.ENTRY_ZONE)
        extremity = min(1.0, max(0.0, extremity))
        nlegs = min(len(legs), 6)
        score = 100 * (0.40 * regularity + 0.30 * extremity + 0.30 * min(1.0, (nlegs - 2) / 4.0))
        return {"d": direction, "s": int(round(min(100.0, score))), "n": n, "legs": names[-4:], "pos": int(round(piv_pos * 100)),
                "reg": int(round(regularity * 100))}

    @staticmethod
    def _pivots(closes, thr):
        """Pivots du zigzag : un nouveau sommet/creux est confirmé quand le prix se retourne de plus de `thr`."""
        pivots = []
        trend_dir = 0
        hi_i, hi_p = 0, closes[0]
        lo_i, lo_p = 0, closes[0]
        for i, p in enumerate(closes):
            if trend_dir >= 0 and p > hi_p:
                hi_i, hi_p = i, p
            if trend_dir <= 0 and p < lo_p:
                lo_i, lo_p = i, p
            if trend_dir >= 0 and hi_p - p >= thr:
                pivots.append((hi_i, hi_p, "H"))
                trend_dir = -1
                lo_i, lo_p = i, p
            elif trend_dir <= 0 and p - lo_p >= thr:
                pivots.append((lo_i, lo_p, "L"))
                trend_dir = 1
                hi_i, hi_p = i, p
        return pivots


class ReboundAnalyzer:
    """Analyse Rebond (Bollinger + RSI), pensée pour les trades de 5 secondes.
    Le prix vient de sortir de sa bande normale (moyenne mobile de 20 bougies de 5 s, +/- BB_K écarts-types) avec un RSI extrême,
    dans un marché qui était calme juste avant (pas de tendance de fond). Dès que la bougie repart dans l'autre sens,
    on propose le sens du rebond. Signal très court : il ne vaut que quelques secondes. Lecture indicative."""
    PERIOD = 5
    COUNT = 60            # 5 minutes de bougies de 5 s
    MIN_CANDLES = 40
    BB_N = 20             # bougies de la bande
    BB_K = 2.7            # largeur de la bande (en écarts-types)
    LOOK = 3              # le dépassement doit dater des 3 dernières bougies
    RSI_LO = 25
    RSI_HI = 75
    ER_N = 30             # bougies qui mesurent le régime AVANT le dépassement
    ER_MAX = 0.40         # au-delà : tendance de fond, le rebond est moins probable, on ne signale pas
    STILL_Z = 0.5         # le prix doit encore être étiré (il reste de la place pour revenir)

    def __init__(self, tracker):
        self.t = tracker
        self._cache = {}

    def analyze(self, sdk_code) -> dict:
        key = _norm(sdk_code)
        now = time.time()
        hit = self._cache.get(key)
        if hit and now - hit[0] < 1.0:
            return hit[1]
        try:
            res = self._analyze(key, now)
        except Exception:
            res = {"d": "none", "s": 0, "n": 0}
        self._cache[key] = (now, res)
        return res

    def _z_at(self, closes, idx):
        w = closes[idx - self.BB_N + 1: idx + 1]
        m = sum(w) / len(w)
        sd = math.sqrt(sum((x - m) ** 2 for x in w) / len(w))
        return (closes[idx] - m) / sd if sd > 0 else 0.0

    def _analyze(self, key, now) -> dict:
        dq = self.t.ticks.get(key)
        if not dq or now - dq[-1][0] > STALE_AFTER:
            return {"d": "none", "s": 0, "n": 0}
        closes = TrendTracker._closes(dq, self.PERIOD, self.COUNT, now)
        n = len(closes)
        if n < self.MIN_CANDLES:
            return {"d": "wait", "s": 0, "n": n}
        last = n - 1
        prev_idx = list(range(last - self.LOOK, last))                     # les LOOK bougies avant la dernière
        zs = [self._z_at(closes, i) for i in prev_idx]
        rsis = [TrendTracker._rsi(closes[:i + 1]) for i in prev_idx]
        z_now = self._z_at(closes, last)
        # régime avant le dépassement : efficacité du mouvement (1 = ligne droite, 0 = va-et-vient)
        seg = closes[last - self.LOOK - self.ER_N: last - self.LOOK]
        path = sum(abs(b - a) for a, b in zip(seg, seg[1:])) or 1e-12
        er = abs(seg[-1] - seg[0]) / path
        if er > self.ER_MAX:
            return {"d": "flat", "s": 0, "n": n}
        direction, ext, rs = "flat", 0.0, 0.0
        zmin, zmax = min(zs), max(zs)
        if zmin <= -self.BB_K and min(rsis) <= self.RSI_LO and closes[-1] > closes[-2] and zmin < z_now <= -self.STILL_Z:
            direction = "up"
            ext = min(1.0, (abs(zmin) - self.BB_K) / 0.8)
            rs = min(1.0, max(0.0, (self.RSI_LO - min(rsis)) / 10.0))
        elif zmax >= self.BB_K and max(rsis) >= self.RSI_HI and closes[-1] < closes[-2] and self.STILL_Z <= z_now < zmax:
            direction = "down"
            ext = min(1.0, (zmax - self.BB_K) / 0.8)
            rs = min(1.0, max(0.0, (max(rsis) - self.RSI_HI) / 10.0))
        if direction == "flat":
            return {"d": "flat", "s": 0, "n": n}
        calm = 1.0 - er / self.ER_MAX
        score = int(round(100 * min(1.0, 0.45 + 0.25 * ext + 0.15 * rs + 0.15 * calm)))
        rsi_txt = int(round(min(rsis) if direction == "up" else max(rsis)))
        zx = zmin if direction == "up" else zmax
        return {"d": direction, "s": score, "n": n,
                "info": "RSI %d · écart %.1f σ · marché calme %d %%" % (rsi_txt, abs(zx), int(round(100 * calm)))}


class ImpulseAnalyzer:
    """Analyse Impulsion (cassure) pour les trades de 5 secondes.
    Les 3 dernières bougies de 5 s montent (ou baissent) toutes les 3, d'au moins K_MOVE fois le bruit normal,
    et cassent le plus haut (ou le plus bas) des 30 bougies précédentes, sans que le RSI soit déjà à bout.
    On suit le mouvement. Signal très court. Lecture indicative."""
    PERIOD = 5
    COUNT = 50
    MIN_CANDLES = 36
    BREAK_N = 30          # bougies de référence pour la cassure (~2,5 min)
    BURST = 3             # bougies de l'impulsion
    K_MOVE = 6.0          # taille minimale de l'impulsion, en multiples du bruit moyen d'une bougie
    K_MAX = 15.0          # au-delà : pic brutal (annonce, saut de prix), on ne suit pas

    def __init__(self, tracker):
        self.t = tracker
        self._cache = {}

    def analyze(self, sdk_code) -> dict:
        key = _norm(sdk_code)
        now = time.time()
        hit = self._cache.get(key)
        if hit and now - hit[0] < 1.0:
            return hit[1]
        try:
            res = self._analyze(key, now)
        except Exception:
            res = {"d": "none", "s": 0, "n": 0}
        self._cache[key] = (now, res)
        return res

    def _analyze(self, key, now) -> dict:
        dq = self.t.ticks.get(key)
        if not dq or now - dq[-1][0] > STALE_AFTER:
            return {"d": "none", "s": 0, "n": 0}
        closes = TrendTracker._closes(dq, self.PERIOD, self.COUNT, now)
        n = len(closes)
        if n < self.MIN_CANDLES:
            return {"d": "wait", "s": 0, "n": n}
        ref = closes[-(self.BREAK_N + self.BURST + 1): -self.BURST]       # bougies AVANT l'impulsion (la dernière sert d'ancre)
        noise = (sum(abs(b - a) for a, b in zip(ref, ref[1:])) / max(len(ref) - 1, 1)) or 1e-12
        steps = [closes[-k] - closes[-k - 1] for k in range(self.BURST, 0, -1)]
        mv = closes[-1] - closes[-1 - self.BURST]
        if abs(mv) < self.K_MOVE * noise:
            return {"d": "flat", "s": 0, "n": n}
        base = closes[-(self.BREAK_N + self.BURST): -self.BURST]
        hi, lo = max(base), min(base)
        ratio = abs(mv) / noise
        if ratio > self.K_MAX:
            return {"d": "flat", "s": 0, "n": n}
        direction, brk = "flat", 0.0
        if all(x > 0 for x in steps) and closes[-1] > hi:
            direction = "up"
            brk = min(1.0, (closes[-1] - hi) / (2 * noise))
        elif all(x < 0 for x in steps) and closes[-1] < lo:
            direction = "down"
            brk = min(1.0, (lo - closes[-1]) / (2 * noise))
        if direction == "flat":
            return {"d": "flat", "s": 0, "n": n}
        mag = min(1.0, max(0.0, (ratio - self.K_MOVE) / 5.0))
        calm = 1.0 - min(1.0, max(0.0, (ratio - 8.0) / 7.0))       # les pics très violents valent moins
        score = int(round(100 * min(1.0, 0.45 + 0.25 * mag + 0.15 * brk + 0.15 * calm)))
        return {"d": direction, "s": score, "n": n,
                "info": "%d bougies %s · cassure sur 2,5 min · force x%.1f" % (self.BURST, "▲" if direction == "up" else "▼", ratio)}


class EventSignalEngine:
    """Signaux courts (rebond, impulsion) : annoncés dès que l'analyse les voit, valables TTL secondes,
    puis retirés. Une même paire n'est re-signalée qu'après COOLDOWN secondes."""
    def __init__(self, tracker, analyzer, min_score=60, ttl=30, cooldown=45):
        self.t = tracker
        self.fn = analyzer
        self.MIN_SCORE = min_score
        self.TTL = ttl
        self.COOLDOWN = cooldown
        self.live = {}
        self.cool = {}

    def step(self, pairs):
        now = time.time()
        for k in [k for k, v in self.live.items() if v["exp"] <= now]:
            self.live.pop(k, None)
        fresh = []
        for sdk, name in pairs:
            r = self.fn(sdk)
            if r["d"] not in ("up", "down") or r["s"] < self.MIN_SCORE:
                continue
            cur = self.live.get(sdk)
            if cur and cur["d"] == r["d"]:
                continue
            if now - self.cool.get((sdk, r["d"]), 0) < self.COOLDOWN:
                continue
            sig = {"sdk": sdk, "name": name, "d": r["d"], "s": r["s"], "info": r.get("info", ""), "since": now, "exp": now + self.TTL}
            self.live[sdk] = sig
            self.cool[(sdk, r["d"])] = now
            fresh.append(dict(sig, price=self.t.last_price(sdk), ts=now))
        return fresh

    def live_list(self, limit=5):
        now = time.time()
        return sorted((v for v in self.live.values() if v["exp"] > now), key=lambda x: -x["s"])[:limit]


TRACKER = TrendTracker()

def _strict_trend(r) -> bool:
    """Signal de tendance de meilleure qualité : les 3 durées vont dans le même sens et le marché n'est pas déjà étendu."""
    tf = r.get("tf") or []
    return len(tf) == 3 and all(x == r["d"] for x in tf) and not r.get("ext")


SIGNALS = SignalEngine(TRACKER, accept=_strict_trend)

ZIGZAG = ZigzagAnalyzer(TRACKER)
# Zigzag : alerte dès 75 %, confirmée sur 6 contrôles (~30 s), une même paire n'est re-signalée qu'après 5 minutes
SIGNALS_ZZ = SignalEngine(TRACKER, analyzer=ZIGZAG.analyze, min_score=75, confirm_steps=6, cooldown=300, global_gap=90)

REBOUND = ReboundAnalyzer(TRACKER)
SIGNALS_RB = EventSignalEngine(TRACKER, REBOUND.analyze, min_score=60, ttl=30, cooldown=45)

IMPULSE = ImpulseAnalyzer(TRACKER)
SIGNALS_IMP = EventSignalEngine(TRACKER, IMPULSE.analyze, min_score=60, ttl=25, cooldown=45)
