"""JSON over HTTP: the GPU engines and the Vast API."""
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
import json
import urllib.error
import urllib.request
from urllib.parse import urlsplit

MAX_RESPONSE_BYTES = 16 << 20
_ORIG_URLOPEN = urllib.request.urlopen


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(
    urllib.request.HTTPHandler(),
    urllib.request.HTTPSHandler(),
    _NoRedirect(),
)


def open_url(url_or_req: str | urllib.request.Request, *, timeout: float = 30):
    """Opens an http(s) URL without following redirects (prevents blind SSRF and cross-host Bearer leaks)."""
    url = url_or_req.full_url if isinstance(url_or_req, urllib.request.Request) else str(url_or_req)
    scheme = urlsplit(url).scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"unsupported URL scheme: {scheme!r}")
    if urllib.request.urlopen is not _ORIG_URLOPEN:
        return urllib.request.urlopen(url_or_req, timeout=timeout)
    return _OPENER.open(url_or_req, timeout=timeout)


def read_bounded(resp, max_bytes: int = MAX_RESPONSE_BYTES) -> bytes:
    try:
        raw = resp.read(max_bytes + 1)
    except TypeError:
        raw = resp.read()
    if len(raw) > max_bytes:
        raise ValueError(f"HTTP response exceeded {max_bytes} bytes")
    return raw


def parse_retry_after(headers) -> float | None:
    """Seconds from an HTTP `Retry-After` header (delta-seconds or HTTP-date), or None when absent/invalid."""
    raw = headers.get("Retry-After") if headers else None
    if not raw:
        return None
    try:
        return max(0.0, float(raw.strip()))
    except ValueError:
        try:
            when = parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        return max(0.0, (when - datetime.now(UTC)).total_seconds())


class HTTPStatusError(RuntimeError):
    """An HTTP error answer. `status` says whose fault: 4xx the request's, 5xx the server's."""

    def __init__(self, status: int, message: str, *, retry_after: float | None = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def request_json(method: str, url: str, body: dict | None = None, headers: dict | None = None,
                 timeout: float = 30) -> dict:
    req = urllib.request.Request(
        url,
        data=None if body is None else json.dumps(body).encode(),
        method=method,
        headers={"Content-Type": "application/json", "User-Agent": "classeur/0.1", **(headers or {})},
    )
    try:
        with open_url(req, timeout=timeout) as resp:
            raw = read_bounded(resp)
    except urllib.error.HTTPError as e:  # the body says why (bad key, out of memory, unknown model)
        raise HTTPStatusError(
            e.code,
            f"HTTP {e.code}: {' '.join(e.read(4096).decode(errors='replace').split())[:300]}",
            retry_after=parse_retry_after(e.headers),
        ) from e
    return json.loads(raw) if raw.strip() else {}
