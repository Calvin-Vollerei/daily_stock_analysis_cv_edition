# -*- coding: utf-8 -*-
"""Regression contracts for screening LLM rerank resilience and snapshot noise.

Background: the live DeepSeek channel (deepseek-flash) thinks before answering.
With the old fixed ``max_tokens=2048`` the reasoning spent 1628 tokens and the
JSON ranking stopped at ``finish_reason=length``; the ranker then reported a bare
``empty_response``/``no_json_found`` and the UI showed technical strings such as
``LLM ranking failed: fell back to screen_score``.

The snapshot tests cover the other live symptom: a token without Tushare
endpoint permission was reported as a network outage on every run.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest

from src.services.screening import pipeline as screening_pipeline
from src.services.screening import ranker as screening_ranker
from src.services.screening import snapshot as screening_snapshot
from src.services.screening.config import Config as ScreeningRuntimeConfig
from src.services.screening.models import HardFilterConfig, Pick, ScreeningConfig, Strategy


def _pick(code: str) -> Pick:
    return Pick(rank=1, code=code, name=f"Stock {code}", final_score=90.0, screen_score=90.0)


def _ranking_json(*codes: str) -> str:
    return json.dumps(
        {
            "market_view": "neutral",
            "selection_logic": "momentum",
            "portfolio_risk": "concentration",
            "ranked": [
                {"code": code, "llm_score": 90 - index, "reason": f"reason-{code}", "risk": "risk"}
                for index, code in enumerate(codes)
            ],
        },
        ensure_ascii=False,
    )


def _completion(
    content: str,
    *,
    finish_reason: str = "stop",
    completion_tokens: int | None = 64,
    reasoning_tokens: int | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=content),
                finish_reason=finish_reason,
            )
        ],
        usage=SimpleNamespace(
            completion_tokens=completion_tokens,
            completion_tokens_details=(
                SimpleNamespace(reasoning_tokens=reasoning_tokens) if reasoning_tokens is not None else None
            ),
        ),
    )


# ---------------------------------------------------------------------------
# Token budget
# ---------------------------------------------------------------------------


def test_ranking_budget_is_raised_above_the_configured_cap() -> None:
    budget = screening_ranker._resolve_ranking_max_tokens(2048, 12, thinking_disabled=True)

    assert budget > 2048
    assert budget == 700 + 240 * 12


def test_ranking_budget_keeps_a_larger_explicit_configuration() -> None:
    assert screening_ranker._resolve_ranking_max_tokens(16384, 3, thinking_disabled=True) == 16384
    assert screening_ranker._resolve_ranking_max_tokens(8192, 3, thinking_disabled=True) == 8192


def test_ranking_budget_reserves_reasoning_headroom_when_thinking_stays_on() -> None:
    without_thinking = screening_ranker._resolve_ranking_max_tokens(2048, 12, thinking_disabled=True)
    with_thinking = screening_ranker._resolve_ranking_max_tokens(2048, 12, thinking_disabled=False)

    assert with_thinking - without_thinking == screening_ranker._RANKING_REASONING_HEADROOM_TOKENS


# ---------------------------------------------------------------------------
# JSON extraction robustness
# ---------------------------------------------------------------------------


def test_truncated_ranking_json_keeps_the_complete_items() -> None:
    payload = _ranking_json("600001", "600002", "600003")
    # Cut inside the third candidate's reason string, exactly like a
    # finish_reason=length answer does.
    truncated = payload[: payload.index('"reason"', payload.index("600003")) + 20]
    errors: list[str] = []

    parsed = screening_ranker._extract_ranking_json(truncated, errors)

    assert isinstance(parsed, dict)
    assert [item["code"] for item in parsed["ranked"]] == ["600001", "600002"]
    assert "json_repaired:truncated" in errors


def test_fenced_ranking_json_with_chatty_preamble_is_parsed() -> None:
    payload = f"好的，下面是排序结果：\n```json\n{_ranking_json('600001', '600002')}\n```\n如需调整请告诉我。"
    errors: list[str] = []

    parsed = screening_ranker._extract_ranking_json(payload, errors)

    assert isinstance(parsed, dict)
    assert [item["code"] for item in parsed["ranked"]] == ["600001", "600002"]


def test_truncated_answer_with_low_coverage_still_falls_back() -> None:
    candidates = [_pick(f"60000{index}") for index in range(1, 6)]
    payload = _ranking_json("600001")[: -len(']}]')]

    with patch(
        "src.services.screening.ranker._call_llm",
        return_value=payload,
    ):
        result = screening_ranker.rank_candidates_with_metadata(
            candidates, "", "test-key", "openai/test-model", max_retries=0,
        )

    assert result.ranked is False
    assert result.failure_reason == "invalid_response"


# ---------------------------------------------------------------------------
# Empty / truncated provider answer
# ---------------------------------------------------------------------------


def test_truncated_answer_retries_once_with_a_larger_budget(caplog) -> None:
    calls: list[dict[str, object]] = []
    candidates = [_pick("600001")]

    def completion(**kwargs):
        calls.append(dict(kwargs))
        if len(calls) == 1:
            return _completion("", finish_reason="length", completion_tokens=2988, reasoning_tokens=2988)
        return _completion(_ranking_json("600001"))

    with patch.dict(sys.modules, {"litellm": SimpleNamespace(completion=completion)}, clear=False):
        with caplog.at_level(logging.WARNING, logger="src.services.screening.ranker"):
            result = screening_ranker.rank_candidates_with_metadata(
                candidates, "", "test-key", "openai/test-model", max_retries=0,
            )

    assert result.ranked is True
    assert len(calls) == 2
    assert calls[1]["max_tokens"] > calls[0]["max_tokens"]
    assert "hit max_tokens" in caplog.text
    assert "reasoning_tokens=2988" in caplog.text


def test_unusable_answer_reports_finish_reason_instead_of_failing_silently(caplog) -> None:
    candidates = [_pick("600001")]

    def completion(**_kwargs):
        return _completion("", finish_reason="length", completion_tokens=8192, reasoning_tokens=8192)

    with patch.dict(sys.modules, {"litellm": SimpleNamespace(completion=completion)}, clear=False):
        with caplog.at_level(logging.WARNING, logger="src.services.screening.ranker"):
            result = screening_ranker.rank_candidates_with_metadata(
                candidates,
                "",
                "test-key",
                "openai/test-model",
                max_retries=0,
                max_tokens=screening_ranker._RANKING_MAX_TOKEN_CEILING,
            )

    assert result.ranked is False
    assert result.failure_reason == "invalid_response"
    assert any("empty_response" in error for error in result.errors)
    assert "finish_reason=length" in caplog.text
    assert "Empty LLM ranking response" in caplog.text


# ---------------------------------------------------------------------------
# Thinking switch
# ---------------------------------------------------------------------------


def test_deepseek_flash_ranking_request_disables_hidden_reasoning() -> None:
    calls: list[dict[str, object]] = []

    def completion(**kwargs):
        calls.append(dict(kwargs))
        return _completion(_ranking_json("600001"))

    with patch.dict(sys.modules, {"litellm": SimpleNamespace(completion=completion)}, clear=False):
        screening_ranker._call_llm(
            "rank candidates", "test-key", "deepseek/deepseek-flash", "",
        )

    assert calls[0]["extra_body"] == {"thinking": {"type": "disabled"}}


def test_reasoning_models_keep_their_default_thinking_mode() -> None:
    calls: list[dict[str, object]] = []

    def completion(**kwargs):
        calls.append(dict(kwargs))
        return _completion(_ranking_json("600001"))

    with patch.dict(sys.modules, {"litellm": SimpleNamespace(completion=completion)}, clear=False):
        screening_ranker._call_llm(
            "rank candidates", "test-key", "deepseek/deepseek-reasoner", "",
        )

    assert "extra_body" not in calls[0]


def test_rejected_thinking_switch_is_retried_without_it() -> None:
    calls: list[dict[str, object]] = []

    def completion(**kwargs):
        calls.append(dict(kwargs))
        if len(calls) == 1:
            raise RuntimeError("Unsupported parameter: thinking is not supported by this model")
        return _completion(_ranking_json("600001"))

    with patch.dict(sys.modules, {"litellm": SimpleNamespace(completion=completion)}, clear=False):
        result = screening_ranker._call_llm(
            "rank candidates", "test-key", "deepseek/deepseek-flash", "",
        )

    assert result.startswith("{")
    assert calls[0]["extra_body"] == {"thinking": {"type": "disabled"}}
    assert "extra_body" not in calls[1]


# ---------------------------------------------------------------------------
# User-facing copy
# ---------------------------------------------------------------------------


def _pipeline_config() -> ScreeningRuntimeConfig:
    return ScreeningRuntimeConfig(
        strategies_dir=screening_pipeline.Path("src/services/screening/strategies"),
        llm_model="openai/gpt-5-mini",
        llm_api_key="test-key",
        post_analyzers=[],
        risk_enabled=False,
        portfolio_diversity_enabled=False,
    )


def _run_pipeline_with_failed_ranking(monkeypatch, failure_reason: str, errors: list[str]):
    snapshot_df = pd.DataFrame(
        [{"code": "000001", "name": "Ping An", "price": 10.0, "change_pct": 1.2, "amount": 2e8}]
    )
    snapshot_df.attrs.update({"snapshot_source": "sina", "source_errors": [], "fallback_used": False})
    strategy = Strategy(
        name="demo",
        display_name="Demo",
        description="demo",
        screening=ScreeningConfig(
            enabled=True,
            market_scope=["cn"],
            hard_filters=HardFilterConfig(),
            factor_weights={"value": 1.0},
            max_output=3,
        ),
    )

    def fake_ranker(picks, *_args, **_kwargs):
        return SimpleNamespace(
            picks=picks,
            ranked=False,
            market_view="",
            selection_logic="",
            portfolio_risk="",
            coverage=0.0,
            errors=list(errors),
            failure_reason=failure_reason,
            attempted_models=["deepseek/deepseek-flash"],
        )

    monkeypatch.setattr(screening_pipeline, "load_all_strategies", lambda _path: {"demo": strategy})
    monkeypatch.setattr(
        screening_pipeline, "fetch_snapshot_with_fallback", lambda *args, **kwargs: snapshot_df.copy()
    )
    monkeypatch.setattr(screening_pipeline, "apply_hard_filters", lambda df, _filters: df.copy())
    monkeypatch.setattr(
        screening_pipeline, "compute_screen_scores", lambda df, _screening: df.assign(screen_score=88.0)
    )
    monkeypatch.setattr(screening_pipeline, "apply_dsa_provider_context", lambda picks, _context: [])
    monkeypatch.setattr(screening_pipeline, "rank_candidates_with_metadata", fake_ranker)
    monkeypatch.setattr(screening_pipeline, "apply_risk_overlay", lambda picks, **kwargs: (picks, []))
    monkeypatch.setattr(screening_pipeline, "apply_portfolio_overlay", lambda picks, **kwargs: (picks, []))
    monkeypatch.setattr(screening_pipeline, "run_post_analyzers", lambda picks, **kwargs: (picks, []))

    return screening_pipeline.screen("demo", use_llm=True, config=_pipeline_config())


@pytest.mark.parametrize(
    ("failure_reason", "expected_code"),
    [("invalid_response", "invalid_response"), ("call_failed", "call_failed"), ("timeout", "timeout")],
)
def test_failed_ranking_surfaces_one_translatable_reason_code(monkeypatch, failure_reason, expected_code) -> None:
    result = _run_pipeline_with_failed_ranking(
        monkeypatch, failure_reason, [f"deepseek/deepseek-flash:{failure_reason}"],
    )

    assert result.llm_ranked is False
    assert f"LLM ranking failed: {expected_code}" in result.degradation
    # The raw provider diagnostics stay in the log, not in the notice list.
    assert result.llm_parse_errors == []
    assert not any("fell back to screen_score" in entry for entry in result.degradation)


def test_unknown_ranking_failure_reason_never_leaks_internal_text(monkeypatch) -> None:
    result = _run_pipeline_with_failed_ranking(
        monkeypatch, "some/raw:internal reason", ["deepseek/deepseek-flash:no_json_found"],
    )

    assert "LLM ranking failed: invalid_response" in result.degradation
    assert not any("raw:internal" in entry for entry in result.degradation)


# ---------------------------------------------------------------------------
# Tushare snapshot degradation
# ---------------------------------------------------------------------------


def _snapshot_frame() -> pd.DataFrame:
    return pd.DataFrame(
        [{"code": "000001", "name": "Ping An", "price": 10.0, "volume_ratio": 1.5}]
    )


def test_tushare_permission_message_is_not_mistaken_for_a_network_failure() -> None:
    permission = RuntimeError(
        "抱歉，您没有接口(trade_cal)访问权限，权限的具体详情访问：https://tushare.pro/document/1?doc_id=108。"
    )
    rate_limited = RuntimeError("抱歉，您每分钟最多访问该接口80次，权限的具体详情访问：https://tushare.pro/document/1?doc_id=108。")

    assert screening_snapshot._is_tushare_permission_failure(permission) is True
    assert screening_snapshot._is_tushare_permission_failure(rate_limited) is False
    assert (
        screening_snapshot._describe_source_failure("tushare", permission)
        == "access denied: endpoint permission or points missing"
    )


def test_tushare_permission_failure_is_reported_once_then_silent(monkeypatch) -> None:
    monkeypatch.setattr(screening_snapshot, "_SOURCE_HEALTH", {})
    monkeypatch.setenv("TUSHARE_TOKEN", "low-points-token")

    def fake_fetch(source: str) -> pd.DataFrame:
        if source == "tushare":
            raise RuntimeError("抱歉，您没有接口(trade_cal)访问权限")
        return _snapshot_frame()

    monkeypatch.setattr(screening_snapshot, "fetch_cn_snapshot", fake_fetch)

    first = screening_snapshot.fetch_snapshot_with_fallback(["tushare", "sina"], required_columns=["volume_ratio"])
    assert first.attrs["snapshot_source"] == "sina"
    assert first.attrs["source_errors"] == ["tushare: access denied: endpoint permission or points missing"]

    health = screening_snapshot.snapshot_source_health_snapshot(["tushare"])
    assert health["tushare"]["disabled"] is True

    second = screening_snapshot.fetch_snapshot_with_fallback(["tushare", "sina"], required_columns=["volume_ratio"])
    assert second.attrs["snapshot_source"] == "sina"
    # Already reported once: no repeated notice, but the breaker still holds.
    assert second.attrs["source_errors"] == []


def test_tushare_call_bypasses_the_process_proxy(monkeypatch) -> None:
    monkeypatch.setenv("NO_PROXY", "localhost,tushare.pro")
    monkeypatch.setenv("no_proxy", "localhost,tushare.pro")

    with screening_snapshot._tushare_direct_network("http://api.waditu.com"):
        assert "api.waditu.com" in os.environ["NO_PROXY"].split(",")
        assert "api.waditu.com" in os.environ["no_proxy"].split(",")

    assert os.environ["NO_PROXY"] == "localhost,tushare.pro"
