"""The owner's choice of Telegram messages (T8, step 5 of the bot's plan of 2026-12-25, ADR-062).

``telegram_alert_prefs`` holds one row for a user who changed something: the kinds of message they
switched off, and their quiet hours as minutes of their own day (from, to; both or neither). No
row means that every message is sent at once. The CHECK allows only the four kinds that may be
switched off: a safety message is none of them, whatever is stored here.

The app role may write rows, never delete one (what was chosen is changed, and each change is in
the audit log). The downgrade drops the table: every message is sent again, the safe side.

Revision ID: 0046_telegram_alerts
Revises: 0045_robots_c_d
Create Date: 2026-12-29
"""

from cosmic.db.sqlsplit import run_script

revision = "0046_telegram_alerts"
down_revision = "0045_robots_c_d"
branch_labels = None
depends_on = None


def upgrade(app_role: str = "cosmic_app") -> None:
    app = '"' + app_role.replace('"', '""') + '"'
    run_script(
        f"""
    CREATE TABLE telegram_alert_prefs (
      user_id uuid PRIMARY KEY REFERENCES users (id),
      muted text[] NOT NULL DEFAULT '{{}}',
      quiet_from smallint,
      quiet_to smallint,
      updated_at timestamptz NOT NULL,
      CONSTRAINT telegram_alert_prefs_muted_check
        CHECK (muted <@ ARRAY['trades','daily_report','race','lessons']::text[]),
      CONSTRAINT telegram_alert_prefs_quiet_check CHECK (
        (quiet_from IS NULL) = (quiet_to IS NULL)
        AND (quiet_from IS NULL OR (
          quiet_from BETWEEN 0 AND 1439 AND quiet_to BETWEEN 0 AND 1439
          AND quiet_from <> quiet_to))
      )
    );
    REVOKE DELETE, TRUNCATE ON telegram_alert_prefs FROM {app};
    """
    )


def downgrade(app_role: str = "cosmic_app") -> None:
    run_script("DROP TABLE telegram_alert_prefs;")
