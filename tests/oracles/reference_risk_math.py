#!/usr/bin/env python3
"""
reference_risk_math.py - independent reference numbers for the
"$100 -> $25,000 risk-management plan" scenarios (CosmicTrading, XAUUSD).

What it is: a TEST ORACLE. CosmicTrading's own risk engine and Monte Carlo
module must reproduce these values (analytic values exactly; Monte Carlo
probabilities within about 3 standard errors). It is not a trading system
and not a forecast.

The three scenarios use the PDF's ASSUMED win rates. Those are hypotheses,
not measured performance. Group G4 shows what the same engine produces when
there is no edge at all.

Run:   python3 reference_risk_math.py               (full run, about a minute)
       python3 reference_risk_math.py --quick       (smoke test)
Writes reference_results.json and reference_tables.md into --out (default: .).
"""
from __future__ import annotations

import argparse
import json
import math
import time
from pathlib import Path

import numpy as np

START = 100.0
TARGETS = (250.0, 500.0, 1000.0, 5000.0, 25000.0)
CHALLENGE_END = 25000.0           # a path stops trading once equity reaches this
DEPLETION_LEVELS = (50.0, 20.0)   # "severe depletion": equity ever at or below these
HORIZON = 2000                    # trades (about 1 year at 8 qualified trades per trading day)

# The PDF's three scenarios: (reward:risk b, ASSUMED win probability p)
SCENARIOS = {
    "Conservative 1:1.5 @ 55%": (1.5, 0.55),
    "Balanced 1:2 @ 50%": (2.0, 0.50),
    "Aggressive 1:3 @ 45%": (3.0, 0.45),
}

# XAUUSD contract assumptions for the realistic case. VERIFY WITH THE BROKER.
OZ_PER_LOT = 100.0        # 1.00 lot = 100 oz -> a $1.00 price move = $1 per 0.01 lot
MIN_LOT = 0.01
SL_DOLLARS = 3.00         # illustrative M1 stop distance in price ($3.00 = 300 points)
COST_DOLLARS = 0.35       # illustrative round trip: spread 0.25 + slippage/commission 0.10
COST_R = COST_DOLLARS / SL_DOLLARS


# ------------------------------------------------------------------ analytic
def eff_rr(b: float, c: float = 0.0) -> float:
    """Effective reward:risk when size is set so that a stop-out INCLUDING costs loses exactly 1R.
    b = TP distance / SL distance; c = round-trip cost / SL distance."""
    return (b - c) / (1.0 + c)


def expectancy_r(p: float, b: float, c: float = 0.0) -> float:
    """Net expectancy per trade in R (R = money lost at the stop, costs included)."""
    return p * eff_rr(b, c) - (1.0 - p)


def breakeven_p(b: float, c: float = 0.0) -> float:
    return (1.0 + c) / (1.0 + b)


def kelly_fraction(p: float, b: float, c: float = 0.0) -> float:
    return p - (1.0 - p) / eff_rr(b, c)


def log_growth(p: float, b: float, f: float, c: float = 0.0) -> float:
    """Expected log-growth of equity per trade when risking fraction f of equity."""
    return p * math.log1p(f * eff_rr(b, c)) + (1.0 - p) * math.log1p(-f)


def trades_to_multiple(p: float, b: float, f: float, multiple: float, c: float = 0.0) -> float:
    """Expected number of trades to grow equity by `multiple` (drift approximation)."""
    g = log_growth(p, b, f, c)
    return math.log(multiple) / g if g > 0 else math.inf


# ------------------------------------------------------------------ streaks
def p_streak_at_least(q: float, k: int, n: int) -> float:
    """Exact P(at least one run of >= k straight losses within n trades); q = loss probability."""
    dist = np.zeros(k)
    dist[0] = 1.0
    absorbed = 0.0
    for _ in range(n):
        absorbed += dist[-1] * q
        new = np.empty(k)
        new[0] = dist.sum() * (1.0 - q)
        new[1:] = dist[:-1] * q
        dist = new
    return float(absorbed)


def median_longest_streak(q: float, n: int) -> int:
    k = 1
    while p_streak_at_least(q, k + 1, n) >= 0.5:
        k += 1
    return k


def dd_after_losses(r: float, k: int) -> float:
    return 1.0 - (1.0 - r) ** k


def recovery_needed(dd: float) -> float:
    return dd / (1.0 - dd)


# ------------------------------------------------------------------ Monte Carlo
def run_mc(p: float, b: float, *, n_paths: int, horizon: int, seed: int, mode: str = "fractional",
           risk: float = 0.01, cost_r: float = 0.0, min_lot_ceiling: float | None = None,
           stop_at: float | None = CHALLENGE_END) -> dict:
    """mode 'fractional': continuous position size (proxy for a cent/micro account).
    mode 'lots': standard XAUUSD contract, 0.01-lot steps, size always rounded DOWN.
                 Below 0.01 lot the signal is skipped, unless min_lot_ceiling is set and a
                 0.01 lot loses <= min_lot_ceiling * equity. A path that can no longer size
                 any trade within policy is 'frozen' (it can never trade again)."""
    rng = np.random.default_rng(seed)
    eq = np.full(n_paths, START)
    peak = eq.copy()
    maxdd = np.zeros(n_paths)
    mineq = eq.copy()
    hit = {T: np.zeros(n_paths, dtype=np.int64) for T in TARGETS}  # 0 = not reached
    done = np.zeros(n_paths, dtype=bool)
    frozen = np.zeros(n_paths, dtype=bool)
    taken = np.zeros(n_paths, dtype=np.int64)
    streak = np.zeros(n_paths, dtype=np.int64)
    maxstreak = np.zeros(n_paths, dtype=np.int64)
    be = eff_rr(b, cost_r)
    unit_loss = MIN_LOT * OZ_PER_LOT * (SL_DOLLARS + COST_DOLLARS)
    unit_win = MIN_LOT * OZ_PER_LOT * (b * SL_DOLLARS - COST_DOLLARS)
    for t in range(1, horizon + 1):
        active = ~(done | frozen)
        if not active.any():
            break
        win = rng.random(n_paths) < p
        if mode == "fractional":
            stake = eq * risk
            pnl = np.where(win, stake * be, -stake)
            trade = active
        elif mode == "lots":
            units = np.floor(eq * risk / unit_loss + 1e-9)
            if min_lot_ceiling is not None:
                allow_min = (units < 1) & (unit_loss <= eq * min_lot_ceiling + 1e-12)
                units = np.where(allow_min, 1.0, units)
            can = units >= 1
            frozen |= active & ~can
            trade = active & can
            pnl = np.where(win, units * unit_win, -units * unit_loss)
        else:
            raise ValueError(mode)
        pnl = np.where(trade, pnl, 0.0)
        eq = eq + pnl
        taken += trade
        streak = np.where(trade, np.where(win, 0, streak + 1), streak)
        np.maximum(maxstreak, streak, out=maxstreak)
        np.maximum(peak, eq, out=peak)
        np.maximum(maxdd, 1.0 - eq / peak, out=maxdd)
        np.minimum(mineq, eq, out=mineq)
        for T in TARGETS:
            hit[T][(hit[T] == 0) & (eq >= T)] = t
        if stop_at is not None:
            done |= eq >= stop_at
    return dict(eq=eq, maxdd=maxdd, mineq=mineq, hit=hit, frozen=frozen, taken=taken,
                maxstreak=maxstreak)


def summarize(res: dict) -> dict:
    n = len(res["eq"])
    s: dict = {}
    for T in TARGETS:
        h = res["hit"][T]
        reached = h > 0
        s[f"p_reach_{int(T)}"] = float(reached.mean())
        times = np.where(reached, h.astype(float), np.inf)
        med = float(np.median(times))
        s[f"median_trades_to_{int(T)}"] = med if math.isfinite(med) else None
    s["equity_p10"], s["equity_p50"], s["equity_p90"] = map(float, np.percentile(res["eq"], [10, 50, 90]))
    s["maxdd_p50"], s["maxdd_p90"], s["maxdd_p99"] = map(float, np.percentile(res["maxdd"], [50, 90, 99]))
    for L in DEPLETION_LEVELS:
        s[f"p_equity_ever_le_{int(L)}"] = float((res["mineq"] <= L).mean())
    s["p_frozen"] = float(res["frozen"].mean())
    s["p_ruin_le50_or_stuck"] = float(((res["mineq"] <= 50.0) | res["frozen"]).mean())
    s["mean_end_equity"] = float(res["eq"].mean())
    s["median_trades_taken"] = float(np.median(res["taken"]))
    s["longest_losing_streak_p50"], s["longest_losing_streak_p90"] = map(
        float, np.percentile(res["maxstreak"], [50, 90]))
    s["n_paths"] = n
    s["worst_case_se_pp"] = 100 * 0.5 / math.sqrt(n)
    return s


# ------------------------------------------------------------------ validation
def binom_sf(w_min: int, n: int, p: float) -> float:
    """P(W >= w_min) for W ~ Binomial(n, p), exact."""
    if w_min <= 0:
        return 1.0
    if w_min > n:
        return 0.0
    return float(sum(math.comb(n, w) * p ** w * (1 - p) ** (n - w) for w in range(w_min, n + 1)))


def validate(n_paths: int, seed: int) -> list[dict]:
    """Independent cross-checks: Monte Carlo engine vs exact formulas."""
    rows = []
    f, n_trades, X = 0.10, 200, 1000.0
    for i, (name, (b, p)) in enumerate(SCENARIOS.items()):
        res = run_mc(p, b, n_paths=n_paths, horizon=n_trades, seed=seed + i, risk=f, stop_at=None)
        up, dn = math.log1p(f * b), math.log1p(-f)
        w_star = math.ceil((math.log(X / START) - n_trades * dn) / (up - dn) - 1e-12)
        exact = binom_sf(w_star, n_trades, p)
        mc = float((res["eq"] >= X - 1e-9).mean())
        se = math.sqrt(max(exact * (1 - exact), 1e-12) / n_paths)
        rows.append(dict(check=f"{name}: P(equity >= $1,000 after 200 trades at 10% risk, no stop)",
                         exact=exact, monte_carlo=mc, z=(mc - exact) / se))
    rng = np.random.default_rng(seed + 99)
    for q, k, n in ((0.50, 8, 500), (0.55, 10, 1000), (0.45, 7, 500)):
        exact = p_streak_at_least(q, k, n)
        hits, total, chunk = 0, 0, 20_000
        while total < n_paths:
            m = min(chunk, n_paths - total)
            losses = rng.random((m, n)) < q
            run = np.zeros(m, dtype=np.int64)
            best = np.zeros(m, dtype=np.int64)
            for j in range(n):
                run = np.where(losses[:, j], run + 1, 0)
                np.maximum(best, run, out=best)
            hits += int((best >= k).sum())
            total += m
        mc = hits / total
        se = math.sqrt(exact * (1 - exact) / total)
        rows.append(dict(check=f"P(>= {k} straight losses within {n} trades | loss rate {q:.0%})",
                         exact=exact, monte_carlo=mc, z=(mc - exact) / se))
    return rows


# ------------------------------------------------------------------ report
def money(x: float) -> str:
    if x >= CHALLENGE_END:
        return "≥$25k"
    if x >= 1000:
        return f"${x:,.0f}"
    return f"${x:,.2f}" if x < 10 else f"${x:,.0f}"


def pct(x: float, d: int = 1) -> str:
    return f"{100 * x:.{d}f}%"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--out", default=".")
    ap.add_argument("--seed", type=int, default=20261206)
    args = ap.parse_args()
    n_paths = 5_000 if args.quick else 50_000
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    results: dict = {"assumptions": dict(start=START, targets=TARGETS, challenge_end=CHALLENGE_END,
                                         horizon_trades=HORIZON, n_paths=n_paths, seed=args.seed,
                                         oz_per_lot=OZ_PER_LOT, min_lot=MIN_LOT, sl_dollars=SL_DOLLARS,
                                         cost_dollars=COST_DOLLARS, cost_r=COST_R)}
    md: list[str] = []

    # A. analytic
    rows = []
    for name, (b, p) in SCENARIOS.items():
        rows.append(dict(
            scenario=name, b=b, p=p, random_walk_hit_rate=1 / (1 + b), assumed_edge_pp=100 * (p - 1 / (1 + b)),
            gross_expectancy_r=expectancy_r(p, b), net_expectancy_r=expectancy_r(p, b, COST_R),
            breakeven_p=breakeven_p(b), breakeven_p_net=breakeven_p(b, COST_R),
            kelly=kelly_fraction(p, b), kelly_net=kelly_fraction(p, b, COST_R),
            log_growth={f"{r:.3f}": log_growth(p, b, r) for r in (0.10, 0.02, 0.01, 0.005)},
            log_growth_net_1pct=log_growth(p, b, 0.01, COST_R),
            trades_to_250x={f"{r:.3f}": trades_to_multiple(p, b, r, 250) for r in (0.10, 0.02, 0.01, 0.005)},
            trades_to_250x_net_1pct=trades_to_multiple(p, b, 0.01, 250, COST_R),
        ))
    results["analytic"] = rows
    md += ["## A. Analytic (PDF scenarios, assumed win rates)", "",
           f"Cost case: round trip ${COST_DOLLARS:.2f} on a ${SL_DOLLARS:.2f} stop = {COST_R:.4f}R.", "",
           "| Scenario | Random-walk hit rate | Assumed edge | Gross E[R] | Net E[R] | Breakeven p (gross / net) "
           "| Full Kelly (gross / net) |",
           "|---|---|---|---|---|---|---|"]
    for r in rows:
        md.append(f"| {r['scenario']} | {pct(r['random_walk_hit_rate'])} | +{r['assumed_edge_pp']:.1f} pp "
                  f"| {r['gross_expectancy_r']:+.4f}R | {r['net_expectancy_r']:+.4f}R "
                  f"| {pct(r['breakeven_p'])} / {pct(r['breakeven_p_net'])} "
                  f"| {pct(r['kelly'])} / {pct(r['kelly_net'])} |")
    md += ["", "| Scenario | log-growth/trade @10% | @2% | @1% | @0.5% | @1% net of cost "
               "| Trades to 250x @10% | @2% | @1% | @0.5% | @1% net |",
           "|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        lg, tt = r["log_growth"], r["trades_to_250x"]
        md.append(f"| {r['scenario']} | {lg['0.100']:.6f} | {lg['0.020']:.6f} | {lg['0.010']:.6f} "
                  f"| {lg['0.005']:.6f} | {r['log_growth_net_1pct']:.6f} | {tt['0.100']:.0f} | {tt['0.020']:.0f} "
                  f"| {tt['0.010']:.0f} | {tt['0.005']:.0f} | {r['trades_to_250x_net_1pct']:.0f} |")

    # B. streaks
    streak_rows = []
    for name, (b, p) in SCENARIOS.items():
        q = 1 - p
        for n in (500, 2000):
            streak_rows.append(dict(scenario=name, loss_rate=q, n_trades=n,
                                    p_at_least={k: p_streak_at_least(q, k, n) for k in (5, 8, 10, 12, 15)},
                                    median_longest=median_longest_streak(q, n)))
    results["losing_streaks"] = streak_rows
    md += ["", "## B. Losing streaks (exact, Markov chain)", "",
           "| Scenario (loss rate) | Trades | P(≥5) | P(≥8) | P(≥10) | P(≥12) | P(≥15) | Median longest streak |",
           "|---|---|---|---|---|---|---|---|"]
    for r in streak_rows:
        pa = r["p_at_least"]
        md.append(f"| {r['scenario']} ({pct(r['loss_rate'], 0)}) | {r['n_trades']} | {pct(pa[5])} | {pct(pa[8])} "
                  f"| {pct(pa[10])} | {pct(pa[12])} | {pct(pa[15])} | {r['median_longest']} |")

    # C. drawdown / recovery
    dd_rows = []
    md += ["", "## C. Drawdown from k straight losses (recovery gain needed in brackets)", "",
           "| Straight losses | Risk 10% | Risk 2% | Risk 1% | Risk 0.5% |", "|---|---|---|---|---|"]
    for k in (5, 8, 10, 12, 15):
        cells = []
        for r_ in (0.10, 0.02, 0.01, 0.005):
            d = dd_after_losses(r_, k)
            dd_rows.append(dict(k=k, risk=r_, drawdown=d, recovery=recovery_needed(d)))
            cells.append(f"{pct(d)} (+{pct(recovery_needed(d))})")
        md.append(f"| {k} | " + " | ".join(cells) + " |")
    results["drawdown_recovery"] = dd_rows

    # D. minimum-lot constraint
    lot_rows = []
    md += ["", f"## D. $100 account, standard XAUUSD contract ({OZ_PER_LOT:.0f} oz/lot, min {MIN_LOT} lot), "
               f"round-trip cost ${COST_DOLLARS:.2f}", "",
           "| Stop distance | Loss at 0.01 lot incl. cost | Risk at $100 | Equity needed for 0.01 lot @1% | @0.5% "
           "| Cost ÷ stop |", "|---|---|---|---|---|---|"]
    for sl in (1.0, 2.0, 3.0, 5.0, 10.0):
        loss = MIN_LOT * OZ_PER_LOT * (sl + COST_DOLLARS)
        lot_rows.append(dict(sl=sl, loss_min_lot=loss, risk_at_100=loss / START, equity_1pct=loss / 0.01,
                             equity_05pct=loss / 0.005, cost_share=COST_DOLLARS / sl))
        md.append(f"| ${sl:.2f} | ${loss:.2f} | {pct(loss / START, 2)} | ${loss / 0.01:,.0f} | ${loss / 0.005:,.0f} "
                  f"| {pct(COST_DOLLARS / sl)} |")
    results["min_lot"] = lot_rows

    # E. Monte Carlo
    runs = []
    for name, (b, p) in SCENARIOS.items():
        runs.append(("G1 PDF reproduction: 10% risk, no costs, continuous size", name, b, p,
                     dict(mode="fractional", risk=0.10)))
    for r_ in (0.02, 0.01, 0.005):
        for name, (b, p) in SCENARIOS.items():
            runs.append((f"G2 Same assumed edges at {r_:.1%} risk, no costs, continuous size", name, b, p,
                         dict(mode="fractional", risk=r_)))
    # Edge stress: keep the same share of the PDF's edge over a random entry (1/(1+b)) for every
    # scenario, so the three settings are stressed fairly (a flat -5 pp would favour 1:3).
    def with_edge(b: float, p: float, share: float) -> float:
        return 1 / (1 + b) + share * (p - 1 / (1 + b))

    for share, label in ((1.0, "full assumed edge"), (0.5, "half the assumed edge")):
        for name, (b, p) in SCENARIOS.items():
            runs.append((f"G3a Cent/micro-account proxy: 1% risk, costs {COST_R:.3f}R, {label}", name, b,
                         with_edge(b, p, share), dict(mode="fractional", risk=0.01, cost_r=COST_R)))
    for share, label in ((1.0, "full assumed edge"), (0.5, "half the assumed edge")):
        for name, (b, p) in SCENARIOS.items():
            runs.append((f"G3b $100 standard contract: 1% policy, 0.01-lot exception up to 5%, "
                         f"${SL_DOLLARS:.0f} stop, ${COST_DOLLARS:.2f} cost, {label}", name, b,
                         with_edge(b, p, share), dict(mode="lots", risk=0.01, min_lot_ceiling=0.05)))
    for name, (b, p) in SCENARIOS.items():
        runs.append((f"G4 No-edge control: win rate = 1/(1+RR), 1% risk, costs {COST_R:.3f}R", name, b,
                     1 / (1 + b), dict(mode="fractional", risk=0.01, cost_r=COST_R)))
    mc_rows = []
    for i, (group, name, b, p, kw) in enumerate(runs):
        res = run_mc(p, b, n_paths=n_paths, horizon=HORIZON, seed=args.seed + 1000 * i, **kw)
        s = summarize(res)
        s.update(group=group, scenario=name, b=b, p=p, **{k: v for k, v in kw.items()})
        mc_rows.append(s)
    results["monte_carlo"] = mc_rows
    md += ["", f"## E. Monte Carlo: {n_paths:,} paths per row, horizon {HORIZON:,} trades, start $100, "
               f"a path stops at $25,000", ""]
    current = None
    for s in mc_rows:
        if s["group"] != current:
            current = s["group"]
            md += ["", f"### {current}", "",
                   "| Scenario | p used | P($250) | P($500) | P($1k) | P($5k) | P($25k) | Median trades to $1k "
                   "| to $25k | End equity P10 / P50 / P90 | Max DD P50 / P90 | P(ever ≤$50) | P(ever ≤$20) "
                   "| P(stuck) | P(≤$50 or stuck) |",
                   "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]

        def mt(v):
            return "—" if v is None else f"{v:,.0f}"

        md.append(f"| {s['scenario']} | {pct(s['p'])} | {pct(s['p_reach_250'])} | {pct(s['p_reach_500'])} "
                  f"| {pct(s['p_reach_1000'])} | {pct(s['p_reach_5000'])} | {pct(s['p_reach_25000'])} "
                  f"| {mt(s['median_trades_to_1000'])} | {mt(s['median_trades_to_25000'])} "
                  f"| {money(s['equity_p10'])} / {money(s['equity_p50'])} / {money(s['equity_p90'])} "
                  f"| {pct(s['maxdd_p50'], 0)} / {pct(s['maxdd_p90'], 0)} "
                  f"| {pct(s['p_equity_ever_le_50'])} | {pct(s['p_equity_ever_le_20'])} | {pct(s['p_frozen'])} "
                  f"| {pct(s['p_ruin_le50_or_stuck'])} |")

    # F. validation
    val = validate(n_paths=max(n_paths, 20_000), seed=args.seed + 777)
    results["validation"] = val
    md += ["", "## F. Validation: Monte Carlo engine vs exact formulas (|z| < 3 passes)", "",
           "| Check | Exact | Monte Carlo | z | Pass |", "|---|---|---|---|---|"]
    for v in val:
        md.append(f"| {v['check']} | {v['exact']:.4f} | {v['monte_carlo']:.4f} | {v['z']:+.2f} "
                  f"| {'yes' if abs(v['z']) < 3 else 'NO'} |")

    results["runtime_seconds"] = time.time() - t0
    (out / "reference_results.json").write_text(json.dumps(results, indent=2, default=float))
    (out / "reference_tables.md").write_text("\n".join(md) + "\n")
    print("\n".join(md))
    print(f"\nruntime {results['runtime_seconds']:.1f}s")


if __name__ == "__main__":
    main()
