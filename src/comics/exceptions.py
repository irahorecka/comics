"""
comics/exceptions
~~~~~~~~~~~~~~~~~
"""

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime


class InvalidDateError(Exception):
    """An invalid publication date was queried."""


class InvalidEndpointError(Exception):
    """An invalid GoComics endpoint was queried."""


class ComicsBlockedError(Exception):
    """
    GoComics' CDN blocked the request (HTTP 403 or 429, or an unresolved challenge).

    When the CDN returns a response, the status code and headers are preserved so callers
    can back off. On an HTTP 429 (rate limit), `retry_after` holds the number of seconds to
    wait, parsed from the `Retry-After` header, when GoComics supplies one.

    Attributes:
        status_code (int | None): HTTP status the CDN returned (e.g. 403 or 429), if known.
        headers (dict): Response headers the CDN returned, keyed as received. Empty if none.
        retry_after (int | None): Seconds to wait before retrying, from the `Retry-After`
            header, or None when absent or unparseable.
    """

    def __init__(self, message, status_code=None, headers=None):
        self.status_code = status_code
        self.headers = dict(headers) if headers else {}
        self.retry_after = self._parse_retry_after(self.headers)
        # Surface the wait time in the message itself so it is visible when the error is printed.
        if self.retry_after is not None:
            message = f"{message} Retry after {self.retry_after} seconds."
        super().__init__(message)

    @staticmethod
    def _parse_retry_after(headers):
        """Parses the `Retry-After` header (delta-seconds or HTTP-date) into seconds."""
        value = next((v for k, v in headers.items() if k.lower() == "retry-after"), None)
        if value is None:
            return None
        # Retry-After is either an integer number of seconds or an HTTP-date.
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            pass
        try:
            retry_at = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if retry_at is None:
            return None
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        return max(0, int((retry_at - datetime.now(timezone.utc)).total_seconds()))


class ComicsPlaywrightError(Exception):
    """An error occurred while making a request to the GoComics API using Playwright."""

    # Ensure str(e) is informative even when raised as `raise ComicsPlaywrightError from ex`.
    def __str__(self):
        msg = super().__str__()
        if msg:
            return msg
        cause = getattr(self, "__cause__", None)
        return str(cause) if cause else ""
