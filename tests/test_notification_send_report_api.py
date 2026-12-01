# -*- coding: utf-8 -*-
"""
===================================
通知邮件收件人 / 发送报告接口测试（离线）
===================================

职责：
1. 覆盖 GET /api/v1/notification/receivers 的收件人列表、上次选择与空态
2. 覆盖 POST /api/v1/notification/send-report 的校验、逐地址明细与"记住选择"
3. 覆盖 EmailSender.send_to_email_with_detail 的失败原因透出（不触网）

所有用例都不发真实邮件：SMTP 与历史报告读取都被替换掉。
"""

import json
import smtplib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from api.app import create_app
from api.deps import get_database_manager
from api.v1.endpoints import notification as notification_endpoint
from src.config import Config
from src.notification_sender.email_sender import EmailSender

CONFIGURED = ["2966579796@qq.com", "user2@example.com"]


def _config(receivers=None, *, sender="sender@qq.com", password="auth-code"):
    return SimpleNamespace(
        email_receivers=list(receivers if receivers is not None else CONFIGURED),
        email_sender=sender,
        email_password=password,
        database_path="./data/stock_analysis.db",
    )


@pytest.fixture()
def client(tmp_path: Path):
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    app = create_app(static_dir=static_dir)
    app.dependency_overrides[get_database_manager] = lambda: MagicMock()
    return TestClient(app)


@pytest.fixture()
def selection_store(tmp_path: Path):
    """Point the remembered-selection file at the test tmp dir."""
    path = tmp_path / "email_receiver_selection.json"
    with patch.object(notification_endpoint, "_selection_store_path", return_value=path):
        yield path


def _write_selection(path: Path, receivers):
    path.write_text(
        json.dumps({"receivers": receivers, "remembered_at": "2026-01-01T09:30:00"}),
        encoding="utf-8",
    )


class _FakeHistoryService:
    """Stands in for HistoryService so tests never touch the database."""

    detail = {
        "id": 42,
        "stock_code": "600519",
        "stock_name": "贵州茅台",
    }
    markdown = "# 贵州茅台 分析报告\n\n结论：继续持有。"

    def __init__(self, _db_manager=None):
        pass

    def resolve_and_get_detail(self, record_id):
        return dict(self.detail) if self.detail else None

    def get_markdown_report(self, record_id):
        return self.markdown

    def get_history_list(self, **_kwargs):
        return {"total": 1, "items": [{"id": 42}]}


class _FakeEmailSender:
    """Per-recipient behaviour is driven by ``failures``."""

    failures: dict = {}
    calls: list = []

    def __init__(self, _config):
        pass

    def send_to_email_with_detail(self, content, subject=None, receivers=None, **_kwargs):
        receiver = (receivers or [None])[0]
        type(self).calls.append((receiver, content))
        failure = type(self).failures.get(receiver)
        if failure is not None:
            return False, failure[0], failure[1]
        return True, None, None


@pytest.fixture(autouse=True)
def _reset_fake_sender():
    _FakeEmailSender.failures = {}
    _FakeEmailSender.calls = []
    yield


# ---------------------------------------------------------------------------
# GET /api/v1/notification/receivers
# ---------------------------------------------------------------------------

def test_get_receivers_returns_configured_addresses_and_last_selection(client, selection_store):
    selection_store.parent.mkdir(parents=True, exist_ok=True)
    _write_selection(selection_store, ["2966579796@qq.com"])

    with patch.object(notification_endpoint, "get_config", return_value=_config()):
        response = client.get("/api/v1/notification/receivers")

    assert response.status_code == 200
    payload = response.json()
    assert payload["receivers"] == CONFIGURED
    assert payload["last_selection"] == ["2966579796@qq.com"]
    assert payload["sender"] == "sender@qq.com"
    assert payload["email_configured"] is True
    assert payload["remembered_at"] == "2026-01-01T09:30:00"


def test_get_receivers_reports_empty_state_when_nothing_is_configured(client, selection_store):
    with patch.object(notification_endpoint, "get_config", return_value=_config(receivers=[])):
        response = client.get("/api/v1/notification/receivers")

    assert response.status_code == 200
    payload = response.json()
    assert payload["receivers"] == []
    assert payload["last_selection"] == []
    assert payload["email_configured"] is True


def test_get_receivers_drops_address_removed_from_config(client, selection_store):
    _write_selection(selection_store, ["gone@example.com", "2966579796@qq.com"])

    with patch.object(notification_endpoint, "get_config", return_value=_config()):
        response = client.get("/api/v1/notification/receivers")

    assert response.status_code == 200
    assert response.json()["last_selection"] == ["2966579796@qq.com"]


def test_get_receivers_tolerates_corrupt_selection_store(client, selection_store):
    selection_store.write_text("{not json", encoding="utf-8")

    with patch.object(notification_endpoint, "get_config", return_value=_config()):
        response = client.get("/api/v1/notification/receivers")

    assert response.status_code == 200
    assert response.json()["last_selection"] == []


# ---------------------------------------------------------------------------
# POST /api/v1/notification/send-report
# ---------------------------------------------------------------------------

def test_send_report_rejects_unconfigured_receiver(client, selection_store):
    with patch.object(notification_endpoint, "get_config", return_value=_config()):
        response = client.post(
            "/api/v1/notification/send-report",
            json={"record_id": 42, "receivers": ["nobody@evil.example"], "remember": False},
        )

    assert response.status_code == 400
    body = response.json()
    assert body["error"] == "invalid_receivers"
    assert body["detail"] == [{"receiver": "nobody@evil.example", "reason": "not_configured"}]
    assert _FakeEmailSender.calls == []


def test_send_report_rejects_malformed_receiver(client, selection_store):
    with patch.object(notification_endpoint, "get_config", return_value=_config()):
        response = client.post(
            "/api/v1/notification/send-report",
            json={"record_id": 42, "receivers": ["not-an-email"], "remember": False},
        )

    assert response.status_code == 400
    assert response.json()["detail"] == [{"receiver": "not-an-email", "reason": "invalid_format"}]


def test_send_report_requires_at_least_one_receiver(client, selection_store):
    with patch.object(notification_endpoint, "get_config", return_value=_config()):
        response = client.post(
            "/api/v1/notification/send-report",
            json={"record_id": 42, "receivers": [], "remember": True},
        )

    assert response.status_code == 422


def test_send_report_requires_target(client, selection_store):
    with patch.object(notification_endpoint, "get_config", return_value=_config()):
        response = client.post(
            "/api/v1/notification/send-report",
            json={"receivers": ["2966579796@qq.com"], "remember": False},
        )

    assert response.status_code == 400
    assert response.json()["error"] == "missing_target"


def test_send_report_reports_no_receivers_when_none_configured(client, selection_store):
    with patch.object(notification_endpoint, "get_config", return_value=_config(receivers=[])):
        response = client.post(
            "/api/v1/notification/send-report",
            json={"record_id": 42, "receivers": ["2966579796@qq.com"], "remember": False},
        )

    assert response.status_code == 400
    assert response.json()["error"] == "no_receivers"


def test_send_report_requires_sender_credentials(client, selection_store):
    with patch.object(notification_endpoint, "get_config", return_value=_config(password=None)):
        response = client.post(
            "/api/v1/notification/send-report",
            json={"record_id": 42, "receivers": ["2966579796@qq.com"], "remember": False},
        )

    assert response.status_code == 400
    assert response.json()["error"] == "email_not_configured"


def test_send_report_returns_per_receiver_results_and_remembers_choice(client, selection_store):
    _FakeEmailSender.failures = {"user2@example.com": ("authentication_failed", None)}

    with patch.object(notification_endpoint, "get_config", return_value=_config()), \
            patch.object(notification_endpoint, "HistoryService", _FakeHistoryService), \
            patch.object(notification_endpoint, "EmailSender", _FakeEmailSender):
        response = client.post(
            "/api/v1/notification/send-report",
            json={"record_id": 42, "receivers": CONFIGURED, "remember": True},
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is False
    assert payload["sent"] == 1
    assert payload["failed"] == 1
    assert payload["record_id"] == 42
    assert payload["stock_code"] == "600519"
    assert payload["report_title"] == "贵州茅台(600519)"
    assert payload["results"] == [
        {"receiver": "2966579796@qq.com", "success": True, "error_code": None, "error": None},
        {"receiver": "user2@example.com", "success": False, "error_code": "authentication_failed", "error": None},
    ]
    assert payload["remembered"] == CONFIGURED

    # Each configured address is delivered one by one with the same report body.
    assert [call[0] for call in _FakeEmailSender.calls] == CONFIGURED
    assert all(_FakeHistoryService.markdown in call[1] for call in _FakeEmailSender.calls)

    stored = json.loads(selection_store.read_text(encoding="utf-8"))
    assert stored["receivers"] == CONFIGURED
    assert stored["remembered_at"]


def test_send_report_single_receiver_via_stock_code(client, selection_store):
    with patch.object(notification_endpoint, "get_config", return_value=_config()), \
            patch.object(notification_endpoint, "HistoryService", _FakeHistoryService), \
            patch.object(notification_endpoint, "EmailSender", _FakeEmailSender):
        response = client.post(
            "/api/v1/notification/send-report",
            json={"stock_code": "600519", "receivers": ["2966579796@qq.com"], "remember": True},
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["sent"] == 1
    assert payload["failed"] == 0
    assert payload["results"][0]["receiver"] == "2966579796@qq.com"


def test_send_report_does_not_remember_when_flag_is_false(client, selection_store):
    with patch.object(notification_endpoint, "get_config", return_value=_config()), \
            patch.object(notification_endpoint, "HistoryService", _FakeHistoryService), \
            patch.object(notification_endpoint, "EmailSender", _FakeEmailSender):
        response = client.post(
            "/api/v1/notification/send-report",
            json={"record_id": 42, "receivers": ["2966579796@qq.com"], "remember": False},
        )

    assert response.status_code == 200
    assert not selection_store.exists()


def test_send_report_unknown_record_returns_404(client, selection_store):
    class _MissingHistoryService(_FakeHistoryService):
        detail = None

    with patch.object(notification_endpoint, "get_config", return_value=_config()), \
            patch.object(notification_endpoint, "HistoryService", _MissingHistoryService), \
            patch.object(notification_endpoint, "EmailSender", _FakeEmailSender):
        response = client.post(
            "/api/v1/notification/send-report",
            json={"record_id": 999999, "receivers": ["2966579796@qq.com"], "remember": False},
        )

    assert response.status_code == 404
    assert response.json()["error"] == "report_not_found"
    assert _FakeEmailSender.calls == []


# ---------------------------------------------------------------------------
# EmailSender.send_to_email_with_detail
# ---------------------------------------------------------------------------

def _email_sender(**overrides):
    config = Config(
        stock_list=[],
        email_sender=overrides.pop("email_sender", "sender@qq.com"),
        email_password=overrides.pop("email_password", "auth-code"),
        email_receivers=overrides.pop("email_receivers", ["2966579796@qq.com"]),
        **overrides,
    )
    return EmailSender(config)


def test_send_to_email_with_detail_reports_missing_credentials():
    sender = _email_sender(email_password=None)

    ok, error_code, error_detail = sender.send_to_email_with_detail("body", receivers=["2966579796@qq.com"])

    assert ok is False
    assert error_code == "email_not_configured"
    assert error_detail is None


def test_send_to_email_with_detail_reports_authentication_failure():
    sender = _email_sender()

    with patch.object(
        sender,
        "_open_smtp",
        side_effect=smtplib.SMTPAuthenticationError(535, b"bad auth code"),
    ):
        ok, error_code, error_detail = sender.send_to_email_with_detail("body", receivers=["2966579796@qq.com"])

    assert ok is False
    assert error_code == "authentication_failed"
    assert error_detail is None


def test_send_to_email_with_detail_reports_connection_failure_with_detail():
    sender = _email_sender()

    with patch.object(
        sender,
        "_open_smtp",
        side_effect=smtplib.SMTPConnectError(421, b"smtp unavailable"),
    ):
        ok, error_code, error_detail = sender.send_to_email_with_detail("body", receivers=["2966579796@qq.com"])

    assert ok is False
    assert error_code == "smtp_connect_failed"
    assert "smtp unavailable" in (error_detail or "")


def test_send_to_email_still_returns_bool():
    sender = _email_sender()

    with patch.object(sender, "_open_smtp", side_effect=RuntimeError("boom")):
        assert sender.send_to_email("body", receivers=["2966579796@qq.com"]) is False
