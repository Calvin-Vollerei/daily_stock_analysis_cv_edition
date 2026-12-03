# -*- coding: utf-8 -*-
"""User-visible report body must never be empty when summary/strategy exist.

Covers the 2026-12-03 incident: the dashboard JSON was truncated/rejected, the
analyzer fell back to plain text, and the persisted body rendered as a header-only
page ("分析失败").
"""

import datetime
import sys
import types
import unittest
from unittest.mock import patch

try:
    import litellm  # noqa: F401
except ModuleNotFoundError:
    sys.modules["litellm"] = __import__("unittest.mock", fromlist=["MagicMock"]).MagicMock()

from src.analyzer import AnalysisResult
from src.services.history_service import HistoryService
from src.services.report_builder_service import (
    build_fallback_report_markdown,
    load_persisted_record_id,
)


def _text_fallback_result() -> AnalysisResult:
    """Shape produced by ``_parse_text_response``: summary/advice, no dashboard."""
    return AnalysisResult(
        code="600519",
        name="贵州茅台",
        sentiment_score=65,
        trend_prediction="看多",
        operation_advice="买入",
        decision_type="buy",
        confidence_level="中",
        report_language="zh",
        dashboard={},
        analysis_summary="缩量回踩MA5，轻仓分批介入。",
        technical_analysis="MA5>MA10>MA20 多头排列",
        ma_analysis="MA5 1474.12 / MA10 1469.92",
        volume_analysis="成交量缩至昨日 0.24 倍",
        fundamental_analysis="营收与净利缺失",
        news_summary="近3日无重大利空",
        risk_warning="获利盘 91.3%，跌破 1450 止损",
        key_points=["缩量回踩", "获利盘偏高"],
        success=True,
    )


def _record(**overrides):
    base = dict(
        created_at=datetime.datetime(2026, 12, 3, 10, 9, 58),
        code="600519",
        name="贵州茅台",
        sentiment_score=65,
        trend_prediction="看多",
        operation_advice="买入",
        analysis_summary="摘要",
        news_content="",
        ideal_buy="1472.00-1474.70",
        secondary_buy="1468.00-1470.20",
        stop_loss="1454.50",
        take_profit="1500.00",
        raw_result="{}",
        context_snapshot=None,
        report_type="full",
    )
    base.update(overrides)
    return types.SimpleNamespace(**base)


class TestFallbackReportMarkdown(unittest.TestCase):
    def test_payload_without_structured_report_renders_levels(self) -> None:
        payload = {
            "meta": {"stock_code": "600519", "stock_name": "贵州茅台", "report_language": "zh"},
            "summary": {
                "analysis_summary": "缩量回踩，轻仓分批介入。",
                "operation_advice": "买入",
                "trend_prediction": "看多",
                "sentiment_score": 68,
            },
            "strategy": {
                "ideal_buy": "1472.00",
                "secondary_buy": "1468.00",
                "stop_loss": "1454.50",
                "take_profit": "1500.00",
            },
            "details": {"news_content": "近3日无重大利空"},
            "structured_report": None,
        }
        markdown = build_fallback_report_markdown(payload)
        self.assertGreater(len(markdown), 300)
        self.assertIn("贵州茅台", markdown)
        self.assertIn("1472.00", markdown)
        self.assertIn("1454.50", markdown)
        self.assertIn("1500.00", markdown)

    def test_chinese_report_has_biff_labels(self) -> None:
        payload = {
            "meta": {"stock_code": "600519", "stock_name": "贵州茅台"},
            "summary": {"analysis_summary": "摘要", "operation_advice": "观望"},
            "strategy": {"stop_loss": "1450"},
        }
        markdown = build_fallback_report_markdown(payload, report_language="zh")
        self.assertIn("操作建议", markdown)
        self.assertIn("止损位", markdown)

    def test_english_report_has_english_labels(self) -> None:
        payload = {
            "meta": {"stock_code": "AAPL", "stock_name": "Apple"},
            "summary": {"analysis_summary": "Holding pattern", "operation_advice": "hold"},
            "strategy": {"stop_loss": "180"},
        }
        markdown = build_fallback_report_markdown(payload, report_language="en")
        self.assertIn("Action", markdown)
        self.assertIn("Stop loss", markdown)

    def test_empty_payload_renders_nothing(self) -> None:
        self.assertEqual(build_fallback_report_markdown({}), "")
        self.assertEqual(
            build_fallback_report_markdown({"summary": {}, "strategy": {}, "details": {}}),
            "",
        )

    def test_markdown_report_includes_fallback_when_dashboard_missing(self) -> None:
        service = HistoryService.__new__(HistoryService)
        markdown = service._generate_single_stock_markdown(
            _text_fallback_result(), _record()
        )
        # Body must be readable, not a header-only stub.
        self.assertGreater(len(markdown), 600)
        self.assertIn("买卖点位", markdown)
        self.assertIn("1472.00-1474.70", markdown)
        self.assertIn("1454.50", markdown)

    def test_markdown_report_keeps_dashboard_when_present(self) -> None:
        result = _text_fallback_result()
        result.dashboard = {
            "core_conclusion": {"one_sentence": "结构化结论"},
            "intelligence": {"risk_alerts": []},
            "battle_plan": {"sniper_points": {"ideal_buy": "1472", "stop_loss": "1450"}},
        }
        service = HistoryService.__new__(HistoryService)
        markdown = service._generate_single_stock_markdown(result, _record())
        self.assertIn("结构化结论", markdown)
        self.assertNotIn("结构化仪表盘数据不可用", markdown)


class TestLoadPersistedRecordId(unittest.TestCase):
    def test_returns_none_without_query_id(self) -> None:
        self.assertIsNone(load_persisted_record_id("", "600519"))

    def test_fail_open_on_storage_error(self) -> None:
        fake_db = types.SimpleNamespace(
            get_analysis_history=lambda **kwargs: (_ for _ in ()).throw(RuntimeError("db down"))
        )
        fake_storage = types.SimpleNamespace(
            DatabaseManager=types.SimpleNamespace(get_instance=lambda: fake_db)
        )
        with patch.dict(sys.modules, {"src.storage": fake_storage}):
            self.assertIsNone(load_persisted_record_id("qid", "600519"))

    def test_returns_row_id(self) -> None:
        fake_db = types.SimpleNamespace(
            get_analysis_history=lambda **kwargs: [types.SimpleNamespace(id=85)]
        )
        fake_storage = types.SimpleNamespace(
            DatabaseManager=types.SimpleNamespace(get_instance=lambda: fake_db)
        )
        with patch.dict(sys.modules, {"src.storage": fake_storage}):
            self.assertEqual(load_persisted_record_id("qid", "600519"), 85)


if __name__ == "__main__":
    unittest.main()
