"""Reliability (S141e, the owner's request of 2026-12-11): the outside watchdog's address, kept
sealed, and the samples that warn well before a long-run limit runs out.

- ``ops_watchdog``: the owner's ping address at an outside watchdog (Healthchecks.io), typed by
  them in the portal with their code. Encrypted at once (``core.sealing``, bound to its row) and
  never shown again but its last four characters. One in use at a time; a replaced or removed one
  keeps its record (the app cannot delete it). The worker writes on the row in use when it last
  pinged, when the watchdog was last told of a failure, and its last error (no address).
- ``ops_samples``: one value per measure and time: the disk's bytes used and its size, the
  database's size, and the expiry dates read or entered (domain, certificate, access token), as
  Unix seconds. The trend of the disk warns long before it is full. The app may delete samples
  older than a year, never change one.

The downgrade drops both tables: the samples are measurements, and the owner pastes the
watchdog's address again after an upgrade.

Revision ID: 0043_reliability
Revises: 0042_robot_b_risk
Create Date: 2026-12-11
"""

from cosmic.db.sqlsplit import run_script

revision = "0043_reliability"
down_revision = "0042_robot_b_risk"
branch_labels = None
depends_on = None

MEASURES = (
    "disk_used_bytes",
    "disk_total_bytes",
    "database_bytes",
    "domain_expires_at",
    "certificate_expires_at",
    "access_token_expires_at",
)


def upgrade(app_role: str = "cosmic_app") -> None:
    app = '"' + app_role.replace('"', '""') + '"'
    measures = ", ".join(f"'{m}'" for m in MEASURES)
    run_script(
        f"""
    CREATE TABLE ops_watchdog (
      id uuid PRIMARY KEY,
      nonce bytea NOT NULL,
      ciphertext bytea NOT NULL,
      last4 text NOT NULL CHECK (length(last4) BETWEEN 1 AND 4),
      set_at timestamptz NOT NULL,
      set_by uuid NOT NULL REFERENCES users (id),
      removed_at timestamptz,
      removed_by uuid REFERENCES users (id),
      last_ping_at timestamptz,
      last_fail_at timestamptz,
      last_error text CHECK (last_error IS NULL OR length(last_error) <= 300),
      CHECK ((removed_at IS NULL) = (removed_by IS NULL))
    );
    CREATE UNIQUE INDEX ops_watchdog_one_in_use ON ops_watchdog ((true)) WHERE removed_at IS NULL;
    CREATE TABLE ops_samples (
      what text NOT NULL CHECK (what IN ({measures})),
      taken_at timestamptz NOT NULL,
      value numeric(38,18) NOT NULL CHECK (value >= 0),
      PRIMARY KEY (what, taken_at)
    );
    REVOKE DELETE, TRUNCATE ON ops_watchdog FROM {app};
    REVOKE UPDATE, TRUNCATE ON ops_samples FROM {app};
    """
    )


def downgrade(app_role: str = "cosmic_app") -> None:
    run_script(
        """
    DROP TABLE ops_samples;
    DROP TABLE ops_watchdog;
    """
    )
