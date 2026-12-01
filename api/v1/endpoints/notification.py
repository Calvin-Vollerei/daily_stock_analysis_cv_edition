# -*- coding: utf-8 -*-
"""
===================================
通知（邮件）接口
===================================

职责：
1. GET  /api/v1/notification/receivers   列出 EMAIL_RECEIVERS 中已配置的收件人 + 上次选择
2. POST /api/v1/notification/send-report 把某一份历史报告发送到用户勾选的邮箱

设计说明：
- 发送复用 src/notification_sender/email_sender.py 的既有 SMTP 出口，不另写一套 SMTP；
  为了让确认页能给出"哪个地址失败、为什么"的明细，逐个收件人各发一封，
  使用 `EmailSender.send_to_email_with_detail` 拿到 error_code。
- "记住上次选择" 持久化在数据库同目录的 JSON 文件里（默认 ./data/），不写 .env；
  前端另有 localStorage 兜底。
"""

import json
import logging
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Body, Depends, HTTPException

from api.deps import get_database_manager
from api.v1.schemas.common import ErrorResponse
from api.v1.schemas.notification import (
    NotificationReceiversResponse,
    ReceiverDeliveryResult,
    SendReportRequest,
    SendReportResponse,
)
from src.config import get_config
from src.notification_sender.email_sender import EmailSender
from src.services.history_service import HistoryService, MarkdownReportGenerationError
from src.storage import DatabaseManager

logger = logging.getLogger(__name__)

router = APIRouter()

# 宽松格式校验：出现 "@" 与域名点即可，真正的可达性由 SMTP 投递结果决定。
_EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_SELECTION_FILENAME = "email_receiver_selection.json"


def _selection_store_path() -> Path:
    """Last-selection store: next to the SQLite database, never inside .env."""
    database_path = str(getattr(get_config(), "database_path", "./data/stock_analysis.db") or "")
    parent = Path(database_path).expanduser().parent if database_path else Path("./data")
    return parent / _SELECTION_FILENAME


def _configured_receivers(config: Any) -> List[str]:
    """Configured EMAIL_RECEIVERS, de-duplicated case-insensitively, config order kept."""
    values = getattr(config, "email_receivers", None) or []
    seen: set = set()
    receivers: List[str] = []
    for raw in values:
        address = str(raw or "").strip()
        if not address:
            continue
        key = address.lower()
        if key in seen:
            continue
        seen.add(key)
        receivers.append(address)
    return receivers


def _load_last_selection() -> Tuple[List[str], Optional[str]]:
    """Read the remembered selection; missing/corrupt store is not an error."""
    path = _selection_store_path()
    if not path.exists():
        return [], None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError) as error:
        logger.warning("Ignoring unreadable receiver selection store %s: %s", path, error)
        return [], None

    if not isinstance(payload, dict):
        logger.warning("Ignoring malformed receiver selection store %s", path)
        return [], None

    raw_receivers = payload.get("receivers")
    if not isinstance(raw_receivers, list):
        return [], None
    receivers = [str(item).strip() for item in raw_receivers if str(item or "").strip()]
    remembered_at = payload.get("remembered_at")
    return receivers, str(remembered_at) if remembered_at else None


def _save_last_selection(receivers: List[str]) -> None:
    """Persist the selection atomically; a failure must never break the send result."""
    path = _selection_store_path()
    payload = {
        "receivers": receivers,
        "remembered_at": datetime.now().isoformat(timespec="seconds"),
    }
    tmp_path: Optional[str] = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{_SELECTION_FILENAME}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            json.dump(payload, handle, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
        logger.info("Remembered email receiver selection with %d address(es)", len(receivers))
    except OSError as error:
        logger.warning("Failed to remember email receiver selection in %s: %s", path, error)
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _is_email_configured(config: Any) -> bool:
    return bool(getattr(config, "email_sender", None) and getattr(config, "email_password", None))


def _bad_request(error: str, message: str, detail: Any = None) -> HTTPException:
    payload: Dict[str, Any] = {"error": error, "message": message}
    if detail is not None:
        payload["detail"] = detail
    return HTTPException(status_code=400, detail=payload)


def _validate_receivers(
    requested: List[str],
    allowed: List[str],
) -> Tuple[List[str], List[Dict[str, str]]]:
    """Split requested addresses into resolved allow-listed ones and rejections."""
    allowed_by_key = {address.lower(): address for address in allowed}
    resolved: List[str] = []
    rejected: List[Dict[str, str]] = []
    seen: set = set()

    for raw in requested:
        address = str(raw or "").strip()
        if not address:
            continue
        key = address.lower()
        if key in seen:
            continue
        seen.add(key)
        if not _EMAIL_PATTERN.match(address):
            rejected.append({"receiver": address, "reason": "invalid_format"})
            continue
        configured = allowed_by_key.get(key)
        if configured is None:
            rejected.append({"receiver": address, "reason": "not_configured"})
            continue
        resolved.append(configured)

    return resolved, rejected


def _resolve_report(
    request: SendReportRequest,
    db_manager: DatabaseManager,
) -> Tuple[int, Dict[str, Any], str]:
    """Resolve record_id / stock_code into a history record plus its Markdown report."""
    service = HistoryService(db_manager)
    record_id: Optional[str] = None

    if request.record_id is not None and str(request.record_id).strip():
        record_id = str(request.record_id).strip()
    elif request.stock_code and str(request.stock_code).strip():
        stock_code = str(request.stock_code).strip()
        try:
            listing = service.get_history_list(stock_code=stock_code, page=1, limit=1)
        except Exception as error:  # noqa: BLE001 - mapped to a 500 below
            logger.error("Failed to look up latest report for %s: %s", stock_code, error)
            raise _internal_error("Failed to look up the report", error) from error
        items = (listing or {}).get("items") or []
        if not items:
            raise HTTPException(
                status_code=404,
                detail={
                    "error": "report_not_found",
                    "message": f"No analysis record found for stock code {stock_code}",
                },
            )
        record_id = str(items[0].get("id"))
    else:
        raise _bad_request(
            "missing_target",
            "Provide record_id or stock_code",
        )

    detail = service.resolve_and_get_detail(record_id)
    if not detail:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "report_not_found",
                "message": f"No analysis record found for {record_id}",
            },
        )

    try:
        markdown = service.get_markdown_report(record_id)
    except MarkdownReportGenerationError as error:
        logger.error("Email report generation failed for %s: %s", record_id, error.message)
        raise HTTPException(
            status_code=500,
            detail={"error": "generation_failed", "message": error.message},
        ) from error

    if not markdown or not str(markdown).strip():
        raise HTTPException(
            status_code=404,
            detail={
                "error": "report_not_found",
                "message": f"No report content found for {record_id}",
            },
        )

    raw_id = detail.get("id")
    try:
        resolved_id = int(raw_id)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=404,
            detail={"error": "report_not_found", "message": f"No analysis record found for {record_id}"},
        )
    return resolved_id, detail, str(markdown)


def _internal_error(message: str, error: Exception) -> HTTPException:
    logger.error("%s: %s", message, error, exc_info=True)
    return HTTPException(
        status_code=500,
        detail={"error": "internal_error", "message": message},
    )


def _report_title(detail: Dict[str, Any]) -> Optional[str]:
    stock_name = str(detail.get("stock_name") or "").strip()
    stock_code = str(detail.get("stock_code") or "").strip()
    if stock_name and stock_code:
        return f"{stock_name}({stock_code})"
    return stock_name or stock_code or None


@router.get(
    "/receivers",
    response_model=NotificationReceiversResponse,
    responses={
        200: {"description": "已配置收件人与上次选择"},
        500: {"description": "服务器错误", "model": ErrorResponse},
    },
    summary="获取邮件收件人",
    description="返回 EMAIL_RECEIVERS 中已配置的收件人列表、上次确认页记住的选择，以及邮件渠道是否可用。",
)
def get_notification_receivers() -> NotificationReceiversResponse:
    try:
        config = get_config()
        receivers = _configured_receivers(config)
        stored_selection, remembered_at = _load_last_selection()

        # A removed address must never resurface as a default selection.
        allowed_by_key = {address.lower(): address for address in receivers}
        last_selection = [
            allowed_by_key[address.lower()]
            for address in stored_selection
            if address.lower() in allowed_by_key
        ]

        sender = getattr(config, "email_sender", None)
        return NotificationReceiversResponse(
            receivers=receivers,
            last_selection=last_selection,
            sender=str(sender) if sender else None,
            email_configured=_is_email_configured(config),
            remembered_at=remembered_at if last_selection else None,
        )
    except Exception as error:  # noqa: BLE001 - mapped to a 500 response
        raise _internal_error("Failed to load email receivers", error) from error


@router.post(
    "/send-report",
    response_model=SendReportResponse,
    responses={
        200: {"description": "发送结果（可能部分成功）"},
        400: {"description": "收件人 / 目标校验失败", "model": ErrorResponse},
        404: {"description": "报告不存在", "model": ErrorResponse},
        500: {"description": "报告生成或服务器错误", "model": ErrorResponse},
    },
    summary="把指定报告发送到所选邮箱",
    description=(
        "按 record_id（或 stock_code 对应的最近一条记录）取报告 Markdown，"
        "逐个收件人通过既有 SMTP 出口发送，并返回每个地址的成功/失败明细。"
    ),
)
def send_report(
    request: SendReportRequest = Body(...),
    db_manager: DatabaseManager = Depends(get_database_manager),
) -> SendReportResponse:
    config = get_config()
    allowed = _configured_receivers(config)

    if not allowed:
        raise _bad_request(
            "no_receivers",
            "No email receiver is configured; set EMAIL_RECEIVERS first",
        )

    requested = [str(item or "").strip() for item in request.receivers if str(item or "").strip()]
    if not requested:
        raise _bad_request("no_receivers_selected", "Select at least one receiver")

    resolved, rejected = _validate_receivers(requested, allowed)
    if rejected:
        raise _bad_request(
            "invalid_receivers",
            "Some receivers are invalid or not configured in EMAIL_RECEIVERS",
            rejected,
        )

    if not _is_email_configured(config):
        raise _bad_request(
            "email_not_configured",
            "Email channel is not configured; set EMAIL_SENDER and EMAIL_PASSWORD first",
        )

    has_record_id = request.record_id is not None and bool(str(request.record_id).strip())
    has_stock_code = bool(str(request.stock_code or "").strip())
    if not has_record_id and not has_stock_code:
        raise _bad_request("missing_target", "Provide record_id or stock_code")

    record_id, detail, markdown = _resolve_report(request, db_manager)

    sender = EmailSender(config)
    results: List[ReceiverDeliveryResult] = []
    for receiver in resolved:
        ok, error_code, error_detail = sender.send_to_email_with_detail(
            markdown,
            receivers=[receiver],
        )
        results.append(
            ReceiverDeliveryResult(
                receiver=receiver,
                success=bool(ok),
                error_code=error_code,
                error=error_detail,
            )
        )

    sent = sum(1 for item in results if item.success)
    failed = len(results) - sent

    if request.remember and resolved:
        _save_last_selection(resolved)

    return SendReportResponse(
        success=failed == 0,
        sent=sent,
        failed=failed,
        results=results,
        remembered=list(resolved),
        record_id=record_id,
        stock_code=str(detail.get("stock_code") or "").strip() or None,
        report_title=_report_title(detail),
    )
