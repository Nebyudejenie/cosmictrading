"""Our risk math against the reviewer's independent oracle, ``reference_risk_math.py`` (numpy,
kept byte for byte as received on 2026-12-06), as Reply #1 asked: run in CI.

Tolerances (Directive v2): analytic 1e-9; Monte Carlo within 3 standard errors at 50,000 paths or
more; medians within 2 % or 3 trades. Floats here are statistics of the oracle, not money."""

from __future__ import annotations

import hashlib
import importlib.util
import math
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from types import ModuleType

import numpy as np
import pytest

from cosmic.manual import challenge
from cosmic.trading import adaptive_risk
from cosmic.trading.adaptive_risk import EdgeStats, Kind

HERE = Path(__file__).parent
ORACLE = HERE / "reference_risk_math.py"
SHA256 = "536c69865b7aeae4"  # its first 16 hex characters, as received


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("reference_risk_math", ORACLE)
    assert spec is not None and spec.loader is not None
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


ref = _load()
COUNTS = {0.55: (11, 9), 0.50: (1, 1), 0.45: (9, 11)}  # wins and losses giving each p exactly
CASES = [(b, p, c) for b, p in ref.SCENARIOS.values() for c in (0.0, ref.COST_R)]


def test_the_oracle_is_the_reviewers_file_unchanged() -> None:
    assert hashlib.sha256(ORACLE.read_bytes()).hexdigest().startswith(SHA256)


def _c(c: float) -> Decimal:
    return Decimal("0.35") / 3 if c else Decimal(0)  # COST_DOLLARS / SL_DOLLARS


@pytest.mark.parametrize(("b", "p", "c"), CASES)
def test_adaptive_risk_s_kelly_is_the_oracle_s(b: float, p: float, c: float) -> None:
    stop, entry = Decimal("3.00"), Decimal(4200)
    got = adaptive_risk.choose(
        kind=Kind.DEMO,
        equity=Decimal(100),
        entry=entry,
        stop=entry - stop,
        take_profit=entry + Decimal(str(b)) * stop,
        cost_per_unit=Decimal("0.35") if c else Decimal(0),
        step=Decimal("0.01"),
        minimum=Decimal("0.01"),
        open_risk=Decimal(0),
        edge=EdgeStats(100, Decimal("0.5"), Decimal("0.2")),
        p_cal=Decimal(str(p)),
    )
    assert got.kelly is not None
    assert abs(float(got.kelly) - ref.kelly_fraction(p, b, c)) < 1e-9


@pytest.mark.parametrize(("b", "p", "c"), CASES)
def test_many_outcome_kelly_is_the_two_outcome_formula(b: float, p: float, c: float) -> None:
    b_net = (Decimal(str(b)) - _c(c)) / (1 + _c(c))
    assert abs(float(b_net) - ref.eff_rr(b, c)) < 1e-12
    wins, losses = COUNTS[p]
    got = adaptive_risk.kelly_outcomes([(b_net, wins), (Decimal(-1), losses)])
    assert abs(float(got) - ref.kelly_fraction(p, b, c)) < 1e-9


@pytest.mark.parametrize(("b", "p", "c"), CASES)
def test_kelly_on_the_lower_bound_moves_every_outcome_down_alike(
    b: float, p: float, c: float
) -> None:
    """Shifted so the mean is the bound: two outcomes a and -l, so f* = p / l - (1 - p) / a."""
    b_net = (Decimal(str(b)) - _c(c)) / (1 + _c(c))
    wins, losses = COUNTS[p]
    mean = (b_net * wins - losses) / (wins + losses)
    bound = mean / 4
    d = mean - bound
    got = adaptive_risk.kelly_outcomes([(b_net, wins), (Decimal(-1), losses)], bound)
    a, lose = float(b_net - d), float(1 + d)
    assert abs(float(got) - (p / lose - (1 - p) / a)) < 1e-9


def test_no_edge_no_bet_and_no_loss_all_in() -> None:
    assert adaptive_risk.kelly_outcomes([(Decimal(2), 1), (Decimal(-1), 2)]) == 0
    assert adaptive_risk.kelly_outcomes([(Decimal(2), 3), (Decimal(-1), 1)], Decimal(0)) == 0
    assert adaptive_risk.kelly_outcomes([]) == 0
    assert adaptive_risk.kelly_outcomes([(Decimal("0.5"), 3), (Decimal(0), 1)]) == 1


def test_many_outcome_kelly_maximises_the_mean_log_growth() -> None:
    """Robot A's kind of record: its target, its stop and its timed exits of many sizes."""
    rs = [(Decimal("1.9"), 30), (Decimal(-1), 55), (Decimal("0.4"), 9), (Decimal("-0.3"), 6)]
    f = adaptive_risk.kelly_outcomes(rs)
    n = sum(k for _, k in rs)

    def g(x: float) -> float:
        return sum(k * math.log1p(x * float(r)) for r, k in rs) / n

    assert 0 < f < 1
    assert g(float(f)) >= g(float(f) - 1e-4) and g(float(f)) >= g(float(f) + 1e-4)


def test_the_oracle_s_engine_agrees_with_its_exact_formulas() -> None:
    for row in ref.validate(n_paths=50_000, seed=20261206):
        assert abs(row["z"]) <= 3, row


def test_our_plan_simulation_matches_the_oracle_s_monte_carlo() -> None:
    """The owner's PDF plan (10 % a trade, 1:2 at an assumed 50 %) simulated by Manual Trading's
    ``challenge.simulate`` and by the oracle."""
    b, p = ref.SCENARIOS["Balanced 1:2 @ 50%"]
    res = ref.run_mc(p, b, n_paths=50_000, horizon=400, seed=11, risk=0.10, stop_at=25_000.0)
    hit = res["hit"][25_000.0]
    ours = challenge.simulate(p, b, roadmap=114, runs=20_000, cap=400, seed=7)
    for share, mine in (
        (float(((hit > 0) & (hit <= 114)).mean()), ours.within_roadmap),
        (float((hit > 0).mean()), ours.reached),
    ):
        se = math.sqrt(share * (1 - share) * (1 / 50_000 + 1 / 20_000))
        assert abs(mine - share) <= 3 * se
    median = float(np.median(np.where(hit > 0, hit.astype(float), np.inf)))
    assert ours.typical_trades is not None
    assert abs(ours.typical_trades - median) <= max(3, 0.02 * median)
    worst = float(np.median(res["maxdd"]))
    assert abs(-ours.median_worst_drawdown - worst) <= 0.02 * worst


def test_the_oracle_runs_and_writes_its_tables(tmp_path: Path) -> None:
    done = subprocess.run(  # this interpreter, the oracle's fixed path
        [sys.executable, str(ORACLE), "--quick", "--out", str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    assert (tmp_path / "reference_tables.md").stat().st_size > 0
    assert (tmp_path / "reference_results.json").stat().st_size > 0
