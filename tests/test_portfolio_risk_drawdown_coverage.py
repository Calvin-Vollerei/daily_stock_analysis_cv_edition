# -*- coding: utf-8 -*-
"""Drawdown 口径回归：只在账户集合一致的区间内计算，并剔除外部资金进出。

历史问题：早期账户逐步加入（或中途入金/出金）时，总权益「从少变多」被当成
上涨，随后回落就算成巨大回撤（线上曾报出 60.07%，实际是一次出金）。
"""

from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock

import pytest

from src.services.portfolio_risk_service import PortfolioRiskService

D1 = date(2026, 1, 1)


class _Snapshot:
    """Minimal stand-in for PortfolioDailySnapshot rows."""

    def __init__(
        self,
        account_id: int,
        snapshot_date: date,
        total_equity: float,
        total_cash: float = 0.0,
        base_currency: str = "CNY",
        fx_stale: bool = False,
    ) -> None:
        self.account_id = account_id
        self.snapshot_date = snapshot_date
        self.total_equity = total_equity
        self.total_cash = total_cash
        self.base_currency = base_currency
        self.fx_stale = fx_stale


class _Trade:
    """Minimal stand-in for PortfolioTrade rows."""

    def __init__(
        self,
        account_id: int,
        trade_date: date,
        side: str,
        quantity: float,
        price: float,
        currency: str = "CNY",
        fee: float = 0.0,
        tax: float = 0.0,
    ) -> None:
        self.account_id = account_id
        self.trade_date = trade_date
        self.side = side
        self.quantity = quantity
        self.price = price
        self.currency = currency
        self.fee = fee
        self.tax = tax


class _FakeRepo:
    def __init__(self, rows: List[_Snapshot], trades: Optional[List[_Trade]] = None) -> None:
        self.rows = rows
        self.trades = trades or []

    def list_daily_snapshots_for_risk(self, **_kwargs: Any) -> List[_Snapshot]:
        return list(self.rows)

    def list_trades_for_risk(
        self,
        *,
        start_date: date,
        as_of: date,
        account_id: Optional[int] = None,
    ) -> List[_Trade]:
        return [
            trade
            for trade in self.trades
            if start_date <= trade.trade_date <= as_of
            and (account_id is None or trade.account_id == account_id)
        ]


class _RepoWithoutTradeHelper(_FakeRepo):
    """Repository that predates the trade helper must not break drawdown."""

    list_trades_for_risk = None  # type: ignore[assignment]


def _service(repo: Any) -> PortfolioRiskService:
    portfolio_service = MagicMock()
    portfolio_service.convert_amount.side_effect = (
        lambda *, amount, **_kwargs: (float(amount), False, "identity")
    )
    return PortfolioRiskService(
        repo=repo,
        portfolio_service=portfolio_service,
        decision_signal_service=MagicMock(),
        config=SimpleNamespace(),
    )


def _drawdown(repo: Any, *, threshold_pct: float = 15.0) -> Dict[str, Any]:
    return _service(repo)._build_drawdown(
        account_id=None,
        as_of_date=D1 + timedelta(days=30),
        cost_method="fifo",
        threshold_pct=threshold_pct,
        lookback_days=180,
    )


def _series(*rows: _Snapshot) -> List[_Snapshot]:
    return list(rows)


def test_drawdown_ignores_days_before_every_account_is_funded() -> None:
    """账户 2 在 D5 才建仓：D1-D4 只有一个账户，不能和前后的 2 账户口径混算。"""
    rows = _series(
        _Snapshot(1, D1, 1_000.0),
        _Snapshot(1, D1 + timedelta(days=1), 1_100.0),
        _Snapshot(1, D1 + timedelta(days=2), 1_200.0),
        _Snapshot(1, D1 + timedelta(days=3), 1_300.0),
        # 账户 2 带着 2,000 现金加入，总权益翻倍并不是上涨。
        _Snapshot(1, D1 + timedelta(days=4), 1_300.0),
        _Snapshot(2, D1 + timedelta(days=4), 2_000.0, total_cash=2_000.0),
        # 账户 2 当天把 1,000 取走：没有任何市场波动。
        _Snapshot(1, D1 + timedelta(days=5), 1_300.0),
        _Snapshot(2, D1 + timedelta(days=5), 1_000.0, total_cash=1_000.0),
    )

    drawdown = _drawdown(_FakeRepo(rows))

    # 旧口径：峰值 3,300 跌到 2,300，报 30.3%；新口径：只比 D5-D6 且剔除出金。
    assert drawdown["series_points"] == 2
    assert drawdown["max_drawdown_pct"] == pytest.approx(0.0, abs=1e-6)
    assert drawdown["current_drawdown_pct"] == pytest.approx(0.0, abs=1e-6)
    assert drawdown["alert"] is False
    assert drawdown["coverage"] == {
        "start": (D1 + timedelta(days=4)).isoformat(),
        "end": (D1 + timedelta(days=5)).isoformat(),
        "accounts": 2,
        "account_ids": [1, 2],
        "excluded_days": 4,
        "flow_adjusted": True,
        "basis": "funded_accounts",
    }


def test_coverage_reports_start_and_excluded_days_for_partial_history() -> None:
    """只有账户 1 的早期日子必须出现在 excluded_days 里，起算日是齐备那天。"""
    rows = []
    for offset in range(4):
        rows.append(_Snapshot(1, D1 + timedelta(days=offset), 1_000.0 + offset))
    for offset in range(4, 8):
        rows.append(_Snapshot(1, D1 + timedelta(days=offset), 2_000.0))
        rows.append(_Snapshot(2, D1 + timedelta(days=offset), 300.0))

    drawdown = _drawdown(_FakeRepo(rows))
    coverage = drawdown["coverage"]

    assert coverage["start"] == (D1 + timedelta(days=4)).isoformat()
    assert coverage["end"] == (D1 + timedelta(days=7)).isoformat()
    assert coverage["accounts"] == 2
    assert coverage["excluded_days"] == 4
    assert drawdown["series_points"] == 4


def test_account_dust_does_not_count_as_funded() -> None:
    """回放残留的亚分级别的浮点零头不应把账户算作已建仓。"""
    rows = _series(
        _Snapshot(1, D1, 1_000.0),
        _Snapshot(2, D1, 0.00004),
        _Snapshot(1, D1 + timedelta(days=1), 1_000.0),
        _Snapshot(2, D1 + timedelta(days=1), 0.00004),
    )

    coverage = _drawdown(_FakeRepo(rows))["coverage"]

    assert coverage["accounts"] == 1
    assert coverage["account_ids"] == [1]


def test_withdrawal_is_not_reported_as_drawdown() -> None:
    """同一账户入金后再出金，不是回撤。"""
    rows = _series(
        _Snapshot(1, D1, 1_000.0, total_cash=1_000.0),
        _Snapshot(1, D1 + timedelta(days=1), 3_000.0, total_cash=3_000.0),
        _Snapshot(1, D1 + timedelta(days=2), 1_000.0, total_cash=1_000.0),
    )

    drawdown = _drawdown(_FakeRepo(rows))

    # 旧口径：3,000 -> 1,000 报 66.67%。
    assert drawdown["max_drawdown_pct"] == pytest.approx(0.0, abs=1e-6)
    assert drawdown["coverage"]["accounts"] == 1
    assert drawdown["series_points"] == 3


def test_trade_is_neither_a_gain_nor_a_drawdown() -> None:
    """买入把现金换成持仓，权益不变，不能被当成入金或收益。"""
    rows = _series(
        _Snapshot(1, D1, 10_000.0, total_cash=10_000.0),
        _Snapshot(1, D1 + timedelta(days=1), 10_000.0, total_cash=5_000.0),
        _Snapshot(1, D1 + timedelta(days=2), 10_000.0, total_cash=5_000.0),
    )
    trades = [_Trade(1, D1 + timedelta(days=1), "buy", 500.0, 10.0)]

    drawdown = _drawdown(_FakeRepo(rows, trades))

    assert drawdown["max_drawdown_pct"] == pytest.approx(0.0, abs=1e-6)
    assert drawdown["current_drawdown_pct"] == pytest.approx(0.0, abs=1e-6)


def test_real_loss_inside_a_comparable_window_still_alerts() -> None:
    """口径收敛不能把真实的回撤抹平。"""
    rows = _series(
        _Snapshot(1, D1, 1_000.0, total_cash=0.0),
        _Snapshot(1, D1 + timedelta(days=1), 800.0, total_cash=0.0),
    )

    drawdown = _drawdown(_FakeRepo(rows), threshold_pct=15.0)

    assert drawdown["max_drawdown_pct"] == pytest.approx(20.0, abs=1e-6)
    assert drawdown["current_drawdown_pct"] == pytest.approx(20.0, abs=1e-6)
    assert drawdown["alert"] is True
    assert drawdown["peak_date"] == D1.isoformat()
    assert drawdown["trough_date"] == (D1 + timedelta(days=1)).isoformat()


def test_empty_history_keeps_the_response_shape() -> None:
    drawdown = _drawdown(_FakeRepo([]))

    assert drawdown["series_points"] == 0
    assert drawdown["max_drawdown_pct"] == 0.0
    assert drawdown["alert"] is False
    assert drawdown["coverage"]["start"] is None
    assert drawdown["coverage"]["excluded_days"] == 0


def test_repository_without_trade_helper_still_computes_drawdown() -> None:
    """后端必须向后兼容：仓库没有 list_trades_for_risk 时按无流水处理。"""
    rows = _series(
        _Snapshot(1, D1, 1_000.0),
        _Snapshot(1, D1 + timedelta(days=1), 900.0),
    )

    drawdown = _drawdown(_RepoWithoutTradeHelper(rows))

    assert drawdown["max_drawdown_pct"] == pytest.approx(10.0, abs=1e-6)
