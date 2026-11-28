"""Both robots on their own Exness demos (S125, the owner's directive of 2026-11-28, ADR-046).

Two checks widen, and only for demo accounts and the robots' own starts:

- ``accounts_adapter_check``: a SANDBOX account may use ``exness_mt5_demo_1`` (terminal 1's
  bridge, Robot B's own Exness demo) or ``exness_mt5_demo_2`` (terminal 2's, Robot A's). Each
  bridge works only while its own demo is signed in there. A LIVE account still never uses a
  demo adapter.
- ``robot_starts_robot_check``: the owner's START when ready may be for Robot B too, not only
  Robot A (each robot's own demo sets itself up, then starts once with their approval).

The downgrade refuses while such an account or a Robot B start is saved.

Revision ID: 0041_robots_on_exness
Revises: 0040_exness_demo
Create Date: 2026-11-28
"""

from cosmic.db.sqlsplit import run_script

revision = "0041_robots_on_exness"
down_revision = "0040_exness_demo"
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
                                 'exness_mt5_demo','exness_mt5_demo_1','exness_mt5_demo_2'))
      OR (kind = 'LIVE' AND broker_adapter = 'binance_spot_live')
    );
    ALTER TABLE robot_starts DROP CONSTRAINT robot_starts_robot_check;
    ALTER TABLE robot_starts ADD CONSTRAINT robot_starts_robot_check
      CHECK (robot IN ('ROBOT_A','ROBOT_B'));
    """
    )


def downgrade(app_role: str = "cosmic_app") -> None:
    run_script(
        """
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM accounts
                 WHERE broker_adapter IN ('exness_mt5_demo_1','exness_mt5_demo_2')) THEN
        RAISE EXCEPTION 'a robot''s Exness demo has an account: 0041 is not undone';
      END IF;
      IF EXISTS (SELECT 1 FROM robot_starts WHERE robot = 'ROBOT_B') THEN
        RAISE EXCEPTION 'a START when ready of Robot B is saved: 0041 is not undone';
      END IF;
    END $$;
    ALTER TABLE robot_starts DROP CONSTRAINT robot_starts_robot_check;
    ALTER TABLE robot_starts ADD CONSTRAINT robot_starts_robot_check
      CHECK (robot IN ('ROBOT_A'));
    ALTER TABLE accounts DROP CONSTRAINT accounts_adapter_check;
    ALTER TABLE accounts ADD CONSTRAINT accounts_adapter_check CHECK (
      (kind = 'PAPER' AND broker_adapter = 'paper')
      OR (kind = 'SANDBOX'
          AND broker_adapter IN ('binance_spot_testnet','hfm_mt5_demo','hfm_mt5_demo_2',
                                 'exness_mt5_demo'))
      OR (kind = 'LIVE' AND broker_adapter = 'binance_spot_live')
    );
    """
    )
