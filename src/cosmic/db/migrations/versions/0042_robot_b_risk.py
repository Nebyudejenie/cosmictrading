"""Robot B's own demo: 10 % of its balance a trade (S134, the owner's choice of 2026-12-04).

The owner asked that Robot B "take 10 % of the balance for each trade" on its own Exness demo
(virtual money), chosen after the numbers were put before them: at its stop of 2.00 an ounce,
10 % of about 100 USD is 4 to 5 ounces a trade. Every other mandate keeps its ceiling (5 %, or
15 % for the daily gold robot, or 30 % for Robot A).

- ``trading_mandates.risk_pct`` may be up to 10 % for the rule ``gold_m1`` too. A mandate lives
  on a simulated or demo account only (the database refuses any other, 0011), and this rule is
  granted only on Robot B's own demo account (checked when it is granted).

The downgrade refuses while a ``gold_m1`` mandate above 5 % exists.

Revision ID: 0042_robot_b_risk
Revises: 0041_robots_on_exness
Create Date: 2026-12-04
"""

from cosmic.db.sqlsplit import run_script

revision = "0042_robot_b_risk"
down_revision = "0041_robots_on_exness"
branch_labels = None
depends_on = None


def upgrade(app_role: str = "cosmic_app") -> None:
    run_script(
        """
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
    """
    )


def downgrade(app_role: str = "cosmic_app") -> None:
    run_script(
        """
    DO $$
    BEGIN
      IF EXISTS (
        SELECT 1 FROM trading_mandates WHERE strategy_key = 'gold_m1' AND risk_pct > 5
      ) THEN
        RAISE EXCEPTION 'a Robot B mandate risks more than 5 percent; the schema before 0042 cannot hold it';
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
        )
      )
    );
    """
    )
