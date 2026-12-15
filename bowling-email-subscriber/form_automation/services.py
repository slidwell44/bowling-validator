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
import queue
import re
import threading
import time
from concurrent.futures import Future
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

    When the warm browser is running (local mode, see :func:`warm_browser`)
    the work is handed to its dedicated thread and reuses the already
    launched Chromium; otherwise a browser is launched per invite, as
    before.
    """
    warm = _warm_browser
    if warm is not None and warm.is_alive():
        return warm.submit(invite_url, action, timeout_ms=timeout_ms)
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            return _respond_with_browser(
                browser, invite_url, action, timeout_ms=timeout_ms
            )
        finally:
            browser.close()


def _respond_with_browser(
    browser,
    invite_url: str,
    action: Literal["accept", "decline"],
    *,
    timeout_ms: int,
) -> InviteOutcome:
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    netloc = urlparse(invite_url).netloc
    logger.info("Opening DAC invite page (%s)", netloc)
    started = time.monotonic()
    context = browser.new_context()
    try:
        page = context.new_page()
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
        logger.info("DAC %s button ready in %.3fs", action, time.monotonic() - started)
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
        context.close()


class _WarmBrowser(threading.Thread):
    """Owns one long-lived headless Chromium on a dedicated thread.

    Playwright's sync API is thread-affine, so the browser must be created
    and used from a single thread; callers submit jobs and wait on a
    future. Each invite gets a fresh browser context (no shared cookies
    or storage), but skips the Chromium launch, which is the slowest part
    of the accept path after the network. If the browser dies, the next
    job relaunches it.
    """

    def __init__(self) -> None:
        super().__init__(name="dac-warm-browser", daemon=True)
        self._jobs: queue.Queue = queue.Queue()
        self._ready = threading.Event()

    def submit(
        self,
        invite_url: str,
        action: Literal["accept", "decline"],
        *,
        timeout_ms: int,
    ) -> InviteOutcome:
        future: Future[InviteOutcome] = Future()
        self._jobs.put((invite_url, action, timeout_ms, future))
        # Generous ceiling: navigation + click + confirmation waits are
        # each bounded by timeout_ms inside the job.
        return future.result(timeout=timeout_ms / 1000 * 3 + 30)

    def run(self) -> None:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            browser = None
            while True:
                job = self._jobs.get()
                if job is None:  # shutdown sentinel
                    break
                invite_url, action, timeout_ms, future = job
                try:
                    if browser is None or not browser.is_connected():
                        if browser is not None:
                            logger.warning("Warm Chromium died; relaunching")
                        browser = playwright.chromium.launch(headless=True)
                        logger.info("Warm Chromium ready")
                    self._ready.set()
                    future.set_result(
                        _respond_with_browser(
                            browser, invite_url, action, timeout_ms=timeout_ms
                        )
                    )
                except Exception as exc:  # noqa: BLE001 - forwarded to caller
                    # A dead browser surfaces as a job failure; drop it so
                    # the next invite relaunches instead of failing again.
                    if browser is not None and not browser.is_connected():
                        browser = None
                    future.set_exception(exc)
            if browser is not None:
                browser.close()

    def stop(self) -> None:
        self._jobs.put(None)


_warm_browser: _WarmBrowser | None = None
_warm_browser_lock = threading.Lock()


def warm_browser() -> None:
    """Start the warm Chromium thread (idempotent).

    Launch happens lazily on the first job; to pay that cost at startup
    instead of on the first invite, callers can submit nothing and rely
    on :func:`prewarm_browser`.
    """
    global _warm_browser
    with _warm_browser_lock:
        if _warm_browser is None or not _warm_browser.is_alive():
            _warm_browser = _WarmBrowser()
            _warm_browser.start()


def prewarm_browser() -> None:
    """Launch Chromium now so the first invite doesn't pay for it.

    Submits a no-op job (``about:blank`` has no Accept button, so it
    returns UNAVAILABLE after the short element wait) and blocks until
    the browser is up. Failures are logged, not raised: the per-invite
    path can still launch on demand.
    """
    warm_browser()
    warm = _warm_browser
    assert warm is not None
    try:
        warm.submit("about:blank", "accept", timeout_ms=1000)
        logger.info("Chromium pre-warmed")
    except Exception:
        logger.exception("Chromium pre-warm failed; will launch on demand")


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
