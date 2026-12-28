"""Pocket Option live access (unofficial SDK).

Corrections combinées :
- Écouteurs de flux et de payouts attachés AVANT connect() pour capter la liste initiale des actifs.
- Une seule connexion (`TRACKER.owner`) alimente les prix/payouts, avec reprise automatique si le flux gèle (> 15 s).
- Les erreurs passagères de trading ne sont plus transformées aveuglément en AssetError.
"""
import asyncio
import json
import logging
import os
import time

from pocket_option import PocketOptionClient
from pocket_option.constants import Regions
from pocket_option.contrib.default_init import default_init
from pocket_option.models import Asset, AuthorizationData, DealAction

logger = logging.getLogger(__name__)

try:
    from trend import TRACKER
except Exception:
    TRACKER = None

REAL_REGION = os.getenv("PO_REGION", "EUROPA")


class POError(Exception):
    pass


class AssetError(POError):
    """La paire est inconnue du SDK ou explicitement fermée par Pocket Option."""


def parse_ssid(text: str) -> dict:
    """Accepte le message navigateur `42["auth",{...}]` ou l'objet JSON nu."""
    t = (text or "").strip()
    try:
        if t.startswith("42"):
            data = json.loads(t[2:])[1]
        else:
            data = json.loads(t)
    except Exception:
        raise POError("SSID illisible : colle le message complet qui commence par 42[\"auth\",...")
    if not isinstance(data, dict) or not data.get("session") or not data.get("uid"):
        raise POError("SSID incomplet : il faut au moins session et uid.")
    return {
        "session": str(data["session"]),
        "isDemo": 1 if int(data.get("isDemo", 1)) else 0,
        "uid": int(data["uid"]),
        "platform": int(data.get("platform", 2)),
    }


class POLive:
    def __init__(self, auth: dict):
        self.auth = auth
        self.is_demo = auth["isDemo"]
        self.client = None
        self.balance = None

    @property
    def connected(self) -> bool:
        return self.client is not None and self.client.is_authorized

    def _attach_trend_handlers(self, client):
        """Attache les écouteurs AVANT connect() pour capter la liste initiale des actifs et payouts."""
        if TRACKER is None or not TRACKER.codes or client is None:
            return

        def make_handler(name):
            is_assets = any(w in name for w in ("asset", "payout", "profit"))

            async def _handler(items):
                if TRACKER.owner is not None and TRACKER.owner is not self and TRACKER.owner.connected:
                    last_tick = max((dq[-1][0] for dq in list(TRACKER.ticks.values()) if dq), default=0)
                    if time.time() - last_tick < 15:
                        return
                try:
                    if is_assets:
                        TRACKER.feed_assets(items, name)
                    else:
                        TRACKER.feed(items, name)
                except Exception:
                    pass
            return _handler

        names = [
            n for n in dir(client.on)
            if not n.startswith("_") and any(
                w in n for w in ("close_value", "stream", "history", "candle", "tick", "price", "quote", "asset", "payout", "profit")
            )
        ]
        if "update_close_value" not in names:
            names.append("update_close_value")
        for n in names:
            try:
                getattr(client.on, n)(make_handler(n))
            except Exception as exc:
                logger.info("TENDANCE évènement %s non suivi : %s", n, exc)

    async def connect(self, timeout: float = 15.0):
        await self.close()
        client = PocketOptionClient()
        authorization = AuthorizationData.model_validate(
            {**self.auth, "isFastHistory": True, "isOptimized": True}
        )
        default_init(client, authorization=authorization, sub_assets=[])

        @client.on.balance_success_update
        async def _on_balance(ev):
            if int(ev.is_demo) == self.is_demo:
                self.balance = float(ev.balance)

        self._attach_trend_handlers(client)
        self.client = client
        try:
            region = Regions.DEMO if self.is_demo else Regions[REAL_REGION]
            await client.connect(region)
            await client.wait_for_authorization(timeout)
        except Exception as exc:
            await self.close()
            raise POError("Connexion Pocket Option impossible ou SSID expiré : %s" % exc)
        try:
            await client.emit.update_balance()
            for _ in range(60):
                if self.balance is not None:
                    break
                await asyncio.sleep(0.1)
        except Exception:
            logger.exception("Lecture du solde impossible")
        try:
            await self._start_trend()
        except Exception:
            logger.exception("Flux de prix indisponible")

    async def _start_trend(self):
        """S'abonne aux prix des paires depuis un owner unique (reprend la main si le flux gèle > 15 s)."""
        if TRACKER is None or not TRACKER.codes or self.client is None:
            return
        client = self.client

        last_tick = max((dq[-1][0] for dq in list(TRACKER.ticks.values()) if dq), default=0)
        owner = TRACKER.owner
        if owner is not None and owner is not self and owner.connected and (time.time() - last_tick < 15):
            return

        TRACKER.owner = self
        done = 0
        for code in list(TRACKER.codes.values()):
            try:
                asset = Asset(code)
            except Exception:
                continue
            for args in ((asset,), (asset, 5)):
                try:
                    await client.emit.subscribe_to_asset(*args)
                    done += 1
                    break
                except TypeError:
                    continue
                except Exception as exc:
                    logger.info("TENDANCE abonnement refusé pour %s : %s", code, exc)
                    break
            await asyncio.sleep(0.05)
        TRACKER.subscribed = done
        logger.info("TENDANCE : %d paires suivies (owner unique)", done)

    async def close(self):
        c, self.client = self.client, None
        if TRACKER is not None and TRACKER.owner is self:
            TRACKER.owner = None
        if c is not None:
            try:
                await c.disconnect()
            except Exception:
                pass

    async def trade(self, sdk_asset: str, direction: str, stake: float, duration: int):
        """Ouvre un trade et attend sa clôture. Retourne (status, pnl, balance)."""
        if not self.connected:
            raise POError("Non connecté à Pocket Option.")
        try:
            asset = Asset(sdk_asset)
        except ValueError:
            raise AssetError("Actif inconnu du SDK : %s" % sdk_asset)
        action = DealAction.CALL if direction == "call" else DealAction.PUT
        bal0 = self.balance
        try:
            deal = await self.client.deals.open_deal(
                asset=asset, amount=stake, action=action, time=duration, is_demo=self.is_demo
            )
        except asyncio.TimeoutError:
            raise POError("Pocket Option n'a pas répondu à temps.")
        except Exception as exc:
            msg = str(exc) or type(exc).__name__
            low = msg.lower()
            if any(w in low for w in ("asset", "symbol", "closed", "not found", "invalid asset", "disabled", "market is closed")):
                raise AssetError("Actif indisponible : %s" % msg)
            raise POError(msg)

        res = None
        for attempt in range(2):
            try:
                res = await self.client.deals.check_deal_result(wait_time=duration + 20, deal=deal)
                break
            except Exception as exc:
                logger.warning("Résultat du trade non reçu (essai %d) : %s", attempt + 1, exc)
        if res is None:
            return await self._result_from_balance(bal0, stake)
        profit = float(res.profit)
        if profit > 0:
            status, pnl = "win", round(profit, 2)
        elif profit < 0:
            status, pnl = "loss", round(profit, 2)
        else:
            op, cl = float(res.open_price or 0), float(res.close_price or 0)
            if op and cl and op == cl:
                status, pnl = "draw", 0.0
            else:
                status, pnl = "loss", -round(stake, 2)
        try:
            await self.client.emit.update_balance()
        except Exception:
            pass
        return status, pnl, None

    async def _result_from_balance(self, bal0, stake):
        try:
            await self.client.emit.update_balance()
            await asyncio.sleep(1.5)
        except Exception:
            pass
        bal1 = self.balance
        if bal0 is None or bal1 is None:
            raise POError("Résultat du trade introuvable.")
        delta = round(bal1 - bal0, 2)
        logger.warning("Résultat déduit du solde : %s", delta)
        if delta > 0.005:
            return "win", delta, None
        if abs(delta) < 0.01:
            return "draw", 0.0, None
        return "loss", (delta if delta > -stake else -round(stake, 2)), None

    async def sync_balance(self):
        try:
            await self.client.emit.update_balance()
            await asyncio.sleep(0.6)
        except Exception:
            pass
        return self.balance
