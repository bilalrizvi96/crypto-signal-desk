"""Pre-trade market checks — run on a fired setup just before it may open.

The strategy says a setup looks good on the chart. These checks ask whether
the market can actually fill it at that price, right now:

1. **Spread**: bid-ask spread at most ``max_spread_pct`` (0.2%). A wide
   spread is paid twice, on the way in and on the way out.
2. **24h volume**: at least ``min_volume_usd``. Thin coins slip.
3. **Order-book depth**: within 5 bps of the best price (scalp) or 10 bps
   (swing, long-term), the side the order takes must hold at least
   ``depth_multiple`` times the order, so it does not eat through the book.
4. **Second price source**: the same coin's price on the backup exchange
   must agree within ``max_source_gap_pct`` (0.5%). A frozen or broken feed
   is caught here instead of trading on a stale price.
5. **Crowding** (the crypto version of COT positioning): perpetual funding on
   OKX. When longs pay a lot to stay long, the long side is crowded and
   liable to a flush; no new longs then, and the same for shorts.
6. **Fear & Greed** (alternative.me): long-term longs pause at extreme greed,
   long-term shorts at extreme fear. Shown for the other modes, not applied.

Every answer is cached briefly so a scan never asks the exchange twice for
the same coin. Any check that cannot be answered (an exchange error) fails
closed for exchange orders and open for practice: see ``verified``.
"""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.parse
import urllib.request

from .config import ChecksCfg

log = logging.getLogger("bot.checklist")

FNG_URL = "https://api.alternative.me/fng/?limit=1"
FUNDING_URL = "https://www.okx.com/api/v5/public/funding-rate?instId={inst}"


def _item(name: str, ok: bool, note: str, value=None, applied: bool = True) -> dict:
    return {"name": name, "ok": bool(ok), "note": note, "value": value, "applied": applied}


def depth_within(levels: list, best: float, bps: float) -> float:
    """Quote-currency size resting within `bps` of the best price."""
    if not best:
        return 0.0
    band = best * bps / 10_000.0
    total = 0.0
    for level in levels:
        price, amount = float(level[0]), float(level[1])
        if abs(price - best) > band:
            break
        total += price * amount
    return total


class MarketChecks:
    def __init__(self, cfg: ChecksCfg, data):
        self.cfg = cfg
        self.data = data
        self._lock = threading.Lock()
        self._cache: dict[tuple, tuple[float, dict]] = {}
        self._fng: tuple[float, dict] | None = None
        self._funding: dict[str, tuple[float, float | None]] = {}

    # ------------------------------------------------------------- public
    def check(self, sig, order_notional: float | None = None) -> dict:
        """{"pass", "verified", "items", "reason"} for one fired setup."""
        if not self.cfg.enabled:
            return {"pass": True, "verified": True, "items": [], "reason": "market checks off"}
        notional = float(order_notional if order_notional is not None else sig.position_notional or 0.0)
        key = (sig.symbol, sig.mode, sig.direction, round(notional, 2))
        now = time.time()
        with self._lock:
            hit = self._cache.get(key)
            if hit and now - hit[0] < self.cfg.cache_seconds:
                return hit[1]
        out = self._run(sig, notional)
        with self._lock:
            if len(self._cache) > 400:
                self._cache.clear()
            self._cache[key] = (now, out)
        return out

    # ---------------------------------------------------------------- run
    def _run(self, sig, notional: float) -> dict:
        cfg, items, unverified = self.cfg, [], []
        bid = ask = spread = None
        long = sig.direction == "long"

        # 1-3: one order-book call answers spread and depth
        try:
            book = self.data.fetch_order_book(sig.symbol, 50)
            bids, asks = book.get("bids") or [], book.get("asks") or []
            bid = float(bids[0][0]) if bids else 0.0
            ask = float(asks[0][0]) if asks else 0.0
            spread = (ask - bid) / ask * 100.0 if bid and ask else 99.0
            items.append(_item("Spread", spread <= cfg.max_spread_pct,
                               f"{spread:.3f}% (limit {cfg.max_spread_pct}%)", round(spread, 4)))
            bps = cfg.depth_bps_scalp if sig.mode == "scalp" else cfg.depth_bps
            side = asks if long else bids
            depth = depth_within(side, ask if long else bid, bps)
            need = notional * cfg.depth_multiple
            items.append(_item("Order-book depth", depth >= need,
                               f"${depth:,.0f} within {bps:g} bps vs ${need:,.0f} needed "
                               f"({cfg.depth_multiple:g}× the order)", round(depth, 2)))
        except Exception as exc:
            unverified.append("order book")
            items.append(_item("Spread / depth", True, f"could not read the order book: {str(exc)[:80]}",
                               applied=False))

        qv = float(sig.quote_volume or 0.0)
        items.append(_item("24h volume", qv >= cfg.min_volume_usd,
                           f"${qv / 1e6:,.1f}M (minimum ${cfg.min_volume_usd / 1e6:,.0f}M)", qv))

        # 4: the same price somewhere else
        gap = self._source_gap(sig)
        if gap is None:
            unverified.append("second price source")
            items.append(_item("Second price source", True, "no second exchange to compare with right now",
                               applied=False))
        else:
            items.append(_item("Second price source", gap <= cfg.max_source_gap_pct,
                               f"{gap:.2f}% apart (limit {cfg.max_source_gap_pct}%)", round(gap, 3)))

        # 5: crowding through perpetual funding
        rate = self._funding_rate(sig.base)
        if rate is None:
            items.append(_item("Crowding (funding)", True, "no perpetual market to read", applied=False))
        else:
            pct = rate * 100.0
            crowded = (pct >= cfg.crowded_funding_pct) if long else (pct <= -cfg.crowded_funding_pct)
            side_txt = "longs pay shorts" if pct >= 0 else "shorts pay longs"
            items.append(_item("Crowding (funding)", not crowded,
                               f"funding {pct:+.4f}% per 8h, {side_txt}"
                               + (f" — the {'long' if long else 'short'} side is crowded" if crowded else ""),
                               round(pct, 5)))

        # 6: Fear & Greed, applied to long-term trades
        fng = self._fear_greed()
        if fng:
            v = fng["value"]
            applied = sig.mode in cfg.fng_modes
            bad = (long and v >= cfg.fng_extreme_greed) or (not long and v <= cfg.fng_extreme_fear)
            items.append(_item("Fear & Greed", not (bad and applied),
                               f"{v} ({fng['label']})" + (" — extreme, against this side" if bad else ""),
                               v, applied=applied))

        failed = [i for i in items if not i["ok"] and i["applied"]]
        ok = not failed
        return {
            "pass": ok,
            "verified": not unverified,
            "unverified": unverified,
            "items": items,
            "bid": bid, "ask": ask, "spread_pct": spread if spread != 99.0 else None,
            "reason": ("; ".join(f"{i['name']}: {i['note']}" for i in failed) if failed
                       else "spread, depth, volume and price feeds look fine"),
        }

    # ------------------------------------------------------------ sources
    def _source_gap(self, sig) -> float | None:
        """% gap between the scan's price and the other exchange's."""
        primary, backup = getattr(self.data, "primary", None), getattr(self.data, "backup", None)
        if primary is None or backup is None:
            return None
        current = self.data.exchange
        other = backup if current is primary else primary
        if other is primary and time.time() < getattr(self.data, "banned_until", 0):
            return None                       # never knock on a door that banned us
        try:
            mine = float(self.data.fetch_ticker(sig.symbol).get("last") or 0.0)
            if not other.markets:
                other.load_markets()
            if sig.symbol not in other.markets:
                return None
            theirs = float(other.fetch_ticker(sig.symbol).get("last") or 0.0)
        except Exception as exc:
            log.debug("second source for %s unavailable: %s", sig.symbol, exc)
            return None
        if not mine or not theirs:
            return None
        return abs(mine - theirs) / min(mine, theirs) * 100.0

    def _funding_rate(self, base: str) -> float | None:
        """Current perpetual funding for BASE-USDT, straight from OKX's public
        endpoint. (Loading ccxt's OKX market list for this costs ~80 MB, which
        is what got the 512 MB host killed.)"""
        if self.cfg.funding_exchange.lower() != "okx":
            return None
        now = time.time()
        hit = self._funding.get(base)
        if hit and now - hit[0] < 900:
            return hit[1]
        rate = None
        try:
            url = FUNDING_URL.format(inst=urllib.parse.quote(f"{base}-USDT-SWAP"))
            with urllib.request.urlopen(urllib.request.Request(
                    url, headers={"User-Agent": "crypto-signal-desk"}), timeout=10) as resp:
                body = json.loads(resp.read())
            if body.get("code") == "0" and body.get("data"):
                rate = float(body["data"][0]["fundingRate"])
        except Exception as exc:
            log.debug("funding for %s unavailable: %s", base, exc)
        self._funding[base] = (now, rate)
        return rate

    def _fear_greed(self) -> dict | None:
        now = time.time()
        if self._fng and now - self._fng[0] < 3600:
            return self._fng[1]
        val = None
        try:
            with urllib.request.urlopen(urllib.request.Request(
                    FNG_URL, headers={"User-Agent": "crypto-signal-desk"}), timeout=10) as resp:
                row = json.loads(resp.read())["data"][0]
            val = {"value": int(row["value"]), "label": row["value_classification"]}
        except Exception as exc:
            log.debug("fear & greed unavailable: %s", exc)
        self._fng = (now, val)
        return val

    def fear_greed(self) -> dict | None:
        return self._fear_greed() if self.cfg.enabled else None
