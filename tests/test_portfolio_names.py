# -*- coding: utf-8 -*-
"""Offline tests for portfolio instrument-name resolution and API wiring."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

# Keep this module importable when optional LLM runtime deps are not installed.
try:
    import litellm  # noqa: F401
except ModuleNotFoundError:
    sys.modules["litellm"] = MagicMock()

from api.v1.endpoints.portfolio import router as portfolio_router
from src.services import portfolio_names as pn


@pytest.fixture(autouse=True)
def _isolated_name_cache(tmp_path: Path):
    pn.configure_cache_path(tmp_path / "cache" / "portfolio_names.json")
    yield
    pn.configure_cache_path(None)


def _iso_ago(days: float) -> str:
    moment = datetime.now(timezone.utc) - timedelta(days=days)
    return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _write_cache(entries: dict) -> None:
    path = pn.get_cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {"version": 1, "fetched_at": _iso_ago(0), "entries": entries},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _no_network(monkeypatch) -> None:
    def _fail(symbols):  # noqa: ANN001 - test double
        raise AssertionError("network must not be used for this case")

    monkeypatch.setattr(pn, "_fetch_entries", _fail)


class TestCuratedNames:
    def test_gold_and_wealth_products_resolve_from_the_curated_map(self, monkeypatch) -> None:
        _no_network(monkeypatch)
        details = pn.resolve_details(["GOLD_ICBC", "WMP_HZ2401"])
        assert details["GOLD_ICBC"].name == "如意金积存"
        assert details["WMP_HZ2401"].name == "幸福99美满固收（稳盈）日开美元理财"
        assert details["WMP_HZ2401"].source == "hzbank-wmp-sync"

    def test_unknown_pseudo_symbol_falls_back_to_the_symbol(self, monkeypatch) -> None:
        _no_network(monkeypatch)
        assert pn.resolve_names(["WMP_NOT_A_PRODUCT"])["WMP_NOT_A_PRODUCT"] is None

    def test_five_digit_and_ticker_symbols_are_online_resolvable(self) -> None:
        assert pn.is_online_resolvable("AAPL")
        assert pn.is_online_resolvable("00700")
        assert pn.is_online_resolvable("600519")
        assert not pn.is_online_resolvable("GOLD_ICBC")
        assert not pn.is_online_resolvable("WMP_HZ2401")


class TestCacheBehaviour:
    def test_fresh_cache_entry_is_used_without_the_network(self, monkeypatch) -> None:
        _write_cache({"510300": {"name": "沪深300ETF华泰柏瑞", "source": "cache-test", "fetched_at": _iso_ago(1)}})
        _no_network(monkeypatch)
        details = pn.resolve_details(["510300"])
        assert details["510300"].name == "沪深300ETF华泰柏瑞"
        assert details["510300"].source == "cache-test"

    def test_stale_but_known_entry_is_still_served(self, monkeypatch) -> None:
        # Older than the 7-day TTL, younger than the 90-day stale window.
        _write_cache({"510300": {"name": "沪深300ETF华泰柏瑞", "source": "cache-test", "fetched_at": _iso_ago(30)}})
        _no_network(monkeypatch)
        assert pn.resolve_names(["510300"])["510300"] == "沪深300ETF华泰柏瑞"

    def test_entry_beyond_the_stale_window_is_ignored(self, monkeypatch) -> None:
        # The expired entry is dropped, the network answer is empty, and the
        # symbol has no curated name either -> fallback to the symbol.
        _write_cache({"601398": {"name": "过期名字", "source": "cache-test", "fetched_at": _iso_ago(200)}})
        monkeypatch.setattr(pn, "_fetch_entries", lambda symbols: {})
        assert pn.resolve_names(["601398"])["601398"] is None

    def test_expired_entry_falls_back_to_the_curated_map(self, monkeypatch) -> None:
        _write_cache({"510300": {"name": "过期名字", "source": "cache-test", "fetched_at": _iso_ago(200)}})
        monkeypatch.setattr(pn, "_fetch_entries", lambda symbols: {})
        assert pn.resolve_names(["510300"])["510300"] == "沪深300ETF华泰柏瑞"

    def test_failed_refresh_keeps_the_stale_cache_value(self, monkeypatch) -> None:
        _write_cache({"600519": {"name": "贵州茅台", "source": "cache-test", "fetched_at": _iso_ago(1)}})
        monkeypatch.setattr(pn, "_fetch_entries", lambda symbols: {})
        assert pn.resolve_names(["600519"], refresh=True)["600519"] == "贵州茅台"

    def test_successful_lookup_writes_a_cache_with_fetched_at(self, monkeypatch) -> None:
        monkeypatch.setattr(
            pn,
            "_resolve_online",
            lambda symbol: ("贵州茅台", "eastmoney-quote"),
        )
        names = pn.resolve_names(["600519"], refresh=True)
        assert names["600519"] == "贵州茅台"
        payload = json.loads(Path(pn.get_cache_path()).read_text(encoding="utf-8"))
        entry = payload["entries"]["600519"]
        assert entry["name"] == "贵州茅台"
        assert entry["source"] == "eastmoney-quote"
        assert entry["fetched_at"].endswith("Z")
        assert payload["ttl_seconds"] == pn.CACHE_TTL_SECONDS

    def test_network_failure_falls_back_to_the_symbol_without_raising(self, monkeypatch) -> None:
        def _boom(symbols):  # noqa: ANN001 - test double
            raise OSError("network down")

        monkeypatch.setattr(pn, "_fetch_entries", _boom)
        assert pn.resolve_names(["600519"])["600519"] is None

    def test_ambiguous_cn_code_prefers_no_name_over_a_guess(self, monkeypatch) -> None:
        # 000001 is both the Ping An Bank ticker and a mutual fund code: two
        # disagreeing sources must not pick one silently.
        monkeypatch.setattr(pn, "_fetch_fund_page_name", lambda code: "华夏成长混合")
        monkeypatch.setattr(pn, "_fetch_cn_quote_name", lambda code: "平安银行")
        assert pn._resolve_online("000001") == (None, None)

    def test_consistent_sources_use_the_richer_fund_name(self, monkeypatch) -> None:
        monkeypatch.setattr(pn, "_fetch_fund_page_name", lambda code: "沪深300ETF华泰柏瑞")
        monkeypatch.setattr(pn, "_fetch_cn_quote_name", lambda code: "沪深300ETF")
        assert pn._resolve_online("510300") == ("沪深300ETF华泰柏瑞", "eastmoney-fund-page")


class TestPayloadWiring:
    def test_attach_position_names_adds_the_key_for_every_position(self, monkeypatch) -> None:
        _no_network(monkeypatch)
        positions = [
            {"symbol": "GOLD_ICBC", "quantity": 9.0},
            {"symbol": "WMP_NOT_A_PRODUCT", "quantity": 1.0},
        ]
        pn.attach_position_names(positions)
        assert positions[0]["name"] == "如意金积存"
        assert positions[0]["quantity"] == 9.0
        assert "name" in positions[1]
        assert positions[1]["name"] is None

    def test_lookthrough_names_are_backfilled_and_unknown_rows_keep_the_code(self, monkeypatch) -> None:
        monkeypatch.setattr(
            pn,
            "_resolve_online",
            lambda symbol: ("苹果", "tencent-quote") if symbol == "AAPL" else (None, None),
        )
        payload = {
            "stocks": [
                {"code": "AAPL", "name": "AAPL", "weight_pct": 1.34},
                {"code": "600519", "name": "贵州茅台", "weight_pct": 1.0},
                {"code": "ZZZZ", "name": "ZZZZ", "weight_pct": 0.5},
            ]
        }
        result = pn.apply_lookthrough_names(payload, refresh=True)
        assert result["stocks"][0]["name"] == "苹果"
        assert result["stocks"][1]["name"] == "贵州茅台"
        assert result["stocks"][2]["name"] == "ZZZZ"

    def test_lookthrough_without_stocks_is_returned_unchanged(self) -> None:
        payload = {"stock_count": 0}
        assert pn.apply_lookthrough_names(payload) is payload


class TestSnapshotContract:
    """The snapshot contract: every position carries a ``name`` key (may be null)."""

    def _client(self) -> TestClient:
        app = FastAPI()
        app.include_router(portfolio_router, prefix="/api/v1/portfolio")
        return TestClient(app)

    @staticmethod
    def _snapshot_payload() -> dict:
        return {
            "as_of": "2026-12-08",
            "cost_method": "fifo",
            "currency": "CNY",
            "account_count": 1,
            "total_cash": 0.0,
            "total_market_value": 100.0,
            "total_equity": 100.0,
            "realized_pnl": 0.0,
            "unrealized_pnl": 0.0,
            "fee_total": 0.0,
            "tax_total": 0.0,
            "fx_stale": False,
            "data_quality": "ok",
            "limitations": [],
            "accounts": [
                {
                    "account_id": 1,
                    "account_name": "A股账户",
                    "market": "cn",
                    "base_currency": "CNY",
                    "as_of": "2026-12-08",
                    "cost_method": "fifo",
                    "total_cash": 0.0,
                    "total_market_value": 100.0,
                    "total_equity": 100.0,
                    "realized_pnl": 0.0,
                    "unrealized_pnl": 0.0,
                    "fee_total": 0.0,
                    "tax_total": 0.0,
                    "fx_stale": False,
                    "positions": [
                        {
                            "symbol": "510300",
                            "market": "cn",
                            "currency": "CNY",
                            "quantity": 1.0,
                            "avg_cost": 1.0,
                            "total_cost": 1.0,
                            "last_price": 1.0,
                            "market_value_base": 100.0,
                            "unrealized_pnl_base": 0.0,
                            "unrealized_pnl_pct": 0.0,
                            "valuation_currency": "CNY",
                        }
                    ],
                }
            ],
        }

    def test_snapshot_positions_always_carry_the_name_key(self) -> None:
        client = self._client()
        service = MagicMock()
        service.get_portfolio_snapshot.return_value = self._snapshot_payload()
        with patch("api.v1.endpoints.portfolio.PortfolioService", return_value=service):
            with patch(
                "api.v1.endpoints.portfolio.attach_position_names",
                side_effect=lambda positions, refresh=False: [
                    row.update({"name": "沪深300ETF华泰柏瑞"}) for row in positions
                ],
            ):
                response = client.get("/api/v1/portfolio/snapshot")
        assert response.status_code == 200, response.text
        position = response.json()["accounts"][0]["positions"][0]
        assert position["name"] == "沪深300ETF华泰柏瑞"
        # Existing fields keep their meaning.
        assert position["symbol"] == "510300"
        assert position["market_value_base"] == 100.0

    def test_snapshot_tolerates_an_unresolved_name(self) -> None:
        client = self._client()
        service = MagicMock()
        service.get_portfolio_snapshot.return_value = self._snapshot_payload()
        with patch("api.v1.endpoints.portfolio.PortfolioService", return_value=service):
            with patch(
                "api.v1.endpoints.portfolio.attach_position_names",
                side_effect=lambda positions, refresh=False: [
                    row.update({"name": None}) for row in positions
                ],
            ):
                response = client.get("/api/v1/portfolio/snapshot?refresh_names=true")
        assert response.status_code == 200, response.text
        position = response.json()["accounts"][0]["positions"][0]
        assert "name" in position
        assert position["name"] is None

    def test_snapshot_refresh_names_query_reaches_the_resolver(self) -> None:
        client = self._client()
        service = MagicMock()
        service.get_portfolio_snapshot.return_value = self._snapshot_payload()
        resolver = MagicMock(side_effect=lambda positions, refresh=False: [row.update({"name": None}) for row in positions])
        with patch("api.v1.endpoints.portfolio.PortfolioService", return_value=service):
            with patch("api.v1.endpoints.portfolio.attach_position_names", resolver):
                client.get("/api/v1/portfolio/snapshot?refresh_names=true")
        assert resolver.call_args.kwargs["refresh"] is True

    def test_schema_documents_the_name_field(self) -> None:
        from api.v1.schemas.portfolio import PortfolioPositionItem

        fields = PortfolioPositionItem.model_fields
        assert "name" in fields
        assert fields["name"].default is None
