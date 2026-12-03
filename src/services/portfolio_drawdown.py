# -*- coding: utf-8 -*-
"""One drawdown implementation for every DSA caller.

A raw total-equity curve is not a return curve: accounts get funded mid-history
and cash moves in and out, so the curve jumps without any market move. Summing
equity and taking the running peak then reports that jump as a drawdown (one
withdrawal of 17,006 CNY was reported as a 60.07% loss). Two guards keep the
number comparable:

* only days whose funded-account set matches are compared, and
* external cash flows are removed from the daily return.

Both ``PortfolioService`` risk report and the daily summary email must use this
module so the same database history yields the same number everywhere. The
caliber is "funded_accounts + TWR": a TWR index chained from daily growth rates
with external flows and trade cash effects removed, measured inside the newest
comparable window.

This module is pure standard library so importing it never pulls in a
repository, a network client or configuration.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

__all__ = [
    "DRAWDOWN_FUNDED_EPS",
    "build_drawdown_report",
    "chain_flow_adjusted_index",
    "drawdown_coverage",
    "empty_drawdown",
    "group_comparable_segments",
    "select_comparable_segment",
    "trade_cash_effects",
]

# An account only participates in the drawdown once it actually holds equity;
# a replay can leave sub-cent float dust on an unfunded account.
DRAWDOWN_FUNDED_EPS = 0.01

# date -> account_id -> (equity in CNY, cash in CNY)
Points = Dict[date, Dict[int, Tuple[float, float]]]
TradeEffects = Dict[Tuple[int, date], float]


def empty_drawdown() -> Dict[str, Any]:
    """Return the zero-value drawdown block with its stable response shape."""
    return {
        "series_points": 0,
        "max_drawdown_pct": 0.0,
        "current_drawdown_pct": 0.0,
        "alert": False,
        "fx_stale": False,
        "peak_date": None,
        "trough_date": None,
        "coverage": {
            "start": None,
            "end": None,
            "accounts": 0,
            "account_ids": [],
            "excluded_days": 0,
            "flow_adjusted": True,
            "basis": "funded_accounts",
        },
    }


def drawdown_coverage(
    *,
    points: Dict[date, Any],
    segment: List[date],
    funded_accounts: FrozenSet[int],
) -> Dict[str, Any]:
    """Report which days the drawdown actually covers."""
    return {
        "start": segment[0].isoformat() if segment else None,
        "end": segment[-1].isoformat() if segment else None,
        "accounts": len(funded_accounts),
        "account_ids": sorted(int(aid) for aid in funded_accounts),
        "excluded_days": max(0, len(points) - len(segment)),
        "flow_adjusted": True,
        "basis": "funded_accounts",
    }


def group_comparable_segments(funded_by_day: Dict[date, FrozenSet[int]]) -> List[List[date]]:
    """Split the timeline wherever the funded account set changes."""
    segments: List[List[date]] = []
    current: List[date] = []
    current_key: Optional[FrozenSet[int]] = None
    for day in sorted(funded_by_day):
        key = funded_by_day[day]
        if key != current_key:
            if current:
                segments.append(current)
            current = [day]
            current_key = key
        else:
            current.append(day)
    if current:
        segments.append(current)
    return segments


def select_comparable_segment(
    segments: List[List[date]],
    funded_by_day: Dict[date, FrozenSet[int]],
) -> List[date]:
    """Prefer the newest window with at least two comparable days.

    The newest funded window is the one that describes today's portfolio;
    older windows cover a different account set and must not be chained
    into the same drawdown. Falls back to the newest funded window, then
    to the newest window of any kind.
    """
    comparable = [seg for seg in segments if len(seg) >= 2 and funded_by_day[seg[0]]]
    if comparable:
        return comparable[-1]
    funded = [seg for seg in segments if funded_by_day[seg[0]]]
    if funded:
        return funded[-1]
    return segments[-1] if segments else []


def trade_cash_effects(
    *,
    repo: Any,
    portfolio_service: Any,
    start_date: date,
    end_date: date,
    account_id: Optional[int],
    funded_accounts: FrozenSet[int],
) -> Tuple[TradeEffects, bool]:
    """Net cash moved by trades, keyed by (account, date), in CNY.

    A buy is cash out and must not look like an external withdrawal; a sell
    is cash in and must not look like a deposit.
    """
    if start_date >= end_date:
        return {}, False
    # Repositories outside this package may predate the helper; treat a
    # missing loader as "no trades" instead of failing the risk report.
    loader = getattr(repo, "list_trades_for_risk", None)
    if not callable(loader):
        return {}, False
    trades = loader(
        start_date=start_date,
        as_of=end_date,
        account_id=account_id,
    )

    effects: TradeEffects = {}
    stale_flag = False
    for trade in trades:
        trade_account_id = int(getattr(trade, "account_id", 0) or 0)
        if trade_account_id not in funded_accounts:
            continue
        trade_date = getattr(trade, "trade_date", None)
        if trade_date is None or trade_date < start_date or trade_date > end_date:
            continue
        quantity = float(getattr(trade, "quantity", 0.0) or 0.0)
        price = float(getattr(trade, "price", 0.0) or 0.0)
        fee = float(getattr(trade, "fee", 0.0) or 0.0)
        tax = float(getattr(trade, "tax", 0.0) or 0.0)
        gross = quantity * price
        if str(getattr(trade, "side", "") or "").strip().lower() == "sell":
            cash_effect = gross - fee - tax
        else:
            cash_effect = -(gross + fee + tax)
        converted, stale, _ = portfolio_service.convert_amount(
            amount=cash_effect,
            from_currency=str(getattr(trade, "currency", "CNY") or "CNY"),
            to_currency="CNY",
            as_of_date=trade_date,
        )
        key = (trade_account_id, trade_date)
        effects[key] = effects.get(key, 0.0) + converted
        stale_flag = stale_flag or stale
    return effects, stale_flag


def chain_flow_adjusted_index(
    *,
    points: Points,
    segment: List[date],
    funded_accounts: FrozenSet[int],
    trade_effects: TradeEffects,
) -> List[Tuple[date, float]]:
    """Chain daily returns with external cash flows removed.

    Every account's flow is clamped to the equity change it produced, so a
    snapshot that never reflected a trade cannot turn into a phantom flow.
    """
    series: List[Tuple[date, float]] = []
    index_value = 100.0
    previous_day: Optional[date] = None
    previous_total = 0.0
    for day in segment:
        day_points = points[day]
        total_equity = sum(day_points[aid][0] for aid in funded_accounts if aid in day_points)
        if previous_day is None:
            series.append((day, index_value))
        else:
            flow = 0.0
            for aid in funded_accounts:
                equity_now, cash_now = day_points.get(aid, (0.0, 0.0))
                equity_prev, cash_prev = points[previous_day].get(aid, (0.0, 0.0))
                raw_flow = (cash_now - cash_prev) - trade_effects.get((aid, day), 0.0)
                equity_delta = equity_now - equity_prev
                flow += min(max(raw_flow, min(0.0, equity_delta)), max(0.0, equity_delta))
            if previous_total > 0.0:
                growth = (total_equity - flow) / previous_total
                index_value *= min(max(growth, 1e-6), 100.0)
            series.append((day, index_value))
        previous_day = day
        previous_total = total_equity
    return series


def build_drawdown_report(
    *,
    repo: Any,
    portfolio_service: Any,
    account_id: Optional[int],
    as_of_date: date,
    cost_method: str,
    threshold_pct: float,
    lookback_days: int,
    rows: Optional[List[Any]] = None,
) -> Dict[str, Any]:
    """Drawdown on a comparable, flow-adjusted equity series.

    ``coverage`` states which window the number actually covers; the returned
    ``max_drawdown_pct`` is the largest peak-to-trough fall inside that window.

    ``rows`` lets a caller that already loaded the same snapshot window (the
    daily summary email) share it instead of querying twice. It must be the
    ``list_daily_snapshots_for_risk`` result for exactly these arguments.
    """
    if rows is None:
        rows = repo.list_daily_snapshots_for_risk(
            as_of=as_of_date,
            cost_method=cost_method,
            account_id=account_id,
            lookback_days=lookback_days,
        )
    if not rows:
        return empty_drawdown()

    points: Points = {}
    stale_flag = False
    for row in rows:
        row_date = row.snapshot_date
        equity, equity_stale, _ = portfolio_service.convert_amount(
            amount=float(row.total_equity or 0.0),
            from_currency=str(row.base_currency or "CNY"),
            to_currency="CNY",
            as_of_date=row_date,
        )
        cash, cash_stale, _ = portfolio_service.convert_amount(
            amount=float(row.total_cash or 0.0),
            from_currency=str(row.base_currency or "CNY"),
            to_currency="CNY",
            as_of_date=row_date,
        )
        day_points = points.setdefault(row_date, {})
        row_account_id = int(row.account_id)
        equity_so_far, cash_so_far = day_points.get(row_account_id, (0.0, 0.0))
        day_points[row_account_id] = (equity_so_far + equity, cash_so_far + cash)
        stale_flag = stale_flag or equity_stale or cash_stale or bool(row.fx_stale)

    if not points:
        return empty_drawdown()

    funded_by_day: Dict[date, FrozenSet[int]] = {
        day: frozenset(
            aid for aid, (equity, _cash) in day_points.items()
            if equity > DRAWDOWN_FUNDED_EPS
        )
        for day, day_points in points.items()
    }
    segment = select_comparable_segment(group_comparable_segments(funded_by_day), funded_by_day)
    funded_accounts = funded_by_day[segment[0]] if segment else frozenset()

    if not segment or not funded_accounts:
        return {
            **empty_drawdown(),
            "series_points": len(segment),
            "coverage": drawdown_coverage(
                points=points,
                segment=segment,
                funded_accounts=funded_accounts,
            ),
        }

    trade_effects, trades_stale = trade_cash_effects(
        repo=repo,
        portfolio_service=portfolio_service,
        start_date=segment[0],
        end_date=segment[-1],
        account_id=account_id,
        funded_accounts=funded_accounts,
    )
    series = chain_flow_adjusted_index(
        points=points,
        segment=segment,
        funded_accounts=funded_accounts,
        trade_effects=trade_effects,
    )

    peak = 0.0
    peak_at: Optional[date] = None
    max_drawdown = 0.0
    max_peak_at: Optional[date] = None
    trough_at: Optional[date] = None
    current_drawdown = 0.0
    for day, value in series:
        if value > peak:
            peak, peak_at = value, day
        drawdown = 0.0 if peak <= 0 else (peak - value) / peak * 100.0
        if drawdown > max_drawdown:
            max_drawdown = drawdown
            max_peak_at, trough_at = peak_at, day
        current_drawdown = drawdown

    return {
        "series_points": len(series),
        "max_drawdown_pct": round(max_drawdown, 4),
        "current_drawdown_pct": round(current_drawdown, 4),
        "alert": bool(max_drawdown >= threshold_pct),
        "fx_stale": stale_flag or trades_stale,
        "peak_date": (max_peak_at or peak_at or (segment[0] if segment else None) or as_of_date).isoformat(),
        "trough_date": trough_at.isoformat() if trough_at else None,
        "coverage": drawdown_coverage(
            points=points,
            segment=segment,
            funded_accounts=funded_accounts,
        ),
    }
