"""Background worker for local-hosting mode (docs/local-hosting.md).

One daemon thread does everything the cloud deployment used to get from
Pub/Sub redelivery and Cloud Scheduler:

- Drains the durable ``push_queue``: the push handler enqueues a
  notification and acks Pub/Sub immediately, so Gmail processing (and the
  Playwright accept) never sits in the HTTP request path. Rows survive a
  restart, preserving at-least-once delivery; the mailbox lease, history
  cursor, and message dedupe make reprocessing safe.
- Renews the Gmail watch on a timer (it expires after 7 days), replacing
  the Cloud Scheduler job. Renewal also runs once at startup so a laptop
  that was off for days recovers its watch without manual steps.

Backpressure mirrors the cloud path: mailbox-busy defers 30s, Gmail quota
defers 60s (the repository cooldown also applies), anything else backs
off exponentially up to 5 minutes. A notification is never dropped; it
stays queued until it processes cleanly.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import TYPE_CHECKING

from config import GmailSettings
from gmail_subscriber.repositories import MailboxRepository

if TYPE_CHECKING:
    from gmail_subscriber.services import GmailSubscriberService

logger = logging.getLogger(__name__)

# Wake-up signal set by the push handler after enqueueing, so the common
# case starts processing immediately instead of on the poll tick. The
# poll timeout is only a fallback (and drives watch-renewal checks).
_wake = threading.Event()
POLL_SECONDS = 5.0
WATCH_RETRY_SECONDS = 3600.0


def notify_queued() -> None:
    """Wake the worker after a notification has been enqueued."""
    _wake.set()


def drain_queue_once(service_factory=None) -> bool:
    """Process at most one queued notification. Returns True if one ran.

    ``service_factory`` builds a ``GmailSubscriberService`` bound to the
    repository passed in; injectable for tests.
    """
    # Imported here to avoid a cycle: services imports repositories, and
    # endpoints import this module only for notify_queued.
    from gmail_subscriber.services import (
        GmailProcessingBusy,
        GmailQuotaExceeded,
        GmailSubscriberService,
    )

    if service_factory is None:
        from gmail_subscriber.dependencies import get_gmail_service

        def service_factory(repository):
            return GmailSubscriberService(repository, get_gmail_service())

    with MailboxRepository.from_settings(create_schema=False) as repository:
        claimed = repository.claim_next_notification()
        if claimed is None:
            return False
        queue_id, email, history_id, attempts = claimed
        service: GmailSubscriberService = service_factory(repository)
        try:
            service.process_notification(email, history_id)
        except GmailProcessingBusy:
            logger.info("Queued notification %s deferred: mailbox busy", queue_id)
            repository.defer_notification(queue_id, delay_seconds=30)
        except GmailQuotaExceeded:
            logger.warning("Queued notification %s deferred: Gmail quota", queue_id)
            repository.defer_notification(queue_id, delay_seconds=60)
        except Exception:
            delay = min(300.0, 5.0 * 2 ** min(attempts, 6))
            logger.exception(
                "Queued notification %s failed (attempt %d); retry in %.0fs",
                queue_id,
                attempts,
                delay,
            )
            repository.defer_notification(queue_id, delay_seconds=delay)
        else:
            repository.complete_notification(queue_id)
            logger.info("Queued notification %s processed", queue_id)
    return True


def renew_watch_once(service_factory=None) -> bool:
    """Renew the Gmail watch. Returns True on success."""
    from gmail_subscriber.services import GmailSubscriberService

    if service_factory is None:
        from gmail_subscriber.dependencies import get_gmail_service

        def service_factory(repository):
            return GmailSubscriberService(repository, get_gmail_service())

    try:
        with MailboxRepository.from_settings(create_schema=False) as repository:
            result = service_factory(repository).start_watch()
        logger.info(
            "Gmail watch renewed at history %s; expiration %s",
            result.get("historyId"),
            result.get("expiration"),
        )
        return True
    except Exception:
        logger.exception("Gmail watch renewal failed; will retry")
        return False


class LocalWorker(threading.Thread):
    """Daemon thread draining the push queue and renewing the watch."""

    def __init__(self, *, renew_interval_hours: float | None = None) -> None:
        super().__init__(name="gmail-local-worker", daemon=True)
        if renew_interval_hours is None:
            renew_interval_hours = GmailSettings().WATCH_RENEW_INTERVAL_HOURS
        self._renew_interval = max(60.0, renew_interval_hours * 3600)
        self._stop = threading.Event()
        # Renew promptly at startup: covers a laptop that slept through
        # the previous watch's expiry.
        self._next_renewal = 0.0

    def stop(self) -> None:
        self._stop.set()
        _wake.set()

    def run(self) -> None:
        logger.info("Local worker started")
        while not self._stop.is_set():
            try:
                if time.monotonic() >= self._next_renewal:
                    if renew_watch_once():
                        self._next_renewal = time.monotonic() + self._renew_interval
                    else:
                        self._next_renewal = time.monotonic() + WATCH_RETRY_SECONDS
                # Drain everything currently due before sleeping again.
                while not self._stop.is_set() and drain_queue_once():
                    pass
            except Exception:
                logger.exception("Local worker iteration failed")
            _wake.wait(POLL_SECONDS)
            _wake.clear()
        logger.info("Local worker stopped")
