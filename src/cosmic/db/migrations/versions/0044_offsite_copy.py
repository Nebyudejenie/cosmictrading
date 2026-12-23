"""The off-site backup copy and Telegram's patient retries (S141e2, the owner's decisions of
2026-12-22 and 2026-12-23).

- ``notifications.tried_at``: when a message was last tried. A failed Telegram message is tried
  again later and later (six tries over about 12 minutes) before it is marked FAILED, so a short
  internet drop delays a message instead of losing it.
- ``ops_offsite_keys``: the owner's Backblaze B2 application key, typed by them in the portal
  with their code, checked with B2 and sealed at once (``core.sealing``, bound to its row); only
  the last four characters of its key ID are shown again. One in use at a time; a replaced or
  removed one keeps its record. The app may only mark a key removed.
- ``ops_offsite_copies``: one line per try: the key test at save, each daily upload of a
  backup set, each monthly read-back. Append-only (a trigger refuses any change), no secret in
  it (B2's error code and status, never its answer's body).
- ``ops_watchdog`` (the independent review of S141e, P3): the app may change only the columns
  ``remove`` and ``tick`` write, never the sealed address or when and by whom it was set.
- On both kept-key tables a removed row stays removed (a trigger; the review of S141e2): its
  removal can be neither undone nor rewritten, so an old key or address never comes back.

The downgrade drops the two new tables (the owner types the key again after an upgrade) and
the column, and gives the app its whole UPDATE on ``ops_watchdog`` back.

Revision ID: 0044_offsite_copy
Revises: 0043_reliability
Create Date: 2026-12-23
"""

from cosmic.db.sqlsplit import run_script

revision = "0044_offsite_copy"
down_revision = "0043_reliability"
branch_labels = None
depends_on = None

WATCHDOG_CHANGES = "removed_at, removed_by, last_ping_at, last_fail_at, last_error"


def upgrade(app_role: str = "cosmic_app") -> None:
    app = '"' + app_role.replace('"', '""') + '"'
    run_script(
        f"""
    ALTER TABLE notifications ADD COLUMN tried_at timestamptz;
    CREATE TABLE ops_offsite_keys (
      id uuid PRIMARY KEY,
      nonce bytea NOT NULL,
      ciphertext bytea NOT NULL,
      last4 text NOT NULL CHECK (length(last4) BETWEEN 1 AND 4),
      bucket_id text NOT NULL CHECK (length(bucket_id) BETWEEN 1 AND 100),
      bucket_name text NOT NULL CHECK (length(bucket_name) BETWEEN 1 AND 100),
      capabilities text[] NOT NULL,
      set_at timestamptz NOT NULL,
      set_by uuid NOT NULL REFERENCES users (id),
      removed_at timestamptz,
      removed_by uuid REFERENCES users (id),
      CHECK ((removed_at IS NULL) = (removed_by IS NULL))
    );
    CREATE UNIQUE INDEX ops_offsite_keys_one_in_use ON ops_offsite_keys ((true))
      WHERE removed_at IS NULL;
    CREATE TABLE ops_offsite_copies (
      id uuid PRIMARY KEY,
      key_id uuid NOT NULL REFERENCES ops_offsite_keys (id),
      kind text NOT NULL CHECK (kind IN ('TEST', 'UPLOAD', 'VERIFY')),
      stem text CHECK (stem IS NULL OR stem ~ '^cosmic-[0-9]{{8}}T[0-9]{{6}}Z$'),
      at timestamptz NOT NULL,
      ok boolean NOT NULL,
      bytes bigint CHECK (bytes IS NULL OR bytes >= 0),
      stored_bytes bigint CHECK (stored_bytes IS NULL OR stored_bytes >= 0),
      retain_until timestamptz,
      seconds numeric(38,18) CHECK (seconds IS NULL OR seconds >= 0),
      error text CHECK (error IS NULL OR length(error) <= 300),
      CHECK (ok OR error IS NOT NULL),
      CHECK (kind = 'TEST' OR stem IS NOT NULL)
    );
    CREATE INDEX ops_offsite_copies_kind_at ON ops_offsite_copies (kind, at);
    CREATE FUNCTION ops_offsite_copies_sealed() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION 'the off-site copy log is append-only';
    END $$;
    CREATE TRIGGER ops_offsite_copies_sealed BEFORE UPDATE OR DELETE ON ops_offsite_copies
      FOR EACH ROW EXECUTE FUNCTION ops_offsite_copies_sealed();
    CREATE FUNCTION ops_removed_stays() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF OLD.removed_at IS NOT NULL AND (NEW.removed_at IS DISTINCT FROM OLD.removed_at
            OR NEW.removed_by IS DISTINCT FROM OLD.removed_by) THEN
            RAISE EXCEPTION 'a removed key stays removed';
        END IF;
        RETURN NEW;
    END $$;
    CREATE TRIGGER ops_offsite_keys_removed_stays BEFORE UPDATE ON ops_offsite_keys
      FOR EACH ROW EXECUTE FUNCTION ops_removed_stays();
    CREATE TRIGGER ops_watchdog_removed_stays BEFORE UPDATE ON ops_watchdog
      FOR EACH ROW EXECUTE FUNCTION ops_removed_stays();
    REVOKE UPDATE, DELETE, TRUNCATE ON ops_offsite_keys FROM {app};
    GRANT UPDATE (removed_at, removed_by) ON ops_offsite_keys TO {app};
    REVOKE UPDATE, DELETE, TRUNCATE ON ops_offsite_copies FROM {app};
    REVOKE UPDATE ON ops_watchdog FROM {app};
    GRANT UPDATE ({WATCHDOG_CHANGES}) ON ops_watchdog TO {app};
    """
    )


def downgrade(app_role: str = "cosmic_app") -> None:
    app = '"' + app_role.replace('"', '""') + '"'
    run_script(
        f"""
    REVOKE UPDATE ({WATCHDOG_CHANGES}) ON ops_watchdog FROM {app};
    GRANT UPDATE ON ops_watchdog TO {app};
    DROP TRIGGER ops_watchdog_removed_stays ON ops_watchdog;
    DROP TABLE ops_offsite_copies;
    DROP FUNCTION ops_offsite_copies_sealed();
    DROP TABLE ops_offsite_keys;
    DROP FUNCTION ops_removed_stays();
    ALTER TABLE notifications DROP COLUMN tried_at;
    """
    )
