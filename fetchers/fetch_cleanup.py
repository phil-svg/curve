#!/usr/bin/env python3
"""fetch_cleanup.py — position scan over EVERY market, all chains, for the
Bad Debt tab:

  data/baddebt.json   Bad Debt: every market (any LTV tier, LLV1 + LLV2, all
                      chains) where some position's debt exceeds its backing
                      (y at the oracle price + soft-liquidated x), with the
                      underwater positions listed. Marking follows the AMM
                      oracle, same convention as the bad-debt-over-time chart.

Pure multicalls — no log scans — so the whole run fits the UI's hourly
refresh cycle: per chain one for every market's n_loans, one for every
loans(i), one for every user_state.

    python3 fetch_cleanup.py
"""
from __future__ import annotations

import json
import math
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE / "pylib"))
from fetch_markets import Rpc, _addr, _num  # noqa: E402
from mq_strict import mq_strict  # noqa: E402

MARKETS = HERE / "data" / "markets.json"
OUT_BAD = HERE / "data" / "baddebt.json"

BAD_MIN_USD = 1.0      # ignore sub-$1 rounding dust


def max_ltv(A, ld, N=4):
    if not A or A < 2 or ld is None:
        return None
    r = (A - 1) / A
    G = A * (1 - r ** N) / (math.sqrt(A / (A - 1)) * N)
    return max(0.0, (1 - ld / 100) * G * (1 - 1 / (2 * A)) * (1 - 1e-4))


def scan_chain(rpc: Rpc, chain: str, ms: list[dict]) -> dict[str, tuple]:
    """controller -> (users, user_state answers) for every market of one
    chain: n_loans, then loans(i), then user_state, each asked for all the
    markets together (a market at a time cost one request per market and
    step). On ethereum a multicall the RPC dropped fails the run, so the
    stored file is kept; before, it read as "no loans" and emptied it."""
    mq = (lambda calls: mq_strict(rpc, calls)) if chain == "ethereum" \
        else rpc.mq
    ctrls = [m["controller"].lower() for m in ms]
    ns = [_num(r) or 0 for r in mq([(c, "n_loans()", None) for c in ctrls])]
    lq = [(c, i) for c, n in zip(ctrls, ns) for i in range(n)]
    rows = mq([(c, "loans(uint256)", i) for c, i in lq]) if lq else []
    users: dict[str, list] = {c: [] for c in ctrls}
    for (c, _), r in zip(lq, rows):
        u = (_addr(r) or "").lower() if r else ""
        if int(u or "0x0", 16):
            users[c].append(u)
    uq = [(c, u) for c in ctrls for u in users[c]]
    st = mq([(c, "user_state(address)", int(u, 16)) for c, u in uq]) \
        if uq else []
    out, i = {}, 0
    for c in ctrls:
        out[c] = (users[c], st[i:i + len(users[c])])
        i += len(users[c])
    return out


def scan_positions(m: dict, users: list, st: list) -> list[dict]:
    """Every open position of one market from its users and their
    user_state. Backing = y at the oracle USD price + x in borrowed USD;
    underwater = debt above backing."""
    cd = m["collateral"]["decimals"]
    bd = m["borrowed"]["decimals"]
    px = m.get("collateral_usd_price") or 0
    b_usd = m.get("borrowed_usd") or 0
    out = []
    for u, r in zip(users, st):
        if not r or len(r) < 2 + 64 * 4:
            continue
        w = [int(r[2:][k * 64:(k + 1) * 64], 16) for k in range(4)]
        y = w[0] / 10 ** cd
        x = w[1] / 10 ** bd
        debt = w[2] / 10 ** bd
        if debt <= 0 and y <= 0 and x <= 0:
            continue
        backing = y * px + x * b_usd
        debt_usd = debt * b_usd
        out.append({
            "addr": u, "y": y, "y_usd": round(y * px, 2),
            "x_usd": round(x * b_usd, 2), "debt_usd": round(debt_usd, 2),
            "backing_usd": round(backing, 2),
            "underwater": debt_usd > backing,
            "shortfall_usd": round(max(0.0, debt_usd - backing), 2),
        })
    return out


def market_head(m: dict, grp: str, ltv) -> dict:
    return {
        "group": grp, "chain": m["chain"],
        "market": f"{m['collateral']['symbol']}/{m['borrowed']['symbol']}",
        "controller": m["controller"].lower(), "amm": m["amm"],
        "max_ltv_pct": round(ltv * 100, 1) if ltv is not None else None,
        "loan_discount_pct": m["loan_discount_pct"],
        "liquidation_discount_pct": m["liquidation_discount_pct"],
        "llamma_A": m["llamma_A"],
        "amm_rate_apr_pct": m.get("amm_rate_apr_pct"),
        "oracle_price": m.get("collateral_usd_price"),
        "tvl_usd": m.get("market_tvl_usd"),
        "debt_usd": m.get("total_debt_usd"),
        "n_loans": m.get("n_loans"),
    }


def main() -> None:
    M = json.loads(MARKETS.read_text())
    rpcs: dict[str, Rpc] = {}
    bad: dict[str, dict] = {}
    t_start = time.time()

    held = [m for grp in ("LLV1", "LLV2") for m in M["groups"][grp]
            if (m.get("collateral_tokens") or 0) > 0
            or (m.get("total_debt") or 0) > 0]
    scans: dict[str, dict] = {}
    for ch in dict.fromkeys(m["chain"] for m in held):
        rpc = rpcs.setdefault(ch, Rpc(ch))
        scans[ch] = scan_chain(rpc, ch, [m for m in held if m["chain"] == ch])
    for grp in ("LLV1", "LLV2"):
        for m in M["groups"][grp]:
            ltv = max_ltv(m["llamma_A"], m["loan_discount_pct"])
            holds = (m.get("collateral_tokens") or 0) > 0 or (m.get("total_debt") or 0) > 0
            if not holds:
                continue                     # empty market, nothing to scan
            positions = scan_positions(
                m, *scans[m["chain"]][m["controller"].lower()])
            key = f"{m['chain']}:{m['controller'].lower()}"
            uw = [p for p in positions if p["underwater"]
                  and p["shortfall_usd"] >= BAD_MIN_USD]
            bad_usd = round(sum(p["shortfall_usd"] for p in uw), 2)
            if uw:
                bad[key] = dict(market_head(m, grp, ltv),
                                bad_debt_usd=bad_usd,
                                n_positions=len(positions),
                                n_underwater=len(uw),
                                worst_shortfall_usd=max(p["shortfall_usd"] for p in uw),
                                underwater=sorted(uw, key=lambda p: -p["shortfall_usd"]))
            if uw:
                print(f"{grp} {m['chain']:<9} "
                      f"{m['collateral']['symbol']}/{m['borrowed']['symbol']:<16} "
                      f"pos={len(positions)} uw={len(uw)} bad=${bad_usd:,.0f}",
                      flush=True)

    stamp = {"fetched_at": int(time.time()),
             "fetched_at_utc": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())}
    payload = dict(stamp, criterion="any position with debt above backing "
                   "(y at oracle price + soft-liq x), marked at the AMM oracle",
                   markets=bad)
    OUT_BAD.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUT_BAD.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=1))
    os.replace(tmp, OUT_BAD)
    total = sum(v["bad_debt_usd"] for v in bad.values())
    print(f"wrote {OUT_BAD} ({len(bad)} markets, "
          f"${total:,.0f} total)  {time.time()-t_start:.0f}s")


if __name__ == "__main__":
    main()
