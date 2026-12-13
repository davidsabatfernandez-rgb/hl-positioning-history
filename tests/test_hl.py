"""Datos SINTÉTICOS conocidos, sin red."""
import json

import pytest

from collector import hl
from collector import run as R


def state(szi, value, liq, acct="5000000", coin="BTC"):
    return {"marginSummary": {"accountValue": acct},
            "assetPositions": [{"position": {"coin": coin, "szi": str(szi), "positionValue": str(value), "entryPx": "100",
                                             "liquidationPx": None if liq is None else str(liq),
                                             "leverage": {"type": "cross", "value": 10}, "unrealizedPnl": "1.5"}}]}


def test_parse_state_long_short_flat_and_other_coin():
    p, a = hl.parse_state("0xa", state(2, 200, 90))
    assert p["side"] == "LONG" and p["usd"] == 200 and p["liq"] == 90 and a == 5e6 and p["size_coh"] == "Ballena"
    p, _ = hl.parse_state("0xa", state(-1, 100, None))
    assert p["side"] == "SHORT" and p["liq"] is None
    assert hl.parse_state("0xa", state(0, 0, None))[0] is None
    assert hl.parse_state("0xa", state(1, 100, 90, coin="ETH"))[0] is None


def test_cohort_bounds():
    assert hl.size_cohort(None) is None and hl.size_cohort(10_000_000) == "Titán" and hl.size_cohort(5) == "Gamba"
    assert hl.pnl_cohort(100_000) == "Muy rentable" and hl.pnl_cohort(-2e6) == "Quemado" and hl.pnl_cohort(None) is None


def test_classify_order_roles():
    sl_short = {"coin": "BTC", "isTrigger": True, "orderType": "Stop Market", "triggerPx": "105", "sz": "1", "side": "B",
                "reduceOnly": True}
    o = hl.classify_order(sl_short)
    assert o["kind"] == "SL" and o["role"] == "CIERRA_CORTO" and o["usd"] == 105
    entry = sl_short | {"reduceOnly": False}
    assert hl.classify_order(entry)["role"] == "ENTRADA_COMPRA"
    tp_whole = {"coin": "BTC", "isTrigger": True, "orderType": "Take Profit Market", "triggerPx": "110", "sz": "0",
                "side": "A", "isPositionTpsl": True}
    o = hl.classify_order(tp_whole, 2.0)
    assert o["kind"] == "TP" and o["sz"] == 2.0 and o["role"] == "CIERRA_LARGO"
    assert hl.classify_order(tp_whole, None) is None                  # sin tamaño conocido: se descarta
    lim = {"coin": "BTC", "isTrigger": False, "limitPx": "95", "sz": "1", "side": "B"}
    assert hl.classify_order(lim)["kind"] == "LIMIT" and hl.classify_order(lim)["role"] is None
    assert hl.classify_order(lim | {"coin": "ETH"}) is None


def test_portfolio_and_market():
    assert hl.portfolio_pnl([["day", {}], ["allTime", {"pnlHistory": [[1, "5"], [2, "-7.5"]]}]]) == -7.5
    assert hl.portfolio_pnl([["allTime", {"pnlHistory": []}]]) is None and hl.portfolio_pnl(None) is None
    m = hl.market_ctx([{"universe": [{"name": "ETH"}, {"name": "BTC"}]}, [{}, {"markPx": "100", "openInterest": "7"}]])
    assert m["mark"] == 100 and m["oi_btc"] == 7
    assert hl.market_ctx(None)["mark"] is None


def P(a, side, usd, liq, pnl_coh=None):
    return {"a": a, "side": side, "sz": usd / 100 * (1 if side == "LONG" else -1), "usd": usd, "liq": liq,
            "size_coh": "Ballena", "pnl_coh": pnl_coh}


def test_move_table_and_snapshot():
    ps = [P("0xa", "LONG", 1000, 98.5, "Quemado"), P("0xb", "SHORT", 400, 101.5, "Muy rentable"), P("0xc", "LONG", 300, 104)]
    od = [{"kind": "SL", "side": "BUY", "px": 101.0, "usd": 50, "role": "CIERRA_CORTO", "pnl_coh": "Muy rentable"},
          {"kind": "SL", "side": "BUY", "px": 101.2, "usd": 20, "role": "ENTRADA_COMPRA", "pnl_coh": None},
          {"kind": "TP", "side": "SELL", "px": 99.0, "usd": 20, "role": "CIERRA_LARGO", "pnl_coh": None}]
    s = hl.snapshot(1, {"mark": 100.0, "oi_btc": 70.0}, ps, od, {"pool_size": 3})
    mt = {r["move_pct"]: r for r in s["derived"]["move_table"]}
    assert mt[-2]["liq_usd"] == 1000 and mt[-2]["liq_by_pnl"] == {"Quemado": 1000}
    assert mt[2]["liq_usd"] == 400 and mt[2]["sl_close_usd"] == 50 and mt[2]["sl_entry_usd"] == 20
    assert mt[2]["sl_by_pnl"] == {"Muy rentable": 50, "?": 20} and mt[-1]["tp_usd"] == 20 and mt[-1]["liq_usd"] == 0
    assert s["coverage"]["share_of_hl_oi_pct"] == pytest.approx(1700 / 14000 * 100, abs=0.01)
    assert hl.snapshot(1, {"mark": None, "oi_btc": None}, ps, [], {})["derived"] == {}
    json.dumps(s)


def test_pool_update_eviction_and_pick_order():
    pool = {}
    R.update_pool(pool, {"0x1": 20_000, "0x2": 50_000}, 10)
    pool["0x1"]["btc_usd"] = 5e5
    R.update_pool(pool, {"0x2": 30_000}, 20)
    assert pool["0x2"]["max_trade"] == 50_000 and pool["0x2"]["last_seen"] == 20
    assert R.pick_reads(pool, 10)[0] == "0x1"
    old = R.POOL_MAX
    R.POOL_MAX = 1
    try:
        R.update_pool(pool, {"0x3": 11_000}, 30)
        assert list(pool) == ["0x1"]                                  # la que tiene posición BTC se queda
    finally:
        R.POOL_MAX = old
