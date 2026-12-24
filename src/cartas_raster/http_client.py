"""Polite HTTP client for the DHN hosts.

``assets.marinha.mil.br`` presents a certificate whose issuer (AC Defesa,
GlobalSign) is not sent in the handshake. Browsers fetch that intermediate
via AIA; Python's ``ssl`` does not, and it has no API to supply that
certificate only as untrusted chain glue. ``SSLContext.load_verify_locations``
inserts it as a trust anchor, so a leaf signed by AC Defesa is accepted even
if the chain never reaches GlobalSign Root R46.

That context is created once and used only after the host allowlist check.
Requests and redirects to any other host, scheme, port or userinfo are
rejected before a connection is opened. The final URL is checked again.
Responses are read in chunks and aborted above ``max_bytes`` (default 2 GiB,
the same ceiling as a GitHub release asset).

``urllib3`` keeps one TLS connection per host (HTTP keep-alive) and applies
separate connect and read timeouts. The client waits a jittered interval
between requests, backs off with jitter, and slows down further after
``429`` or ``503``. A circuit breaker stops the run after too many
consecutive connection or transient HTTP failures.
"""

from __future__ import annotations

import os
import random
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import urllib3

from cartas_raster.errors import SourceUnavailableError

USER_AGENT = (
    "cartas-raster/1.0 (+https://github.com/linuzz/cartas-raster; "
    "OpenCPN Chart Downloader catalogue)"
)
_CERT = Path(__file__).with_name("certs") / "ac-defesa-gr46-ov-tls-ca-2025.pem"
# 403 is not retried like a 5xx: one attempt, then the circuit breaker counts it.
_RETRY_STATUS = {429, 500, 502, 503, 504}
FORBIDDEN_ATTEMPTS = 1
_SLOWDOWN_STATUS = {429, 503}
_MAX_RETRY_WAIT = 60.0
_SLOWDOWN_CAP = 30.0
_CHUNK = 64 * 1024
_MAX_REDIRECTS = 5
_REDIRECT_STATUS = {301, 302, 303, 307, 308}
MAX_DOWNLOAD_BYTES = 2 * 1024 * 1024 * 1024
ALLOWED_HOSTS = frozenset({"assets.marinha.mil.br", "idem.marinha.mil.br"})
DEFAULT_MIN_INTERVAL = 1.2
DEFAULT_MAX_INTERVAL = 2.0
DEFAULT_CONNECT_TIMEOUT = 10.0
DEFAULT_READ_TIMEOUT = 60.0
DEFAULT_CIRCUIT_THRESHOLD = 5


class RejectedUrl(urllib.error.URLError):
    """The URL is not https on a Marinha host this client may talk to."""


class DownloadTooLarge(urllib.error.URLError):
    """The body grew past the streaming cap. Nothing further is read."""


def require_marinha_https(url: str) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or host not in ALLOWED_HOSTS:
        raise RejectedUrl(f"URL recusada: {url}")
    if parts.username or parts.password or parts.port not in (None, 443):
        raise RejectedUrl(f"URL recusada: {url}")
    return url


def read_bounded(response, limit: int, chunk_size: int = _CHUNK) -> bytes:
    """Read ``response`` in chunks. Abort as soon as ``limit`` is exceeded."""
    if limit < 0:
        raise DownloadTooLarge("limite de download negativo")
    chunks: list[bytes] = []
    total = 0
    while True:
        block = response.read(chunk_size)
        if not block:
            break
        total += len(block)
        if total > limit:
            raise DownloadTooLarge(f"resposta passou de {limit} bytes")
        chunks.append(block)
    return b"".join(chunks)


class _CappedStream:
    """File-like wrapper so urllib cannot slurp a redirect body in one unbounded read."""

    def __init__(self, raw, limit: int):
        self.raw = raw
        self.limit = limit
        self.total = 0

    def read(self, n=-1):
        chunks: list[bytes] = []
        remaining = None if n is None or n < 0 else n
        while remaining is None or remaining > 0:
            if self.total > self.limit:
                raise DownloadTooLarge(f"corpo do redirect passou de {self.limit} bytes")
            block = self.raw.read(_CHUNK if remaining is None else min(_CHUNK, remaining))
            if not block:
                break
            self.total += len(block)
            if self.total > self.limit:
                raise DownloadTooLarge(f"corpo do redirect passou de {self.limit} bytes")
            chunks.append(block)
            if remaining is not None:
                remaining -= len(block)
        return b"".join(chunks)

    def close(self):
        close = getattr(self.raw, "close", None)
        if close is not None:
            close()

    def __getattr__(self, name):
        return getattr(self.raw, name)


class MarinhaRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only when the next URL is still an allowed Marinha host."""

    redirect_body_limit = 64 * 1024

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        require_marinha_https(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)

    def http_error_302(self, req, fp, code, msg, headers):
        return super().http_error_302(
            req, _CappedStream(fp, self.redirect_body_limit), code, msg, headers
        )


def _marinha_ssl_context() -> ssl.SSLContext:
    """System trust store plus the AC Defesa intermediate, for Marinha hosts only.

    See the module docstring: stdlib ``ssl`` cannot use this PEM solely to
    complete a chain up to GlobalSign Root R46. Callers must not attach the
    context to a connection whose host failed ``require_marinha_https``.
    """
    context = ssl.create_default_context()
    context.load_verify_locations(cafile=str(_CERT))
    return context


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} não é um número: {raw}") from exc


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} não é um inteiro: {raw}") from exc


@dataclass
class HeadResult:
    status: int
    headers: dict[str, str]
    url: str


@dataclass
class GetResult:
    status: int
    headers: dict[str, str]
    body: bytes
    url: str


@dataclass
class UrllibTransport:
    """urllib3 pool with the Marinha allowlist, byte cap and polite pacing.

    One ``PoolManager`` is reused for the whole run, so a later request to the
    same host can ride the TLS session that is already open. ``min_interval``
    and ``max_interval`` are the jitter window in seconds (default 1.2–2.0,
    overridable with ``DHN_MIN_INTERVAL`` and ``DHN_MAX_INTERVAL``). Pass
    ``min_interval=0`` to disable the wait, as the unit tests do.
    """

    user_agent: str = USER_AGENT
    timeout: float = DEFAULT_READ_TIMEOUT
    connect_timeout: float | None = None
    min_interval: float | None = None
    max_interval: float | None = None
    retries: int = 4
    forbidden_attempts: int = FORBIDDEN_ATTEMPTS
    max_bytes: int = MAX_DOWNLOAD_BYTES
    circuit_threshold: int | None = None
    _last: float = field(default=0.0, init=False)
    _slowdown: float = field(default=0.0, init=False)
    _consecutive_failures: int = field(default=0, init=False)
    _ssl: ssl.SSLContext = field(init=False)
    _pool: urllib3.PoolManager = field(init=False)

    def __post_init__(self) -> None:
        explicit_min = self.min_interval is not None
        if self.min_interval is None:
            self.min_interval = _env_float("DHN_MIN_INTERVAL", DEFAULT_MIN_INTERVAL)
        if self.max_interval is None:
            if explicit_min:
                self.max_interval = self.min_interval
            else:
                self.max_interval = _env_float("DHN_MAX_INTERVAL", DEFAULT_MAX_INTERVAL)
        if self.max_interval < self.min_interval:
            self.max_interval = self.min_interval
        if self.connect_timeout is None:
            self.connect_timeout = _env_float("DHN_CONNECT_TIMEOUT", DEFAULT_CONNECT_TIMEOUT)
        read_env = os.environ.get("DHN_READ_TIMEOUT", "").strip()
        if read_env and self.timeout == DEFAULT_READ_TIMEOUT:
            self.timeout = _env_float("DHN_READ_TIMEOUT", DEFAULT_READ_TIMEOUT)
        if self.circuit_threshold is None:
            self.circuit_threshold = _env_int("DHN_CIRCUIT_THRESHOLD", DEFAULT_CIRCUIT_THRESHOLD)
        if self.circuit_threshold < 1:
            self.circuit_threshold = 1
        self._ssl = _marinha_ssl_context()
        self._pool = urllib3.PoolManager(
            num_pools=4,
            maxsize=2,
            block=False,
            ssl_context=self._ssl,
            retries=False,
        )

    def health_check(self, url: str) -> HeadResult:
        """One HEAD. A reachable host resets the breaker; 429/5xx does not."""
        result = self.head(url, retries=1)
        if result.status not in _RETRY_STATUS and result.status != 408:
            self._consecutive_failures = 0
        return result

    def head(
        self,
        url: str,
        *,
        timeout: float | None = None,
        retries: int | None = None,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> HeadResult:
        extra = {}
        if etag:
            extra["If-None-Match"] = etag
        if last_modified:
            extra["If-Modified-Since"] = last_modified
        status, headers, _body, final = self._request(
            url, method="HEAD", timeout=timeout, retries=retries, extra_headers=extra
        )
        return HeadResult(status, headers, final)

    def get(
        self,
        url: str,
        *,
        timeout: float | None = None,
        retries: int | None = None,
        count_circuit: bool = True,
    ) -> GetResult:
        status, headers, body, final = self._request(
            url,
            method="GET",
            timeout=timeout,
            retries=retries,
            count_circuit=count_circuit,
        )
        return GetResult(status, headers, body, final)

    def _request(
        self,
        url: str,
        method: str,
        timeout: float | None = None,
        retries: int | None = None,
        extra_headers: dict[str, str] | None = None,
        count_circuit: bool = True,
    ) -> tuple[int, dict[str, str], bytes, str]:
        require_marinha_https(url)
        delay = 1.0
        attempts = self.retries if retries is None else retries
        timeout = self.timeout if timeout is None else timeout
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "application/json, application/xml, application/zip, */*;q=0.1",
        }
        if extra_headers:
            headers.update(extra_headers)
        last_error: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                status, response_headers, body, final = self._exchange(
                    method, url, headers, timeout
                )
            except (RejectedUrl, DownloadTooLarge, SourceUnavailableError):
                raise
            except (urllib3.exceptions.HTTPError, TimeoutError, OSError, ssl.SSLError) as exc:
                last_error = exc
                if count_circuit:
                    self._note_failure("falha de conexão")
                if attempt == attempts:
                    raise urllib.error.URLError(str(exc)) from exc
                self._sleep_backoff(delay)
                delay = min(_MAX_RETRY_WAIT, max(delay, 1.0) * 2)
                continue
            if status == 403 or status in _RETRY_STATUS:
                if count_circuit:
                    self._note_failure(f"HTTP {status}")
                if status in _SLOWDOWN_STATUS:
                    self._penalize()
                limit = self.forbidden_attempts if status == 403 else attempts
                if attempt < limit:
                    delay = retry_wait(response_headers, delay)
                    self._sleep_backoff(delay)
                    delay = min(_MAX_RETRY_WAIT, max(delay, 1.0) * 2)
                    continue
                return status, response_headers, body, final
            if count_circuit:
                self._note_success()
            return status, response_headers, body, final
        raise RuntimeError(f"falha ao acessar {url}: {last_error}")

    def _exchange(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        timeout: float,
    ) -> tuple[int, dict[str, str], bytes, str]:
        current = url
        verb = method
        timeout_value = urllib3.Timeout(connect=self.connect_timeout, read=timeout)
        for _hop in range(_MAX_REDIRECTS + 1):
            require_marinha_https(current)
            self._wait()
            response = self._pool.urlopen(
                verb,
                current,
                headers=dict(headers),
                redirect=False,
                preload_content=False,
                decode_content=False,
                retries=False,
                timeout=timeout_value,
            )
            reuse = False
            try:
                reported = response.geturl() if getattr(response, "geturl", None) else None
                # urllib3 records the request-uri (a path) when it does not follow
                # redirects. Only an absolute URL is a new host to check.
                if reported and "://" in str(reported):
                    require_marinha_https(str(reported))
                else:
                    reported = None
                status = int(response.status)
                header_map = _header_map(response.headers)
                if status in _REDIRECT_STATUS and _hop < _MAX_REDIRECTS:
                    location = (header_map.get("location") or "").strip()
                    if not location:
                        return status, header_map, b"", reported or current
                    target = urljoin(current, location)
                    require_marinha_https(target)
                    self._consume_limited(response, MarinhaRedirectHandler.redirect_body_limit)
                    reuse = True
                    if status == 303:
                        verb = "GET"
                    current = target
                    continue
                body = b""
                if verb != "HEAD" and status != 304:
                    declared = _content_length(header_map)
                    if declared is not None and declared > self.max_bytes:
                        raise DownloadTooLarge(
                            f"Content-Length {declared} passa de {self.max_bytes}"
                        )
                    body = read_bounded(response, self.max_bytes)
                reuse = True
                return status, header_map, body, reported or current
            finally:
                self._release(response, reuse=reuse)
        raise urllib.error.URLError(f"muitos redirects a partir de {url}")

    def _consume_limited(self, response, limit: int) -> None:
        total = 0
        while True:
            block = response.read(_CHUNK)
            if not block:
                return
            total += len(block)
            if total > limit:
                raise DownloadTooLarge(f"corpo do redirect passou de {limit} bytes")

    def _release(self, response, *, reuse: bool) -> None:
        try:
            if reuse:
                release = getattr(response, "release_conn", None)
                if release is not None:
                    release()
                    return
            close = getattr(response, "close", None)
            if close is not None:
                close()
        except Exception:
            return

    def _note_success(self) -> None:
        self._consecutive_failures = 0
        self._slowdown *= 0.5
        if self._slowdown < 0.05:
            self._slowdown = 0.0

    def _note_failure(self, reason: str) -> None:
        self._consecutive_failures += 1
        if self._consecutive_failures >= int(self.circuit_threshold):
            raise SourceUnavailableError(
                f"A DHN falhou {self._consecutive_failures} vezes seguidas ({reason}). "
                "A varredura foi interrompida para não sobrecarregar o servidor. "
                "Nada foi publicado."
            )

    def _penalize(self) -> None:
        step = max(float(self.max_interval), 1.0)
        self._slowdown = min(_SLOWDOWN_CAP, self._slowdown + step)

    def _sleep_backoff(self, delay: float) -> None:
        if delay <= 0:
            return
        factor = random.uniform(1.0, 1.5)
        time.sleep(min(_MAX_RETRY_WAIT, delay * factor))

    def _wait(self) -> None:
        low = float(self.min_interval) + self._slowdown
        high = max(float(self.max_interval), float(self.min_interval)) + self._slowdown
        if high <= 0:
            self._last = time.monotonic()
            return
        delay = random.uniform(low, high)
        elapsed = time.monotonic() - self._last
        if elapsed < delay:
            time.sleep(delay - elapsed)
        self._last = time.monotonic()


def _content_length(headers) -> int | None:
    if not headers:
        return None
    value = headers.get("content-length") or headers.get("Content-Length")
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _header_map(headers) -> dict[str, str]:
    if not headers:
        return {}
    return {str(key).lower(): str(value) for key, value in headers.items()}


def retry_wait(headers: dict | None, fallback: float) -> float:
    """Seconds to wait. ``Retry-After`` wins, capped so one file cannot stall the run."""
    raw = None
    if headers:
        raw = headers.get("retry-after") or headers.get("Retry-After")
    if raw is not None:
        text = str(raw).strip()
        if text.isdigit():
            return min(_MAX_RETRY_WAIT, float(text))
        try:
            when = parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError, OverflowError):
            when = None
        if when is not None:
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            seconds = (when - datetime.now(timezone.utc)).total_seconds()
            if seconds > 0:
                return min(_MAX_RETRY_WAIT, seconds)
    return min(_MAX_RETRY_WAIT, max(fallback, 0.0))
