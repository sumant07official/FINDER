"""Shared HTTP client: polite rate limiting + retries with exponential backoff."""
from __future__ import annotations

import logging
import random
import threading
import time
from typing import Any

import httpx

from .config import settings

log = logging.getLogger("leads.http")

RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class ProviderError(Exception):
    """A provider call failed in a way that retrying will not fix (or retries ran out)."""

    def __init__(self, message: str, status: int | None = None, retryable: bool = False):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


class RateLimiter:
    """Minimum interval between calls, per key (e.g. per provider)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next: dict[str, float] = {}

    def wait(self, key: str, min_interval: float) -> None:
        with self._lock:
            now = time.monotonic()
            ready = self._next.get(key, now)
            delay = max(0.0, ready - now)
            self._next[key] = max(now, ready) + min_interval
        if delay:
            SLEEP(delay)


rate_limiter = RateLimiter()

# Indirection so tests can skip real waiting.
SLEEP = time.sleep


class Cancelled(Exception):
    """The job this thread is working for was cancelled by the user."""


# Per worker thread: a function that says whether the current job was cancelled.
ctx = threading.local()


def check_cancel() -> None:
    fn = getattr(ctx, "cancelled", None)
    if fn is not None and fn():
        raise Cancelled()


def pause(seconds: float) -> None:
    """Sleep in 1-second steps so a cancel takes effect almost immediately."""
    remaining = seconds
    while remaining > 0:
        check_cancel()
        step = min(1.0, remaining)
        SLEEP(step)
        remaining -= step
    check_cancel()

# Tests replace this with an httpx.MockTransport.
_transport: httpx.BaseTransport | None = None


def set_transport(transport: httpx.BaseTransport | None) -> None:
    global _transport
    _transport = transport


def _client() -> httpx.Client:
    return httpx.Client(
        timeout=settings.http_timeout,
        headers={"User-Agent": settings.ua},
        transport=_transport,
        follow_redirects=True,
    )


def request(
    method: str,
    url: str,
    *,
    limiter_key: str,
    min_interval: float,
    retries: int | None = None,
    **kwargs: Any,
) -> httpx.Response:
    """Send a request, retrying temporary failures with exponential backoff + jitter."""
    retries = settings.max_retries if retries is None else retries
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        check_cancel()
        rate_limiter.wait(limiter_key, min_interval)
        try:
            with _client() as client:
                resp = client.request(method, url, **kwargs)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            last_err = ProviderError(f"{type(exc).__name__}: {exc}", retryable=True)
        else:
            if resp.status_code < 400:
                return resp
            body = resp.text[:300]
            err = ProviderError(
                f"HTTP {resp.status_code} from {url}: {body}",
                status=resp.status_code,
                retryable=resp.status_code in RETRYABLE_STATUS,
            )
            if not err.retryable:
                raise err
            last_err = err
            retry_after = resp.headers.get("Retry-After")
            if retry_after and retry_after.isdigit() and attempt < retries:
                pause(min(int(retry_after), 120))
                continue
        if attempt < retries:
            backoff = min(60.0, (2**attempt) * 2 + random.uniform(0, 1))
            log.warning("retry %s %s in %.1fs (%s)", method, url, backoff, last_err)
            pause(backoff)
    assert last_err is not None
    raise last_err
