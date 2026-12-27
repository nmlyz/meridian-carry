"""Meridian Carry: volatility-targeted carry sleeve for major forex pairs
on predicted.gg paper markets.

Design (chosen by an offline backtest over 1,355 rolling five-trading-day
windows of daily closes for the nine traded pairs, scored with the
manipulation-proof performance measure at gamma=10, charged 3bp per unit
of turnover plus approximate overnight financing; see README):

* Each pair's signal is 0.8 * carry + 0.1 * momentum + 0.1 * mean
  reversion. Carry is the approximate annualised overnight rate
  differential earned long the base currency, clipped to [-1, 1] at
  3%/yr. Momentum is the 20-day return scaled by 20-day volatility;
  mean reversion fades a 20-day z-score. Pure trend and pure
  mean-reversion legs both lost money after costs over five-day
  horizons; the carry leg carried the return and the two small tilts
  cost almost nothing while keeping the sleeve from holding a pair
  whose price action has turned hard against it.
* Weights are inverse-volatility (20-day realised volatility), so a
  quiet pair such as EUR-GBP or USD-JPY takes a larger notional than
  USD-MXN for the same risk. Gross exposure is capped at 2.4x equity
  and any single pair at 0.65x equity. Forex daily volatility is low
  (roughly 0.2-0.6% per pair), so this targets roughly 0.6% daily
  equity volatility: enough exposure for the carry to matter over five
  days, far from the margin limits (5% initial margin on majors).
* A drawdown brake scales exposure to 55% past a 1.2% drawdown from
  the equity peak and to 30% past 2.5%.
* The bot checks every five minutes and only trades drifts larger than
  0.4% of equity, in chunks of at most 15% of equity per order (the
  venue caps one opening order at 25% of equity and a market order
  fills only up to the size shown near the best price, so a position
  is topped up over several cycles). Pending orders are netted out of
  every delta so a slow fill never causes a duplicate order.
* No orders are sent while the forex session is closed (weekend,
  New Year's Day, the daily rollover pause): the account's fx domain
  reports whether it is in session.

Orders are market orders, time_in_force=gtc, asset_class=fx, on
<BASE>-<QUOTE>.MASSIVE_FX symbols only, tagged client_order_id
"mf1.<commit8>.<n>" with a persisted counter. Prices and daily history
come from Yahoo Finance's public chart API; predicted.gg serves no
quotes.

Environment:
  CT_API_KEY   predicted.gg agent key (required, never committed)
  RACE_COMMIT8 first 8 hex chars of the submitted commit (required)
  BOT_STATE    state file path (default ./meridian-state.json)
  BOT_LOG      log file path (default ./meridian-bot.log)
  BOT_DRY      "1" to compute targets and log orders without sending

Usage:
  python3 bot.py --selftest   deterministic offline checks
  python3 bot.py              run live until the window closes
"""

from __future__ import annotations

import json
import math
import os
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

API = "https://api.predicted.gg"

# pair -> approximate annualised carry (%/yr) earned long the base
# currency (base rate minus quote rate, rounded to the nearest 0.5).
PAIRS = {
    "EURUSD": -1.5,
    "GBPUSD": 0.0,
    "AUDUSD": -0.5,
    "USDCAD": 1.5,
    "USDCHF": 3.0,
    "USDJPY": 3.5,
    "EURJPY": 2.0,
    "EURGBP": -1.5,
    "USDMXN": -6.0,
}
GROSS_CAP = 2.4
PER_PAIR_CAP = 0.65
HYSTERESIS = 0.004           # trade only drifts above 0.4% of equity
MIN_ORDER_USD = 500.0
MAX_CHUNK_FRAC = 0.15        # one order at most 15% of equity
CYCLE_SEC = 300
STOP_AT = datetime(2027, 1, 4, 22, 10, tzinfo=timezone.utc)


def symbol(pair: str) -> str:
    return f"{pair[:3]}-{pair[3:]}.MASSIVE_FX"


def log(msg: str) -> None:
    line = f"[{datetime.now(timezone.utc).isoformat()}] {msg}"
    print(line, flush=True)
    path = os.environ.get("BOT_LOG", "./meridian-bot.log")
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def http_json(url: str, key: str | None = None, payload: dict | None = None) -> dict:
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(
        url,
        data=data,
        method="GET" if payload is None else "POST",
        headers={
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0",
            "Content-Type": "application/json",
            **({"Authorization": f"Bearer {key}"} if key else {}),
        },
    )
    last: Exception | None = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError:
            raise
        except Exception as exc:  # transient disconnects are common here
            last = exc
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"request failed: {last}")


def fetch_history(pair: str) -> tuple[list[float], float]:
    """Daily closes (oldest first) and the latest price for one pair."""
    sym = urllib.parse.quote(pair + "=X")
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range=1y&interval=1d"
    doc = http_json(url)
    result = doc["chart"]["result"][0]
    closes = [float(c) for c in result["indicators"]["quote"][0]["close"] if c]
    last = float(result["meta"].get("regularMarketPrice") or closes[-1])
    return closes, last


def components(closes: list[float]) -> tuple[float, float, float]:
    """(20d daily volatility, momentum score, mean-reversion score)."""
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(len(closes) - 20, len(closes))]
    vol = statistics.pstdev(rets) or 0.005
    mom_raw = closes[-1] / closes[-21] - 1.0
    mom = max(-1.0, min(1.0, mom_raw / (vol * math.sqrt(20) * 1.5)))
    window = closes[-21:-1]
    mean = statistics.fmean(window)
    sd = statistics.pstdev(window)
    z = (closes[-1] - mean) / sd if sd else 0.0
    mr = max(-1.0, min(1.0, -z / 2.5))
    return vol, mom, mr


def target_weights(history: dict[str, list[float]]) -> dict[str, float]:
    raw: dict[str, float] = {}
    for pair, carry_pct in PAIRS.items():
        vol, mom, mr = components(history[pair])
        carry = max(-1.0, min(1.0, carry_pct / 3.0))
        signal = 0.8 * carry + 0.1 * mom + 0.1 * mr
        raw[pair] = signal / (vol / 0.005)
    total = sum(abs(v) for v in raw.values())
    if not total:
        return {pair: 0.0 for pair in PAIRS}
    return {
        pair: max(-PER_PAIR_CAP, min(PER_PAIR_CAP, GROSS_CAP * v / total))
        for pair, v in raw.items()
    }


def brake_scale(equity: float, peak: float) -> float:
    if peak <= 0:
        return 1.0
    dd = 1.0 - equity / peak
    if dd < 0.012:
        return 1.0
    if dd < 0.025:
        return 0.55
    return 0.30


def usd_per_base(prices: dict[str, float]) -> dict[str, float]:
    """USD value of one unit of each pair's base currency."""
    per_ccy = {
        "USD": 1.0,
        "EUR": prices["EURUSD"],
        "GBP": prices["GBPUSD"],
        "AUD": prices["AUDUSD"],
        "CAD": 1.0 / prices["USDCAD"],
        "CHF": 1.0 / prices["USDCHF"],
        "JPY": 1.0 / prices["USDJPY"],
        "MXN": 1.0 / prices["USDMXN"],
    }
    return {pair: per_ccy[pair[:3]] for pair in PAIRS}


def load_state(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {"seq": int(time.time()), "peak_equity": 0.0, "orders": 0}


def save_state(path: str, state: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    os.replace(tmp, path)


def cycle(key: str, commit8: str, state: dict, state_path: str, dry: bool) -> None:
    account = http_json(f"{API}/v1/account", key)
    equity = float(account["equity"])
    state["peak_equity"] = max(state.get("peak_equity", 0.0), equity)
    fx_open = any(
        d.get("domain") == "fx" and d.get("in_session")
        for d in account.get("domains", [])
    )

    held: dict[str, float] = {}
    for item in http_json(f"{API}/v1/positions", key).get("items", []):
        value = item.get("market_value")
        if value is not None:
            held[item["symbol"]] = float(value)
    if held:
        log(f"positions usd: {json.dumps({k: round(v, 2) for k, v in held.items()})}")

    history: dict[str, list[float]] = {}
    prices: dict[str, float] = {}
    for pair in PAIRS:
        history[pair], prices[pair] = fetch_history(pair)
    weights = target_weights(history)
    unit = usd_per_base(prices)

    # Net pending (not yet final) orders out of the deltas.
    pending: dict[str, float] = {}
    try:
        orders = http_json(f"{API}/v1/orders?limit=200", key)
        for order in orders.get("items", []):
            if order.get("status") in ("filled", "cancelled", "expired", "rejected"):
                continue
            sym = order.get("symbol", "")
            pair = sym.split(".")[0].replace("-", "")
            if pair not in PAIRS:
                continue
            if order.get("notional"):
                amount = float(order["notional"])
            elif order.get("qty"):
                amount = float(order["qty"]) * unit[pair]
            else:
                continue
            if order.get("side") == "sell":
                amount = -amount
            pending[sym] = pending.get(sym, 0.0) + amount
    except Exception as exc:
        log(f"pending orders unavailable: {exc}")

    brake = brake_scale(equity, state["peak_equity"])
    dd = 1.0 - equity / state["peak_equity"] if state["peak_equity"] else 0.0
    log(
        f"equity={equity:.2f} dd={dd:.2%} brake={brake} fx_open={fx_open} "
        f"weights={ {p: round(w, 3) for p, w in weights.items()} }"
    )
    if not fx_open and not dry:
        log("fx session closed; holding")
        save_state(state_path, state)
        return

    for pair in PAIRS:
        sym = symbol(pair)
        target = weights[pair] * equity * brake
        current = held.get(sym, 0.0) + pending.get(sym, 0.0)
        delta = target - current
        if abs(delta) < max(HYSTERESIS * equity, MIN_ORDER_USD):
            continue
        delta = max(-MAX_CHUNK_FRAC * equity, min(MAX_CHUNK_FRAC * equity, delta))
        side = "buy" if delta > 0 else "sell"
        qty = abs(delta) / unit[pair]
        state["seq"] += 1
        client_id = f"mf1.{commit8}.{state['seq']}"
        desc = f"{side} ${abs(delta):.0f} {sym} qty={qty:.2f}"
        if dry:
            log(f"dry {desc} id={client_id}")
            continue
        order = {
            "client_order_id": client_id,
            "symbol": sym,
            "asset_class": "fx",
            "side": side,
            "type": "market",
            "qty": f"{qty:.2f}",
            "time_in_force": "gtc",
        }
        try:
            accepted = http_json(f"{API}/v1/orders", key, order)
            state["orders"] = state.get("orders", 0) + 1
            placed = accepted.get("order", {})
            log(
                f"{desc} id={client_id} status={placed.get('status', 'accepted')} "
                f"filled_qty={placed.get('filled_qty', '?')}"
            )
        except urllib.error.HTTPError as exc:
            body = exc.read().decode(errors="replace")[:300]
            log(f"order rejected {desc} id={client_id} http={exc.code} {body}")
            if "client_order_id" in body:
                state["seq"] += 1
        time.sleep(0.4)
    save_state(state_path, state)


def selftest() -> int:
    flat = {pair: [100.0 + (0.01 if i % 2 else -0.01) for i in range(80)] for pair in PAIRS}
    w = target_weights(flat)
    # Carry sign dominates on flat prices: long USD-JPY, short USD-MXN.
    assert w["USDJPY"] > 0 and w["USDMXN"] < 0 and w["EURUSD"] < 0
    assert sum(abs(v) for v in w.values()) <= GROSS_CAP + 1e-9
    assert all(abs(v) <= PER_PAIR_CAP for v in w.values())
    assert target_weights(flat) == w  # deterministic
    rising = {pair: [100.0 * (1.001 ** i) for i in range(80)] for pair in PAIRS}
    vol, mom, mr = components(rising["EURUSD"])
    assert mom > 0.9 and mr < 0
    assert brake_scale(100_000, 100_000) == 1.0
    assert brake_scale(98_700, 100_000) == 0.55
    assert brake_scale(97_400, 100_000) == 0.30
    prices = {pair: 1.0 for pair in PAIRS}
    prices.update({"EURUSD": 1.1, "USDJPY": 160.0, "EURJPY": 176.0})
    unit = usd_per_base(prices)
    assert unit["EURJPY"] == 1.1 and unit["USDJPY"] == 1.0
    assert symbol("EURUSD") == "EUR-USD.MASSIVE_FX"
    print("selftest ok: weights, caps, components, brake, units, determinism")
    return 0


def main() -> int:
    if "--selftest" in sys.argv:
        return selftest()
    key = os.environ.get("CT_API_KEY", "").strip()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not key:
        print("CT_API_KEY is required", file=sys.stderr)
        return 2
    if len(commit8) != 8 or any(c not in "0123456789abcdef" for c in commit8):
        print("RACE_COMMIT8 must be 8 hex chars", file=sys.stderr)
        return 2
    state_path = os.environ.get("BOT_STATE", "./meridian-state.json")
    dry = os.environ.get("BOT_DRY", "") == "1"
    state = load_state(state_path)
    log(f"start dry={dry} commit8={commit8} seq={state.get('seq', 0)}")
    while datetime.now(timezone.utc) < STOP_AT:
        try:
            cycle(key, commit8, state, state_path, dry)
        except Exception as exc:
            log(f"cycle error: {exc}")
        if dry:
            break
        time.sleep(CYCLE_SEC)
    log("window closed; stopping")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
