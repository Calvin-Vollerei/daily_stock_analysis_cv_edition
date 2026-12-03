# -*- coding: utf-8 -*-
"""每日摘要回撤口径回归：与风险看板共用 funded_accounts + TWR 口径。

历史问题：每日摘要自己把「每日总权益」当净值取峰值回撤，把出金当亏损。
真实数据：账户 1 在 2026-09-04 出金 17,006 元、2026-10-23 再出 7,782 元，
旧算法在谷底那天会报出 60.07%；剔除资金流后同一段历史只有 0.52%。
"""

from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

import pytest

from src.services.daily_summary_service import (
    EQUITY_LOOKBACK_DAYS,
    build_risk_section,
    get_summary_labels,
)
from src.services.portfolio_risk_service import PortfolioRiskService

D1 = date(2026, 1, 1)


def _row(
    account_id: int,
    day: date,
    total_equity: float,
    total_cash: float = 0.0,
    base_currency: str = "CNY",
) -> SimpleNamespace:
    return SimpleNamespace(
        account_id=account_id,
        snapshot_date=day,
        total_equity=total_equity,
        total_cash=total_cash,
        base_currency=base_currency,
        fx_stale=False,
    )


class _FakeRepo:
    """Repository stand-in: no trades helper, so flows come from the cash column."""

    def __init__(self, rows: List[Any]) -> None:
        self._rows = list(rows)

    def list_daily_snapshots_for_risk(self, **_kwargs: Any) -> List[Any]:
        return list(self._rows)

    def get_latest_close_with_date(self, *, symbol: str, as_of: date) -> None:
        return None


def _identity_service() -> Any:
    class _Service:
        def __init__(self, repo: Any = None) -> None:
            self.repo = repo

        def convert_amount(self, *, amount: float, **_kwargs: Any):
            return float(amount), False, "identity"

    return _Service


def _config(**overrides: Any) -> SimpleNamespace:
    base = dict(
        portfolio_risk_concentration_alert_pct=35.0,
        portfolio_risk_drawdown_alert_pct=15.0,
        portfolio_risk_stop_loss_alert_pct=10.0,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _dashboard_drawdown(rows: List[Any], *, threshold_pct: float = 15.0) -> Dict[str, Any]:
    """The risk dashboard's own drawdown block for the same history."""
    portfolio_service = MagicMock()
    portfolio_service.convert_amount.side_effect = (
        lambda *, amount, **_kwargs: (float(amount), False, "identity")
    )
    service = PortfolioRiskService(
        repo=_FakeRepo(rows),
        portfolio_service=portfolio_service,
        decision_signal_service=MagicMock(),
        config=_config(),
    )
    return service._build_drawdown(
        account_id=None,
        as_of_date=D1 + timedelta(days=30),
        cost_method="fifo",
        threshold_pct=threshold_pct,
        lookback_days=EQUITY_LOOKBACK_DAYS,
    )


def _summary_provider_payload(rows: List[Any]) -> Dict[str, Any]:
    """Run the digest's real portfolio provider against a fake repo/service."""
    from src.services import daily_summary_service as module

    snapshot = {
        "currency": "CNY",
        "cost_method": "fifo",
        "account_count": 1,
        "total_equity": 0.0,
        "total_cash": 0.0,
        "total_market_value": 0.0,
        "unrealized_pnl": 0.0,
        "accounts": [{"account_id": 1, "base_currency": "CNY", "positions": []}],
    }
    repo = _FakeRepo(rows)

    class _Service:
        def __init__(self, repo: Any = None) -> None:
            self.repo = repo

        def get_portfolio_snapshot(self, *, as_of: date, read_only: bool) -> Dict[str, Any]:
            assert read_only is True, "the background job must stay read-only"
            return snapshot

        def convert_amount(self, *, amount: float, **_kwargs: Any):
            return float(amount), False, "identity"

    with patch("src.repositories.portfolio_repo.PortfolioRepository", lambda: repo), patch(
        "src.services.portfolio_service.PortfolioService", _Service
    ):
        return module._default_portfolio_provider(_config(), date(2026, 1, 5))


def _risk_section(portfolio: Dict[str, Any], **overrides: Any) -> Dict[str, Any]:
    return build_risk_section(_config(**overrides), portfolio, "zh")


# ---------------------------------------------------------------------------
# a) 出入金序列：两处数值必须一致，且不是旧口径
# ---------------------------------------------------------------------------


def _deposit_then_withdrawal_rows() -> List[Any]:
    """入金 2,000 → 市场下跌 10% → 出金 1,000，旧口径会读成 -43.33%。"""
    return [
        _row(1, D1, 1_000.0, total_cash=200.0),
        _row(1, D1 + timedelta(days=1), 3_000.0, total_cash=2_200.0),
        _row(1, D1 + timedelta(days=2), 2_700.0, total_cash=2_200.0),
        _row(1, D1 + timedelta(days=3), 1_700.0, total_cash=1_200.0),
    ]


def test_daily_summary_drawdown_matches_the_dashboard_on_flows() -> None:
    rows = _deposit_then_withdrawal_rows()

    dashboard = _dashboard_drawdown(rows)
    summary = _summary_provider_payload(rows)
    risk = _risk_section(summary)

    # 旧口径（峰值 3,000 → 1,700）会报 43.33%；剔除入金/出金后只剩市场那 10%。
    assert dashboard["max_drawdown_pct"] == pytest.approx(10.0, abs=1e-6)
    assert summary["drawdown"]["max_drawdown_pct"] == pytest.approx(
        dashboard["max_drawdown_pct"], abs=1e-9
    )
    assert summary["drawdown"]["coverage"]["excluded_days"] == 0
    assert summary["drawdown"]["coverage"]["accounts"] == 1
    assert risk["drawdown_pct"] == pytest.approx(dashboard["max_drawdown_pct"], abs=1e-9)
    assert risk["drawdown_basis"] == "funded_accounts_flow_adjusted"
    assert risk["drawdown_coverage"]["start"] == D1.isoformat()
    assert risk["drawdown_coverage"]["end"] == (D1 + timedelta(days=3)).isoformat()


def test_daily_summary_drawdown_uses_the_comparable_window_only() -> None:
    """账户 2 第 3 天才建仓：前两天不能和后面的 2 账户口径混算。"""
    rows = [
        _row(1, D1, 1_000.0, total_cash=100.0),
        _row(1, D1 + timedelta(days=1), 900.0, total_cash=100.0),
        _row(2, D1 + timedelta(days=1), 5_000.0, total_cash=5_000.0),
        _row(1, D1 + timedelta(days=2), 880.0, total_cash=100.0),
        _row(2, D1 + timedelta(days=2), 5_000.0, total_cash=5_000.0),
    ]

    dashboard = _dashboard_drawdown(rows)
    summary = _summary_provider_payload(rows)
    risk = _risk_section(summary)

    assert summary["drawdown"]["coverage"]["start"] == (D1 + timedelta(days=1)).isoformat()
    assert summary["drawdown"]["coverage"]["excluded_days"] == 1
    assert risk["drawdown_pct"] == pytest.approx(dashboard["max_drawdown_pct"], abs=1e-9)


# ---------------------------------------------------------------------------
# b) 纯市场下跌仍然告警（不能修成永远 0）
# ---------------------------------------------------------------------------


def test_pure_market_loss_still_alerts_in_the_digest() -> None:
    rows = [
        _row(1, D1, 1_000.0, total_cash=0.0),
        _row(1, D1 + timedelta(days=1), 800.0, total_cash=0.0),
    ]

    dashboard = _dashboard_drawdown(rows)
    risk = _risk_section(_summary_provider_payload(rows))

    assert dashboard["max_drawdown_pct"] == pytest.approx(20.0, abs=1e-6)
    assert dashboard["alert"] is True
    assert risk["drawdown_pct"] == pytest.approx(20.0, abs=1e-6)
    assert "drawdown" in risk["flags"]
    labels = get_summary_labels("zh")
    assert labels["drawdown_warn"].format(
        days=EQUITY_LOOKBACK_DAYS, pct="20.0", threshold="15"
    ) in risk["lines"]


def test_noise_scale_market_loss_below_the_threshold_does_not_alert() -> None:
    rows = [
        _row(1, D1, 1_000.0, total_cash=0.0),
        _row(1, D1 + timedelta(days=1), 950.0, total_cash=0.0),
    ]

    risk = _risk_section(_summary_provider_payload(rows))

    assert risk["drawdown_pct"] == pytest.approx(5.0, abs=1e-6)
    assert "drawdown" not in risk["flags"]


# ---------------------------------------------------------------------------
# c) 旧数据 / 没有 coverage 时不崩
# ---------------------------------------------------------------------------


def test_payload_without_drawdown_block_reports_not_computed() -> None:
    """没有资金流口径风险块时只报「不算」，不能退回把出金当亏损的旧算法。"""
    portfolio = {
        "positions": [],
        # 旧实现会拿这条原始权益曲线报 20%（或把出金当成更大回撤）。
        "equity_history": [(D1, 1_000.0), (D1 + timedelta(days=1), 800.0)],
    }

    risk = _risk_section(portfolio)

    labels = get_summary_labels("zh")
    assert labels["drawdown_insufficient"].format(days=EQUITY_LOOKBACK_DAYS) in risk["lines"]
    assert risk["drawdown_pct"] == 0.0
    assert "drawdown" not in risk["flags"]
    assert risk["drawdown_basis"] == "unavailable"
    assert risk["drawdown_coverage"] is None


def test_drawdown_block_without_coverage_does_not_crash() -> None:
    """旧版风险块没有 coverage 字段时只丢覆盖信息，数值照用。"""
    portfolio = {
        "positions": [],
        "drawdown": {"series_points": 3, "max_drawdown_pct": 4.5},
    }

    risk = _risk_section(portfolio)

    assert risk["drawdown_pct"] == pytest.approx(4.5, abs=1e-6)
    assert risk["drawdown_coverage"] is None
    assert risk["drawdown_basis"] == "funded_accounts_flow_adjusted"


@pytest.mark.parametrize("drawdown_block", [None, {}, {"series_points": 0}])
def test_single_point_history_states_insufficient(drawdown_block: Optional[Dict[str, Any]]) -> None:
    portfolio = {"positions": [], "drawdown": drawdown_block, "equity_history": []}

    risk = _risk_section(portfolio)

    expected = get_summary_labels("zh")["drawdown_insufficient"].format(
        days=EQUITY_LOOKBACK_DAYS
    )
    assert expected in risk["lines"]
    assert risk["drawdown_pct"] == 0.0
    assert "drawdown" not in risk["flags"]
