# -*- coding: utf-8 -*-
"""Offline tests for the image edition of the daily summary email.

No SMTP, no LLM, no live database, and no CJK font requirement: the drawing
assertions are skipped on machines without a Chinese font, while the fallback
tests use monkeypatch so they run everywhere (including Docker / CI).
"""

from __future__ import annotations

import logging
import struct
from datetime import date, datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from src.config import Config
from src.core.config_registry import get_field_definition
from src.notification_sender.email_sender import EmailSender
from src.services import daily_summary_render as image_render
from src.services import daily_summary_service
from src.services.daily_summary_service import (
    DailySummaryReport,
    DailySummaryService,
    DailySummarySettings,
    _account_breakdown,
    build_image_email_bodies,
    build_image_email_message,
    build_image_view,
    render_markdown,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 27, 22, 30)
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

needs_cjk_font = pytest.mark.skipif(
    not image_render.font_available(),
    reason="no CJK font on this machine (the email degrades to Markdown here)",
)


# ---------------------------------------------------------------------------
# Fixtures (mirror the production shapes, including account_breakdown)
# ---------------------------------------------------------------------------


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
        daily_summary_image_enabled=True,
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


def _positions(count: int = 3) -> list:
    rows = [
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
            "symbol": "00700",
            "market": "hk",
            "quantity": 20.0,
            "market_value": 60000.0,
            "unrealized_pnl": -6000.0,
            "cost": 66000.0,
            "price_available": True,
            "last_price": 3000.0,
            "weight_pct": 30.0,
            "unrealized_pct": -9.09,
            "day_change_pct": 0.8,
        },
        {
            "symbol": "AAPL",
            "market": "us",
            "quantity": 5.0,
            "market_value": 30000.0,
            "unrealized_pnl": 0.0,
            "cost": 30000.0,
            "price_available": False,
            "last_price": None,
            "weight_pct": 15.0,
            "unrealized_pct": 0.0,
            "day_change_pct": None,
        },
    ]
    while len(rows) < count:
        index = len(rows)
        rows.append(
            {
                "symbol": f"3007{index:02d}",
                "market": "cn",
                "quantity": 1.0,
                "market_value": 1000.0,
                "unrealized_pnl": 0.0,
                "cost": 1000.0,
                "price_available": True,
                "last_price": 1000.0,
                "weight_pct": 0.5,
                "unrealized_pct": 0.0,
                "day_change_pct": 0.0,
            }
        )
    return rows


def _portfolio_stub(_config, as_of, *, positions: int = 3):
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
        "account_breakdown": [
            {
                "account_id": 1,
                "name": "主账户",
                "currency": "CNY",
                "total_equity": 150000.0,
                "weight_pct": 75.0,
                "day_change": 1500.0,
                "day_change_pct": 1.01,
            },
            {
                "account_id": 2,
                "name": "港股账户",
                "currency": "CNY",
                "total_equity": 50000.0,
                "weight_pct": 25.0,
                "day_change": 500.0,
                "day_change_pct": 1.01,
            },
        ],
        "positions": _positions(positions),
    }


class _RecordingSender:
    """Fake EmailSender exposing both delivery entry points."""

    def __init__(self, *, ok: bool = True) -> None:
        self.ok = ok
        self.markdown_calls: list = []
        self.prepared_calls: list = []

    def send_to_email(self, content, subject=None, receivers=None):
        self.markdown_calls.append(
            {"content": content, "subject": subject, "receivers": receivers}
        )
        return self.ok

    def send_prepared_message(self, message, *, timeout_seconds=None):
        self.prepared_calls.append({"message": message, "timeout_seconds": timeout_seconds})
        return self.ok


def _service(
    tmp_path: Path,
    *,
    config=None,
    sender=None,
    positions: int = 3,
    llm=None,
) -> DailySummaryService:
    portfolio_provider = lambda cfg, as_of: _portfolio_stub(cfg, as_of, positions=positions)
    return DailySummaryService(
        config or _config(tmp_path),
        now_fn=lambda: NOW,
        sender=sender or _RecordingSender(),
        market_provider=_market_stub,
        portfolio_provider=portfolio_provider,
        outlook_generator=llm or (lambda prompt, cfg: "- 继续观察\n- 控制仓位"),
    )


def _report(tmp_path: Path, *, positions: int = 3, language: str = "zh") -> DailySummaryReport:
    service = _service(tmp_path, positions=positions, config=_config(tmp_path, report_language=language))
    return service.build_report()


def _png_size(data: bytes) -> tuple:
    assert data[:8] == PNG_MAGIC, "not a PNG payload"
    width, height = struct.unpack(">II", data[16:24])
    return width, height


def _fake_images(*cids: str):
    return [
        SimpleNamespace(cid=cid, png=PNG_MAGIC + b"\x00" * 64, alt=cid)
        for cid in cids
    ]


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


@needs_cjk_font
def test_render_sections_return_png_with_expected_geometry(tmp_path: Path) -> None:
    report = _report(tmp_path)
    view = build_image_view(report)

    images = image_render.render_report_images(view)

    assert images, "expected the renderer to produce inline images"
    assert [item.cid for item in images] == ["cards", "accounts", "holdings", "allocation"]
    for image in images:
        width, height = _png_size(image.png)
        # Logical width is 720-900 px, rendered at SCALE=2 (see module docstring).
        assert 1400 <= width <= 2000, (image.cid, width)
        assert height >= 200, (image.cid, height)
    assert sum(len(item.png) for item in images) < image_render.MAX_TOTAL_BYTES


@needs_cjk_font
def test_table_keeps_layout_width_with_long_cells() -> None:
    # A long account name must not widen the mail; it is ellipsized instead.
    png = image_render.table_png(
        "Accounts",
        ["Account", "Currency", "Equity", "Weight", "vs Baseline"],
        [
            ["A very long brokerage account name here", "USD", "1,234,567.89", "45.00%", "+123,456.00"],
            ["招商证券普通账户（人民币）", "CNY", "9,999,999.99", "88.00%", "-1,234.56"],
        ],
        align="llrrr",
    )
    width, height = _png_size(png)
    assert width == image_render.LOGICAL_WIDTH * image_render.SCALE
    assert height > 100


def test_render_returns_none_when_no_cjk_font(monkeypatch) -> None:
    monkeypatch.setattr(image_render, "_discover_fonts", lambda: [])
    image_render.reset_font_cache()
    try:
        assert image_render.render_report_images({"sections": []}) is None
        view = image_render.render_report_images(
            {"sections": [{"cid": "cards", "kind": "cards", "items": [("a", "1", None)]}]}
        )
        assert view is None
    finally:
        image_render.reset_font_cache()


def test_render_returns_none_when_pillow_is_missing(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(image_render, "Image", None)
    assert image_render.render_report_images(build_image_view(_report(tmp_path))) is None


def test_render_swallows_a_drawing_error(monkeypatch, tmp_path: Path) -> None:
    def boom(*_args, **_kwargs):
        raise RuntimeError("drawing exploded")

    monkeypatch.setattr(image_render, "cards_png", boom)
    view = build_image_view(_report(tmp_path))
    assert image_render.render_report_images(view) is None


# ---------------------------------------------------------------------------
# View: same numbers as the Markdown body
# ---------------------------------------------------------------------------


def test_image_view_matches_the_markdown_numbers(tmp_path: Path) -> None:
    report = _report(tmp_path)
    view = build_image_view(report)
    sections = {section["cid"]: section for section in view["sections"]}

    assert list(sections) == ["cards", "accounts", "holdings", "allocation"]

    cards = {label: value for label, value, _sub in sections["cards"]["items"]}
    assert cards["总资产"] == "200,000.00 CNY"
    assert cards["今日盈亏"] == "+2,000.00 CNY"
    assert cards["累计浮动盈亏"] == "+12,000.00 CNY"
    assert cards["持仓市值"] == "180,000.00 CNY"
    assert cards["可用现金"] == "20,000.00 CNY"

    accounts = sections["accounts"]["rows"]
    assert accounts[0] == ["主账户", "CNY", "150,000.00", "75.00%", "+1,500.00"]

    holdings = sections["holdings"]
    assert holdings["header"] == ["标的", "权重", "今日涨跌", "浮动盈亏"]
    assert holdings["rows"][0] == ["600519", "45.00%", "-1.20%", "+9,000.00 (+11.11%)"]
    assert holdings["rows"][2] == ["AAPL", "15.00%", "—", "+0.00 (+0.00%)"]
    assert holdings["footnote"] is None

    allocation = {label: value for label, value in sections["allocation"]["items"]}
    assert allocation["A股"] == 45.0
    assert allocation["港股"] == 30.0
    assert allocation["美股"] == 15.0
    assert allocation["可用现金"] == 10.0


def test_holdings_are_capped_and_footnoted(tmp_path: Path) -> None:
    report = _report(tmp_path, positions=12)
    holdings = next(
        section for section in build_image_view(report)["sections"] if section["cid"] == "holdings"
    )
    assert len(holdings["rows"]) == daily_summary_service.MAX_TABLE_POSITIONS
    assert holdings["footnote"] == "仅列出权重最高的 8 个持仓。"


def test_image_view_skips_accounts_without_breakdown(tmp_path: Path) -> None:
    report = _report(tmp_path)
    report.portfolio = dict(report.portfolio)
    report.portfolio.pop("account_breakdown", None)
    cids = [section["cid"] for section in build_image_view(report)["sections"]]
    assert cids == ["cards", "holdings", "allocation"]


def test_image_view_english_labels(tmp_path: Path) -> None:
    report = _report(tmp_path, language="en")
    sections = {section["cid"]: section for section in build_image_view(report)["sections"]}
    assert sections["cards"]["title"] == "Portfolio Overview"
    assert sections["accounts"]["header"] == ["Account", "Currency", "Equity", "Weight", "vs Baseline"]
    assert sections["allocation"]["title"] == "Asset Allocation"


def test_zero_values_are_not_coloured_as_moves() -> None:
    # A flat day must not be painted red: only strictly non-zero signed values move.
    assert image_render._sign_color("+0.00 (+0.00%)") == image_render.TEXT
    assert image_render._sign_color("+0.00%") == image_render.TEXT
    assert image_render._sign_color("-0.00") == image_render.TEXT
    assert image_render._sign_color("+0.01%") == image_render.UP
    assert image_render._sign_color("-1.20%") == image_render.DOWN
    assert image_render._sign_color("200,000.00 CNY") == image_render.TEXT
    assert image_render._sign_color("—") == image_render.TEXT


def test_account_breakdown_omits_weights_for_mixed_currencies() -> None:
    accounts = [
        {"account_id": 1, "account_name": "A", "base_currency": "CNY", "total_equity": 100.0},
        {"account_id": 2, "account_name": "B", "base_currency": "USD", "total_equity": 50.0},
    ]
    rows = _account_breakdown(accounts, {1: 90.0}, 150.0, single_currency=False)
    assert rows[0]["weight_pct"] is None
    assert rows[0]["day_change"] == 10.0
    assert rows[1]["day_change"] is None

    single = _account_breakdown(accounts, {}, 150.0, single_currency=True)
    assert single[0]["weight_pct"] == pytest.approx(100.0 / 150.0 * 100.0)


# ---------------------------------------------------------------------------
# MIME structure
# ---------------------------------------------------------------------------


def test_message_is_related_with_alternative_and_content_ids(tmp_path: Path) -> None:
    report = _report(tmp_path)
    view = build_image_view(report)
    images = _fake_images("cards", "accounts", "holdings", "allocation")
    plain, html = build_image_email_bodies(
        report, view, render_markdown(report), [image.cid for image in images]
    )

    message = build_image_email_message(
        subject="每日投资总结 2026-11-27",
        receivers=["receiver@example.com"],
        plain_text=plain,
        html=html,
        images=images,
    )

    assert message.get_content_type() == "multipart/related"
    parts = message.get_payload()
    assert len(parts) == 1 + len(images)

    alternative = parts[0]
    assert alternative.get_content_type() == "multipart/alternative"
    subtypes = [part.get_content_type() for part in alternative.get_payload()]
    assert subtypes == ["text/plain", "text/html"]

    for part, cid in zip(parts[1:], ("cards", "accounts", "holdings", "allocation")):
        assert part.get_content_type() == "image/png"
        assert part.get("Content-ID") == f"<{cid}>"
        assert part.get("Content-Disposition", "").startswith("inline")

    # The image HTML references the PNGs by cid and carries no Markdown table.
    assert 'src="cid:cards"' in html
    assert 'src="cid:holdings"' in html
    assert "<table" not in html
    assert "<tr" not in html
    assert "600519" in plain, "the plain-text alternative keeps every number"

    wire = message.as_bytes()
    assert b"multipart/related" in wire
    assert b"Content-ID: <cards>" in wire
    assert b"Content-ID: <holdings>" in wire


def test_image_bodies_only_reference_rendered_images(tmp_path: Path) -> None:
    report = _report(tmp_path)
    view = build_image_view(report)
    plain, html = build_image_email_bodies(
        report, view, render_markdown(report), ["cards", "holdings"]
    )
    assert 'src="cid:cards"' in html
    assert 'src="cid:holdings"' in html
    assert 'src="cid:accounts"' not in html
    assert 'src="cid:allocation"' not in html
    assert "账户与持仓表现" in html
    assert "600519" in plain


# ---------------------------------------------------------------------------
# EmailSender.send_prepared_message
# ---------------------------------------------------------------------------


def _sender_config(**overrides) -> Config:
    return Config(stock_list=[], **overrides)


@mock.patch("smtplib.SMTP_SSL")
def test_send_prepared_message_uses_the_direct_smtp_outlet(mock_smtp_ssl) -> None:
    sender = EmailSender(
        _sender_config(
            email_sender="sender@example.com",
            email_password="secret",
            email_receivers=["receiver@example.com"],
        )
    )
    message = MIMEMultipart("related")
    message.attach(MIMEText("body", "plain", "utf-8"))

    result = sender.send_prepared_message(message, timeout_seconds=12)

    assert result is True
    server = mock_smtp_ssl.return_value
    server.login.assert_called_once_with("sender@example.com", "secret")
    server.send_message.assert_called_once()
    sent_message = server.send_message.call_args[0][0]
    assert sent_message.get_content_type() == "multipart/related"
    assert "receiver@example.com" in sent_message["To"]
    assert "sender@example.com" in sent_message["From"]


def test_send_prepared_message_returns_false_without_credentials() -> None:
    sender = EmailSender(_sender_config())
    message = MIMEMultipart("related")
    assert sender.send_prepared_message(message) is False


# ---------------------------------------------------------------------------
# Switch and delivery paths
# ---------------------------------------------------------------------------


def test_settings_default_to_images_and_can_turn_them_off() -> None:
    assert DailySummarySettings.from_config(SimpleNamespace()).image_enabled is True
    assert (
        DailySummarySettings.from_config(SimpleNamespace(daily_summary_image_enabled=False)).image_enabled
        is False
    )


def test_switch_off_keeps_the_markdown_path(tmp_path: Path) -> None:
    sender = _RecordingSender()
    service = _service(
        tmp_path,
        sender=sender,
        config=_config(tmp_path, daily_summary_image_enabled=False),
    )

    result = service.deliver(trigger="scheduler")

    assert result["sent"] is True
    assert len(sender.markdown_calls) == 1
    assert sender.prepared_calls == []
    assert "## 账户与持仓表现" in sender.markdown_calls[0]["content"]


@needs_cjk_font
def test_delivery_uses_the_prepared_message_when_images_render(tmp_path: Path) -> None:
    sender = _RecordingSender()
    service = _service(tmp_path, sender=sender)

    result = service.deliver(trigger="scheduler")

    assert result["sent"] is True
    assert sender.markdown_calls == []
    assert len(sender.prepared_calls) == 1
    message = sender.prepared_calls[0]["message"]
    assert message.get_content_type() == "multipart/related"
    image_parts = [part for part in message.get_payload() if part.get_content_type() == "image/png"]
    assert len(image_parts) == 4
    assert sum(len(part.get_payload(decode=True)) for part in image_parts) < image_render.MAX_TOTAL_BYTES


def test_delivery_falls_back_when_no_cjk_font(tmp_path: Path, monkeypatch, caplog) -> None:
    monkeypatch.setattr(image_render, "_discover_fonts", lambda: [])
    image_render.reset_font_cache()
    sender = _RecordingSender()
    service = _service(tmp_path, sender=sender)

    try:
        with caplog.at_level(logging.WARNING, logger="src.services.daily_summary_service"):
            result = service.deliver(trigger="scheduler")
    finally:
        image_render.reset_font_cache()

    assert result["sent"] is True
    assert len(sender.markdown_calls) == 1
    assert sender.prepared_calls == []
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "falling back to the Markdown email" in warnings[0].getMessage()


def test_delivery_falls_back_when_rendering_raises(tmp_path: Path, monkeypatch, caplog) -> None:
    def boom(_view, **_kwargs):
        raise RuntimeError("renderer exploded")

    monkeypatch.setattr(image_render, "render_report_images", boom)
    sender = _RecordingSender()
    service = _service(tmp_path, sender=sender)

    with caplog.at_level(logging.WARNING, logger="src.services.daily_summary_service"):
        result = service.deliver(trigger="scheduler")

    assert result["sent"] is True
    assert len(sender.markdown_calls) == 1
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "renderer exploded" in warnings[0].getMessage()


def test_delivery_falls_back_when_mime_build_fails(tmp_path: Path, monkeypatch, caplog) -> None:
    monkeypatch.setattr(
        image_render,
        "render_report_images",
        lambda _view, **_kwargs: _fake_images("cards"),
    )

    def boom(**_kwargs):
        raise RuntimeError("mime exploded")

    monkeypatch.setattr(daily_summary_service, "build_image_email_message", boom)
    sender = _RecordingSender()
    service = _service(tmp_path, sender=sender)

    with caplog.at_level(logging.WARNING, logger="src.services.daily_summary_service"):
        result = service.deliver(trigger="scheduler")

    assert result["sent"] is True
    assert len(sender.markdown_calls) == 1
    assert sender.prepared_calls == []
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "mime exploded" in warnings[0].getMessage()


def test_delivery_keeps_markdown_for_senders_without_prepared_api(tmp_path: Path) -> None:
    class _LegacySender:
        def __init__(self) -> None:
            self.calls: list = []

        def send_to_email(self, content, subject=None, receivers=None):
            self.calls.append(content)
            return True

    sender = _LegacySender()
    service = _service(tmp_path, sender=sender)

    assert service.deliver(trigger="scheduler")["sent"] is True
    assert len(sender.calls) == 1


# ---------------------------------------------------------------------------
# Config contract
# ---------------------------------------------------------------------------


def test_registry_env_example_and_docs_declare_the_image_switch() -> None:
    field = get_field_definition("DAILY_SUMMARY_IMAGE_ENABLED")
    assert field["category"] == "notification"
    assert field["data_type"] == "boolean"
    assert field["ui_control"] == "switch"
    assert field["default_value"] == "true"
    assert field["help_key"] and field["examples"] and field["docs"]

    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "DAILY_SUMMARY_IMAGE_ENABLED=" in env_example

    docs = (REPO_ROOT / "docs" / "notifications.md").read_text(encoding="utf-8")
    assert "DAILY_SUMMARY_IMAGE_ENABLED" in docs
    assert "降级" in docs

    full_guide_en = (REPO_ROOT / "docs" / "full-guide_EN.md").read_text(encoding="utf-8")
    assert "DAILY_SUMMARY_IMAGE_ENABLED" in full_guide_en
