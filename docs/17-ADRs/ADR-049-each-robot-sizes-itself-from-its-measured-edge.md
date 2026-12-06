# ADR-049: Each robot sizes itself from its measured edge (AdaptiveRisk)

- **Status:** accepted, 2026-12-06 (S137).
- **Context:**
  - Directive v3 of 2026-12-06 (the owner, with a reviewer). Its decision 1: "Replace Robot B's fixed 10 % with AdaptiveRisk on demo (the owner asked that the robot decide its own size)".
  - Robot B (`gold_m1`, model m1-prob-1) has no measured edge (S126):
    - AUC 0.49; the Brier score equals a constant guess;
    - 26.2 % target-first, against a 33.3 % break-even;
    - about −0.19 to −0.21 R a trade before costs.
  - S134 sized it at 10 % of its balance (4 oz at 98.11 USD). Size cannot fix a negative edge; it only speeds the result.
  - Robot A (`gold_trend_buy`) has the only candidate edge: Run 8 trial 24 BUY, +0.177 R, t 2.41, 372 trades.
    - Its regime of calm markets has a positive lower bound; the others do not.
    - Its median stop (11.84 USD an ounce) makes Exness's smallest trade (1 oz) about 12 % of a 100 USD account.

## Decision

1. **`trading/adaptive_risk.py`**: one pure Decimal function, `choose`, used by both robots. It follows Directive v3 §3:
   - `b_net = (b − c) / (1 + c)`.
   - `p` is the calibrated probability, or the one implied by the edge's lower bound: `(1 + lcb) / (1 + b_net)`.
   - A quarter of Kelly, capped at the ceiling, times the governor's multiplier (never above 1).
   - An unproven edge (none, n < 30, or a lower bound ≤ 0) trades the probe.
   - The budget is the smaller of equity × r and the heat left by its open trades.
   - Whole volume steps. Below the broker's minimum it refuses (`REJ_SIZE_BELOW_MIN`), except on a demo when the minimum risks at most `PROBE_MAX`. A trade the formula would not take is never rounded up.
   - Constants per account kind, as v3's table; configuration may lower them and never raise them:

     | | Ceiling | Probe | PROBE_MAX | Heat |
     |---|---|---|---|---|
     | DEMO | 5 % | 0.5 % | 3 % | 10 % |
     | REAL | 2 % | 0 (no trade) | 0 | 3 % |
2. **`gold/edge.py`**: each robot's measured edge, until v3 §5's counterfactual labels exist.
   - **Robot B:** its model's forward outcomes on its own setups, with the one-sided 95 % Wilson bound. On production on 2026-12-06: 596 setups, 28.52 %, −0.144 R, lower bound −0.233 R. Measuring takes 82 to 166 ms, so the value is kept for 10 minutes, off the one-second path.
   - **Robot A:** its tested record for the side. The regime of the stop distance is shrunk toward the side's record (k = 50); the lower bound comes from its t.
3. **`trading/flags.py`**: OFF, SHADOW or ENFORCE per robot rule, changed only by a reviewed release.
   - **Robot B: ENFORCE.** Its size is the smaller of the mandate's amount (10 % of its balance) and its own. At its negative edge that is the probe: 0.5 % is below one ounce, and one ounce (2.00 USD, about 2 %) is within a demo's 3 %. So 1 ounce, not 4.
   - **Robot A: SHADOW.** What it would trade is recorded beside each decision and not used. Under ENFORCE at 100 USD its smallest trade (about 12 %) is over every ceiling, so it would never trade. That waits for the owner's answer on its demo's amount (v3 §12).
4. **Recorded, never hidden:**
   - Each trade's intent carries `adaptive_risk`: mode, branch, quantity, risk, the formula's r, p, Kelly and the reason.
   - The decision's reasons say "SIZE — … its own size: …" or "SHADOW — …".
   - Telegram's /robots says, in words, that Robot B sizes itself and why.

## Consequences

- Robot B keeps learning at the smallest trade, and its money is no longer spent four times faster. If its measured edge becomes proven (n ≥ 30 and a lower bound above 0), its size grows by itself, up to 5 % and never past its mandate.
- **Unchanged:**
  - every limit outside it: the mandate (its 10 % and its day, total and open limits), the risk policy (R05–R08, R19), the broker's rules and the checks;
  - the robots' rules;
  - real accounts (no robot runs on one).
- **Not yet built (Directive v3):**
  - the governor v3 (the streak and drawdown ladder, the breakers);
  - the counterfactual labels at 1:1.5, 1:2 and 1:3, and EdgeStats per regime from them;
  - Robot N;
  - the goal tracker.
- **Tests:**
  - `tests/unit/test_adaptive_risk.py` (9, including 400 Hypothesis cases): never over the ceiling or the heat; an unproven edge gets the probe or nothing; a real account never trades unproven; a smaller multiplier never trades more;
  - `test_robot_b_sets_up_its_own_exness_demo_and_takes_a_setup_there_by_itself` (1 oz on the emulated Exness demo, the recorded choice, /robots).
