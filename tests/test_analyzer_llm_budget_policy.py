# -*- coding: utf-8 -*-
"""Truncation forensics + structured-thinking switch + integrity tiering.

Incident 2026-12-03 (600519): the analysis dashboard JSON was truncated at the
completion budget because deepseek-flash spends hidden reasoning tokens inside the
same ``max_tokens`` allotment. The reply failed JSON validation, the analyzer used
the text fallback, and the stored dashboard was empty.

Measured on the live channel with the identical prompt (tmp probe, 2026-12-03):
  before: finish_reason=stop completion_tokens=7726 answer_len=7433 max_tokens=8192
  after : finish_reason=stop completion_tokens=5970 answer_len=6921 max_tokens=8192
"""

import json
import sys
import types
import unittest
from unittest.mock import patch

try:
    import litellm  # noqa: F401
except ModuleNotFoundError:
    from unittest.mock import MagicMock

    sys.modules["litellm"] = MagicMock()

from src.analyzer import (
    AnalysisResult,
    GeminiAnalyzer,
    check_content_integrity,
    split_integrity_missing,
)
from src.llm.generation_params import resolve_litellm_structured_thinking_body


VALID_DASHBOARD_JSON = json.dumps(
    {
        "stock_name": "贵州茅台",
        "sentiment_score": 68,
        "trend_prediction": "看多",
        "operation_advice": "买入",
        "decision_type": "buy",
        "dashboard": {
            "core_conclusion": {"one_sentence": "回踩买入，跌破1450止損"},
            "intelligence": {"risk_alerts": []},
            "battle_plan": {"sniper_points": {"stop_loss": "1450"}},
        },
    },
    ensure_ascii=False,
)


def _fake_completion(content: str, finish_reason: str = "stop"):
    return types.SimpleNamespace(
        choices=[
            types.SimpleNamespace(
                message=types.SimpleNamespace(content=content),
                finish_reason=finish_reason,
            )
        ],
        usage=types.SimpleNamespace(prompt_tokens=5947, completion_tokens=5970, total_tokens=11917),
    )


def _configured_analyzer() -> GeminiAnalyzer:
    """Analyzer whose runtime config names the live analysis route."""
    import copy

    from src.config import get_config

    with patch.object(GeminiAnalyzer, "_init_litellm", return_value=None):
        analyzer = GeminiAnalyzer()
    config = copy.copy(get_config())
    config.litellm_model = "deepseek/deepseek-flash"
    config.litellm_fallback_models = []
    analyzer._get_runtime_config = lambda: config  # type: ignore[method-assign]
    return analyzer


class TestStructuredThinkingSwitch(unittest.TestCase):
    def test_deepseek_flash_is_known_to_think_by_default(self) -> None:
        # The bounded-JSON switch must exist for the live analysis route.
        self.assertEqual(
            resolve_litellm_structured_thinking_body("deepseek/deepseek-flash"),
            {"thinking": {"type": "disabled"}},
        )

    def test_reasoner_is_not_switched_off(self) -> None:
        self.assertIsNone(resolve_litellm_structured_thinking_body("deepseek/deepseek-reasoner"))

    def test_analysis_request_disables_thinking_and_records_finish_reason(self) -> None:
        captured = {}

        def fake_completion(**kwargs):
            captured.update(kwargs)
            return _fake_completion(VALID_DASHBOARD_JSON)

        analyzer = _configured_analyzer()
        with patch("src.analyzer.litellm.completion", side_effect=fake_completion):
            text, model, usage = analyzer._call_litellm(
                "prompt",
                {"max_output_tokens": 8192, "structured_json": True},
                stream=False,
            )

        self.assertIn("dashboard", text)
        self.assertEqual(captured.get("extra_body", {}).get("thinking"), {"type": "disabled"})
        self.assertEqual(usage.get("finish_reason"), "stop")

    def test_plain_text_request_does_not_force_thinking_off(self) -> None:
        captured = {}

        def fake_completion(**kwargs):
            captured.update(kwargs)
            return _fake_completion("plain text answer")

        analyzer = _configured_analyzer()
        with patch("src.analyzer.litellm.completion", side_effect=fake_completion):
            analyzer._call_litellm("prompt", {"max_output_tokens": 512})

        self.assertNotIn("thinking", captured.get("extra_body") or {})


class TestFinishReasonExtraction(unittest.TestCase):
    def test_extracts_from_object_and_mapping(self) -> None:
        with patch.object(GeminiAnalyzer, "_init_litellm", return_value=None):
            analyzer = GeminiAnalyzer()
        self.assertEqual(analyzer._extract_finish_reason(_fake_completion("x", "length")), "length")
        self.assertEqual(
            analyzer._extract_finish_reason({"choices": [{"finish_reason": "stop"}]}),
            "stop",
        )
        self.assertEqual(analyzer._extract_finish_reason({"choices": []}), "")
        self.assertEqual(analyzer._extract_finish_reason(None), "")


class TestTruncationRetry(unittest.TestCase):
    def _analyzer(self) -> GeminiAnalyzer:
        return _configured_analyzer()

    def test_truncated_reply_retries_with_larger_budget(self) -> None:
        analyzer = self._analyzer()
        calls = []

        def fake_call_litellm(prompt, generation_config, **kwargs):
            calls.append(dict(generation_config))
            if len(calls) == 1:
                return ('{"dashboard": {"core_conclusion": {"one_s', "deepseek-flash", {"finish_reason": "length"})
            return (VALID_DASHBOARD_JSON, "deepseek-flash", {"finish_reason": "stop"})

        context = {"code": "600519", "stock_name": "贵州茅台", "today": {}}
        with patch.object(analyzer, "is_available", return_value=True), patch.object(
            analyzer, "_call_litellm", side_effect=fake_call_litellm
        ), patch.object(analyzer, "_get_skill_prompt_sections", return_value=("", "", True)):
            result = analyzer.analyze(context, news_context="")

        self.assertEqual(len(calls), 2)
        self.assertGreater(
            calls[1]["max_output_tokens"],
            calls[0]["max_output_tokens"],
        )
        self.assertTrue(result.dashboard)
        self.assertEqual(result.dashboard["core_conclusion"]["one_sentence"], "回踩买入，跌破1450止損")

    def test_truncation_budget_is_not_raised_more_than_once(self) -> None:
        analyzer = self._analyzer()
        calls = []

        def fake_call_litellm(prompt, generation_config, **kwargs):
            calls.append(dict(generation_config))
            return ("not json at all", "deepseek-flash", {"finish_reason": "length"})

        context = {"code": "600519", "stock_name": "贵州茅台", "today": {}}
        with patch.object(analyzer, "is_available", return_value=True), patch.object(
            analyzer, "_call_litellm", side_effect=fake_call_litellm
        ), patch.object(analyzer, "_get_skill_prompt_sections", return_value=("", "", True)):
            result = analyzer.analyze(context, news_context="")

        # first truncated call -> one budget bump, then the integrity retry budget.
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(call["max_output_tokens"] == 16384 for call in calls[1:]))
        # The text fallback still yields a renderable dashboard (placeholders filled).
        self.assertTrue(result.dashboard)


class TestIntegrityTiering(unittest.TestCase):
    def test_phase_decision_fields_are_advisory(self) -> None:
        blocking, advisory = split_integrity_missing(
            [
                "dashboard.core_conclusion.one_sentence",
                "dashboard.phase_decision.action_window",
                "dashboard.phase_decision.watch_conditions",
            ]
        )
        self.assertEqual(blocking, ["dashboard.core_conclusion.one_sentence"])
        self.assertEqual(
            advisory,
            [
                "dashboard.phase_decision.action_window",
                "dashboard.phase_decision.watch_conditions",
            ],
        )

    def test_core_fields_still_block(self) -> None:
        result = AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=70,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="",
            decision_type="hold",
            dashboard={},
        )
        ok, missing = check_content_integrity(result, require_phase_decision=True)
        self.assertFalse(ok)
        blocking, _advisory = split_integrity_missing(missing)
        self.assertIn("analysis_summary", blocking)
        self.assertIn("dashboard.core_conclusion.one_sentence", blocking)
        self.assertIn("dashboard.intelligence.risk_alerts", blocking)

    def test_only_style_fields_missing_does_not_block(self) -> None:
        # A report with all core fields but no phase narrative is still renderable.
        result = AnalysisResult(
            code="600519",
            name="贵州茅台",
            sentiment_score=70,
            trend_prediction="看多",
            operation_advice="持有",
            analysis_summary="稳健",
            decision_type="hold",
            dashboard={
                "core_conclusion": {"one_sentence": "持有观望"},
                "intelligence": {"risk_alerts": []},
                "battle_plan": {"sniper_points": {"stop_loss": "110"}},
            },
        )
        ok, missing = check_content_integrity(result, require_phase_decision=True)
        self.assertFalse(ok)
        blocking, advisory = split_integrity_missing(missing)
        self.assertEqual(blocking, [])
        self.assertTrue(advisory)


if __name__ == "__main__":
    unittest.main()
