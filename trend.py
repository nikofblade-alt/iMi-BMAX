"""Moteur d'analyse temps réel iMi BMAX (lecture indicative, jamais une garantie de gain).

Inclut :
- TrendTracker (multi-durées EMA + pente + MACD + RSI + position + extraction stricte des payouts + déduplication des ticks)
- Trend, Zigzag, Rebond (Bollinger + RSI), Impulsion (cassure)
- Plancher / Plafond v2 (souple : plus de mode strict ni de crash IndexError cs[-60])
- Double Creux / Double Sommet (W / M)
- Pullback EMA (repli en tendance)
- Squeeze Bollinger -> Cassure
- Price Action (Pin Bar / Avalement)
"""
import logging
import math
import re
import time
from collections import deque
from decimal import Decimal

logger = logging.getLogger(__name__)

TFS = (("c", 5, 40), ("m", 10, 40), ("l", 30, 40))
TF_WEIGHT = {"c": 0.3, "m": 0.4, "l": 0.3}
MIN_CANDLES = 20
STALE_AFTER = 45


def _norm(code) -> str:
    c = str(getattr(code, "value", code)).lower().lstrip("#")
    c = re.sub(r"_otc$", "", c)
    return re.sub(r"[^a-z0-9]", "", c)


class TrendTracker:
    Z_VOTE = 1.15
    GAP_K = 0.22
    MACD_K = 0.08
    POS_K = 0.22
    TF_DIR = 0.55
    AGG_MIN = 0.72
    RSI_EXT = 78

    def __init__(self):
        self.ticks = {}
        self.codes = {}
        self.owner = None
        self.samples_logged = 0
        self._cache = {}
        self.received = 0
        self.events = 0
        self.last_raw = ""
        self.subscribed = 0
        self.events_by = {}
        self.payouts = {}
        self.assets_raw = ""

    def register(self, sdk_codes):
        for c in sdk_codes:
            self.codes[_norm(c)] = c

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
        t = ts or time.time()
        # évite deux ticks identiques au même instant
        if dq and abs(dq[-1][0] - t) < 0.05 and dq[-1][1] == price:
            return
        dq.append((t, price))
        self.received += 1

    def feed(self, items, source="?"):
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

    # ---------- payouts (strict : ne confond plus les ID d'actifs avec le gain %) ----------
    def set_payout(self, code, pct):
        key = _norm(code)
        if key in self.codes and 20 <= pct <= 99:
            self.payouts[key] = (round(float(pct), 1), time.time())

    def get_payout(self, sdk_code, max_age=24 * 3600):
        v = self.payouts.get(_norm(sdk_code))
        return v[0] if v and time.time() - v[1] <= max_age else None

    def payouts_info(self):
        now = time.time()
        fresh = [t for (_, t) in self.payouts.values() if now - t <= 24 * 3600]
        return {"known": len(fresh), "updated": max(fresh) if fresh else 0}

    def feed_assets(self, items, source="assets"):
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
                if (
                    self._num(v)
                    and any(w in kl for w in ("payout", "profit", "percent", "yield", "return"))
                    and not any(bad in kl for bad in ("loss", "id", "min", "max", "time"))
                ):
                    val = float(v)
                    if 0 < val <= 1.0:
                        val *= 100
                    if 20 <= val <= 99:
                        pct = val
            if c and pct is not None:
                self.set_payout(c, pct)
            for v in obj.values():
                if isinstance(v, (list, tuple, dict)) or hasattr(v, "model_dump"):
                    self._walk_assets(v, c, depth + 1)
            return
        if isinstance(obj, (list, tuple)):
            scal = [x for x in obj if not isinstance(x, (list, tuple, dict)) and not hasattr(x, "model_dump")]
            c = self._code_in(scal) if scal else None
            if c and len(obj) > 5 and self._num(obj[5]):
                val = float(obj[5])
                if 20 <= val <= 99:
                    self.set_payout(c, val)
                return
            for it in obj:
                if isinstance(it, (list, tuple, dict)) or hasattr(it, "model_dump"):
                    self._walk_assets(it, c or code, depth + 1)

    # ---------- outils partagés ----------
    def last_price(self, sdk_code):
        dq = self.ticks.get(_norm(sdk_code))
        return dq[-1][1] if dq else None

    def price_at(self, sdk_code, t, tolerance=8.0):
        dq = self.ticks.get(_norm(sdk_code))
        if not dq:
            return None
        best = min(dq, key=lambda x: abs(x[0] - t))
        return best[1] if abs(best[0] - t) <= tolerance else None

    @staticmethod
    def _closes(dq, period, count, now):
        horizon = period * count
        buckets = {}
        for ts, p in dq:
            if now - ts <= horizon:
                buckets[int(ts // period)] = p
        return [buckets[k] for k in sorted(buckets)]

    @staticmethod
    def _candles(dq, period, count, now):
        horizon, b = period * count, {}
        for ts, p in dq:
            if now - ts <= horizon:
                k = int(ts // period)
                c = b.get(k)
                if c is None:
                    b[k] = [p, p, p, p]
                else:
                    c[1] = max(c[1], p)
                    c[2] = min(c[2], p)
                    c[3] = p
        return [tuple(b[k]) for k in sorted(b)]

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

    # ---------- analyse de tendance ----------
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
        ext = (direction == "up" and max(rsis.values()) >= self.RSI_EXT) or (
            direction == "down" and min(rsis.values()) <= 100 - self.RSI_EXT
        )
        score = 0 if direction == "flat" else int(round(100 * min(1.0, abs(agg))))
        return {
            "d": direction,
            "s": score,
            "n": n_mid,
            "rsi": int(round(rsi)),
            "ext": bool(ext),
            "tf": [tfdir.get(t[0], "-") for t in TFS],
        }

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
        v_macd = 1 if macd[-1] > self.MACD_K * sigma else -1 if macd[-1] < -self.MACD_K * sigma else 0
        rsi = self._rsi(closes)
        v_rsi = 1 if rsi >= 54 else -1 if rsi <= 46 else 0
        off = closes[-1] - e_slow[-1]
        v_pos = 1 if off > self.POS_K * sigma else -1 if off < -self.POS_K * sigma else 0
        return (v_ema + v_slope + v_macd + v_rsi + v_pos) / 5.0, rsi


class SignalEngine:
    MIN_SCORE = 85
    CONFIRM_STEPS = 5
    COOLDOWN = 420
    GLOBAL_GAP = 90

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
        self.streak = {}
        self.cool = {}
        self.live = {}
        self.last_emit = 0.0

    def step(self, pairs):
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
                sig = {
                    "sdk": sdk,
                    "name": name,
                    "d": r["d"],
                    "s": r["s"],
                    "tf": r.get("tf"),
                    "ext": bool(r.get("ext")),
                    "legs": r.get("legs"),
                    "info": r.get("info", ""),
                    "since": self.live.get(sdk, {}).get("since", now),
                }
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

    def live_list(self, limit=8):
        return sorted(self.live.values(), key=lambda x: -x["s"])[:limit]


class EventSignalEngine:
    def __init__(self, tracker, analyzer, min_score=55, ttl=35, cooldown=60):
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
            sig = {
                "sdk": sdk,
                "name": name,
                "d": r["d"],
                "s": r["s"],
                "info": r.get("info", ""),
                "since": now,
                "exp": now + self.TTL,
            }
            self.live[sdk] = sig
            self.cool[(sdk, r["d"])] = now
            fresh.append(dict(sig, price=self.t.last_price(sdk), ts=now))
        return fresh

    def live_list(self, limit=8):
        now = time.time()
        return sorted((v for v in self.live.values() if v["exp"] > now), key=lambda x: -x["s"])[:limit]


class ZigzagAnalyzer:
    PERIOD = 5
    COUNT = 90
    MIN_CANDLES = 40
    REV_K = 2.0
    MIN_LEGS = 3
    ENTRY_ZONE = 0.32
    REG_MIN = 0.40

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
        pivots = self._pivots(closes, thr)
        if len(pivots) < 3:
            return {"d": "flat", "s": 0, "n": n, "legs": []}
        legs = [("up" if p1 > p0 else "down", abs(p1 - p0)) for (_, p0, _), (_, p1, _) in zip(pivots, pivots[1:])][-6:]
        names = [l[0] for l in legs]
        if len(legs) < self.MIN_LEGS - 1:
            return {"d": "flat", "s": 0, "n": n, "legs": names}
        amps = [a for _, a in legs]
        mean_amp = sum(amps) / len(amps)
        spread = math.sqrt(sum((a - mean_amp) ** 2 for a in amps) / len(amps))
        regularity = max(0.0, 1.0 - spread / mean_amp) if mean_amp > 0 else 0.0
        hi = max(p for _, p, _ in pivots[-6:])
        lo = min(p for _, p, _ in pivots[-6:])
        rng = hi - lo
        if rng <= 0 or rng < 3 * noise:
            return {"d": "flat", "s": 0, "n": n, "legs": names[-4:]}
        alternating = all(a != b for a, b in zip(names, names[1:]))
        last_kind = pivots[-1][2]
        price = closes[-1]
        cur_leg = abs(price - pivots[-1][1])
        piv_pos = (pivots[-1][1] - lo) / rng
        fresh = cur_leg / mean_amp if mean_amp else 1.0
        direction = "flat"
        if alternating and regularity >= self.REG_MIN and cur_leg >= thr and fresh <= 0.65:
            if last_kind == "L" and piv_pos <= self.ENTRY_ZONE and price > pivots[-1][1]:
                direction = "up"
            elif last_kind == "H" and piv_pos >= 1 - self.ENTRY_ZONE and price < pivots[-1][1]:
                direction = "down"
        if direction == "flat":
            return {"d": "flat", "s": 0, "n": n, "legs": names[-4:]}
        extremity = (1 - piv_pos / self.ENTRY_ZONE) if direction == "up" else ((piv_pos - (1 - self.ENTRY_ZONE)) / self.ENTRY_ZONE)
        score = int(round(min(100.0, 100 * (0.40 * regularity + 0.30 * max(0.0, min(1.0, extremity)) + 0.30 * min(1.0, (len(legs) - 1) / 4.0)))))
        return {"d": direction, "s": score, "n": n, "legs": names[-4:], "pos": int(round(piv_pos * 100))}

    @staticmethod
    def _pivots(closes, thr):
        pivots, trend_dir = [], 0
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
    PERIOD = 5
    COUNT = 60
    MIN_CANDLES = 36
    BB_N = 20
    BB_K = 2.4
    LOOK = 3
    RSI_LO = 28
    RSI_HI = 72
    ER_N = 25
    ER_MAX = 0.45
    STILL_Z = 0.4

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
        prev_idx = list(range(last - self.LOOK, last))
        zs = [self._z_at(closes, i) for i in prev_idx]
        rsis = [TrendTracker._rsi(closes[:i + 1]) for i in prev_idx]
        z_now = self._z_at(closes, last)
        start_seg = max(0, last - self.LOOK - self.ER_N)
        seg = closes[start_seg: last - self.LOOK]
        if len(seg) < 5:
            return {"d": "wait", "s": 0, "n": n}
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
        score = int(round(100 * min(1.0, 0.50 + 0.22 * ext + 0.14 * rs + 0.14 * calm)))
        rsi_txt = int(round(min(rsis) if direction == "up" else max(rsis)))
        zx = zmin if direction == "up" else zmax
        return {"d": direction, "s": score, "n": n, "info": "RSI %d · écart %.1f σ · calme %d %%" % (rsi_txt, abs(zx), int(round(100 * calm)))}


class ImpulseAnalyzer:
    PERIOD = 5
    COUNT = 50
    MIN_CANDLES = 32
    BREAK_N = 25
    BURST = 3
    K_MOVE = 4.8
    K_MAX = 15.0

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
        ref = closes[-(self.BREAK_N + self.BURST + 1): -self.BURST]
        noise = (sum(abs(b - a) for a, b in zip(ref, ref[1:])) / max(len(ref) - 1, 1)) or 1e-12
        steps = [closes[-k] - closes[-k - 1] for k in range(self.BURST, 0, -1)]
        mv = closes[-1] - closes[-1 - self.BURST]
        ratio = abs(mv) / noise
        if ratio < self.K_MOVE or ratio > self.K_MAX:
            return {"d": "flat", "s": 0, "n": n}
        base = closes[-(self.BREAK_N + self.BURST): -self.BURST]
        hi, lo = max(base), min(base)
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
        calm = 1.0 - min(1.0, max(0.0, (ratio - 8.0) / 7.0))
        score = int(round(100 * min(1.0, 0.50 + 0.22 * mag + 0.14 * brk + 0.14 * calm)))
        return {"d": direction, "s": score, "n": n, "info": "%d bougies %s · cassure · force ×%.1f" % (self.BURST, "▲" if direction == "up" else "▼", ratio)}


class SupportResistanceAnalyzer:
    """Plancher / Plafond v2 — version souple et réactive (fin du mode strict et du bug IndexError cs[-60])."""
    PERIOD = 10
    COUNT = 80
    MIN_CANDLES = 25
    TOL_RNG = 0.12
    WICK_MIN = 0.25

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
            logger.exception("Analyse plancher/plafond v2")
            res = {"d": "none", "s": 0, "n": 0}
        self._cache[key] = (now, res)
        return res

    def _analyze(self, key, now) -> dict:
        dq = self.t.ticks.get(key)
        if not dq or now - dq[-1][0] > STALE_AFTER:
            return {"d": "none", "s": 0, "n": 0}
        allc = TrendTracker._candles(dq, self.PERIOD, self.COUNT, now)
        n = len(allc)
        if n < self.MIN_CANDLES:
            return {"d": "wait", "s": 0, "n": n}

        cs = allc[:-1]
        if len(cs) < 20:
            return {"d": "wait", "s": 0, "n": n}

        cur = cs[-1]
        o, h, l, c = cur
        price = allc[-1][3]
        rng = max(x[1] for x in cs) - min(x[2] for x in cs)
        noise = sum(x[1] - x[2] for x in cs) / len(cs) or 1e-12
        if rng <= 2.2 * noise:
            return {"d": "flat", "s": 0, "n": n, "why": "range étroit"}

        tol = max(0.8 * noise, self.TOL_RNG * rng)
        floor = min(x[2] for x in cs[:-2])
        ceil = max(x[1] for x in cs[:-2])
        floor_hits = sum(1 for x in cs[:-1] if abs(x[2] - floor) <= tol)
        ceil_hits = sum(1 for x in cs[:-1] if abs(x[1] - ceil) <= tol)

        rc = max(h - l, 1e-12)
        lower_wick = (min(o, c) - l) / rc
        upper_wick = (h - max(o, c)) / rc

        if floor_hits >= 1 and l <= floor + tol and c >= floor and (lower_wick >= self.WICK_MIN or c > o) and price >= c - 0.3 * noise:
            score = min(96, int(round(56 + min(18, floor_hits * 6) + min(12, lower_wick * 28) + (6 if price > c else 0))))
            return {
                "d": "up",
                "s": score,
                "n": n,
                "floor": round(floor, 6),
                "ceil": round(ceil, 6),
                "info": "Rebond plancher %.5g · %d contact(s) · mèche %d %%" % (floor, floor_hits + 1, int(round(lower_wick * 100))),
            }

        if ceil_hits >= 1 and h >= ceil - tol and c <= ceil and (upper_wick >= self.WICK_MIN or c < o) and price <= c + 0.3 * noise:
            score = min(96, int(round(56 + min(18, ceil_hits * 6) + min(12, upper_wick * 28) + (6 if price < c else 0))))
            return {
                "d": "down",
                "s": score,
                "n": n,
                "floor": round(floor, 6),
                "ceil": round(ceil, 6),
                "info": "Rejet plafond %.5g · %d contact(s) · mèche %d %%" % (ceil, ceil_hits + 1, int(round(upper_wick * 100))),
            }

        return {"d": "flat", "s": 0, "n": n, "floor": round(floor, 6), "ceil": round(ceil, 6)}


class DoublePatternAnalyzer:
    """Double Creux (W -> Haussier) / Double Sommet (M -> Baissier)."""
    PERIOD = 5
    COUNT = 70
    MIN_CANDLES = 28

    def __init__(self, tracker):
        self.t = tracker
        self._cache = {}

    def analyze(self, sdk_code) -> dict:
        key = _norm(sdk_code)
        now = time.time()
        hit = self._cache.get(key)
        if hit and now - hit[0] < 1.5:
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

        w = closes[-32:]
        rng = max(w) - min(w)
        if rng <= 0:
            return {"d": "flat", "s": 0, "n": n}
        tol = rng * 0.14
        half = len(w) // 2
        left, right = w[:half], w[half:]

        l1 = min(left)
        l2 = min(right[:-1]) if len(right) > 2 else min(right)
        neck_w = max(w[w.index(l1):]) if w.index(l1) < len(w) - 2 else max(w)
        if abs(l1 - l2) <= tol and w[-1] > w[-2] and (w[-1] - l2) >= 0.25 * (neck_w - l2) and (w[-1] - l2) <= 0.95 * (neck_w - l2 + 1e-12):
            sym = 1.0 - abs(l1 - l2) / max(tol, 1e-12)
            score = int(round(min(94, 58 + 24 * sym + 10 * min(1.0, (w[-1] - w[-2]) / (rng * 0.15 + 1e-12)))))
            return {"d": "up", "s": score, "n": n, "info": "Double creux (W) · rebond vers ligne de cou"}

        h1 = max(left)
        h2 = max(right[:-1]) if len(right) > 2 else max(right)
        neck_m = min(w[w.index(h1):]) if w.index(h1) < len(w) - 2 else min(w)
        if abs(h1 - h2) <= tol and w[-1] < w[-2] and (h2 - w[-1]) >= 0.25 * (h2 - neck_m) and (h2 - w[-1]) <= 0.95 * (h2 - neck_m + 1e-12):
            sym = 1.0 - abs(h1 - h2) / max(tol, 1e-12)
            score = int(round(min(94, 58 + 24 * sym + 10 * min(1.0, (w[-2] - w[-1]) / (rng * 0.15 + 1e-12)))))
            return {"d": "down", "s": score, "n": n, "info": "Double sommet (M) · rejet sous ligne de cou"}

        return {"d": "flat", "s": 0, "n": n}


class EmaPullbackAnalyzer:
    """Pullback sur EMA 9 dans une tendance EMA 9 / EMA 21 établie."""
    PERIOD = 5
    COUNT = 60
    MIN_CANDLES = 28

    def __init__(self, tracker):
        self.t = tracker
        self._cache = {}

    def analyze(self, sdk_code) -> dict:
        key = _norm(sdk_code)
        now = time.time()
        hit = self._cache.get(key)
        if hit and now - hit[0] < 1.5:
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

        e9 = TrendTracker._ema_series(closes, 9)
        e21 = TrendTracker._ema_series(closes, 21)
        diffs = [abs(b - a) for a, b in zip(closes[-20:], closes[-19:])]
        noise = (sum(diffs) / len(diffs)) or 1e-12
        gap = e9[-1] - e21[-1]

        if gap > 0.5 * noise and e9[-1] > e9[-4] and abs(closes[-2] - e9[-2]) <= 0.9 * noise and closes[-1] > closes[-2] and closes[-1] > e9[-1]:
            score = int(round(min(95, 60 + min(24, (gap / noise) * 10))))
            return {"d": "up", "s": score, "n": n, "info": "Repli sur EMA 9 · reprise haussière"}

        if gap < -0.5 * noise and e9[-1] < e9[-4] and abs(closes[-2] - e9[-2]) <= 0.9 * noise and closes[-1] < closes[-2] and closes[-1] < e9[-1]:
            score = int(round(min(95, 60 + min(24, (abs(gap) / noise) * 10))))
            return {"d": "down", "s": score, "n": n, "info": "Repli sur EMA 9 · reprise baissière"}

        return {"d": "flat", "s": 0, "n": n}


class SqueezeBreakoutAnalyzer:
    """Squeeze Bollinger -> Cassure."""
    PERIOD = 5
    COUNT = 60
    MIN_CANDLES = 32
    BB_N = 20

    def __init__(self, tracker):
        self.t = tracker
        self._cache = {}

    def analyze(self, sdk_code) -> dict:
        key = _norm(sdk_code)
        now = time.time()
        hit = self._cache.get(key)
        if hit and now - hit[0] < 1.5:
            return hit[1]
        try:
            res = self._analyze(key, now)
        except Exception:
            res = {"d": "none", "s": 0, "n": 0}
        self._cache[key] = (now, res)
        return res

    @staticmethod
    def _band_width(window):
        m = sum(window) / len(window)
        sd = math.sqrt(sum((x - m) ** 2 for x in window) / len(window))
        return m, sd, (2.0 * sd / abs(m) if m else 0.0)

    def _analyze(self, key, now) -> dict:
        dq = self.t.ticks.get(key)
        if not dq or now - dq[-1][0] > STALE_AFTER:
            return {"d": "none", "s": 0, "n": 0}
        closes = TrendTracker._closes(dq, self.PERIOD, self.COUNT, now)
        n = len(closes)
        if n < self.MIN_CANDLES:
            return {"d": "wait", "s": 0, "n": n}

        hist_bw = [self._band_width(closes[i - self.BB_N:i])[2] for i in range(self.BB_N, n)]
        if len(hist_bw) < 8:
            return {"d": "wait", "s": 0, "n": n}
        m, sd, prev_bw = self._band_width(closes[-self.BB_N - 1:-1])
        avg_bw = sum(hist_bw[:-1]) / max(len(hist_bw) - 1, 1)
        if prev_bw > 0.85 * avg_bw or sd <= 0:
            return {"d": "flat", "s": 0, "n": n}

        upper, lower = m + 1.9 * sd, m - 1.9 * sd
        last, prev = closes[-1], closes[-2]
        if last > upper and prev <= upper:
            score = int(round(min(94, 62 + 25 * min(1.0, (last - upper) / (sd + 1e-12)))))
            return {"d": "up", "s": score, "n": n, "info": "Compression Bollinger · cassure haussière"}
        if last < lower and prev >= lower:
            score = int(round(min(94, 62 + 25 * min(1.0, (lower - last) / (sd + 1e-12)))))
            return {"d": "down", "s": score, "n": n, "info": "Compression Bollinger · cassure baissière"}
        return {"d": "flat", "s": 0, "n": n}


class PriceActionAnalyzer:
    """Pin Bar & Avalement (Action du prix pure) pour trades courts 5 s."""
    PERIOD = 5
    COUNT = 40
    MIN_CANDLES = 16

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
        allc = TrendTracker._candles(dq, self.PERIOD, self.COUNT, now)
        n = len(allc)
        if n < self.MIN_CANDLES:
            return {"d": "wait", "s": 0, "n": n}
        cs = allc[:-1]
        prev, cur = cs[-2], cs[-1]
        noise = sum(x[1] - x[2] for x in cs[-12:]) / min(12, len(cs)) or 1e-12
        po, ph, pl, pc = prev
        o, h, l, c = cur
        rc = h - l
        body = abs(c - o)
        pbody = abs(pc - po)
        if rc < 0.9 * noise:
            return {"d": "flat", "s": 0, "n": n}

        lw = min(o, c) - l
        uw = h - max(o, c)

        if lw >= 0.62 * rc and body <= 0.32 * rc:
            score = int(round(min(92, 60 + 28 * (lw / rc - 0.5))))
            return {"d": "up", "s": score, "n": n, "info": "Pin Bar haussier · mèche basse %d %%" % int(round(100 * lw / rc))}
        if uw >= 0.62 * rc and body <= 0.32 * rc:
            score = int(round(min(92, 60 + 28 * (uw / rc - 0.5))))
            return {"d": "down", "s": score, "n": n, "info": "Pin Bar baissier · mèche haute %d %%" % int(round(100 * uw / rc))}
        if pc < po and c > o and body >= 1.25 * max(pbody, 0.3 * noise) and c >= po and o <= pc:
            score = int(round(min(93, 62 + 18 * min(1.0, body / (2 * noise)))))
            return {"d": "up", "s": score, "n": n, "info": "Avalement haussier confirmé"}
        if pc > po and c < o and body >= 1.25 * max(pbody, 0.3 * noise) and c <= po and o >= pc:
            score = int(round(min(93, 62 + 18 * min(1.0, body / (2 * noise)))))
            return {"d": "down", "s": score, "n": n, "info": "Avalement baissier confirmé"}

        return {"d": "flat", "s": 0, "n": n}


TRACKER = TrendTracker()


def _strict_trend(r) -> bool:
    tf = r.get("tf") or []
    return len(tf) == 3 and all(x == r["d"] for x in tf) and not r.get("ext")


SIGNALS = SignalEngine(TRACKER, accept=_strict_trend)

ZIGZAG = ZigzagAnalyzer(TRACKER)
SIGNALS_ZZ = SignalEngine(TRACKER, analyzer=ZIGZAG.analyze, min_score=70, confirm_steps=4, cooldown=240, global_gap=75)

REBOUND = ReboundAnalyzer(TRACKER)
SIGNALS_RB = EventSignalEngine(TRACKER, REBOUND.analyze, min_score=58, ttl=30, cooldown=45)

IMPULSE = ImpulseAnalyzer(TRACKER)
SIGNALS_IMP = EventSignalEngine(TRACKER, IMPULSE.analyze, min_score=58, ttl=25, cooldown=45)

SR = SupportResistanceAnalyzer(TRACKER)
SIGNALS_SR = EventSignalEngine(TRACKER, SR.analyze, min_score=55, ttl=35, cooldown=90)

WM = DoublePatternAnalyzer(TRACKER)
SIGNALS_WM = EventSignalEngine(TRACKER, WM.analyze, min_score=58, ttl=35, cooldown=90)

PB = EmaPullbackAnalyzer(TRACKER)
SIGNALS_PB = EventSignalEngine(TRACKER, PB.analyze, min_score=60, ttl=30, cooldown=75)

SQ = SqueezeBreakoutAnalyzer(TRACKER)
SIGNALS_SQ = EventSignalEngine(TRACKER, SQ.analyze, min_score=62, ttl=30, cooldown=90)

PA = PriceActionAnalyzer(TRACKER)
SIGNALS_PA = EventSignalEngine(TRACKER, PA.analyze, min_score=60, ttl=25, cooldown=60)
