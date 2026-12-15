"""Automated acceptance of DAC substitute-bowler invitations.

Pipeline (invoked from the Gmail subscriber when a DAC email arrives):

1. :func:`parse_dac_invite` detects DAC sub-request emails
   (``From: dacmail@dacrsc.com``, subject
   ``Substitute bowler request for <name>; MM/DD/YYYY``) and extracts the
   "accept or decline" URL from the message body.
2. :func:`accept_invite` opens that URL in headless Chromium (Playwright),
   clicks the Accept button, and verifies the confirmation page.

Safety rules:

- Only ``Substitute bowler request`` emails are handled; updates and
  cancellations are ignored.
- The open-tracking pixel (``/o/`` URLs) is never followed -- only the
  invite link (``/c/`` URLs).
- Invites for past dates are skipped.
- Callers record each accepted Gmail message ID so a Pub/Sub redelivery
  never double-accepts.

Requires Playwright's Chromium on the host::

    uv run playwright install chromium
"""

from __future__ import annotations

import base64
import logging
import re
import time
from datetime import date, datetime
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from enum import StrEnum
from typing import Literal
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

DAC_SENDER = "dacmail@dacrsc.com"
REQUEST_SUBJECT_RE = re.compile(
    r"^Substitute bowler request for .+; (\d{2})/(\d{2})/(\d{4})$"
)
# /c/ is the invite tracking link; /o/ is the open-tracking pixel.
INVITE_URL_RE = re.compile(r"https?://[^\s\"'<>]+/c/[^\s\"'<>]+")
DETROIT = ZoneInfo("America/Detroit")
ELEMENT_WAIT_MS = 3000
# The confirmation page loads after a server round trip, so it gets longer.
CONFIRMATION_WAIT_MS = 15000


class InviteOutcome(StrEnum):
    CONFIRMED = "confirmed"
    # No response button: the request was already filled or withdrawn.
    UNAVAILABLE = "unavailable"
    # The click happened but no confirmation was seen; safe to retry.
    UNCLEAR = "unclear"


BLOCKED_RESOURCE_TYPES = frozenset({"image", "media", "font"})


def parse_dac_invite(raw: str) -> tuple[str, date] | None:
    """Return ``(invite_url, event_date)`` for a DAC sub-request email.

    ``raw`` is the Gmail API ``raw`` message payload (URL-safe base64).
    Returns ``None`` for anything that is not a DAC sub-request.
    """
    message: EmailMessage = BytesParser(policy=policy.default).parsebytes(
        base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
    )
    for preferences in (("plain", "html"), ("html",)):
        body_part = message.get_body(preferencelist=preferences)
        if body_part is not None:
            result = parse_dac_invite_content(
                str(message.get("From", "")),
                str(message.get("Subject", "")).strip(),
                body_part.get_content(),
            )
            if result is not None:
                return result
    return None


def parse_dac_invite_content(
    sender: str, subject: str, body: str
) -> tuple[str, date] | None:
    """Parse DAC invite metadata from already-decoded Gmail message fields."""
    if DAC_SENDER not in sender:
        return None
    subject = subject.strip()
    match = REQUEST_SUBJECT_RE.match(subject)
    if not match:
        return None
    month, day, year = (int(part) for part in match.groups())
    try:
        event_date = date(year, month, day)
    except ValueError:
        logger.warning("Unparseable event date in DAC subject: %r", subject)
        return None
    found = INVITE_URL_RE.search(body)
    if found:
        return found.group(0).rstrip(".,;)"), event_date
    logger.warning("DAC invite email had no accept URL (subject=%r)", subject)
    return None


def is_acceptable_date(event_date: date) -> bool:
    """Only accept invites for today or a future date (Detroit time)."""
    return event_date >= datetime.now(DETROIT).date()


def accept_invite(invite_url: str, *, timeout_ms: int = 30000) -> InviteOutcome:
    """Open the invite URL headlessly, click Accept, verify confirmation."""
    return respond_to_invite(invite_url, "accept", timeout_ms=timeout_ms)


def decline_invite(invite_url: str, *, timeout_ms: int = 30000) -> InviteOutcome:
    """Open the invite URL headlessly, click Decline, verify confirmation."""
    return respond_to_invite(invite_url, "decline", timeout_ms=timeout_ms)


def respond_to_invite(
    invite_url: str,
    action: Literal["accept", "decline"],
    *,
    timeout_ms: int = 30000,
) -> InviteOutcome:
    """Follow a DAC invitation and submit the selected response.

    Returns :attr:`InviteOutcome.CONFIRMED` when the resulting page looks like
    a confirmation, ``UNAVAILABLE`` when there is no response button and
    ``UNCLEAR`` when the click could not be confirmed.
    Raises on navigation or click failures so the caller can retry later.
    """
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
    from playwright.sync_api import sync_playwright

    netloc = urlparse(invite_url).netloc
    logger.info("Opening DAC invite page (%s)", netloc)
    started = time.monotonic()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            # Skip heavy assets; only the button and confirmation text matter.
            page.route(
                "**/*",
                lambda route: (
                    route.abort()
                    if route.request.resource_type in BLOCKED_RESOURCE_TYPES
                    else route.continue_()
                ),
            )
            # Auto-confirm any JavaScript confirm() dialog the site shows.
            page.on("dialog", lambda dialog: dialog.accept())
            page.goto(invite_url, wait_until="domcontentloaded", timeout=timeout_ms)
            logger.info("DAC invite page loaded in %.3fs", time.monotonic() - started)
            button = _find_response_button(page, action, timeout_ms=timeout_ms)
            if button is None:
                logger.error("No %s button found on the invite page", action.title())
                return InviteOutcome.UNAVAILABLE
            logger.info(
                "DAC %s button ready in %.3fs", action, time.monotonic() - started
            )
            button.click(timeout=timeout_ms)
            logger.info("DAC %s clicked in %.3fs", action, time.monotonic() - started)
            response_word = "accepted" if action == "accept" else "declined"
            confirmation = re.compile(
                rf"\b({response_word}|confirm|thank|success)\b", re.IGNORECASE
            )
            try:
                page.get_by_text(confirmation).filter(visible=True).first.wait_for(
                    state="visible", timeout=min(timeout_ms, CONFIRMATION_WAIT_MS)
                )
            except PlaywrightTimeoutError:
                logger.warning(
                    "%s clicked but no confirmation text detected", action.title()
                )
                return InviteOutcome.UNCLEAR
            logger.info(
                "DAC invite %s confirmed in %.3fs", action, time.monotonic() - started
            )
            return InviteOutcome.CONFIRMED
        finally:
            browser.close()


def _find_response_button(
    page, action: Literal["accept", "decline"], *, timeout_ms: int = 30000
):
    """Return only the requested action's button or link."""
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    name = re.compile(rf"^{re.escape(action)}$", re.IGNORECASE)
    button = (
        page.get_by_role("button", name=name)
        .or_(page.get_by_role("link", name=name))
        .or_(page.locator(f'input[type="submit"][value="{action.title()}"]'))
        .or_(page.locator(f'input[type="button"][value="{action.title()}"]'))
        .filter(visible=True)
        .first
    )
    try:
        button.wait_for(state="visible", timeout=min(timeout_ms, ELEMENT_WAIT_MS))
    except PlaywrightTimeoutError:
        return None
    return button
