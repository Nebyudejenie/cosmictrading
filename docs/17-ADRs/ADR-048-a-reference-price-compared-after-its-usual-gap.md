# ADR-048: A reference market's price is compared after its usual gap (R10)

- **Status:** accepted, 2026-12-05 (S135).
- **Context:**
  - R10 refuses a trade when its market's price and an independent second price differ by more than the policy's `max_cross_source_deviation_bps` (50, that is 0.5 %).
  - Since the robots left HFM (ADR-046), Exness's gold has no second gold price. Its comparison is with its reference market (`REFERENCE_PAIRS`): Binance's PAXG/USDT, a gold-backed coin priced in Tether, which does not sit on gold's price.
  - Production, read-only, 2026-11-30 to 2026-12-04: PAXG minus Exness's gold, by 4-hour median.
    - 11-30 to 12-02: −10 to −24 bps.
    - 12-03: −25 to −39 bps.
    - 12-04: −36 to −58 bps; from 16:00 UTC, 96 to 99 % of the minutes beyond −50.
  - On 2026-12-04, 15:11 to 21:18 UTC, R10 refused all 20 of Robot B's setups ("venues differ by 56 to 74 bps").
  - The gap moved slowly, over days. It was not a wrong price.
  - The owner was offered three choices: compare with the usual gap, allow 1 %, or keep the check as it is. They chose "compare to its usual gap".

## Decision

1. **The usual gap** (`market/usual_gap.py`) is the median of (reference − market) ÷ market.
   - It is taken over their most recent 1,440 shared minutes within 7 days, from each side's stored quotes as minute means. A weekend has no shared minutes, so Monday's open is compared with Friday's gap.
   - With fewer than 120 shared minutes there is no usual gap, and the comparison is raw, as before.
   - It is held to at most 150 bps either way. A reference further than that is never taken as usual, so it is still refused.
2. **R10's comparison** (`md.cross_source_deviation`, with the instrument's venue, as `context_builder` asks for it):
   - A reference market's price is divided by (1 + its usual gap) before the venues are compared.
   - A second venue of the same pair is never corrected, and neither is a simulated last resort.
   - The limit (50 bps) is unchanged. It now applies to a change from the usual gap.
   - A refusal says "venues differ by X bps beyond the reference's usual gap of Y bps (limit 50)".
   - Pages that compare without a venue (the market page, research, the workforce) keep the raw figure.
3. **Measured off the one-second path.**
   - A measurement takes 90 to 170 ms on production.
   - The worker measures every tradable market against its references every 5 minutes (`market.usual_gaps`; 30 s past the boundary, S132).
   - The checks read the kept value. A value older than 30 minutes is measured again where it is needed.

## Consequences

- With the gap of 2026-12-04 (usual −43.5 bps over the last day), Friday evening's −58 bps is a change of about 15 bps and passes. A coin or a price that jumps more than 0.5 % from its usual place is still refused.
- A slow drift is followed by design. A reference that drifts more than 1.5 % from gold is not followed.
- No policy value, limit or other check changed. Robot A and Robot B are otherwise unchanged.
- Tests:
  - `test_a_reference_markets_usual_gap_is_taken_off_before_comparing`;
  - `test_too_few_shared_minutes_are_compared_as_before`;
  - `test_a_reference_too_far_from_its_market_is_never_taken_as_usual`;
  - `test_the_worker_keeps_the_usual_gaps_so_the_checks_never_measure_them`;
  - `test_r10_says_when_a_reference_was_compared_after_its_usual_gap`.
