# -*- coding: utf-8 -*-
"""HTTP retry policy and host circuit breaker for outward data-provider calls.

Why this module exists
----------------------
The eastmoney edge (``push2his.eastmoney.com`` / ``82.push2.eastmoney.com``) closes
connections without a response (``RemoteDisconnected``) for scraping-shaped
requests. Third-party clients installed in this project retried those drops in
process, so a single analysis produced hundreds of retry log lines and dozens of
seconds of dead time:

* ``efinance`` mounts ``HTTPAdapter(max_retries=5)`` on its global session, i.e.
  every dropped request is attempted six times.
* The urllib3 default backoff then logs one WARNING per attempt.

A dropped connection on this edge is deterministic (same host, same path, any
header set, TLS handshake fine), so retrying it is wasted budget: cap the retry
count and trip a short per-host circuit breaker instead. Both are safe to undo
and only affect the sessions this project installs them on.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logger = logging.getLogger(__name__)

#: Attempts *after* the first one. A dropped eastmoney connection is not transient,
#: so one retry absorbs a genuine blip without the 6-attempt urllib3 storm.
RETRY_TOTAL = 1
RETRY_BACKOFF_FACTOR = 0.2

#: Consecutive dropped connections before a host is skipped for the cooldown.
HOST_TRIP_THRESHOLD = 3
#: How long a tripped host is skipped (seconds).
HOST_COOLDOWN_SECONDS = 120.0

_HOST_STATE_LOCK = threading.RLock()
#: host -> {"failures": int, "tripped_until": float, "reason": str}
_HOST_STATE: Dict[str, Dict[str, Any]] = {}


def build_retry_policy(total: int = RETRY_TOTAL) -> Retry:
    """Return the project-wide urllib3 retry policy for data-provider requests."""
    return Retry(
        total=max(int(total), 0),
        read=0,
        connect=0,
        status=0,
        redirect=0,
        backoff_factor=RETRY_BACKOFF_FACTOR,
        allowed_methods=frozenset(["GET", "POST"]),
        raise_on_status=False,
    )


def _host_from_url(url: Optional[str]) -> str:
    try:
        return (urlsplit(str(url or "")).hostname or "").lower()
    except ValueError:
        return ""


def _is_connection_drop(exc: BaseException) -> bool:
    """Return True for connection drops/resets (RemoteDisconnected, aborted handshake)."""
    if isinstance(exc, requests.exceptions.ConnectionError):
        return True
    if isinstance(exc, requests.exceptions.ChunkedEncodingError):
        return True
    text = f"{type(exc).__name__}: {exc}".lower()
    return any(
        marker in text
        for marker in (
            "remotedisconnected",
            "remote end closed connection",
            "connection aborted",
            "connection reset",
            "connection refused",
        )
    )


def _host_state(host: str) -> Dict[str, Any]:
    state = _HOST_STATE.get(host)
    if state is None:
        state = {"failures": 0, "tripped_until": 0.0, "reason": ""}
        _HOST_STATE[host] = state
    return state


def get_open_host_circuit(host_or_url: str) -> Optional[str]:
    """Return the skip reason when the host circuit is open, else ``None``."""
    host = _host_from_url(host_or_url) or str(host_or_url or "").strip().lower()
    if not host:
        return None
    with _HOST_STATE_LOCK:
        state = _host_state(host)
        tripped_until = float(state.get("tripped_until") or 0.0)
        if tripped_until <= time.monotonic():
            if tripped_until:
                state["tripped_until"] = 0.0
                state["failures"] = 0
                state["reason"] = ""
            return None
        return str(state.get("reason") or "connection dropped repeatedly")


def record_host_result(url_or_host: str, exc: Optional[BaseException] = None) -> bool:
    """Record one request outcome; return True when the circuit just opened."""
    host = _host_from_url(url_or_host) or str(url_or_host or "").strip().lower()
    if not host:
        return False
    with _HOST_STATE_LOCK:
        state = _host_state(host)
        if exc is None:
            state["failures"] = 0
            state["tripped_until"] = 0.0
            state["reason"] = ""
            return False
        if not _is_connection_drop(exc):
            return False
        state["failures"] = int(state.get("failures") or 0) + 1
        state["reason"] = f"{type(exc).__name__}: {str(exc)[:120]}"
        if state["failures"] < HOST_TRIP_THRESHOLD:
            return False
        state["tripped_until"] = time.monotonic() + HOST_COOLDOWN_SECONDS
        state["failures"] = 0
        return True


def reset_host_circuit_breaker() -> None:
    """Clear all breaker state (tests / diagnostics)."""
    with _HOST_STATE_LOCK:
        _HOST_STATE.clear()


class HostCircuitAdapter(HTTPAdapter):
    """HTTPAdapter that skips a host while its connection-drop circuit is open."""

    def send(self, request, **kwargs):  # type: ignore[override]
        url = getattr(request, "url", "")
        open_reason = get_open_host_circuit(url)
        if open_reason:
            raise requests.exceptions.ConnectionError(
                f"host circuit open for {_host_from_url(url)}: {open_reason}"
            )
        try:
            response = super().send(request, **kwargs)
        except BaseException as exc:
            if record_host_result(url, exc):
                logger.warning(
                    "[HTTP Circuit] %s opened after %d consecutive connection drops "
                    "(skipping for %ds): %s",
                    _host_from_url(url),
                    HOST_TRIP_THRESHOLD,
                    int(HOST_COOLDOWN_SECONDS),
                    str(exc)[:160],
                )
            raise
        record_host_result(url, None)
        return response


def install_retry_policy(session: requests.Session, *, total: int = RETRY_TOTAL) -> bool:
    """Mount the hardened adapter on ``session``; return True when applied now.

    Idempotent: a second call on the same session is a no-op.
    """
    if session is None:
        return False
    if getattr(session, "_dsa_retry_policy_applied", False):
        return False
    adapter = HostCircuitAdapter(
        pool_connections=10,
        pool_maxsize=10,
        max_retries=build_retry_policy(total),
    )
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    session._dsa_retry_policy_applied = True  # type: ignore[attr-defined]
    logger.info(
        "[HTTP Retry] capped connection-drop retries to %d attempt(s) and enabled "
        "per-host circuit breaker on an outbound session",
        int(total) + 1,
    )
    return True
