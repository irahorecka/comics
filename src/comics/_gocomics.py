"""
comics/_gocomics
~~~~~~~~~~~~~~~~
"""

import contextlib
import json
import os
import re
import time
from datetime import datetime, timedelta
from functools import lru_cache, partial, wraps
from inspect import unwrap
from io import BytesIO
from random import randint
from unittest.mock import MagicMock
from playwright.sync_api import (
    sync_playwright,
    Error as PlaywrightError,
    TimeoutError as PlaywrightTimeoutError,
)

import dateutil.parser
import requests
from requests.models import Response
import urllib3
from bs4 import BeautifulSoup
from PIL import Image

from ._constants import directory
from .exceptions import ComicsBlockedError, ComicsPlaywrightError, InvalidDateError

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
_BASE_URL = "https://www.gocomics.com"


def _launch_page(browser_type):
    """
    Launches `browser_type` and opens a page that presents itself as a regular browser.

    BunnyCDN Shield rejects Chromium's headless shell and any `HeadlessChrome` user agent, so
    Chromium launches in its new headless mode (Playwright >= 1.49) and drops the `Headless`
    token from its own user agent. Other engines need no changes.

    Args:
        browser_type (playwright.sync_api.BrowserType): Browser engine to launch.

    Returns:
        tuple: The launched browser, which the caller must close, and its page.
    """
    if browser_type.name != "chromium":
        browser = browser_type.launch()
        return browser, browser.new_page()
    try:
        browser = browser_type.launch(channel="chromium")
    except PlaywrightError:
        browser = browser_type.launch()
    try:
        probe = browser.new_page()
        user_agent = probe.evaluate("navigator.userAgent").replace("HeadlessChrome", "Chrome")
        probe.close()
        return browser, browser.new_context(user_agent=user_agent).new_page()
    except Exception:
        browser.close()
        raise


def bypass_comics_cache(func):
    """Comics cache wrapper that checks and bypasses specific cached arguments."""

    @wraps(func)
    def wrapper(*args, **kwargs):
        """
        Checks and bypasses specific cached arguments for: 1. URL that starts with
        the base random URL pattern; 2. If the requested URL requires stream.

        Returns:
            requests.models.Response: Queried or cached response.
        """
        is_stream = kwargs.get("stream", False)
        # 1. Query URL if URL starts with the default random URL pattern
        # 2. Query URL if request requires stream
        return unwrap(func)(*args, **kwargs) if is_stream else func(*args, **kwargs)

    return wrapper


class search:
    """
    Constructs or dispatches user interface with GoComics.
    """

    def __new__(cls, endpoint, date, force_playwright=False):
        """
        Constructs or dispatches user interface with GoComics.

        Args:
            endpoint (str): Comic strip endpoint.
            date (datetime.datetime | str): Comic strip date, or 'random' for a random comic.
            force_playwright (bool): Whether to force using Playwright for fetching
                comic strip pages; defaults to requesting via `requests` if playwright
                is not installed. Defaults to False.

        Raises:
            InvalidDateError: If date is out of range for queried comic.

        Returns:
            search: Builder for dispatching user interface with GoComics.
        """
        # Initialize builder for dispatch
        builder = super().__new__(cls)
        # Set required attributes
        builder.endpoint = endpoint
        builder.start_date = directory.get_start_date(endpoint)
        builder.title = directory.get_title(endpoint)
        builder.force_playwright = force_playwright
        # Dispatch based on `date` argument
        if isinstance(date, str) and date.strip().lower() == "random":
            return builder.random_date()
        return builder.date(date)

    def __repr__(self):
        return f'search(endpoint="{self.endpoint}", title="{self.title}")'

    def date(self, date):
        """
        Constructs user interface with GoComics provided a comic strip date.

        Args:
            date (datetime.datetime | str): Comic strip date.

        Raises:
            InvalidDateError: If date is out of range for queried comic.

        Returns:
            ComicsAPI: ComicsAPI instance of comic strip published on the provided date.
        """
        if isinstance(date, str):
            date = dateutil.parser.parse(date)
        # Convert date to date object
        date = date.date() if isinstance(date, datetime) else date

        # Step 1: Check if date is after the comic syndication date
        if date < datetime.strptime(self.start_date, "%Y-%m-%d").date():
            raise InvalidDateError(
                f"Search for dates after {self.start_date}. Your input: {datetime.strftime(date, '%Y-%m-%d')}"
            )
        # Step 2: Check if date is not in the future
        if date > datetime.today().date():
            raise InvalidDateError(
                f"Search for dates on or before {datetime.today().date()}. Your input: {datetime.strftime(date, '%Y-%m-%d')}"
            )

        return ComicsAPI(self.endpoint, self.title, date, self.force_playwright)

    def random_date(self):
        """
        Constructs user interface with GoComics with a random comic strip date.

        Raises:
            InvalidDateError: If the randomly selected date is out of range.

        Returns:
            ComicsAPI: ComicsAPI instance of comic strip published on a random date.
        """
        # Get today's date and start date of comic strip
        today = datetime.today().date()
        start = datetime.strptime(self.start_date, "%Y-%m-%d").date()

        # Pick a random date within the comic's full publication range.
        # No network validation here — date arithmetic is sufficient.
        # Eagerly fetching image_url per attempt caused O(N) HTTP requests,
        # which triggered rate limiting in CI where many parallel runs hit
        # GoComics simultaneously.
        rand_days = randint(0, (today - start).days)
        return self.date(start + timedelta(days=rand_days))


class ComicsAPI:
    """User interface with GoComics."""

    def __init__(self, endpoint, title, date, force_playwright=False):
        self.endpoint = endpoint
        self.title = title
        self._date = date
        self._force_playwright = force_playwright

    def __repr__(self):
        return f'ComicsAPI(endpoint="{self.endpoint}", title="{self.title}", date="{self.date}")'

    @property
    def date(self):
        """
        Returns string formatted comic strip date.

        Returns:
            str: String formatted comic strip date.
        """
        return datetime.strftime(self._date, "%Y-%m-%d")

    def download(self, path=None, retries=5, base_delay=0.5):
        """
        Downloads comic strip. Downloads as a PNG file if no image endpoint is specified.

        Args:
            path (pathlib.Path | str): Path to export file. If no path is specified,
                the comic will be exported to the current working directory as '{endpoint}.png',
                with endpoint being the comic strip endpoint (e.g., Calvin and Hobbes -->
                calvinandhobbes). Defaults to None.
            retries (int): Number of retries if image not found. Defaults to 5.
            base_delay (float): Base delay between retries. Defaults to 0.5 seconds.

        Raises:
            InvalidDateError: If no image URL could be found after retries.
        """
        # If path is None or directory, set default path to current working directory
        if path is None or os.path.isdir(path):
            path = os.path.join(path or os.getcwd(), f"{self.endpoint}.png")

        response = self.stream(retries=retries, base_delay=base_delay)
        image = Image.open(BytesIO(response.content)).convert("RGB")
        image.save(path, format="PNG", quality=100)

    def show(self, retries=5, base_delay=0.5):
        """
        Shows comic strip in Jupyter notebook if available, otherwise opens in default image viewer.

        Args:
            retries (int): Number of retries if image not found. Defaults to 5.
            base_delay (float): Base delay between retries. Defaults to 0.5 seconds.

        Raises:
            InvalidDateError: If no image URL could be found after retries.
        """
        # Open the image in the default viewer if not in Jupyter notebook
        image = Image.open(
            BytesIO(self.stream(retries=retries, base_delay=base_delay).content)
        ).convert("RGB")
        image.show()
        # Else, display the image in Jupyter notebook if available
        with contextlib.suppress(ImportError, NameError):
            from IPython.display import display

            get_ipython
            display(image)

    def stream(self, retries=5, base_delay=0.5):
        """
        Streams comic strip response.

        Args:
            retries (int): Number of retries if image not found. Defaults to 5.
            base_delay (float): Base delay between retries. Defaults to 0.5 seconds.

        Raises:
            InvalidDateError: If no image URL could be found after retries.

        Returns:
            requests.models.Response: Streamed comic strip response.
        """
        # note: we don't need playwright to get image streams; which is good
        # because playwright doesn't let us get the raw bytes of the page anyways.
        return self._get_response(self.image_url_with_retries(retries, base_delay), stream=True)

    @property
    def image_url(self):
        """
        Returns comic strip image URL. Fetches page using Playwright first, then falls back to requests
        if Playwright is not forced; otherwise, raises PlaywrightError.

        Raises:
            ComicsPlaywrightError: If no image URL could be found for the requested date.
            ComicsBlockedError: If GoComics' CDN blocked the request.

        Returns:
            str: Comic strip image URL.
        """
        return self._extract_image_url_from_response(self._fetch_page())

    def _fetch_page(self, bypass_cache=False):
        """
        Fetches the comic strip page using Playwright, falling back to requests if Playwright
        is not forced.

        Args:
            bypass_cache (bool): Whether to ignore cached responses. Defaults to False.

        Raises:
            ComicsPlaywrightError: If Playwright failed or was blocked and is forced.
            ComicsBlockedError: If GoComics' CDN blocked the request.
            InvalidDateError: If the comic strip page could not be found.

        Returns:
            requests.models.Response: Response object for the comic strip page.
        """
        get_playwright, get_requests = self._get_response_playwright, self._get_response
        if bypass_cache:
            get_playwright = partial(unwrap(type(self)._get_response_playwright), self)
            get_requests = partial(unwrap(type(self)._get_response), self)
        try:
            return get_playwright(self.url)
        except (PlaywrightError, ComicsBlockedError) as ex:
            if self._force_playwright is True:
                # Preserve original Playwright error message for visibility
                raise ComicsPlaywrightError(str(ex)) from ex
            # A 429 is a rate limit: the requests fallback would only add another throttled
            # request and mask the Retry-After, so surface the rate limit instead.
            if isinstance(ex, ComicsBlockedError) and ex.status_code == 429:
                raise
            return get_requests(self.url)

    def image_url_with_retries(self, retries=5, base_delay=0.5):
        """
        Retry wrapper for image_url property. A ComicsBlockedError is not retried.

        Args:
            retries (int): Number of retries if image not found. Defaults to 5.
            base_delay (float): Base delay between retries. Defaults to 0.5 seconds.

        Raises:
            InvalidDateError: If no image URL could be found after retries.
            ComicsPlaywrightError: If no image URL could be found for the requested date.
            ComicsBlockedError: If GoComics' CDN blocked the request.

        Returns:
            str: Comic strip image URL.
        """
        # Retry logic for image_url property
        for i in range(retries + 1):
            try:
                return self._extract_image_url_from_response(self._fetch_page(bypass_cache=i > 0))
            # Handle specific InvalidDateError to retry
            except InvalidDateError:
                if i < retries:
                    time.sleep(base_delay * (2**i))
                else:
                    raise InvalidDateError(
                        f"Could not find image URL for {self.date} after {retries} retries."
                    )

    def _extract_image_url_from_response(self, r):
        """
        Extracts comic strip image URL from the response.

        Args:
            r (requests.models.Response): Response object from GoComics.

        Raises:
            InvalidDateError: If no image URL could be found for the requested date.

        Returns:
            str: Comic strip image URL.
        """
        # Get the HTML content of the comic strip page
        comic_html = BeautifulSoup(r.content, "html.parser")

        # GoComics silently serves today's comic at future URLs if the comic hasn't been published yet.
        # This is a server-side reroute (not an HTTP redirect), so we can't detect it via response URL.
        # Primary check: extract the actual date from the canonical link URL.
        canonical = comic_html.find("link", rel="canonical")
        if canonical and canonical.get("href"):
            url_date_match = re.search(r"/(\d{4})/(\d{2})/(\d{2})", canonical["href"])
            if url_date_match:
                served_date = datetime(
                    int(url_date_match.group(1)),
                    int(url_date_match.group(2)),
                    int(url_date_match.group(3)),
                ).date()
                if served_date != self._date:
                    raise InvalidDateError(
                        f"GoComics silently served the {served_date} strip instead of the requested {self.date}."
                    )

        # First, try extracting the image URL from the og:image property
        meta = comic_html.find("meta", property="og:image")
        if meta:
            return meta["content"]

        # If not found, try extracting image URL from ld+json script tag within the correct container
        viewer_div = comic_html.find(
            "div",
            class_=lambda c: c and c.startswith("ShowComicViewer_showComicViewer__comic"),
        )
        if viewer_div:
            script_tag = viewer_div.find("script", type="application/ld+json")
            if script_tag:
                with contextlib.suppress(json.JSONDecodeError):
                    json_data = json.loads(script_tag.string.strip())
                    src = json_data.get("contentUrl")
                    if src:
                        return src

        # If all else fails, raise an error
        raise InvalidDateError(
            f'"{self.date}" is not a valid date for comic "{self.title}" or image could not be found.'
        )

    @property
    def url(self):
        """
        Constructs GoComics URL with date.

        Returns:
            str: GoComics URL with date.
        """
        strf_datetime = datetime.strftime(self._date, "%Y/%m/%d")
        return f"{_BASE_URL}/{self.endpoint}/{strf_datetime}"

    @bypass_comics_cache
    @lru_cache(maxsize=128)
    def _get_response_playwright(self, url):
        """
        Gets response for queried GoComics URL (using PlayWright).

        Args:
            url (str): Argument for page.goto.

        Raises:
            PlaywrightError: If Playwright encounters an error or the page is not found.
            ComicsBlockedError: If GoComics' CDN blocked every browser that could be launched.

        Returns:
            requests.models.Response: Response object for the queried URL.
        """
        def _page_response(html):
            # Playwright can't hand back the raw bytes requests expects, so wrap the rendered
            # HTML in a Response-shaped object the extraction code can read.
            resp = MagicMock(spec=Response)
            resp.status_code = 400
            resp.text = html
            resp.content = html.encode()
            return resp

        with sync_playwright() as p:
            # Try any of the following browsers. If one of them succeeds, go ahead; otherwise collect the last error.
            browsers = [p.webkit, p.firefox, p.chromium]
            last_error = None
            blocked = []
            blocked_response = None
            # A page that cleared the challenge but never rendered og:image (e.g. a slow or
            # half render). Kept so a later engine can supersede it, and returned as a last
            # resort so extraction raises the usual InvalidDateError.
            incomplete_page = None
            for browser in browsers:
                launched_browser = None
                try:
                    launched_browser, page = _launch_page(browser)
                    # Explicit timeout prevents indefinite hangs in CI (default is 30s per action).
                    r = page.goto(url, timeout=15000)
                    if r is not None:
                        # BunnyCDN serves its JS proof-of-work challenge with HTTP 403 (it used
                        # to be 200). The challenge page sets data-pow on <body>; the real
                        # comic page does not. We wait until it disappears, which signals the
                        # PoW was submitted and the CDN redirected back to the actual page.
                        if page.evaluate("!!document.body && document.body.hasAttribute('data-pow')"):
                            try:
                                # Guard document.body: during the challenge redirect it is
                                # briefly null, and on WebKit the thrown "null is not an object"
                                # aborts the wait instead of retrying. A null body means the next
                                # document hasn't attached yet, so keep waiting.
                                page.wait_for_function(
                                    "() => document.body && !document.body.hasAttribute('data-pow')",
                                    timeout=20000,
                                )
                            except PlaywrightTimeoutError:
                                blocked.append(f"{browser.name}: challenge did not clear")
                                continue
                            # page.content() raises while the redirect is still navigating.
                            page.wait_for_load_state("domcontentloaded")
                        elif 400 <= r.status < 600:
                            print(f"HTTP error {r.status} for {url} with {browser.name}")
                            if r.status not in (403, 429):
                                continue
                            blocked.append(f"{browser.name}: HTTP {r.status}")
                            blocked_response = r
                            # A 429 is a rate limit on this client/network: every other engine
                            # would be throttled too, so stop rather than pile on more requests
                            # and push the Retry-After window out further.
                            if r.status == 429:
                                break
                            continue
                        # The comic's image is carried by an og:image meta tag rendered into the
                        # page head. On slow machines page.content() can fire before that tag is
                        # present, above all right after the challenge redirect, yielding challenge
                        # or half-rendered HTML and a spurious InvalidDateError. Wait for the tag so
                        # the content we read is the real comic page; a missing date never renders
                        # it, so the timeout simply falls through to the usual extraction error.
                        try:
                            page.wait_for_selector(
                                "meta[property='og:image']", state="attached", timeout=10000
                            )
                        except PlaywrightTimeoutError:
                            # og:image hasn't rendered. On a slow machine an engine can fall
                            # behind here, above all right after the challenge redirect, so
                            # returning this page now would raise a spurious InvalidDateError.
                            # Keep it as a fallback but let the remaining engines try to produce
                            # a fully rendered page.
                            incomplete_page = page.content()
                            continue
                        return _page_response(page.content())
                except (PlaywrightError, PlaywrightTimeoutError) as ex:
                    last_error = ex
                    print(f"Playwright error with {browser.name}: {ex}")
                finally:
                    if launched_browser is not None:
                        with contextlib.suppress(Exception):
                            launched_browser.close()

            if blocked:
                raise ComicsBlockedError(
                    f"GoComics blocked the request for {url} ({'; '.join(blocked)}). "
                    "The CDN (BunnyCDN Bunny Shield) is rejecting this client or network.",
                    status_code=getattr(blocked_response, "status", None),
                    headers=getattr(blocked_response, "headers", None),
                )

            # Every engine cleared the challenge but none rendered og:image in time. Hand back
            # the last page so extraction raises the usual InvalidDateError, which also covers a
            # genuinely missing date that never renders the tag.
            if incomplete_page is not None:
                return _page_response(incomplete_page)

            base_msg = (
                "Ensure Playwright browsers are installed by running:\n\n"
                "    python -m playwright install --with-deps\n\n"
                "This installs the required browser binaries."
            )
            if last_error is not None:
                # Include the last error to provide actionable context to callers
                raise PlaywrightError(f"{last_error}\n\n{base_msg}") from last_error

            raise PlaywrightError(base_msg)

    @bypass_comics_cache
    @lru_cache(maxsize=128)
    def _get_response(self, *args, **kwargs):
        """
        Gets response for queried URL (using requests).

        Args:
            args (tuple): Arguments for requests.get.
            kwargs (dict): Keyword arguments for requests.get.

        Raises:
            InvalidDateError: If the comic strip is not found for the queried date.
            ComicsBlockedError: If GoComics' CDN answered with HTTP 403 or 429, or an anti-bot
                challenge page, instead of the comic page.

        Returns:
            requests.models.Response: Response object for the queried URL.
        """
        headers = kwargs.pop("headers", {})
        # Use browser-like headers as a best-effort fallback when Playwright is unavailable.
        # Note: requests cannot solve BunnyCDN's JS proof-of-work challenge — only Playwright can.
        headers.setdefault(
            "User-Agent",
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        )
        headers.setdefault(
            "Accept",
            "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
            "image/webp,image/apng,*/*;q=0.8",
        )
        headers.setdefault("Accept-Language", "en-US,en;q=0.9")
        r = requests.get(*args, headers=headers, verify=False, timeout=10)
        # GoComics answers a missing strip with HTTP 200, so 403 and 429 are the CDN rejecting
        # or rate limiting this client, never a missing date.
        if r.status_code in (403, 429):
            raise ComicsBlockedError(
                f"GoComics returned HTTP {r.status_code} for {args[0]}. "
                "The request was blocked by BunnyCDN Bunny Shield.",
                status_code=r.status_code,
                headers=r.headers,
            )
        try:
            r.raise_for_status()
        except requests.exceptions.HTTPError as e:
            raise InvalidDateError(f"Comic strip not found for {args[0]}") from e

        # Detect BunnyCDN anti-bot challenge page (served as HTTP 200 with JS challenge).
        # This happens when the CDN doesn't believe the client is a real browser. Match the
        # challenge's `data-pow` marker: real pages also embed a `/.bunny-shield/` script.
        if b"data-pow" in r.content[:4096]:
            raise ComicsBlockedError(
                f"GoComics returned an anti-bot challenge page for {args[0]}. "
                "The request was blocked by BunnyCDN Bunny Shield."
            )

        return r
