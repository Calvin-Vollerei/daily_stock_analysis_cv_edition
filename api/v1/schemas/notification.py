# -*- coding: utf-8 -*-
"""
===================================
通知（邮件）接口响应模型
===================================

职责：
1. 定义邮件收件人查询接口的响应模型
2. 定义"把当前报告发送到指定邮箱"的请求 / 响应模型
3. 每个收件人的成功 / 失败明细（含可翻译的 error_code）
"""

from typing import List, Optional, Union

from pydantic import BaseModel, ConfigDict, Field


class NotificationReceiversResponse(BaseModel):
    """已配置的邮件收件人 + 上次选择。"""

    receivers: List[str] = Field(
        default_factory=list,
        description="EMAIL_RECEIVERS 中已配置的收件人（去重后，保持配置顺序）",
        json_schema_extra={"example": ["2966579796@qq.com", "user2@example.com"]},
    )
    last_selection: List[str] = Field(
        default_factory=list,
        description="上次确认发送时记住的地址；只保留仍在 receivers 内的地址",
        json_schema_extra={"example": ["2966579796@qq.com"]},
    )
    sender: Optional[str] = Field(
        None,
        description="EMAIL_SENDER 发件人地址；未配置时为 null",
        json_schema_extra={"example": "sender@example.com"},
    )
    email_configured: bool = Field(
        False,
        description="EMAIL_SENDER + EMAIL_PASSWORD 是否齐备，false 时需要先完成邮件配置",
    )
    remembered_at: Optional[str] = Field(
        None,
        description="上次选择被记住的时间（ISO 8601，本地时区）；没有记录时为 null",
    )

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "receivers": ["2966579796@qq.com", "user2@example.com"],
                "last_selection": ["2966579796@qq.com"],
                "sender": "sender@example.com",
                "email_configured": True,
                "remembered_at": "2026-01-01T09:30:00",
            }
        }
    )


class SendReportRequest(BaseModel):
    """发送当前报告到指定收件人。"""

    record_id: Optional[Union[int, str]] = Field(
        None,
        description="历史记录主键 ID 或 query_id；与 stock_code 至少提供一个",
        json_schema_extra={"example": 123},
    )
    stock_code: Optional[str] = Field(
        None,
        max_length=64,
        description="股票代码；未提供 record_id 时取该代码最近一条分析记录",
        json_schema_extra={"example": "600519"},
    )
    receivers: List[str] = Field(
        ...,
        min_length=1,
        max_length=50,
        description="本次要发送到的收件人地址，必须来自已配置的 EMAIL_RECEIVERS",
        json_schema_extra={"example": ["2966579796@qq.com"]},
    )
    remember: bool = Field(
        True,
        description="是否把本次选择记为下次的默认选择（持久化在服务端，不写 .env）",
    )

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "record_id": 123,
                "receivers": ["2966579796@qq.com"],
                "remember": True,
            }
        }
    )


class ReceiverDeliveryResult(BaseModel):
    """单个收件人的投递结果。"""

    receiver: str = Field(..., description="收件人地址")
    success: bool = Field(..., description="该地址是否发送成功")
    error_code: Optional[str] = Field(
        None,
        description=(
            "失败原因代码（机器可读，供前端翻译）："
            "email_not_configured / authentication_failed / smtp_connect_failed / send_failed"
        ),
    )
    error: Optional[str] = Field(
        None,
        description="失败原因的原始细节（SMTP / 库返回的英文消息），成功时为 null",
    )


class SendReportResponse(BaseModel):
    """发送当前报告的结果汇总。"""

    success: bool = Field(..., description="是否所有收件人都发送成功")
    sent: int = Field(0, description="发送成功的地址数量")
    failed: int = Field(0, description="发送失败的地址数量")
    results: List[ReceiverDeliveryResult] = Field(
        default_factory=list,
        description="逐地址的成功 / 失败明细，顺序与请求一致",
    )
    remembered: List[str] = Field(
        default_factory=list,
        description="本次被记住的选择；未记住时为请求中选中的地址（未持久化）",
    )
    record_id: Optional[int] = Field(None, description="实际发送的报告主键 ID")
    stock_code: Optional[str] = Field(None, description="报告对应的股票代码 / 代码标识")
    report_title: Optional[str] = Field(None, description="报告标题（用于展示）")

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "success": False,
                "sent": 1,
                "failed": 1,
                "results": [
                    {"receiver": "2966579796@qq.com", "success": True, "error_code": None, "error": None},
                    {
                        "receiver": "user2@example.com",
                        "success": False,
                        "error_code": "authentication_failed",
                        "error": None,
                    },
                ],
                "remembered": ["2966579796@qq.com", "user2@example.com"],
                "record_id": 123,
                "stock_code": "600519",
                "report_title": "贵州茅台(600519)",
            }
        }
    )
