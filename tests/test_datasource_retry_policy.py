# -*- coding: utf-8 -*-
r"""Retry cap + per-host circuit breaker for outward data-provider requests.

Evidence from D:\dsa\Daily\logs\stock_analysis_20261203.log (2026-12-03 10:05-10:10):
553 x "Retrying (Retry(total=4..0))" for urllib3/efinance requests, 691 x
RemoteDisconnected. efinance mounts HTTPAdapter(max_retries=5) on its global
session, so one dropped eastmoney connection became six attempts.
"""

import sys
import unittest
from unittest.mock import patch

import requests

from data_provider.http_retry_policy import (
    HOST_COOLDOWN_SECONDS,
    HOST_TRIP_THRESHOLD,
    RETRY_TOTAL,
    build_retry_policy,
    get_open_host_circuit,
    install_retry_policy,
    record_host_result,
    reset_host_circuit_breaker,
)


class TestRetryPolicy(unittest.TestCase):
    def test_retry_total_is_capped(self) -> None:
        # efinance's own adapter default is 5; the project cap is 1 retry.
        self.assertEqual(RETRY_TOTAL, 1)
        policy = build_retry_policy()
        self.assertEqual(policy.total, 1)
        self.assertEqual(policy.read, 0)
        self.assertEqual(policy.connect, 0)
        self.assertIn("GET", policy.allowed_methods)

    def test_install_is_idempotent_and_mounts_adapter(self) -> None:
        session = requests.Session()
        self.assertTrue(install_retry_policy(session))
        adapter = session.get_adapter("https://push2his.eastmoney.com/api/qt/stock/kline/get")
        self.assertEqual(adapter.max_retries.total, 1)
        self.assertFalse(install_retry_policy(session))


class TestHostCircuitBreaker(unittest.TestCase):
    def setUp(self) -> None:
        reset_host_circuit_breaker()

    def tearDown(self) -> None:
        reset_host_circuit_breaker()

    def test_opens_after_consecutive_drops(self) -> None:
        url = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
        exc = requests.exceptions.ConnectionError(
            "('Connection aborted.', RemoteDisconnected('Remote end closed connection without response'))"
        )
        for _ in range(HOST_TRIP_THRESHOLD - 1):
            self.assertFalse(record_host_result(url, exc))
            self.assertIsNone(get_open_host_circuit(url))
        self.assertTrue(record_host_result(url, exc))
        self.assertIsNotNone(get_open_host_circuit(url))
        self.assertGreater(HOST_COOLDOWN_SECONDS, 0)

    def test_success_resets_failure_count(self) -> None:
        url = "https://push2.eastmoney.com/api/qt/stock/get"
        exc = requests.exceptions.ConnectionError("RemoteDisconnected")
        record_host_result(url, exc)
        record_host_result(url, exc)
        record_host_result(url, None)
        for _ in range(HOST_TRIP_THRESHOLD - 1):
            self.assertFalse(record_host_result(url, exc))
        self.assertIsNone(get_open_host_circuit(url))

    def test_non_connection_errors_do_not_trip(self) -> None:
        url = "https://datacenter-web.eastmoney.com/api/data/v1/get"
        for _ in range(HOST_TRIP_THRESHOLD + 2):
            self.assertFalse(record_host_result(url, ValueError("bad json")))
        self.assertIsNone(get_open_host_circuit(url))

    def test_adapter_fails_fast_when_open(self) -> None:
        from data_provider.http_retry_policy import HostCircuitAdapter

        url = "https://82.push2.eastmoney.com/api/qt/clist/get"
        exc = requests.exceptions.ConnectionError("RemoteDisconnected")
        for _ in range(HOST_TRIP_THRESHOLD):
            record_host_result(url, exc)
        adapter = HostCircuitAdapter(max_retries=build_retry_policy())
        request = requests.Request("GET", url).prepare()
        with patch.object(requests.adapters.HTTPAdapter, "send") as base_send:
            with self.assertRaises(requests.exceptions.ConnectionError) as ctx:
                adapter.send(request)
            base_send.assert_not_called()
        self.assertIn("host circuit open", str(ctx.exception))


class TestEfinanceSessionHardening(unittest.TestCase):
    def test_efinance_session_retries_are_capped(self) -> None:
        try:
            import efinance  # noqa: F401
            from efinance.shared import session as ef_session
        except Exception:
            self.skipTest("efinance not installed")

        from data_provider.efinance_fetcher import _harden_efinance_http_session

        with patch.object(ef_session, "_dsa_retry_policy_applied", False, create=True):
            applied = _harden_efinance_http_session()
        self.assertTrue(applied)
        adapter = ef_session.get_adapter("https://push2his.eastmoney.com/api/qt/stock/kline/get")
        self.assertEqual(adapter.max_retries.total, RETRY_TOTAL)


if __name__ == "__main__":
    unittest.main()
