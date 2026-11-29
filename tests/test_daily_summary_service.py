# -*- coding: utf-8 -*-
"""Offline tests for the daily summary email (no SMTP, no LLM, no live DB)."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.config import Config
from src.core.config_registry import get_field_definition
from src.services.daily_summary_service import (
    DAILY_SUMMARY_TASK_NAME,
    EQUITY_LOOKBACK_DAYS,
    DailySummaryReport,
    DailySummaryService,
    DailySummarySettings,
    build_risk_section,
    build_rule_based_outlook,
    claim_daily_summary_delivery,
    get_summary_labels,
    normalize_send_time,
    read_daily_summary_delivery,
    render_email_bodies,
    render_markdown,
    run_daily_summary_if_due,
    update_daily_summary_delivery,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 27, 22, 30)


def _config(tmp_path: Path, **overrides) -> SimpleNamespace:
    base = dict(
        database_path=str(tmp_path / "stock_analysis.db"),
        email_sender="sender@example.com",
        email_password="secret",
        email_receivers=["receiver@example.com"],
        report_language="zh",
        market_review_region="cn",
        daily_summary_enabled=True,
        daily_summary_time="22:00",
        daily_summary_llm_enabled=True,
        portfolio_risk_concentration_alert_pct=35.0,
        portfolio_risk_drawdown_alert_pct=15.0,
        portfolio_risk_stop_loss_alert_pct=10.0,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _market_stub(_config, as_of):
    return {
        "available": True,
        "region": "cn",
        "trade_date": as_of.isoformat(),
        "indices": [
            {"name": "上证指数", "change_pct": 0.62},
            {"name": "深证成指", "change_pct": -0.31},
        ],
        "light_label": "需观察",
        "light_score": 49.0,
        "light_temperature": "震荡",
        "summary_text": "指数分化，波动率回落",
        "position_advice": "4-5成",
        "watchlist": ["纳指能否守住低点"],
    }


def _portfolio_stub(_config, as_of):
    return {
        "currency": "CNY",
        "account_count": 2,
        "total_equity": 200000.0,
        "total_cash": 20000.0,
        "total_market_value": 180000.0,
        "realized_pnl": 0.0,
        "unrealized_pnl": 12000.0,
        "previous_date": "2026-11-26",
        "previous_total_equity": 198000.0,
        "day_change": 2000.0,
        "day_change_pct": 1.0101,
        "equity_history": [
            (date(2026, 11, 26), 198000.0),
            (as_of, 200000.0),
        ],
        "positions": [
            {
                "symbol": "600519",
                "market": "cn",
                "quantity": 10.0,
                "market_value": 90000.0,
                "unrealized_pnl": 9000.0,
                "cost": 81000.0,
                "price_available": True,
                "last_price": 9000.0,
                "weight_pct": 45.0,
                "unrealized_pct": 11.11,
                "day_change_pct": -1.2,
            },
            {
                "symbol": "300750",
                "market": "cn",
                "quantity": 20.0,
                "market_value": 50000.0,
                "unrealized_pnl": -6000.0,
                "cost": 56000.0,
                "price_available": True,
                "last_price": 2500.0,
                "weight_pct": 25.0,
                "unrealized_pct": -10.71,
                "day_change_pct": 0.8,
            },
            {
                "symbol": "WMP_X",
                "market": "cn",
                "quantity": 1.0,
                "market_value": 40000.0,
                "unrealized_pnl": 0.0,
                "cost": 40000.0,
                "price_available": False,
                "last_price": None,
                "weight_pct": 20.0,
                "unrealized_pct": 0.0,
                "day_change_pct": None,
            },
        ],
    }


class _FakeSender:
    def __init__(self, *, ok: bool = True) -> None:
        self.ok = ok
        self.calls: list[dict] = []

    def send_to_email(self, content, subject=None, receivers=None):
        self.calls.append({"content": content, "subject": subject, "receivers": receivers})
        return self.ok


def _service(tmp_path: Path, *, config=None, sender=None, llm=None, now=NOW) -> DailySummaryService:
    return DailySummaryService(
        config or _config(tmp_path),
        now_fn=lambda: now,
        sender=sender or _FakeSender(),
        market_provider=_market_stub,
        portfolio_provider=_portfolio_stub,
        outlook_generator=llm or (lambda prompt, cfg: "## 后市展望\n- 继续观察"),
    )


# ---------------------------------------------------------------------------
# Configuration parsing
# ---------------------------------------------------------------------------


def test_normalize_send_time_keeps_valid_and_falls_back() -> None:
    assert normalize_send_time("09:05") == "09:05"
    assert normalize_send_time("23:59") == "23:59"
    assert normalize_send_time("24:00") == "22:00"
    assert normalize_send_time("9:5") == "22:00"
    assert normalize_send_time(None) == "22:00"
    assert normalize_send_time("", default="07:30") == "07:30"


def test_config_parses_daily_summary_time_env() -> None:
    assert Config._parse_daily_summary_time("21:15") == "21:15"
    assert Config._parse_daily_summary_time("bad") == "22:00"
    assert Config._parse_daily_summary_time(None) == "22:00"


def test_settings_from_config_defaults_and_receivers(tmp_path: Path) -> None:
    config = SimpleNamespace()
    settings = DailySummarySettings.from_config(config)
    assert settings.enabled is False
    assert settings.send_time == "22:00"
    assert settings.llm_enabled is True
    assert settings.receivers == ()

    configured = _config(tmp_path, daily_summary_time="08:45")
    settings = DailySummarySettings.from_config(configured)
    assert settings.enabled is True
    assert settings.send_time == "08:45"
    assert settings.receivers == ("receiver@example.com",)


def test_settings_is_due_compares_local_clock() -> None:
    settings = DailySummarySettings(enabled=True, send_time="22:00")
    assert settings.is_due(datetime(2026, 11, 27, 21, 59)) is False
    assert settings.is_due(datetime(2026, 11, 27, 22, 0)) is True
    assert settings.is_due(datetime(2026, 11, 27, 23, 30)) is True


def test_registry_and_env_example_declare_the_new_keys() -> None:
    enabled = get_field_definition("DAILY_SUMMARY_ENABLED")
    assert enabled["category"] == "notification"
    assert enabled["data_type"] == "boolean"
    assert enabled["default_value"] == "false"
    assert enabled["help_key"] and enabled["examples"] and enabled["docs"]

    send_time = get_field_definition("DAILY_SUMMARY_TIME")
    assert send_time["data_type"] == "time"
    assert send_time["ui_control"] == "time"
    assert send_time["default_value"] == "22:00"

    llm = get_field_definition("DAILY_SUMMARY_LLM_ENABLED")
    assert llm["data_type"] == "boolean"
    assert llm["default_value"] == "true"

    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    for key in ("DAILY_SUMMARY_ENABLED", "DAILY_SUMMARY_TIME", "DAILY_SUMMARY_LLM_ENABLED"):
        assert f"# {key}=" in env_example or f"{key}=" in env_example, key


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------


def test_claim_is_at_most_once_per_day(tmp_path: Path) -> None:
    db_path = tmp_path / "stock_analysis.db"
    day = date(2026, 11, 27)

    assert claim_daily_summary_delivery(db_path, day) is True
    assert claim_daily_summary_delivery(db_path, day) is False
    assert claim_daily_summary_delivery(db_path, date(2026, 11, 28)) is True

    update_daily_summary_delivery(db_path, day, status="sent", detail=None)
    record = read_daily_summary_delivery(db_path, day)
    assert record is not None
    assert record["status"] == "sent"
    assert read_daily_summary_delivery(db_path, date(2026, 11, 29)) is None


def test_delivery_is_sent_once_even_when_triggered_twice(tmp_path: Path) -> None:
    sender = _FakeSender()
    service = _service(tmp_path, sender=sender)

    first = service.deliver(trigger="scheduler")
    second = service.deliver(trigger="scheduler")

    assert first["sent"] is True
    assert first["reason"] == "sent"
    assert second["sent"] is False
    assert second["reason"] == "already_sent_today"
    assert len(sender.calls) == 1


def test_delivery_restart_does_not_resend_and_manual_force_does(tmp_path: Path) -> None:
    sender = _FakeSender()
    first_service = _service(tmp_path, sender=sender)
    assert first_service.deliver(trigger="scheduler")["sent"] is True

    # A fresh service instance models a process restart: the claim still holds.
    restarted = _service(tmp_path, sender=sender)
    assert restarted.deliver(trigger="scheduler")["reason"] == "already_sent_today"
    assert len(sender.calls) == 1

    forced = restarted.deliver(trigger="manual", force=True)
    assert forced["sent"] is True
    assert len(sender.calls) == 2


def test_delivery_respects_disabled_flag_and_send_time(tmp_path: Path) -> None:
    sender = _FakeSender()
    disabled = _service(tmp_path, config=_config(tmp_path, daily_summary_enabled=False), sender=sender)
    assert disabled.deliver()["reason"] == "disabled"

    early = _service(tmp_path, sender=sender, now=datetime(2026, 11, 27, 8, 0))
    assert early.deliver()["reason"] == "before_send_time"
    assert sender.calls == []


def test_dry_run_renders_without_sending_or_claiming(tmp_path: Path) -> None:
    sender = _FakeSender()
    service = _service(tmp_path, sender=sender)

    result = service.deliver(dry_run=True)
    assert result["sent"] is False
    assert result["reason"] == "dry_run"
    assert sender.calls == []
    assert "每日投资总结" in result["content"]
    assert read_daily_summary_delivery(Path(service._db_path), date(2026, 11, 27)) is None


# ---------------------------------------------------------------------------
# LLM degradation
# ---------------------------------------------------------------------------


def test_llm_failure_falls_back_to_rules_and_still_sends(tmp_path: Path) -> None:
    def boom(prompt, config):
        raise RuntimeError("llm boom")

    sender = _FakeSender()
    service = _service(tmp_path, sender=sender, llm=boom)
    result = service.deliver(trigger="scheduler")

    assert result["sent"] is True
    assert result["outlook_source"] == "rules"
    content = sender.calls[0]["content"]
    labels = get_summary_labels("zh")
    assert labels["llm_unavailable"] in content
    assert labels["rule_concentration"] in content


def test_llm_empty_response_falls_back_to_rules(tmp_path: Path) -> None:
    service = _service(tmp_path, llm=lambda prompt, cfg: "   ")
    report = service.build_report()
    assert report.outlook_source == "rules"
    assert "concentration" in report.risk["flags"]


def test_llm_success_is_reported_and_kept_verbatim(tmp_path: Path) -> None:
    service = _service(tmp_path, llm=lambda prompt, cfg: "## 展望\n- 持有")
    report = service.build_report()
    assert report.outlook_source == "llm"
    assert "持有" in report.outlook_text


def test_llm_disabled_skips_generation(tmp_path: Path) -> None:
    calls: list[str] = []

    def generator(prompt, config):
        calls.append(prompt)
        return "should not be used"

    config = _config(tmp_path, daily_summary_llm_enabled=False)
    service = _service(tmp_path, config=config, llm=generator)
    report = service.build_report()
    assert report.outlook_source == "rules"
    assert calls == []


def test_llm_prompt_contains_measured_facts(tmp_path: Path) -> None:
    captured: list[str] = []

    def generator(prompt, config):
        captured.append(prompt)
        return "ok"

    service = _service(tmp_path, llm=generator)
    service.build_report()
    prompt = captured[0]
    assert "上证指数" in prompt
    assert "600519" in prompt
    assert "45.0" in prompt


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def test_render_markdown_contains_all_sections(tmp_path: Path) -> None:
    service = _service(tmp_path)
    report = service.build_report()
    markdown = render_markdown(report)
    labels = get_summary_labels("zh")

    for heading in (
        labels["market_heading"],
        labels["portfolio_heading"],
        labels["risk_heading"],
        labels["outlook_heading"],
    ):
        assert f"## {heading}" in markdown
    assert "2026-11-27" in markdown
    assert "200,000.00 CNY" in markdown
    assert "+2,000.00 (+1.01%)" in markdown
    assert "600519" in markdown
    assert labels["footer"] in markdown


def test_render_email_bodies_builds_plain_text_and_html(tmp_path: Path) -> None:
    service = _service(tmp_path)
    report = service.build_report()
    text, html = render_email_bodies(report)

    assert "每日投资总结" in text
    assert "<" not in text.split("每日投资总结")[0]
    assert "<html>" in html and "</html>" in html
    assert "<table>" in html
    assert "600519" in html
    assert "200,000.00" in html


def test_render_english_labels(tmp_path: Path) -> None:
    service = _service(tmp_path, config=_config(tmp_path, report_language="en"))
    report = service.build_report()
    markdown = render_markdown(report)
    assert "Daily Portfolio Digest" in markdown
    assert "Risk and Concentration" in markdown


def test_market_section_reports_missing_data(tmp_path: Path) -> None:
    service = DailySummaryService(
        _config(tmp_path),
        now_fn=lambda: NOW,
        sender=_FakeSender(),
        market_provider=lambda config, as_of: {"available": False, "region": "cn"},
        portfolio_provider=_portfolio_stub,
        outlook_generator=lambda prompt, cfg: "ok",
    )
    markdown = render_markdown(service.build_report())
    expected = get_summary_labels("zh")["market_missing"].format(region="cn")
    assert expected in markdown
    assert "（cn）" in markdown


def test_risk_section_flags_concentration_stop_loss_and_gap(tmp_path: Path) -> None:
    config = _config(tmp_path)
    risk = build_risk_section(config, _portfolio_stub(config, NOW.date()), "zh")

    assert "concentration" in risk["flags"]
    assert "stop_loss" in risk["flags"]
    assert risk["concentration_pct"] == pytest.approx(45.0)
    assert risk["stop_loss_symbols"] == ["300750"]
    assert any("WMP_X" not in line for line in risk["lines"])


def test_rule_based_outlook_mentions_loss_and_stop_lines() -> None:
    config = SimpleNamespace(
        portfolio_risk_concentration_alert_pct=10.0,
        portfolio_risk_drawdown_alert_pct=15.0,
        portfolio_risk_stop_loss_alert_pct=10.0,
    )
    portfolio = _portfolio_stub(config, date(2026, 11, 27))
    portfolio["day_change"] = -1500.0
    risk = build_risk_section(config, portfolio, "zh")
    report = DailySummaryReport(
        as_of=date(2026, 11, 27),
        language="zh",
        market={"available": False},
        portfolio=portfolio,
        risk=risk,
        outlook_text="",
    )
    text = build_rule_based_outlook(report)
    labels = get_summary_labels("zh")
    assert labels["rule_loss"] in text
    assert "300750" in text


# ---------------------------------------------------------------------------
# Scheduler wiring
# ---------------------------------------------------------------------------


def test_background_task_builder_respects_enabled_flag(tmp_path: Path) -> None:
    from src.services.runtime_scheduler import build_daily_summary_background_tasks

    disabled = build_daily_summary_background_tasks(
        _config(tmp_path, daily_summary_enabled=False),
        config_provider=lambda: _config(tmp_path),
    )
    assert disabled == []

    enabled = build_daily_summary_background_tasks(
        _config(tmp_path),
        config_provider=lambda: _config(tmp_path),
    )
    assert len(enabled) == 1
    assert enabled[0]["name"] == DAILY_SUMMARY_TASK_NAME
    assert enabled[0]["run_immediately"] is True


def test_runtime_scheduler_starts_loop_for_summary_without_analysis_schedule(tmp_path: Path) -> None:
    from src.services.runtime_scheduler import RuntimeSchedulerService

    class _FakeScheduler:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.background_tasks = []
            self.daily_task = None

        def set_daily_task(self, task, run_immediately: bool) -> None:
            self.daily_task = task

        def add_background_task(self, task, interval_seconds, run_immediately, name=None) -> None:
            self.background_tasks.append(
                {
                    "task": task,
                    "interval_seconds": interval_seconds,
                    "run_immediately": run_immediately,
                    "name": name,
                }
            )

        def run(self) -> None:
            return None

        def stop(self) -> None:
            return None

        @property
        def schedule(self):
            class _Namespace:
                @staticmethod
                def get_jobs():
                    return []

            return _Namespace

    class _NoopThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self) -> None:
            return None

        def is_alive(self) -> bool:
            return False

    config = SimpleNamespace(
        schedule_enabled=False,
        schedule_time="18:00",
        schedule_times=["18:00"],
        agent_event_monitor_enabled=False,
        daily_summary_enabled=True,
    )
    service = RuntimeSchedulerService(config_provider=lambda: config)
    service._reload_config = lambda: config

    with patch("src.services.runtime_scheduler.Scheduler", _FakeScheduler), patch(
        "src.services.runtime_scheduler.threading.Thread", _NoopThread
    ):
        service.reconcile_from_config()

    scheduler = service._scheduler
    assert scheduler is not None
    assert scheduler.daily_task is None
    names = [entry["name"] for entry in scheduler.background_tasks]
    assert names == [DAILY_SUMMARY_TASK_NAME]
    assert service.status()["enabled"] is True


def test_runtime_scheduler_stays_stopped_when_nothing_is_enabled(tmp_path: Path) -> None:
    from src.services.runtime_scheduler import RuntimeSchedulerService

    config = SimpleNamespace(
        schedule_enabled=False,
        schedule_time="18:00",
        schedule_times=["18:00"],
        agent_event_monitor_enabled=False,
        daily_summary_enabled=False,
    )
    service = RuntimeSchedulerService(config_provider=lambda: config)
    service.reconcile_from_config()
    assert service.status()["enabled"] is False


def test_run_daily_summary_if_due_gates_on_enabled_and_clock(tmp_path: Path) -> None:
    sent: list[dict] = []

    class _Service:
        def __init__(self, config):
            self.config = config

        def deliver(self, *, dry_run=False, force=False, trigger="scheduled"):
            sent.append({"trigger": trigger, "force": force})
            return {"sent": True, "reason": "sent"}

    provider = lambda: _config(tmp_path)  # noqa: E731
    with patch("src.services.daily_summary_service.DailySummaryService", _Service):
        run_daily_summary_if_due(provider)
    assert len(sent) == 1
    assert sent[0]["trigger"] == "scheduler"

    sent.clear()
    with patch("src.services.daily_summary_service.DailySummaryService", _Service):
        run_daily_summary_if_due(lambda: _config(tmp_path, daily_summary_enabled=False))
    assert sent == []


def test_run_daily_summary_if_due_swallows_errors(tmp_path: Path) -> None:
    class _Exploding:
        def __init__(self, config):
            raise RuntimeError("boom")

    with patch("src.services.daily_summary_service.DailySummaryService", _Exploding):
        # Must not raise: a broken summary job cannot break the scheduler loop.
        run_daily_summary_if_due(lambda: _config(tmp_path))


# ---------------------------------------------------------------------------
# Snapshot aggregation: currency and account-set correctness
#
# ``_default_portfolio_provider`` is the only place where the digest touches the
# real portfolio tables, and the stub above cannot exercise it. These tests drive
# it through a fake repository/service pair so the currency and account-set
# rules stay covered.
# ---------------------------------------------------------------------------


class _FakeSnapshotRepo:
    def __init__(self, rows) -> None:
        self._rows = list(rows)

    def list_daily_snapshots_for_risk(self, *, as_of, cost_method, lookback_days):
        return list(self._rows)

    def get_latest_close_with_date(self, *, symbol, as_of):
        return None


def _snapshot_row(account_id, snapshot_date, total_equity, base_currency="CNY"):
    return SimpleNamespace(
        account_id=account_id,
        snapshot_date=snapshot_date,
        total_equity=total_equity,
        base_currency=base_currency,
    )


def _portfolio_from_snapshot(snapshot, rows):
    from src.services import daily_summary_service as module

    repo = _FakeSnapshotRepo(rows)

    class _Service:
        def __init__(self, repo=None):
            self.repo = repo

        def get_portfolio_snapshot(self, *, as_of, read_only):
            assert read_only is True, "the background job must stay read-only"
            return snapshot

    with patch("src.repositories.portfolio_repo.PortfolioRepository", lambda: repo), patch(
        "src.services.portfolio_service.PortfolioService", _Service
    ):
        return module._default_portfolio_provider(SimpleNamespace(), date(2026, 11, 27))


def _snapshot_payload(accounts, **overrides):
    payload = {
        "currency": "CNY",
        "cost_method": "fifo",
        "account_count": len(accounts),
        "total_equity": 0.0,
        "total_cash": 0.0,
        "total_market_value": 0.0,
        "unrealized_pnl": 0.0,
        "accounts": accounts,
    }
    payload.update(overrides)
    return payload


def test_unrealized_pct_uses_base_currency_cost() -> None:
    snapshot = _snapshot_payload(
        [
            {
                "account_id": 1,
                "base_currency": "CNY",
                "positions": [
                    {
                        "symbol": "00700",
                        "market": "hk",
                        "quantity": 100.0,
                        "market_value_base": 79200.0,
                        "unrealized_pnl_base": 7200.0,
                        # Local-currency cost: mixing it with the converted PnL
                        # would report 10.29% instead of 10.00%.
                        "total_cost": 70000.0,
                        "price_available": True,
                        "last_price": 360.0,
                    }
                ],
            }
        ],
        total_equity=100000.0,
        total_market_value=79200.0,
    )
    portfolio = _portfolio_from_snapshot(snapshot, [])
    position = portfolio["positions"][0]

    assert position["weight_pct"] == pytest.approx(79.2)
    assert position["unrealized_pct"] == pytest.approx(10.0)


def test_day_change_ignores_accounts_no_longer_held() -> None:
    snapshot = _snapshot_payload(
        [{"account_id": 1, "base_currency": "CNY", "positions": []}],
        total_equity=110.0,
    )
    rows = [
        _snapshot_row(1, date(2026, 11, 26), 100.0),
        # A closed account still has history; adding it up would fabricate a loss.
        _snapshot_row(2, date(2026, 11, 26), 950.0),
    ]
    portfolio = _portfolio_from_snapshot(snapshot, rows)

    assert portfolio["previous_total_equity"] == pytest.approx(100.0)
    assert portfolio["day_change"] == pytest.approx(10.0)
    assert portfolio["previous_date"] == "2026-11-26"


def test_day_change_is_none_when_an_account_has_no_comparable_history() -> None:
    snapshot = _snapshot_payload(
        [
            {"account_id": 1, "base_currency": "CNY", "positions": []},
            {"account_id": 2, "base_currency": "CNY", "positions": []},
        ],
        total_equity=300.0,
    )
    rows = [_snapshot_row(1, date(2026, 11, 26), 100.0)]
    portfolio = _portfolio_from_snapshot(snapshot, rows)

    # A partial baseline would report a deposit as investment gain.
    assert portfolio["previous_total_equity"] is None
    assert portfolio["day_change"] is None
    assert portfolio["day_change_pct"] is None


def test_equity_history_skips_foreign_currency_snapshots() -> None:
    snapshot = _snapshot_payload(
        [{"account_id": 1, "base_currency": "CNY", "positions": []}],
        total_equity=110.0,
    )
    rows = [
        _snapshot_row(1, date(2026, 11, 24), 90.0, base_currency="USD"),
        _snapshot_row(1, date(2026, 11, 26), 100.0),
    ]
    portfolio = _portfolio_from_snapshot(snapshot, rows)

    assert [day.isoformat() for day, _value in portfolio["equity_history"]] == [
        "2026-11-26",
        "2026-11-27",
    ]


def test_multi_currency_portfolio_omits_drawdown_history() -> None:
    config = _config(Path("."))
    snapshot = _snapshot_payload(
        [
            {"account_id": 1, "base_currency": "CNY", "positions": []},
            {"account_id": 2, "base_currency": "USD", "positions": []},
        ],
        total_equity=200.0,
    )
    rows = [
        _snapshot_row(1, date(2026, 11, 26), 100.0),
        _snapshot_row(2, date(2026, 11, 26), 100.0, base_currency="USD"),
    ]
    portfolio = _portfolio_from_snapshot(snapshot, rows)
    assert portfolio["equity_history"] == []

    risk = build_risk_section(config, portfolio, "zh")
    expected = get_summary_labels("zh")["drawdown_insufficient"].format(
        days=EQUITY_LOOKBACK_DAYS
    )
    assert expected in risk["lines"]


def test_risk_section_states_insufficient_history_on_cold_start(tmp_path: Path) -> None:
    config = _config(tmp_path)
    portfolio = _portfolio_stub(config, date(2026, 11, 27))
    portfolio["equity_history"] = [(date(2026, 11, 27), 200000.0)]

    risk = build_risk_section(config, portfolio, "zh")
    expected = get_summary_labels("zh")["drawdown_insufficient"].format(
        days=EQUITY_LOOKBACK_DAYS
    )
    assert expected in risk["lines"]
    assert risk["drawdown_pct"] == 0.0


# ---------------------------------------------------------------------------
# Preview and rendering guarantees
# ---------------------------------------------------------------------------


def test_dry_run_previews_while_disabled_and_before_send_time(tmp_path: Path) -> None:
    sender = _FakeSender()
    disabled = _service(
        tmp_path, config=_config(tmp_path, daily_summary_enabled=False), sender=sender
    )
    preview = disabled.deliver(dry_run=True)
    assert preview["reason"] == "dry_run"
    assert "每日投资总结" in preview["content"]
    assert preview["content_html"]

    early = _service(tmp_path, sender=sender, now=datetime(2026, 11, 27, 8, 0))
    assert early.deliver(dry_run=True)["reason"] == "dry_run"
    assert sender.calls == []


def test_market_section_renders_the_stored_review_date(tmp_path: Path) -> None:
    service = _service(tmp_path)
    markdown = render_markdown(service.build_report())
    labels = get_summary_labels("zh")

    assert f"{labels['market_trade_date']}: 2026-11-27" in markdown


def test_outlook_generator_budget_survives_reasoning_models(monkeypatch) -> None:
    from src.services import daily_summary_service as module

    captured: dict[str, int] = {}

    class _FakeAnalyzer:
        def __init__(self, config=None):
            self.config = config

        def generate_text(self, prompt, max_tokens=2048, temperature=0.7):
            captured["max_tokens"] = max_tokens
            return "ok"

    monkeypatch.setattr("src.analyzer.GeminiAnalyzer", _FakeAnalyzer)

    assert module._default_outlook_generator("facts", SimpleNamespace()) == "ok"
    # Reasoning tokens are billed against the same budget: 900 always came back
    # empty and 2048 was empty about half the time for the repository's route.
    assert captured["max_tokens"] >= 4096


def test_outlook_retries_once_when_the_answer_is_empty(tmp_path: Path) -> None:
    prompts: list[str] = []

    def flaky(prompt, config):
        prompts.append(prompt)
        return "" if len(prompts) == 1 else "## 展望\n- 持有"

    service = _service(tmp_path, llm=flaky)
    report = service.build_report()

    assert report.outlook_source == "llm"
    assert len(prompts) == 2


def test_outlook_does_not_retry_a_hard_failure(tmp_path: Path) -> None:
    calls: list[int] = []

    def boom(prompt, config):
        calls.append(1)
        raise RuntimeError("bad api key")

    service = _service(tmp_path, llm=boom)
    report = service.build_report()

    assert report.outlook_source == "rules"
    assert len(calls) == 1


def test_outlook_gives_up_after_two_empty_answers(tmp_path: Path) -> None:
    calls: list[int] = []

    def silent(prompt, config):
        calls.append(1)
        return "   "

    service = _service(tmp_path, llm=silent)
    report = service.build_report()

    assert report.outlook_source == "rules"
    assert len(calls) == 2

def test_market_provider_skips_reviews_of_other_regions(monkeypatch) -> None:
    from src.services import daily_summary_service as module

    payloads = [
        # Newest stored review belongs to another market and must not be used.
        {
            "region": "us",
            "date": "2026-11-27",
            "indices": [{"name": "S&P 500", "change_pct": -0.25}],
        },
        {
            "region": "cn",
            "date": "2026-11-26",
            "indices": [{"name": "上证指数", "change_pct": 0.62}],
        },
    ]
    monkeypatch.setattr(
        module, "_load_market_review_payloads", lambda config, as_of: payloads
    )

    market = module._default_market_provider(
        SimpleNamespace(market_review_region="cn"), date(2026, 11, 27)
    )
    assert market["available"] is True
    assert [item["name"] for item in market["indices"]] == ["上证指数"]
    assert market["trade_date"] == "2026-11-26"


def test_market_provider_reports_missing_when_only_other_regions_exist(monkeypatch) -> None:
    from src.services import daily_summary_service as module

    payloads = [{"region": "us", "date": "2026-11-27", "indices": []}]
    monkeypatch.setattr(
        module, "_load_market_review_payloads", lambda config, as_of: payloads
    )

    market = module._default_market_provider(
        SimpleNamespace(market_review_region="cn"), date(2026, 11, 27)
    )
    assert market["available"] is False
    assert market["region"] == "cn"

