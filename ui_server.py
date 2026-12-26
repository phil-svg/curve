"""Tiny localhost UI for the generalised bad-debt sim.

Run:   python3 src/ui_server.py [--port 8765]
Open:  http://127.0.0.1:8765/

Endpoints:
  GET  /             -> HTML page (form + inline SVG chart)
  GET  /onchain      -> on-chain measured bad-debt series (fixed reference)
  POST /run          -> body JSON with sim params, runs pipeline, returns per-block series

Every /run invocation calls build_ema_precompute.py + synth_bad_debt.py as
subprocesses (same pipeline the CLI uses); intermediate files land in tmp/
and get cleaned up after the response is sent.
"""
from __future__ import annotations
import argparse
import bisect
import hashlib
import json
import zlib
import os
import re
import subprocess
import sys
import tempfile
import struct
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

_R = Path(__file__).resolve().parent
for _d in (_R, _R / "sim", _R / "fetchers"):
    sys.path.insert(0, str(_d))
import single_user  # noqa: E402
import venues  # noqa: E402

HERE = Path(__file__).resolve().parent
CASE = HERE.parent
V1SIM = CASE.parent.parent
BUILD_SCRIPT = HERE / "sim" / "build_ema_precompute.py"
SYNTH_SCRIPT = HERE / "sim" / "synth_bad_debt.py"
ROUTED_SCRIPT = HERE / "sim" / "routed_sim.py"
# C++ routed engine + the fixed gas model it runs under (user decision:
# 100 gwei hardcoded; ETH price only sets the $ cost of that gas).
CPP_ENGINE = HERE / "bin" / "routed_engine"
BASE_FEE_GWEI = 100.0        # legacy, no longer priced in
ETH_PRICE_USD = 2000.0       # legacy, no longer priced in
GAS_USD = 10.0               # flat dollar gas per tx (arb round trip / hard liq)


def _aggregate_arb_log(path: Path, stride: int = 1, last_id: int | None = None) -> dict:
    """Per-block + total soft-liq stats from an arb-log file (same schema for
    the C++ sweep and routed_sim).
      LIQ  (i=0): dx = crvUSD in → usd = dx
      DELIQ(i=1): dx = coll in   → usd = dx × target price
    PnL is an inventory mark at the schedule price.

    stride > 1: the C++ engine decimates rows to buckets whose ids are the
    bucket-END step (stride-1, 2*stride-1, …, last). Trades on non-emitted
    steps are folded into their bucket's id so the SL chart's per-row lookup
    still finds them."""
    def bucket(b: int) -> int:
        if stride <= 1:
            return b
        e = ((b // stride) + 1) * stride - 1
        return min(e, last_id) if last_id is not None else e
    per_block = {}
    tot = {"liq_usd": 0.0, "deliq_usd": 0.0, "liq_n": 0, "deliq_n": 0,
           "liq_pnl": 0.0, "deliq_pnl": 0.0}
    try:
        for tr in json.loads(path.read_text()):
            dx = int(tr["dx"]) / 1e18
            if dx == 0:
                continue
            dy = int(tr["dy"]) / 1e18
            tgt = int(tr["target_p"]) / 1e18
            if int(tr["i"]) == 0:
                usd = dx
                pnl = dy * tgt - dx
                d = "LIQ"
                tot["liq_usd"] += usd
                tot["liq_n"] += 1
                tot["liq_pnl"] += pnl
            else:
                usd = dx * tgt
                pnl = dy - dx * tgt
                d = "DELIQ"
                tot["deliq_usd"] += usd
                tot["deliq_n"] += 1
                tot["deliq_pnl"] += pnl
            bid = bucket(int(tr["block"]))
            cur = per_block.get(str(bid))
            if cur:
                cur["usd"] += round(usd)
                cur["pnl"] += round(pnl)
            else:
                per_block[str(bid)] = {"usd": round(usd), "dir": d,
                                       "pnl": round(pnl)}
    except FileNotFoundError:
        pass
    return {"per_block": per_block,
            "totals": {k: (round(v) if isinstance(v, float) else v)
                       for k, v in tot.items()}}
ONCHAIN_FILE = HERE / "results" / "onchain_measured_bad_debt.json"
EVENTS_FILE  = V1SIM / "data" / "events" / "merged_23549899_23550007.json"
# The sim runs on ONE abstracted borrower, so the real Deposit/Withdraw/UserState
# events (which name real addresses that do not exist in this book) must not be
# replayed. This file keeps only BlockTick + SetRate.
BLOCKTICKS_FILE = V1SIM / "data" / "events" / "blockticks_23549899_23550007.json"
SPOT_FILE    = HERE / "external" / "chart2_prices.json"
_onchain_sl_cache = None


def onchain_sl():
    """Real soft-liq/de-liq volume per block from the 18 actual on-chain
    TokenExchange events. DELIQ legs (CRV in) valued at that block's real
    tricrypto spot. Static — cached after first read."""
    global _onchain_sl_cache
    if _onchain_sl_cache is not None:
        return _onchain_sl_cache
    spot = {r["block"]: r["spot"] for r in json.loads(SPOT_FILE.read_text())}
    per_block = {}
    tot = {"liq_usd": 0.0, "deliq_usd": 0.0, "liq_n": 0, "deliq_n": 0,
           "liq_pnl": 0.0, "deliq_pnl": 0.0}
    for e in json.loads(EVENTS_FILE.read_text()):
        if e.get("kind") != "TokenExchange":
            continue
        b = e["block"]
        sold   = int(e["sold"])   / 1e18
        bought = int(e["bought"]) / 1e18
        p = spot.get(b, 0)
        # Inventory-mark PnL: value the CRV leg at the block's real tricrypto spot.
        if int(e["i"]) == 0:
            usd = sold;         pnl = bought * p - sold;   d = "LIQ"
            tot["liq_usd"] += usd;   tot["liq_n"] += 1;   tot["liq_pnl"] += pnl
        else:
            usd = sold * p;     pnl = bought - sold * p;   d = "DELIQ"
            tot["deliq_usd"] += usd; tot["deliq_n"] += 1; tot["deliq_pnl"] += pnl
        cur = per_block.get(str(b))
        if cur:
            cur["usd"] += round(usd); cur["pnl"] += round(pnl)
        else:
            per_block[str(b)] = {"usd": round(usd), "dir": d, "pnl": round(pnl)}
    _onchain_sl_cache = {"per_block": per_block,
                         "totals": {k: (round(v) if isinstance(v, float) else v)
                                    for k, v in tot.items()}}
    return _onchain_sl_cache
INDEX_HTML   = HERE / "ui_index.html"
SCRATCH = HERE / "tmp"
SCRATCH.mkdir(parents=True, exist_ok=True)

# Single progress file: _run_lock serializes sims, so there is only ever one.
PROGRESS_FILE = SCRATCH / "progress.json"
# S.L./D.L. sweep heartbeat — same single-file reasoning.
SLDL_PROG = SCRATCH / "sldl_progress.json"
# S.L./D.L. sweeps run in the visitor's browser (wasm engines, /wasm/*).
# The whole server-side compute path below is kept intact — flip this to
# re-enable POST /sldl_run.
SLDL_SERVER_COMPUTE = False
_PK_CACHE: dict = {"at": 0.0, "data": None, "busy": False}  # /pegkeeper
_IMPL_CACHE: dict = {}   # /impl_index — implementations-tab search index


def _pk_refresh() -> None:
    """Fetch PegKeeper state into _PK_CACHE (2 prices-API calls + one
    multicall). Runs in a background thread after first load so /pegkeeper
    always answers from cache instantly; a failed refresh keeps the old
    entry."""
    import urllib.request as _rq

    def _get(u):
        req = _rq.Request(u, headers={"User-Agent": "bad-debt-sim"})
        with _rq.urlopen(req, timeout=20) as r:
            return json.loads(r.read())
    try:
        P = "https://prices.curve.finance/v1"
        CRVUSD = "0xf939e0a03fb07f59a73314e73794be0e57ac1b4e"
        j = _get(f"{P}/crvusd/pegkeepers/ethereum")
        px = _get(f"{P}/usd_price/ethereum/{CRVUSD}")["data"]
        keepers = j.get("keepers", [])
        rpc_error = None
        try:
            from fetch_markets import Rpc, _num
            res = Rpc("ethereum").mq(
                [(CRVUSD, "balanceOf(address)",
                  int(k["address"], 16)) for k in keepers])
            for k, r_ in zip(keepers, res):
                bal = _num(r_)
                k["unused_mint"] = (round(bal / 1e18)
                                    if bal is not None else None)
                k["ceiling"] = (round(bal / 1e18 + (k["total_debt"] or 0))
                                if bal is not None else None)
        except Exception as e:
            for k in keepers:
                k["unused_mint"] = k["ceiling"] = None
            rpc_error = str(e)[:200]
        _PK_CACHE["data"] = {
            "keepers": keepers,
            "crvusd_usd": px.get("usd_price"),
            "price_updated": px.get("last_updated"),
            "rpc_error": rpc_error,
            "fetched_at": int(time.time()),
        }
        _PK_CACHE["at"] = time.time()
    finally:
        _PK_CACHE["busy"] = False


def _pk_warm() -> None:
    try:
        _PK_CACHE["busy"] = True
        _pk_refresh()
    except Exception:
        pass
_YB_CACHE: dict = {}                          # /yb, keyed (days, points)
# per window: the answers of its past sample blocks, kept while the list of
# calls stays the same ("sig"); only blocks YB_FINAL_BLOCKS deep are kept
_YB_SAMPLES: dict = {}
YB_FINAL_BLOCKS = 64                          # two epochs: final
# what never changes: token (symbol, decimals); and the last market count,
# to size the next market-list multicall
_YB_STATIC: dict = {"n_mk": 12, "tokens": {}}
# MerklPIDDriver's settings, in the order _pid_preview takes them
YB_PID_PARAMS = ("feedforward_gain()", "kp()", "ki()", "kd()",
                 "max_integral()", "sink_cap()", "dead_band()",
                 "sink_per_offer()", "d_filter_time()")


def _yb_series(days: int, points: int) -> dict:
    """Yield Basis cryptopool imbalance history: crvUSD share of pool value,
    sampled at `points` blocks over the last `days`. Mirrors yield-basis/
    yb-research-scripts plot_yb_pools_imbalance.py: markets 3..5 on the YB
    factory, imbalance = b0 / (b0 + b1*10^(18-dec)*price_oracle/1e18)."""
    from fetch_markets import Rpc, _num, _addr, _string, sel, MULTICALL3
    from mq_strict import mq_strict
    FACTORY = "0x370a449FeBb9411c95bf897021377fe0B7D100c0"
    rpc = Rpc("ethereum")
    head = int(rpc.raw("eth_blockNumber", []), 16)
    # Every factory market, deduped by pool: markets 0-2 and 3-5 reuse the
    # same three 2025 BTC pools, 6 is the 2025 WETH pool, 7-10 are the
    # newer (May 2026) pools that now hold most of the TVL. The research
    # script's hard-coded 3..5 only saw the old set.
    # the market list, the stakers and the driver's pressure_lts: two
    # multicalls (a call past the end of a list reverts and comes back
    # None; a multicall the RPC dropped raises and the window we have stays)
    PID_DRIVER = "0x5b13273F3B584fE6864A2fde89e8F90B7e790D1c"
    ask_n = _YB_STATIC["n_mk"] + 4
    while True:
        first = mq_strict(
            rpc, [(FACTORY, "market_count()", None)]
            + [(FACTORY, "markets(uint256)", i) for i in range(ask_n)]
            + [(PID_DRIVER, "pressure_lts(uint256)", i) for i in range(16)])
        if first[0] is None:
            raise RuntimeError("the YB market list did not answer")
        n_mk = _num(first[0])
        if n_mk <= ask_n:
            break
        ask_n = n_mk + 4
    _YB_STATIC["n_mk"] = n_mk
    mk = []
    for i in range(n_mk):
        r = first[1 + i]
        if not r:
            raise RuntimeError(f"markets({i}) did not answer")
        mk.append(["0x" + r[2:][k * 64:(k + 1) * 64][24:] for k in range(4)])
    # token symbol and decimals never change: asked once per token
    tok, miss = _YB_STATIC["tokens"], {}
    new = sorted({w[0] for w in mk if int(w[1], 16) and w[0] not in tok})
    with_lt = [w[3] for w in mk if int(w[1], 16) and int(w[3], 16)]
    second = mq_strict(
        rpc, [c for a in new for c in ((a, "symbol()", None),
                                       (a, "decimals()", None))]
        + [(lt, "staker()", None) for lt in with_lt])
    for k, a in enumerate(new):
        sy, de = _string(second[2 * k]), _num(second[2 * k + 1])
        if sy and de:
            tok[a] = (sy, de)
        else:                       # as before for a token that will not say
            miss[a] = (sy or a[:8], de or 18)
    stakers = dict(zip(with_lt, second[2 * len(new):]))
    pools, seen = [], set()
    # LTs (leverage tokens) are per MARKET, not per pool: markets 1 and 4
    # share the cbBTC pool but have different LTs. Profits (pricePerShare,
    # as in yb-research-scripts/plot_yb_pools_pps.py) are tracked per LT.
    lts = []
    sym_cache: dict = {}
    for i in range(n_mk):
        asset, pool, amm, lt = mk[i]
        if int(pool, 16) == 0:
            continue
        if asset not in sym_cache:
            sym_cache[asset] = tok.get(asset) or miss[asset]
        sym, dec = sym_cache[asset]
        if int(lt, 16):
            st_ = stakers.get(lt)
            staker = "0x" + st_[-40:] if st_ else None
            lts.append({"symbol": sym, "lt": lt, "amm": amm, "pool": pool,
                        "staker": staker, "market_index": i})
        if pool in seen:
            continue
        seen.add(pool)
        pools.append({"symbol": sym, "asset": asset, "pool": pool,
                      "decimals": dec, "market_index": i})
    # label: newest pool per asset keeps the bare symbol, earlier ones get
    # "(old pool)" — the chart draws those dashed
    latest = {}
    for p in pools:
        latest[p["symbol"]] = p["market_index"]
    for p in pools:
        p["old"] = p["market_index"] != latest[p["symbol"]]
        p["label"] = p["symbol"] + (" (old pool)" if p["old"] else "")
    # LT rank per asset: 0 = newest market (solid line), 1, 2 = older
    # (dashed / dotted); label carries the market index
    for sym_ in {l["symbol"] for l in lts}:
        grp = sorted([l for l in lts if l["symbol"] == sym_],
                     key=lambda l: -l["market_index"])
        for rank, l in enumerate(grp):
            l["rank"] = rank
            l["old"] = rank > 0
            l["label"] = f"{sym_} LT #{l['market_index']}"
    # MerklPIDDriver: YB's crvUSD incentive on the pyUSD/crvUSD sink pool,
    # funded by a share of YB admin fees. Its crvUSD reserve, and the net
    # pressure it adds up over its pressure_lts (YBNetPressure, per market:
    # AMM debt - crvUSD in the LP; > 0 = crvUSD to be bought back)
    NET_PRESSURE = "0x7FBA07C40Ad1985f023e144E5732784aD6051591"
    plts = []
    for v in first[1 + ask_n:]:
        if not v or len(v) < 66 or int(v, 16) == 0:
            break
        plts.append("0x" + v[-40:])
    lt_label = {l["lt"].lower(): l["label"] for l in lts}
    plabels = [lt_label.get(a.lower(), a[:10]) for a in plts]
    # Samples sit on a fixed block grid (multiples of the window's step)
    # plus the head. A past block's answers never change, so a refresh reads
    # only the head and the grid blocks it has not read yet (_YB_SAMPLES);
    # a window that slid with the head re-read all its blocks every time.
    # The grid starts at or before the window's start, never after it.
    step = days * 7200 / (points - 1)
    blocks = sorted({int(m * step) for m in
                     range(max(0, int((head - days * 7200) // step)),
                           int(head // step) + 1)} | {head})
    # crvUSD/USD aggregator (AggregateStablePrice) so the USD view of the
    # balances chart is real USD, not crvUSD-equivalent
    CRVUSD_AGG = "0x18672b1b0c623a30089A280Ed9256379fb0E4E62"
    calls = [(MULTICALL3, "getCurrentBlockTimestamp()", None),
             (CRVUSD_AGG, "price()", None)]
    # per pool: 2 balances, oracle, and the donation reserve (LP shares
    # parked in the pool, released to LPs over donation_duration = 7 d)
    NPER = 7
    for p in pools:
        calls += [(p["pool"], "balances(uint256)", 0),
                  (p["pool"], "balances(uint256)", 1),
                  (p["pool"], "price_oracle()", None),
                  (p["pool"], "donation_shares()", None),
                  (p["pool"], "totalSupply()", None),
                  # LP profit of the pool itself: virtual_price (1.0 at
                  # launch) and xcp_profit (the pool's accumulated profit
                  # counter, of which LPs get half)
                  (p["pool"], "virtual_price()", None),
                  (p["pool"], "xcp_profit()", None)]
    LT0 = len(calls)
    for l in lts:
        calls += [(l["lt"], "pricePerShare()", None),
                  (l["staker"] or l["lt"], "previewRedeem(uint256)", 10 ** 18)]
    # deposit cap per market: LT.deposit() reverts "Debt too high" once the
    # AMM's value passes half of max_debt() (crvUSD lent out + crvUSD idle)
    CAP0 = len(calls)
    for l in lts:
        calls += [(l["amm"], "max_debt()", None),
                  (l["amm"], "value_oracle()", None)]
    PID0 = len(calls)
    calls += [(PID_DRIVER, "reserve()", None)]
    calls += [(NET_PRESSURE, "net_pressure_and_tvl(address)", int(a, 16))
              for a in plts]
    # the driver's Merkl reward wrapper: a claim burns the wrapper it pays
    SUP0 = len(calls)
    calls += [(YB_PID_WRAPPER, "totalSupply()", None)]
    # PID reward rate: the controller's live inputs (raw_signals: pressure,
    # half_tvl, market rate) and the sink pool's two coin balances
    RATE0 = len(calls)
    calls += [(PID_DRIVER, "raw_signals()", None),
              (YB_CRVUSD, "balanceOf(address)", int(YB_SINK_POOL, 16)),
              (YB_PYUSD, "balanceOf(address)", int(YB_SINK_POOL, 16))]
    # the controller's settings at the block: with raw_signals they are all
    # preview_target_apr reads, so _yb_pid_rate can run its steps here
    PAR0 = len(calls)
    calls += [(PID_DRIVER, f, None) for f in YB_PID_PARAMS]

    # one multicall per sampled block; 8 in flight (own Rpc per thread —
    # Rpc reorders its endpoint list on failure) cuts a cold 120-point
    # window from ~2 min to ~15 s on the public RPCs
    def sample(b):
        # strict: a sample with a chunk the RPC dropped fails as a whole
        # (plain mq would return it with holes) and is never kept
        try:
            return b, mq_strict(Rpc("ethereum"), calls, block=hex(b))
        except Exception:
            return b, None
    sig = hashlib.sha1(repr(calls).encode()).hexdigest()
    mem = _YB_SAMPLES.get((days, points)) or {}
    known = mem.get("rows", {}) if mem.get("sig") == sig else {}
    results = {b: known[b] for b in blocks if b in known}
    todo = [b for b in blocks if b not in results]
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=8) as ex:
        results.update(ex.map(sample, todo))
    # a throttled burst leaves holes; one sequential retry pass fills most
    for b in [b for b in todo if not results.get(b)]:
        results[b] = sample(b)[1]
    n_ok = sum(1 for b in blocks if results.get(b))
    if n_ok < points // 2:
        # don't let a bad RPC spell overwrite a good cached window
        raise RuntimeError(f"RPC sampled only {n_ok}/{points} blocks")
    _YB_SAMPLES[(days, points)] = {"sig": sig, "rows": {
        b: results[b] for b in blocks
        if results.get(b) and head - b >= YB_FINAL_BLOCKS}}

    series = {p["label"]: [] for p in pools}
    asset_bal = {p["label"]: [] for p in pools}   # asset leg, whole units
    asset_usd = {p["label"]: [] for p in pools}   # asset leg, USD
    tvl_usd = {p["label"]: [] for p in pools}     # whole pool, USD
    don_usd = {p["label"]: [] for p in pools}     # donation reserve, USD
    don_pct = {p["label"]: [] for p in pools}     # ... as % of the pool
    vp = {p["label"]: [] for p in pools}          # pool virtual_price
    xcp = {p["label"]: [] for p in pools}         # pool xcp_profit
    pps = {l["label"]: [] for l in lts}           # LT pricePerShare
    staked = {l["label"]: [] for l in lts}        # staker value of 1 LT
    # per POOL, like the other pool charts: the markets on one pool summed
    cap_used = {p["label"]: [] for p in pools}    # value / cap, %
    cap_dep = {p["label"]: [] for p in pools}     # value, crvUSD
    cap_max = {p["label"]: [] for p in pools}     # cap = max_debt / 2
    pid_crv, pid_usd = [], []                     # driver reserve
    pid_pts = []          # (block, ts, crvUSD/USD, reserve, wrapper supply)
    rate_pts = []         # (block, ts, raw_signals, crvUSD bal, pyUSD bal)
    net_p = {lb: [] for lb in plabels}            # net pressure, crvUSD
    tvl = {p["label"]: None for p in pools}   # crvUSD-eq at the last sample
    times = []
    for b in blocks:
        res = results.get(b)
        if not res:
            continue
        ts = _num(res[0])
        if ts is None:
            continue
        times.append(ts)
        agg = _num(res[1])
        usd_per_crvusd = agg / 1e18 if agg else 1.0
        for j, p in enumerate(pools):
            b0, b1, po, ds, sup, vpr, xcpp = (_num(res[2 + NPER * j + k])
                                              for k in range(NPER))
            if None in (b0, b1, po):
                for d_ in (series, asset_bal, asset_usd, tvl_usd,
                           don_usd, don_pct, vp, xcp):
                    d_[p["label"]].append(None)   # pool not deployed yet
                continue
            vp[p["label"]].append(round(vpr / 1e18, 6) if vpr else None)
            xcp[p["label"]].append(round(xcpp / 1e18, 6) if xcpp else None)
            val = b0 + b1 * 10 ** (18 - p["decimals"]) * po // 10 ** 18
            series[p["label"]].append(
                round(b0 / val * 100, 3) if val > 0 else None)
            asset_bal[p["label"]].append(round(b1 / 10 ** p["decimals"], 4))
            asset_usd[p["label"]].append(
                round(b1 / 10 ** p["decimals"] * po / 1e18 * usd_per_crvusd))
            pool_usd = val / 1e18 * usd_per_crvusd
            tvl_usd[p["label"]].append(round(pool_usd))
            if ds is not None and sup:
                don_usd[p["label"]].append(round(ds / sup * pool_usd))
                don_pct[p["label"]].append(round(ds / sup * 100, 4))
            else:
                don_usd[p["label"]].append(None)
                don_pct[p["label"]].append(None)
            if val > 0:
                tvl[p["label"]] = round(val / 1e18)
        dep_p: dict = {}
        cap_p: dict = {}
        for j, l in enumerate(lts):
            v_pps = _num(res[LT0 + 2 * j])
            v_red = _num(res[LT0 + 2 * j + 1])
            pps[l["label"]].append(round(v_pps / 1e18, 6) if v_pps else None)
            staked[l["label"]].append(
                round(v_red / 1e18 * v_pps / 1e18, 6)
                if (v_pps and v_red and l["staker"]) else None)
            md = _num(res[CAP0 + 2 * j])
            vo = res[CAP0 + 2 * j + 1]      # OraclizedValue(p_o, value)
            val = int(vo[66:130], 16) if vo and len(vo) >= 130 else None
            if md and val is not None:
                dep_p[l["pool"]] = dep_p.get(l["pool"], 0) + val / 1e18
                cap_p[l["pool"]] = cap_p.get(l["pool"], 0) + md / 2e18
        for p in pools:
            c = cap_p.get(p["pool"])
            cap_used[p["label"]].append(
                round(dep_p[p["pool"]] / c * 100, 2) if c else None)
            cap_dep[p["label"]].append(round(dep_p[p["pool"]]) if c else None)
            cap_max[p["label"]].append(round(c) if c else None)
        rv = _num(res[PID0])                     # None before deployment
        pid_crv.append(round(rv / 1e18) if rv is not None else None)
        pid_usd.append(round(rv / 1e18 * usd_per_crvusd)
                       if rv is not None else None)
        pid_pts.append((b, ts, usd_per_crvusd, rv, _num(res[SUP0])))
        rate_pts.append((b, ts, res[RATE0], _num(res[RATE0 + 1]),
                         _num(res[RATE0 + 2]),
                         [_num(x) for x in res[PAR0:PAR0 + len(YB_PID_PARAMS)]]))
        for k, lb in enumerate(plabels):
            x = res[PID0 + 1 + k]                # (int256 net, uint256 half_tvl)
            if x and len(x) >= 130:
                n = int(x[2:66], 16)
                net_p[lb].append(round((n - 2 ** 256 if n >= 2 ** 255 else n)
                                       / 1e18))
            else:
                net_p[lb].append(None)
    return {"days": days, "points": len(times), "t": times,
            "series": series,
            "asset_bal": asset_bal, "asset_usd": asset_usd,
            "tvl_usd": tvl_usd,
            "donation_usd": don_usd, "donation_pct": don_pct,
            "vp": vp, "xcp_profit": xcp,
            "pps": pps, "staked": staked,
            "cap_used": cap_used, "cap_dep": cap_dep, "cap_max": cap_max,
            "pid_crvusd": pid_crv, "pid_usd": pid_usd, "net_pressure": net_p,
            "pid_rate": _yb_pid_rate(rate_pts),
            "pid": _yb_pid_series(rpc, pid_pts, [
                (MULTICALL3, "getCurrentBlockTimestamp()", None),
                (CRVUSD_AGG, "price()", None),
                (PID_DRIVER, "reserve()", None),
                (YB_PID_WRAPPER, "totalSupply()", None)]),
            "lts": [{"symbol": l["symbol"], "label": l["label"],
                     "lt": l["lt"], "staker": l["staker"],
                     "market_index": l["market_index"], "rank": l["rank"],
                     "old": l["old"]} for l in lts],
            "pools": [{"symbol": p["symbol"], "label": p["label"],
                       "pool": p["pool"], "market_index": p["market_index"],
                       "markets": [l["market_index"] for l in lts
                                   if l["pool"] == p["pool"]],
                       "old": p["old"], "tvl_crvusd": tvl[p["label"]]}
                      for p in pools],
            "head_block": head, "generated_at": int(time.time())}

YB_TTL_S = 900                 # yb_ window freshness
_YB_LOCKS: dict = {}           # per-window single-flight refresh
_YB_LOCKS_GUARD = threading.Lock()


def _yb_refresh(key: tuple) -> None:
    """Re-sample one yb_ window into _YB_CACHE. Single-flight: a second
    caller for the same window returns as soon as the first finishes (and
    finds the fresh entry). A failed sample keeps the old entry."""
    with _YB_LOCKS_GUARD:
        lock = _YB_LOCKS.setdefault(key, threading.Lock())
    if not lock.acquire(blocking=False):
        lock.acquire()          # wait for the in-flight refresh, then reuse
        lock.release()
        if key in _YB_CACHE:
            return
        raise RuntimeError("yb_ refresh failed")
    try:
        c = _YB_CACHE.get(key)
        if c and time.time() - c["at"] < YB_TTL_S:
            return
        _YB_CACHE[key] = {"at": time.time(), "data": _yb_series(*key)}
    finally:
        lock.release()


def _yb_keepwarm() -> None:
    """Keep every window the user has opened fresh so the tab never has to
    wait on a cold RPC sampling pass: re-sample each cached window just
    before its TTL runs out. Network-bound, ~20 s per window."""
    while True:
        time.sleep(60)
        for key, c in list(_YB_CACHE.items()):
            if time.time() - c["at"] > YB_TTL_S - 120:
                try:
                    _yb_refresh(key)
                except Exception as e:
                    print(f"[ui] yb_ keep-warm {key} failed: {str(e)[:120]}")


# ---- yb_ sink pool: pyUSD/crvUSD TVL vs what Yield Basis pays it ---------
# One row per day over the last YB_SINK_DAYS. TVL from the pool history
# cache (prices API). Yield Basis pays the pool in two ways:
#   YB tokens on the pool's Curve gauge: reward_data(YB) read at the start
#     of each day (paid Oct 2025 - 16 Apr 2026, none since), priced with
#     the daily YB close
#   crvUSD through MerklPIDDriver's Merkl campaign (since 24 Jul 2026):
#     what Merkl's payout lists added each UTC day, from the same history
#     as the MerklPIDDriver chart (_yb_pid_history: the list's total at
#     each midnight, summed from every wallet's earned timeline), priced
#     with the daily crvUSD close. Merkl's dailyRewardsRecords are NOT
#     used: they are a once-a-day reading of the reward rate, not what was
#     paid (they summed to 74k when 45k had been paid). Days the history
#     does not reach are unknown (null), not 0.
# A day's start state never changes, so the gauge samples are kept in
# data/yb_sink.json and only new days are read.
YB_SINK_POOL = "0x625E92624Bc2D88619ACCc1788365A69767f6200"
YB_SINK_GAUGE = "0xf69fb60b79e463384b40dbfdfb633ab5a863c9a2"
YB_TOKEN = "0x01791F726B4103694969820be083196cC7c045fF"
YB_PID_DRIVER = "0x5b13273F3B584fE6864A2fde89e8F90B7e790D1c"
# What MerklPIDDriver's balance still owes. It pays through a pull-on-claim
# wrapper (ybwcrvUSD): create_campaign mints the campaign's whole cap (1B)
# to Merkl, and crvUSD leaves the driver only when an LP claims, burning the
# wrapper paid out. So the balance still holds every reward earned but not
# claimed:
#   left if everyone claims = reserve - (in payout list - claimed)
#                           = reserve - wrapper supply + minted - in list
# "in list" = the rewards in Merkl's latest payout list (merkle root, about
# every 8 h); rewards earned since are not claimable yet and not counted.
# reserve and supply are read on-chain at each point, so a claim moves both
# and leaves the line where it was. "in list" comes from Merkl's API:
#   now: summed over the wallets, snapshotted at every yb_ refresh
#   the past: each wallet's daily earned timeline (30 days back), summed
#     into the list's total at every UTC midnight; it holds between the
#     last list of a day and the first of the next (~16:25 to ~00:25 UTC),
#     which the list timestamps from /v4/roots tell
# kept in data/yb_pid_owed.json (past days never change, so they add up
# beyond the API's 30 days).
YB_PID_WRAPPER = "0x5D29949F8e64fA2f9cB2B1Fa190244b9413bc3Ea"
# the wrapper's feeRecipient(): Merkl's share of every payout list (~1.6 %
# of what the list adds) sits in the list under this address, which has no
# earned timeline; the history spreads its total over the days in
# proportion to everyone else's (exact in total, ~0.1 % per day)
YB_PID_FEE_TO = "0xeaC6A75e19beb1283352d24c0311de865a867dab"
YB_PID_CUM_V = 2       # history format: bump to rebuild it on deploy
YB_PID_OWED_FILE = HERE / "data" / "yb_pid_owed.json"
_YB_PID_LOCK = threading.Lock()          # the state file
_YB_PID_HIST_RUN = threading.Lock()      # one timeline pull at a time
_YB_PID_DAYCACHE: dict = {}              # 23:00 UTC sample -> on-chain row
YB_SINK_DAYS = 90                   # the yb_ tab's longest window
YB_SINK_FILE = HERE / "data" / "yb_sink.json"
YB_SINK_TTL = 900
_YB_SINK: dict = {"at": 0.0, "data": None, "merkl": None}
_YB_SINK_LOCK = threading.Lock()


def _yb_sink_gauge(days: list) -> tuple:
    """reward_data(YB) of the sink pool's gauge at the start of each day,
    {day: [ts, period_finish, rate, last_update]}, plus the same at the
    head. Blocks for a day are interpolated between anchor blocks ~20 days
    apart (missed slots drift a fixed 12 s/block guess by days)."""
    from fetch_markets import Rpc, _num, MULTICALL3
    from concurrent.futures import ThreadPoolExecutor
    store = {}
    try:
        store = {int(k): v for k, v in
                 json.loads(YB_SINK_FILE.read_text()).get("gauge", {}).items()
                 if int(k) >= days[0]}
    except (OSError, ValueError):
        pass
    rpc = Rpc("ethereum")
    hb = rpc.raw("eth_getBlockByNumber", ["latest", False])
    head, head_ts = int(hb["number"], 16), int(hb["timestamp"], 16)
    calls = [(MULTICALL3, "getCurrentBlockTimestamp()", None),
             (YB_SINK_GAUGE, "reward_data(address)", int(YB_TOKEN, 16))]

    def dec(res):
        ts = _num(res[0])
        if ts is None:
            return None
        x = res[1]
        # v6.1 layout: (?, distributor, period_finish, rate, last_update,
        # integral); all zero before YB was added as a reward
        w = ([int(x[2 + 64 * k:66 + 64 * k], 16) for k in range(5)]
             if x and len(x) >= 2 + 64 * 5 else [0] * 5)
        return [ts, w[2], w[3], w[4]]
    head_s = dec(rpc.mq(calls))
    need = [d for d in days if d not in store and d <= head_ts]
    if need:
        anchors = [(head, head_ts)]
        while anchors[-1][1] > need[0] and anchors[-1][0] > 1:
            b = max(1, anchors[-1][0] - 20 * 7200)
            bt = rpc.raw("eth_getBlockByNumber", [hex(b), False])
            anchors.append((b, int(bt["timestamp"], 16)))
        anchors.reverse()

        def block_at(t):
            for (b0, t0), (b1, t1) in zip(anchors, anchors[1:]):
                if t0 <= t <= t1:
                    return b0 - (-(t - t0) * (b1 - b0) // (t1 - t0))
            return head

        def one(d):
            try:
                return d, dec(Rpc("ethereum").mq(calls,
                                                 block=hex(block_at(d))))
            except Exception:
                return d, None
        with ThreadPoolExecutor(max_workers=8) as ex:
            got = dict(ex.map(one, need))
        for d in [d for d in need if not got.get(d)]:
            got[d] = one(d)[1]          # one sequential retry pass
        new = {d: v for d, v in got.items() if v}
        if new:
            store.update(new)
            YB_SINK_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = YB_SINK_FILE.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({"gauge": {str(k): v for k, v in
                                                 sorted(store.items())}}))
            os.replace(tmp, YB_SINK_FILE)
    return store, head_s


def _yb_emitted(d: int, s, n):
    """YB the gauge streamed over [d, d + 1 day) from the samples at the
    day's start (s) and the next day's start (n; the head for today): the
    start rate up to the last reward update inside the day, the rate after
    it for the rest (a new deposit restarts the stream mid-day)."""
    if not s:
        return None
    end = d + 86400
    _, pf_s, r_s, _ = s
    lu, pf_n, r_n = d, pf_s, r_s
    if n and d < n[3] <= n[0]:
        lu = min(n[3], end)
        pf_n, r_n = n[1], n[2]

    def ov(a, b, pf):
        return max(0, min(b, pf) - a)
    return (r_s * ov(d, lu, pf_s) + r_n * ov(lu, end, pf_n)) / 1e18


YB_CRVUSD = "0xf939e0a03fb07f59a73314e73794be0e57ac1b4e"
YB_PYUSD = "0x6c3ea9036406852006290770BEdFcAbA0e23A0e8"
YB_PID_OPP = "15756149298305157490"      # Merkl opportunity: the sink pool's LPs
_YB_MERKL_NOW = {"at": 0.0, "v": None}


def _yb_merkl_now():
    """Merkl's live APR (fraction) and TVL ($) of the sink pool's campaign,
    cached 10 min; the last good reading when Merkl does not answer."""
    c = _YB_MERKL_NOW
    if c["v"] and time.time() - c["at"] < 600:
        return c["v"]
    try:
        o = _merkl_get(f"/v4/opportunities/{YB_PID_OPP}")
        if o.get("apr") is not None and o.get("tvl"):
            c["v"] = {"apr": float(o["apr"]) / 100, "tvl": float(o["tvl"])}
            c["at"] = time.time()
    except Exception as e:
        print(f"[ui] merkl now: {str(e)[:100]}", flush=True)
    return c["v"]


def _tdiv(a: int, b: int) -> int:
    """Integer division truncating toward zero, as Vyper's int256 //."""
    return -((-a) // b) if a < 0 else a // b


def _pid_preview(par, pr, ht, mr, tv, integ):
    """MerklPIDDriver.preview_target_apr(tv, integ, pr, 0, 0) -> target_apr,
    run here in the contract's own integer steps. pr, ht, mr: the block's
    raw_signals (pressure, half_tvl, market rate); par: its settings
    (YB_PID_PARAMS). With the previous pressure = pr and dt = 0 the
    derivative term is 0. None where the contract reverts."""
    if None in par or not ht:
        return None
    s = lambda v: v - (1 << 256) if v >> 255 else v          # int256
    ff, kp, ki, _kd, maxi, cap = (s(v) for v in par[:6])
    dead, spo, dft = par[6:]
    P = 10 ** 18
    if not spo or dft * P // 31536000 == 0:   # it divides by these
        return None
    error = pr - tv * P // ht
    integral = max(0, min(integ, maxi))
    target = min(_tdiv(ff * pr, P) + _tdiv(kp * error, P)
                 + _tdiv(ki * integral, P), cap)
    return (max(dead + _tdiv(target * P, spo), P) - P) * mr // P


def _yb_pid_rate(pts: list) -> dict:
    """The reward rate the PID controller offers, $ a day, at the yb_
    samples. The driver is stateless: Merkl keeps the controller's integral
    and passes it back each step, so it is rebuilt here.
    (1) The integral now: the value at which the driver's
        preview_target_apr returns Merkl's live APR.
    (2) The window's integral path, run FORWARD like Merkl's own loop
        (integral += error x dt, kept in [0, max_integral]) from the start
        value that lands on (1). A backward walk would wrongly lift the
        integral off its floor at 0 through stretches of negative error.
    (3) Each sample: preview_target_apr at that block with its integral,
        x the sink TVL (the pool's crvUSD + pyUSD, scaled to Merkl's TVL),
        / 365. The derivative term is left at 0 (kd is small).
    preview_target_apr is run here (_pid_preview) from each block's sampled
    raw_signals and settings, not asked of the node once per sample and
    search step; three samples per call are still asked and compared, and
    one difference sends the whole call back to the node.
    pts: (block, ts, raw_signals hex, crvUSD balance, pyUSD balance,
    settings)."""
    from fetch_markets import Rpc, sel
    from concurrent.futures import ThreadPoolExecutor
    n = len(pts)
    out = {"t": [p[1] for p in pts], "usd": [None] * n, "apr": [None] * n}
    rows = []
    for k, (b, ts, rs, cb, pb, par) in enumerate(pts):
        if not rs or len(rs) < 2 + 64 * 3 or cb is None or pb is None:
            continue
        pr, ht = int(rs[2:66], 16), int(rs[66:130], 16)
        if ht:
            rows.append((k, b, ts, pr, ht, cb + pb * 10 ** 12,
                         int(rs[130:194], 16), par))
    m = _yb_merkl_now()
    if len(rows) < 2 or not m:
        return out
    maxi = rows[-1][7][4]              # max_integral at the head sample
    if maxi is None:
        maxi = Rpc("ethereum").num(YB_PID_DRIVER, "max_integral()") or 0
    scale = m["tvl"] * 1e18 / rows[-1][5]
    tvs = [int(r[5] * scale) for r in rows]
    S = sel("preview_target_apr(uint256,int256,uint256,int256,uint256)")
    w = lambda v: format(v % (1 << 256), "064x")

    def ask(b, tv, integ, pr):
        for k in range(3):
            try:
                r = Rpc("ethereum").raw("eth_call", [
                    {"to": YB_PID_DRIVER,
                     "data": S + w(tv) + w(integ) + w(pr) + w(0) + w(0)},
                    hex(b)])
                return int(r[2:66], 16) if r and len(r) >= 66 else None
            except Exception:
                time.sleep(1 + k)
        return None

    def here(j, integ):
        r = rows[j]
        return _pid_preview(r[7], r[3], r[4], r[6], tvs[j], integ)
    # the head sample and two others, asked of the node at an integral of
    # their own: all three must equal the steps run here
    pick = sorted({len(rows) - 1, rows[-1][1] % len(rows),
                   rows[-1][1] // 7 % len(rows)})
    local = all(ask(rows[j][1], tvs[j], maxi * (i + 1) // 4, rows[j][3])
                == here(j, maxi * (i + 1) // 4) is not None
                for i, j in enumerate(pick))
    if not local:
        print("[ui] yb_ pid rate: the steps run here differ from the "
              "driver's, asking the node instead", flush=True)
    preview = (lambda j, integ: here(j, integ)) if local else \
        (lambda j, integ: ask(rows[j][1], tvs[j], integ, rows[j][3]))
    # (1) the integral now
    goal = int(m["apr"] * 1e18)
    lo, hi = 0, maxi
    while hi - lo > 1:
        mid = (lo + hi) // 2
        v = preview(len(rows) - 1, mid)
        if v is None:
            return out
        lo, hi = (mid, hi) if v < goal else (lo, mid)
    i_now = hi

    # (2) the forward path that ends on it
    def forward(i0):
        path, integ = [i0], i0
        for j in range(1, len(rows)):
            err = rows[j][3] - tvs[j] * 10 ** 18 // rows[j][4]
            dt = (rows[j][2] - rows[j - 1][2]) * 10 ** 18 // 31536000
            integ = max(0, min(maxi, integ + _tdiv(err * dt, 10 ** 18)))
            path.append(integ)
        return path
    lo, hi = 0, maxi
    while hi - lo > 1:
        mid = (lo + hi) // 2
        lo, hi = (mid, hi) if forward(mid)[-1] < i_now else (lo, mid)
    path = forward(hi)
    path[-1] = i_now

    # (3) the offered APR and $ a day at every sample
    def one(j):
        return j, preview(j, path[j])
    with ThreadPoolExecutor(max_workers=1 if local else 8) as ex:
        for j, a in ex.map(one, range(len(rows))):
            if a is not None:
                out["apr"][rows[j][0]] = round(a / 1e16, 3)
                out["usd"][rows[j][0]] = round(a * tvs[j] / 1e36 / 365)
    return out


def _merkl_get(path: str):
    import urllib.request as _u
    err = None
    for k in range(3):
        try:
            req = _u.Request("https://api.merkl.xyz" + path,
                             headers={"User-Agent": "curve-sim"})
            with _u.urlopen(req, timeout=30) as r:
                return json.loads(r.read())
        except Exception as e:
            err = e
            time.sleep(1 + k)
    raise err


def _pid_rows() -> list:
    """Every wallet's ybwcrvUSD rewards: amount (in the payout list),
    claimed, pending."""
    rows, page = [], 0
    while True:
        b = _merkl_get(f"/v4/rewards/token/?chainId=1&address="
                       f"{YB_PID_WRAPPER}&items=1000&page={page}") or []
        rows += b
        if len(b) < 1000:
            return rows
        page += 1


def _pid_load() -> dict:
    try:
        st = json.loads(YB_PID_OWED_FILE.read_text())
    except Exception:
        st = {}
    for k, v in (("snaps", []), ("cum", {}), ("roots", []),
                 ("campaigns", [])):
        st.setdefault(k, v)
    return st


def _pid_save(st: dict) -> None:
    tmp = YB_PID_OWED_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st))
    tmp.replace(YB_PID_OWED_FILE)


def _yb_pid_state() -> dict:
    """The state file, with a fresh snapshot of the payout list total, the
    driver's campaigns (minted cap) and any new list timestamps when the
    last snapshot is over a minute old. A failed read keeps the old state."""
    with _YB_PID_LOCK:
        st = _pid_load()
        now = int(time.time())
        if st["snaps"] and now - st["snaps"][-1][0] < 60:
            return st
        try:
            w = YB_PID_WRAPPER.lower()
            cs = []
            for c in _merkl_get(f"/v4/campaigns?chainId=1&creatorAddress="
                                f"{YB_PID_DRIVER}&excludeSubCampaigns=true"
                                f"&items=100") or []:
                if c.get("parentCampaignId") or ((c.get("rewardToken") or {})
                                                 .get("address") or "").lower() != w:
                    continue
                at = int(c["startTimestamp"])
                try:        # minted in the creation tx: the earlier of the two
                    at = min(at, int(datetime.fromisoformat(
                        c["createdAt"].replace("Z", "+00:00")).timestamp()))
                except Exception:
                    pass
                cs.append([at, int(c["amount"]) / 1e18])
            in_list = sum(int(x["amount"]) for x in _pid_rows()) / 1e18
            frm = st["roots"][-1] + 1 if st["roots"] else now - 91 * 86400
            new, page = [], 0
            while True:
                b = _merkl_get(f"/v4/roots/?chainId=1&fromTimestamp={frm}"
                               f"&toTimestamp={now}&items=100&page={page}") or []
                new += [int(r["timestamp"]) for r in b]
                if len(b) < 100:
                    break
                page += 1
            if cs:
                st["campaigns"] = sorted(cs)
                st["snaps"] = [x for x in st["snaps"]
                               if x[0] > now - 100 * 86400] + [[now, in_list]]
                st["roots"] = sorted(set(st["roots"]) | set(new))
                st.setdefault("roots_from", frm)
                st["roots_until"] = now
                _pid_save(st)
        except Exception as e:
            print(f"[ui] yb_ pid state: {str(e)[:120]}")
        return st


def _yb_pid_history(wait: bool = False) -> None:
    """The payout list's total at each UTC midnight of the last 30 days:
    every wallet's daily earned timeline (what each list added, by day),
    with Merkl's share (YB_PID_FEE_TO) on top in proportion, taken off the
    list's total now. A pull that a new list interrupts (the total moved
    meanwhile) is retried once."""
    if not _YB_PID_HIST_RUN.acquire(blocking=False):
        if wait:                  # a pull is running: let it finish
            _YB_PID_HIST_RUN.acquire()
            _YB_PID_HIST_RUN.release()
        return
    try:
        from concurrent.futures import ThreadPoolExecutor
        tok = ("1:" + YB_PID_WRAPPER).lower()

        def tl(a):
            d = _merkl_get(f"/v4/users/{a}/rewards/earned/timeline"
                           f"?chainIds=1&range=30d")
            starts, out = set(), {}
            for b in d.get("buckets") or []:
                starts.add(int(b["start"]))
                for x in b.get("breakdown") or []:
                    if (x.get("tokenId") or "").lower() == tok:
                        out[int(b["start"])] = (out.get(int(b["start"]), 0)
                                                + int(x["amount"]))
            return starts, out
        for _ in range(2):
            rows = [x for x in _pid_rows() if int(x["amount"]) > 0]
            tot = sum(int(x["amount"]) for x in rows)
            fee = sum(int(x["amount"]) for x in rows
                      if x["recipient"].lower() == YB_PID_FEE_TO.lower())
            with ThreadPoolExecutor(max_workers=4) as ex:
                outs = list(ex.map(tl, [x["recipient"] for x in rows
                                        if x["recipient"].lower()
                                        != YB_PID_FEE_TO.lower()]))
            if sum(int(x["amount"]) for x in _pid_rows()) != tot:
                continue
            starts, day = set(), {}
            for st_, out in outs:
                starts |= st_
                for k, v in out.items():
                    day[k] = day.get(k, 0) + v
            # each day's additions grossed up by Merkl's share
            gross = tot / (tot - fee) if tot > fee else 1.0
            cum, later = {}, 0
            for b in sorted(starts, reverse=True):
                later += day.get(b, 0)
                cum[str(b)] = (tot - later * gross) / 1e18
            with _YB_PID_LOCK:
                st = _pid_load()
                for k, v in cum.items():
                    old = st["cum"].get(k)
                    if old is not None and abs(old - v) > 50 \
                            and st.get("cum_v") == YB_PID_CUM_V:
                        print(f"[ui] yb_ pid history: {k} moved "
                              f"{old:.2f} -> {v:.2f}")
                if st.get("cum_v") != YB_PID_CUM_V:
                    st["cum"] = {}
                st["cum"].update(cum)
                st["cum_v"] = YB_PID_CUM_V
                st["tl_at"] = int(time.time())
                _pid_save(st)
            return
        print("[ui] yb_ pid history: payout list moved twice, try later")
    except Exception as e:
        print(f"[ui] yb_ pid history: {str(e)[:120]}")
    finally:
        _YB_PID_HIST_RUN.release()


def _pid_in_list_at(st: dict, ts: int):
    """Rewards in Merkl's payout list at time ts, or None where not known:
    a snapshot within 30 min with no new list in between, else a UTC
    midnight with no new list between it and ts."""
    import bisect
    roots = st["roots"]
    if not roots or not (st.get("roots_from", 0) <= ts
                         <= st.get("roots_until", 0)):
        return None

    def lists_between(a, b):
        a, b = min(a, b), max(a, b)
        return bisect.bisect_right(roots, b) - bisect.bisect_right(roots, a)
    snaps = st["snaps"]
    j = bisect.bisect_right([x[0] for x in snaps], ts)
    for s_t, v in sorted(snaps[max(0, j - 1):j + 1],
                         key=lambda x: abs(x[0] - ts)):
        if abs(s_t - ts) <= 1800 and lists_between(s_t, ts) == 0:
            return v
    k = bisect.bisect_right(roots, ts)
    lo = roots[k - 1] if k else st["roots_from"] - 1
    hi = roots[k] if k < len(roots) else st["roots_until"]
    for b, v in st["cum"].items():
        if lo < int(b) <= hi:
            return v
    return None


def _yb_pid_series(rpc, pts: list, calls: list) -> dict:
    """MerklPIDDriver's balance and what is left of it once every reward in
    Merkl's payout list is claimed, both in USD, at the window's samples
    plus one at 23:00 UTC each day whose closing list is known (on-chain
    rows of past days are cached)."""
    from fetch_markets import _num
    st = _yb_pid_state()
    if not st["cum"] or st.get("cum_v") != YB_PID_CUM_V:
        _yb_pid_history(wait=True)       # first run ever: wait for it
        st = _pid_load()
    else:
        now = time.time()
        today = int(now // 86400 * 86400)
        if now - today >= 3600 and st.get("tl_at", 0) < today + 3600:
            threading.Thread(target=_yb_pid_history, daemon=True).start()
    pts = [p for p in pts if p[1] is not None]
    if len(pts) >= 2:
        (b0, t0), (b1, t1) = pts[0][:2], pts[-1][:2]
        spb = (t1 - t0) / max(1, b1 - b0)
        want = [int(k) - 3600 for k in st["cum"]
                if t0 < int(k) - 3600 < t1]

        def day_row(tgt):
            if tgt in _YB_PID_DAYCACHE:
                return _YB_PID_DAYCACHE[tgt]
            blk = b1 - round((t1 - tgt) / spb)
            try:
                r = rpc.mq(calls, block=hex(blk))
            except Exception:
                return None
            ts, agg, rv, sup = (_num(x) for x in r)
            if None in (ts, rv, sup):
                return None
            row = (blk, ts, agg / 1e18 if agg else 1.0, rv, sup)
            _YB_PID_DAYCACHE[tgt] = row
            return row
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=8) as ex:
            extra = [r for r in ex.map(day_row, want) if r]
        have = {p[1] for p in pts}
        pts = sorted(pts + [r for r in extra if r[1] not in have],
                     key=lambda p: p[1])
    out = {"t": [], "bal": [], "left": []}
    for _, ts, usd, rv, sup in pts:
        out["t"].append(ts)
        out["bal"].append(round(rv / 1e18 * usd) if rv is not None else None)
        minted = sum(a for at, a in st["campaigns"] if at <= ts)
        lst = _pid_in_list_at(st, ts)
        out["left"].append(
            round(((rv - sup) / 1e18 + minted - lst) * usd)
            if None not in (rv, sup, lst) and sup and minted else None)
    return out


def _yb_sink_merkl() -> tuple:
    """crvUSD that MerklPIDDriver's campaign added to Merkl's payout lists
    each UTC day: the list's total at the next midnight minus at this one.
    Today is the last 24 hours (the latest total minus the total a day
    before it): lists come about every 8 h, so the running day since
    midnight holds only 0-2 of its 3 and showed a fraction of a day's pay.
    Returns ({day: crvUSD}, campaign start); days the history does not
    reach are left out."""
    st = _yb_pid_state()
    if not st["cum"] or st.get("cum_v") != YB_PID_CUM_V:
        _yb_pid_history(wait=True)
        st = _pid_load()
    cum = {int(k): v for k, v in st["cum"].items()}
    per = {b: cum[b + 86400] - cum[b] for b in cum if b + 86400 in cum}
    today = int(time.time()) // 86400 * 86400
    if st["snaps"] and st["snaps"][-1][0] >= today:
        at, v = st["snaps"][-1]
        then = _pid_in_list_at(st, at - 86400)
        if then is not None:
            per[today] = v - then
    start = min((at for at, _ in st["campaigns"]), default=None)
    return per, start


def _yb_sink_build() -> dict:
    now = int(time.time())
    today = now // 86400 * 86400
    days = list(range(today - (YB_SINK_DAYS - 1) * 86400, today + 1, 86400))
    h = pool_hist("ethereum", YB_SINK_POOL.lower())
    tvl_by = {}
    for t, v in zip(h.get("t") or [], h.get("tvl") or []):
        if v is not None:
            tvl_by[int(t) // 86400 * 86400] = v
    # all fees of the day in USD (LPs + DAO, as the pools tab's base APR)
    # and the admin fee (the DAO's share of them, 1e10-scaled on-chain)
    fee_by, adm_by = {}, {}
    for t, f_, a_ in zip(h.get("t") or [], h.get("fees") or [],
                         h.get("admin") or []):
        k = int(t) // 86400 * 86400
        if f_ is not None:
            fee_by[k] = f_
        if a_ is not None:
            adm_by[k] = a_ / 1e10
    # today's fees are the day so far; like the Merkl part, the running day
    # is read as the last 24 hours: today's fees plus the share of
    # yesterday's (spread evenly over its hours) that falls inside them
    memo = _PH_OPEN.get(f"ethereum_{YB_SINK_POOL.lower()}")
    as_of = max(memo[0] if memo and today in memo[1] else 0,
                h.get("fetched_at") or 0)
    if today in fee_by and today - 86400 in fee_by and as_of > today:
        fee_by[today] += fee_by[today - 86400] * max(
            0.0, 1 - (as_of - today) / 86400)
    # the pool's balances in whole coins: coins(0) = PYUSD, coins(1) =
    # crvUSD; "bal" rows are [coin 0, coin 1]
    py_by, crv_by = {}, {}
    for t, b_ in zip(h.get("t") or [], h.get("bal") or []):
        k = int(t) // 86400 * 86400
        if b_ and b_[0] is not None:
            py_by[k] = b_[0]
        if b_ and len(b_) > 1 and b_[1] is not None:
            crv_by[k] = b_[1]
    store, head_s = _yb_sink_gauge(days)
    px = px_hist("ethereum", YB_TOKEN.lower())
    px_by = {int(t) // 86400 * 86400: p
             for t, p in zip(px.get("t") or [], px.get("px") or [])
             if p is not None}
    try:
        _YB_SINK["merkl"] = _yb_sink_merkl()
    except Exception as e:      # stale beats broken
        print(f"[ui] yb_sink merkl failed: {str(e)[:120]}", flush=True)
    mk, mk_start = _YB_SINK["merkl"] or ({}, None)
    cpx = px_hist("ethereum", "0xf939e0a03fb07f59a73314e73794be0e57ac1b4e")
    cpx_by = {int(t) // 86400 * 86400: p
              for t, p in zip(cpx.get("t") or [], cpx.get("px") or [])
              if p is not None}
    last_cpx = 1.0
    tvl, yb_tok, yb_px, yb_usd, merkl = [], [], [], [], []
    fees, admin, pyusd, crvusd = [], [], [], []
    last_px = None
    for k, d in enumerate(days):
        tvl.append(round(tvl_by[d]) if d in tvl_by else None)
        pyusd.append(round(py_by[d]) if d in py_by else None)
        crvusd.append(round(crv_by[d]) if d in crv_by else None)
        fees.append(round(fee_by[d], 2) if d in fee_by else None)
        admin.append(adm_by.get(d))
        n = store.get(d + 86400) if k + 1 < len(days) else head_s
        v = _yb_emitted(d, store.get(d), n)
        last_px = px_by.get(d, last_px)
        yb_tok.append(round(v, 1) if v is not None else None)
        yb_px.append(round(last_px, 4) if last_px is not None else None)
        yb_usd.append(round(v * last_px) if v is not None and last_px
                      else (0 if v == 0 else None))
        m = mk.get(d)
        if m is None and mk_start is not None and d + 86400 <= mk_start:
            m = 0.0                         # before the campaign
        last_cpx = cpx_by.get(d, last_cpx)
        merkl.append(round(m * last_cpx) if m is not None else None)
    return {"t": days, "tvl": tvl, "yb_tokens": yb_tok, "yb_price": yb_px,
            "yb_usd": yb_usd, "merkl_usd": merkl,
            "fees": fees, "admin_fee": admin, "pyusd": pyusd,
            "crvusd": crvusd,
            "pool": YB_SINK_POOL, "gauge": YB_SINK_GAUGE,
            "driver": YB_PID_DRIVER, "generated_at": now}


def _yb_sink_refresh() -> None:
    """Rebuild the sink-pool series into _YB_SINK, single-flight; a failed
    build keeps the old entry."""
    if not _YB_SINK_LOCK.acquire(blocking=False):
        _YB_SINK_LOCK.acquire()      # wait for the in-flight build
        _YB_SINK_LOCK.release()
        if _YB_SINK["data"] is not None:
            return
        raise RuntimeError("yb_sink refresh failed")
    try:
        if _YB_SINK["data"] is not None \
                and time.time() - _YB_SINK["at"] < YB_SINK_TTL:
            return
        data = _yb_sink_build()
        _YB_SINK["data"], _YB_SINK["at"] = data, time.time()
    finally:
        _YB_SINK_LOCK.release()


PY = sys.executable
_run_lock = threading.Lock()   # serialize sims so they don't fight for CPU / cache


# ---- pool history: on-demand cached proxy of the Curve prices API --------
# The pool pages need ~2 years of daily snapshots/volume/TVL. Fetching that
# from the browser was slow on every visit AND gappy: the snapshots endpoint
# silently returns far fewer rows than the requested range (3pool: 51 days
# for a 300-day ask), so it must be walked backwards by min-timestamp.
# We fetch once here, join on a UNION day axis, forward-fill the parameter
# columns, and cache to data/pool_hist/ for POOL_HIST_TTL.
POOL_HIST_DIR = HERE / "data" / "pool_hist"
POOL_HIST_TTL = 6 * 3600
POOL_HIST_DAYS = 1095
# the daily history is anchored at 2023-05-15 (not at "today"): keep it
# reaching back at least to that date, whatever the day is
POOL_HIST_FLOOR = 1684108800   # 2023-05-15 00:00 UTC
TVLFIX_RETRY_S = 3 * 86400     # re-attempt an unhealed tvl walk this often
_PH_DAY = 86400


# /snapshots refuses a window of more than 300 rows since 4 Nov 2026 ("Too
# big aggregation window"); unit=day makes that 300 days, asked newest first
_PH_SNAP_DAYS = 299


def _ph_get(path: str, timeout: float = 45):
    import urllib.request as _u
    req = _u.Request("https://prices.curve.finance/v1" + path,
                     headers={"User-Agent": "curve-sim"})
    with _u.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _ph_walk(mk, start: int, end: int, max_calls: int = 16) -> list:
    """Cursor pagination that survives BOTH truncation styles: /snapshots
    returns the NEWEST rows of the range (walk the end down), /volume/usd
    returns the OLDEST (walk the start up). Each call shrinks the still-
    uncovered interval from whichever side the chunk touched."""
    rows, lo, hi = [], start, end
    for _ in range(max_calls):
        if lo >= hi:
            break
        # a transient blip (rate limit, timeout) mid-walk used to truncate
        # the series silently and the hole got cached — retry before
        # accepting empty/failed as end-of-data
        chunk = []
        for attempt, wait in ((0, 2), (1, 5), (2, 0)):
            try:
                chunk = mk(lo, hi) or []
            except Exception:
                chunk = []
            if chunk:
                break
            if wait:
                time.sleep(wait)
        if not chunk:
            break
        rows += chunk
        ts = [int(c.get("timestamp") or 0) for c in chunk]
        mn, mx = min(ts), max(ts)
        touches_lo = mn <= lo + _PH_DAY
        touches_hi = mx >= hi - 2 * _PH_DAY
        if touches_lo and touches_hi:
            break                        # range covered
        if touches_lo:
            lo = mx + 1                  # oldest-first endpoint
        elif touches_hi:
            hi = mn - 1                  # newest-first endpoint
        else:
            # neither end reached: an oldest-first feed whose data STARTS
            # inside the window (pool younger than the range) — a
            # newest-first feed would have touched hi on its first chunk.
            # Advance past the newest row instead of bailing (bailing here
            # froze volume/fees at the first 300 rows for young pools).
            if mx + 1 <= lo:
                break                    # no forward progress — give up
            lo = mx + 1
    return rows


_PH_FIELDS = ["bapr", "vol", "fees", "tvl", "a", "gamma", "fee", "admin",
              "offpeg", "mid", "out", "fg",
              # cryptoswap state (research tab: repeg-lag / real-APR work);
              # pscale/poracle are per-coin ARRAYS, 1e18-scaled
              "pscale", "poracle", "vp", "xcp", "maht",
              # repeg knobs + the v7/YB donation-protection parameters
              "aep", "astep", "dd", "dpp", "dsm",
              # ng EMA times: on-chain only (no API field) — each build
              # stamps the impl-map probe onto its newest day, so a daily
              # change history accrues going forward
              "maet", "dmat",
              # per-coin balances in token units (the tvl feed carries
              # them next to tvl_usd); market state, never carried
              "bal"]
_PH_PARAMS = [("a", "a"), ("gamma", "gamma"), ("fee", "fee"),
              ("admin", "admin_fee"), ("offpeg", "offpeg_fee_multiplier"),
              ("mid", "mid_fee"), ("out", "out_fee"), ("fg", "fee_gamma"),
              ("pscale", "price_scale"), ("poracle", "price_oracle"),
              ("vp", "virtual_price"), ("xcp", "xcp_profit"),
              ("maht", "ma_half_time"),
              ("aep", "allowed_extra_profit"), ("astep", "adjustment_step"),
              ("dd", "donation_duration"),
              ("dpp", "donation_protection_period"),
              ("dsm", "donation_shares_max_ratio")]
# market state, not governance state: never carried forward over days the
# API reported null (the API dropped price_scale/price_oracle for long
# stretches, and carrying drew a fake flat price line)
_PH_NOCARRY = {"pscale", "poracle"}


def _ph_bal(v):
    """tvl-feed balances: a JSON-encoded list of token-unit floats (or a
    list already) -> list of floats, None when absent/unparseable."""
    if v is None:
        return None
    try:
        if isinstance(v, str):
            v = json.loads(v)
        return [None if x is None else float(x) for x in v]
    except (ValueError, TypeError):
        return None


def _ph_build(chain: str, addr: str, cached: dict | None = None,
              tvl_heal: bool = False) -> dict:
    """Build (or incrementally extend) one pool's daily history. Completed
    days never change, so with a cache we only fetch from the last cached
    day (re-fetching that one — it may have been mid-day) to now: 3 small
    calls instead of a full 2-year crawl. tvl_heal re-walks ONLY the tvl
    feed over the full range on top of the cache — it fills tvl holes a
    truncated earlier walk left and cannot lose anything else."""
    now = int(time.time())
    full_start = min(now - POOL_HIST_DAYS * _PH_DAY, POOL_HIST_FLOOR)
    prev_t = (cached or {}).get("t") or []
    start = max(full_start, prev_t[-1] - _PH_DAY) if prev_t else full_start
    snaps = _ph_walk(lambda a, b: _ph_get(
        f"/snapshots/{chain}/{addr}?unit=day"
        f"&start={max(a, b - _PH_SNAP_DAYS * _PH_DAY)}&end={b}")
        .get("data"), start, now)
    vols = _ph_walk(lambda a, b: _ph_get(
        f"/volume/usd/{chain}/{addr}?interval=day&start={a}&end={b}")
        .get("data"), start, now)
    # the tvl endpoint additionally caps the RANGE at 6 months
    tvls = _ph_walk(lambda a, b: _ph_get(
        f"/snapshots/{chain}/{addr}/tvl?interval=day"
        f"&start={max(a, b - 175 * _PH_DAY)}&end={b}")
        .get("data"), full_start if tvl_heal else start, now)
    # head backfill: incremental builds only ever APPEND, so when the
    # horizon is extended (2y -> 3y) the newly uncovered head range sits
    # BEFORE every cache and must be walked once. Stamped so pools that
    # simply don't reach that far back (deployed later) aren't re-walked
    # every build.
    headfill = (cached or {}).get("headfill")
    if prev_t and prev_t[0] - full_start > 2 * _PH_DAY             and (headfill is None
                 or headfill > full_start + 30 * _PH_DAY):
        head_to = prev_t[0]
        snaps += _ph_walk(lambda a, b: _ph_get(
            f"/snapshots/{chain}/{addr}?unit=day"
            f"&start={max(a, b - _PH_SNAP_DAYS * _PH_DAY)}&end={b}")
            .get("data"), full_start, head_to)
        vols += _ph_walk(lambda a, b: _ph_get(
            f"/volume/usd/{chain}/{addr}?interval=day&start={a}&end={b}")
            .get("data"), full_start, head_to)
        tvls += _ph_walk(lambda a, b: _ph_get(
            f"/snapshots/{chain}/{addr}/tvl?interval=day"
            f"&start={max(a, b - 175 * _PH_DAY)}&end={b}")
            .get("data"), full_start, head_to)
        headfill = full_start
    day = lambda ts: int(ts) // _PH_DAY * _PH_DAY
    sn, vo, tv = {}, {}, {}
    for r in snaps:
        sn[day(r["timestamp"])] = r
    for r in vols:
        vo[day(r["timestamp"])] = r
    for r in tvls:
        tv[day(r["timestamp"])] = r
    # seed from the cache, then overlay the freshly fetched days
    rows: dict[int, dict] = {}
    lastp = {k: None for k, _ in _PH_PARAMS}
    for i, d in enumerate(prev_t):
        rows[d] = {k: (cached.get(k) or [None] * len(prev_t))[i]
                   for k in _PH_FIELDS}
    if prev_t:                       # params continue from the cache edge
        for k, _ in _PH_PARAMS:
            lastp[k] = rows[prev_t[-1]][k]
    for d in sorted(set(sn) | set(vo) | set(tv)):
        row = rows.setdefault(d, {k: None for k in _PH_FIELDS})
        s_ = sn.get(d)
        if s_:
            for k, f in _PH_PARAMS:
                if s_.get(f) is not None:
                    lastp[k] = s_[f]
            row["bapr"] = s_.get("base_daily_apr")
        for k, f in _PH_PARAMS:
            row[k] = (s_.get(f) if s_ else None) if k in _PH_NOCARRY \
                else lastp[k]
        v_ = vo.get(d)
        if v_:
            row["vol"], row["fees"] = v_.get("volume"), v_.get("fees")
        t_ = tv.get(d)
        if t_:
            row["tvl"] = t_.get("tvl_usd")
            row["bal"] = _ph_bal(t_.get("balances"))
    days = sorted(d for d in rows if d >= full_start)
    if days:
        try:
            oc = json.loads(
                (HERE / "data" / "impl_map.json").read_text()) \
                .get("pools", {}).get(f"{chain}:{addr}", {}) \
                .get("params") or {}
            if oc.get("ma_exp_time"):
                rows[days[-1]]["maet"] = oc["ma_exp_time"]
            if oc.get("D_ma_time"):
                rows[days[-1]]["dmat"] = oc["D_ma_time"]
        except (OSError, ValueError):
            pass
    # walkfix: built (or extended) after the truncated-volume-walk fix —
    # caches without it get one full heal rebuild if they carry holes
    out = {"fetched_at": now, "chain": chain, "address": addr, "t": days,
           "walkfix": 1}
    if headfill is not None:
        out["headfill"] = headfill
    for k in _PH_FIELDS:
        out[k] = [rows[d][k] for d in days]
    # tvlfix: 1 = the TVL series is as complete as snapshots/volume say it
    # can be; a timestamp = this record still carries TVL holes. The stamp
    # is set on a heal attempt (or when holes first appear) and CARRIED
    # UNCHANGED through incremental builds, so its age keeps accruing and
    # pool_hist's TVLFIX_RETRY_S retry actually fires — restamping every
    # top-up would keep the age forever below the TTL.
    holes = sum(1 for d in days if rows[d]["tvl"] is None
                and (rows[d]["vol"] is not None
                     or rows[d]["bapr"] is not None))
    prev = (cached or {}).get("tvlfix")
    out["tvlfix"] = 1 if holes < 14 else \
        (now if tvl_heal or not prev or prev == 1 else prev)
    return out


# chains whose history is built by fetchers/fetch_sidechain_hist.py from
# archive RPC state — the prices API has no data for them, so the API
# rebuild below must never touch their files
SIDE_HIST_CHAINS = {"fantom", "avalanche", "celo", "x-layer", "robinhood"}


# -- request-path policy ------------------------------------------------
# A page visit NEVER waits on upstream when any cache exists: stale files
# are served as-is and refreshed by a single-flight background rebuild;
# only a first-ever visit (no file at all) builds synchronously. The warm
# sweep keys on the record's own fetched_at (mtime lies — backfill passes
# rewrite files without re-fetching), so in steady state every pool the
# site lists is fresh before anyone asks.
_PH_LOCKS: dict[str, threading.Lock] = {}
_PH_LOCKS_G = threading.Lock()
_PH_BG: set[str] = set()
_PH_BG_SEM = threading.Semaphore(4)    # request-kicked rebuilds, bounded


def _ph_lock(key: str) -> threading.Lock:
    with _PH_LOCKS_G:
        return _PH_LOCKS.setdefault(key, threading.Lock())


def _ph_bg(chain: str, addr: str) -> None:
    key = f"{chain}_{addr}"
    with _PH_LOCKS_G:
        if key in _PH_BG:
            return
        _PH_BG.add(key)

    def run():
        try:
            with _PH_BG_SEM:
                _ph_refresh(chain, addr)
        except Exception as e:
            print(f"[ui] pool hist bg {key}: {str(e)[:120]}", flush=True)
        finally:
            with _PH_LOCKS_G:
                _PH_BG.discard(key)
    threading.Thread(target=run, daemon=True).start()


# -- gap triple-check ---------------------------------------------------
# Three independent passes over every freshly built history; the verdict
# is stored on the record as "gapcheck" and served with /poolhist:
#   1 axis:   the day axis must be gapless from first to last day
#   2 series: inside each series' own active span, no null holes (tvl /
#             vol / fees / bapr always; pscale / poracle where the pool
#             ever reported them)
#   3 upstream: every hole found is re-fetched from upstream in targeted
#             ranges; what comes back is merged into the record (real
#             repair), what does not is CONFIRMED absent upstream and the
#             pool stays FLAGGED.
# A confirmed verdict is remembered by hole signature — the upstream pass
# re-runs only when the hole pattern changes, so a pool with permanent
# upstream gaps costs nothing extra per rebuild. This replaces the old
# every-3-days tvl-heal retry loop.
_GC_SERIES = ("tvl", "vol", "fees", "bapr", "pscale", "poracle")
_GC_MAX_RANGES = 12


def _gc_holes(h: dict) -> dict:
    """{series: [day_ts, ...]} — null days inside each series' own active
    span (fees rides volume's span: a fees hole only counts where the
    volume feed was alive)."""
    t = h.get("t") or []
    spans = {}
    for k in _GC_SERIES:
        s = h.get(k) or []
        idx = [i for i, v in enumerate(s) if v is not None]
        spans[k] = (idx[0], idx[-1]) if idx else None
    spans["fees"] = spans.get("vol")
    out = {}
    for k in _GC_SERIES:
        sp = spans.get(k)
        if not sp:
            continue
        s = h.get(k) or []
        hole = [t[i] for i in range(sp[0], sp[1] + 1)
                if i < len(t) and (i >= len(s) or s[i] is None)]
        if hole:
            out[k] = hole
    return out


def _gc_axis(h: dict) -> list:
    t = h.get("t") or []
    miss = []
    for i in range(len(t) - 1):
        d = t[i] + _PH_DAY
        while d < t[i + 1]:
            miss.append(d)
            d += _PH_DAY
    return miss


def _gc_sig(axis: list, holes: dict) -> str:
    src = json.dumps({"axis": axis,
                      **{k: holes[k] for k in sorted(holes)}})
    return hashlib.sha1(src.encode()).hexdigest()[:16]


def _gc_refetch(chain: str, addr: str, ranges: list) -> dict:
    """Targeted upstream re-pull over the given [lo, hi] day ranges (all
    three feeds; tvl windowed under its 6-month range cap). Returns a
    sparse {day: {field: value}} patch."""
    patch: dict[int, dict] = {}
    day = lambda ts: int(ts) // _PH_DAY * _PH_DAY
    for lo, hi in ranges:
        a, b = lo - _PH_DAY, hi + 2 * _PH_DAY
        try:
            for r in _ph_walk(lambda x, y: _ph_get(
                    f"/snapshots/{chain}/{addr}?unit=day"
                    f"&start={max(x, y - _PH_SNAP_DAYS * _PH_DAY)}&end={y}")
                    .get("data"), a, b, max_calls=4):
                row = patch.setdefault(day(r["timestamp"]), {})
                if r.get("base_daily_apr") is not None:
                    row["bapr"] = r["base_daily_apr"]
                for k, fld in _PH_PARAMS:
                    if r.get(fld) is not None:
                        row[k] = r[fld]
            for r in _ph_walk(lambda x, y: _ph_get(
                    f"/volume/usd/{chain}/{addr}?interval=day"
                    f"&start={x}&end={y}").get("data"), a, b, max_calls=4):
                row = patch.setdefault(day(r["timestamp"]), {})
                if r.get("volume") is not None:
                    row["vol"] = r["volume"]
                if r.get("fees") is not None:
                    row["fees"] = r["fees"]
            w = a
            while w < b:                    # tvl: 6-month range cap
                we = min(b, w + 170 * _PH_DAY)
                for r in _ph_walk(lambda x, y: _ph_get(
                        f"/snapshots/{chain}/{addr}/tvl?interval=day"
                        f"&start={x}&end={y}").get("data"), w, we,
                        max_calls=4):
                    row = patch.setdefault(day(r["timestamp"]), {})
                    if r.get("tvl_usd") is not None:
                        row["tvl"] = r["tvl_usd"]
                w = we
        except Exception:
            pass        # partial patches are fine — unconfirmed holes retry
    return patch


def _gc_apply(h: dict, patch: dict) -> int:
    """Merge a patch into the record: missing days are inserted into the
    axis, null cells are filled. Existing non-null values are NEVER
    overwritten. Returns cells filled."""
    t = h.get("t") or []
    filled = 0
    for d in sorted(k for k in patch if k not in set(t)):
        j = bisect.bisect_left(t, d)
        t.insert(j, d)
        for k in _PH_FIELDS:
            s = h.get(k)
            if isinstance(s, list):
                while len(s) < len(t) - 1:
                    s.append(None)
                s.insert(j, None)
    pos = {d: i for i, d in enumerate(t)}
    for d, row in patch.items():
        i = pos.get(d)
        if i is None:
            continue
        for k, v in row.items():
            s = h.get(k)
            if isinstance(s, list) and v is not None:
                while len(s) < len(t):
                    s.append(None)
                if s[i] is None:
                    s[i] = v
                    filled += 1
    return filled



def _gc_pct(h: dict, axis: list, holes: dict) -> float:
    """Distinct missing days (axis + any-series holes) as % of the pool's
    day span — the UI only FLAGS above a threshold; the record keeps the
    full detail regardless."""
    t = h.get("t") or []
    days = set(axis)
    for v in holes.values():
        days.update(v)
    span = len(t) + len(axis)
    return round(100.0 * len(days) / span, 2) if span else 0.0

def _gap_check(chain: str, addr: str, h: dict,
               prev_gc: dict | None) -> dict:
    axis, holes = _gc_axis(h), _gc_holes(h)
    sig = _gc_sig(axis, holes)
    if not axis and not holes:
        return {"ok": True, "at": int(time.time()), "sig": sig}
    if prev_gc and prev_gc.get("sig") == sig and prev_gc.get("confirmed"):
        # identical hole pattern, already confirmed absent upstream — no
        # refetch. Still apply the zero-trade-day rule locally (verdicts
        # confirmed before zerofill existed carried vol/fees holes that
        # are really quiet days): every confirmed hole was already asked.
        t_ = h.get("t") or []
        pos = {d: i for i, d in enumerate(t_)}
        tvl_, bapr_ = h.get("tvl") or [], h.get("bapr") or []
        zf = 0
        for k in ("vol", "fees"):
            s = h.get(k)
            if not isinstance(s, list):
                continue
            for d in holes.get(k, []):
                i = pos.get(d)
                if i is None or i >= len(s) or s[i] is not None:
                    continue
                if (i < len(tvl_) and tvl_[i] is not None) \
                        or (i < len(bapr_) and bapr_[i] is not None):
                    s[i] = 0
                    zf += 1
        if not zf:
            return {**prev_gc, "at": int(time.time())}
        axis2, holes2 = _gc_axis(h), _gc_holes(h)
        iso = lambda ts: time.strftime("%Y-%m-%d", time.gmtime(ts))
        all2 = [d for v in holes2.values() for d in v] + axis2
        return {"ok": not axis2 and not holes2, "at": int(time.time()),
                "axis_missing": len(axis2),
                "holes": {k: len(v) for k, v in holes2.items()},
                "first": iso(min(all2)) if all2 else None,
                "last": iso(max(all2)) if all2 else None,
                "filled": 0, "zerofilled": zf, "confirmed": True,
                "cursor": 0, "pct": _gc_pct(h, axis2, holes2),
                "pct": _gc_pct(h, axis2, holes2),
            "sig": _gc_sig(axis2, holes2)}
    days = sorted({d for v in holes.values() for d in v} | set(axis))
    ranges: list[list[int]] = []
    for d in days:
        if ranges and d - ranges[-1][1] <= 3 * _PH_DAY:
            ranges[-1][1] = d
        else:
            ranges.append([d, d])
    # more ranges than one pass covers: a cursor walks them across
    # successive builds (the sig only stays equal while nothing fills, so
    # a clean full walk == every hole re-asked upstream with no answer)
    start = 0
    if prev_gc and prev_gc.get("sig") == sig:
        start = int(prev_gc.get("cursor") or 0)
        if start >= len(ranges):
            start = 0
    part = ranges[start:start + _GC_MAX_RANGES]
    done_all = start + len(part) >= len(ranges)
    filled = _gc_apply(h, _gc_refetch(chain, addr, part))
    # zero-fill: a volume-feed day confirmed absent upstream while the
    # snapshot feeds prove the pool was alive that day is a zero-trade
    # day, not missing data — write the honest 0 (counted, never hidden).
    # State series (tvl / bapr / pscale / poracle) can never be "zero
    # because quiet": their holes stay real gaps and keep the flag.
    asked: set[int] = set()
    for lo, hi in ranges[:start] + part:     # walked so far under this sig
        d = lo
        while d <= hi:
            asked.add(d)
            d += _PH_DAY
    pos = {d: i for i, d in enumerate(h.get("t") or [])}
    tvl_, bapr_ = h.get("tvl") or [], h.get("bapr") or []
    zerofilled = 0
    for k in ("vol", "fees"):
        s = h.get(k)
        if not isinstance(s, list):
            continue
        for d in holes.get(k, []):
            i = pos.get(d)
            if i is None or d not in asked or i >= len(s) \
                    or s[i] is not None:
                continue
            if (i < len(tvl_) and tvl_[i] is not None) \
                    or (i < len(bapr_) and bapr_[i] is not None):
                s[i] = 0
                zerofilled += 1
    axis2, holes2 = _gc_axis(h), _gc_holes(h)
    ok = not axis2 and not holes2
    iso = lambda ts: time.strftime("%Y-%m-%d", time.gmtime(ts))
    all2 = [d for v in holes2.values() for d in v] + axis2
    return {"ok": ok, "at": int(time.time()),
            "axis_missing": len(axis2),
            "holes": {k: len(v) for k, v in holes2.items()},
            "first": iso(min(all2)) if all2 else None,
            "last": iso(max(all2)) if all2 else None,
            "filled": filled, "zerofilled": zerofilled,
            "confirmed": done_all and filled == 0,
            "cursor": 0 if done_all else start + len(part),
            "pct": _gc_pct(h, axis2, holes2),
            "sig": _gc_sig(axis2, holes2)}


def _ph_refresh(chain: str, addr: str) -> dict:
    """The build path (TTL top-up or full crawl + gap triple-check),
    single-flight per pool. Called by the background kick, the warm sweep
    and first-ever visits."""
    key = f"{chain}_{addr}"
    f = POOL_HIST_DIR / f"{key}.json"
    with _ph_lock(key):
        cached = None
        if f.is_file():
            try:
                cached = json.loads(f.read_text())
            except (OSError, ValueError):
                cached = None
        if cached and "pscale" not in cached:
            cached = None      # pre-cryptoswap-state cache: full rebuild
        if cached and time.time() - cached.get("fetched_at", 0) \
                < POOL_HIST_TTL and (cached.get("gapcheck") or {}).get("at"):
            return cached      # another thread finished it just now
        # pre-"walkfix" cache with a long null volume run: ONE full
        # rebuild (the truncated-walk vintage can't be trusted as a seed)
        build_seed = cached
        if cached and cached.get("walkfix") != 1:
            vol = cached.get("vol") or []
            nz = [i for i, v in enumerate(vol) if v is not None]
            if nz:
                run = mx_run = 0
                for v in vol[nz[0]:]:
                    run = run + 1 if v is None else 0
                    mx_run = max(mx_run, run)
                if mx_run >= 14:
                    build_seed = None
        try:
            fresh = _ph_build(chain, addr, build_seed)
            # gap triple-check owns hole repair now: it re-fetches exactly
            # the hole days (any series, not just tvl) and confirms what
            # upstream permanently lacks — so the old full-range tvl-heal
            # retry is retired, and tvlfix is pinned to keep it retired.
            try:
                fresh["gapcheck"] = _gap_check(
                    chain, addr, fresh, (cached or {}).get("gapcheck"))
                if fresh["gapcheck"].get("ok") \
                        or fresh["gapcheck"].get("confirmed"):
                    fresh["tvlfix"] = 1
            except Exception as e:
                fresh["gapcheck"] = {"ok": False, "at": int(time.time()),
                                     "err": str(e)[:120]}
            tmp = f.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(fresh))
            os.replace(tmp, f)
            return fresh
        except Exception as e:
            if cached:            # stale beats broken
                return cached
            return {"error": f"upstream fetch failed: {str(e)[:120]}"}


def pool_hist(chain: str, addr: str) -> dict:
    POOL_HIST_DIR.mkdir(parents=True, exist_ok=True)
    f = POOL_HIST_DIR / f"{chain}_{addr}.json"
    cached = None
    if f.is_file():
        try:
            cached = json.loads(f.read_text())
        except (OSError, ValueError):
            cached = None
    if chain in SIDE_HIST_CHAINS:
        # only the archive-built file counts; an empty API-era cache for
        # these chains is not history
        if cached and cached.get("sidechain") == 1:
            return cached
        return {"error": "history not built yet for this pool"}
    if cached and "pscale" not in cached:
        cached = None          # pre-cryptoswap-state cache: full rebuild
    if cached:
        if time.time() - cached.get("fetched_at", 0) >= POOL_HIST_TTL \
                or not (cached.get("gapcheck") or {}).get("at"):
            _ph_bg(chain, addr)     # refresh behind the response
        return _ph_open_day(chain, addr, cached)
    return _ph_refresh(chain, addr)      # first-ever visit of a pool


# -- the open day ---------------------------------------------------------
# The cached history is up to POOL_HIST_TTL old. For finished days that is
# no loss, but the newest row is the day still running: a 6-hour-old
# reading of it showed 3pool's fees of the day at $1.7k while the day
# stood at $7k. So a visit re-reads volume and fees of the last two days
# (yesterday may have been cached mid-day too): one small call, short
# timeout, memoized — the cache file is served untouched when it fails.
PH_OPEN_TTL = 600
_PH_OPEN: dict[str, tuple[float, dict]] = {}


def _ph_open_day(chain: str, addr: str, h: dict) -> dict:
    t = h.get("t") or []
    now = time.time()
    if not t or now - h.get("fetched_at", 0) < PH_OPEN_TTL:
        return h
    key = f"{chain}_{addr}"
    memo = _PH_OPEN.get(key)
    if memo and now - memo[0] < PH_OPEN_TTL:
        rows = memo[1]
    else:
        today = int(now) // _PH_DAY * _PH_DAY
        try:
            data = _ph_get(f"/volume/usd/{chain}/{addr}?interval=day"
                           f"&start={today - _PH_DAY}&end={int(now)}",
                           timeout=5).get("data") or []
            rows = {int(r["timestamp"]) // _PH_DAY * _PH_DAY:
                    (r.get("volume"), r.get("fees")) for r in data
                    if r.get("timestamp") is not None}
        except Exception:
            rows = {}
        _PH_OPEN[key] = (now, rows)
    if not rows:
        return h
    n = len(t)
    out = dict(h)
    cols = [k for k, v in h.items() if isinstance(v, list) and len(v) == n]
    for k in cols:
        out[k] = list(h[k])
    carried = {k for k, _ in _PH_PARAMS} - _PH_NOCARRY
    for d in sorted(rows):
        if d > out["t"][-1]:
            # a day that began after the last build: parameters continue,
            # everything else waits for the build
            for k in cols:
                out[k].append(d if k == "t" else
                              out[k][-1] if k in carried else None)
        if d in out["t"][-3:]:
            i = len(out["t"]) - 1 - out["t"][::-1].index(d)
            out["vol"][i], out["fees"][i] = rows[d]
    return out


# -- pools list: TVL change over the last 24 hours -------------------------
# Like the list's other metrics (DAO revenue and volume of the last 24 h):
# the TVL the list shows (data/lp.json, the Curve API's pool TVL, rebuilt
# every refresh cycle) against the same number 24 h earlier. Each new
# lp.json's TVLs are kept in data/tvl_snaps.json (26 h, checked every 5 min
# whether anyone visits or not); "24 h earlier" is the reading closest to
# 24 h before the current one, within 90 min either side. Until such a
# reading exists (a fresh server), every pool's daily history stands in:
# its newest day's TVL against the day before (data/pool_hist), so the list
# never mixes the two sources.
TVL24_TTL = 300
TVL_SNAPS_FILE = HERE / "data" / "tvl_snaps.json"
_TVL24 = {"at": 0.0, "out": None}
_TVL_HIST_FILES: dict = {}      # path -> (mtime, today, value or None)
_TVL24_LOCK = threading.Lock()


def _lp_tvls() -> tuple:
    """(lp.json's fetched_at, {chain:addr: TVL}) of the current lp.json."""
    f = HERE / "data" / "lp.json"
    d = json.loads(f.read_text())
    at = int(d.get("fetched_at") or f.stat().st_mtime)
    return at, {f"{p['chain']}:{p['pool'].lower()}": round(p["tvl"])
                for p in d["pools"].values() if p.get("tvl") is not None}


def _tvl_snaps(add: bool = True) -> list:
    """The kept readings [[fetched_at, {key: TVL}], ...], oldest first,
    with the current lp.json added when it is new."""
    try:
        snaps = json.loads(TVL_SNAPS_FILE.read_text())
    except (OSError, ValueError):
        snaps = []
    if add:
        try:
            at, tv = _lp_tvls()
        except (OSError, ValueError, KeyError):
            return snaps
        if not snaps or at > snaps[-1][0]:
            snaps = [x for x in snaps if x[0] >= at - 26 * 3600] + [[at, tv]]
            tmp = TVL_SNAPS_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(snaps))
            tmp.replace(TVL_SNAPS_FILE)
    return snaps


def _tvl_snap_loop() -> None:
    while True:
        try:
            with _TVL24_LOCK:
                _tvl_snaps()
        except Exception as e:
            print(f"[ui] tvl snaps: {str(e)[:120]}")
        time.sleep(300)


def _tvl_hist_day(lp_keys: list) -> dict:
    """Stand-in until 24 h of readings exist: per pool, [newest day's TVL,
    the day before, day] from the daily history (today, or yesterday while
    today's row is still empty). Files are re-read only when changed."""
    today = int(time.time()) // _PH_DAY * _PH_DAY
    out = {}
    for k in lp_keys:
        ch, _, a = k.partition(":")
        f = POOL_HIST_DIR / f"{ch}_{a}.json"
        try:
            mt = f.stat().st_mtime
        except OSError:
            continue
        hit = _TVL_HIST_FILES.get(f)
        if hit is None or hit[0] != mt or hit[1] != today:
            v = None
            try:
                c = json.loads(f.read_text())
                by = {int(t) // _PH_DAY * _PH_DAY: x for t, x in
                      zip(c.get("t") or [], c.get("tvl") or [])
                      if x is not None}
                end = next((d for d in (today, today - _PH_DAY)
                            if d in by), None)
                if end is not None and end - _PH_DAY in by:
                    v = [round(by[end]), round(by[end - _PH_DAY]), end]
            except (OSError, ValueError):
                pass
            hit = _TVL_HIST_FILES[f] = (mt, today, v)
        if hit[2]:
            out[k] = hit[2]
    return out


def pool_tvl24() -> dict:
    """{"mode": "24h" | "day", "now", "then", "pools": {key: [TVL now,
    TVL then]}}; "day" = the daily-history stand-in."""
    with _TVL24_LOCK:
        if _TVL24["out"] and time.time() - _TVL24["at"] < TVL24_TTL:
            return _TVL24["out"]
        snaps = _tvl_snaps()
        if not snaps:
            return _TVL24["out"] or {"mode": None, "pools": {}}
        at, now_tv = snaps[-1]
        best = min(snaps, key=lambda x: abs(x[0] - (at - 86400)))
        if abs(best[0] - (at - 86400)) <= 5400:
            pools = {k: [v, best[1][k]] for k, v in now_tv.items()
                     if k in best[1]}
            out = {"mode": "24h", "now": at, "then": best[0], "pools": pools}
        else:
            h = _tvl_hist_day(list(now_tv))
            out = {"mode": "day", "now": at,
                   "then": snaps[0][0],       # readings collected since
                   "pools": {k: v[:2] for k, v in h.items()}}
        _TVL24.update(at=time.time(), out=out)
        return out


# -- pools list: DAO revenue of the last 24 hours ---------------------------
# /v1/chains/{chain} lists every pool of a chain with its rolling 24h
# trading fees (its paging parameters are ignored: the whole chain comes
# back in one call). Times the pool's current admin share, the newest value
# of the daily history this server keeps anyway. Pools the listing does not
# know have no fee data in that API at all and keep their dash.
REV24_TTL = 600
REV24_STALE = 3600
REV24_ADMIN_TTL = 3600
_REV24 = {"at": 0.0, "pools": {}, "fees": {}, "vol": {}}
_REV24_ADMIN = {"at": 0.0, "share": {}}
_REV24_LOCK = threading.Lock()


def _rev24_admin(lp: dict) -> dict:
    now = time.time()
    if _REV24_ADMIN["share"] and now - _REV24_ADMIN["at"] < REV24_ADMIN_TTL:
        return _REV24_ADMIN["share"]
    share = {}
    for p in lp.values():
        ch, a = p["chain"], p["pool"].lower()
        if ch in SIDE_HIST_CHAINS:
            continue
        try:
            col = json.loads((POOL_HIST_DIR / f"{ch}_{a}.json")
                             .read_text()).get("admin") or []
        except (OSError, ValueError):
            continue
        last = next((x for x in reversed(col) if x is not None), None)
        if last is not None:
            share[f"{ch}:{a}"] = last / 1e10
    _REV24_ADMIN.update(at=now, share=share)
    return share


def pool_rev24(wait: bool = False) -> dict:
    """A visit gets what is in memory and, past REV24_TTL, a refresh behind
    the response; it waits only while there is nothing, or nothing younger
    than REV24_STALE (the refresh cycle keeps it younger than that)."""
    age = time.time() - _REV24["at"]
    if _REV24["pools"] and age < REV24_TTL:
        return _REV24
    if _REV24["pools"] and age < REV24_STALE and not wait:
        if not _REV24_LOCK.locked():
            threading.Thread(target=pool_rev24, args=(True,),
                             daemon=True).start()
        return _REV24
    with _REV24_LOCK:
        if _REV24["pools"] and time.time() - _REV24["at"] < REV24_TTL:
            return _REV24
        try:
            lp = json.loads((HERE / "data" / "lp.json").read_text())["pools"]
        except (OSError, ValueError, KeyError):
            return _REV24
        share = _rev24_admin(lp)
        chains = sorted({k.split(":")[0] for k in share})

        def listing(ch):
            try:
                return ch, {p["address"].lower(): (p.get("trading_fee_24h"),
                                                   p.get("trading_volume_24h"))
                            for p in _ph_get(f"/chains/{ch}", timeout=8)
                            .get("data") or []}
            except Exception:
                return ch, None

        from concurrent.futures import ThreadPoolExecutor as _TPE
        with _TPE(max(1, len(chains))) as ex:
            day = dict(ex.map(listing, chains))
        pools, fees, vol = {}, {}, {}
        for k, s in share.items():
            ch, a = k.split(":")
            if day.get(ch) is None:
                # the chain did not answer: its pools keep their last value
                for new, old in ((pools, "pools"), (fees, "fees"),
                                 (vol, "vol")):
                    if k in _REV24[old]:
                        new[k] = _REV24[old][k]
                continue
            f24, v24 = day[ch].get(a) or (None, None)
            if f24 is not None:
                pools[k], fees[k] = f24 * s, f24
            if v24 is not None:
                vol[k] = v24
        if pools:
            _REV24.update(at=time.time(), pools=pools, fees=fees, vol=vol)
        return _REV24


def pool_last24(key: str) -> dict | None:
    """One pool's trading fees and volume of the last 24 hours (the same
    rolling figures the pools list ranks by), for its page."""
    r = pool_rev24()
    if key not in r["fees"] and key not in r["vol"]:
        return None
    return {"fees": r["fees"].get(key), "vol": r["vol"].get(key),
            "at": r["at"]}


SIDE_TTL = 600
_SIDE = {"at": 0.0, "out": {}}
_LP_REC = {"tag": None, "pools": {}}


def lp_record(key: str) -> dict | None:
    """One pool's record of the pools-tab dataset (name, coins, TVL, tracked
    holders), for its page. data/lp.json is parsed once per rewrite."""
    f = HERE / "data" / "lp.json"
    try:
        st = f.stat()
        tag = (st.st_mtime_ns, st.st_size)
        if _LP_REC["tag"] != tag:
            _LP_REC.update(tag=tag, pools=json.loads(f.read_text())
                           .get("pools") or {})
    except (OSError, ValueError):
        return None
    return _LP_REC["pools"].get(key)


_MIS = {"tag": None, "pools": {}}


def mispriced(key: str) -> dict | None:
    """A pool fetchers/mispriced.py found valued off a coin price nothing
    backs: its record there (name, coins), or None. Parsed once per rewrite."""
    f = HERE / "data" / "mispriced.json"
    try:
        st = f.stat()
        tag = (st.st_mtime_ns, st.st_size)
        if _MIS["tag"] != tag:
            _MIS.update(tag=tag, pools=json.loads(f.read_text())
                        .get("pools") or {})
    except (OSError, ValueError):
        return None
    return _MIS["pools"].get(key)


def lp_tokidx() -> tuple[bytes, str]:
    """{"sym": [[SYMBOL, address, chain], ...], "lp": {"chain:addr":
    [coin, ...]}}. sym: the first pool coin per symbol, in the pools list's
    order (the order the page used to walk it in). lp: the coins of every
    market collateral that is itself a Curve pool's LP token — no logo
    exists for those, the page draws its coins'. The tag changes when
    lp.json, markets.json or census.json is rewritten."""
    lp_record("")
    stamp = [_LP_REC["tag"]]
    for f in (MARKETS_FILE, HERE / "data" / "census.json"):
        try:
            st = f.stat()
            stamp.append((st.st_mtime_ns, st.st_size))
        except OSError:
            stamp.append(None)
    if _LP_REC.get("tok_tag") != stamp or "tok" not in _LP_REC:
        seen: dict = {}
        for p in _LP_REC["pools"].values():
            for c in p.get("coins") or []:
                s_, a = c.get("s"), c.get("a")
                if s_ and a and s_.upper() not in seen:
                    seen[s_.upper()] = [s_.upper(), a, p.get("chain")]
        lpc: dict = {}
        try:
            colls = {(m["chain"], m["collateral"]["addr"].lower())
                     for g in json.loads(MARKETS_FILE.read_text())["groups"]
                     .values() for m in g}
            cen = json.loads((HERE / "data" / "census.json")
                             .read_text())["pools"]
            for ch, rows in cen.items():
                for r in rows:
                    if isinstance(r, list) and len(r) > 3 \
                            and (ch, str(r[0]).lower()) in colls:
                        lpc[f"{ch}:{str(r[0]).lower()}"] = \
                            [str(c).lower() for c in r[3]]
        except (OSError, ValueError, KeyError):
            pass
        _LP_REC.update(tok_tag=stamp, tok=json.dumps(
            {"sym": list(seen.values()), "lp": lpc},
            separators=(",", ":")).encode())
    h = zlib.crc32(json.dumps(stamp).encode())
    return _LP_REC["tok"], f"{h:08x}-t2"


def side_metrics() -> dict:
    """List metrics of the pools whose history is read from the chain
    (SIDE_HIST_CHAINS), which no Curve API serves: DAO revenue (fees x
    admin share) of the last complete day and, only where it was summed
    from the pool's own swap events, the volume of that day (the open day
    when there is no other). Kept for SIDE_TTL: every call reads those
    pools' history files again."""
    if _SIDE["out"] and time.time() - _SIDE["at"] < SIDE_TTL:
        return _SIDE["out"]
    out: dict = {}
    for f in POOL_HIST_DIR.glob("*.json"):
        ch, _, a = f.stem.partition("_")
        if ch not in SIDE_HIST_CHAINS or not a.startswith("0x"):
            continue
        try:
            c = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if c.get("sidechain") != 1:
            continue
        n = len(c.get("t") or [])
        col = lambda k: c.get(k) or [None] * n  # noqa: E731
        # the newest row is the open day (hours, not a day): it only counts
        # while it is all there is
        full = slice(0, n - 1) if n > 1 else slice(0, n)
        revs = [x * y / 1e10 for x, y in zip(col("fees")[full],
                                             col("admin")[full])
                if x is not None and y is not None]
        vols = [v for v, k in zip(col("vol"), col("_swn"))
                if v is not None and k is not None]
        m = {}
        if revs:
            m["rev"] = revs[-1]
        if vols:
            m["vol"] = vols[-2] if len(vols) > 1 else vols[-1]
        if m:
            out[f"{ch}:{a}"] = m
    _SIDE.update(at=time.time(), out=out)
    return out


def _ph_universe() -> list[tuple[str, str]]:
    """Every pool the site can show: census ∪ the pools-tab lp dataset ∪
    everything already cached (sidechain-archive chains excluded — their
    fetcher owns those files)."""
    seen: dict[tuple[str, str], int] = {}
    try:
        cen = json.loads((HERE / "data" / "census.json").read_text())["pools"]
        for ch, rows in cen.items():
            for r in rows:
                if isinstance(r, list) and r:
                    seen[(ch, str(r[0]).lower())] = 1
    except Exception:
        pass
    try:
        lp = json.loads((HERE / "data" / "lp.json").read_text())["pools"]
        for p in lp.values():
            seen[(p["chain"], p["pool"].lower())] = 1
    except Exception:
        pass
    for f in POOL_HIST_DIR.glob("*.json"):
        ch, _, a = f.stem.partition("_")
        if a.startswith("0x"):
            seen[(ch, a)] = 1
    return [k for k in seen if k[0] not in SIDE_HIST_CHAINS]


def _ph_warm_sweep() -> tuple[int, int]:
    """Rebuild every universe pool whose record is stale (by fetched_at,
    never mtime) or not yet gap-checked. 6-way, single-flight-safe."""
    POOL_HIST_DIR.mkdir(parents=True, exist_ok=True)
    targets = _ph_universe()
    cutoff = time.time() - POOL_HIST_TTL
    stale = []
    for ch, a in targets:
        f = POOL_HIST_DIR / f"{ch}_{a}.json"
        try:
            c = json.loads(f.read_text())
            if c.get("fetched_at", 0) >= cutoff \
                    and (c.get("gapcheck") or {}).get("at"):
                continue
        except (OSError, ValueError):
            pass
        stale.append((ch, a))
    if stale:
        from concurrent.futures import ThreadPoolExecutor as _TPE
        with _TPE(6) as ex:
            list(ex.map(lambda t: _ph_refresh(*t), stale))
    _PG_MEMO["at"] = 0.0          # re-summarize + pre-warm the memo
    pool_gaps()
    return len(stale), len(targets)


def _ph_startup_sweep() -> None:
    time.sleep(5)               # let the server come up first
    t0 = time.time()
    try:
        n, tot = _ph_warm_sweep()
        print(f"[ui] pool hist startup sweep: warmed {n} of {tot} pools "
              f"in {time.time() - t0:.0f} s", flush=True)
    except Exception as e:
        print(f"[ui] pool hist startup sweep FAILED: {str(e)[:200]}",
              flush=True)


# flagged-pools summary for the pools tab and monitoring (5-min memo).
# Sidechain-archive files carry no upstream gapcheck; they get the two
# local passes read-only (axis + series holes), marked local_only.
# A history file's verdict is kept until the file is rewritten (_PG_FILE):
# a rebuild reads only those, not all ~100 MB of histories every time.
_PG_MEMO: dict = {"at": 0.0, "data": None}
_PG_FILE: dict = {}
_PG_LOCK = threading.Lock()


def _pg_verdict(f: Path, ch: str, a: str):
    """One history file's entry for the summary: (counts as checked, its
    flagged row or None)."""
    try:
        c = json.loads(f.read_text())
    except (OSError, ValueError):
        return False, {"chain": ch, "addr": a, "err": "unreadable"}
    gc = c.get("gapcheck")
    if gc is None:
        axis, holes = _gc_axis(c), _gc_holes(c)
        gc = {"ok": not axis and not holes,
              "axis_missing": len(axis),
              "holes": {k: len(v) for k, v in holes.items()},
              "pct": _gc_pct(c, axis, holes),
              "confirmed": False, "local_only": True}
    if gc.get("ok"):
        return True, None
    return True, {
        "chain": ch, "addr": a,
        "axis_missing": gc.get("axis_missing", 0),
        "holes": gc.get("holes", {}),
        "pct": gc.get("pct", 0),
        "first": gc.get("first"), "last": gc.get("last"),
        "confirmed": bool(gc.get("confirmed")),
        "local_only": bool(gc.get("local_only"))}


def pool_gaps() -> dict:
    if time.time() - _PG_MEMO["at"] < 300 and _PG_MEMO["data"]:
        return _PG_MEMO["data"]
    with _PG_LOCK:
        if time.time() - _PG_MEMO["at"] < 300 and _PG_MEMO["data"]:
            return _PG_MEMO["data"]
        flagged, checked, live = [], 0, set()
        for f in sorted(POOL_HIST_DIR.glob("*.json")):
            ch, _, a = f.stem.partition("_")
            if not a.startswith("0x"):
                continue
            try:
                st = f.stat()
                tag = (st.st_mtime_ns, st.st_size)
            except OSError:
                tag = None
            live.add(f.name)
            memo = _PG_FILE.get(f.name)
            if memo is None or tag is None or memo[0] != tag:
                memo = (tag, _pg_verdict(f, ch, a))
                _PG_FILE[f.name] = memo
            ok, row = memo[1]
            checked += ok
            if row:
                flagged.append(row)
        for name in set(_PG_FILE) - live:
            del _PG_FILE[name]
        out = {"at": int(time.time()), "checked": checked,
               "n_flagged": len(flagged), "flagged": flagged}
        _PG_MEMO.update(at=time.time(), data=out)
        return out



PX_HIST_DIR = HERE / "data" / "px_hist"
PX_HIST_TTL = 6 * 3600
# a research page requests several coins at once; parallel cold builds
# tripped the prices-API rate limit, so upstream crawls are serialised
_PX_LOCK = threading.Lock()


def _px_build(chain: str, addr: str) -> dict:
    """Daily USD close history for one token from the prices API
    (/usd_price/.../history, 300-row cap, oldest-first — same walker as
    the pool history). Timestamps come back as ISO strings here."""
    now = int(time.time())
    start = now - POOL_HIST_DAYS * _PH_DAY

    def rows(a, b):
        time.sleep(0.4)                  # politeness between walk calls
        out = None
        for attempt, wait in ((0, 2), (1, 5), (2, 0)):
            try:
                out = _ph_get(f"/usd_price/{chain}/{addr}/history"
                              f"?interval=day&start={a}&end={b}"
                              ).get("data") or []
                break
            except Exception:
                if attempt == 2:
                    raise
                time.sleep(wait)         # back off over a rate-limit blip
        for r in out:
            ts = r.get("timestamp")
            if isinstance(ts, str):        # "2026-08-18T00:00:00"
                r["timestamp"] = int(datetime.fromisoformat(ts)
                                     .replace(tzinfo=timezone.utc)
                                     .timestamp())
        return out

    # forward-only walk: this endpoint is oldest-first, and a token whose
    # feed starts mid-window would make _ph_walk's chunk touch neither
    # boundary and bail after one call (that bit cbBTC) — so just keep
    # advancing the start past the newest row until now is reached
    px = {}
    lo = start
    for _ in range(16):
        chunk = rows(lo, now)
        if not chunk:
            break
        mx = 0
        for r in chunk:
            ts = int(r["timestamp"])
            mx = max(mx, ts)
            px[ts // _PH_DAY * _PH_DAY] = r.get("price")
        if mx >= now - 2 * _PH_DAY or mx + 1 <= lo:
            break
        lo = mx + 1
    days = sorted(d for d in px if px[d] is not None)
    # a walk that died mid-crawl leaves a series that stops in the past —
    # caching it would freeze a useless window for 6h. treat as failure.
    if days and days[-1] < now - 5 * _PH_DAY:
        raise RuntimeError("incomplete walk (rate-limited?)")
    return {"fetched_at": now, "chain": chain, "address": addr,
            "t": days, "px": [px[d] for d in days]}


def px_hist(chain: str, addr: str) -> dict:
    PX_HIST_DIR.mkdir(parents=True, exist_ok=True)
    f = PX_HIST_DIR / f"{chain}_{addr}.json"
    cached = None
    if f.is_file():
        try:
            cached = json.loads(f.read_text())
        except (OSError, ValueError):
            cached = None
    if cached and cached.get("t") \
            and time.time() - cached.get("fetched_at", 0) < PX_HIST_TTL:
        return cached
    try:
        with _PX_LOCK:
            fresh = _px_build(chain, addr)
        if fresh.get("t"):     # never cache an empty series — retry next hit
            tmp = f.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(fresh))
            os.replace(tmp, f)
        return fresh if fresh.get("t") or not cached else cached
    except Exception as e:
        if cached:            # stale beats broken
            return cached
        return {"error": f"upstream fetch failed: {str(e)[:120]}"}


def _http_json(handler: BaseHTTPRequestHandler, status: int, body: dict):
    payload = json.dumps(body).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(payload)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(payload)


def _http_tagged(handler: BaseHTTPRequestHandler, body: bytes, tag: str,
                 ctype: str = "application/json") -> None:
    """A body built in memory, revalidated like a stored file (_http_file):
    a browser holding the copy with this tag gets a 304."""
    if tag in (handler.headers.get("If-None-Match") or ""):
        handler.send_response(304)
        handler.send_header("ETag", f'"{tag}"')
        handler.send_header("Cache-Control", "no-cache")
        handler.end_headers()
        return
    handler.send_response(200)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("ETag", f'"{tag}"')
    handler.send_header("Cache-Control", "no-cache")
    handler.end_headers()
    handler.wfile.write(body)


def _http_file(handler: BaseHTTPRequestHandler, f: Path,
               ctype: str = "application/json") -> None:
    """A file as stored, revalidated per request: the ETag is the file's
    mtime + size, so a browser holding the current copy gets a 304 (one
    round trip, no body) and a rewritten file is fetched at once. The
    comparison is by substring — the proxy's compression may decorate the
    tag (W/ prefix, -gzip / -zstd suffix)."""
    try:
        st = f.stat()
    except OSError:
        _http_json(handler, 404, {"error": "not built yet — the "
                                           "refresh cycle writes it"})
        return
    tag = f"{st.st_mtime_ns:x}-{st.st_size:x}"
    if tag in (handler.headers.get("If-None-Match") or ""):
        handler.send_response(304)
        handler.send_header("ETag", f'"{tag}"')
        handler.send_header("Cache-Control", "no-cache")
        handler.end_headers()
        return
    body = f.read_bytes()
    handler.send_response(200)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("ETag", f'"{tag}"')
    handler.send_header("Cache-Control", "no-cache")
    handler.end_headers()
    handler.wfile.write(body)


# ---- hourly markets.json refresh -------------------------------------------
# fetch_markets.py is cheap since the Multicall3 rewrite (~19 s, 18 RPC
# requests), so the server re-runs it once per hour, anchored to a fixed
# minute-of-hour ("refreshed hourly at :17"). GET /refresh_status feeds the
# UI's freshness line; fetch_markets writes atomically (tmp + os.replace), so
# /markets never serves a half-written snapshot.
MARKETS_FILE = HERE / "data" / "markets.json"
FETCH_SCRIPT = HERE / "fetchers" / "fetch_markets.py"
REFRESH_EVERY_S = 1800

# Daily collateral candles (fetch_candles.py, Curve prices API). Candles are
# daily, so they refresh once a day, piggybacked on the same scheduler thread
# right after a market refresh (new venues get their series the same cycle).
CANDLES_FILE = HERE / "data" / "candles.json"
CANDLES_SCRIPT = HERE / "fetchers" / "fetch_candles.py"
CANDLES_EVERY_S = 20 * 3600   # "once a day", tolerant of restart jitter

_refresh = {"anchor_min": None, "next_at": None, "running": False,
            "started_at": None, "last_err": None, "last_duration_s": None,
            "candles_at": None, "candles_running": False,
            "candles_last_err": None, "candles_last_duration_s": None}


def _markets_fetched_at():
    try:
        return json.loads(MARKETS_FILE.read_text()).get("fetched_at")
    except Exception:
        return None


_KL_EXCLUDE = {"USDC", "USDE", "PAXG"}   # peg/base feeds, not collaterals


def _kl_sources() -> dict:
    """Collateral series built by fetchers/fetch_binance_klines or
    build_nav_klines (meta carries a `source` field): key 'kl-<name>' ->
    {path, days}. Newest/longest span per name wins."""
    best: dict = {}
    for mf in (HERE / "data").glob("_ref_table_klines_*.meta.json"):
        try:
            m = json.loads(mf.read_text())
        except ValueError:
            continue
        src = str(m.get("source", ""))
        if not (src.startswith("binance:") or src.startswith("nav:")):
            continue
        name = m.get("symbol")
        if not name or name in _KL_EXCLUDE:
            continue
        days = (m["to"] - m["from"]) / 86400
        if name not in best or days > best[name][1]:
            best[name] = (Path(str(mf).replace(".meta.json", ".json")), days)
    return {f"kl-{n}": {"path": p, "days": round(d)}
            for n, (p, d) in best.items()}


def _paired_v2_sources() -> dict:
    """Precomputed v2 market/oracle pairs exported by an external study.

    A paired source preserves a market-specific composed oracle instead of
    asking the browser to synthesize a plain EMA from one price series. The
    metadata owns the two safe, data-directory-local file names and the row
    cadence used to translate human durations into engine row counts.
    """
    out: dict = {}
    for mf in (HERE / "data").glob("_paired_v2_*.meta.json"):
        try:
            m = json.loads(mf.read_text())
            if m.get("format") != "llamma-v2-paired-f64-v1":
                continue
            key = str(m["key"])
            if not key or any(not (c.isalnum() or c in "-_") for c in key):
                continue
            market_name = str(m["market_file"])
            oracle_name = str(m["oracle_file"])
            if (Path(market_name).name != market_name
                    or Path(oracle_name).name != oracle_name):
                continue
            # served names must live in the paired namespace so a meta
            # file can never shadow a built-in /sldl_data entry
            if not (market_name.startswith("_paired_v2_")
                    and oracle_name.startswith("_paired_v2_")):
                continue
            market_path = HERE / "data" / market_name
            oracle_path = HERE / "data" / oracle_name
            if not market_path.is_file() or not oracle_path.is_file():
                continue
            cadence = int(m["cadence_s"])
            if (cadence <= 0 or int(m["n"]) <= 1
                    or int(m["warmup_rows"]) < 0):
                continue
            days = (float(m["to"]) - float(m["from"])) / 86400
        except (KeyError, OSError, TypeError, ValueError):
            continue
        out[key] = {"market_path": market_path,
                    "oracle_path": oracle_path,
                    "days": round(days), "meta": m}
    return out


_PAIRED_CW_CACHE: dict = {}


def _paired_crash_window(key: str, rank: int = 0) -> dict:
    """Crash window cut from a paired v2 dataset, in the exact shape
    fetch_crash_window.build_window returns, so the bad-debt sim can replay
    it like a venue series: the dataset's rank-th worst wick day (deepest
    daily low vs the previous close, distinct events >= 8 days apart)
    +-7 days, as a % path of the window's first close at the dataset's own
    cadence. The dataset's composed oracle rides along over the same rows
    and the same base (oracle_pct_path), so the sim can hand the engine the
    recorded oracle instead of synthesizing an EMA from the price path."""
    import array
    import fetch_crash_window as fcw
    src = _paired_v2_sources()[key]
    m = src["meta"]
    stamp = (src["market_path"].stat().st_mtime_ns,
             src["oracle_path"].stat().st_mtime_ns)
    ck = (key, rank, stamp)
    if ck in _PAIRED_CW_CACHE:
        return _PAIRED_CW_CACHE[ck]

    def rows(path: Path, per: int):
        raw = path.read_bytes()
        n = struct.unpack_from("<Q", raw, 0)[0]
        a = array.array("d")
        a.frombytes(raw[8:8 + n * per * 8])
        return n, a
    n, mk = rows(src["market_path"], 5)          # [t, o, h, l, c] per row
    n_o, orc = rows(src["oracle_path"], 1)       # composed oracle per row
    if n_o != n:
        raise ValueError(f"market rows {n} != oracle rows {n_o}")
    DAY = 86400
    daily: list = []                             # [t_day, o, h, l, c]
    for i in range(n):
        b = i * 5
        d = int(mk[b]) - int(mk[b]) % DAY
        if daily and daily[-1][0] == d:
            r = daily[-1]
            r[2] = max(r[2], mk[b + 2])
            r[3] = min(r[3], mk[b + 3])
            r[4] = mk[b + 4]
        else:
            daily.append([d, mk[b + 1], mk[b + 2], mk[b + 3], mk[b + 4]])
    ws = [w for w in fcw.worst_crash_days(daily, n=3) if w["drop"] < -0.001]
    if rank >= len(ws):
        raise ValueError(f"only {len(ws)} distinct crashes on record")
    w = ws[rank]
    t0 = w["day"] - fcw.LEAD_DAYS * DAY
    t1 = w["day"] + (fcw.TAIL_DAYS + 1) * DAY
    idx = [i for i in range(n) if t0 <= mk[i * 5] < t1]
    if len(idx) < 100:
        raise ValueError(f"dataset window too sparse ({len(idx)} rows)")
    ts0 = mk[idx[0] * 5]
    p0 = mk[idx[0] * 5 + 4]
    lows = min(mk[i * 5 + 4] for i in idx)
    label = str(m.get("label") or key)
    out = {
        "key": key, "rank": rank, "source": "paired-v2",
        "crashes": [{"day_utc": time.strftime("%Y-%m-%d", time.gmtime(x["day"])),
                     "drop": round(x["drop"], 4)} for x in ws],
        "base_symbol": label,
        "cadence_s": int(m["cadence_s"]),
        "dataset_from_utc": time.strftime("%Y-%m-%d", time.gmtime(int(m["from"]))),
        "dataset_to_utc": time.strftime("%Y-%m-%d", time.gmtime(int(m["to"]))),
        "fetched_at": int(time.time()),
        "window_from": t0, "window_to": t1,
        "window_from_utc": time.strftime("%Y-%m-%d %H:%M", time.gmtime(int(ts0))),
        "window_to_utc": time.strftime("%Y-%m-%d %H:%M",
                                       time.gmtime(int(mk[idx[-1] * 5]))),
        "crash_day_utc": time.strftime("%Y-%m-%d", time.gmtime(w["day"])),
        "daily_wick_drop": round(w["drop"], 4),
        "path_min_frac": round(lows / p0, 4),
        "n_points": len(idx),
        # [[seconds_from_window_start, fraction_of_first_close], ...]
        "pct_path": [[int(mk[i * 5] - ts0), round(mk[i * 5 + 4] / p0, 8)]
                     for i in idx],
        # the recorded composed oracle over the same rows, same base
        "oracle_pct_path": [[int(mk[i * 5] - ts0), round(orc[i] / p0, 8)]
                            for i in idx],
    }
    _PAIRED_CW_CACHE[ck] = out
    return out


def _kl_daily() -> None:
    """Daily top-up of the S.L./D.L. price histories (fetchers/
    update_klines.py: Binance API append + incremental NAV rebuild) at
    04:10 local time. Takes _run_lock so a running sweep never sees a
    series swapped under it."""
    while True:
        now = time.time()
        lt = time.localtime(now)
        nxt = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday,
                           4, 10, 0, 0, 0, -1))
        if nxt <= now:
            nxt += 86_400
        time.sleep(nxt - now)
        try:
            with _run_lock:
                p = subprocess.run(
                    [PY, str(HERE / "fetchers" / "update_klines.py")],
                    capture_output=True, text=True, timeout=3600)
            tail = ((p.stdout or "") + (p.stderr or ""))[-1500:]
            print(f"[ui] klines daily update rc={p.returncode}\n{tail}",
                  flush=True)
        except Exception as e:
            print(f"[ui] klines daily update failed: {e}", flush=True)


def _next_hour_at(minute: int, after: float) -> float:
    # anchored to minute-of-hour, stepping by the refresh interval (30 min
    # -> fires at :MM and :MM+30 of every hour)
    lt = time.localtime(after)
    t = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, lt.tm_hour,
                     minute % 30, 0, 0, 0, -1))
    while t <= after:
        t += REFRESH_EVERY_S
    return t


def _do_refresh():
    _refresh.update(running=True, started_at=time.time())
    t0 = time.time()
    try:
        p = subprocess.run([PY, str(FETCH_SCRIPT)],
                           capture_output=True, text=True, timeout=900)
        if p.returncode != 0:
            raise RuntimeError((p.stderr or p.stdout or "").strip()[-300:]
                               or f"exit code {p.returncode}")
        _refresh["last_err"] = None
        print(f"[ui] markets refreshed in {time.time() - t0:.1f} s")
    except Exception as e:
        _refresh["last_err"] = str(e)[:300]
        print(f"[ui] markets refresh FAILED: {_refresh['last_err']}")
    finally:
        _refresh.update(running=False,
                        last_duration_s=round(time.time() - t0, 1))
    # Oracle graph of a newly launched market (data/oracles.json is a one-off
    # scan; --new walks only markets it does not have, nothing otherwise).
    # Before fetch_llm: its exit pools read the vault nodes of that graph.
    try:
        p = subprocess.run([PY, str(HERE / "fetchers" / "fetch_oracles.py"),
                            "--new"],
                           capture_output=True, text=True, timeout=600)
        if p.returncode != 0:
            raise RuntimeError((p.stderr or p.stdout or "").strip()[-200:])
        if "no new markets" not in p.stdout:
            print("[ui] oracle graph: new markets scanned")
    except Exception as e:
        print(f"[ui] oracle graph (new markets) FAILED: {str(e)[:200]}")
    # Bad Debt tab dataset (data/baddebt.json): one multicall position scan
    # over every market, on the same cycle — its own try block, so a failure
    # never takes markets down with it.
    t1 = time.time()
    try:
        p = subprocess.run([PY, str(HERE / "fetchers" / "fetch_cleanup.py")],
                           capture_output=True, text=True, timeout=1800)
        if p.returncode != 0:
            raise RuntimeError((p.stderr or p.stdout or "").strip()[-300:]
                               or f"exit code {p.returncode}")
        print(f"[ui] cleanup refreshed in {time.time() - t1:.1f} s")
    except Exception as e:
        print(f"[ui] cleanup refresh FAILED: {str(e)[:300]}")
    # LP end-user distribution of the flagship pools (event-driven:
    # only event-touched addresses get balance re-reads).
    t3 = time.time()
    try:
        p = subprocess.run([PY, str(HERE / "fetchers" / "fetch_lp.py")],
                           capture_output=True, text=True, timeout=1800)
        if p.returncode != 0:
            raise RuntimeError((p.stderr or p.stdout or "").strip()[-300:]
                               or f"exit code {p.returncode}")
        print(f"[ui] lp holders refreshed in {time.time() - t3:.1f} s")
    except Exception as e:
        print(f"[ui] lp holders refresh FAILED: {str(e)[:300]}")
    # Affected lenders of the bad-debt markets (vault-share Transfer scan,
    # incremental after the first backfill via data/lenders_scan.json).
    t2 = time.time()
    try:
        p = subprocess.run([PY, str(HERE / "fetchers" / "fetch_lenders.py")],
                           capture_output=True, text=True, timeout=1800)
        if p.returncode != 0:
            raise RuntimeError((p.stderr or p.stdout or "").strip()[-300:]
                               or f"exit code {p.returncode}")
        print(f"[ui] lenders refreshed in {time.time() - t2:.1f} s")
    except Exception as e:
        print(f"[ui] lenders refresh FAILED: {str(e)[:300]}")
    # LLM tab dataset (Curve prices API only — snapshots, borrowers; no RPC).
    t4 = time.time()
    try:
        p = subprocess.run([PY, str(HERE / "fetchers" / "fetch_llm.py")],
                           capture_output=True, text=True, timeout=1800)
        if p.returncode != 0:
            raise RuntimeError((p.stderr or p.stdout or "").strip()[-300:]
                               or f"exit code {p.returncode}")
        print(f"[ui] llm refreshed in {time.time() - t4:.1f} s")
    except Exception as e:
        print(f"[ui] llm refresh FAILED: {str(e)[:300]}")
    # Mint Markets and scrvUSD tabs (Curve prices API only, no RPC).
    for script, tmo in (("fetch_mint.py", 900), ("fetch_scrvusd.py", 300),
                        ("fetch_resupply.py", 300)):
        t_ = time.time()
        try:
            p = subprocess.run([PY, str(HERE / "fetchers" / script)],
                               capture_output=True, text=True, timeout=tmo)
            if p.returncode != 0:
                raise RuntimeError((p.stderr or p.stdout or "").strip()[-300:]
                                   or f"exit code {p.returncode}")
            print(f"[ui] {script} refreshed in {time.time() - t_:.1f} s")
        except Exception as e:
            print(f"[ui] {script} FAILED: {str(e)[:300]}")
    # DAO revenue by source (pool admin fees + crvUSD mint interest +
    # LlamaLend V2 admin cut) — prices API + the local llm/markets files.
    t5 = time.time()
    try:
        p = subprocess.run([PY, str(HERE / "fetchers" / "fetch_dao_revenue.py")],
                           capture_output=True, text=True, timeout=600)
        if p.returncode != 0:
            raise RuntimeError((p.stderr or p.stdout or "").strip()[-300:]
                               or f"exit code {p.returncode}")
        print(f"[ui] dao revenue refreshed in {time.time() - t5:.1f} s")
    except Exception as e:
        print(f"[ui] dao revenue refresh FAILED: {str(e)[:300]}")
    # sidechain history: append the new day for prices-API-less chains
    try:
        p = subprocess.run([PY, str(HERE / "fetchers"
                                    / "fetch_sidechain_hist.py")],
                           capture_output=True, text=True, timeout=1200)
        tail = ((p.stdout or "") + (p.stderr or "")).strip().splitlines()
        print(f"[ui] sidechain hist rc={p.returncode} "
              f"{tail[-1][:110] if tail else ''}", flush=True)
    except Exception as e:
        print(f"[ui] sidechain hist FAILED: {str(e)[:200]}", flush=True)
    # implementation map: re-classify pools + re-read every market's
    # monetary policy from its controller (policies can be swapped out —
    # swaps are detected and logged here) + pegkeepers + the YB stack
    try:
        p = subprocess.run([PY, str(HERE / "fetchers" / "fetch_impl_map.py")],
                           capture_output=True, text=True, timeout=600)
        tail = ((p.stdout or "") + (p.stderr or "")).strip().splitlines()
        print(f"[ui] impl map rc={p.returncode} "
              f"{tail[-1] if tail else ''}", flush=True)
        for ln in tail:
            if "POLICY SWAP" in ln:
                print(f"[ui] {ln}", flush=True)
    except Exception as e:
        print(f"[ui] impl map FAILED: {str(e)[:200]}", flush=True)
    # pool-history warm sweep: keep every pool the site can show fresh on
    # disk so /poolhist never fetches upstream during a page visit.
    # Universe = census ∪ lp dataset ∪ cached; staleness judged by each
    # record's own fetched_at (mtime lies after backfill passes) and every
    # rebuild runs the gap triple-check.
    t6 = time.time()
    try:
        n_stale, n_tot = _ph_warm_sweep()
        print(f"[ui] pool hist: warmed {n_stale} of {n_tot} "
              f"pools in {time.time() - t6:.0f} s")
    except Exception as e:
        print(f"[ui] pool hist warm FAILED: {str(e)[:300]}")
    # pools list: the last 24h's DAO revenue, so that no visit waits for it
    try:
        print(f"[ui] rev24: {len(pool_rev24(wait=True)['pools'])} pools")
    except Exception as e:
        print(f"[ui] rev24 FAILED: {str(e)[:300]}")
    # Oracle-graph live values (price/rate/EMA numbers on the LLM flow map)
    # — light multicall pass over the mapped nodes, seconds.
    try:
        p = subprocess.run([PY, str(HERE / "fetchers" / "fetch_oracles.py"),
                            "--values"],
                           capture_output=True, text=True, timeout=300)
        if p.returncode != 0:
            raise RuntimeError((p.stderr or p.stdout or "").strip()[-200:])
        print("[ui] oracle values refreshed")
    except Exception as e:
        print(f"[ui] oracle values FAILED: {str(e)[:200]}")


def _candles_fetched_at():
    try:
        return json.loads(CANDLES_FILE.read_text()).get("fetched_at")
    except Exception:
        return None


def _do_candles():
    _refresh["candles_running"] = True
    t0 = time.time()
    try:
        p = subprocess.run([PY, str(CANDLES_SCRIPT)],
                           capture_output=True, text=True, timeout=1800)
        if p.returncode != 0:
            raise RuntimeError((p.stderr or p.stdout or "").strip()[-300:]
                               or f"exit code {p.returncode}")
        _refresh["candles_last_err"] = None
        _refresh["candles_at"] = _candles_fetched_at() or time.time()
        print(f"[ui] candles refreshed in {time.time() - t0:.1f} s")
        # crash windows for EVERY market follow the daily candles: new
        # markets get theirs, and a series whose worst day moved gets
        # refetched (build_window checks the cached window against the
        # current worst crash day). Network-bound, sequential, ~45 s/series
        # when something actually needs fetching, instant otherwise.
        t1 = time.time()
        q = subprocess.run([PY, str(HERE / "fetchers" / "fetch_crash_window.py"), "--all"],
                           capture_output=True, text=True, timeout=7200)
        tail = (q.stdout or "").strip().splitlines()
        print(f"[ui] crash windows: {tail[-1] if tail else 'no output'} "
              f"({time.time() - t1:.0f} s)")
    except Exception as e:
        _refresh["candles_last_err"] = str(e)[:300]
        # failed attempt still counts for scheduling: retry next cycle, not
        # every 15 s against a down API
        _refresh["candles_at"] = time.time()
        print(f"[ui] candles refresh FAILED: {_refresh['candles_last_err']}")
    finally:
        _refresh["candles_running"] = False
        _refresh["candles_last_duration_s"] = round(time.time() - t0, 1)


def _refresher():
    fetched = _markets_fetched_at()
    now = time.time()
    if fetched is None or now - fetched >= REFRESH_EVERY_S:
        _refresh["anchor_min"] = time.localtime(now).tm_min
        _refresh["next_at"] = now          # stale on boot -> refresh right away
    else:
        _refresh["anchor_min"] = time.localtime(fetched).tm_min
        _refresh["next_at"] = _next_hour_at(_refresh["anchor_min"], now)
    _refresh["candles_at"] = _candles_fetched_at() or 0
    print(f"[ui] markets refresh every 30m (anchor :{_refresh['anchor_min'] % 30:02d})"
          f" (next {time.strftime('%H:%M', time.localtime(_refresh['next_at']))})")
    while True:
        time.sleep(min(15.0, max(0.5, _refresh["next_at"] - time.time())))
        if time.time() >= _refresh["next_at"]:
            _do_refresh()
            _refresh["next_at"] = _next_hour_at(_refresh["anchor_min"],
                                                time.time())
        if time.time() - _refresh["candles_at"] >= CANDLES_EVERY_S:
            _do_candles()


def run_pipeline(params: dict) -> dict:
    """Run one full sim with the given params. Returns per-block rows."""
    tag = uuid.uuid4().hex[:8]
    oracle  = SCRATCH / f"oracle_{tag}.json"
    target  = SCRATCH / f"target_{tag}.json"
    pre     = SCRATCH / f"pre_{tag}.json"
    acct    = SCRATCH / f"acct_{tag}.json"
    art     = SCRATCH / f"art_{tag}.json"
    arb_log = SCRATCH / f"arb_{tag}.json"

    disc = float(params["liquidation_discount_pct"])
    # UI toggle "liq. discount for health-math on crvUSD from S.L.". True =
    # on-chain rule (Controller.vy v1 L1099-1100 scales ALL of get_x_down by
    # 1-discount). False = band-crvUSD counts at par in the liquidation
    # trigger (engine --xpar-health); settlement burns x 1:1 either way.
    # C++ routed engine only.
    discount_x_sl = bool(params.get("discount_x_sl", True))
    ma   = int(params["ma_time_s"])
    cs_start = float(params["crash_start_spot"])
    cs_end   = float(params["crash_end_spot"])
    cs_off   = float(params["crash_start_offset_s"])
    cs_dur   = float(params["crash_duration_s"])
    A_raw    = float(params["A_raw"])
    tvl_usd  = float(params["tvl_usd"])
    soft_liq = bool(params.get("soft_liq", True))
    # Oracle EMA seed == crash-start spot: the UI no longer exposes a
    # separate seed (two prices with one hardcoded to CRV produced three
    # silent mis-scalings). CLI callers can still pass oracle_seed.
    oracle_seed = float(params.get("oracle_seed", cs_start))
    collateral_usd = float(params.get("collateral_usd", 8_000_000))
    debt_usd       = float(params.get("debt_usd", 5_600_000))
    n_bands        = int(params.get("n_bands", single_user.DEFAULT_N))
    loan_disc      = float(params.get("loan_discount_pct", 11.0))
    llamma_A       = int(params.get("llamma_A", single_user.ONCHAIN_A))
    pool_type      = str(params.get("pool_type", "cryptoswap"))
    n_coins        = int(params.get("n_coins", 2))
    ss_A           = float(params.get("ss_A", 500))
    horizon_min    = params.get("horizon_min", None)
    # Per-market LLAMMA parameters. Absent => the reference snapshot's (CRV's)
    # values stand, which is what every market used to get.
    amm_fee_wei    = params.get("amm_fee_wei", None)
    amm_rate_wei   = params.get("amm_rate_wei", None)
    # Live pool state for the liquidation venue (markets.json venue["state"]).
    venue_state    = params.get("venue_state", None)
    # Replay of a real price history instead of the linear start->end ramp:
    # [[t_seconds_from_sim_start, spot], ...]. Routed engine only.
    price_path     = params.get("price_path", None)
    # External oracle series [[t_seconds_from_sim_start, price], ...]
    # replacing the venue-EMA (C++ routed engine only). Generic
    # passthrough like price_path; research drivers build the series.
    oracle_path    = params.get("oracle_path", None)
    if oracle_path is not None:
        try:
            oracle_path = [[float(t), float(v)] for t, v in oracle_path]
            if len(oracle_path) < 1:
                raise ValueError("empty")
        except Exception as e:
            return {"error": f"bad oracle_path: {e}"}
    if pool_type not in ("cryptoswap", "stableswap", "stableswap-ng"):
        return {"error": f"unknown pool_type {pool_type!r}"}
    if price_path is not None:
        try:
            price_path = [[float(t), float(p)] for t, p in price_path]
            if len(price_path) < 2:
                raise ValueError("need at least two points")
        except Exception as e:
            return {"error": f"bad price_path: {e}"}

    # Bad debt = UNBACKED debt. Its measurement basis must NOT move with the
    # parameter being swept: flagging the basis at the swept discount makes a
    # 20% run measure a different quantity than an 8% run (75 flagged users vs
    # 46 on the real book) and inflates high discounts. Sweeping the accounting
    # pass at 100% flags every borrower with debt, so the basis is the whole
    # book at every discount and the discount enters only via settlements.
    market_disc = 100

    # Venue-routed engine (routed_sim.py) is the default: soft-liq arbs route
    # through the venue pool and an external arb bot with per-block capacity
    # maintains the venue against the schedule. legacy=true runs the old
    # C++-sweep pipeline (infinite-depth arb) for comparison.
    legacy = bool(params.get("legacy", False))
    if legacy and params.get("price_path"):
        return {"error": "price_path replay needs the routed engine (legacy=false)"}
    if oracle_path is not None and (legacy
                                    or str(params.get("engine", "")) == "python"):
        return {"error": "oracle_path needs the C++ routed engine"}
    ext_cap = params.get("ext_arb_cap_usd", None)   # None/absent = unlimited
    arb_gas = params.get("arb_gas", None)           # None = routed default

    t0 = time.perf_counter()

    # --- build the single abstracted borrower -------------------------------
    snapshot = SCRATCH / f"snap_{tag}.json"
    # "pin ladder top" (Curve-sim placement): grid re-anchored so the ladder
    # top edge sits a hair above the start price — no grid-phase lottery.
    pinned = bool(params.get("pinned_ladder", False))
    try:
        su_info = single_user.build(collateral_usd, debt_usd, cs_start, oracle_seed,
                                    n_bands, snapshot,
                                    workdir=SCRATCH / f"su_{tag}", verbose=False,
                                    pinned=pinned,
                                    loan_discount_pct=loan_disc, llamma_A=llamma_A,
                                    amm_fee_wei=(int(amm_fee_wei)
                                                 if amm_fee_wei not in (None, "") else None),
                                    amm_rate_wei=(int(amm_rate_wei)
                                                  if amm_rate_wei not in (None, "") else None))
    except Exception as e:
        return {"error": str(e)}

    # Resolve the venue ONCE in Python and hand both engines the same integers,
    # so a real-pool seed can never mean two different pools.
    vstate_file = None
    venue_note = None
    if venue_state:
        try:
            v = venues.venue_from_state(venue_state, int(cs_start * 1e18))
        except Exception as e:
            v, venue_note = None, f"venue state unusable: {e}"
        blob = None
        if isinstance(v, venues.StableswapVenue):
            blob = {"venue_kind": "stableswap", "ng": bool(v.ng),
                    "amp": str(v.amp), "fee": str(v.fee), "offpeg": str(v.offpeg),
                    "bal0": str(v.balances[0]), "bal1": str(v.balances[1]),
                    "rate1": str(v.rates[1])}
        elif isinstance(v, venues.Crypto2StateVenue):
            blob = {"venue_kind": "crypto2", "math": v.math,
                    "balances": [str(x) for x in v.balances],
                    "price_scale": str(v.price_scale), "A": str(v.ANN),
                    "gamma": str(v.gamma), "mid_fee": str(v.mid_fee),
                    "out_fee": str(v.out_fee), "fee_gamma": str(v.fee_gamma),
                    "D": str(v.D)}
        elif isinstance(v, venues.Tri3StateVenue):
            blob = {"venue_kind": "tri3",
                    "balances": [str(x) for x in v.balances],
                    "price_scale": [str(x) for x in v.price_scale],
                    "i_q": v.i_q, "i_b": v.i_b, "q_usd": str(v.q_usd),
                    "A": str(v.ANN), "gamma": str(v.gamma),
                    "mid_fee": str(v.mid_fee), "out_fee": str(v.out_fee),
                    "fee_gamma": str(v.fee_gamma), "D": str(v.D)}
        if blob:
            vstate_file = SCRATCH / f"vstate_{tag}.json"
            vstate_file.write_text(json.dumps(blob))
            venue_note = f"real pool state ({blob['venue_kind']})"
        elif venue_note is None:
            venue_note = "balanced approximation (state not mappable)"

    if not legacy:
        # C++ engine (cpp/build/routed_engine): one step per DT_S seconds over
        # the whole horizon — a 7-day window runs 50,400 steps in ~40 s where
        # the Python engine was pinned to 110. Gas is a fixed base fee.
        # engine="python" forces the (bit-identical, 110-step) Python reference.
        DT_S = 12.0
        horizon_s = float(horizon_min) * 60.0 if horizon_min else \
            (cs_off + cs_dur + 600.0)
        use_python = str(params.get("engine", "")) == "python"
        steps = 110 if use_python else max(2, int(horizon_s // DT_S) + 1)
        chart_rows = 1100
        stride = 1 if steps <= chart_rows else (steps + chart_rows - 1) // chart_rows

        if use_python:
            routed_cmd = [PY, str(ROUTED_SCRIPT),
                          "--snapshot", str(snapshot),
                          "--discount", str(disc),
                          "--tvl-usd", str(tvl_usd),
                          "--A-raw", str(A_raw),
                          "--pool-type", pool_type,
                          "--n-coins", str(n_coins),
                          "--ss-A", str(ss_A),
                          "--crash-start-spot", str(cs_start),
                          "--crash-end-spot", str(cs_end),
                          "--crash-start-offset-s", str(cs_off),
                          "--crash-duration-s", str(cs_dur),
                          *(["--horizon-min", str(float(horizon_min))] if horizon_min else []),
                          "--ma-time-s", str(ma),
                          "--oracle-seed", str(oracle_seed),
                          "--gas-usd", str(GAS_USD),
                          "--out", str(art),
                          "--oracle-out", str(oracle),
                          "--arb-log-out", str(arb_log)]
            if ext_cap is not None and str(ext_cap) != "":
                routed_cmd += ["--ext-arb-cap-usd", str(float(ext_cap))]
        else:
            routed_cmd = [str(CPP_ENGINE),
                          "--snapshot", str(snapshot),
                          "--discount", str(disc),
                          "--tvl-usd", str(tvl_usd),
                          "--A-raw", str(A_raw),
                          "--pool-type", pool_type,
                          "--n-coins", str(n_coins),
                          "--ss-A", str(ss_A),
                          "--crash-start-spot", str(cs_start),
                          "--crash-end-spot", str(cs_end),
                          "--crash-start-offset-s", str(cs_off),
                          "--crash-duration-s", str(cs_dur),
                          "--ma-time-s", str(ma),
                          "--oracle-seed", str(oracle_seed),
                          "--gas-usd", str(GAS_USD),
                          "--steps", str(steps),
                          "--dt-s", str(DT_S),
                          "--chart-rows", str(chart_rows),
                          "--out", str(art),
                          "--oracle-out", str(oracle),
                          "--arb-log-out", str(arb_log),
                          "--progress-out", str(PROGRESS_FILE)]
            try:
                PROGRESS_FILE.write_text(json.dumps({"done": 0, "total": steps}))
            except OSError:
                pass
            if amm_rate_wei not in (None, ""):
                routed_cmd += ["--amm-rate-wei", str(int(amm_rate_wei))]
            if not discount_x_sl:
                routed_cmd += ["--xpar-health", "1"]
            if vstate_file:
                routed_cmd += ["--venue-state", str(vstate_file)]
        if arb_gas is not None and str(arb_gas) != "":
            routed_cmd += ["--arb-gas", str(int(arb_gas))]
        if price_path is not None:
            pp = SCRATCH / f"path_{tag}.json"      # via file: paths blow up argv
            pp.write_text(json.dumps(price_path))
            routed_cmd += ["--price-path", str(pp)]
        if oracle_path is not None:
            op = SCRATCH / f"oraclepath_{tag}.json"
            op.write_text(json.dumps(oracle_path))
            routed_cmd += ["--oracle-path", str(op)]
            venue_note = (venue_note or "") + \
                f" · external oracle path ({oracle_path[0][1]:.6f} -> " \
                f"{oracle_path[-1][1]:.6f})"
        r = subprocess.run(routed_cmd, capture_output=True, text=True)
        try:
            PROGRESS_FILE.unlink()
        except OSError:
            pass
        if r.returncode != 0:
            return {"error": "routed engine failed",
                    "stdout": r.stdout, "stderr": r.stderr}
        t_synth = time.perf_counter() - t0
        rows = json.loads(art.read_text())
        try:
            oracle_series = {k: int(v) / 1e18
                             for k, v in json.loads(oracle.read_text()).items()}
        except Exception:
            oracle_series = {}
        sl = _aggregate_arb_log(arb_log, stride=stride, last_id=steps - 1)
        ext_total = sum(r0.get("extArbUsd") or 0 for r0 in rows)
        for p in (oracle, art, arb_log, snapshot, vstate_file or oracle):
            try:
                p.unlink()
            except FileNotFoundError:
                pass
        return {
            "rows": rows,
            "oracle": oracle_series,
            "borrower": su_info,
            "soft_liq": {"enabled": True, **sl},
            "ext_arb": {"total_usd": round(ext_total)},
            "venue_note": venue_note,
            "timing": {"precompute_s": 0.0, "synth_s": t_synth, "total_s": t_synth},
        }

    build_cmd = [PY, str(BUILD_SCRIPT),
                 "--ma-half-time", str(ma),
                 "--discount", str(disc),
                 "--crash-start-spot", str(cs_start),
                 "--crash-end-spot",   str(cs_end),
                 "--crash-start-offset-s", str(cs_off),
                 "--crash-duration-s",     str(cs_dur),
                 "--oracle-out", str(oracle),
                 "--target-out", str(target),
                 "--precompute-out", str(pre),
                 "--arb-log-out", str(arb_log),
                 "--oracle-seed", str(oracle_seed),
                 "--market-discount", str(market_disc),
                 "--accounting-out", str(acct),
                 "--snapshot", str(snapshot),
                 "--events", str(BLOCKTICKS_FILE)]
    if horizon_min:
        build_cmd += ["--horizon-min", str(float(horizon_min))]
    if not soft_liq:
        build_cmd.append("--no-soft-liq")
    r1 = subprocess.run(build_cmd, capture_output=True, text=True)
    if r1.returncode != 0:
        return {"error": "build_ema_precompute failed",
                "stdout": r1.stdout, "stderr": r1.stderr}
    t_pre = time.perf_counter() - t0

    t1 = time.perf_counter()
    r2 = subprocess.run([PY, str(SYNTH_SCRIPT),
                         "--discount", str(disc),
                         "--tvl-usd", str(tvl_usd),
                         "--A-raw", str(A_raw),
                         "--crash-start-spot", str(cs_start),
                         "--crash-end-spot",   str(cs_end),
                         "--crash-start-offset-s", str(cs_off),
                         "--crash-duration-s",     str(cs_dur),
                         *(["--horizon-min", str(float(horizon_min))] if horizon_min else []),
                         "--pool-type", pool_type,
                         "--n-coins", str(n_coins),
                         "--ss-A", str(ss_A),
                         "--precompute-file", str(pre),
                         "--accounting-file", str(acct),
                         # Whole-book basis => must floor per user, else healthy
                         # borrowers' negative terms cancel real shortfalls.
                         "--accounting-floor",
                         # One large position is never liquidatable in a single
                         # atomic dump; Controller.liquidate_extended lets a
                         # liquidator take profitable slices instead.
                         "--partial-liq",
                         "--out", str(art)],
                        capture_output=True, text=True)
    if r2.returncode != 0:
        return {"error": "synth_bad_debt failed",
                "stdout": r2.stdout, "stderr": r2.stderr}
    t_synth = time.perf_counter() - t1

    rows = json.loads(art.read_text())

    # Per-block oracle (EMA of the crash schedule at the chosen ma_time). This
    # is what LLAMMA prices health against, and it is NOT in the synth rows —
    # it lives in the oracle file the precompute step generated. Read it before
    # the cleanup below deletes it.
    try:
        oracle_series = {k: int(v) / 1e18 for k, v in json.loads(oracle.read_text()).items()}
    except Exception:
        oracle_series = {}

    sl = _aggregate_arb_log(arb_log)

    for p in (oracle, target, pre, acct, art, arb_log, snapshot):
        try: p.unlink()
        except FileNotFoundError: pass
    return {
        "rows": rows,
        "oracle": oracle_series,
        "borrower": su_info,
        "soft_liq": {"enabled": soft_liq, **sl},
        "timing": {"precompute_s": t_pre, "synth_s": t_synth, "total_s": t_pre + t_synth},
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "BadDebtUI/0.1"

    def end_headers(self):
        # Cross-origin isolation so the browser-side sim engines (wasm +
        # pthreads, /wasm/*) get SharedArrayBuffer. Site-wide is safe here:
        # the only cross-origin embeds are jsdelivr token icons (they send
        # CORP: cross-origin) and prices-API fetches (CORS, ACAO: *).
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Embedder-Policy", "require-corp")
        super().end_headers()

    def log_message(self, fmt, *args):
        # Silence default noisy per-request logging; keep errors visible.
        if "code" in fmt or "error" in fmt.lower():
            super().log_message(fmt, *args)

    # page deep links only — must not collide with API routes (/yb is the
    # data endpoint, the page path is /yb_)
    TAB_PATHS = ("home", "sim",
                 "bad-debt", "sldl", "util", "pegkeeper", "yb", "lp",
                 "pools", "llm", "lending-markets", "dao-revenue",
                 "implementations", "impl",
                 "map", "mint-markets", "scrvusd",
                 "resupply",
                 # legacy pre-rename paths still serve the page
                 "bad-debt-sim", "s.l.-d.l.",
                 "high-util", "yb_")

    def do_GET(self):
        # /<tab> deep links (e.g. /yb_, /Pegkeeper) serve the page; the page
        # reads the path and opens that tab. Some labels coincide with API
        # routes (/pegkeeper is also the data endpoint), so only a browser
        # NAVIGATION (Accept: text/html) gets the page — fetch() sends */*
        # and falls through to the API below.
        seg = self.path.split("?")[0].strip("/").lower()
        # tabs may carry state segments (/util/v2/daily-dao-rev); the page
        # reads them. /map/* stays with the bundle handler below.
        head = seg.split("/")[0]
        wants_page = "text/html" in (self.headers.get("Accept") or "")
        # (the Map tab's own link is exactly /map; /map/... is its bundle)
        if self.path.split("?")[0] in ("/", "/index.html") or (
                head in self.TAB_PATHS and wants_page
                and (head != "map" or self.path.split("?")[0] == "/map")):
            _http_file(self, INDEX_HTML, "text/html; charset=utf-8")
            return
        if self.path.startswith("/nlapi/"):
            # new-llamalend tab backend (token lookup, archive sampling, ...)
            import nl_api
            nl_api.handle(self, "GET", _http_json)
            return
        if self.path.startswith("/nl/"):
            # new-llamalend tab frontend: ES modules + css under nl/. Text
            # assets only, never outside the directory.
            rel = self.path.split("?")[0][len("/nl/"):]
            root = (HERE / "nl").resolve()
            f = (root / rel).resolve()
            ctype = {".js": "text/javascript", ".css": "text/css",
                     ".json": "application/json", ".svg": "image/svg+xml",
                     ".md": "text/plain; charset=utf-8"}.get(f.suffix)
            if ctype is None or not str(f).startswith(str(root) + os.sep) \
                    or not f.is_file():
                self.send_response(404); self.end_headers(); return
            body = f.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/map/"):
            # the curve-map bundle (map tab iframe): index.html + its assets
            name = self.path.split("?")[0][len("/map/"):] or "index.html"
            f = (HERE / "map" / name).resolve()
            if not str(f).startswith(str((HERE / "map").resolve())) or not f.is_file():
                self.send_response(404); self.end_headers(); return
            ctype = {".html": "text/html; charset=utf-8", ".json": "application/json",
                     ".png": "image/png", ".js": "text/javascript",
                     ".css": "text/css"}.get(f.suffix, "application/octet-stream")
            body = f.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/wasm/"):
            # the browser-side sim runner: engine modules + JS (fixed
            # whitelist; this must never become a generic file server)
            name = self.path.split("?")[0][len("/wasm/"):]
            if name not in ("ref_model_v1.js", "ref_model_v1.wasm",
                            "ref_model_v2.js", "ref_model_v2.wasm",
                            "sldl_client.js", "sldl_shared.js"):
                self.send_response(404); self.end_headers(); return
            f = HERE / "wasm" / name
            if not f.is_file():
                self.send_response(404); self.end_headers(); return
            body = f.read_bytes()
            if name in ("sldl_client.js", "sldl_shared.js"):
                # the runner JS must revalidate: a stale runner silently
                # mismatches the server's source list. (The engine modules
                # below stay immutable — they only change together with a
                # wasm rebuild, and the page busts them via ?v=wasm_v.)
                st = f.stat()
                tag = f'"{int(st.st_mtime)}-{st.st_size}"'
                if self.headers.get("If-None-Match") == tag:
                    self.send_response(304)
                    self.send_header("ETag", tag)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("ETag", tag)
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(200)
            self.send_header("Content-Type",
                             "application/wasm" if name.endswith(".wasm")
                             else "text/javascript")
            self.send_header("Content-Length", str(len(body)))
            # the page appends ?v=<mtime>, so long immutable caching is safe
            self.send_header("Cache-Control",
                             "public, max-age=31536000, immutable")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/sldl_data/"):
            # packed series for the browser-side sldl runner. ETag-based:
            # the kl bins are rewritten by the daily top-up, so a repeat
            # visitor pays one conditional request, not a 33 MB download.
            name = self.path.split("?")[0][len("/sldl_data/"):]
            files = {"usd_1m.bin": HERE / "data" / "sldl_usd_1m.bin",
                     "usd_hourly.json":
                         HERE / "data" / "_ref_v2" / "crvusd_usd_hourly.json",
                     "zchf_v2_market.bin":
                         HERE / "data" / "sldl_zchf_market.bin",
                     "zchf.bin": HERE / "zchf" / "his_klines.json.bin"}
            for k, v in _kl_sources().items():
                files[f"{k}.bin"] = Path(str(v["path"]) + ".bin")
            for v in _paired_v2_sources().values():
                files[v["meta"]["market_file"]] = v["market_path"]
                files[v["meta"]["oracle_file"]] = v["oracle_path"]
            f = files.get(name)
            if f is None or not f.is_file():
                self.send_response(404); self.end_headers(); return
            st = f.stat()
            tag = f'"{st.st_mtime_ns:x}-{st.st_size:x}"'
            if self.headers.get("If-None-Match") == tag:
                self.send_response(304)
                self.send_header("ETag", tag)
                self.end_headers()
                return
            body = f.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type",
                             "application/json" if name.endswith(".json")
                             else "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("ETag", tag)
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.split("?")[0] in ("/landing_art.png", "/favicon.png"):
            f = HERE / "data" / ("landing_torus.png"
                                 if self.path.startswith("/landing_art")
                                 else "favicon.png")
            if not f.exists():
                self.send_response(404); self.end_headers(); return
            body = f.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "max-age=86400")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/onchain":
            rows = json.loads(ONCHAIN_FILE.read_text())
            trimmed = [{"blockNumber": r["blockNumber"],
                        "date": r["date"],
                        "timestamp": r["timestamp"],
                        "onchain_bad_debt": r["onchain_bad_debt"]} for r in rows]
            _http_json(self, 200, {"rows": trimmed})
            return
        if self.path == "/onchain_sl":
            _http_json(self, 200, onchain_sl())
            return
        if self.path == "/markets":
            # Snapshot written by fetch_markets.py; the server refreshes it
            # hourly (see _refresher) and the write is atomic. As stored,
            # with an ETag: every page asks for it.
            if not MARKETS_FILE.exists():
                _http_json(self, 404, {"error": "run fetchers/fetch_markets.py first"})
                return
            _http_file(self, MARKETS_FILE)
            return
        if self.path == "/oracles":
            # Oracle-graph snapshot from fetch_oracles.py (not auto-refreshed:
            # oracle wiring changes only when the DAO redeploys something).
            f = HERE / "data" / "oracles.json"
            if not f.exists():
                _http_json(self, 404, {"error": "run fetchers/fetch_oracles.py first"})
                return
            _http_file(self, f)
            return
        if self.path == "/tokidx":
            # token symbol -> address and chain for the logos, from the pools
            # list's coins: what every tab needs of that 1.3 MB file
            _http_tagged(self, *lp_tokidx())
            return
        if self.path.startswith("/poolgaps"):
            # gap triple-check summary: every cached pool's verdict,
            # flagged entries listed (5-min memo)
            _http_json(self, 200, pool_gaps())
            return
        if self.path in ("/baddebt", "/lenders", "/lp", "/llm",
                         "/dao_revenue", "/impl", "/mint"):
            # baddebt from fetch_cleanup.py, lenders from
            # fetch_lenders.py, llm from fetch_llm.py — all on the cycle.
            _http_file(self, HERE / "data" / (self.path[1:] + ".json"))
            return
        if self.path == "/sidemetrics":
            _http_json(self, 200, side_metrics())
            return
        if self.path == "/scrvusd_data":
            # scrvUSD tab (fetch_scrvusd.py); the page itself lives at /scrvusd
            _http_file(self, HERE / "data" / "scrvusd.json")
            return
        if self.path == "/resupply_data":
            # Resupply tab (fetch_resupply.py); the page lives at /resupply
            _http_file(self, HERE / "data" / "resupply.json")
            return
        if self.path == "/tvl24":
            # pools list: TVL now and 24 hours before, per pool
            _http_json(self, 200, pool_tvl24())
            return
        if self.path == "/rev24":
            # pools list: DAO revenue of the last 24 hours, per pool
            r24 = pool_rev24()
            _http_json(self, 200, {"at": r24["at"], "pools": r24["pools"]})
            return
        if self.path.startswith("/poolhist"):
            # 2y daily pool history, cached server-side — ?m=chain:0xpool
            q = parse_qs(urlparse(self.path).query)
            key = (q.get("m") or [""])[0].lower()
            ch, _, pa = key.partition(":")
            if not (ch.isalnum() or ch.replace("-", "").isalnum()) \
                    or not pa.startswith("0x") \
                    or not all(c in "0123456789abcdefx" for c in pa):
                _http_json(self, 400, {"error": "bad ?m="})
                return
            h = pool_hist(ch, pa)
            # the last 24 hours, rolling: the page's newest value in the
            # fee / revenue / volume charts (the open day alone is partial)
            d24 = pool_last24(f"{ch}:{pa}")
            if d24:
                h = {**h, "d24": d24}
            # the pool's record of the pools list (name, coins, TVL,
            # holders): a direct link draws from this one call, without
            # waiting for the whole list
            rec = lp_record(f"{ch}:{pa}")
            if rec:
                h = {**h, "lp": rec}
            mis = mispriced(f"{ch}:{pa}")
            if mis:
                # its dollar figures rest on a coin price nothing backs
                # (fetchers/mispriced.py): none of them is shown
                n = len(h.get("t") or [])
                h = {**h, **{k: [None] * n
                             for k in ("tvl", "vol", "fees", "bapr")},
                     "lp": {"label": mis["label"], "chain": ch, "pool": pa,
                            "coins": mis["coins"], "tvl": None}}
                h.pop("d24", None)
            # EMA-time parameters exist only on-chain (the prices API has
            # no field for them) — the impl-map cycle probes them
            try:
                imap = json.loads(
                    (HERE / "data" / "impl_map.json").read_text())
                rec = imap.get("pools", {}).get(f"{ch}:{pa}") or {}
                oc = rec.get("params")
                if oc:
                    h = {**h, "oc": oc}
                    # the history can be hours older than the probe: today's
                    # point takes the probe's value, so a change shows in
                    # the chart as soon as it shows in the table
                    t = h.get("t") or []
                    if t and t[-1] == int(time.time()) // _PH_DAY * _PH_DAY:
                        for k, f in (("maet", "ma_exp_time"),
                                     ("dmat", "D_ma_time")):
                            if h.get(k) and oc.get(f):
                                h[k] = h[k][:-1] + [oc[f]]
                # a two-coin crypto pool's bonding curve, asked of its MATH
                # contract by the impl-map cycle ("stableswap" = an FXSwap build)
                if rec.get("curve"):
                    h = {**h, "curve": rec["curve"]}
            except (OSError, ValueError):
                pass
            _http_json(self, 200, h)
            return
        if self.path.startswith("/pxhist"):
            # 2y daily USD closes for one token, cached — ?t=chain:0xtoken
            q = parse_qs(urlparse(self.path).query)
            key = (q.get("t") or [""])[0].lower()
            ch, _, ta = key.partition(":")
            if not (ch.isalnum() or ch.replace("-", "").isalnum()) \
                    or not ta.startswith("0x") \
                    or not all(c in "0123456789abcdefx" for c in ta):
                _http_json(self, 400, {"error": "bad ?t="})
                return
            _http_json(self, 200, px_hist(ch, ta))
            return
        if self.path.startswith("/llmhist"):
            # per-market daily history arrays (fetch_llm.py) — ?m=chain:ctrl
            q = parse_qs(urlparse(self.path).query)
            key = (q.get("m") or [""])[0].lower()
            ch, _, ctrl = key.partition(":")
            if not (ch.isalnum() and ctrl.startswith("0x")
                    and all(c in "0123456789abcdefx" for c in ctrl)):
                _http_json(self, 400, {"error": "bad ?m="})
                return
            f = HERE / "data" / "llm_hist" / f"{ch}_{ctrl}.json"
            if not f.is_file():
                _http_json(self, 404, {"error": "no history for this market"})
                return
            _http_json(self, 200, json.loads(f.read_text()))
            return
        if self.path.startswith("/minthist"):
            # per-market daily history arrays (fetch_mint.py) — ?m=controller
            q = parse_qs(urlparse(self.path).query)
            ctrl = (q.get("m") or [""])[0].lower()
            if not (ctrl.startswith("0x") and len(ctrl) == 42
                    and all(c in "0123456789abcdefx" for c in ctrl)):
                _http_json(self, 400, {"error": "bad ?m="})
                return
            _http_file(self, HERE / "data" / "mint_hist" / f"{ctrl}.json")
            return
        if self.path == "/impl_index":
            # Implementations tab: one search index over lending markets
            # (LLV1/LLV2 incl every contract address) + census pools +
            # a token-symbol map. Rebuilt only when the source files move.
            global _IMPL_CACHE
            try:
                stamp = tuple(int((HERE / "data" / f).stat().st_mtime)
                              for f in ("llm.json", "markets.json",
                                        "census.json"))
                if (HERE / "data" / "impl_map.json").exists():
                    stamp += (int((HERE / "data" / "impl_map.json")
                                  .stat().st_mtime),)
            except OSError:
                stamp = None
            if _IMPL_CACHE.get("stamp") != stamp or stamp is None:
                try:
                    llm = json.loads(
                        (HERE / "data" / "llm.json").read_text())["markets"]
                    mkts = json.loads(
                        (HERE / "data" / "markets.json").read_text())["groups"]
                    cen = json.loads(
                        (HERE / "data" / "census.json").read_text())["pools"]
                except (OSError, ValueError, KeyError) as e:
                    _http_json(self, 500, {"error": f"index build: {e}"})
                    return
                tokens: dict = {}
                extra = {}      # (chain, controller) -> token info
                for grp, rows in mkts.items():
                    for r in rows:
                        for side in ("collateral", "borrowed"):
                            tk = r.get(side) or {}
                            if tk.get("addr") and tk.get("symbol"):
                                tokens[tk["addr"].lower()] = tk["symbol"]
                        v = r.get("venue") or {}
                        syms = v.get("coins") or []
                        addrs = (v.get("state") or {}).get("coins") or []
                        if len(syms) == len(addrs):
                            for a, s in zip(addrs, syms):
                                tokens.setdefault(a.lower(), s)
                        extra[(r["chain"], r["controller"].lower())] = {
                            "collateral": r.get("collateral"),
                            "borrowed": r.get("borrowed")}
                imap = {}
                try:
                    imap = json.loads(
                        (HERE / "data" / "impl_map.json").read_text())
                except (OSError, ValueError):
                    pass
                ipools = imap.get("pools", {})
                ipol = imap.get("policies", {})
                markets = []
                for key, r in llm.items():
                    e = extra.get((r.get("chain"),
                                   (r.get("controller") or "").lower()), {})
                    row = {k: r.get(k) for k in
                           ("group", "chain", "name", "controller",
                            "amm", "vault", "gauge", "policy",
                            "oracle")} | e
                    pk = f"{r.get('chain')}:{(r.get('controller') or '').lower()}"
                    if pk in ipol:
                        p = ipol[pk]
                        row["policy"] = p.get("policy") or row.get("policy")
                        row["policy_kind"] = p.get("kind")
                        row["policy_verified"] = p.get("verified")
                        if p.get("swaps"):
                            row["policy_swaps"] = p["swaps"]
                    markets.append(row)
                pools = []
                for ch, rows in cen.items():
                    for row in rows:
                        if isinstance(row, list) and row:
                            im = ipools.get(f"{ch}:{row[0].lower()}", {})
                            pools.append({
                                "chain": ch, "addr": row[0],
                                "name": row[1] if len(row) > 1 else "",
                                "tvl": row[2] if len(row) > 2 else None,
                                "coins": row[3] if len(row) > 3 else [],
                                **({"impl": im["impl"],
                                    "verified": im.get("verified", False),
                                    **({"iver": im["version"]}
                                       if im.get("version") else {}),
                                    **({"curve": im["curve"]}
                                       if im.get("curve") else {})}
                                   if im else {})})
                _IMPL_CACHE = {"stamp": stamp,
                               "data": {"markets": markets, "pools": pools,
                                        "tokens": tokens,
                                        "pegkeepers":
                                            imap.get("pegkeepers", []),
                                        "yb": imap.get("yb", {})}}
            _http_json(self, 200, _IMPL_CACHE["data"])
            return
        if self.path == "/sldl_sources":
            # data choices for the S.L./D.L. dropdown, with span so the UI
            # can warn when a series is shorter than a year. "meta" + the
            # "client" block feed the browser-side wasm runner.
            out = []
            try:
                z = json.loads(
                    (HERE / "zchf" / "his_klines.meta.json").read_text())
                out.append({"key": "zchf", "label": "ZCHF",
                            "days": round((z["to"] - z["from"]) / 86400),
                            "meta": z})
            except (OSError, ValueError):
                out.append({"key": "zchf", "label": "ZCHF", "days": None})
            for k, v in sorted(_kl_sources().items()):
                row = {"key": k, "label": k[3:], "days": v["days"]}
                try:
                    row["meta"] = json.loads(Path(
                        str(v["path"]).replace(".json", ".meta.json"))
                        .read_text())
                except (OSError, ValueError):
                    pass
                out.append(row)
            for k, v in sorted(_paired_v2_sources().items()):
                out.append({"key": k,
                            "label": v["meta"].get("label", k),
                            "days": v["days"], "models": ["v2"],
                            "meta": v["meta"]})
            zchf_v2 = HERE / "data" / "sldl_zchf_market.bin"
            client = {"wasm_v": int((HERE / "wasm" / "ref_model_v2.wasm")
                                    .stat().st_mtime)
                      if (HERE / "wasm" / "ref_model_v2.wasm").exists()
                      else None,
                      "zchf_v2": zchf_v2.exists(),
                      "js_v": max(int((HERE / "wasm" / n).stat().st_mtime)
                                  for n in ("sldl_client.js",
                                            "sldl_shared.js")
                                  if (HERE / "wasm" / n).exists())
                      if (HERE / "wasm" / "sldl_client.js").exists()
                      else None}
            if client["zchf_v2"]:
                try:
                    client["zchf_v2_meta"] = json.loads(
                        (HERE / "data" / "sldl_zchf_market.meta.json")
                        .read_text())
                except (OSError, ValueError):
                    client["zchf_v2"] = False
            _http_json(self, 200, {"sources": out, "client": client})
            return
        if self.path == "/sldl_progress":
            # Sweep heartbeat (sweep_sl_dl.py --progress-out) so the tab's
            # circle can FILL with actual progress instead of just spinning.
            try:
                _http_json(self, 200, {"running": True,
                                       **json.loads(SLDL_PROG.read_text())})
            except (OSError, ValueError):
                _http_json(self, 200, {"running": False})
            return
        if self.path == "/validation":
            # classic-vs-grid-refine validation results (validate_screen.py)
            f = HERE / "data" / "validation_screen.json"
            if not f.exists():
                _http_json(self, 404, {"error": "run validate_screen.py first"})
                return
            _http_json(self, 200, json.loads(f.read_text()))
            return
        if self.path == "/validation_duration":
            # adaptive v3 (ref_model --auto) vs exhaustive truth across loan
            # durations (validate_duration.py)
            f = HERE / "data" / "validation_duration.json"
            if not f.exists():
                _http_json(self, 404, {"error": "run validate_duration.py first"})
                return
            _http_json(self, 200, json.loads(f.read_text()))
            return
        if self.path == "/sldl":
            # Last S.L./D.L. reference-table result (sweep_ref_table.py).
            # Only ever written by POST /sldl_run, so serving it stale is
            # fine.
            f = HERE / "data" / "sldl_table.json"
            if not f.exists():
                _http_json(self, 404, {"error": "no sweep yet — hit Run"})
                return
            _http_json(self, 200, json.loads(f.read_text()))
            return
        if self.path == "/progress":
            # How far the running engine has got. Absent file = nothing running.
            try:
                _http_json(self, 200, {"running": True,
                                       **json.loads(PROGRESS_FILE.read_text())})
            except (OSError, ValueError):
                _http_json(self, 200, {"running": False})
            return
        if self.path == "/refresh_status":
            _http_json(self, 200, {
                "now": time.time(),
                "fetched_at": _markets_fetched_at(),
                "running": _refresh["running"],
                "started_at": _refresh["started_at"] if _refresh["running"] else None,
                "next_at": _refresh["next_at"],
                "anchor_min": _refresh["anchor_min"],
                "last_err": _refresh["last_err"],
                "last_duration_s": _refresh["last_duration_s"],
                "candles_fetched_at": _refresh["candles_at"] or None,
                "candles_running": _refresh["candles_running"],
                "candles_last_err": _refresh["candles_last_err"],
            })
            return
        if self.path.startswith("/crashwindow"):
            # Minute-resolution % path of the collateral's worst real crash
            # (fetch_crash_window.py). First call per series fetches ~56 API
            # pages (~20 s) and caches permanently; later calls are instant.
            q = parse_qs(urlparse(self.path).query)
            key = (q.get("key") or [""])[0]
            if not key:
                _http_json(self, 400, {"error": "missing ?key="})
                return
            try:
                rank = max(0, min(2, int((q.get("rank") or ["0"])[0])))
            except ValueError:
                rank = 0
            try:
                if key in _paired_v2_sources():
                    # a paired v2 dataset (S.L./D.L. data menu) as replay
                    # source: cut from the local rows, oracle included
                    _http_json(self, 200, _paired_crash_window(key, rank))
                    return
                import fetch_crash_window
                # what the market lends decides the source (ref_feeds.plan):
                # dollars -> the collateral's own deep feed where one is on
                # disk; anything else keeps the venue ratio
                lent = (q.get("borrowed") or [""])[0][:24] or None
                _http_json(self, 200,
                           fetch_crash_window.build_window(key, rank=rank,
                                                           borrowed=lent))
            except Exception as e:
                _http_json(self, 404, {"error": str(e)})
            return
        if self.path == "/candles":
            # Daily collateral OHLC + vol summary per venue series
            # (fetch_candles.py; refreshed daily by the scheduler thread).
            if not CANDLES_FILE.exists():
                _http_json(self, 404, {"error": "run fetchers/fetch_candles.py first"})
                return
            _http_json(self, 200, json.loads(CANDLES_FILE.read_text()))
            return
        if self.path == "/yb_sink":
            # pyUSD/crvUSD TVL vs what Yield Basis pays it, daily over the
            # last 90 days; stale-while-revalidate like /yb
            if _YB_SINK["data"] is None:
                try:
                    _yb_sink_refresh()
                except Exception as e:
                    _http_json(self, 502, {"error": str(e)[:300]})
                    return
            elif time.time() - _YB_SINK["at"] > YB_SINK_TTL:
                threading.Thread(target=_yb_sink_refresh,
                                 daemon=True).start()
            _http_json(self, 200, _YB_SINK["data"])
            return
        if self.path.startswith("/yb"):
            q = parse_qs(urlparse(self.path).query)
            try:
                days = max(1, min(365, int(q.get("days", ["30"])[0])))
                points = max(20, min(300, int(q.get("points", ["120"])[0])))
            except ValueError:
                days, points = 30, 120
            key = (days, points)
            c = _YB_CACHE.get(key)
            if c is None:
                # first load of this window: nothing to serve, block on it
                try:
                    _yb_refresh(key)
                except Exception as e:
                    _http_json(self, 502, {"error": str(e)[:300]})
                    return
            elif time.time() - c["at"] > YB_TTL_S:
                # stale-while-revalidate: answer with the cached window NOW,
                # refresh it in the background (single-flight per key)
                threading.Thread(target=_yb_refresh, args=(key,),
                                 daemon=True).start()
            _http_json(self, 200, _YB_CACHE[key]["data"])
            return
        if self.path == "/pegkeeper":
            # crvUSD PegKeeper state: keepers from the Curve prices API,
            # ceilings read on-chain (the factory PREMINTS each keeper's
            # allowance, so ceiling = crvUSD.balanceOf(keeper) + debt).
            # Stale-while-revalidate: only the very first call ever blocks;
            # afterwards the cache answers and a daemon thread refreshes.
            now = time.time()
            if _PK_CACHE["data"] is None:
                try:
                    _PK_CACHE["busy"] = True
                    _pk_refresh()
                except Exception as e:
                    _http_json(self, 502, {"error": str(e)[:300]})
                    return
            elif now - _PK_CACHE["at"] > 60 and not _PK_CACHE["busy"]:
                _PK_CACHE["busy"] = True
                threading.Thread(target=_pk_refresh, daemon=True).start()
            _http_json(self, 200, _PK_CACHE["data"])
            return
        if self.path.startswith("/debtcap"):
            # Live max-borrowable so the UI can cap the debt field as soon as
            # collateral / N / loan_discount change, without running a sim.
            q = parse_qs(urlparse(self.path).query)
            def f(k, d):
                try: return float(q.get(k, [d])[0])
                except (TypeError, ValueError): return d
            try:
                _http_json(self, 200, single_user.debt_cap(
                    f("collateral_usd", 8_000_000), f("start_price", 0.6072),
                    int(f("n_bands", single_user.DEFAULT_N)), f("loan_discount_pct", 11.0),
                    oracle_price=f("oracle_seed", f("start_price", 0.6072)),
                    llamma_A=int(f("llamma_A", single_user.ONCHAIN_A))))
            except Exception as e:
                _http_json(self, 400, {"error": str(e)})
            return
        self.send_error(404)

    def do_POST(self):
        if self.path.startswith("/nlapi/"):
            import nl_api
            nl_api.handle(self, "POST", _http_json)
            return
        if self.path == "/sldl_run":
            if not SLDL_SERVER_COMPUTE:
                _http_json(self, 403, {
                    "error": "server-side sweeps are switched off — the "
                             "sim runs in your browser (needs a current, "
                             "cross-origin-isolated browser)"})
                return
            # A×fee sweep (sweep_sl_dl.py). Default 12x12 grid x 3 paths =
            # 12 snapshots + 432 short C++ runs, ~75 s. Grid/paths are UI
            # knobs, clamped here so a typo can't queue an hour of engine
            # runs. Under _run_lock so it never races a sim for CPU.
            length = int(self.headers.get("Content-Length", "0"))
            try:
                p = json.loads(self.rfile.read(length).decode() or "{}")
            except json.JSONDecodeError:
                p = {}

            def num(key, dflt, lo, hi, as_int=False):
                try:
                    v = float(p.get(key, dflt))
                except (TypeError, ValueError):
                    v = dflt
                v = max(lo, min(hi, v))
                return int(round(v)) if as_int else v
            a_lo = num("a_min", 100, 2, 1000, as_int=True)
            a_hi = num("a_max", 180, 2, 1000, as_int=True)
            f_lo = num("fee_min", 0.05, 0.001, 5.0)
            f_hi = num("fee_max", 0.5, 0.001, 5.0)
            grid = num("grid", 10, 2, 16, as_int=True)
            paths = num("paths", 10, 1, 40, as_int=True)
            ma_exp = num("ma_exp_time", 866, 10, 86400)
            # Data sources. The UI offers two:
            #   zchf = the reference-table author's ZCHF/crvUSD 1-min series
            #          (debugging_sldl/zchf_crvusd), file-backed, USD-basis
            #          oracle from his crvUSD/USD aggregator dump
            #   wbtc = WBTC/USDC 1-min candles from TricryptoUSDC over the
            #          last 1.5 years (the Yield Basis WBTC/crvUSD venue the
            #          markets file points at only exists since May 2026).
            #          USDC-quoted -> oracle = EMA of the series itself.
            # Older keys stay accepted for scripts (engine mode + the saved
            # CHF FX 5y file).
            SOURCES = {"wbtc-48h": ("WBTC", 48.0, None),
                       "wbtc-1y": ("WBTC", 8760.0, None),
                       "chf-1y": ("svZCHF", 8760.0, None),
                       "wbtc": ("WBTC", 13140.0, {
                           "chain": "ethereum",
                           "venue": {
                               "pool": "0x7f86bf177dd4f3494b841a37e810a34dd56c829b",
                               "name": "TricryptoUSDC (WBTC/USDC)",
                               "base_addr": "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599",
                               "quote_addr": "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48",
                               "quote_symbol": "USDC"}})}
            source = str(p.get("source", "zchf"))
            if source == "zchf-author":
                source = "zchf"
            FILE_SOURCES = {
                "chf-fx-5y": HERE / "data" / "chf_fx_5y_klines.json",
                "zchf": HERE / "zchf" / "his_klines.json",
            }
            for _k, _v in _kl_sources().items():
                FILE_SOURCES[_k] = _v["path"]
            fx_klines = FILE_SOURCES.get(source)
            coll, span_h, venue_override = SOURCES.get(source,
                                                       SOURCES["wbtc-48h"])
            # mode "table" (default, the UI's only mode) = the reference-table
            # reproduction: llamma-simulator v1 model (C++ port), deep-tail
            # statistic. "engine" = the wei-exact C++ sweep, scripts only.
            mode = str(p.get("mode", "table"))
            if mode not in ("engine", "table"):
                mode = "table"
            if mode == "table":
                # Defaults = the recipe that reproduces the author's ZCHF
                # reference table (4 bands, 2-day loans, worst 0.05%, oracle
                # EMA half-life 1200 s x crvUSD/USD). Samples default 25k:
                # measured 1.6% drift from the 100k recipe on the anchor
                # cells, inside the 100k run's own seed scatter, at 1/4 the
                # runtime (see scratch sldl_ladder: 10k is the edge, below
                # that the tail is <5 loans).
                samples = num("samples", 25_000, 200, 1_000_000,
                              as_int=True)
                bands = num("bands", 4, 1, 50, as_int=True)
                loan_days = num("loan_days", 80 / 1440, 10 / 1440, 14.0)
                tail_pct = num("tail_pct", 0.05, 0.001, 50.0)
                oracle_hl = num("oracle_hl", 1200, 30, 86400)
                oracle_mode = str(p.get("oracle_mode", "usd-basis"))
                if oracle_mode not in ("usd-basis", "pool-ema"):
                    oracle_mode = "usd-basis"
                if source in ("chf-fx-5y", "wbtc"):   # already USD-quoted
                    oracle_mode = "pool-ema"
                cells = grid * grid
                capped = None
                # model: v1 (llamma-simulator, the published reference
                # table) or v2 (llamma-simulator_v2, the ZCHF gov post:
                # on-chain oracle limiter, dyn-fee mult 0.25, hl 3603 s).
                # v2 sources: the author's ZCHF data, or any packed USD
                # kline series (oracle = EMA(mid) with aggregate 1.0).
                model = str(p.get("model", "v1"))
                if model not in ("v1", "v2"):
                    model = "v1"
                # N perturbed price realities, averaged per cell (1 = off);
                # runtime scales ~linearly with N
                realities = num("realities", 1, 1, 100, as_int=True)
                if model == "v2":
                    cmd = [PY, str(HERE / "sweeps" / "sweep_v2_table.py"),
                           "--a-min", str(min(a_lo, a_hi)),
                           "--a-max", str(max(a_lo, a_hi)),
                           "--fee-min", str(min(f_lo, f_hi)),
                           "--fee-max", str(max(f_lo, f_hi)),
                           "--grid", str(grid),
                           "--tail-pct", str(num("tail_pct", 0.05, 0.001, 50.0)),
                           "--range-size", str(num("bands", 4, 1, 50, as_int=True)),
                           "--loan-days", str(num("loan_days", 80 / 1440, 10 / 1440, 14.0)),
                           "--texp", str(num("oracle_hl", 3603, 30, 86400)),
                           "--realities", str(realities),
                           "--progress-out", str(SLDL_PROG)]
                    if source != "zchf":
                        if not (fx_klines and fx_klines.exists()):
                            _http_json(self, 400,
                                       {"error": f"{source}: v2 needs a "
                                                 "file-backed kline series"})
                            return
                        cmd += ["--klines-file", str(fx_klines)]
                    with _run_lock:
                        SLDL_PROG.unlink(missing_ok=True)
                        try:
                            r = subprocess.run(cmd, capture_output=True,
                                               text=True, timeout=7200)
                        finally:
                            SLDL_PROG.unlink(missing_ok=True)
                    if r.returncode != 0:
                        _http_json(self, 500, {"error": r.stderr[-1000:]})
                        return
                    _http_json(self, 200, json.loads(
                        (HERE / "data" / "sldl_table.json").read_text()))
                    return
                # method: "exact" (default) = adaptive v3 exhaustive-tail
                # search, deterministic, the search lengths derived from
                # the loan length (validated 30 min .. 4 d, Validation tab);
                # ~0.2-0.7 s per cell. "classic" = random starts (samples),
                # the original recipe, kept for scripts/comparison.
                method = str(p.get("method", "exact"))
                if method not in ("exact", "classic"):
                    method = "exact"
                if method == "classic":
                    # work ~ cells x samples x loan_days; ~30 s per 100k x
                    # 2d cell on 4 threads -> cap at ~45 min
                    budget = 18_000_000
                    if cells * samples * loan_days > budget:
                        capped = samples
                        samples = max(200, int(budget / (cells * loan_days)))
                cmd = [PY, str(HERE / "sweeps" / "sweep_ref_table.py"),
                       "--realities", str(realities),
                       "--a-min", str(min(a_lo, a_hi)),
                       "--a-max", str(max(a_lo, a_hi)),
                       "--fee-min", str(min(f_lo, f_hi)),
                       "--fee-max", str(max(f_lo, f_hi)),
                       "--grid", str(grid), "--samples", str(samples),
                       "--method", method,
                       "--tail-pct", str(tail_pct),
                       "--range-size", str(bands),
                       "--loan-days", str(loan_days),
                       "--texp", str(oracle_hl),
                       "--oracle-mode", oracle_mode,
                       "--progress-out", str(SLDL_PROG)]
                if fx_klines:
                    if not fx_klines.exists():
                        _http_json(self, 400,
                                   {"error": f"{fx_klines.name} not found "
                                             f"({source} source)"})
                        return
                    cmd += ["--klines-file", str(fx_klines)]
                else:
                    cmd += ["--collateral", coll, "--span-h", str(span_h)]
                    if venue_override:
                        cmd += ["--venue-json", json.dumps(venue_override)]
                with _run_lock:
                    SLDL_PROG.unlink(missing_ok=True)
                    try:
                        r = subprocess.run(cmd, capture_output=True,
                                           text=True, timeout=7200)
                    finally:
                        SLDL_PROG.unlink(missing_ok=True)
                if r.returncode != 0:
                    _http_json(self, 500, {"error": r.stderr[-1000:]})
                    return
                d = json.loads(
                    (HERE / "data" / "sldl_table.json").read_text())
                if capped:
                    d["config"]["samples_capped_from"] = capped
                _http_json(self, 200, d)
                return
            # llamma-simulator parity options (all default to THEIR semantics:
            # pinned placement, random 30-60min windows, wick stepping, no-gas
            # deep-venue arb). "maxltv"/"stepped"/"venue" restore the on-chain
            # study modes.
            placement = str(p.get("placement", "pinned"))
            if placement not in ("pinned", "maxltv"):
                placement = "pinned"
            window_mode = str(p.get("window_mode", "random"))
            if window_mode not in ("random", "stepped"):
                window_mode = "random"
            arb = str(p.get("arb", "their"))
            if arb not in ("their", "venue"):
                arb = "their"
            if fx_klines:
                _http_json(self, 400,
                           {"error": f"{source} is a file-backed series with "
                                     "no market/venue attached — reference "
                                     "table mode only"})
                return
            cmd = [PY, str(HERE / "sweeps" / "sweep_sl_dl.py"),
                   "--a-min", str(min(a_lo, a_hi)), "--a-max", str(max(a_lo, a_hi)),
                   "--fee-min", str(min(f_lo, f_hi)), "--fee-max", str(max(f_lo, f_hi)),
                   "--grid", str(grid), "--paths", str(paths),
                   "--collateral", coll, "--span-h", str(span_h),
                   "--ma-exp-time", str(ma_exp),
                   "--placement", placement,
                   "--window-mode", window_mode,
                   "--arb", arb,
                   "--progress-out", str(SLDL_PROG)]
            if bool(p.get("wick", True)):
                cmd.append("--wick")
            if bool(p.get("add_reverse", False)):
                cmd.append("--add-reverse")
            with _run_lock:
                SLDL_PROG.unlink(missing_ok=True)
                try:
                    r = subprocess.run(cmd, capture_output=True, text=True,
                                       timeout=7200)
                finally:
                    SLDL_PROG.unlink(missing_ok=True)
            if r.returncode != 0:
                _http_json(self, 500, {"error": r.stderr[-1000:]})
                return
            _http_json(self, 200, json.loads((HERE / "data" / "sldl.json").read_text()))
            return
        if self.path != "/run":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length", "0"))
        try:
            params = json.loads(self.rfile.read(length).decode() or "{}")
        except json.JSONDecodeError as e:
            _http_json(self, 400, {"error": f"bad JSON: {e}"})
            return

        with _run_lock:
            result = run_pipeline(params)

        if "error" in result:
            _http_json(self, 500, result)
        else:
            _http_json(self, 200, result)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()

    # THREADED on purpose: a sim now runs for tens of seconds, and a single
    # -threaded server made every other endpoint queue behind it — /debtcap in
    # particular, which the market selector awaits to size the borrower, so
    # picking a market mid-run left collateral/debt/LTV stale. Heavy work is
    # still serialized by _run_lock; only the cheap reads gain concurrency.
    # fetchers spawned by the refresh cycle reach back into this server
    # (px fallback) — tell them which port it is
    os.environ["CURVE_SIM_PORT"] = str(args.port)
    # A page asks for ten or more files at once and the proxy in front opens
    # one connection per request. The default accept queue holds 5: the
    # kernel dropped the rest, and each of those waited out a 1 s retry.
    ThreadingHTTPServer.request_queue_size = 128
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"[ui] serving  http://{args.host}:{args.port}/")
    print(f"[ui] scratch  {SCRATCH}")
    threading.Thread(target=_refresher, daemon=True).start()
    threading.Thread(target=_pk_warm, daemon=True).start()
    threading.Thread(target=_kl_daily, daemon=True).start()
    # one warm+gapcheck sweep right after boot, so a fresh deploy (or a
    # long-stopped server) is page-visit-instant without waiting a cycle
    threading.Thread(target=_ph_startup_sweep, daemon=True).start()

    # pre-warm the yb_ tab's default window so the first click is instant
    def _yb_warm():
        # default window first (the tab opens on it), then the other two so
        # a window switch is served from cache instead of a cold ~25 s
        # sampling pass; the keep-warm loop then owns all three
        for key in ((30, 120), (7, 120), (90, 120)):
            try:
                _yb_refresh(key)
                print(f"[ui] yb_ {key[0]}d window pre-warmed", flush=True)
            except Exception as e:
                print(f"[ui] yb_ pre-warm {key} failed: {str(e)[:120]}",
                      flush=True)
        try:
            _yb_sink_refresh()
            print("[ui] yb_ sink pool pre-warmed", flush=True)
        except Exception as e:
            print(f"[ui] yb_ sink pre-warm failed: {str(e)[:120]}",
                  flush=True)
    threading.Thread(target=_yb_warm, daemon=True).start()
    threading.Thread(target=_yb_keepwarm, daemon=True).start()
    threading.Thread(target=_tvl_snap_loop, daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.shutdown()


if __name__ == "__main__":
    main()
