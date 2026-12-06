# ADR-051: Exness only; HFM's code dormant behind one switch

- **Status:** accepted, 2026-12-06 (S139).
- **Context:**
  - The owner's decision of 2026-12-06, "EXNESS ONLY": CosmicTrading uses one broker, Exness. Nothing they see may say HFM: pages, Telegram, reports, job names, settings, page titles, the user guide. The HFM code stays, dormant behind one switch (off), so that no test breaks and the history stays readable. HFM jobs must not run; HFM accounts stay disabled.
  - Since S125 (ADR-046) both robots trade their own Exness demos, and gold's market data is Exness's. The HFM demo accounts were disabled then. But much shared code still said "HFM": the robots' engine (`gold/hfm_demo`), the MT5 bridge adapter used for every terminal, the reconciliation's advice and the Broker Connections texts. The home page and the gold page also kept HFM sections, and the menu kept an "HFM demo" page.

## Decision

1. **One switch, `core/exness_only.HFM`, off.** It is read at each use (`exness_only.hfm()`) and changes only by a reviewed release. A release can never enable the HFM accounts themselves: they stay `DISABLED` in the database. While it is off:
   - **The worker** serves no HFM bridge (`mt5_bridge.served()`), so nothing is asked of HFM's terminals. It schedules no HFM job: `gold.hfm_deep_history` (HFM's older candles for the lab) is not scheduled, and the daily robot on the second HFM demo (`gold/daily`) never decides.
   - **Pages:** the "HFM demo" page and the HFM test trade answer 404, and the menu has no link to them. The home page's HFM account section and the gold page's HFM demo and daily robot cards are not built. The HFM mode of the simulation is refused. The HFM readiness section of Go-live is hidden, and so is the HFM Cent comparison of the rehearsal page.
   - **Broker Connections** lists no HFM account, terminal or server, and refuses a new HFM account ("CosmicTrading uses Exness only").
   - **Names of HFM are kept out of sight** (`exness_only.hidden`; terminal 3's bridge `hfm-real`, the owner's real Exness, is never hidden): the paper accounts `hfm-sim` and `rehearsal-hfm-cent-100` (idle: no active run, no trade ever), the HFM instruments, venues and data sources. Their records are kept as they are.
   - **The HFM Cent rehearsal** is neither renewed nor shown (`trading/rehearsal.rehearsals()`).
2. **The words the owner reads say Exness, or the broker:**
   - every message of the code the Exness robots share (226 strings: the robots' reasons, the bridge adapter's refusals, the reconciliation's advice, the protection alerts, Broker Connections, the reports);
   - the templates (the cockpit names each robot's own broker), and the user guide.
   - Where code turns HFM's text into Exness's (`venue_terms`), HFM's own text is kept, so Exness's still says Exness.
   - The job that reads Exness's candles is renamed `gold.candle_history`. Its old name still runs a run already queued.
3. **Proof, `tests/trading/test_exness_only.py`.** In production's world (Robot B moved from its HFM demo, now disabled, Robot A on its own demo, a signal traded), the test signs in as the owner and opens every page the dashboard's links reach. It also sends every Telegram command, and reads every message the robots sent and the daily, weekly and monthly reports. It counts "HFM" in what a reader meets (words, titles, labels): 434 times in 63 places before, 0 after. History (the audit trail, alerts already sent) keeps its words and is counted apart. `tests/unit/test_hfm_dormant.py` tests the switch itself.
4. **The tests of HFM's code** run it switched on (`tests/conftest.py`). Tests marked `hfm_dormant` run it off, as the product ships.

## Consequences

- The owner meets Exness only. HFM's code, accounts, records and history stay as they were, behind the switch.
- **Kept, not shown:** the dormant HFM modules (`reporting/hfm_home`, `trading/hfm_ready`, `trading/hfm_test_trade`, `gold/daily`), the HFM data-source names, migrations and the administrator's command line still say HFM. The ADRs and the implementation record keep their history.
- **Unchanged:** the bridge names on the Windows computer (`hfm-real` is terminal 3's bridge, holding the owner's real Exness account read-only; the pages call it "Terminal 3 · real · read-only"). Internal module and adapter names also stay as they are. Renaming them would touch the bridge computer's configuration, so they wait for a reviewed change of their own.
- No trading behaviour changes for either robot. No real account is traded, and no live order path is added.
