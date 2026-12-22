"""
CallRail API v3 HTTP client.

Thin wrapper around the REST API with:
- Token auth via header
- Automatic retry on 429 / 5xx / network errors with exponential backoff
- Request timeouts
- Transparent pagination helper
- URL-encoded path segments (resists ID-based path traversal)
- Redirects disabled (no exfil to attacker-controlled URLs)
- Context-manager friendly (call .close() or `with`)

API docs: https://apidocs.callrail.com/
"""
from __future__ import annotations

import logging
import os
import time
from collections.abc import Iterator
from pathlib import Path
from types import TracebackType
from typing import Any
from urllib.parse import quote, urljoin

import requests
from requests import Response
from requests.exceptions import (
    ChunkedEncodingError,
    RequestException,
    Timeout,
)
from requests.exceptions import (
    ConnectionError as RequestsConnectionError,
)

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.callrail.com/v3/"
DEFAULT_TIMEOUT: tuple[float, float] = (5.0, 20.0)  # (connect, read)
DEFAULT_MAX_RETRIES = 3
DEFAULT_PER_PAGE = 100
MAX_PER_PAGE = 250
MAX_RETRY_DELAY_SECONDS = 60.0
RETRYABLE_NETWORK_ERRORS: tuple[type[BaseException], ...] = (
    RequestsConnectionError,
    Timeout,
    ChunkedEncodingError,
)

# Originally discovered empirically (10 values); CallRail has since
# documented the full set of 24 at apidocs.callrail.com (#available-colors).
# Live-verified 2026-07-03: create_tag(color="cyan1") succeeds. The old
# 10-value tuple was rejecting 14 documented-valid colors. Any value
# outside this set returns 400 "Color is not included in the list".
VALID_TAG_COLORS: tuple[str, ...] = (
    "gray1", "gray2",
    "blue1", "blue2",
    "cyan1", "cyan2",
    "purple1", "purple2",
    "pink1", "pink2", "pink3", "pink4",
    "red1", "red2",
    "orange1", "orange2", "orange3", "orange4",
    "yellow1", "yellow2",
    "green1", "green2", "green3", "green4",
)


class CallRailError(RuntimeError):
    """Raised when the CallRail API returns an error we cannot retry past."""

    def __init__(self, message: str, status: int | None = None, body: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.body = body


def _safe_path(path: str) -> str:
    """URL-encode each path segment so an untrusted ID containing slashes,
    encoded slashes, control chars, or whitespace cannot escape the API
    base path. Dot-segments (`.` and `..`) are explicitly rejected because
    `quote()` leaves them alone (dots are unreserved in RFC 3986) and
    `urljoin` would then resolve them, defeating the whole purpose.

    >>> _safe_path("a/ACC1/calls/CAL_normal.json")
    'a/ACC1/calls/CAL_normal.json'
    >>> _safe_path("a/ACC1/calls/../../etc/passwd.json")
    Traceback (most recent call last):
    ...
    callrail_mcp.client.CallRailError: Path segment '..' is not allowed (would escape the API base path).
    """
    if not path:
        return ""
    # Strip leading slashes so urljoin keeps the base_url path component.
    stripped = path.lstrip("/")
    if not stripped:
        return ""
    out: list[str] = []
    for segment in stripped.split("/"):
        if segment in ("", ".", ".."):
            # An empty segment ('//' in input) or dot-segment would let
            # urljoin walk out of the API path. Refuse.
            raise CallRailError(
                f"Path segment {segment!r} is not allowed (would escape the API base path)."
            )
        # Reject control characters / NULs that some servers / proxies handle weirdly.
        if any(ord(c) < 0x20 or ord(c) == 0x7f for c in segment):
            raise CallRailError(
                f"Path segment {segment!r} contains a control character."
            )
        try:
            out.append(quote(segment, safe=""))
        except UnicodeError as e:
            raise CallRailError(f"Path segment {segment!r} cannot be URL-encoded: {e}") from e
    return "/".join(out)


def _load_api_key() -> str:
    """Load API key from env var or ~/.config/callrail/api-key.txt.

    Supports both `~` (user home) and `$VAR` expansion in
    CALLRAIL_API_KEY_FILE. Warns if the file is group/world-readable
    (mode 600 strongly recommended for credential files).
    """
    key = os.environ.get("CALLRAIL_API_KEY", "").strip()
    if key:
        return key
    raw_path = os.environ.get("CALLRAIL_API_KEY_FILE")
    if raw_path:
        # Expand both env vars and ~. Without expandvars, paths like
        # "$HOME/keys/file" resolve to the literal string and fail.
        key_path = Path(os.path.expandvars(raw_path)).expanduser()
    else:
        key_path = Path.home() / ".config" / "callrail" / "api-key.txt"
    if key_path.exists():
        # Warn (don't error) on lax permissions: the API key is a secret
        # and credential files should be mode 600 (owner-read-only).
        # Skip on Windows: NTFS doesn't have POSIX mode bits, and
        # `Path.stat().st_mode` returns synthetic values (typically 0o666)
        # that would trigger this warning on every load. NTFS permissions
        # are managed via ACLs, not chmod.
        if os.name != "nt":
            try:
                mode = key_path.stat().st_mode
                if mode & 0o077:
                    logger.warning(
                        "CallRail API key file %s has lax permissions (mode %o); "
                        "recommended: chmod 600 %s",
                        key_path, mode & 0o777, key_path,
                    )
            except OSError:
                pass  # Permission check is best-effort.
        return key_path.read_text().strip()
    raise CallRailError(
        "No CallRail API key found. Set CALLRAIL_API_KEY env var or place the "
        f"key in {key_path} (mode 600). Get a key at: "
        "https://app.callrail.com/settings/api-keys"
    )


class CallRailClient:
    """HTTP client for the CallRail REST API v3.

    Args:
        api_key: CallRail API key. Falls back to `CALLRAIL_API_KEY` env var
            or ~/.config/callrail/api-key.txt.
        base_url: Override the API base URL (useful for testing).
        timeout: Per-request timeout in seconds.
        max_retries: Max retries on 429 / 5xx before raising.
    """

    _account_id: str | None = None

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float | tuple[float, float] = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> None:
        # Strip leading/trailing whitespace and any embedded newlines that
        # commonly come from copy-paste mistakes. Without this, requests
        # raises a cryptic "Invalid leading whitespace ... in header value".
        raw = api_key if api_key is not None else _load_api_key()
        self.api_key = raw.strip().replace("\n", "").replace("\r", "")
        if not self.api_key:
            raise CallRailError("CallRail API key is empty after stripping whitespace.")
        self.base_url = base_url if base_url.endswith("/") else base_url + "/"
        self.timeout = timeout
        self.max_retries = max_retries
        self.session = requests.Session()
        # Disable redirects: the CallRail API never legitimately redirects, and
        # following one could exfiltrate the Authorization header to whatever
        # host the redirect points to.
        self.session.max_redirects = 0
        self.session.headers.update(
            {
                "Authorization": f"Token token={self.api_key}",
                "Accept": "application/json",
                "User-Agent": "callrail-mcp/1.4.0 (+https://github.com/pghdma/callrail-mcp)",
                # Documented convention for third-party integrations.
                "Request-From": "callrail-mcp",
            }
        )

    # ---- context-manager / cleanup ----

    def close(self) -> None:
        """Close the underlying HTTP session and release sockets."""
        self.session.close()

    def __enter__(self) -> CallRailClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    # ---- low-level ----

    @staticmethod
    def _clamp_delay(value: float) -> float:
        """Clamp a sleep value to [0, MAX_RETRY_DELAY_SECONDS]. Negative
        values from a bad Retry-After header would crash time.sleep()."""
        return max(0.0, min(value, MAX_RETRY_DELAY_SECONDS))

    @staticmethod
    def _parse_retry_after(value: str | None, attempt: int) -> float:
        """RFC 7231: Retry-After can be seconds-int OR HTTP-date. Fall back
        to exponential backoff if neither parses. Cap at MAX_RETRY_DELAY_SECONDS
        so a misbehaving server can't pin us for hours, and floor at 0 so a
        hostile/buggy server can't crash time.sleep() with a negative value."""
        default = float(2 ** attempt)
        if not value:
            return CallRailClient._clamp_delay(default)
        try:
            return CallRailClient._clamp_delay(float(value))
        except (TypeError, ValueError):
            pass
        try:
            from datetime import datetime, timezone
            from email.utils import parsedate_to_datetime
            target = parsedate_to_datetime(value)
            if target.tzinfo is None:
                target = target.replace(tzinfo=timezone.utc)
            secs = (target - datetime.now(timezone.utc)).total_seconds()
            return CallRailClient._clamp_delay(secs)
        except (TypeError, ValueError, IndexError):
            return CallRailClient._clamp_delay(default)

    # Methods we'll retry on 5xx. POST is excluded because it's not
    # idempotent; retrying after the server received but failed to
    # respond could create duplicate resources (e.g. duplicate trackers
    # at $3/mo each). 429 is still retried for all methods because the
    # server hasn't processed the request yet.
    _IDEMPOTENT_METHODS: frozenset[str] = frozenset({"GET", "PUT", "DELETE", "HEAD", "OPTIONS"})

    def _request(self, method: str, path: str, **kwargs: Any) -> Response:
        """Do one HTTP request with retry/backoff on 429, transient network
        errors, and 5xx (only for idempotent methods: POST is NOT retried
        on 5xx to avoid double-writes). Path is URL-encoded segment-by-segment
        to resist path traversal via untrusted IDs."""
        url = urljoin(self.base_url, _safe_path(path))
        kwargs.setdefault("timeout", self.timeout)
        # Defense in depth: the session already disables redirects.
        kwargs.setdefault("allow_redirects", False)
        method_upper = method.upper()
        is_idempotent = method_upper in self._IDEMPOTENT_METHODS

        last_exc: BaseException | None = None
        resp: Response | None = None
        # True once an attempt may have reached CallRail and been processed
        # (a 5xx, or a network error after the request was sent). A 429 is
        # a refusal, so it never counts.
        maybe_processed = False
        for attempt in range(self.max_retries + 1):
            try:
                resp = self.session.request(method, url, **kwargs)
            except RETRYABLE_NETWORK_ERRORS as e:
                last_exc = e
                # A connect timeout means the request was never sent.
                if not isinstance(e, requests.exceptions.ConnectTimeout):
                    maybe_processed = True
                # Network errors: only retry for idempotent methods. A
                # connection-reset on a POST might mean the server already
                # processed the create; retrying would duplicate.
                if attempt < self.max_retries and is_idempotent:
                    delay = self._clamp_delay(float(2 ** attempt))
                    logger.warning(
                        "CallRail %s for %s; retrying in %.1fs (attempt %d/%d)",
                        type(e).__name__, url, delay, attempt + 1, self.max_retries + 1,
                    )
                    time.sleep(delay)
                    continue
                raise CallRailError(
                    f"Network error talking to CallRail after {attempt + 1} attempts: "
                    f"{type(e).__name__}: {e}"
                ) from e
            except RequestException as e:
                # Non-retryable requests-level error (e.g. SSL, invalid URL)
                raise CallRailError(
                    f"Request to CallRail failed: {type(e).__name__}: {e}"
                ) from e
            except UnicodeError as e:
                # A lone surrogate in a query value fails inside urllib's
                # encoder, not in `requests`, so it is not a RequestException.
                raise CallRailError(
                    f"Request to CallRail could not be encoded: {e}"
                ) from e

            # CallRail responds 429 with Retry-After on rate limit (documented:
            # 1,000 requests/hour and 10,000/day; SMS send 150/hour; outbound
            # calls 100/hour).
            # Safe to retry any method: server didn't accept the request.
            if resp.status_code == 429 and attempt < self.max_retries:
                delay = self._parse_retry_after(resp.headers.get("Retry-After"), attempt)
                logger.warning("CallRail 429; sleeping %.1fs (attempt %d)", delay, attempt + 1)
                time.sleep(delay)
                continue
            # 5xx: only retry for idempotent methods. A 502 on POST might
            # mean the server processed the request but the response was
            # lost; retrying would create a duplicate.
            if 500 <= resp.status_code < 600 and attempt < self.max_retries and is_idempotent:
                maybe_processed = True
                delay = self._clamp_delay(float(2 ** attempt))
                logger.warning("CallRail %d; retrying in %.1fs (attempt %d)", resp.status_code, delay, attempt + 1)
                time.sleep(delay)
                continue
            # Let delete() tell a first-attempt 404 (really missing) from a
            # 404 on a retry (the first attempt most likely succeeded and
            # the response was lost).
            resp.callrail_attempts = attempt + 1  # type: ignore[attr-defined]
            resp.callrail_maybe_processed = maybe_processed  # type: ignore[attr-defined]
            return resp

        # Should be unreachable; keeps type checker happy. Raise rather than
        # assert so behavior is identical under `python -O` (which strips
        # asserts) and so bandit's B101 does not fire on a hot path.
        if resp is not None:
            return resp
        if last_exc is None:  # pragma: no cover - defensive
            raise CallRailError("Exhausted retries with no response or error.")
        raise CallRailError(f"Exhausted retries: {last_exc}") from last_exc

    def _parse(self, resp: Response, method: str, path: str) -> dict[str, Any]:
        """Validate response status and parse JSON. Raises CallRailError on non-2xx,
        non-JSON, non-object payloads, or unexpected redirects."""
        if 300 <= resp.status_code < 400:
            raise CallRailError(
                f"Unexpected redirect from CallRail ({resp.status_code} for "
                f"{method} {path}). Redirects are disabled to prevent token "
                f"leakage to attacker-controlled hosts.",
                status=resp.status_code,
                body=(resp.headers.get("Location", "") or resp.text[:500]),
            )
        if resp.status_code >= 400:
            raise CallRailError(
                f"CallRail API returned {resp.status_code} for {method} {path}",
                status=resp.status_code,
                body=resp.text[:2000],
            )
        if resp.status_code == 204 or not resp.content:
            return {}
        try:
            data: Any = resp.json()
        except ValueError as e:
            raise CallRailError(
                f"Non-JSON response from {method} {path}: {e}",
                status=resp.status_code,
                body=resp.text[:500],
            ) from e
        if not isinstance(data, dict):
            raise CallRailError(
                f"Expected JSON object from {method} {path}, got "
                f"{type(data).__name__}.",
                status=resp.status_code,
                body=str(data)[:500],
            )
        return data

    def get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """GET `path` and return parsed JSON. Raises CallRailError on non-2xx."""
        resp = self._request("GET", path, params=params or {})
        return self._parse(resp, "GET", path)

    def post(self, path: str, body: dict[str, Any] | None = None, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """POST `path` with JSON body. Returns parsed JSON."""
        resp = self._request("POST", path, json=body or {}, params=params or {})
        return self._parse(resp, "POST", path)

    def put(self, path: str, body: dict[str, Any] | None = None, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """PUT `path` with JSON body. Used for partial updates per CallRail's REST conventions."""
        resp = self._request("PUT", path, json=body or {}, params=params or {})
        return self._parse(resp, "PUT", path)

    def delete(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """DELETE `path`. CallRail returns 204 on success.

        A 404 after an earlier attempt that may have been processed (a 5xx
        or a dropped connection) is reported as success with `already_gone`:
        that attempt almost certainly deleted the resource and only the
        response was lost. A first-attempt 404, or a 404 after nothing but
        429 refusals, is still an error."""
        resp = self._request("DELETE", path, params=params or {})
        attempts = getattr(resp, "callrail_attempts", 1)
        if resp.status_code == 404 and getattr(resp, "callrail_maybe_processed", False):
            logger.warning(
                "DELETE %s returned 404 on attempt %d; treating as already deleted.",
                path, attempts,
            )
            return {"deleted": True, "already_gone": True, "attempts": attempts}
        return self._parse(resp, "DELETE", path)

    # ---- mid-level helpers ----

    def resolve_account_id(self, account_id: str | None = None) -> str:
        """Return the account to operate on. Priority: the explicit argument,
        then the CALLRAIL_ACCOUNT_ID environment variable, then the first
        account the key can see. That lookup is cached on the client because
        every tool call otherwise paid for an extra GET /a.json."""
        if account_id:
            return account_id
        env_id = os.environ.get("CALLRAIL_ACCOUNT_ID", "").strip()
        if env_id:
            return env_id
        if self._account_id is not None:
            return self._account_id
        data = self.get("a.json")
        accounts = data.get("accounts") or data.get("agencies") or []
        # Defensive: a dict here would raise raw KeyError on accounts[0]
        # below (uncaught by tool bodies, which only catch CallRailError).
        if not isinstance(accounts, list):
            raise CallRailError(
                f"Unexpected accounts type from CallRail: "
                f"{type(accounts).__name__}; expected list."
            )
        if not accounts:
            raise CallRailError("No CallRail accounts accessible with this API key")
        first = accounts[0]
        if not isinstance(first, dict):
            raise CallRailError(
                f"Unexpected accounts[0] type from CallRail: "
                f"{type(first).__name__}; expected dict."
            )
        first_id = first.get("id")
        if not isinstance(first_id, str):
            raise CallRailError(
                f"Unexpected account.id type from CallRail: {type(first_id).__name__}"
            )
        self._account_id = first_id
        return first_id

    def paginate(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        items_key: str | None = None,
        max_pages: int = 50,
        stats: dict[str, Any] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Yield items across pages. Stops at `max_pages` to avoid runaways.

        Args:
            path: API path (e.g. `a/{id}/calls.json`).
            params: Query params. Auto-fills page and per_page.
            items_key: Which top-level array to yield from. If None, auto-detects.
            stats: Optional dict updated in place with pagination facts, so
                callers can surface silent truncation instead of reporting a
                capped total as if it were complete. Keys set:
                `pages_fetched`, `items_yielded`, `total_records` (server
                figure when present), `truncated` (True when the max_pages
                cap or an empty page stopped us before the last page),
                `max_pages`.
            max_pages: Safety cap.
        """
        params = dict(params or {})
        # Clamp per_page same as the listing tools so paginate() is safe to
        # call directly with caller-supplied values.
        raw_pp = params.get("per_page", DEFAULT_PER_PAGE)
        try:
            pp = int(raw_pp)
        except (TypeError, ValueError):
            pp = DEFAULT_PER_PAGE
        params["per_page"] = max(1, min(pp, MAX_PER_PAGE))
        if stats is not None:
            stats.update({
                "pages_fetched": 0, "items_yielded": 0,
                "total_records": None, "truncated": False,
                "max_pages": max_pages,
            })
        page = 1
        while page <= max_pages:
            params["page"] = page
            data = self.get(path, params)
            if stats is not None:
                stats["pages_fetched"] = page
                if isinstance(data.get("total_records"), int):
                    stats["total_records"] = data["total_records"]
            key = items_key
            if key is None:
                # Heuristic: find the first list-valued key
                for k, v in data.items():
                    if isinstance(v, list):
                        key = k
                        break
            if not key or not data.get(key):
                promised = data.get("total_pages")
                if stats is not None and isinstance(promised, int) and promised > page:
                    # An empty page before the last one: items are missing.
                    stats["truncated"] = True
                break
            items = data[key]
            # Defensive: a malformed response with a STRING where the
            # items array belongs would make `yield from` emit single
            # characters; consumers then crash on 'str'.get(). Treat
            # non-list items as end-of-data with a warning.
            if not isinstance(items, list):
                logger.warning(
                    "paginate(%s): expected list under %r, got %s; "
                    "stopping pagination.", path, key, type(items).__name__,
                )
                break
            # Yield only dict items. Every CallRail collection contains
            # objects; a non-dict item (malformed/partial response) would
            # crash consumers on item.get() with a raw AttributeError,
            # uncatchable by tool bodies, which only catch CallRailError.
            skipped = 0
            for item in items:
                if isinstance(item, dict):
                    if stats is not None:
                        stats["items_yielded"] += 1
                    yield item
                else:
                    skipped += 1
            if skipped:
                logger.warning(
                    "paginate(%s): skipped %d non-dict item(s) on page %d.",
                    path, skipped, page,
                )
            # Use total_pages when present and >0 to detect end-of-results.
            # Some endpoints omit it or report 0; in those cases fall back
            # to "stop on empty page" (handled by the not data.get(key)
            # check at the top of the next iteration). Previously we used
            # `data.get("total_pages", 1)` which silently truncated to
            # page 1 whenever total_pages was missing.
            total_pages = data.get("total_pages")
            # Defensive coercion: a malformed response with a string
            # total_pages ("5") would raise TypeError in the min()
            # comparison below, leaking a raw exception through the
            # generator into tool bodies (which only catch CallRailError).
            # Treat uncoercible values as missing → stop-on-empty-page.
            if total_pages is not None and not isinstance(total_pages, int):
                try:
                    total_pages = int(total_pages)
                except (TypeError, ValueError):
                    total_pages = None
            # Defensive: don't trust server-reported total_pages above
            # max_pages. A misbehaving / misconfigured server returning
            # `total_pages: 999999` shouldn't pin the iterator against the
            # caller's intended cap. Just stop at max_pages.
            if total_pages and page >= min(total_pages, max_pages):
                if stats is not None and total_pages > max_pages:
                    # Exiting via break, so the while/else clause below never
                    # runs; record the truncation here instead.
                    stats["truncated"] = True
                break
            page += 1
        else:
            # `while/else`: this clause only runs if the loop exits via the
            # condition becoming false (i.e. page > max_pages), NOT via
            # break. So this fires precisely when we hit the cap.
            if stats is not None:
                stats["truncated"] = True
            logger.warning(
                "paginate(%s) hit max_pages cap of %d; remaining pages not fetched.",
                path, max_pages,
            )
