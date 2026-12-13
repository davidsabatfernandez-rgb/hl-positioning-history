"""Una pasada del recolector (pensado para GitHub Actions cada 30 min).

1. ``metaAndAssetCtxs``: mark y OI de BTC.
2. Descubre carteras escuchando ~60 s el canal público ``trades`` de BTC (``users`` = [comprador, vendedor]).
3. Lee ``clearinghouseState`` de las carteras del grupo (primero las que tenían posición BTC).
4. Lee ``frontendOpenOrders`` de las de mayor nocional y ``portfolio`` (PnL histórico) de las que no tienen etiqueta
   reciente.
5. Escribe ``data/snapshots/AAAA/MM/DD/HHMM.json.gz`` y actualiza ``state/pool.json`` y ``state/pnl.json``.

Presupuesto: ``WEIGHT_PER_MIN`` de peso por minuto (límite documentado de Hyperliquid: 1200 por IP).
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import sys
import time
import urllib.error
import urllib.request
from collections import deque
from pathlib import Path

from collector import hl

INFO = "https://api.hyperliquid.xyz/info"
WS = "wss://api.hyperliquid.xyz/ws"
WEIGHT_PER_MIN = 800
W_STATE, W_DEFAULT = 2, 20          # clearinghouseState = 2; resto de info = 20 (doc de rate limits)
POOL_MAX = 4000
MIN_TRADE_USD = 10_000              # una cartera entra al grupo si se la ve en una operación BTC ≥ 10 k$
MAX_STATES = 900                    # lecturas de posición por pasada
MAX_ORDERS = 120                    # carteras (las de más nocional) a las que se piden órdenes
MAX_PNL = 40                        # PnL histórico nuevos por pasada
PNL_TTL_MS = 24 * 3_600_000
TIME_BUDGET_S = 9 * 60


def now_ms() -> int:
    return int(time.time() * 1000)


class Api:
    def __init__(self, per_min: int = WEIGHT_PER_MIN):
        self.per_min = per_min
        self.used: deque = deque()
        self.calls = self.errors = 0

    def post(self, body: dict, weight: int):
        while True:
            t = time.monotonic()
            while self.used and self.used[0][0] < t - 60:
                self.used.popleft()
            if sum(w for _, w in self.used) + weight <= self.per_min:
                break
            time.sleep(0.25)
        self.used.append((time.monotonic(), weight))
        for attempt in range(4):
            try:
                req = urllib.request.Request(INFO, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=20) as r:
                    self.calls += 1
                    return json.loads(r.read())
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    time.sleep(5 * (attempt + 1))
                    continue
                raise
            except (urllib.error.URLError, TimeoutError):
                time.sleep(2 * (attempt + 1))
        self.errors += 1
        raise RuntimeError(f"sin respuesta tras reintentos: {body.get('type')}")


def discover(seconds: float) -> dict[str, float]:
    """Direcciones vistas en operaciones BTC ≥ MIN_TRADE_USD durante ``seconds`` (máximo nocional visto)."""
    from websockets.sync.client import connect
    seen: dict[str, float] = {}
    end = time.time() + seconds
    try:
        with connect(WS, open_timeout=15) as ws:
            ws.send(json.dumps({"method": "subscribe", "subscription": {"type": "trades", "coin": hl.COIN}}))
            while time.time() < end:
                try:
                    m = json.loads(ws.recv(timeout=max(0.1, end - time.time())))
                except TimeoutError:
                    break
                if m.get("channel") != "trades":
                    continue
                for t in m.get("data") or []:
                    usd = float(t["px"]) * float(t["sz"])
                    if usd < MIN_TRADE_USD:
                        continue
                    for u in t.get("users") or []:
                        if u:
                            seen[u] = max(seen.get(u, 0.0), usd)
    except Exception as e:                       # sin WS se sigue con el grupo guardado
        print(f"aviso: WS trades falló: {e!r}", file=sys.stderr)
    return seen


def load(p: Path, default):
    try:
        return json.loads(p.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save(p: Path, obj) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, separators=(",", ":")))
    os.replace(tmp, p)


def update_pool(pool: dict, seen: dict[str, float], t: int) -> None:
    for a, usd in seen.items():
        e = pool.setdefault(a, {"first": t, "last_seen": t, "max_trade": 0.0, "read": 0, "btc_usd": None})
        e["last_seen"] = t
        e["max_trade"] = max(e["max_trade"], usd)
    if len(pool) > POOL_MAX:   # fuera primero las que no tienen posición BTC y llevan más tiempo sin verse
        keep = sorted(pool.items(), key=lambda kv: (bool(kv[1].get("btc_usd")), kv[1]["last_seen"]), reverse=True)
        for a, _ in keep[POOL_MAX:]:
            del pool[a]


def pick_reads(pool: dict, cap: int) -> list[str]:
    """Primero las que tenían posición BTC (de mayor a menor), luego las nunca leídas, luego las más antiguas."""
    held = sorted((a for a, e in pool.items() if e.get("btc_usd")), key=lambda a: -pool[a]["btc_usd"])
    rest = sorted((a for a, e in pool.items() if not e.get("btc_usd")), key=lambda a: (pool[a]["read"], -pool[a]["max_trade"]))
    return (held + rest)[:cap]


def run(out: Path, state: Path, ws_seconds: float) -> dict:
    t0 = time.time()
    api = Api()
    pool = load(state / "pool.json", {})
    pnl = load(state / "pnl.json", {})
    market = hl.market_ctx(api.post({"type": "metaAndAssetCtxs"}, W_DEFAULT))
    seen = discover(ws_seconds)
    update_pool(pool, seen, now_ms())
    positions, n_read, n_err = [], 0, 0
    for a in pick_reads(pool, MAX_STATES):
        if time.time() - t0 > TIME_BUDGET_S * 0.55:
            break
        try:
            pos, acct = hl.parse_state(a, api.post({"type": "clearinghouseState", "user": a}, W_STATE))
        except Exception:
            n_err += 1
            continue
        n_read += 1
        pool[a]["read"] = now_ms()
        pool[a]["btc_usd"] = pos["usd"] if pos else None
        if pos:
            pos["read_ms"] = pool[a]["read"]
            positions.append(pos)
    # PnL histórico (etiqueta point-in-time): las de más nocional sin etiqueta o con etiqueta de > 24 h
    t = now_ms()
    stale = [p for p in sorted(positions, key=lambda p: -p["usd"]) if t - (pnl.get(p["a"]) or [0])[0] > PNL_TTL_MS]
    for p in stale[:MAX_PNL]:
        if time.time() - t0 > TIME_BUDGET_S * 0.75:
            break
        try:
            pnl[p["a"]] = [now_ms(), hl.portfolio_pnl(api.post({"type": "portfolio", "user": p["a"]}, W_DEFAULT))]
        except Exception:
            n_err += 1
    for p in positions:
        v = pnl.get(p["a"])
        p["pnl_all"], p["pnl_read_ms"] = (v[1], v[0]) if v else (None, None)
        p["pnl_coh"] = hl.pnl_cohort(p["pnl_all"])
    # órdenes abiertas de las carteras con más nocional
    orders, n_ord = [], 0
    for p in sorted(positions, key=lambda p: -p["usd"])[:MAX_ORDERS]:
        if time.time() - t0 > TIME_BUDGET_S:
            break
        try:
            r = api.post({"type": "frontendOpenOrders", "user": p["a"]}, W_DEFAULT)
        except Exception:
            n_err += 1
            continue
        n_ord += 1
        rt = now_ms()
        for x in r or []:
            o = hl.classify_order(x, p["sz"])
            if o:
                orders.append(o | {"a": p["a"], "size_coh": p["size_coh"], "pnl_coh": p["pnl_coh"], "read_ms": rt})
    t_snap = now_ms()
    snap = hl.snapshot(t_snap, market, positions, orders, {
        "pool_size": len(pool), "new_seen_ws": len(seen), "ws_seconds": ws_seconds, "states_read": n_read,
        "orders_wallets_read": n_ord, "errors": n_err, "api_calls": api.calls, "run_seconds": round(time.time() - t0, 1),
        "runner": "github-actions" if os.environ.get("GITHUB_ACTIONS") else "local"})
    g = time.gmtime(t_snap / 1000)
    path = out / time.strftime("%Y/%m/%d", g) / (time.strftime("%H%M", g) + ".json.gz")
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt") as fh:
        json.dump(snap, fh, separators=(",", ":"))
    save(state / "pool.json", pool)
    save(state / "pnl.json", {a: v for a, v in pnl.items() if a in pool})
    return {"file": str(path)} | snap["coverage"]


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=Path("data/snapshots"))
    ap.add_argument("--state", type=Path, default=Path("state"))
    ap.add_argument("--ws-seconds", type=float, default=60)
    a = ap.parse_args(argv)
    print(json.dumps(run(a.out, a.state, a.ws_seconds), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
