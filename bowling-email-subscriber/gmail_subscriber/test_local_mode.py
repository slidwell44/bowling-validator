"""Tests for local-hosting mode (docs/local-hosting.md).

Covers the durable push queue, ack-fast push handling, SQLite being
allowed alongside cloud Gmail credentials when LOCAL_MODE is on, and the
worker drain/backpressure behavior.
"""

import base64
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from gmail_subscriber.dependencies import (
    provide_gmail_subscriber_service,
    provide_push_queue_repository,
)
from gmail_subscriber.endpoints import router
from gmail_subscriber.repositories import MailboxRepository
from gmail_subscriber.services import GmailProcessingBusy, GmailQuotaExceeded
from gmail_subscriber.worker import drain_queue_once


class LocalModeTestCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db_path = Path(self.directory.name) / "state.sqlite3"
        env = {
            "GMAIL_LOCAL_MODE": "true",
            "GMAIL_SQLITE_PATH": str(self.db_path),
            # Cloud credentials present: local mode must still use SQLite.
            "GMAIL_TOKEN_JSON": '{"refresh_token": "test"}',
        }
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        # No .env file interference and no DATABASE_URL from the shell.
        os.environ.pop("DATABASE_URL", None)


class SqliteLocalModeTests(LocalModeTestCase):
    def test_sqlite_allowed_with_cloud_credentials_in_local_mode(self):
        with MailboxRepository.from_settings() as repository:
            repository.save_initial_history("user@example.com", "10")
            self.assertEqual(repository.get_history_id("user@example.com"), "10")
        self.assertTrue(self.db_path.exists())

    def test_sqlite_uses_wal_and_busy_timeout(self):
        with MailboxRepository.from_settings() as repository:
            journal = repository.connection.execute("PRAGMA journal_mode").fetchone()[0]
            busy_timeout = repository.connection.execute(
                "PRAGMA busy_timeout"
            ).fetchone()[0]
        self.assertEqual(journal.lower(), "wal")
        self.assertEqual(busy_timeout, 30000)


class PushQueueTests(LocalModeTestCase):
    def test_enqueue_claim_complete_round_trip(self):
        with MailboxRepository.from_settings() as repository:
            queue_id = repository.enqueue_notification("user@example.com", "15")
            self.assertEqual(repository.queued_notification_count(), 1)
            claimed = repository.claim_next_notification()
            self.assertEqual(claimed, (queue_id, "user@example.com", "15", 1))
            # Claimed rows are leased, not handed out twice.
            self.assertIsNone(repository.claim_next_notification())
            repository.complete_notification(queue_id)
            self.assertEqual(repository.queued_notification_count(), 0)

    def test_oldest_notification_claimed_first(self):
        with MailboxRepository.from_settings() as repository:
            repository.enqueue_notification("user@example.com", "15")
            time.sleep(0.01)
            repository.enqueue_notification("user@example.com", "16")
            claimed = repository.claim_next_notification()
            self.assertEqual(claimed[2], "15")

    def test_deferred_notification_waits(self):
        with MailboxRepository.from_settings() as repository:
            queue_id = repository.enqueue_notification("user@example.com", "15")
            repository.defer_notification(queue_id, delay_seconds=60)
            self.assertIsNone(repository.claim_next_notification())


class AckFastPushTests(LocalModeTestCase):
    def make_client(self, service):
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[provide_gmail_subscriber_service] = lambda: service
        return TestClient(app, raise_server_exceptions=False)

    def envelope(self):
        data = base64.b64encode(
            json.dumps({"emailAddress": "user@example.com", "historyId": "15"}).encode()
        ).decode()
        return {"message": {"data": data, "messageId": "pubsub-123"}}

    def test_push_acks_immediately_and_enqueues(self):
        # Create schema up front, as app startup does.
        with MailboxRepository.from_settings():
            pass
        service = MagicMock()
        client = self.make_client(service)
        with patch("gmail_subscriber.services.GmailSubscriberService.verify_identity"):
            response = client.post(
                "/gmail-subscriber/push",
                json=self.envelope(),
                headers={"Authorization": "Bearer test"},
            )
        self.assertEqual(response.status_code, 204)
        # Acked without processing inline; the worker owns processing.
        service.process_notification.assert_not_called()
        with MailboxRepository.from_settings(create_schema=False) as repository:
            self.assertEqual(repository.queued_notification_count(), 1)
            claimed = repository.claim_next_notification()
            self.assertEqual(claimed[1:], ("user@example.com", "15", 1))

    def test_push_still_requires_identity_in_local_mode(self):
        with MailboxRepository.from_settings():
            pass
        service = MagicMock()
        client = self.make_client(service)
        response = client.post("/gmail-subscriber/push", json=self.envelope())
        self.assertEqual(response.status_code, 401)

    def test_queue_repository_is_none_outside_local_mode(self):
        with patch.dict(os.environ, {"GMAIL_LOCAL_MODE": "false"}):
            generator = provide_push_queue_repository()
            self.assertIsNone(next(generator))


class WorkerDrainTests(LocalModeTestCase):
    def setUp(self):
        super().setUp()
        with MailboxRepository.from_settings() as repository:
            self.queue_id = repository.enqueue_notification("user@example.com", "15")

    def queued_count(self):
        with MailboxRepository.from_settings(create_schema=False) as repository:
            return repository.queued_notification_count()

    def test_successful_drain_completes_notification(self):
        service = MagicMock()
        self.assertTrue(drain_queue_once(lambda repository, service=service: service))
        service.process_notification.assert_called_once_with("user@example.com", "15")
        self.assertEqual(self.queued_count(), 0)
        self.assertFalse(drain_queue_once(lambda repository, service=service: service))

    def test_busy_and_quota_defer_without_dropping(self):
        for error in (GmailProcessingBusy(), GmailQuotaExceeded()):
            service = MagicMock()
            service.process_notification.side_effect = error
            self.assertTrue(
                drain_queue_once(lambda repository, service=service: service)
            )
            self.assertEqual(self.queued_count(), 1)
            # Deferred: not immediately claimable again.
            self.assertFalse(
                drain_queue_once(lambda repository, service=service: service)
            )
            # Make it due again for the next error case.
            with MailboxRepository.from_settings(create_schema=False) as repository:
                repository.defer_notification(self.queue_id, delay_seconds=-1)

    def test_unexpected_error_backs_off_without_dropping(self):
        service = MagicMock()
        service.process_notification.side_effect = RuntimeError("boom")
        self.assertTrue(drain_queue_once(lambda repository, service=service: service))
        self.assertEqual(self.queued_count(), 1)
        self.assertFalse(drain_queue_once(lambda repository, service=service: service))


if __name__ == "__main__":
    unittest.main()
