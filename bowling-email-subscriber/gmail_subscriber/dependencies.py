from collections.abc import Iterator
from functools import lru_cache
from typing import Annotated, Any

from fastapi import Depends

from config import GmailSettings
from gmail_subscriber.repositories import MailboxRepository
from gmail_subscriber.services import GmailSubscriberService


@lru_cache(maxsize=1)
def get_gmail_service():
    return GmailSubscriberService.create_gmail_service()


def provide_mailbox_repository() -> Iterator[MailboxRepository]:
    with MailboxRepository.from_settings(create_schema=False) as repository:
        yield repository


def provide_push_queue_repository() -> Iterator[MailboxRepository | None]:
    """Repository for ack-fast enqueueing, local mode only.

    Yields None in cloud mode so the push handler keeps its synchronous
    path (and doesn't open a second database connection per delivery).
    """
    if not GmailSettings().LOCAL_MODE:
        yield None
        return
    with MailboxRepository.from_settings(create_schema=False) as repository:
        yield repository


def provide_gmail_subscriber_service(
    repository: Annotated[MailboxRepository, Depends(provide_mailbox_repository)],
    gmail: Annotated[Any, Depends(get_gmail_service)],
) -> GmailSubscriberService:
    return GmailSubscriberService(repository, gmail)
