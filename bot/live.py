"""Live execution — deliberately hard to turn on.

Five independent locks must all be released before a real order can leave this
process:

  1. ``live.enabled: true`` in config.yaml
  2. ``live.dry_run: false`` in config.yaml
  3. ``live.testnet: false`` (only for real-money trading; testnet works with
     dry_run off and is the recommended first step)
  4. the ``LIVE_CONFIRM`` environment variable set to the exact confirm phrase
  5. API key + secret present in the environment

With any lock still engaged the trader logs exactly what it *would* have sent
and returns a simulated result. That is the default and it is the right place
to leave it until you have watched paper mode for a long time.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path

from .config import LiveCfg, RiskCfg, STATE_DIR

log = logging.getLogger("bot.live")


def _with_stop(sig, stop: float):
    """A copy of the signal with a different stop."""
    import copy, dataclasses
    if dataclasses.is_dataclass(sig):
        return dataclasses.replace(sig, stop=stop)
    out = copy.copy(sig)
    out.stop = stop
    return out


@dataclass
class OrderRecord:
    ts: str
    symbol: str
    side: str
    amount: float
    price: float
    notional: float
    mode: str
    status: str          # "sent" | "simulated" | "rejected"
    reason: str
    exchange_id: str | None = None
    stop: float | None = None
    targets: list[float] | None = None

    def to_dict(self) -> dict:
        return asdict(self)


class LiveTrader:
    def __init__(self, cfg: LiveCfg, risk: RiskCfg):
        self.cfg = cfg
        self.risk = risk
        self._lock = threading.RLock()
        self.log_path: Path = STATE_DIR / "orders.jsonl"
        self.book_path: Path = STATE_DIR / "live_positions.json"   # what the bot opened, for its exits
        self.exchange = None
        self.open_symbols: set[str] = set()
        self.hand_symbols: set[str] = set()      # held on the exchange but not opened by the bot
        self.blocked_reason: str | None = None
        self.paused_reason: str | None = None     # slippage alarm or kill switch; cleared by resume()
        self.max_slippage_mult = 2.0
        self._init_exchange()

    # ------------------------------------------------------------- unlocks
    def gate_status(self) -> dict:
        key = os.getenv(self.cfg.api_key_env, "")
        secret = os.getenv(self.cfg.api_secret_env, "")
        confirm = os.getenv(self.cfg.confirm_phrase_env, "")
        return {
            "enabled": self.cfg.enabled,
            "dry_run": self.cfg.dry_run,
            "testnet": self.cfg.testnet,
            "has_credentials": bool(key and secret),
            "confirm_phrase_ok": confirm == self.cfg.confirm_phrase,
            "exchange": self.cfg.exchange,
            "armed": self.is_armed(),
            "blocked_reason": self.blocked_reason,
            "paused_reason": self.paused_reason,
            "market_type": self.cfg.market_type,
            "max_leverage": self.risk.max_leverage,
            "small_trade_leverage": self.risk.small_trade_leverage,
        }

    def is_armed(self) -> bool:
        """True only when a real order would actually be transmitted."""
        if not self.cfg.enabled or self.cfg.dry_run:
            return False
        if os.getenv(self.cfg.confirm_phrase_env, "") != self.cfg.confirm_phrase:
            return False
        if not (os.getenv(self.cfg.api_key_env) and os.getenv(self.cfg.api_secret_env)):
            return False
        return self.exchange is not None

    def _init_exchange(self):
        if not self.cfg.enabled:
            return
        key = os.getenv(self.cfg.api_key_env)
        secret = os.getenv(self.cfg.api_secret_env)
        if not (key and secret):
            self.blocked_reason = (
                f"no credentials in ${self.cfg.api_key_env} / ${self.cfg.api_secret_env}"
            )
            return
        try:
            import ccxt

            klass = getattr(ccxt, self.cfg.exchange.lower())
            opts = {"apiKey": key, "secret": secret, "enableRateLimit": True}
            password = os.getenv(self.cfg.api_password_env)
            if password:
                opts["password"] = password
            elif self.cfg.exchange.lower() in ("bitget", "okx", "kucoin", "kucoinfutures"):
                self.blocked_reason = f"{self.cfg.exchange} needs the API passphrase in ${self.cfg.api_password_env}"
                return
            if self.cfg.market_type in ("swap", "future"):
                opts["options"] = {"defaultType": "swap"}
            ex = klass(opts)
            if self.cfg.testnet:
                if ex.has.get("sandbox") or hasattr(ex, "set_sandbox_mode"):
                    ex.set_sandbox_mode(True)
                else:
                    self.blocked_reason = f"{self.cfg.exchange} has no sandbox in ccxt"
                    return
            ex.load_markets()
            if self.bitget and self.futures:
                try:                       # the bot's orders assume one-way positions
                    ex.set_position_mode(False)
                except Exception as exc:
                    log.warning("could not switch Bitget to one-way position mode (%s); "
                                "if orders fail, set one-way mode in Bitget's futures settings", exc)
            # sync_positions lists every open order once a scan; ccxt refuses
            # that without an explicit opt-in to the heavier rate-limit weight
            ex.options.setdefault("fetchOpenOrders", {})["warnWithoutSymbol"] = False
            self.exchange = ex
            log.info("live exchange ready: %s (testnet=%s)",
                     self.cfg.exchange, self.cfg.testnet)
        except Exception as exc:
            self.blocked_reason = f"exchange init failed: {exc}"
            log.error(self.blocked_reason)

    # -------------------------------------------------------------- orders
    def _record(self, rec: OrderRecord):
        with self._lock:
            with open(self.log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec.to_dict()) + "\n")

    # ----------------------------------------------------------- futures
    MAINT_MARGIN = 0.005      # Binance's smallest maintenance margin rate, for the liquidation sum

    @property
    def futures(self) -> bool:
        return self.cfg.market_type in ("swap", "future")

    @staticmethod
    def key(symbol: str) -> str:
        """One name per coin, whichever market the scan reads: BTC/USDT:USDT -> BTC/USDT."""
        return symbol.split(":")[0]

    def vsym(self, symbol: str) -> str:
        """Scanner symbol (BTC/USDT) to the exchange's (BTC/USDT:USDT on perpetuals)."""
        if not self.futures or ":" in symbol:
            return symbol
        base, quote = symbol.split("/")
        return f"{base}/{quote}:{quote}"

    def leverage_for(self, entry: float, stop: float, notional: float, free: float) -> int | None:
        """The lowest leverage that fits the trade in the free margin, never
        above the cap, and never so high that liquidation could come before
        the stop: liquidation sits ~1/leverage away, the stop must be within
        half of that. None when it can't fit safely."""
        import math
        stop_frac = abs(entry - stop) / entry if entry else 1.0
        safe_max = max(1, math.floor(1.0 / (2 * stop_frac + self.MAINT_MARGIN)))
        cap = max(1, min(int(self.risk.max_leverage), safe_max))
        if free <= 0:
            return None
        need = max(1, math.ceil(notional / (free * 0.95)))
        return need if need <= cap else None

    def wants(self, sig) -> bool:
        """Would submit() try to place this? Used to decide whether an AI review is worth paying for."""
        spot = self.cfg.market_type not in ("swap", "future")
        with self._lock:
            return (sig.action == "enter" and sig.mode in self.cfg.modes
                    and not (self.cfg.large_caps_only and getattr(sig, "bucket", "large") != "large")
                    and not (spot and sig.direction == "short")
                    and self.key(sig.symbol) not in self.open_symbols
                    and not self.cooling(sig.symbol)
                    and self._bot_open() < self.risk.max_open_positions)

    def submit(self, sig, halted: bool = False) -> OrderRecord:
        """Place (or simulate) an entry for a fired signal."""
        now = datetime.now(timezone.utc).isoformat()
        side = "buy" if sig.direction == "long" else "sell"
        amount = sig.position_size_units
        notional = amount * sig.entry

        def reject(reason: str) -> OrderRecord:
            rec = OrderRecord(now, sig.symbol, side, amount, sig.entry, notional,
                              sig.mode, "rejected", reason, stop=sig.stop,
                              targets=list(sig.targets))
            self._record(rec)
            return rec

        if halted:
            return reject("risk kill-switch active")
        if self.paused_reason:
            return reject(f"exchange orders paused: {self.paused_reason}")
        market_check = getattr(sig, "market", None) or {}
        if market_check and not market_check.get("pass", True):
            return reject(f"market check failed: {market_check.get('reason')}")
        if market_check and not market_check.get("verified", True):
            return reject("could not cross-check "
                          + ", ".join(market_check.get("unverified") or ["the market"])
                          + " — real orders wait until every check can be answered")
        if sig.action != "enter":
            return reject(f"signal action is '{sig.action}', not 'enter'")
        if sig.mode not in self.cfg.modes:
            return reject(f"{sig.mode} trades are paper-only (live.modes: {', '.join(self.cfg.modes)})")
        if self.cfg.large_caps_only and getattr(sig, "bucket", "large") != "large":
            return reject("small coins are paper-only (live.large_caps_only)")
        # on spot a "sell" just dumps coins you already hold; it can't open a short
        if sig.direction == "short" and self.cfg.market_type not in ("swap", "future"):
            return reject("short signals need market_type swap; spot can only buy")
        # sizing caps notional at exactly the limit; allow float rounding
        if notional > self.risk.max_notional_per_trade * (1 + 1e-9):
            return reject(
                f"notional {notional:.2f} exceeds cap {self.risk.max_notional_per_trade:.2f}"
            )
        with self._lock:
            if self.key(sig.symbol) in self.open_symbols:
                return reject("already holding this symbol")
            if self._bot_open() >= self.risk.max_open_positions:
                return reject(f"max open positions ({self.risk.max_open_positions}) reached")
        until = self.cooling(sig.symbol)
        if until:
            return reject("stopped out on this coin recently; waiting until "
                          + datetime.fromtimestamp(until).strftime("%H:%M") + " before trying it again")

        if not self.is_armed():
            gate = self.gate_status()
            missing = [k for k in ("enabled", "has_credentials", "confirm_phrase_ok")
                       if not gate[k]]
            if gate["dry_run"]:
                missing.append("dry_run still true")
            rec = OrderRecord(
                now, sig.symbol, side, amount, sig.entry, notional, sig.mode,
                "simulated", "not armed: " + ", ".join(missing) if missing else "dry run",
                stop=sig.stop, targets=list(sig.targets),
            )
            self._record(rec)
            log.info("[DRY RUN] would %s %.8g %s @ %.6g (stop %.6g)",
                     side, amount, sig.symbol, sig.entry, sig.stop)
            return rec

        # ---- real order ---------------------------------------------------
        if self.futures:
            return self._submit_futures(sig, amount, side, notional, now, reject)
        try:
            market = self.exchange.market(sig.symbol)
            amount = float(self.exchange.amount_to_precision(sig.symbol, amount))
            min_amount = (market.get("limits", {}).get("amount") or {}).get("min")
            if min_amount and amount < min_amount:
                return reject(f"amount {amount} below exchange minimum {min_amount}")
            # a small account makes small orders: check them here rather than
            # let the exchange bounce them (Binance spot wants about $5 a order)
            cost = amount * sig.entry
            min_cost = (market.get("limits", {}).get("cost") or {}).get("min")
            if min_cost and cost < min_cost:
                return reject(f"order ${cost:.2f} is below the exchange minimum ${min_cost:g}")
            if side == "buy":
                free = float((self.exchange.fetch_balance().get("free") or {}).get(market["quote"]) or 0.0)
                if cost > free:
                    return reject(f"not enough {market['quote']}: order ${cost:.2f}, free ${free:.2f}")

            order = self.exchange.create_order(
                sig.symbol, self.cfg.order_type, side, amount
            )
            with self._lock:
                self.open_symbols.add(self.key(sig.symbol))

            rec = OrderRecord(
                now, sig.symbol, side, amount,
                float(order.get("average") or order.get("price") or sig.entry),
                notional, sig.mode, "sent", "entry filled",
                exchange_id=str(order.get("id")), stop=sig.stop,
                targets=list(sig.targets),
            )
            self._record(rec)
            self._check_slippage(sig, side, rec.price)
            self._track(sig, amount, rec.price)
            log.warning("LIVE ORDER SENT: %s %.8g %s id=%s",
                        side, amount, sig.symbol, order.get("id"))
            self._attach_exits(sig, amount, side)
            return rec
        except Exception as exc:
            log.error("live order failed for %s: %s", sig.symbol, exc)
            return reject(f"exchange error: {exc}")

    def _submit_futures(self, sig, amount, side, notional, now, reject) -> OrderRecord:
        """USDT perpetual entry: isolated margin, the lowest safe leverage,
        then the stop and target on the exchange at once. If the stop can't
        be placed the position is closed straight away: a leveraged position
        is never left without one."""
        ex, sym = self.exchange, self.vsym(sig.symbol)
        try:
            if sym not in (ex.markets or {}):
                return reject(f"{sym} has no USDT perpetual on {self.cfg.exchange}")
            market = ex.market(sym)
            amount = float(ex.amount_to_precision(sym, amount))
            cost = amount * sig.entry
            min_amount = (market.get("limits", {}).get("amount") or {}).get("min") or 0.0
            min_cost = (market.get("limits", {}).get("cost") or {}).get("min") or 0.0
            too_small = amount < min_amount or cost < min_cost
            if too_small and not self.risk.small_trade_leverage > 1:
                if amount < min_amount:
                    return reject(f"amount {amount} below the exchange minimum {min_amount}")
                return reject(f"order ${cost:.2f} is below the exchange minimum ${min_cost:g} for {sym}")
            free = float((ex.fetch_balance().get("free") or {}).get("USDT") or 0.0)
            small = None
            if too_small:
                small = self._small_trade(sig, amount, max(min_cost, min_amount * sig.entry), free, sym)
                if isinstance(small, str):
                    return reject(small)
                sig, amount, lev = small
                cost = amount * sig.entry
            else:
                lev = self.leverage_for(sig.entry, sig.stop, cost, free)
            if lev is None:
                return reject(f"order ${cost:.2f} needs more than the safe leverage for a "
                              f"{abs(sig.entry - sig.stop) / sig.entry * 100:.1f}% stop "
                              f"with ${free:.2f} free in the futures wallet")
            problem = self._prep_futures(sym, lev, sig.direction)
            if problem:
                return reject(problem)

            order = ex.create_order(sym, "market", side, amount, None, self._open_params())
            with self._lock:
                self.open_symbols.add(self.key(sig.symbol))
            fill = float(order.get("average") or order.get("price") or sig.entry)
            rec = OrderRecord(now, sig.symbol, side, amount, fill, cost, sig.mode, "sent",
                              f"futures entry filled, {lev}x isolated",
                              exchange_id=str(order.get("id")), stop=sig.stop, targets=list(sig.targets))
            if small:
                sig = self._stop_inside_liquidation(sig, sym, rec)
            self._record(rec)
            log.warning("LIVE FUTURES ORDER: %s %.8g %s at %dx id=%s", side, amount, sym, lev, order.get("id"))
            if not self._place_futures_exits(sym, side, amount, sig.stop, sig.targets[-1]):
                self._close_futures(sym, "stop could not be placed, closed for safety")
                rec.reason += "; STOP FAILED, position closed at once"
                return rec
            self._check_slippage(sig, side, fill)
            self._track(sig, amount, fill)
            return rec
        except Exception as exc:
            log.error("futures order failed for %s: %s", sym, exc)
            return reject(f"exchange error: {exc}")

    # ---- exchange differences (Binance and Bitget USDT perpetuals)
    @property
    def bitget(self) -> bool:
        return self.cfg.exchange.lower() == "bitget"

    def _open_params(self) -> dict:
        # Bitget fills an order on cross margin unless each order says isolated
        return {"marginMode": "isolated"} if (self.bitget and self.futures) else {}

    def _close_params(self) -> dict:
        return {"reduceOnly": True, **self._open_params()}

    def _exit_params(self) -> dict:
        if self.bitget:            # position stop-loss / take-profit, triggered on the mark price
            return {"triggerType": "mark_price"}
        return {"reduceOnly": True, "workingType": "MARK_PRICE"}

    def _trigger_cancel_params(self) -> dict:
        if self.bitget:
            return {"trigger": True, "planType": "profit_loss"}
        return {"trigger": True}

    def _prep_futures(self, sym: str, lev: int, direction: str) -> str | None:
        """Isolated margin and the leverage, before an entry. The reason it
        can't, or None."""
        ex = self.exchange
        try:
            ex.set_margin_mode("isolated", sym)
        except Exception as exc:                 # "already isolated" comes back as an error
            text = str(exc)
            if not any(m in text for m in ("No need to change", "-4046", "same", "40872")):
                return f"could not set isolated margin: {exc}"
        params = {"holdSide": direction, "marginMode": "isolated"} if self.bitget else {}
        try:
            ex.set_leverage(lev, sym, params) if params else ex.set_leverage(lev, sym)
        except Exception as exc:
            return f"could not set {lev}x leverage on {sym}: {exc}"
        return None

    def _min_order(self, min_cost: float) -> float:
        """The order to send for "the exchange minimum": 2% over it so price
        drift doesn't push it under, unless that would break the size cap."""
        cushioned = min_cost * 1.02
        return cushioned if cushioned <= self.risk.max_notional_per_trade else min_cost

    MANUAL_LEVERAGE = 20      # the no-stop scalp button

    def open_manual(self, symbol: str, direction: str, price: float) -> OrderRecord:
        """The owner's no-stop scalp button: the exchange-minimum order on
        isolated margin at MANUAL_LEVERAGE, with no stop or target. It is not
        put in the bot's book, so the bot's exits and kill switch leave it to
        you; isolated margin caps the loss at the margin put in."""
        now = datetime.now(timezone.utc).isoformat()
        side = "buy" if direction == "long" else "sell"
        ex, sym = self.exchange, self.vsym(symbol)

        def reject(reason):
            rec = OrderRecord(now, symbol, side, 0.0, price, 0.0, "scalp", "rejected", reason)
            self._record(rec)
            return rec
        if not self.futures:
            return reject("the scalp button needs live.market_type swap")
        if not self.is_armed() or ex is None:
            return reject("live trading is not armed")
        if self.paused_reason:
            return reject(f"exchange orders paused: {self.paused_reason}")
        if direction not in ("long", "short"):
            return reject("no direction to trade")
        try:
            if sym not in (ex.markets or {}):
                return reject(f"{sym} has no USDT perpetual")
            market = ex.market(sym)
            px = float(ex.fetch_ticker(sym).get("last") or price)
            min_cost = (market.get("limits", {}).get("cost") or {}).get("min") or 5.0
            min_amount = (market.get("limits", {}).get("amount") or {}).get("min") or 0.0
            step = float((market.get("precision") or {}).get("amount") or 0) or 0.0
            amount = float(ex.amount_to_precision(sym, max(self._min_order(min_cost) / px, min_amount)))
            if amount * px < min_cost * (1 - 1e-9) and step:
                amount = float(ex.amount_to_precision(sym, amount + step))
            notional = amount * px
            if notional > self.risk.max_notional_per_trade * (1 + 1e-9):
                return reject(f"the minimum order ${notional:.2f} is above max_notional_per_trade")
            lev = self.MANUAL_LEVERAGE
            try:
                lev = min(lev, int(ex.fetch_market_leverage_tiers(sym)[0].get("maxLeverage") or lev))
            except Exception:
                pass
            free = float((ex.fetch_balance().get("free") or {}).get("USDT") or 0.0)
            if notional / lev > free * 0.95:
                return reject(f"${notional / lev:.2f} margin is more than the ${free:.2f} free")
            with self._lock:
                if self.key(symbol) in self.open_symbols:
                    return reject("already holding this coin")
            problem = self._prep_futures(sym, lev, direction)
            if problem:
                return reject(problem)
            order = ex.create_order(sym, "market", side, amount, None, self._open_params())
            fill = float(order.get("average") or order.get("price") or px)
            liq = 0.0
            try:
                liq = next((float(p.get("liquidationPrice") or 0) for p in ex.fetch_positions([sym])
                            if abs(float(p.get("contracts") or 0))), 0.0)
            except Exception:
                pass
            with self._lock:
                self.open_symbols.add(self.key(symbol))
                self.hand_symbols.add(self.key(symbol))
            rec = OrderRecord(now, symbol, side, amount, fill, amount * fill, "scalp", "sent",
                              f"manual scalp, {lev}x isolated, NO stop: you manage the exit"
                              + (f"; liquidation at {liq:.6g}" if liq else ""),
                              exchange_id=str(order.get("id")))
            self._record(rec)
            log.warning("MANUAL SCALP: %s %.8g %s at %dx, no stop, liq %s", side, amount, sym, lev, liq or "?")
            return rec
        except Exception as exc:
            log.error("manual scalp failed for %s: %s", sym, exc)
            return reject(f"exchange error: {exc}")

    LIQ_BUFFER = 0.002        # keep the stop this far (fraction of price) inside liquidation

    def _small_trade(self, sig, amount, min_cost, free, sym):
        """An order under the exchange minimum, opened at the minimum on
        risk.small_trade_leverage instead: the stop moves in until the bigger
        position still loses only the planned dollars, and never past where
        that leverage would liquidate. Returns (signal, amount, leverage), or
        the reason it can't."""
        import math
        ex, cap = self.exchange, int(self.risk.small_trade_leverage)
        risk_usd = abs(sig.entry - sig.stop) * amount
        stop_frac = abs(sig.entry - sig.stop) / sig.entry
        # room the stop gets at the configured leverage on a coin with the smallest
        # maintenance margin; coins that liquidate sooner get less leverage, not a tighter stop
        room = 1.0 / cap - self.MAINT_MARGIN - self.LIQ_BUFFER
        mmr, tier_max = self.MAINT_MARGIN, cap
        try:
            tier = ex.fetch_market_leverage_tiers(sym)[0]
            mmr = max(mmr, float(tier.get("maintenanceMarginRate") or 0))
            tier_max = int(tier.get("maxLeverage") or cap)
        except Exception as exc:
            log.debug("leverage tiers for %s unavailable: %s", sym, exc)
        lev = max(1, min(cap, tier_max, math.floor(1.0 / (room + mmr + self.LIQ_BUFFER))))
        tight = 1.0 / lev - mmr - self.LIQ_BUFFER
        size = self._min_order(min_cost) / sig.entry
        step = float((ex.market(sym).get("precision") or {}).get("amount") or 0) or 0.0
        new_amount = float(ex.amount_to_precision(sym, size))
        if new_amount * sig.entry < min_cost * (1 - 1e-9) and step:
            new_amount = float(ex.amount_to_precision(sym, new_amount + step))
        notional = new_amount * sig.entry
        frac = min(stop_frac, tight, risk_usd / notional if notional else 0.0)
        if frac < 0.004:
            return (f"order ${amount * sig.entry:.2f} is below the exchange minimum ${min_cost:g}; at {lev}x "
                    f"the ${notional:.2f} minimum would need a {frac * 100:.2f}% stop to keep the "
                    f"${risk_usd:.2f} risk, too tight to survive normal moves")
        if notional > self.risk.max_notional_per_trade * (1 + 1e-9):
            return f"minimum order ${notional:.2f} is above max_notional_per_trade"
        if notional / lev > free * 0.95:
            return f"${notional / lev:.2f} margin for {lev}x is more than the ${free:.2f} free"
        sgn = 1 if sig.direction == "long" else -1
        stop = float(ex.price_to_precision(sym, sig.entry * (1 - sgn * frac)))
        log.info("small trade %s: $%.2f at %dx, stop %.2f%% (risk $%.2f)", sym, notional, lev, frac * 100, risk_usd)
        return _with_stop(sig, stop), new_amount, lev

    def _stop_inside_liquidation(self, sig, sym, rec):
        """After the fill, read the real liquidation price and pull the stop
        in front of it if the coin's maintenance margin put it closer."""
        try:
            liq = next((float(p.get("liquidationPrice") or 0) for p in self.exchange.fetch_positions([sym])
                        if abs(float(p.get("contracts") or 0))), 0.0)
        except Exception as exc:
            log.warning("could not read liquidation price for %s: %s", sym, exc)
            liq = 0.0
        if liq:
            sgn = 1 if sig.direction == "long" else -1
            safe = liq * (1 + sgn * self.LIQ_BUFFER)
            if (sig.stop - safe) * sgn < 0:              # stop sits beyond the safe line
                sig = _with_stop(sig, float(self.exchange.price_to_precision(sym, safe)))
        rec.stop = sig.stop
        rec.reason += f", small trade: stop {abs(sig.entry - sig.stop) / sig.entry * 100:.2f}% away"
        return sig

    def _place_futures_exits(self, sym: str, entry_side: str, amount: float, stop: float, target: float) -> bool:
        """Reduce-only stop-loss and take-profit, triggered on the mark price.
        Returns False if the stop could not be placed."""
        ex, exit_side = self.exchange, ("sell" if entry_side == "buy" else "buy")
        common = self._exit_params()
        try:
            ex.create_order(sym, "market", exit_side, amount, None,
                            {**common, "stopLossPrice": float(ex.price_to_precision(sym, stop))})
            log.info("futures stop placed for %s @ %.6g", sym, stop)
        except Exception as exc:
            log.error("COULD NOT PLACE FUTURES STOP for %s: %s", sym, exc)
            return False
        try:
            ex.create_order(sym, "market", exit_side, amount, None,
                            {**common, "takeProfitPrice": float(ex.price_to_precision(sym, target))})
            log.info("futures take-profit placed for %s @ %.6g", sym, target)
        except Exception as exc:
            log.warning("could not place futures take-profit for %s: %s (the stop is in place)", sym, exc)
        return True

    def _futures_position(self, sym: str) -> tuple[float, str | None]:
        """(contracts held, "long"/"short") for one perpetual."""
        for p in self.exchange.fetch_positions([sym]):
            qty = abs(float(p.get("contracts") or 0))
            if qty:
                return qty, p.get("side")
        return 0.0, None

    def _close_futures(self, sym: str, why: str, qty: float | None = None) -> dict:
        ex = self.exchange
        self._cancel(sym)
        try:
            held, side = self._futures_position(sym)
            qty = held if qty is None else min(qty, held)
            if qty:
                ex.create_order(sym, "market", "sell" if side == "long" else "buy", qty, None, self._close_params())
            log.warning("FUTURES EXIT %s: %s, closed %.8g", sym, why, qty or 0)
            return {"symbol": sym.split(":")[0], "event": f"{why}: closed {qty or 0:g} at market"}
        except Exception as exc:
            log.error("FUTURES EXIT FAILED for %s (%s): %s — close it by hand", sym, why, exc)
            return {"symbol": sym.split(":")[0], "event": f"{why}: close failed ({str(exc)[:100]})", "status": "error"}

    def _manage_futures(self, prices: dict[str, float], book: dict) -> tuple[list[dict], bool]:
        events, changed = [], False
        ex = self.exchange
        for symbol, pos in list(book.items()):
            sym = self.vsym(symbol)
            try:
                held, side = self._futures_position(sym)
            except Exception as exc:
                log.warning("exit check for %s skipped: %s", sym, exc)
                continue
            if not held:
                self._cancel(sym)                    # the other half of the stop/target pair is still there
                px = prices.get(symbol) or prices.get(sym)
                lost = px is None or ((px < pos["entry"]) if pos["direction"] == "long" else (px > pos["entry"]))
                if lost:
                    self._start_cooldown(symbol, pos)
                with self._lock:
                    self.open_symbols.discard(self.key(symbol))
                events.append({"symbol": symbol, "event": "closed on the exchange (stop or target filled)"})
                book.pop(symbol); changed = True
                continue
            if time.time() >= pos["close_by"]:
                events.append(self._close_futures(sym, "time limit reached"))
                book.pop(symbol); changed = True
                continue
            px, long = prices.get(symbol) or prices.get(self.vsym(symbol)), pos["direction"] == "long"
            t1 = pos["targets"][0]
            if px and not pos["tp1_done"] and ((px >= t1) if long else (px <= t1)):
                try:
                    market = ex.market(sym)
                    min_cost = (market.get("limits", {}).get("cost") or {}).get("min") or 0.0
                    half = float(ex.amount_to_precision(sym, held / 2))
                    self._cancel(sym)
                    sold = 0.0
                    if half * px >= min_cost and (held - half) * px >= min_cost:
                        ex.create_order(sym, "market", "sell" if long else "buy", half, None, self._close_params())
                        sold = half
                    rest = float(ex.amount_to_precision(sym, held - sold))
                    if not self._place_futures_exits(sym, "buy" if long else "sell", rest,
                                                     pos["entry"], pos["targets"][-1]):
                        events.append(self._close_futures(sym, "stop could not be re-placed, closed for safety"))
                        book.pop(symbol); changed = True
                        continue
                    what = f"closed half ({sold:g})" if sold else "half would be under the exchange minimum, kept it all"
                    events.append({"symbol": symbol, "event": f"target 1 hit: {what}; stop moved to entry {pos['entry']:.6g}"})
                except Exception as exc:
                    log.error("TARGET 1 HANDLING FAILED for %s: %s — check its stop by hand", sym, exc)
                    events.append({"symbol": symbol, "event": f"target 1 handling failed ({str(exc)[:100]})", "status": "error"})
                pos["tp1_done"] = True; changed = True
        return events, changed

    SLIPPAGE_FLOOR_PCT = 0.15   # never alarm on less than this: the reference price can be a minute old

    def _check_slippage(self, sig, side: str, fill: float):
        """A fill much worse than expected means the book is thinner than it
        looked or the price feed is off: stop sending orders until the owner
        looks (resume() from the dashboard)."""
        from .paper import SLIPPAGE_PCT
        ref = (getattr(sig, "market", None) or {}).get("ask" if side == "buy" else "bid") or sig.entry
        if not ref or not fill:
            return None
        adverse = (fill - ref) / ref * 100.0 * (1 if side == "buy" else -1)
        spread = (getattr(sig, "market", None) or {}).get("spread_pct") or 0.0
        limit = max((SLIPPAGE_PCT + spread / 2) * self.max_slippage_mult, self.SLIPPAGE_FLOOR_PCT)
        if adverse > limit:
            self.paused_reason = (f"{sig.symbol} filled {adverse:.2f}% worse than expected "
                                  f"(limit {limit:.2f}%) — check the market, then resume")
            log.error(self.paused_reason)
        return adverse

    def resume(self):
        self.paused_reason = None

    def flatten(self) -> list[dict]:
        """Kill switch: cancel the bot's open orders and sell (or close) what
        it holds, at market. Simulated unless armed."""
        actions = []
        self.paused_reason = "stopped by the owner (kill switch)"
        self.sync_positions()
        with self._lock:
            # only what the bot opened itself: a trade you placed by hand is yours to manage
            mine = set(self._load_book())
            symbols = sorted(self.open_symbols & mine) if mine else []
        for sym in symbols:
            if not self.is_armed():
                actions.append({"symbol": sym, "status": "simulated", "action": "cancel orders and sell"})
                continue
            ex = self.exchange
            try:
                ex.cancel_all_orders(self.vsym(sym))
                if self.futures:
                    ex.cancel_all_orders(self.vsym(sym), params=self._trigger_cancel_params())
            except Exception as exc:
                actions.append({"symbol": sym, "status": "error", "action": "cancel orders", "error": str(exc)[:160]})
            try:
                if self.futures:
                    self._close_futures(self.vsym(sym), "kill switch")
                else:
                    base = ex.market(sym)["base"]
                    free = float((ex.fetch_balance().get("free") or {}).get(base) or 0.0)
                    qty = float(ex.amount_to_precision(sym, free)) if free else 0.0
                    if qty:
                        ex.create_order(sym, "market", "sell", qty)
                actions.append({"symbol": sym, "status": "sent", "action": "closed at market"})
            except Exception as exc:
                actions.append({"symbol": sym, "status": "error", "action": "close", "error": str(exc)[:160]})
                log.error("KILL SWITCH could not close %s: %s — close it by hand", sym, exc)
        for a in actions:
            self._record(OrderRecord(datetime.now(timezone.utc).isoformat(), a["symbol"], "sell", 0.0, 0.0,
                                     0.0, "-", "sent" if a["status"] == "sent" else a["status"],
                                     "kill switch: " + a["action"] + (f" ({a['error']})" if a.get("error") else "")))
        return actions

    def _attach_exits(self, sig, amount: float, entry_side: str):
        """Best-effort protective stop + take-profit. Support varies by venue,
        so a failure here is logged loudly rather than raised — you must be
        watching the position either way."""
        if self.cfg.market_type not in ("swap", "future"):
            return self._attach_spot_exits(sig, amount)
        exit_side = "sell" if entry_side == "buy" else "buy"
        try:
            self.exchange.create_order(
                sig.symbol, "stop_market", exit_side, amount, None,
                {"stopPrice": float(self.exchange.price_to_precision(sig.symbol, sig.stop)),
                 "reduceOnly": True},
            )
            log.info("stop-loss placed for %s @ %.6g", sig.symbol, sig.stop)
        except Exception as exc:
            log.error("COULD NOT PLACE STOP for %s (%s) — manage this manually",
                      sig.symbol, exc)
        try:
            target = sig.targets[-1]
            self.exchange.create_order(
                sig.symbol, "take_profit_market", exit_side, amount, None,
                {"stopPrice": float(self.exchange.price_to_precision(sig.symbol, target)),
                 "reduceOnly": True},
            )
            log.info("take-profit placed for %s @ %.6g", sig.symbol, target)
        except Exception as exc:
            log.warning("could not place take-profit for %s: %s", sig.symbol, exc)

    STOP_LIMIT_SLACK = 0.005   # stop-limit sells up to 0.5% below the trigger so it fills in a fall

    def _attach_spot_exits(self, sig, amount: float):
        """Spot has no stop_market or reduceOnly. Protect a long with one OCO
        sell — take-profit limit above, stop-limit below; whichever fills
        cancels the other — and fall back to a lone stop-limit if the market
        refuses OCO. Sells only what is actually held: Binance takes the buy
        fee out of the coin bought, so the balance is a little under `amount`."""
        ex, sym = self.exchange, sig.symbol
        try:
            base = ex.market(sym)["base"]
            free = float((ex.fetch_balance().get("free") or {}).get(base) or 0.0)
            qty = float(ex.amount_to_precision(sym, min(amount, free) if free else amount))
        except Exception as exc:
            log.error("COULD NOT PLACE STOP for %s (balance check failed: %s) — manage this manually",
                      sym, exc)
            return
        self._place_spot_exit(sym, qty, sig.stop, sig.targets[-1])

    def _place_spot_exit(self, sym: str, qty: float, stop_px: float, target_px: float) -> bool:
        ex = self.exchange
        stop = float(ex.price_to_precision(sym, stop_px))
        stop_limit = float(ex.price_to_precision(sym, stop_px * (1 - self.STOP_LIMIT_SLACK)))
        target = float(ex.price_to_precision(sym, target_px))
        try:
            ex.privatePostOrderListOco({
                "symbol": ex.market_id(sym), "side": "SELL",
                "quantity": ex.amount_to_precision(sym, qty),
                "aboveType": "LIMIT_MAKER", "abovePrice": ex.price_to_precision(sym, target),
                "belowType": "STOP_LOSS_LIMIT", "belowStopPrice": ex.price_to_precision(sym, stop),
                "belowPrice": ex.price_to_precision(sym, stop_limit), "belowTimeInForce": "GTC",
            })
            log.info("OCO placed for %s: stop %.6g / target %.6g on %.8g", sym, stop, target, qty)
            return True
        except Exception as exc:
            log.warning("OCO refused for %s (%s); placing a stop-loss only", sym, exc)
        try:
            ex.create_order(sym, "STOP_LOSS_LIMIT", "sell", qty, stop_limit,
                            {"stopPrice": stop, "timeInForce": "GTC"})
            log.info("stop-loss placed for %s @ %.6g (no take-profit — exit at target by hand)",
                     sym, stop)
            return True
        except Exception as exc:
            log.error("COULD NOT PLACE STOP for %s (%s) — manage this manually", sym, exc)
            return False

    # ------------------------------------------------------------ exits
    COOLDOWN_BARS = 6         # after a losing exit, skip the coin for this many entry candles

    def _bot_open(self) -> int:
        """Positions the bot opened: trades you placed by hand don't use up its slots."""
        return len(self.open_symbols - self.hand_symbols)

    @property
    def cool_path(self):
        return self.book_path.with_name("live_cooldowns.json")

    def cooling(self, symbol: str) -> float:
        """When the coin's cooldown ends (epoch seconds), or 0 if it isn't cooling down."""
        try:
            until = float(json.loads(self.cool_path.read_text()).get(self.key(symbol), 0))
        except (OSError, ValueError):
            return 0.0
        return until if until > time.time() else 0.0

    def _start_cooldown(self, symbol: str, pos: dict):
        try:
            cool = json.loads(self.cool_path.read_text())
        except (OSError, ValueError):
            cool = {}
        now = time.time()
        cool = {k: v for k, v in cool.items() if v > now}
        cool[self.key(symbol)] = now + self.COOLDOWN_BARS * float(pos.get("tf_seconds") or 4 * 3600)
        self.cool_path.write_text(json.dumps(cool))

    def _load_book(self) -> dict:
        try:
            return json.loads(self.book_path.read_text())
        except (OSError, ValueError):
            return {}

    def _save_book(self, book: dict):
        tmp = self.book_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(book, indent=2))
        tmp.replace(self.book_path)

    def _track(self, sig, amount: float, fill: float):
        """Remember a filled entry so manage_exits can run its plan: half at
        target 1 with the stop moved to entry, the rest at target 2, and a
        time limit, the same exits the practice account and backtests use."""
        from .data import tf_seconds
        tf = (getattr(sig, "timeframes", None) or {}).get("entry", "4h")
        with self._lock:
            book = self._load_book()
            book[self.key(sig.symbol)] = {
                "mode": sig.mode, "direction": sig.direction, "entry": fill or sig.entry,
                "stop": sig.stop, "targets": list(sig.targets), "amount": amount,
                "opened_at": time.time(),
                "close_by": time.time() + int(getattr(sig, "max_hold_bars", 30) or 30) * tf_seconds(tf),
                "tp1_done": False, "tf_seconds": tf_seconds(tf),
            }
            self._save_book(book)

    def manage_exits(self, prices: dict[str, float]) -> list[dict]:
        """Run every scan. Spot only (the venue holds the stop/target OCO)."""
        if not self.exchange:
            return []
        events = []
        with self._lock:
            book = self._load_book()
        if not book:
            return []
        if self.futures:
            events, changed = self._manage_futures(prices, book)
            if changed:
                with self._lock:
                    self._save_book(book)
            for e in events:
                self._record(OrderRecord(datetime.now(timezone.utc).isoformat(), e["symbol"], "close", 0.0, 0.0,
                                         0.0, "-", e.get("status", "sent"), "exit: " + e["event"]))
            return events
        ex = self.exchange
        try:
            free_all = ex.fetch_balance().get("free") or {}
        except Exception as exc:
            log.warning("exit check skipped, balance unavailable: %s", exc)
            return []
        changed = False
        for sym, pos in list(book.items()):
            base = sym.split("/")[0]
            held = float(free_all.get(base) or 0.0)
            try:
                open_orders = ex.fetch_open_orders(sym)
            except Exception as exc:
                log.warning("exit check for %s skipped: %s", sym, exc)
                continue
            locked = sum(float(o.get("remaining") or o.get("amount") or 0) for o in open_orders
                         if o.get("side") == "sell")
            # stop or target filled on the exchange: nothing left to manage
            if held + locked < 0.2 * pos["amount"]:
                events.append({"symbol": sym, "event": "closed on the exchange (stop or target filled)"})
                book.pop(sym); changed = True
                continue
            px = prices.get(sym) or prices.get(self.vsym(sym))
            if time.time() >= pos["close_by"]:
                events.append(self._exit_all(sym, "time limit reached"))
                book.pop(sym); changed = True
                continue
            if px and not pos["tp1_done"] and px >= pos["targets"][0]:
                events.append(self._take_half(sym, pos, px))
                pos["tp1_done"] = True; changed = True
        if changed:
            with self._lock:
                self._save_book(book)
        for e in events:
            self._record(OrderRecord(datetime.now(timezone.utc).isoformat(), e["symbol"], "sell", 0.0, 0.0, 0.0,
                                     book.get(e["symbol"], {}).get("mode", "-"), e.get("status", "sent"),
                                     "exit: " + e["event"]))
        return events

    def _cancel(self, sym: str):
        """Cancel every open order on the symbol. On Binance futures, stop and
        take-profit orders live in a separate conditional-order list that a
        plain cancel doesn't touch, so that list is cleared too."""
        try:
            self.exchange.cancel_all_orders(sym)
        except Exception as exc:
            log.warning("cancel for %s: %s", sym, exc)
        if self.futures:
            try:
                self.exchange.cancel_all_orders(sym, params=self._trigger_cancel_params())
            except Exception as exc:
                log.warning("cancel stop/target orders for %s: %s", sym, exc)

    def _exit_all(self, sym: str, why: str) -> dict:
        ex = self.exchange
        self._cancel(sym)
        try:
            base = ex.market(sym)["base"]
            free = float((ex.fetch_balance().get("free") or {}).get(base) or 0.0)
            qty = float(ex.amount_to_precision(sym, free)) if free else 0.0
            if qty:
                ex.create_order(sym, "market", "sell", qty)
            log.warning("EXIT %s: %s, sold %.8g at market", sym, why, qty)
            return {"symbol": sym, "event": f"{why}: sold {qty:g} at market"}
        except Exception as exc:
            log.error("EXIT FAILED for %s (%s): %s — close it by hand", sym, why, exc)
            return {"symbol": sym, "event": f"{why}: sell failed ({str(exc)[:100]})", "status": "error"}

    def _take_half(self, sym: str, pos: dict, px: float) -> dict:
        """Target 1: sell half and protect the rest at entry. If half would be
        under the exchange minimum, only move the stop to entry."""
        ex = self.exchange
        self._cancel(sym)
        try:
            market = ex.market(sym)
            free = float((ex.fetch_balance().get("free") or {}).get(market["base"]) or 0.0)
            min_cost = (market.get("limits", {}).get("cost") or {}).get("min") or 0.0
            half = float(ex.amount_to_precision(sym, free / 2))
            sold = 0.0
            if half * px >= min_cost and (free - half) * px >= min_cost:
                ex.create_order(sym, "market", "sell", half)
                sold = half
            rest = float(ex.amount_to_precision(sym, free - sold))
            self._place_spot_exit(sym, rest, pos["entry"], pos["targets"][-1])
            what = f"sold half ({sold:g})" if sold else "half would be under the exchange minimum, kept it all"
            log.info("target 1 on %s: %s, stop moved to entry", sym, what)
            return {"symbol": sym, "event": f"target 1 hit: {what}; stop moved to entry {pos['entry']:.6g}"}
        except Exception as exc:
            log.error("TARGET 1 HANDLING FAILED for %s: %s — check its stop by hand", sym, exc)
            return {"symbol": sym, "event": f"target 1 handling failed ({str(exc)[:100]})", "status": "error"}

    def sync_positions(self):
        """Refresh the set of symbols we currently hold, when the venue supports it."""
        if not self.exchange:
            return
        try:
            if self.cfg.market_type in ("swap", "future") and self.exchange.has.get("fetchPositions"):
                positions = self.exchange.fetch_positions()
                held = {p["symbol"].split(":")[0] for p in positions if abs(float(p.get("contracts") or 0)) > 0}
                mine = set(self._load_book())
                with self._lock:
                    self.open_symbols = held
                    self.hand_symbols = held - mine
            else:
                # a filled spot buy leaves no open order behind, so also count
                # anything this bot bought that the account still mostly holds —
                # otherwise a restart forgets the position and buys it again
                held = set()
                if self.exchange.has.get("fetchOpenOrders"):
                    held |= {o["symbol"] for o in self.exchange.fetch_open_orders()}
                totals = self.exchange.fetch_balance().get("total") or {}
                bought: dict[str, float] = {}
                for r in self.recent_orders(limit=500):          # newest first
                    if r.get("status") == "sent" and r.get("side") == "buy":
                        bought.setdefault(r["symbol"], float(r.get("amount") or 0))
                for sym, amount in bought.items():
                    base = sym.split("/")[0]
                    if amount and float(totals.get(base) or 0) >= 0.5 * amount:
                        held.add(sym)
                with self._lock:
                    self.open_symbols = held
        except Exception as exc:
            log.warning("position sync failed: %s", exc)

    def recent_orders(self, limit: int = 25) -> list[dict]:
        if not self.log_path.exists():
            return []
        lines = self.log_path.read_text(encoding="utf-8").strip().splitlines()
        out = []
        for line in lines[-limit:]:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out[::-1]
