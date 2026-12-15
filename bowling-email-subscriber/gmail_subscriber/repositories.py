from __future__ import annotations

import logging
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import psycopg

from config import GmailSettings

STATE_FILE = Path(__file__).resolve().parents[1] / "gmail-history.sqlite3"
SCHEMA_LOCK_ID = 724938202
logger = logging.getLogger(__name__)


class DatabaseUnavailable(Exception):
    """Raised when the configured database cannot be reached after retries."""


def _connect_sqlite(path) -> sqlite3.Connection:
    """Open the local SQLite state file, hardened for a long-lived process.

    WAL lets the push handler enqueue while the worker drains without
    blocking on a writer lock; busy_timeout absorbs the remaining
    contention instead of raising "database is locked"; synchronous=NORMAL
    is the standard WAL durability/speed tradeoff (a power loss can lose
    the last transactions but cannot corrupt the database).
    """
    connection = sqlite3.connect(path, timeout=30)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA busy_timeout=30000")
    connection.execute("PRAGMA synchronous=NORMAL")
    return connection


def _connect_postgres(url: str):
    last_error: Exception | None = None
    for attempt in range(4):
        try:
            return psycopg.connect(url, connect_timeout=15)
        except psycopg.OperationalError as exc:
            last_error = exc
            wait = 2**attempt
            logger.warning(
                "Database connect attempt %d failed; retrying in %ds: %s",
                attempt + 1,
                wait,
                exc,
            )
            time.sleep(wait)
    raise DatabaseUnavailable(
        f"Could not connect to the database after 4 attempts: {last_error}"
    ) from last_error


class MailboxRepository:
    def __init__(self, connection: Any, reconnect: Any = None) -> None:
        self.connection = connection
        self._reconnect = reconnect

    def create_tables(self) -> None:
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS mailbox "
            "(email TEXT PRIMARY KEY, history_id TEXT NOT NULL)"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS processed_messages "
            "(message_id TEXT PRIMARY KEY, mailbox_email TEXT NOT NULL, "
            "subject TEXT NOT NULL, body TEXT NOT NULL, history_id TEXT NOT NULL, "
            "processed_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS accepted_invites "
            "(message_id TEXT PRIMARY KEY, accepted_at TEXT NOT NULL, "
            "event_date TEXT, status TEXT NOT NULL DEFAULT 'accepted')"
        )
        accepted_columns = self._table_columns("accepted_invites")
        if "event_date" not in accepted_columns:
            self.connection.execute(
                "ALTER TABLE accepted_invites ADD COLUMN event_date TEXT"
            )
        if "status" not in accepted_columns:
            self.connection.execute(
                "ALTER TABLE accepted_invites "
                "ADD COLUMN status TEXT NOT NULL DEFAULT 'accepted'"
            )
        self.connection.execute("DROP INDEX IF EXISTS accepted_invites_event_date_idx")
        self.connection.execute(
            "CREATE INDEX IF NOT EXISTS accepted_invites_date_lookup_idx "
            "ON accepted_invites (event_date)"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS invite_date_claims "
            "(event_date TEXT PRIMARY KEY, message_id TEXT NOT NULL UNIQUE)"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS mailbox_processing_leases "
            "(mailbox_email TEXT PRIMARY KEY, lease_token TEXT NOT NULL, "
            "lease_until REAL NOT NULL)"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS history_sync_checkpoints "
            "(mailbox_email TEXT PRIMARY KEY, start_history_id TEXT NOT NULL, "
            "next_page_token TEXT NOT NULL)"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS watch_state "
            "(mailbox_email TEXT PRIMARY KEY, expiration_ms BIGINT NOT NULL, "
            "updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        # Durable push queue for local mode: the push handler enqueues and
        # acks immediately; the background worker drains. Rows survive a
        # restart, so acking before processing keeps at-least-once delivery.
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS push_queue "
            "(id TEXT PRIMARY KEY, mailbox_email TEXT NOT NULL, "
            "history_id TEXT NOT NULL, received_at REAL NOT NULL, "
            "attempts INTEGER NOT NULL DEFAULT 0, "
            "next_attempt_at REAL NOT NULL DEFAULT 0)"
        )

    @classmethod
    @contextmanager
    def from_settings(cls, path=STATE_FILE, create_schema: bool = True):
        settings = GmailSettings()
        database_url = settings.DATABASE_URL
        if settings.LOCAL_MODE:
            # Local hosting (docs/local-hosting.md): SQLite is the durable
            # store on the laptop, so cloud Gmail credentials no longer
            # imply Postgres. An explicitly configured path wins over the
            # caller's default; DATABASE_URL is ignored in this mode.
            if settings.SQLITE_PATH:
                path = Path(settings.SQLITE_PATH)
            database_url = None
        elif settings.TOKEN_JSON and not database_url:
            raise RuntimeError("DATABASE_URL is required with cloud Gmail credentials")
        connection = (
            _connect_postgres(database_url.get_secret_value())
            if database_url
            else _connect_sqlite(path)
        )
        try:
            repository = cls(
                connection,
                (lambda: _connect_postgres(database_url.get_secret_value()))
                if database_url
                else None,
            )
            if create_schema:
                if database_url:
                    connection.execute(
                        "SELECT pg_advisory_xact_lock(%s)", (SCHEMA_LOCK_ID,)
                    )
                repository.create_tables()
            repository.connection.commit()
            yield repository
            repository.connection.commit()
        except Exception:
            try:
                repository.connection.rollback()
            except Exception:
                logger.exception(
                    "Database rollback failed; preserving the original exception"
                )
            raise
        finally:
            repository.connection.close()

    def save_watch_expiration(self, email: str, expiration_ms: int) -> None:
        self._execute(
            "INSERT INTO watch_state (mailbox_email, expiration_ms) VALUES (?, ?) "
            "ON CONFLICT (mailbox_email) DO UPDATE SET "
            "expiration_ms = excluded.expiration_ms, "
            "updated_at = CURRENT_TIMESTAMP",
            (email, expiration_ms),
        )

    def get_watch_expiration(self, email: str) -> int | None:
        row = self._execute(
            "SELECT expiration_ms FROM watch_state WHERE mailbox_email = ?",
            (email,),
        ).fetchone()
        return int(row[0]) if row is not None else None

    def get_history_id(self, email: str) -> str | None:
        row = self._execute(
            "SELECT history_id FROM mailbox WHERE email = ?", (email,)
        ).fetchone()
        return row[0] if row is not None else None

    def save_initial_history(self, email: str, history_id: str) -> None:
        self._execute(
            "INSERT INTO mailbox VALUES (?, ?) ON CONFLICT (email) DO NOTHING",
            (email, history_id),
        )

    def reset_history(self, email: str) -> None:
        self._execute("DELETE FROM mailbox WHERE email = ?", (email,))

    def update_history(self, email: str, history_id: str) -> None:
        self._execute(
            "UPDATE mailbox SET history_id = CASE "
            "WHEN CAST(history_id AS NUMERIC) < CAST(? AS NUMERIC) THEN ? "
            "ELSE history_id END WHERE email = ?",
            (history_id, history_id, email),
        )

    def get_history_checkpoint(self, email: str) -> tuple[str, str] | None:
        row = self._execute(
            "SELECT start_history_id, next_page_token "
            "FROM history_sync_checkpoints WHERE mailbox_email = ?",
            (email,),
        ).fetchone()
        return (row[0], row[1]) if row is not None else None

    def save_history_checkpoint(
        self, email: str, start_history_id: str, next_page_token: str
    ) -> None:
        self._execute(
            "INSERT INTO history_sync_checkpoints "
            "(mailbox_email, start_history_id, next_page_token) VALUES (?, ?, ?) "
            "ON CONFLICT (mailbox_email) DO UPDATE SET "
            "start_history_id = excluded.start_history_id, "
            "next_page_token = excluded.next_page_token",
            (email, start_history_id, next_page_token),
        )

    def complete_history_sync(self, email: str, history_id: str) -> None:
        update_query = (
            "UPDATE mailbox SET history_id = CASE "
            "WHEN CAST(history_id AS NUMERIC) < CAST(? AS NUMERIC) THEN ? "
            "ELSE history_id END WHERE email = ?"
        )
        delete_query = "DELETE FROM history_sync_checkpoints WHERE mailbox_email = ?"
        try:
            self._execute_without_commit(update_query, (history_id, history_id, email))
            self._execute_without_commit(delete_query, (email,))
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise

    def record_processed_message(
        self,
        message_id: str,
        mailbox_email: str,
        subject: str,
        body: str,
        history_id: str,
    ) -> bool:
        result = self._execute(
            "INSERT INTO processed_messages "
            "(message_id, mailbox_email, subject, body, history_id) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT (message_id) DO NOTHING",
            (message_id, mailbox_email, subject, body, history_id),
        )
        return bool(result.rowcount)

    def is_message_processed(self, message_id: str) -> bool:
        return (
            self._execute(
                "SELECT 1 FROM processed_messages WHERE message_id = ?", (message_id,)
            ).fetchone()
            is not None
        )

    def record_message_and_claim_date(
        self,
        message_id: str,
        mailbox_email: str,
        subject: str,
        body: str,
        history_id: str,
        event_date: str,
    ) -> tuple[bool, bool]:
        try:
            message = self._execute_without_commit(
                "INSERT INTO processed_messages "
                "(message_id, mailbox_email, subject, body, history_id) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT (message_id) DO NOTHING",
                (message_id, mailbox_email, subject, body, history_id),
            )
            if not message.rowcount:
                self.connection.commit()
                return False, False
            claim = self._execute_without_commit(
                "INSERT INTO invite_date_claims (event_date, message_id) "
                "SELECT ?, ? WHERE NOT EXISTS "
                "(SELECT 1 FROM accepted_invites WHERE event_date = ?) "
                "ON CONFLICT DO NOTHING",
                (event_date, message_id, event_date),
            )
            self.connection.commit()
            return True, bool(claim.rowcount)
        except Exception:
            self.connection.rollback()
            raise

    def release_message_claim(self, message_id: str) -> None:
        """Forget a message and its date claim so a redelivery retries it."""
        try:
            self._execute_without_commit(
                "DELETE FROM invite_date_claims WHERE message_id = ?", (message_id,)
            )
            self._execute_without_commit(
                "DELETE FROM processed_messages WHERE message_id = ?", (message_id,)
            )
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise

    def release_date_claim(self, message_id: str) -> None:
        """Free the date for a later invite; the message stays processed."""
        self._execute(
            "DELETE FROM invite_date_claims WHERE message_id = ?", (message_id,)
        )

    def record_accepted_invite(self, event_date: str, message_id: str) -> None:
        self._execute(
            "INSERT INTO accepted_invites "
            "(message_id, accepted_at, event_date, status) VALUES (?, ?, ?, 'accepted') "
            "ON CONFLICT (message_id) DO UPDATE SET "
            "accepted_at = excluded.accepted_at, event_date = excluded.event_date, "
            "status = excluded.status",
            (
                message_id,
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                event_date,
            ),
        )

    def _table_columns(self, table_name: str) -> set[str]:
        if isinstance(self.connection, psycopg.Connection):
            rows = self.connection.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = %s",
                (table_name,),
            ).fetchall()
        else:
            rows = self.connection.execute(
                f"PRAGMA table_info({table_name})"
            ).fetchall()
        column_index = 0 if isinstance(self.connection, psycopg.Connection) else 1
        return {row[column_index] for row in rows}

    def acquire_processing_lease(
        self, mailbox_email: str, lease_token: str, *, lease_seconds: int = 180
    ) -> bool:
        now = time.time()
        result = self._execute(
            "INSERT INTO mailbox_processing_leases "
            "(mailbox_email, lease_token, lease_until) VALUES (?, ?, ?) "
            "ON CONFLICT (mailbox_email) DO UPDATE SET "
            "lease_token = excluded.lease_token, lease_until = excluded.lease_until "
            "WHERE mailbox_processing_leases.lease_until <= ?",
            (mailbox_email, lease_token, now + lease_seconds, now),
        )
        return bool(result.rowcount)

    def defer_processing_lease(
        self, mailbox_email: str, lease_token: str, *, delay_seconds: int = 60
    ) -> None:
        self._execute(
            "UPDATE mailbox_processing_leases SET lease_token = ?, lease_until = ? "
            "WHERE mailbox_email = ? AND lease_token = ?",
            ("cooldown", time.time() + delay_seconds, mailbox_email, lease_token),
        )

    def release_processing_lease(self, mailbox_email: str, lease_token: str) -> None:
        self._execute(
            "DELETE FROM mailbox_processing_leases "
            "WHERE mailbox_email = ? AND lease_token = ?",
            (mailbox_email, lease_token),
        )

    # -- Durable push queue (local mode) ---------------------------------
    # The push handler enqueues and acks; the worker claims the oldest due
    # row, processes it, then deletes it. Claiming pushes next_attempt_at
    # out by a lease so a crash mid-processing retries later instead of
    # losing the notification. History-cursor and message dedupe make
    # reprocessing a row safe.

    def enqueue_notification(self, mailbox_email: str, history_id: str) -> str:
        queue_id = uuid.uuid4().hex
        self._execute(
            "INSERT INTO push_queue "
            "(id, mailbox_email, history_id, received_at) VALUES (?, ?, ?, ?)",
            (queue_id, mailbox_email, history_id, time.time()),
        )
        return queue_id

    def claim_next_notification(
        self, *, lease_seconds: int = 180
    ) -> tuple[str, str, str, int] | None:
        """Claim the oldest due notification.

        Returns ``(queue_id, mailbox_email, history_id, attempts)`` or
        ``None`` when nothing is due.
        """
        now = time.time()
        row = self._execute(
            "SELECT id, mailbox_email, history_id, attempts FROM push_queue "
            "WHERE next_attempt_at <= ? ORDER BY received_at LIMIT 1",
            (now,),
        ).fetchone()
        if row is None:
            return None
        self._execute(
            "UPDATE push_queue SET attempts = attempts + 1, "
            "next_attempt_at = ? WHERE id = ?",
            (now + lease_seconds, row[0]),
        )
        return row[0], row[1], row[2], int(row[3]) + 1

    def complete_notification(self, queue_id: str) -> None:
        self._execute("DELETE FROM push_queue WHERE id = ?", (queue_id,))

    def defer_notification(self, queue_id: str, *, delay_seconds: float) -> None:
        self._execute(
            "UPDATE push_queue SET next_attempt_at = ? WHERE id = ?",
            (time.time() + delay_seconds, queue_id),
        )

    def queued_notification_count(self) -> int:
        row = self._execute("SELECT COUNT(*) FROM push_queue", ()).fetchone()
        return int(row[0])

    def _execute(self, query: str, parameters: tuple[Any, ...]):
        # Each call here is its own committed transaction, so it is safe to
        # reconnect and retry once if the server dropped an idle connection.
        try:
            cursor = self._execute_without_commit(query, parameters)
            self.connection.commit()
        except psycopg.OperationalError as exc:
            if self._reconnect is None:
                raise
            logger.warning("Database connection lost; reconnecting: %s", exc)
            try:
                self.connection.close()
            except Exception:
                pass
            self.connection = self._reconnect()
            cursor = self._execute_without_commit(query, parameters)
            self.connection.commit()
        return cursor

    def _execute_without_commit(self, query: str, parameters: tuple[Any, ...]):
        if isinstance(self.connection, psycopg.Connection):
            query = query.replace("?", "%s")
        connection: Any = self.connection
        return connection.execute(query, parameters)
