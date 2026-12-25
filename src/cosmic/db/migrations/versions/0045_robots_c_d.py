"""Robots C and D on their own Exness demos (S151a, the owner's request of 2026-12-22, ADR-061).

Three checks widen, for the demo adapters, the robots' own starts and Robot D's rule:

- ``accounts_adapter_check``: a SANDBOX account may also use ``exness_mt5_demo_4`` (terminal 4's
  bridge, Robot C's own Exness demo) or ``exness_mt5_demo_5`` (terminal 5's, Robot D's). Each
  bridge works only while its own demo is signed in there. A LIVE account still never uses a
  demo adapter (LIVE stays ``binance_spot_live`` only).
- ``robot_starts_robot_check``: the owner's START when ready may be for Robot C or Robot D too.
- ``trading_mandates_risk_pct_check``: up to 10 % a trade for the rule ``gold_trend_d`` (Robot D,
  the owner's 10 % of its balance). Robot C's 2 % fits the 5 % every rule has. This CHECK cannot
  see the account: like ``gold_m1``'s 10 % and ``gold_trend_buy``'s 30 %, it allows the rule on
  any account that may hold a mandate. Confining ``gold_trend_d`` to the SANDBOX account on
  ``exness_mt5_demo_5`` is its grant code's job (S151c, refused anywhere else, with a test); no
  code grants it yet (``mandates`` refuses every rule outside ``AUTO_RULES``).

Nothing uses them until terminals 4 and 5 are set up and C's and D's own setups run. The
downgrade refuses while such an account, start or mandate is saved.

Revision ID: 0045_robots_c_d
Revises: 0044_offsite_copy
Create Date: 2026-12-25
"""

from cosmic.db.sqlsplit import run_script

revision = "0045_robots_c_d"
down_revision = "0044_offsite_copy"
branch_labels = None
depends_on = None


def upgrade(app_role: str = "cosmic_app") -> None:
    run_script(
        """
    ALTER TABLE accounts DROP CONSTRAINT accounts_adapter_check;
    ALTER TABLE accounts ADD CONSTRAINT accounts_adapter_check CHECK (
      (kind = 'PAPER' AND broker_adapter = 'paper')
      OR (kind = 'SANDBOX'
          AND broker_adapter IN ('binance_spot_testnet','hfm_mt5_demo','hfm_mt5_demo_2',
                                 'exness_mt5_demo','exness_mt5_demo_1','exness_mt5_demo_2',
                                 'exness_mt5_demo_4','exness_mt5_demo_5'))
      OR (kind = 'LIVE' AND broker_adapter = 'binance_spot_live')
    );
    ALTER TABLE robot_starts DROP CONSTRAINT robot_starts_robot_check;
    ALTER TABLE robot_starts ADD CONSTRAINT robot_starts_robot_check
      CHECK (robot IN ('ROBOT_A','ROBOT_B','ROBOT_C','ROBOT_D'));
    ALTER TABLE trading_mandates DROP CONSTRAINT trading_mandates_risk_pct_check;
    ALTER TABLE trading_mandates ADD CONSTRAINT trading_mandates_risk_pct_check CHECK (
      risk_pct IS NULL OR (
        risk_pct >= 0.1
        AND (
          risk_pct <= 5
          OR (strategy_key = 'gold_daily' AND risk_pct <= 15)
          OR (strategy_key = 'gold_trend_buy' AND risk_pct <= 30)
          OR (strategy_key = 'gold_m1' AND risk_pct <= 10)
          OR (strategy_key = 'gold_trend_d' AND risk_pct <= 10)
        )
      )
    );
    """
    )


def downgrade(app_role: str = "cosmic_app") -> None:
    run_script(
        """
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM accounts
                 WHERE broker_adapter IN ('exness_mt5_demo_4','exness_mt5_demo_5')) THEN
        RAISE EXCEPTION 'Robot C''s or Robot D''s Exness demo has an account: 0045 is not undone';
      END IF;
      IF EXISTS (SELECT 1 FROM robot_starts WHERE robot IN ('ROBOT_C','ROBOT_D')) THEN
        RAISE EXCEPTION 'a START when ready of Robot C or Robot D is saved: 0045 is not undone';
      END IF;
      IF EXISTS (SELECT 1 FROM trading_mandates WHERE strategy_key = 'gold_trend_d' AND risk_pct > 5) THEN
        RAISE EXCEPTION 'a Robot D mandate risks more than 5 percent: 0045 is not undone';
      END IF;
    END $$;
    ALTER TABLE trading_mandates DROP CONSTRAINT trading_mandates_risk_pct_check;
    ALTER TABLE trading_mandates ADD CONSTRAINT trading_mandates_risk_pct_check CHECK (
      risk_pct IS NULL OR (
        risk_pct >= 0.1
        AND (
          risk_pct <= 5
          OR (strategy_key = 'gold_daily' AND risk_pct <= 15)
          OR (strategy_key = 'gold_trend_buy' AND risk_pct <= 30)
          OR (strategy_key = 'gold_m1' AND risk_pct <= 10)
        )
      )
    );
    ALTER TABLE robot_starts DROP CONSTRAINT robot_starts_robot_check;
    ALTER TABLE robot_starts ADD CONSTRAINT robot_starts_robot_check
      CHECK (robot IN ('ROBOT_A','ROBOT_B'));
    ALTER TABLE accounts DROP CONSTRAINT accounts_adapter_check;
    ALTER TABLE accounts ADD CONSTRAINT accounts_adapter_check CHECK (
      (kind = 'PAPER' AND broker_adapter = 'paper')
      OR (kind = 'SANDBOX'
          AND broker_adapter IN ('binance_spot_testnet','hfm_mt5_demo','hfm_mt5_demo_2',
                                 'exness_mt5_demo','exness_mt5_demo_1','exness_mt5_demo_2'))
      OR (kind = 'LIVE' AND broker_adapter = 'binance_spot_live')
    );
    """
    )
