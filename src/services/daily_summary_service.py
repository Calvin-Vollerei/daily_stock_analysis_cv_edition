# -*- coding: utf-8 -*-
"""Daily summary email: one actionable digest, delivered once per day.

The digest is not a copy of the raw analysis report. It answers four questions:

1. what the local market did today (stored market review + market light),
2. how the portfolio performed today and in total,
3. where the concentration / stop-loss / drawdown risks are,
4. what to watch next, plus an LLM "outlook + rebalance" paragraph.

Reuse rules that keep this module small and consistent with the rest of DSA:

* delivery goes through the existing ``EmailSender`` channel,
* the outlook paragraph goes through ``GeminiAnalyzer.generate_text`` so it
  inherits the configured LiteLLM channels/keys; a failure degrades to
  rule-based text instead of dropping the email,
* portfolio numbers come from ``PortfolioService`` in read-only mode, so the
  background job never writes to the analysis database,
* idempotency uses a claim table in the same SQLite file, mirroring
  ``scheduled_analysis_claim`` so a restart (or a CLI run next to the API
  process) cannot send twice on the same day.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from email.header import Header
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html import escape as html_escape
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from src.formatters import markdown_to_html_document, markdown_to_plain_text
from src.report_language import normalize_report_language
from src.services.portfolio_drawdown import build_drawdown_report

logger = logging.getLogger(__name__)

DAILY_SUMMARY_TASK_NAME = "daily_summary_email"
DELIVERY_TABLE_NAME = "daily_summary_deliveries"
DEFAULT_SEND_TIME = "22:00"
DEFAULT_DATABASE_PATH = "./data/stock_analysis.db"
MAX_TABLE_POSITIONS = 8
MAX_INDEX_LINES = 6
MARKET_REVIEW_REPORT_TYPE = "market_review"
MARKET_REVIEW_HISTORY_LOOKBACK_DAYS = 5
EQUITY_LOOKBACK_DAYS = 180

_HHMM_PATTERN = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


# ---------------------------------------------------------------------------
# Copy (user-visible report content stays multi-language, logs stay English)
# ---------------------------------------------------------------------------

_LABELS: Dict[str, Dict[str, str]] = {
    "zh": {
        "subject": "每日投资总结 {date}",
        "title": "每日投资总结",
        "as_of": "统计日期",
        "market_heading": "今日市场概况",
        "portfolio_heading": "账户与持仓表现",
        "risk_heading": "风险与集中度",
        "outlook_heading": "后市展望与调仓建议",
        "metric": "项目",
        "value": "数值",
        "position": "标的",
        "weight": "权重",
        "today_change": "今日涨跌",
        "unrealized": "浮动盈亏",
        "total_equity": "总资产",
        "day_pnl": "今日盈亏",
        "cumulative_pnl": "累计浮动盈亏",
        "cash": "可用现金",
        "market_value": "持仓市值",
        "overview": "组合概览",
        "account_heading": "账户分项",
        "holdings_heading": "持仓明细",
        "account": "账户",
        "currency": "币种",
        "equity": "权益",
        "allocation": "资产结构",
        "change_vs_base": "较基准日",
        "market_cn": "A股",
        "market_hk": "港股",
        "market_us": "美股",
        "market_other": "其他",
        "base_date": "对比基准日",
        "market_light": "市场温度",
        "market_summary": "复盘结论",
        "market_position_advice": "仓位建议",
        "market_watchlist": "次日观察",
        "market_missing": "本地暂无配置市场（{region}）的近期大盘复盘数据（可能未启用大盘复盘调度）。",
        "market_indices": "主要指数",
        "no_positions": "当前没有持仓记录。",
        "position_table_note": "仅列出权重最高的 {count} 个持仓。",
        "concentration_ok": "最大单一持仓权重 {top}%，未超过 {threshold}% 集中度阈值。",
        "concentration_warn": "最大单一持仓 {symbol} 权重 {top}%，超过 {threshold}% 集中度阈值。",
        "top3_line": "前三大持仓合计权重 {pct}%。",
        "stop_loss_ok": "没有持仓触及 {threshold}% 止损警戒线。",
        "stop_loss_warn": "{count} 个持仓触及 {threshold}% 止损警戒线：{items}。",
        "drawdown_ok": "近 {days} 日最大回撤 {pct}%，未超过 {threshold}% 阈值。",
        "drawdown_warn": "近 {days} 日最大回撤 {pct}%，超过 {threshold}% 阈值。",
        "data_gaps": "{count} 个持仓缺少本地行情价格，未计入市值与浮动盈亏。",
        "drawdown_insufficient": "近 {days} 日只有一个净值快照，暂不计算回撤。",
        "market_trade_date": "复盘日期",
        "llm_unavailable": "（LLM 总结不可用，以下为规则化建议）",
        "rule_flat": "持仓整体波动有限，建议维持现有仓位，等待明确的方向信号。",
        "rule_loss": "组合今日回撤，建议先控制新增仓位，优先处理跌破止损线的持仓。",
        "rule_gain": "组合今日上涨，可继续持有强势标的，但不建议在放量冲高时追高。",
        "rule_concentration": "集中度偏高，建议分批降低最大单一持仓权重。",
        "footer": "本邮件由 DSA 自动生成，数据来自本地行情与分析记录，仅供参考，不构成投资建议。",
    },
    "en": {
        "subject": "Daily Portfolio Digest {date}",
        "title": "Daily Portfolio Digest",
        "as_of": "As of",
        "market_heading": "Market Overview",
        "portfolio_heading": "Accounts and Holdings",
        "risk_heading": "Risk and Concentration",
        "outlook_heading": "Outlook and Rebalancing",
        "metric": "Metric",
        "value": "Value",
        "position": "Symbol",
        "weight": "Weight",
        "today_change": "Today",
        "unrealized": "Unrealized",
        "total_equity": "Total Equity",
        "day_pnl": "Today PnL",
        "cumulative_pnl": "Unrealized PnL",
        "cash": "Cash",
        "market_value": "Market Value",
        "overview": "Portfolio Overview",
        "account_heading": "Accounts",
        "holdings_heading": "Holdings",
        "account": "Account",
        "currency": "Currency",
        "equity": "Equity",
        "allocation": "Asset Allocation",
        "change_vs_base": "vs Baseline",
        "market_cn": "A-shares",
        "market_hk": "Hong Kong",
        "market_us": "US stocks",
        "market_other": "Other",
        "base_date": "Baseline Date",
        "market_light": "Market Temperature",
        "market_summary": "Review Conclusion",
        "market_position_advice": "Position Guidance",
        "market_watchlist": "Next-session Watchlist",
        "market_missing": "No recent stored market review for the configured market ({region}); market review scheduling may be disabled.",
        "market_indices": "Main Indices",
        "no_positions": "No open positions recorded.",
        "position_table_note": "Showing the {count} largest positions by weight.",
        "concentration_ok": "Largest single position weight {top}%, within the {threshold}% concentration threshold.",
        "concentration_warn": "Largest single position {symbol} weight {top}%, above the {threshold}% concentration threshold.",
        "top3_line": "Top three positions sum to {pct}% of equity.",
        "stop_loss_ok": "No position is at the {threshold}% stop-loss warning line.",
        "stop_loss_warn": "{count} position(s) at the {threshold}% stop-loss warning line: {items}.",
        "drawdown_ok": "Max drawdown over {days} days is {pct}%, within the {threshold}% threshold.",
        "drawdown_warn": "Max drawdown over {days} days is {pct}%, above the {threshold}% threshold.",
        "data_gaps": "{count} position(s) have no local quote and are excluded from market value and PnL.",
        "drawdown_insufficient": "Only one equity snapshot in the last {days} days, so drawdown is not computed.",
        "market_trade_date": "Review Date",
        "llm_unavailable": "(LLM outlook unavailable; rule-based guidance below)",
        "rule_flat": "Portfolio movement is limited; keep the current exposure and wait for a clearer signal.",
        "rule_loss": "The portfolio fell today; keep new exposure small and handle holdings that broke their stop level first.",
        "rule_gain": "The portfolio rose today; holding the strong names is fine, but avoid chasing a high-volume spike.",
        "rule_concentration": "Concentration is high; consider trimming the largest single position in stages.",
        "footer": "Generated automatically by DSA from local quotes and analysis records. For reference only, not investment advice.",
    },
    "ko": {
        "subject": "일일 포트폴리오 요약 {date}",
        "title": "일일 포트폴리오 요약",
        "as_of": "기준일",
        "market_heading": "오늘의 시장 개요",
        "portfolio_heading": "계좌 및 보유 종목",
        "risk_heading": "리스크와 집중도",
        "outlook_heading": "전망과 리밸런싱",
        "metric": "항목",
        "value": "값",
        "position": "종목",
        "weight": "비중",
        "today_change": "오늘",
        "unrealized": "평가손익",
        "total_equity": "총자산",
        "day_pnl": "오늘 손익",
        "cumulative_pnl": "누적 평가손익",
        "cash": "현금",
        "market_value": "평가금액",
        "overview": "포트폴리오 개요",
        "account_heading": "계좌별",
        "holdings_heading": "보유 종목",
        "account": "계좌",
        "currency": "통화",
        "equity": "순자산",
        "allocation": "자산 구성",
        "change_vs_base": "기준일 대비",
        "market_cn": "A주",
        "market_hk": "홍콩",
        "market_us": "미국",
        "market_other": "기타",
        "base_date": "기준일",
        "market_light": "시장 온도",
        "market_summary": "리뷰 결론",
        "market_position_advice": "비중 제안",
        "market_watchlist": "다음 거래일 관찰",
        "market_missing": "설정된 시장({region})의 최근 시장 리뷰 데이터가 없습니다(시장 리뷰 스케줄이 꺼져 있을 수 있음).",
        "market_indices": "주요 지수",
        "no_positions": "보유 종목이 없습니다.",
        "position_table_note": "비중이 큰 {count}개 종목만 표시합니다.",
        "concentration_ok": "최대 단일 종목 비중 {top}%로 {threshold}% 집중도 기준 이내입니다.",
        "concentration_warn": "최대 단일 종목 {symbol} 비중 {top}%로 {threshold}% 집중도 기준을 초과했습니다.",
        "top3_line": "상위 3개 종목 비중 합계는 {pct}%입니다.",
        "stop_loss_ok": "{threshold}% 손절 경계에 도달한 종목이 없습니다.",
        "stop_loss_warn": "{count}개 종목이 {threshold}% 손절 경계에 도달했습니다: {items}.",
        "drawdown_ok": "최근 {days}일 최대 낙폭은 {pct}%로 {threshold}% 기준 이내입니다.",
        "drawdown_warn": "최근 {days}일 최대 낙폭은 {pct}%로 {threshold}% 기준을 초과했습니다.",
        "data_gaps": "{count}개 종목은 로컬 시세가 없어 평가금액과 평가손익에서 제외했습니다.",
        "drawdown_insufficient": "최근 {days}일간 순자산 스냅샷이 1개뿐이어서 낙폭을 계산하지 않습니다.",
        "market_trade_date": "리뷰 날짜",
        "llm_unavailable": "(LLM 전망을 사용할 수 없어 규칙 기반 제안을 표시합니다)",
        "rule_flat": "포트폴리오 변동이 제한적입니다. 현재 비중을 유지하며 방향 신호를 기다리세요.",
        "rule_loss": "오늘 포트폴리오가 하락했습니다. 신규 비중을 줄이고 손절선 이탈 종목을 먼저 정리하세요.",
        "rule_gain": "오늘 포트폴리오가 상승했습니다. 강한 종목은 보유하되 거래량 급증 구간 추격은 피하세요.",
        "rule_concentration": "집중도가 높습니다. 최대 단일 종목 비중을 분할 축소하세요.",
        "footer": "본 메일은 DSA가 로컬 시세와 분석 기록으로 자동 생성했습니다. 참고용이며 투자 권유가 아닙니다.",
    },
}


def get_summary_labels(language: Optional[str]) -> Dict[str, str]:
    """Return the localized copy used by the daily summary email."""
    return _LABELS[normalize_report_language(language)]


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def normalize_send_time(value: Any, default: str = DEFAULT_SEND_TIME) -> str:
    """Return a valid ``HH:MM`` send time, falling back to *default*."""
    candidate = str(value or "").strip()
    if _HHMM_PATTERN.match(candidate):
        return candidate
    fallback = str(default or DEFAULT_SEND_TIME).strip()
    return fallback if _HHMM_PATTERN.match(fallback) else DEFAULT_SEND_TIME


@dataclass(frozen=True)
class DailySummarySettings:
    """Runtime settings for the daily summary email."""

    enabled: bool = False
    send_time: str = DEFAULT_SEND_TIME
    llm_enabled: bool = True
    image_enabled: bool = True
    receivers: Tuple[str, ...] = ()

    @classmethod
    def from_config(cls, config: Any) -> "DailySummarySettings":
        """Build settings from the shared ``Config`` object (no extra keys)."""
        receivers = tuple(
            str(item).strip()
            for item in (getattr(config, "email_receivers", None) or [])
            if str(item).strip()
        )
        return cls(
            enabled=bool(getattr(config, "daily_summary_enabled", False)),
            send_time=normalize_send_time(getattr(config, "daily_summary_time", DEFAULT_SEND_TIME)),
            llm_enabled=bool(getattr(config, "daily_summary_llm_enabled", True)),
            image_enabled=bool(getattr(config, "daily_summary_image_enabled", True)),
            receivers=receivers,
        )

    def is_due(self, now: datetime) -> bool:
        """Return True when today's send time has been reached."""
        return now.strftime("%H:%M") >= self.send_time


# ---------------------------------------------------------------------------
# Idempotency (claim table in the shared SQLite file)
# ---------------------------------------------------------------------------


def _database_path_from_storage() -> Optional[Path]:
    """Return the SQLite file the running process already opened, if any.

    The claim table must live in the same file the portfolio data lives in. The
    Config default is a *relative* path, so a packaged build would otherwise put
    it next to the backend executable.
    """
    try:
        from src.storage import get_db  # local import: storage is heavy and optional in tests

        url = get_db()._engine.url  # noqa: SLF001 - no public accessor exists
        if url.get_backend_name() != "sqlite":
            return None
        database = url.database
        if not database or database == ":memory:":
            return None
        return Path(database)
    except Exception:  # noqa: BLE001 - best effort, caller falls back to config
        return None


def resolve_database_path(config: Any) -> Path:
    """Return the analysis database path this process actually uses.

    An absolute configured path is authoritative. The Config default is *relative*
    (``./data/stock_analysis.db``), which in a packaged build would resolve next to
    the backend executable — so relative values are anchored to the SQLite file
    storage already opened, falling back to the working directory.
    """
    raw = str(getattr(config, "database_path", None) or "").strip()
    path = Path(raw) if raw else Path(DEFAULT_DATABASE_PATH)
    if path.is_absolute():
        return path
    from_storage = _database_path_from_storage()
    return from_storage or path.resolve()


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    return sqlite3.connect(str(db_path), timeout=10)


def claim_daily_summary_delivery(
    db_path: Path,
    summary_date: date,
    *,
    trigger: str = "scheduled",
) -> bool:
    """Atomically claim today's summary delivery.

    Returns ``True`` only for the caller that inserted the row, so a restart or a
    second process cannot send another email for the same day.
    """
    day = summary_date.isoformat()
    now = time.time()
    with closing(_connect(db_path)) as connection:
        with connection:
            connection.execute(
                f"CREATE TABLE IF NOT EXISTS {DELIVERY_TABLE_NAME} ("
                "summary_date TEXT PRIMARY KEY, status TEXT NOT NULL, "
                "trigger TEXT NOT NULL, detail TEXT, created_at REAL NOT NULL, "
                "updated_at REAL NOT NULL)"
            )
            cursor = connection.execute(
                f"INSERT OR IGNORE INTO {DELIVERY_TABLE_NAME} "
                "(summary_date, status, trigger, detail, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (day, "sending", trigger, None, now, now),
            )
            if cursor.rowcount != 1:
                return False
            connection.execute(
                f"DELETE FROM {DELIVERY_TABLE_NAME} WHERE created_at < ?",
                (now - 90 * 24 * 60 * 60,),
            )
    return True


def update_daily_summary_delivery(
    db_path: Path,
    summary_date: date,
    *,
    status: str,
    detail: Optional[str] = None,
    trigger: Optional[str] = None,
) -> None:
    """Record the outcome of a claimed delivery."""
    day = summary_date.isoformat()
    now = time.time()
    with closing(_connect(db_path)) as connection:
        with connection:
            connection.execute(
                f"CREATE TABLE IF NOT EXISTS {DELIVERY_TABLE_NAME} ("
                "summary_date TEXT PRIMARY KEY, status TEXT NOT NULL, "
                "trigger TEXT NOT NULL, detail TEXT, created_at REAL NOT NULL, "
                "updated_at REAL NOT NULL)"
            )
            if trigger is None:
                connection.execute(
                    f"UPDATE {DELIVERY_TABLE_NAME} SET status = ?, detail = ?, updated_at = ? "
                    "WHERE summary_date = ?",
                    (status, detail, now, day),
                )
            else:
                connection.execute(
                    f"INSERT INTO {DELIVERY_TABLE_NAME} "
                    "(summary_date, status, trigger, detail, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(summary_date) DO UPDATE SET "
                    "status = excluded.status, trigger = excluded.trigger, "
                    "detail = excluded.detail, updated_at = excluded.updated_at",
                    (day, status, trigger, detail, now, now),
                )


def read_daily_summary_delivery(db_path: Path, summary_date: date) -> Optional[Dict[str, Any]]:
    """Return the recorded delivery row for one day, or ``None``."""
    day = summary_date.isoformat()
    if not db_path.exists():
        return None
    with closing(_connect(db_path)) as connection:
        connection.row_factory = sqlite3.Row
        try:
            row = connection.execute(
                f"SELECT summary_date, status, trigger, detail, created_at, updated_at "
                f"FROM {DELIVERY_TABLE_NAME} WHERE summary_date = ?",
                (day,),
            ).fetchone()
        except sqlite3.OperationalError:
            return None
    return dict(row) if row is not None else None


# ---------------------------------------------------------------------------
# Data providers (overridable so tests never touch a real database)
# ---------------------------------------------------------------------------

MarketProvider = Callable[[Any, date], Dict[str, Any]]
PortfolioProvider = Callable[[Any, date], Dict[str, Any]]
OutlookGenerator = Callable[[str, Any], Optional[str]]


def _safe_float(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:  # NaN
        return None
    return number


def _truncate(text: str, limit: int) -> str:
    """Shorten long user-facing strings without breaking the sentence tail."""
    if limit <= 0 or len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _load_market_review_payloads(config: Any, as_of: date) -> List[Dict[str, Any]]:
    """Load stored market-review payloads from the local analysis history."""
    from src.storage import DatabaseManager

    db = DatabaseManager.get_instance()
    rows, _total = db.get_analysis_history_paginated(
        report_type=MARKET_REVIEW_REPORT_TYPE,
        start_date=as_of - timedelta(days=MARKET_REVIEW_HISTORY_LOOKBACK_DAYS),
        end_date=as_of,
        limit=20,
    )
    payloads: List[Dict[str, Any]] = []
    for row in rows:
        raw = getattr(row, "context_snapshot", None)
        if not raw:
            continue
        try:
            snapshot = raw if isinstance(raw, dict) else json.loads(raw)
        except (TypeError, ValueError):
            continue
        payload = snapshot.get("market_review_payload") if isinstance(snapshot, dict) else None
        if isinstance(payload, dict) and payload:
            payloads.append(payload)
    return payloads


def _payload_for_region(payload: Dict[str, Any], region: str) -> Optional[Dict[str, Any]]:
    """Return the single-market payload matching *region*.

    A review of another market must never stand in for the configured one: the
    digest reads as "today's market" and would otherwise mix, for example, US
    indices into a CNY portfolio summary.
    """
    markets = payload.get("markets")
    if isinstance(markets, dict) and markets:
        candidate = markets.get(region)
        return candidate if isinstance(candidate, dict) else None
    declared = str(payload.get("region") or "").strip().lower()
    if declared and declared != region:
        return None
    return payload


def _default_market_provider(config: Any, as_of: date) -> Dict[str, Any]:
    """Read today's market background from the stored market review."""
    raw_region = str(getattr(config, "market_review_region", "cn") or "cn")
    region = raw_region.split(",")[0].strip().lower() or "cn"
    empty: Dict[str, Any] = {"available": False, "region": region}
    try:
        payloads = _load_market_review_payloads(config, as_of)
    except Exception as exc:  # noqa: BLE001 - market background is optional
        logger.warning("Daily summary could not load market review history: %s", exc)
        return empty

    for payload in payloads:
        selected = _payload_for_region(payload, region)
        if not selected:
            continue
        indices = []
        for item in selected.get("indices") or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or item.get("code") or "").strip()
            change_pct = _safe_float(item.get("change_pct"))
            if not name:
                continue
            indices.append({"name": name, "change_pct": change_pct})
            if len(indices) >= MAX_INDEX_LINES:
                break
        light = selected.get("market_light") if isinstance(selected.get("market_light"), dict) else {}
        summary_block = selected.get("summary") if isinstance(selected.get("summary"), dict) else {}
        plan = selected.get("next_day_plan") if isinstance(selected.get("next_day_plan"), dict) else {}
        watchlist = [
            _truncate(str(item).strip(), 40)
            for item in (plan.get("watchlist") or [])
            if str(item).strip()
        ][:3]
        return {
            "available": True,
            "region": region,
            "trade_date": str(selected.get("date") or "").strip() or None,
            "indices": indices,
            "light_label": str(light.get("label") or "").strip(),
            "light_score": _safe_float(light.get("score")),
            "light_temperature": str(light.get("temperature_label") or "").strip(),
            "summary_text": str(
                summary_block.get("core_conclusion") or selected.get("title") or ""
            ).strip(),
            "position_advice": str(summary_block.get("position_advice") or "").strip(),
            "watchlist": watchlist,
        }
    return empty


def _aggregate_positions(accounts: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Merge per-account positions into one symbol-level list."""
    merged: Dict[str, Dict[str, Any]] = {}
    for account in accounts:
        for position in account.get("positions") or []:
            if not isinstance(position, dict):
                continue
            symbol = str(position.get("symbol") or "").strip()
            if not symbol:
                continue
            entry = merged.setdefault(
                symbol,
                {
                    "symbol": symbol,
                    "market": str(position.get("market") or "").strip(),
                    "quantity": 0.0,
                    "market_value": 0.0,
                    "unrealized_pnl": 0.0,
                    "cost": 0.0,
                    "price_available": False,
                    "last_price": None,
                },
            )
            market_value_base = float(position.get("market_value_base") or 0.0)
            unrealized_base = float(position.get("unrealized_pnl_base") or 0.0)
            entry["quantity"] += float(position.get("quantity") or 0.0)
            entry["market_value"] += market_value_base
            entry["unrealized_pnl"] += unrealized_base
            # ``PortfolioService`` converts market value and PnL into the account
            # base currency but leaves ``total_cost`` in the position currency.
            # Deriving the cost from the converted fields keeps the percentage
            # denominator in the same currency as the numerator; using
            # ``total_cost`` would mix currencies for HK/US positions and skew
            # the stop-loss check.
            entry["cost"] += market_value_base - unrealized_base
            if position.get("price_available"):
                entry["price_available"] = True
                entry["last_price"] = _safe_float(position.get("last_price"))
    return list(merged.values())


def _previous_equity_by_account(
    rows: Sequence[Any],
    as_of: date,
    *,
    currency: Optional[str] = None,
    account_ids: Optional[Set[int]] = None,
) -> Tuple[Dict[int, float], Optional[date]]:
    """Return the latest recorded equity per account strictly before *as_of*.

    ``account_ids`` restricts the comparison to the accounts still held today and
    ``currency`` drops rows recorded in another base currency, so the aggregate
    never adds up values that are not comparable.
    """
    previous: Dict[int, Tuple[date, float]] = {}
    for row in rows:
        snapshot_date = getattr(row, "snapshot_date", None)
        account_id = getattr(row, "account_id", None)
        total_equity = _safe_float(getattr(row, "total_equity", None))
        if not isinstance(snapshot_date, date) or account_id is None or total_equity is None:
            continue
        if snapshot_date >= as_of:
            continue
        if account_ids is not None and int(account_id) not in account_ids:
            continue
        row_currency = str(getattr(row, "base_currency", "") or "").strip()
        if currency and row_currency and row_currency != currency:
            continue
        current = previous.get(int(account_id))
        if current is None or snapshot_date > current[0]:
            previous[int(account_id)] = (snapshot_date, total_equity)
    if not previous:
        return {}, None
    latest_date = max(item[0] for item in previous.values())
    return {account_id: item[1] for account_id, item in previous.items()}, latest_date


def _equity_history(
    rows: Sequence[Any],
    as_of: date,
    current_equity: float,
    *,
    currency: Optional[str] = None,
) -> List[Tuple[date, float]]:
    """Aggregate recorded equity per snapshot date and append today's value."""
    by_date: Dict[date, float] = {}
    for row in rows:
        snapshot_date = getattr(row, "snapshot_date", None)
        total_equity = _safe_float(getattr(row, "total_equity", None))
        if not isinstance(snapshot_date, date) or total_equity is None:
            continue
        if snapshot_date > as_of:
            continue
        row_currency = str(getattr(row, "base_currency", "") or "").strip()
        if currency and row_currency and row_currency != currency:
            continue
        by_date[snapshot_date] = by_date.get(snapshot_date, 0.0) + total_equity
    by_date[as_of] = current_equity
    return sorted(by_date.items())


def _account_breakdown(
    accounts: Sequence[Dict[str, Any]],
    previous_by_account: Dict[int, float],
    total_equity: float,
    *,
    single_currency: bool,
) -> List[Dict[str, Any]]:
    """Build per-account rows from the snapshot already loaded by the provider.

    Everything here is derived from ``get_portfolio_snapshot`` rows plus the
    previously recorded equity per account, so the render layer never has to
    read the database again. A mixed-currency aggregate cannot turn native
    balances into a share of the total, so ``weight_pct`` stays ``None`` there
    instead of mixing currencies.
    """
    rows: List[Dict[str, Any]] = []
    for item in accounts:
        raw_id = item.get("account_id")
        try:
            account_id = int(raw_id) if raw_id is not None else None
        except (TypeError, ValueError):
            account_id = None
        equity = _safe_float(item.get("total_equity")) or 0.0
        previous_equity = (
            _safe_float(previous_by_account.get(account_id)) if account_id is not None else None
        )
        rows.append(
            {
                "account_id": account_id,
                "name": str(item.get("account_name") or item.get("broker") or "").strip()
                or (f"#{account_id}" if account_id is not None else "—"),
                "currency": str(item.get("base_currency") or "").strip(),
                "total_equity": equity,
                "weight_pct": (
                    equity / total_equity * 100.0
                    if single_currency and total_equity
                    else None
                ),
                "day_change": (
                    equity - previous_equity if previous_equity is not None else None
                ),
                "day_change_pct": (
                    (equity / previous_equity - 1.0) * 100.0
                    if previous_equity
                    else None
                ),
            }
        )
    rows.sort(key=lambda row: row.get("total_equity") or 0.0, reverse=True)
    return rows


def _portfolio_drawdown(
    *,
    config: Any,
    repo: Any,
    portfolio_service: Any,
    as_of: date,
    cost_method: str,
    rows: Sequence[Any],
) -> Optional[Dict[str, Any]]:
    """Drawdown block computed with the risk dashboard's caliber.

    Delegates to ``src.services.portfolio_drawdown`` (funded-account window +
    TWR with external flows removed) instead of re-deriving a raw equity peak,
    so the digest and the risk dashboard cannot report different drawdowns for
    the same history.

    Returns ``None`` when the payload cannot supply the block (custom provider,
    a service without FX conversion, or an unexpected read error): the digest
    must still go out, and ``build_risk_section`` then reports the drawdown as
    not computed instead of claiming a zero or falling back to a flow-blind
    raw-equity peak.
    """
    if not callable(getattr(portfolio_service, "convert_amount", None)):
        return None
    try:
        return build_drawdown_report(
            repo=repo,
            portfolio_service=portfolio_service,
            account_id=None,
            as_of_date=as_of,
            cost_method=cost_method,
            threshold_pct=float(
                getattr(config, "portfolio_risk_drawdown_alert_pct", 15.0)
            ),
            lookback_days=EQUITY_LOOKBACK_DAYS,
            rows=list(rows),
        )
    except Exception as exc:  # noqa: BLE001 - a risk block must not block the digest
        logger.warning("daily summary drawdown unavailable: %s", exc)
        return None


def _default_portfolio_provider(config: Any, as_of: date) -> Dict[str, Any]:
    """Read the portfolio in read-only mode and add local day-change context."""
    from src.repositories.portfolio_repo import PortfolioRepository
    from src.services.portfolio_service import PortfolioService

    repo = PortfolioRepository()
    service = PortfolioService(repo=repo)
    snapshot = service.get_portfolio_snapshot(as_of=as_of, read_only=True)
    accounts = [item for item in (snapshot.get("accounts") or []) if isinstance(item, dict)]
    rows = repo.list_daily_snapshots_for_risk(
        as_of=as_of,
        cost_method=str(snapshot.get("cost_method") or "fifo"),
        lookback_days=EQUITY_LOOKBACK_DAYS,
    )
    currency = str(snapshot.get("currency") or "CNY")
    today_ids = {
        int(item["account_id"])
        for item in accounts
        if item.get("account_id") is not None
    }
    previous_by_account, previous_date = _previous_equity_by_account(
        rows, as_of, currency=currency, account_ids=today_ids or None
    )
    total_equity = float(snapshot.get("total_equity") or 0.0)
    # Report a day change only for a like-for-like comparison: every account held
    # today must also have a comparable recorded value, otherwise a newly added
    # account would masquerade as a gain and a closed one as a loss.
    previous_total = (
        sum(previous_by_account.values())
        if previous_by_account and (not today_ids or set(previous_by_account) == today_ids)
        else None
    )
    # Snapshot rows keep their own account base currency, so they may only be
    # summed for history when the aggregate is single-currency.
    base_currencies = {
        str(item.get("base_currency") or "").strip() for item in accounts
    } - {""}
    single_currency = len(base_currencies) <= 1

    positions = _aggregate_positions(accounts)
    for entry in positions:
        weight_base = total_equity if total_equity else 0.0
        entry["weight_pct"] = (
            entry["market_value"] / weight_base * 100.0 if weight_base else None
        )
        pnl_cost = entry.get("cost") or 0.0
        entry["unrealized_pct"] = (
            entry["unrealized_pnl"] / pnl_cost * 100.0 if pnl_cost else None
        )
        entry["day_change_pct"] = None
        if entry["price_available"] and entry.get("last_price"):
            try:
                latest_close = repo.get_latest_close_with_date(
                    symbol=entry["symbol"],
                    as_of=as_of,
                )
            except Exception:  # noqa: BLE001 - day change is best effort
                latest_close = None
            # Only a close recorded for the snapshot day makes "today's change" meaningful;
            # weekends / stale feeds would otherwise render a table full of +0.00%.
            if latest_close and latest_close[1] == as_of:
                try:
                    previous_close = repo.get_latest_close_with_date(
                        symbol=entry["symbol"],
                        as_of=as_of - timedelta(days=1),
                    )
                except Exception:  # noqa: BLE001 - day change is best effort
                    previous_close = None
                if previous_close:
                    previous_price = _safe_float(previous_close[0])
                    if previous_price:
                        entry["day_change_pct"] = (
                            float(entry["last_price"]) / previous_price - 1.0
                        ) * 100.0
    positions.sort(key=lambda item: item.get("market_value") or 0.0, reverse=True)

    return {
        "currency": currency,
        "account_count": int(snapshot.get("account_count") or 0),
        "total_equity": total_equity,
        "total_cash": float(snapshot.get("total_cash") or 0.0),
        "total_market_value": float(snapshot.get("total_market_value") or 0.0),
        "realized_pnl": float(snapshot.get("realized_pnl") or 0.0),
        "unrealized_pnl": float(snapshot.get("unrealized_pnl") or 0.0),
        "data_quality": str(snapshot.get("data_quality") or "ok"),
        "limitations": list(snapshot.get("limitations") or []),
        "previous_date": previous_date.isoformat() if previous_date else None,
        "previous_total_equity": previous_total,
        "day_change": (
            total_equity - previous_total if previous_total is not None else None
        ),
        "day_change_pct": (
            (total_equity - previous_total) / previous_total * 100.0
            if previous_total
            else None
        ),
        "equity_history": (
            _equity_history(rows, as_of, total_equity, currency=currency)
            if single_currency
            else []
        ),
        # Same caliber as /api/v1/portfolio/risk's drawdown block; ``None`` when
        # it cannot be derived, which makes the risk section fall back instead
        # of reporting a fabricated zero.
        "drawdown": _portfolio_drawdown(
            config=config,
            repo=repo,
            portfolio_service=service,
            as_of=as_of,
            cost_method=str(snapshot.get("cost_method") or "fifo"),
            rows=rows,
        ),
        "account_breakdown": _account_breakdown(
            accounts,
            previous_by_account,
            total_equity,
            single_currency=single_currency,
        ),
        "positions": positions,
    }


def _default_outlook_generator(prompt: str, config: Any) -> Optional[str]:
    """Generate the outlook paragraph through the configured LLM channels.

    The budget must cover hidden reasoning tokens: reasoning models such as the
    DeepSeek route configured in this repo spend the allotment before emitting
    content and then answer with an empty body. Measured on the repository's
    channel: 900 tokens always empty, 2048 empty about half the time, 4096 clean.
    """
    from src.analyzer import GeminiAnalyzer

    analyzer = GeminiAnalyzer(config=config)
    return analyzer.generate_text(prompt, max_tokens=4096, temperature=0.6)


# ---------------------------------------------------------------------------
# Risk rules (reuses PORTFOLIO_RISK_* thresholds, no new switches)
# ---------------------------------------------------------------------------


def build_risk_section(config: Any, portfolio: Dict[str, Any], language: str) -> Dict[str, Any]:
    """Derive concentration / stop-loss / drawdown risk lines from the snapshot."""
    labels = get_summary_labels(language)
    concentration_threshold = float(
        getattr(config, "portfolio_risk_concentration_alert_pct", 35.0)
    )
    stop_loss_threshold = float(getattr(config, "portfolio_risk_stop_loss_alert_pct", 10.0))
    drawdown_threshold = float(getattr(config, "portfolio_risk_drawdown_alert_pct", 15.0))

    positions = [item for item in portfolio.get("positions") or [] if isinstance(item, dict)]
    weighted = [item for item in positions if item.get("weight_pct") is not None]
    top = max(weighted, key=lambda item: item["weight_pct"]) if weighted else None
    top3_pct = sum(item["weight_pct"] for item in weighted[:3]) if weighted else 0.0

    lines: List[str] = []
    flags: List[str] = []
    if top is not None:
        if top["weight_pct"] > concentration_threshold:
            lines.append(labels["concentration_warn"].format(
                symbol=top["symbol"],
                top=f"{top['weight_pct']:.1f}",
                threshold=f"{concentration_threshold:.0f}",
            ))
            flags.append("concentration")
        else:
            lines.append(labels["concentration_ok"].format(
                top=f"{top['weight_pct']:.1f}",
                threshold=f"{concentration_threshold:.0f}",
            ))
        if weighted:
            lines.append(labels["top3_line"].format(pct=f"{top3_pct:.1f}"))

    breached = [
        item for item in positions
        if item.get("unrealized_pct") is not None
        and item["unrealized_pct"] <= -stop_loss_threshold
    ]
    if breached:
        lines.append(labels["stop_loss_warn"].format(
            count=len(breached),
            threshold=f"{stop_loss_threshold:.0f}",
            items=", ".join(
                f"{item['symbol']} {item['unrealized_pct']:+.1f}%" for item in breached[:5]
            ),
        ))
        flags.append("stop_loss")
    else:
        lines.append(labels["stop_loss_ok"].format(threshold=f"{stop_loss_threshold:.0f}"))

    # One caliber only: the flow-adjusted block is the same number the risk
    # dashboard shows (funded-account window + TWR), so one history cannot
    # yield 60% here and 0.5% there. There is deliberately no raw-equity-peak
    # fallback: a payload without the block reports "not computed" instead of
    # resurrecting the bug that read a withdrawal as a loss.
    drawdown_block = portfolio.get("drawdown")
    drawdown_block = drawdown_block if isinstance(drawdown_block, dict) else None
    covered_points = _safe_float(drawdown_block.get("series_points")) if drawdown_block else None
    drawdown_pct = 0.0
    drawdown_coverage: Optional[Dict[str, Any]] = None
    drawdown_basis = "unavailable"
    comparable = False
    if covered_points is not None:
        drawdown_pct = max(0.0, _safe_float(drawdown_block.get("max_drawdown_pct")) or 0.0)
        coverage = drawdown_block.get("coverage")
        drawdown_coverage = coverage if isinstance(coverage, dict) else None
        drawdown_basis = "funded_accounts_flow_adjusted"
        comparable = int(covered_points) >= 2
    if drawdown_pct > drawdown_threshold:
        lines.append(labels["drawdown_warn"].format(
            days=EQUITY_LOOKBACK_DAYS,
            pct=f"{drawdown_pct:.1f}",
            threshold=f"{drawdown_threshold:.0f}",
        ))
        flags.append("drawdown")
    elif comparable:
        lines.append(labels["drawdown_ok"].format(
            days=EQUITY_LOOKBACK_DAYS,
            pct=f"{drawdown_pct:.1f}",
            threshold=f"{drawdown_threshold:.0f}",
        ))
    else:
        # Without a second comparable equity point the drawdown cannot be
        # evaluated; state that instead of silently dropping one risk dimension.
        lines.append(labels["drawdown_insufficient"].format(days=EQUITY_LOOKBACK_DAYS))

    missing_quotes = [item for item in positions if not item.get("price_available")]
    if missing_quotes:
        lines.append(labels["data_gaps"].format(count=len(missing_quotes)))

    if not positions:
        lines.append(labels["no_positions"])

    return {
        "lines": lines,
        "flags": flags,
        "concentration_pct": top["weight_pct"] if top else None,
        "concentration_symbol": top["symbol"] if top else None,
        "concentration_threshold_pct": concentration_threshold,
        "top3_weight_pct": top3_pct,
        "stop_loss_threshold_pct": stop_loss_threshold,
        "stop_loss_symbols": [item["symbol"] for item in breached],
        "drawdown_pct": drawdown_pct,
        "drawdown_threshold_pct": drawdown_threshold,
        # Which window/basis the number covers, mirroring risk.drawdown.coverage.
        "drawdown_coverage": drawdown_coverage,
        "drawdown_basis": drawdown_basis,
    }


# ---------------------------------------------------------------------------
# Report model
# ---------------------------------------------------------------------------


@dataclass
class DailySummaryReport:
    """Everything the email body needs."""

    as_of: date
    language: str
    market: Dict[str, Any]
    portfolio: Dict[str, Any]
    risk: Dict[str, Any]
    outlook_text: str
    outlook_source: str = "rules"
    settings: Optional[DailySummarySettings] = None
    extra: Dict[str, Any] = field(default_factory=dict)

    def to_public_dict(self) -> Dict[str, Any]:
        """Return a JSON-safe diagnostics payload (no email body)."""
        return {
            "as_of": self.as_of.isoformat(),
            "language": self.language,
            "market_available": bool(self.market.get("available")),
            "market_region": self.market.get("region"),
            "position_count": len(self.portfolio.get("positions") or []),
            "total_equity": self.portfolio.get("total_equity"),
            "day_change": self.portfolio.get("day_change"),
            "risk_flags": list(self.risk.get("flags") or []),
            "outlook_source": self.outlook_source,
        }


def _build_outlook_prompt(report: DailySummaryReport) -> str:
    """Build the free-form LLM prompt from the collected numbers."""
    market = report.market
    portfolio = report.portfolio
    risk = report.risk
    language = normalize_report_language(report.language)
    if language == "en":
        instruction = (
            "Write in English. Output Markdown only, no code fences. "
            "Use two short sections: 'Outlook' (2-4 bullet points) and "
            "'Rebalancing' (2-4 concrete actions). Stay within 220 words, "
            "quote only the numbers given below, never invent data, and end with "
            "'Not investment advice.'"
        )
    elif language == "ko":
        instruction = (
            "한국어로 작성하세요. Markdown만 출력하고 코드 블록은 쓰지 마세요. "
            "'전망' 2-4개 항목과 '리밸런싱' 2-4개 실행 항목으로 구성하고 220단어 이내로 "
            "아래 수치만 인용하세요. 데이터를 만들지 말고 '투자 권유가 아닙니다.'로 끝내세요."
        )
    else:
        instruction = (
            "用中文输出，只输出 Markdown，不要代码块。分两小节："
            "「后市展望」2-4 条要点、「调仓建议」2-4 条可执行动作，总字数不超过 260 字。"
            "只能引用下面给出的数字，不得编造数据，结尾注明「不构成投资建议」。"
        )

    index_text = ", ".join(
        f"{item['name']} {item['change_pct']:+.2f}%"
        for item in market.get("indices") or []
        if item.get("change_pct") is not None
    ) or "n/a"
    position_text = "; ".join(
        "{symbol} weight {weight}% unrealized {pnl}%".format(
            symbol=item.get("symbol"),
            weight=f"{item['weight_pct']:.1f}" if item.get("weight_pct") is not None else "n/a",
            pnl=f"{item['unrealized_pct']:.1f}" if item.get("unrealized_pct") is not None else "n/a",
        )
        for item in (portfolio.get("positions") or [])[:6]
    ) or "none"
    facts = [
        f"date: {report.as_of.isoformat()}",
        f"market region: {market.get('region')}; indices: {index_text}",
        (
            f"market light: {market.get('light_label') or 'n/a'} "
            f"({market.get('light_score') if market.get('light_score') is not None else 'n/a'}), "
            f"temperature: {market.get('light_temperature') or 'n/a'}"
        ),
        f"market conclusion: {market.get('summary_text') or 'n/a'}",
        f"market position guidance: {market.get('position_advice') or 'n/a'}",
        (
            f"portfolio: total assets {portfolio.get('total_equity')} "
            f"(this is total assets, NOT the equity asset class), "
            f"cash {portfolio.get('total_cash')}, "
            f"unrealized {portfolio.get('unrealized_pnl')}, "
            f"today change {portfolio.get('day_change')} "
            f"({portfolio.get('day_change_pct')}%)"
        ),
        f"positions: {position_text}",
        (
            f"risk: top concentration {risk.get('concentration_pct')}% "
            f"(threshold {risk.get('concentration_threshold_pct')}%), "
            f"drawdown {risk.get('drawdown_pct')}% "
            f"(threshold {risk.get('drawdown_threshold_pct')}%), "
            f"stop-loss hits: {risk.get('stop_loss_symbols') or 'none'}"
        ),
    ]
    return (
        "You are a disciplined portfolio reviewer for a retail investor.\n"
        f"{instruction}\n\n"
        "Facts:\n- " + "\n- ".join(facts) + "\n"
    )


def build_rule_based_outlook(report: DailySummaryReport) -> str:
    """Deterministic outlook used whenever the LLM is unavailable."""
    labels = get_summary_labels(report.language)
    lines: List[str] = []
    day_change = _safe_float(report.portfolio.get("day_change"))
    if day_change is not None:
        if day_change < 0:
            lines.append(f"- {labels['rule_loss']}")
        elif day_change > 0:
            lines.append(f"- {labels['rule_gain']}")
        else:
            lines.append(f"- {labels['rule_flat']}")
    else:
        lines.append(f"- {labels['rule_flat']}")
    if "concentration" in (report.risk.get("flags") or []):
        lines.append(f"- {labels['rule_concentration']}")
    stop_loss_symbols = report.risk.get("stop_loss_symbols") or []
    if stop_loss_symbols:
        threshold_text = f"{float(report.risk.get('stop_loss_threshold_pct') or 0.0):.0f}"
        lines.append(
            "- "
            + labels["stop_loss_warn"].format(
                count=len(stop_loss_symbols),
                threshold=threshold_text,
                items=", ".join(stop_loss_symbols[:5]),
            )
        )
    watchlist = report.market.get("watchlist") or []
    if watchlist:
        lines.append(f"- {labels['market_watchlist']}: {', '.join(watchlist)}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _fmt_money(value: Any) -> str:
    number = _safe_float(value)
    if number is None:
        return "—"
    return f"{number:,.2f}"


def _fmt_signed(value: Any, suffix: str = "") -> str:
    number = _safe_float(value)
    if number is None:
        return "—"
    return f"{number:+,.2f}{suffix}"


def _fmt_pct(value: Any, signed: bool = True) -> str:
    number = _safe_float(value)
    if number is None:
        return "—"
    return f"{number:+.2f}%" if signed else f"{number:.2f}%"


def _market_bullet_lines(market: Dict[str, Any], labels: Dict[str, str]) -> List[str]:
    """Market section bullets, shared by the Markdown and image bodies."""
    lines: List[str] = []
    if market.get("available"):
        if market.get("trade_date"):
            # The newest stored review may be older than ``as_of`` (weekend,
            # holiday, or the review schedule disabled), so state its real date.
            lines.append(f"- {labels['market_trade_date']}: {market['trade_date']}")
        for item in market.get("indices") or []:
            if item.get("change_pct") is None:
                continue
            lines.append(f"- {item['name']}: {_fmt_pct(item['change_pct'])}")
        light_parts = [
            part for part in (
                str(market.get("light_label") or "").strip(),
                f"{_safe_float(market.get('light_score')):.0f}"
                if _safe_float(market.get("light_score")) is not None else "",
                str(market.get("light_temperature") or "").strip(),
            ) if part
        ]
        if light_parts:
            lines.append(f"- {labels['market_light']}: {' / '.join(light_parts)}")
        if market.get("summary_text"):
            lines.append(f"- {labels['market_summary']}: {market['summary_text']}")
        if market.get("position_advice"):
            lines.append(f"- {labels['market_position_advice']}: {market['position_advice']}")
        if market.get("watchlist"):
            lines.append(f"- {labels['market_watchlist']}: {', '.join(market['watchlist'])}")
    else:
        lines.append(
            f"- {labels['market_missing'].format(region=market.get('region') or 'n/a')}"
        )
    return lines


def render_markdown(report: DailySummaryReport) -> str:
    """Render the digest as Markdown (the email channel converts it to HTML)."""
    labels = get_summary_labels(report.language)
    market = report.market
    portfolio = report.portfolio
    lines: List[str] = [
        f"# {labels['title']} · {report.as_of.isoformat()}",
        "",
        f"## {labels['market_heading']}",
    ]

    lines.extend(_market_bullet_lines(market, labels))
    lines.append("")

    lines.append(f"## {labels['portfolio_heading']}")
    lines.append("")
    lines.append(f"| {labels['metric']} | {labels['value']} |")
    lines.append("| --- | --- |")
    currency = str(portfolio.get("currency") or "").strip()
    suffix = f" {currency}" if currency else ""
    day_change_text = _fmt_signed(portfolio.get("day_change"))
    day_change_pct = _fmt_pct(portfolio.get("day_change_pct"))
    if portfolio.get("day_change") is not None:
        day_change_text = f"{day_change_text} ({day_change_pct})"
    lines.append(f"| {labels['total_equity']} | {_fmt_money(portfolio.get('total_equity'))}{suffix} |")
    lines.append(f"| {labels['day_pnl']} | {day_change_text}{suffix} |")
    lines.append(f"| {labels['cumulative_pnl']} | {_fmt_signed(portfolio.get('unrealized_pnl'))}{suffix} |")
    lines.append(f"| {labels['market_value']} | {_fmt_money(portfolio.get('total_market_value'))}{suffix} |")
    lines.append(f"| {labels['cash']} | {_fmt_money(portfolio.get('total_cash'))}{suffix} |")
    if portfolio.get("previous_date"):
        lines.append(f"| {labels['base_date']} | {portfolio['previous_date']} |")
    lines.append("")

    positions = list(portfolio.get("positions") or [])
    if not positions:
        lines.append(f"- {labels['no_positions']}")
    else:
        lines.append(
            f"| {labels['position']} | {labels['weight']} | "
            f"{labels['today_change']} | {labels['unrealized']} |"
        )
        lines.append("| --- | --- | --- | --- |")
        for item in positions[:MAX_TABLE_POSITIONS]:
            lines.append(
                "| {symbol} | {weight} | {day} | {pnl} |".format(
                    symbol=item.get("symbol"),
                    weight=_fmt_pct(item.get("weight_pct"), signed=False),
                    day=_fmt_pct(item.get("day_change_pct")),
                    pnl=f"{_fmt_signed(item.get('unrealized_pnl'))} ({_fmt_pct(item.get('unrealized_pct'))})",
                )
            )
        if len(positions) > MAX_TABLE_POSITIONS:
            lines.append("")
            lines.append(
                f"- {labels['position_table_note'].format(count=MAX_TABLE_POSITIONS)}"
            )
    lines.append("")

    lines.append(f"## {labels['risk_heading']}")
    lines.append("")
    for line in report.risk.get("lines") or []:
        lines.append(f"- {line}")
    lines.append("")

    lines.append(f"## {labels['outlook_heading']}")
    lines.append("")
    if report.outlook_source != "llm":
        lines.append(f"*{labels['llm_unavailable']}*")
        lines.append("")
    lines.append(report.outlook_text.strip() or f"- {labels['rule_flat']}")
    lines.append("")
    lines.append(f"> {labels['footer']}")
    return "\n".join(lines).strip() + "\n"


def render_email_bodies(report: DailySummaryReport) -> Tuple[str, str]:
    """Return ``(plain_text, html)`` bodies for previews and diagnostics."""
    markdown = render_markdown(report)
    return markdown_to_plain_text(markdown), markdown_to_html_document(markdown)


# ---------------------------------------------------------------------------
# Image edition (inline PNGs; the only switch is DAILY_SUMMARY_IMAGE_ENABLED)
# ---------------------------------------------------------------------------

IMAGE_BODY_STYLE = (
    "font-family:-apple-system,'Segoe UI','Microsoft YaHei',sans-serif;"
    "font-size:16px;line-height:1.75;color:#22262c;max-width:780px;margin:0 auto;padding:8px;"
)
IMAGE_STYLE = (
    "width:100%;height:auto;max-width:760px;border:1px solid #e6eaf0;"
    "border-radius:10px;display:block;margin:10px 0;"
)
IMAGE_HEADING_STYLE = "font-size:18px;margin:26px 0 6px;color:#0f172a;"


def _allocation_items(
    portfolio: Dict[str, Any], labels: Dict[str, str]
) -> List[Tuple[str, float]]:
    """Share of total assets per market plus cash, in percent (one decimal)."""
    total_equity = _safe_float(portfolio.get("total_equity")) or 0.0
    total_cash = _safe_float(portfolio.get("total_cash")) or 0.0
    buckets: Dict[str, float] = {}
    for position in portfolio.get("positions") or []:
        if not isinstance(position, dict):
            continue
        value = _safe_float(position.get("market_value")) or 0.0
        if value <= 0:
            continue
        market = str(position.get("market") or "").strip().lower()
        key = f"market_{market}"
        label = labels[key] if key in labels else labels["market_other"]
        buckets[label] = buckets.get(label, 0.0) + value
    if total_equity <= 0:
        total_equity = sum(buckets.values()) + max(total_cash, 0.0)
    if total_equity <= 0:
        return []
    items = [
        (label, value / total_equity * 100.0)
        for label, value in buckets.items()
        if value > 0
    ]
    if total_cash > 0:
        items.append((labels["cash"], total_cash / total_equity * 100.0))
    items.sort(key=lambda item: item[1], reverse=True)
    return [(label, round(percent, 1)) for label, percent in items]


def build_image_view(report: DailySummaryReport) -> Dict[str, Any]:
    """Pre-format every image section with the Markdown body's own numbers.

    Only formatting happens here: the same ``_fmt_*`` helpers, labels and
    ``MAX_TABLE_POSITIONS`` cap as :func:`render_markdown`, so the picture and
    the text version can never disagree on a figure or a decimal place.
    """
    labels = get_summary_labels(report.language)
    portfolio = report.portfolio
    currency = str(portfolio.get("currency") or "").strip()
    suffix = f" {currency}" if currency else ""
    previous_date = str(portfolio.get("previous_date") or "").strip()
    day_change = portfolio.get("day_change")

    cards: List[Tuple[str, str, str]] = [
        (
            labels["total_equity"],
            f"{_fmt_money(portfolio.get('total_equity'))}{suffix}",
            f"{labels['base_date']} {previous_date}" if previous_date else "",
        ),
        (
            labels["day_pnl"],
            f"{_fmt_signed(day_change)}{suffix}",
            _fmt_pct(portfolio.get("day_change_pct")) if day_change is not None else "",
        ),
        (
            labels["cumulative_pnl"],
            f"{_fmt_signed(portfolio.get('unrealized_pnl'))}{suffix}",
            "",
        ),
        (
            labels["market_value"],
            f"{_fmt_money(portfolio.get('total_market_value'))}{suffix}",
            "",
        ),
        (
            labels["cash"],
            f"{_fmt_money(portfolio.get('total_cash'))}{suffix}",
            "",
        ),
    ]
    sections: List[Dict[str, Any]] = [
        {
            "cid": "cards",
            "kind": "cards",
            "title": labels["overview"],
            "alt": labels["overview"],
            "items": cards,
        }
    ]

    breakdown = [
        row
        for row in portfolio.get("account_breakdown") or []
        if isinstance(row, dict)
    ]
    if breakdown:
        rows: List[List[str]] = []
        for row in breakdown:
            row_currency = str(row.get("currency") or currency or "").strip()
            change = row.get("day_change")
            rows.append(
                [
                    str(row.get("name") or "—"),
                    row_currency or "—",
                    _fmt_money(row.get("total_equity")),
                    _fmt_pct(row.get("weight_pct"), signed=False),
                    _fmt_signed(change) if change is not None else "—",
                ]
            )
        sections.append(
            {
                "cid": "accounts",
                "kind": "table",
                "title": labels["account_heading"],
                "alt": labels["account_heading"],
                "header": [
                    labels["account"],
                    labels["currency"],
                    labels["equity"],
                    labels["weight"],
                    labels["change_vs_base"],
                ],
                "rows": rows,
                "align": "llrrr",
            }
        )

    positions = [item for item in portfolio.get("positions") or [] if isinstance(item, dict)]
    if positions:
        table_rows: List[List[str]] = []
        for item in positions[:MAX_TABLE_POSITIONS]:
            table_rows.append(
                [
                    str(item.get("symbol") or ""),
                    _fmt_pct(item.get("weight_pct"), signed=False),
                    _fmt_pct(item.get("day_change_pct")),
                    f"{_fmt_signed(item.get('unrealized_pnl'))} ({_fmt_pct(item.get('unrealized_pct'))})",
                ]
            )
        footnote = None
        if len(positions) > MAX_TABLE_POSITIONS:
            footnote = labels["position_table_note"].format(count=MAX_TABLE_POSITIONS)
        sections.append(
            {
                "cid": "holdings",
                "kind": "table",
                "title": labels["holdings_heading"],
                "alt": labels["portfolio_heading"],
                "header": [
                    labels["position"],
                    labels["weight"],
                    labels["today_change"],
                    labels["unrealized"],
                ],
                "rows": table_rows,
                "align": "lrrr",
                "footnote": footnote,
            }
        )

    allocation = _allocation_items(portfolio, labels)
    if allocation:
        sections.append(
            {
                "cid": "allocation",
                "kind": "donut",
                "title": labels["allocation"],
                "alt": labels["allocation"],
                "items": allocation,
            }
        )

    return {"sections": sections}


def _markdown_fragment_html(text: str) -> str:
    """Convert the outlook fragment to HTML without wrapping a whole document."""
    import markdown2

    return markdown2.markdown(
        text, extras=["tables", "fenced-code-blocks", "break-on-newline"]
    )


def build_image_email_bodies(
    report: DailySummaryReport,
    view: Dict[str, Any],
    markdown: str,
    image_cids: Sequence[str] = (),
) -> Tuple[str, str]:
    """Return ``(plain_text, html)`` for the image edition.

    The HTML carries short text (market, risk, outlook) plus ``cid:`` images;
    the plain-text alternative is the complete Markdown digest, so a client
    that strips images still receives every number.
    """
    labels = get_summary_labels(report.language)
    portfolio = report.portfolio
    available = set(image_cids)
    titles = {
        str(section.get("cid")): str(section.get("title") or "")
        for section in view.get("sections") or []
        if isinstance(section, dict)
    }
    currency = str(portfolio.get("currency") or "").strip()
    suffix = f" {currency}" if currency else ""

    summary_bits = [
        f"{labels['total_equity']} {_fmt_money(portfolio.get('total_equity'))}{suffix}"
    ]
    if portfolio.get("day_change") is not None:
        summary_bits.append(
            f"{labels['day_pnl']} {_fmt_signed(portfolio.get('day_change'))} "
            f"({_fmt_pct(portfolio.get('day_change_pct'))}){suffix}"
        )
    summary_bits.append(
        f"{labels['cumulative_pnl']} {_fmt_signed(portfolio.get('unrealized_pnl'))}{suffix}"
    )

    html: List[str] = [f'<div style="{IMAGE_BODY_STYLE}">']
    html.append(
        f'<h1 style="font-size:21px;margin:8px 0 2px;">'
        f"{html_escape(labels['title'])} · {report.as_of.isoformat()}</h1>"
    )
    meta = f"{labels['as_of']}: {report.as_of.isoformat()}"
    if portfolio.get("previous_date"):
        meta += f" · {labels['base_date']}: {portfolio['previous_date']}"
    html.append(f'<div style="color:#6e7681;font-size:13px;">{html_escape(meta)}</div>')
    html.append(
        f'<p style="margin:14px 0 4px;font-size:16px;">'
        f"<b>{html_escape(' · '.join(summary_bits))}</b></p>"
    )

    def _image(cid: str) -> str:
        alt = titles.get(cid) or cid
        return f'<img src="cid:{cid}" alt="{html_escape(alt)}" style="{IMAGE_STYLE}" />'

    if "cards" in available:
        html.append(_image("cards"))

    market_lines = [
        line[2:] if line.startswith("- ") else line
        for line in _market_bullet_lines(report.market, labels)
    ]
    if market_lines:
        html.append(
            f'<h2 style="{IMAGE_HEADING_STYLE}">{html_escape(labels["market_heading"])}</h2>'
        )
        html.append('<ul style="padding-left:20px;margin:6px 0;">')
        html.extend(
            f'<li style="margin:5px 0;">{html_escape(line)}</li>' for line in market_lines
        )
        html.append("</ul>")

    portfolio_images = [
        cid for cid in ("accounts", "holdings", "allocation") if cid in available
    ]
    if portfolio_images:
        html.append(
            f'<h2 style="{IMAGE_HEADING_STYLE}">'
            f'{html_escape(labels["portfolio_heading"])}</h2>'
        )
        html.extend(_image(cid) for cid in portfolio_images)

    risk_lines = [str(line) for line in report.risk.get("lines") or []]
    if risk_lines:
        html.append(
            f'<h2 style="{IMAGE_HEADING_STYLE}">{html_escape(labels["risk_heading"])}</h2>'
        )
        html.append('<ul style="padding-left:20px;margin:6px 0;">')
        html.extend(f'<li style="margin:5px 0;">{html_escape(line)}</li>' for line in risk_lines)
        html.append("</ul>")

    html.append(
        f'<h2 style="{IMAGE_HEADING_STYLE}">{html_escape(labels["outlook_heading"])}</h2>'
    )
    if report.outlook_source != "llm":
        html.append(
            f'<p style="color:#6e7681;font-size:13px;">'
            f"<i>{html_escape(labels['llm_unavailable'])}</i></p>"
        )
    html.append(_markdown_fragment_html(report.outlook_text.strip() or f"- {labels['rule_flat']}"))
    html.append(
        f'<p style="color:#6e7681;font-size:12px;margin-top:24px;">'
        f"{html_escape(labels['footer'])}</p>"
    )
    html.append("</div>")

    return markdown_to_plain_text(markdown), "\n".join(html)


def build_image_email_message(
    *,
    subject: str,
    receivers: Sequence[str],
    plain_text: str,
    html: str,
    images: Sequence[Any],
) -> MIMEMultipart:
    """Assemble the ``multipart/related`` message with one part per PNG."""
    message = MIMEMultipart("related")
    message["Subject"] = Header(subject, "utf-8")
    if receivers:
        message["To"] = ", ".join(str(item) for item in receivers)

    alternative = MIMEMultipart("alternative")
    alternative.attach(MIMEText(plain_text, "plain", "utf-8"))
    alternative.attach(MIMEText(html, "html", "utf-8"))
    message.attach(alternative)

    for image in images:
        cid = str(getattr(image, "cid"))
        part = MIMEImage(getattr(image, "png"), _subtype="png")
        part.add_header("Content-ID", f"<{cid}>")
        part.add_header("Content-Disposition", "inline", filename=f"{cid}.png")
        message.attach(part)
    return message


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class DailySummaryService:
    """Build and deliver the daily summary email."""

    def __init__(
        self,
        config: Any,
        *,
        now_fn: Optional[Callable[[], datetime]] = None,
        sender: Optional[Any] = None,
        market_provider: Optional[MarketProvider] = None,
        portfolio_provider: Optional[PortfolioProvider] = None,
        outlook_generator: Optional[OutlookGenerator] = None,
        db_path: Optional[Path] = None,
    ) -> None:
        self.config = config
        self._now = now_fn or datetime.now
        self._sender = sender
        self._market_provider = market_provider or _default_market_provider
        self._portfolio_provider = portfolio_provider or _default_portfolio_provider
        self._outlook_generator = outlook_generator or _default_outlook_generator
        self._db_path = Path(db_path) if db_path is not None else resolve_database_path(config)

    # -- data ---------------------------------------------------------
    def build_report(self, as_of: Optional[date] = None) -> DailySummaryReport:
        """Collect data and build the report (never raises for optional parts)."""
        settings = DailySummarySettings.from_config(self.config)
        target_date = as_of or self._now().date()
        language = normalize_report_language(getattr(self.config, "report_language", "zh"))

        try:
            market = self._market_provider(self.config, target_date)
        except Exception as exc:  # noqa: BLE001 - market background is optional
            logger.warning("Daily summary market section failed: %s", exc)
            market = {"available": False, "region": None}
        try:
            portfolio = self._portfolio_provider(self.config, target_date)
        except Exception as exc:  # noqa: BLE001 - keep the email going with empty portfolio
            logger.warning("Daily summary portfolio section failed: %s", exc)
            portfolio = {"positions": [], "equity_history": [], "total_equity": 0.0}
        risk = build_risk_section(self.config, portfolio, language)

        report = DailySummaryReport(
            as_of=target_date,
            language=language,
            market=market,
            portfolio=portfolio,
            risk=risk,
            outlook_text="",
            outlook_source="rules",
            settings=settings,
        )
        report.outlook_text, report.outlook_source = self._build_outlook(report)
        return report

    def _build_outlook(self, report: DailySummaryReport) -> Tuple[str, str]:
        settings = report.settings or DailySummarySettings.from_config(self.config)
        if settings.llm_enabled:
            prompt = _build_outlook_prompt(report)
            failed = False
            try:
                text = self._outlook_generator(prompt, self.config)
            except Exception as exc:  # noqa: BLE001 - LLM outages must not block the email
                logger.warning("Daily summary LLM outlook failed, using rules: %s", exc)
                failed = True
                text = None
            cleaned = str(text or "").strip()
            if not cleaned and not failed:
                # A truncated reasoning budget answers with an empty body now and
                # then. One immediate retry removes that flakiness; a raised error
                # is not retried so a hard failure stays a single call.
                logger.info("Daily summary LLM outlook returned empty text, retrying once")
                try:
                    text = self._outlook_generator(prompt, self.config)
                except Exception as exc:  # noqa: BLE001 - keep the email going
                    logger.warning("Daily summary LLM outlook retry failed, using rules: %s", exc)
                    text = None
                cleaned = str(text or "").strip()
            if cleaned:
                return cleaned, "llm"
            logger.info("Daily summary LLM outlook unavailable, using rules")
        return build_rule_based_outlook(report), "rules"

    # -- delivery -----------------------------------------------------
    def _resolve_sender(self) -> Any:
        if self._sender is not None:
            return self._sender
        from src.notification_sender.email_sender import EmailSender

        return EmailSender(self.config)

    def _email_configured(self) -> bool:
        return bool(
            getattr(self.config, "email_sender", None)
            and getattr(self.config, "email_password", None)
        )

    def deliver(
        self,
        *,
        dry_run: bool = False,
        force: bool = False,
        trigger: str = "scheduled",
    ) -> Dict[str, Any]:
        """Build and (optionally) send today's summary.

        ``dry_run`` renders without touching the network or the delivery table and
        ignores the enabled flag and the send time, so it can always preview the
        body. ``force`` ignores the enabled flag, the send time and the per-day
        claim, and backs the operator re-send command.
        """
        settings = DailySummarySettings.from_config(self.config)
        now = self._now()
        as_of = now.date()
        result: Dict[str, Any] = {
            "as_of": as_of.isoformat(),
            "trigger": trigger,
            "dry_run": bool(dry_run),
            "send_time": settings.send_time,
            "llm_enabled": settings.llm_enabled,
        }
        if not settings.enabled and not force and not dry_run:
            return {**result, "sent": False, "reason": "disabled"}
        if not settings.is_due(now) and not force and not dry_run:
            return {**result, "sent": False, "reason": "before_send_time"}

        claimed = False
        if not dry_run and not force:
            try:
                claimed = claim_daily_summary_delivery(self._db_path, as_of, trigger=trigger)
            except Exception as exc:  # noqa: BLE001 - a broken claim store must not crash
                logger.warning("Daily summary claim failed: %s", exc)
                return {**result, "sent": False, "reason": "claim_failed"}
            if not claimed:
                # Debug, not info: the poll task re-checks the claim every minute
                # for the rest of the day once the email has gone out.
                logger.debug("Daily summary already delivered for %s", as_of.isoformat())
                return {**result, "sent": False, "reason": "already_sent_today"}

        try:
            report = self.build_report(as_of=as_of)
        except Exception as exc:  # noqa: BLE001 - report error must keep the host loop alive
            logger.warning("Daily summary report build failed: %s", exc)
            if claimed:
                self._record(as_of, status="failed", detail="report_build_failed", force=force)
            return {**result, "sent": False, "reason": "report_failed"}

        markdown = render_markdown(report)
        labels = get_summary_labels(report.language)
        subject = labels["subject"].format(date=as_of.isoformat())
        payload = {
            **result,
            **report.to_public_dict(),
            "subject": subject,
            "content": markdown,
            "content_chars": len(markdown),
        }

        if dry_run:
            plain_text, html = render_email_bodies(report)
            return {
                **payload,
                "sent": False,
                "reason": "dry_run",
                "content_text": plain_text,
                "content_html": html,
            }

        if not self._email_configured():
            if claimed:
                self._record(as_of, status="failed", detail="email_not_configured", force=force)
            return {**payload, "sent": False, "reason": "email_not_configured"}

        try:
            sender = self._resolve_sender()
            message = None
            if settings.image_enabled and hasattr(sender, "send_prepared_message"):
                message = self._prepare_image_email(
                    report,
                    markdown,
                    subject=subject,
                    receivers=list(settings.receivers),
                )
            if message is not None:
                sent = bool(sender.send_prepared_message(message))
            else:
                sent = bool(
                    sender.send_to_email(
                        markdown,
                        subject=subject,
                        receivers=list(settings.receivers) or None,
                    )
                )
        except Exception as exc:  # noqa: BLE001 - delivery failure must not propagate
            logger.warning("Daily summary email delivery failed: %s", exc)
            self._record(as_of, status="failed", detail=type(exc).__name__, force=force)
            return {**payload, "sent": False, "reason": "send_failed"}

        self._record(as_of, status="sent" if sent else "failed", detail=None, force=force)
        if sent:
            logger.info(
                "Daily summary email sent for %s (trigger=%s, outlook=%s)",
                as_of.isoformat(),
                trigger,
                report.outlook_source,
            )
        else:
            logger.warning("Daily summary email reported a delivery failure for %s", as_of.isoformat())
        return {**payload, "sent": sent, "reason": "sent" if sent else "send_failed"}

    def _prepare_image_email(
        self,
        report: DailySummaryReport,
        markdown: str,
        *,
        subject: str,
        receivers: Sequence[str],
    ) -> Optional[MIMEMultipart]:
        """Build the inline-image message, or ``None`` to keep the Markdown one.

        Degrades quietly: a missing Pillow, a machine without a CJK font, any
        drawing error or a MIME assembly error all end up as one English
        warning and the caller sends the Markdown email instead.
        """
        try:
            from src.services.daily_summary_render import render_report_images

            view = build_image_view(report)
            images = render_report_images(view)
            if not images:
                logger.warning(
                    "Daily summary images unavailable, falling back to the Markdown email"
                )
                return None
            plain_text, html = build_image_email_bodies(
                report, view, markdown, [image.cid for image in images]
            )
            return build_image_email_message(
                subject=subject,
                receivers=receivers,
                plain_text=plain_text,
                html=html,
                images=images,
            )
        except Exception as exc:  # noqa: BLE001 - images are an enhancement, never a blocker
            logger.warning(
                "Daily summary image email unavailable, falling back to the Markdown email: %s",
                exc,
            )
            return None

    def _record(self, as_of: date, *, status: str, detail: Optional[str], force: bool) -> None:
        try:
            update_daily_summary_delivery(
                self._db_path,
                as_of,
                status=status,
                detail=detail,
                trigger="manual" if force else None,
            )
        except Exception as exc:  # noqa: BLE001 - bookkeeping is best effort
            logger.warning("Daily summary delivery record failed: %s", exc)


def run_daily_summary_if_due(config_provider: Callable[[], Any]) -> None:
    """Scheduler entry point: send today's summary once the send time is reached."""
    try:
        config = config_provider() if callable(config_provider) else config_provider
        settings = DailySummarySettings.from_config(config)
        if not settings.enabled:
            return
        service = DailySummaryService(config)
        result = service.deliver(trigger="scheduler")
        if not result.get("sent"):
            logger.debug("Daily summary task skipped: %s", result.get("reason"))
    except Exception as exc:  # noqa: BLE001 - background task must never break the loop
        logger.warning("Daily summary background task failed: %s", exc)


def _main(argv: Optional[Sequence[str]] = None) -> int:
    """Offline manual run: ``python -m src.services.daily_summary_service``."""
    import argparse

    parser = argparse.ArgumentParser(description="Render or send the daily summary email")
    parser.add_argument("--send", action="store_true", help="Actually send the email")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Ignore DAILY_SUMMARY_ENABLED/time window and the per-day claim",
    )
    parser.add_argument("--print", dest="print_only", action="store_true", help="Print the Markdown body")
    args = parser.parse_args(list(argv) if argv is not None else None)

    from src.config import get_config

    service = DailySummaryService(get_config())
    result = service.deliver(
        dry_run=not args.send,
        force=args.force,
        trigger="cli",
    )
    print(f"sent={result.get('sent')} reason={result.get('reason')} as_of={result.get('as_of')}")
    if args.print_only and result.get("content"):
        print("-" * 60)
        print(result["content"])
    return 0 if result.get("sent") or result.get("reason") in {"dry_run", "before_send_time", "already_sent_today", "disabled"} else 1


if __name__ == "__main__":  # pragma: no cover - manual entry point
    raise SystemExit(_main())
