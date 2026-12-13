"""Funciones PURAS (sin red ni disco) para las instantáneas de posicionamiento BTC en Hyperliquid.

Campos de la API pública de Hyperliquid (``POST https://api.hyperliquid.xyz/info``) según su documentación:
``clearinghouseState`` (posiciones, ``liquidationPx``), ``frontendOpenOrders`` (órdenes con ``isTrigger``,
``triggerPx``, ``orderType``, ``reduceOnly``, ``isPositionTpsl``), ``portfolio`` (PnL histórico ``allTime``) y
``metaAndAssetCtxs`` (mark y open interest). Un dato ausente es ``None``, nunca 0.
"""
from __future__ import annotations

import math

COIN = "BTC"
SCHEMA = 1

# Grupos por VALOR DE CUENTA (USD) y por PnL HISTÓRICO de la cuenta (USD). Umbrales fijos, elegidos antes de ver datos.
SIZE_COHORTS = ((10_000_000, "Titán"), (1_000_000, "Ballena"), (250_000, "Tiburón"), (50_000, "Delfín"),
                (10_000, "Pez"), (0, "Gamba"))
PNL_COHORTS = ((1_000_000, "Élite"), (100_000, "Muy rentable"), (10_000, "Rentable"), (0, "Casi plano +"),
               (-10_000, "Casi plano −"), (-100_000, "Perdedor"), (-1_000_000, "Muy perdedor"), (-math.inf, "Quemado"))
SIZE_NAMES = tuple(n for _, n in SIZE_COHORTS)
PNL_NAMES = tuple(n for _, n in PNL_COHORTS)
MOVES = (0.5, 1, 2, 3, 5, 10)


def f(x):
    try:
        return None if x is None else float(x)
    except (TypeError, ValueError):
        return None


def size_cohort(acct: float | None) -> str | None:
    if acct is None:
        return None
    return next((n for lo, n in SIZE_COHORTS if acct >= lo), SIZE_COHORTS[-1][1])


def pnl_cohort(pnl: float | None) -> str | None:
    if pnl is None:
        return None
    return next(n for lo, n in PNL_COHORTS if pnl >= lo)


def parse_state(address: str, state: dict, coin: str = COIN) -> tuple[dict | None, float | None]:
    """(posición BTC o None si no tiene, valor de cuenta)."""
    acct = f(((state or {}).get("marginSummary") or {}).get("accountValue"))
    for ap in (state or {}).get("assetPositions") or []:
        p = ap.get("position") or {}
        if p.get("coin") != coin:
            continue
        szi = f(p.get("szi")) or 0.0
        if szi == 0:
            return None, acct
        lev = p.get("leverage") or {}
        return {"a": address, "side": "LONG" if szi > 0 else "SHORT", "sz": szi,
                "usd": abs(f(p.get("positionValue")) or 0.0), "entry": f(p.get("entryPx")), "liq": f(p.get("liquidationPx")),
                "lev": f(lev.get("value")), "lev_type": lev.get("type"), "upnl": f(p.get("unrealizedPnl")),
                "acct": acct, "size_coh": size_cohort(acct)}, acct
    return None, acct


def classify_order(o: dict, position_btc: float | None = None, coin: str = COIN) -> dict | None:
    """SL / TP / LIMIT / TRIGGER con precio efectivo y nocional. ``side`` B = compra, A = venta.
    Un TP/SL de posición completa llega con sz = 0: se valora con la posición actual; si no se conoce, se descarta."""
    if (o or {}).get("coin") != coin:
        return None
    trig = bool(o.get("isTrigger"))
    ot = str(o.get("orderType") or "")
    px = f(o.get("triggerPx")) if trig else f(o.get("limitPx"))
    sz = f(o.get("sz"))
    whole = bool(o.get("isPositionTpsl")) and not sz
    if whole:
        sz = abs(position_btc) if position_btc else None
    if not px or not sz:
        return None
    kind = ("TP" if "take profit" in ot.lower() else "SL" if "stop" in ot.lower() else "TRIGGER") if trig else "LIMIT"
    side = "BUY" if o.get("side") == "B" else "SELL"
    ro = bool(o.get("reduceOnly"))
    return {"kind": kind, "side": side, "px": px, "sz": sz, "usd": px * sz, "ro": ro, "whole": whole,
            "role": stop_role(kind, side, ro, whole), "otype": ot, "placed_ms": o.get("timestamp")}


def stop_role(kind: str, side: str, reduce_only: bool, whole: bool) -> str | None:
    """Reduce-only o de posición completa → CIERRA (compra cierra un corto, venta cierra un largo); si no, ENTRADA."""
    if kind not in ("SL", "TP"):
        return None
    if reduce_only or whole:
        return "CIERRA_CORTO" if side == "BUY" else "CIERRA_LARGO"
    return "ENTRADA_COMPRA" if side == "BUY" else "ENTRADA_VENTA"


def portfolio_pnl(resp) -> float | None:
    """Último valor de ``allTime.pnlHistory`` en la respuesta de ``portfolio`` (lista de [periodo, datos])."""
    try:
        for period, data in resp or []:
            if period == "allTime":
                h = data.get("pnlHistory") or []
                return float(h[-1][1]) if h else None
    except (TypeError, ValueError, IndexError, AttributeError):
        return None
    return None


def market_ctx(resp, coin: str = COIN) -> dict:
    try:
        meta, ctxs = resp
        i = [u["name"] for u in meta["universe"]].index(coin)
        c = ctxs[i]
        return {"mark": f(c.get("markPx")), "oracle": f(c.get("oraclePx")), "oi_btc": f(c.get("openInterest")),
                "funding_h": f(c.get("funding")), "day_ntl_vlm": f(c.get("dayNtlVlm"))}
    except (TypeError, ValueError, KeyError, IndexError):
        return {"mark": None, "oracle": None, "oi_btc": None, "funding_h": None, "day_ntl_vlm": None}


def move_table(positions: list[dict], orders: list[dict], price: float, moves=MOVES) -> list[dict]:
    """Si el precio se moviera ±m %: USD de liquidaciones cruzadas (largos al bajar, cortos al subir), stops y TP
    cruzados, separando stops que CIERRAN posiciones de stops de ENTRADA, y reparto por grupo. Sólo carteras leídas."""
    rows = []
    for m in moves:
        for sgn in (-1, 1):
            tgt = price * (1 + sgn * m / 100)
            lo, hi = (tgt, price) if sgn < 0 else (price, tgt)
            want = "LONG" if sgn < 0 else "SHORT"
            liq = [p for p in positions if p.get("liq") and lo <= p["liq"] <= hi and p["side"] == want]
            ords = [o for o in orders if lo <= o["px"] <= hi]
            by_pnl, by_size = {}, {}
            for p in liq:
                by_pnl[p.get("pnl_coh") or "?"] = by_pnl.get(p.get("pnl_coh") or "?", 0) + p["usd"]
                by_size[p.get("size_coh") or "?"] = by_size.get(p.get("size_coh") or "?", 0) + p["usd"]
            sl_pnl = {}
            for o in ords:
                if o["kind"] == "SL":
                    sl_pnl[o.get("pnl_coh") or "?"] = sl_pnl.get(o.get("pnl_coh") or "?", 0) + o["usd"]
            rows.append({"move_pct": sgn * m, "target_px": round(tgt, 1),
                         "liq_usd": round(sum(p["usd"] for p in liq)), "liq_n": len(liq),
                         "sl_close_usd": round(sum(o["usd"] for o in ords if o["kind"] == "SL" and o["role"].startswith("CIERRA"))),
                         "sl_entry_usd": round(sum(o["usd"] for o in ords if o["kind"] == "SL" and o["role"].startswith("ENTRADA"))),
                         "tp_usd": round(sum(o["usd"] for o in ords if o["kind"] == "TP")),
                         "liq_by_pnl": {k: round(v) for k, v in by_pnl.items()},
                         "liq_by_size": {k: round(v) for k, v in by_size.items()},
                         "sl_by_pnl": {k: round(v) for k, v in sl_pnl.items()}})
    return rows


def group_bias(positions: list[dict], key: str, names: tuple) -> list[dict]:
    out = []
    for n in names:
        g = [p for p in positions if p.get(key) == n]
        lu = sum(p["usd"] for p in g if p["side"] == "LONG")
        su = sum(p["usd"] for p in g if p["side"] == "SHORT")
        out.append({"group": n, "wallets": len(g), "long_usd": round(lu), "short_usd": round(su),
                    "long_pct": round(lu / (lu + su) * 100, 2) if lu + su > 0 else None})
    return out


def snapshot(t_ms: int, market: dict, positions: list[dict], orders: list[dict], meta: dict) -> dict:
    """Instantánea autocontenida. Las etiquetas por PnL son las conocidas en ``t_ms`` (``pnl_read_ms`` en cada fila)."""
    lu = sum(p["usd"] for p in positions if p["side"] == "LONG")
    su = sum(p["usd"] for p in positions if p["side"] == "SHORT")
    oi_usd = market["oi_btc"] * market["mark"] if market.get("oi_btc") and market.get("mark") else None
    price = market.get("mark")
    derived = {}
    if price:
        derived = {"move_table": move_table(positions, orders, price),
                   "size_groups": group_bias(positions, "size_coh", SIZE_NAMES),
                   "pnl_groups": group_bias(positions, "pnl_coh", PNL_NAMES)}
    return {"schema": SCHEMA, "t": t_ms, "market": market,
            "coverage": meta | {"wallets_with_btc": len(positions), "long_usd": round(lu), "short_usd": round(su),
                                "pnl_labelled": sum(1 for p in positions if p.get("pnl_coh")),
                                # OI de Hyperliquid es de un lado: cobertura = (largos + cortos) / (2 × OI)
                                "share_of_hl_oi_pct": round((lu + su) / (2 * oi_usd) * 100, 2) if oi_usd else None},
            "positions": positions, "orders": orders, "derived": derived}
