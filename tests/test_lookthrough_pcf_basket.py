# -*- coding: utf-8 -*-
"""Offline tests for the PCF ("daily subscription basket") look-through layer.

The look-through builder lives *outside* this repository
(``<workspace>/scripts/lookthrough-build.py``), so the module is loaded from an
explicit path and every test is skipped cleanly when that path does not exist
(CI checkouts, source tarballs). Override with ``DSA_LOOKTHROUGH_SCRIPT``.

Nothing here touches the network: akshare is replaced by a stub module and the
snapshot/holdings fetchers are patched, so the whole ``build()`` pipeline —
PCF priority, report fallback, bucket aggregation and the stale-fund merge — is
exercised against fixtures only.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest

_SCRIPT_ENV = "DSA_LOOKTHROUGH_SCRIPT"
# tests/ -> dsa-src/ -> dsa-rebuild/ -> workspace root -> scripts/
_DEFAULT_CANDIDATE = Path(__file__).resolve().parents[3] / "scripts" / "lookthrough-build.py"


def _candidate_paths() -> list[Path]:
    override = os.environ.get(_SCRIPT_ENV, "").strip()
    paths = [Path(override)] if override else []
    paths.append(_DEFAULT_CANDIDATE)
    return paths


def _load_builder() -> ModuleType:
    for path in _candidate_paths():
        if path.is_file():
            spec = importlib.util.spec_from_file_location("lookthrough_build_under_test", path)
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    pytest.skip(
        f"look-through builder not found (looked for {_DEFAULT_CANDIDATE}); "
        f"set {_SCRIPT_ENV} to test it",
        allow_module_level=True,
    )
    raise AssertionError("unreachable")  # pragma: no cover


builder = _load_builder()


# --------------------------------------------------------------------------- stubs
class _Frame:
    """Stand-in for a pandas DataFrame: the builder only calls to_dict('records')."""

    def __init__(self, records: list[dict]) -> None:
        self._records = records

    def to_dict(self, orient: str = "records") -> list[dict]:
        assert orient == "records"
        return list(self._records)


def _pcf_record(
    code: str,
    *,
    name: str = "",
    flag: str = "1",
    nav: float = 1000.0,
    as_of: str = "2026-12-08",
    substitution: float = 0.0,
    cash_line: bool = False,
) -> dict:
    return {
        "基金代码": "510300",
        "交易日期": as_of,
        "申赎单位": 900000.0,
        "申赎单位净值": nav,
        "证券代码": code,
        "证券简称": name or code,
        "证券数量": 0.0 if flag == "2" else 100.0,
        "现金替代标志": flag,
        "申购替代金额": substitution,
        "赎回替代金额": substitution,
        "申赎现金": cash_line,
    }


def _tx_record(
    code: str,
    *,
    value_cny: float | None,
    name: str = "",
    currency: str = "CNY",
    fx: float = 1.0,
    valuation: str = "行情",
    share_pct: float = 0.0,
) -> dict:
    return {
        "证券代码": code,
        "证券简称": name or code,
        "证券数量": 100.0,
        "币种": currency,
        "最新价": 0.0 if value_cny is None else value_cny / 100.0 / fx,
        "人民币汇率": fx,
        "市值": float("nan") if value_cny is None else value_cny,
        "估值方式": valuation,
        "市值占比": share_pct,
    }


def _fake_akshare(pcf_records: list[dict], tx_records: list[dict], *, version: str = "1.20.75"):
    module = ModuleType("akshare")
    module.__version__ = version
    calls: list[tuple[str, str]] = []

    def _pcf(symbol: str):
        calls.append(("pcf", symbol))
        return _Frame(pcf_records)

    def _tx(symbol: str):
        calls.append(("tx", symbol))
        return _Frame(tx_records)

    module.fund_etf_pcf = _pcf
    module.fund_etf_holdings_tx = _tx
    module.calls = calls
    return module


def _raising_akshare(exc: Exception = RuntimeError("boom")):
    module = ModuleType("akshare")
    module.__version__ = "1.20.75"

    def _boom(symbol: str):
        raise exc

    module.fund_etf_pcf = _boom
    module.fund_etf_holdings_tx = _boom
    return module


def _legacy_akshare():
    """akshare 1.19.x: neither PCF function exists yet."""
    module = ModuleType("akshare")
    module.__version__ = "1.19.5"
    module.stock_zh_a_hist = lambda **kwargs: None
    return module


# --------------------------------------------------------------------------- pure basket maths
class BasketMathTests(unittest.TestCase):
    def test_normal_basket_uses_nav_denominator(self) -> None:
        basket = builder.basket_from_records(
            [_pcf_record("600519", nav=1000.0), _pcf_record("601318", nav=1000.0)],
            [_tx_record("600519", value_cny=400.0), _tx_record("601318", value_cny=600.0)],
        )
        self.assertEqual(basket["weight_method"], "pcf_nav")
        self.assertEqual(basket["as_of"], "2026-12-08")
        self.assertEqual(basket["security_count"], 2)
        weights = {row["code"]: row["weight_pct"] for row in basket["rows"]}
        self.assertAlmostEqual(weights["600519"], 40.0, places=4)
        self.assertAlmostEqual(weights["601318"], 60.0, places=4)
        self.assertAlmostEqual(basket["covered_weight_pct"], 100.0, places=4)
        self.assertAlmostEqual(basket["cash_weight_pct"], 0.0, places=4)
        # 权重大小排序，方便直接取前十大
        self.assertEqual([row["code"] for row in basket["rows"]], ["601318", "600519"])

    def test_cash_component_stays_uncovered_instead_of_renormalised(self) -> None:
        """净值分母 = 1060，证券市值 1000 → 5.66% 是现金，不能假装满仓。"""
        basket = builder.basket_from_records(
            [_pcf_record("600519", nav=1060.0), _pcf_record("601318", nav=1060.0)],
            [_tx_record("600519", value_cny=400.0), _tx_record("601318", value_cny=600.0)],
        )
        self.assertEqual(basket["weight_method"], "pcf_nav")
        self.assertAlmostEqual(basket["covered_weight_pct"], 94.3396, places=4)
        self.assertAlmostEqual(basket["cash_weight_pct"], 5.6604, places=4)

    def test_mandatory_cash_substitution_is_never_a_zero_weight_holding(self) -> None:
        """标志=2 的券在真实持仓里不存在（数量/市值/占比全是 0），必须单列。"""
        basket = builder.basket_from_records(
            [
                _pcf_record("600519", nav=100.0),
                _pcf_record("688111", flag="2", nav=100.0),  # 金山办公：必须现金替代
                _pcf_record("688256", flag="2", nav=100.0),  # 寒武纪
            ],
            [
                _tx_record("600519", value_cny=100.0),
                _tx_record("688111", value_cny=0.0, valuation="现金替代"),
                _tx_record("688256", value_cny=0.0, valuation="现金替代"),
            ],
        )
        codes = [row["code"] for row in basket["rows"]]
        self.assertEqual(codes, ["600519"])
        self.assertNotIn("688111", codes)
        substitutes = [item for item in basket["excluded"] if item["reason"] == "cash_substitute"]
        self.assertEqual({item["code"] for item in substitutes}, {"688111", "688256"})
        self.assertTrue(all(item["weight_pct"] == 0.0 for item in substitutes))
        self.assertAlmostEqual(basket["covered_weight_pct"], 100.0, places=4)

    def test_cash_substitution_flagged_only_by_valuation_is_excluded(self) -> None:
        """清单标志缺失时，用 akshare 的 估值方式=现金替代 兜底剔除。"""
        record = _pcf_record("688111", nav=100.0)
        record["现金替代标志"] = ""
        basket = builder.basket_from_records(
            [record],
            [_tx_record("688111", value_cny=0.0, valuation="现金替代")],
        )
        self.assertEqual(basket["rows"], [])
        self.assertEqual(basket["excluded"][0]["reason"], "cash_substitute")

    def test_cash_line_rows_are_not_securities(self) -> None:
        basket = builder.basket_from_records(
            [_pcf_record("600519", nav=100.0), _pcf_record("CASH000", nav=100.0, cash_line=True)],
            [_tx_record("600519", value_cny=100.0)],
        )
        self.assertEqual([row["code"] for row in basket["rows"]], ["600519"])
        self.assertIn("cash_line", {item["reason"] for item in basket["excluded"]})

    def test_foreign_currency_basket_uses_cny_market_value(self) -> None:
        """QDII 篮子：市值已是人民币（最新价 × 人民币汇率），权重照样按净值算。"""
        basket = builder.basket_from_records(
            [_pcf_record("AAPL", nav=1000.0), _pcf_record("MSFT", nav=1000.0)],
            [
                _tx_record("AAPL", value_cny=893.0, currency="USD", fx=6.6734),
                _tx_record("MSFT", value_cny=107.0, currency="USD", fx=6.6734),
            ],
        )
        self.assertEqual([row["code"] for row in basket["rows"]], ["AAPL", "MSFT"])
        self.assertAlmostEqual(basket["rows"][0]["weight_pct"], 89.3, places=4)
        self.assertAlmostEqual(basket["covered_weight_pct"], 100.0, places=4)

    def test_missing_nav_falls_back_to_tx_share(self) -> None:
        basket = builder.basket_from_records(
            [_pcf_record("600519", nav=0.0), _pcf_record("601318", nav=0.0)],
            [_tx_record("600519", value_cny=250.0), _tx_record("601318", value_cny=750.0)],
        )
        self.assertEqual(basket["weight_method"], "tx_share")
        self.assertAlmostEqual(basket["covered_weight_pct"], 100.0, places=4)
        self.assertEqual(basket["cash_weight_pct"], 0.0)

    def test_implausible_nav_falls_back_to_tx_share(self) -> None:
        """证券市值已经超过一个申赎单位的净值 → 净值字段不可信，退回腾讯占比。"""
        basket = builder.basket_from_records(
            [_pcf_record("600519", nav=100.0)],
            [_tx_record("600519", value_cny=500.0)],
        )
        self.assertEqual(basket["weight_method"], "tx_share")
        self.assertAlmostEqual(basket["rows"][0]["weight_pct"], 100.0, places=4)

    def test_unpriced_security_is_excluded_not_zero_weighted(self) -> None:
        basket = builder.basket_from_records(
            [_pcf_record("600519", nav=100.0), _pcf_record("999999", nav=100.0)],
            [_tx_record("600519", value_cny=100.0)],
        )
        self.assertEqual([row["code"] for row in basket["rows"]], ["600519"])
        self.assertIn("no_quote", {item["reason"] for item in basket["excluded"]})

    def test_empty_input_is_not_a_crash(self) -> None:
        basket = builder.basket_from_records([], [])
        self.assertEqual(basket["rows"], [])
        self.assertEqual(basket["weight_method"], "none")
        self.assertEqual(basket["covered_weight_pct"], 0.0)


# --------------------------------------------------------------------------- note text
class NoteTextTests(unittest.TestCase):
    def _basket(self, **overrides) -> dict:
        basket = builder.basket_from_records(
            [_pcf_record("600519", nav=1060.0), _pcf_record("688111", flag="2", nav=1060.0)],
            [
                _tx_record("600519", value_cny=1000.0),
                _tx_record("688111", value_cny=0.0, valuation="现金替代"),
            ],
        )
        basket.update(overrides)
        return basket

    def test_note_carries_basis_disclaimer_and_counts(self) -> None:
        note = builder._compose_pcf_note(self._basket(), None)
        self.assertIn("PCF 每日申赎清单", note)
        self.assertIn("2026-12-08", note)
        self.assertIn("占申赎单位净值", note)
        self.assertIn("现金/现金差额", note)
        self.assertIn("1 只必须现金替代证券由现金替代，不计入个股", note)
        self.assertIn("不是基金官方披露持仓", note)

    def test_note_reports_report_reference_for_the_same_etf(self) -> None:
        note = builder._compose_pcf_note(
            self._basket(),
            {"period": "2026Q3", "as_of": "2026-09-30", "row_count": 40, "covered_weight_pct": 28.04},
        )
        self.assertIn("季报口径对照", note)
        self.assertIn("2026Q3", note)
        self.assertIn("披露 40 只、覆盖 28.04%", note)

    def test_stale_fund_note_says_merged_into_unpenetrated(self) -> None:
        note = builder._compose_note(
            {
                "period": "2025Q4",
                "as_of": "2025-12-31",
                "age_days": 342,
                "stale": True,
                "rows": [{"code": "00700", "name": "腾讯控股", "weight_pct": 27.94}],
            }
        )
        self.assertIn("2025Q4", note)
        self.assertIn("距今 342 天", note)
        self.assertIn(f"超过 {builder.STALE_DISCLOSURE_DAYS} 天", note)
        self.assertIn("按披露滞后归入「基金未披露部分」", note)
        self.assertNotIn("单列", note)


# --------------------------------------------------------------------------- divergence logging
class DivergenceTests(unittest.TestCase):
    def test_large_weight_delta_is_reported(self) -> None:
        warnings = builder.report_pcf_divergence(
            [{"code": "AAPL", "weight_pct": 8.93}],
            [{"code": "AAPL", "weight_pct": 8.5}],
        )
        self.assertEqual(warnings, [])
        warnings = builder.report_pcf_divergence(
            [{"code": "AAPL", "weight_pct": 48.93}],
            [{"code": "AAPL", "weight_pct": 8.5}],
        )
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["code"], "AAPL")
        self.assertAlmostEqual(warnings[0]["delta_pp"], 40.43, places=2)

    def test_threshold_governs_the_warning(self) -> None:
        pcf = [{"code": "X", "weight_pct": 50.0}]
        report = [{"code": "X", "weight_pct": 10.0}]
        self.assertEqual(builder.report_pcf_divergence(pcf, report, threshold=41.0), [])
        self.assertEqual(len(builder.report_pcf_divergence(pcf, report, threshold=39.0)), 1)

    def test_codes_only_in_one_layer_are_ignored(self) -> None:
        self.assertEqual(
            builder.report_pcf_divergence(
                [{"code": "AAA", "weight_pct": 99.0}],
                [{"code": "BBB", "weight_pct": 99.0}],
            ),
            [],
        )


# --------------------------------------------------------------------------- ETF detection
class EtfDetectionTests(unittest.TestCase):
    def test_etf_prefixes(self) -> None:
        for code in ("510300", "513300", "513400", "513500", "588000", "159915", "159941"):
            self.assertTrue(builder.is_exchange_traded_etf(code), code)

    def test_non_etf_codes(self) -> None:
        # 519xxx 是沪市场外基金（如 519945 长信富安纯债），500/501 是封闭式/LOF，都没有 PCF
        for code in (
            "012349", "019305", "004043", "519945", "000001",
            "500001", "501050", "GOLD_ICBC", "WMP_23713A", "", None,
        ):
            self.assertFalse(builder.is_exchange_traded_etf(code), code)


# --------------------------------------------------------------------------- fetch layer (stubbed akshare)
class FetchPcfBasketTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cache: dict = {}

    def test_happy_path_populates_rows_and_cache(self) -> None:
        fake = _fake_akshare(
            [_pcf_record("600519", nav=1000.0), _pcf_record("601318", nav=1000.0)],
            [_tx_record("600519", value_cny=400.0), _tx_record("601318", value_cny=600.0)],
        )
        with patch.dict(sys.modules, {"akshare": fake}):
            data = builder.fetch_pcf_basket("510300", self.cache)
        self.assertTrue(data["ok"])
        self.assertEqual(data["source"], "pcf")
        self.assertEqual(data["basis"], "pcf_basket")
        self.assertEqual(data["as_of"], "2026-12-08")
        self.assertEqual(data["security_count"], 2)
        self.assertEqual([row["code"] for row in data["rows"]], ["601318", "600519"])
        self.assertIn("pcf:510300", self.cache)
        self.assertTrue(self.cache["pcf:510300"]["data"]["ok"])

    def test_cache_avoids_a_second_network_call(self) -> None:
        fake = _fake_akshare(
            [_pcf_record("600519", nav=1000.0)],
            [_tx_record("600519", value_cny=1000.0)],
        )
        with patch.dict(sys.modules, {"akshare": fake}):
            first = builder.fetch_pcf_basket("510300", self.cache)
            second = builder.fetch_pcf_basket("510300", self.cache)
        self.assertTrue(first["ok"])
        self.assertTrue(second["ok"])
        self.assertEqual(len(fake.calls), 2)  # 一次 pcf + 一次 tx，第二次命中缓存
        self.assertEqual(first["rows"], second["rows"])

    def test_force_bypasses_the_cache(self) -> None:
        fake = _fake_akshare(
            [_pcf_record("600519", nav=1000.0)],
            [_tx_record("600519", value_cny=1000.0)],
        )
        with patch.dict(sys.modules, {"akshare": fake}):
            builder.fetch_pcf_basket("510300", self.cache)
            builder.fetch_pcf_basket("510300", self.cache, force=True)
        self.assertEqual(len(fake.calls), 4)

    def test_empty_pcf_returns_not_ok(self) -> None:
        fake = _fake_akshare([], [])
        with patch.dict(sys.modules, {"akshare": fake}):
            data = builder.fetch_pcf_basket("510300", self.cache)
        self.assertFalse(data["ok"])
        self.assertEqual(data["reason"], "empty_pcf")

    def test_pcf_exception_returns_not_ok_instead_of_raising(self) -> None:
        with patch.dict(sys.modules, {"akshare": _raising_akshare()}):
            data = builder.fetch_pcf_basket("510300", self.cache)
        self.assertFalse(data["ok"])
        self.assertEqual(data["reason"], "pcf_list_failed")

    def test_quote_exception_is_reported_separately(self) -> None:
        """513500 标普500ETF 就是这种：清单拿得到，境外成分券行情源解析不了。"""
        fake = _fake_akshare([_pcf_record("600519", nav=1000.0)], [_tx_record("600519", value_cny=1.0)])

        def _boom(symbol: str):
            raise RuntimeError("境外证券代码需要对应的行情来源")

        fake.fund_etf_holdings_tx = _boom
        with patch.dict(sys.modules, {"akshare": fake}):
            data = builder.fetch_pcf_basket("510300", self.cache)
        self.assertFalse(data["ok"])
        self.assertEqual(data["reason"], "pcf_quote_failed")

    def test_old_akshare_without_pcf_functions_is_rejected(self) -> None:
        with patch.dict(sys.modules, {"akshare": _legacy_akshare()}):
            data = builder.fetch_pcf_basket("510300", self.cache)
        self.assertFalse(data["ok"])
        self.assertEqual(data["reason"], "akshare_too_old")

    def test_missing_akshare_is_not_fatal(self) -> None:
        with patch.dict(sys.modules, {"akshare": None}):
            data = builder.fetch_pcf_basket("510300", self.cache)
        self.assertFalse(data["ok"])
        self.assertEqual(data["reason"], "akshare_import_failed")

    def test_unpriced_basket_returns_not_ok(self) -> None:
        fake = _fake_akshare([_pcf_record("600519", nav=1000.0)], [])
        with patch.dict(sys.modules, {"akshare": fake}):
            data = builder.fetch_pcf_basket("510300", self.cache)
        self.assertFalse(data["ok"])
        self.assertEqual(data["reason"], "empty_basket")


# --------------------------------------------------------------------------- layer resolution
class ResolveLayerTests(unittest.TestCase):
    _HOLDINGS = {
        "ok": True,
        "period": "2026Q3",
        "as_of": "2026-09-30",
        "age_days": 69,
        "stale": False,
        "rows": [{"code": "600519", "name": "贵州茅台", "weight_pct": 4.24}],
        "note": "2026Q3（截止 2026-09-30，距今 69 天）披露 1 只、合计占净值 4.24%",
    }

    def test_pcf_wins_and_keeps_the_report_as_reference(self) -> None:
        pcf = {
            "ok": True,
            "source": "pcf",
            "basis": "pcf_basket",
            "as_of": "2026-12-08",
            "rows": [{"code": "600519", "name": "贵州茅台", "weight_pct": 4.2379}],
            "security_count": 1,
            "covered_weight_pct": 97.54,
            "cash_weight_pct": 2.46,
            "weight_method": "pcf_nav",
            "cash_substitute_count": 0,
            "cash_substitute_codes": [],
            "note": "stale note from cache",
        }
        layer = builder._resolve_layer("510300", True, pcf, self._HOLDINGS)
        self.assertEqual(layer["source"], "pcf")
        self.assertEqual(layer["basis"], "pcf_basket")
        self.assertEqual(layer["as_of"], "2026-12-08")
        self.assertEqual(layer["rows"], pcf["rows"])
        self.assertFalse(layer["stale"])
        self.assertIsNone(layer["fuller"])
        self.assertEqual(layer["report_reference"]["period"], "2026Q3")
        self.assertAlmostEqual(layer["report_reference"]["covered_weight_pct"], 4.24, places=2)
        # note 由统一函数重算，把季报对照拼进去（不沿用缓存里的旧文案）
        self.assertIn("季报口径对照", layer["note"])
        self.assertNotEqual(layer["note"], pcf["note"])

    def test_failed_pcf_falls_back_to_report(self) -> None:
        layer = builder._resolve_layer("510300", True, {"ok": False, "reason": "pcf_quote_failed"}, self._HOLDINGS)
        self.assertEqual(layer["source"], "report")
        self.assertEqual(layer["basis"], "report_top_holdings")
        self.assertEqual(layer["period"], "2026Q3")
        self.assertAlmostEqual(layer["covered_weight_pct"], 4.24, places=2)
        self.assertIsNone(layer["report_reference"])

    def test_stale_flag_survives_on_the_report_layer_only(self) -> None:
        holdings = dict(self._HOLDINGS, stale=True)
        layer = builder._resolve_layer("012349", False, {"ok": False, "reason": "not_etf"}, holdings)
        self.assertTrue(layer["stale"])
        self.assertEqual(layer["source"], "report")


class CoverageRoundingTests(unittest.TestCase):
    """四档占比必须正好 100.00：前端把它们画成一条堆叠条。"""

    KEYS = {"penetrated_pct", "unpenetrated_pct", "fixed_income_pct", "non_equity_pct"}

    def _assert_exact(self, raw: dict[str, float]) -> dict[str, float]:
        rounded = builder._round_pcts_to_100(raw)
        self.assertEqual(set(rounded), set(raw))
        self.assertAlmostEqual(sum(rounded.values()), 100.0, places=6)
        for key, value in raw.items():
            self.assertLessEqual(abs(rounded[key] - value), 0.011, key)
        return rounded

    def test_live_portfolio_shape_rounds_to_exactly_100(self) -> None:
        rounded = self._assert_exact(
            {
                "penetrated_pct": 18.406765,
                "unpenetrated_pct": 7.0828,
                "fixed_income_pct": 31.2235,
                "non_equity_pct": 43.2834,
            }
        )
        self.assertEqual(rounded["penetrated_pct"], 18.41)

    def test_previous_snapshot_that_used_to_lose_a_cent(self) -> None:
        """PER-BUCKET rounding produced 10.21+15.28+31.22+43.28 = 99.99."""
        self._assert_exact(
            {
                "penetrated_pct": 10.2099,
                "unpenetrated_pct": 15.2827,
                "fixed_income_pct": 31.2235,
                "non_equity_pct": 43.2834,
            }
        )

    def test_already_exact_values_are_untouched(self) -> None:
        rounded = builder._round_pcts_to_100(
            {
                "penetrated_pct": 25.0,
                "unpenetrated_pct": 25.0,
                "fixed_income_pct": 25.0,
                "non_equity_pct": 25.0,
            }
        )
        self.assertEqual(set(rounded.values()), {25.0})


# --------------------------------------------------------------------------- full build() pipeline
def _snapshot() -> dict:
    return {
        "accounts": [
            {
                "account_name": "测试账户",
                "positions": [
                    {"symbol": "510300", "name": "沪深300ETF华泰柏瑞", "market_value_base": 100000.0},
                    {"symbol": "012349", "name": "天弘恒生科技ETF联接C", "market_value_base": 10000.0},
                    {"symbol": "004043", "name": "华夏鼎茂债券C", "market_value_base": 50000.0},
                    {"symbol": "GOLD_ICBC", "name": "GOLD_ICBC", "market_value_base": 40000.0},
                ],
            }
        ]
    }


_METAS = {
    "510300": {"is_fund": True, "name": "沪深300ETF华泰柏瑞"},
    "012349": {"is_fund": True, "name": "天弘恒生科技ETF联接C"},
    "004043": {"is_fund": True, "name": "华夏鼎茂债券C"},
}


def _holdings_by_symbol() -> dict:
    """Report-layer payloads shaped exactly like ``fetch_holdings`` returns them.

    notes are produced by the builder's own composer, so these fixtures also
    pin down the wording (including the stale-disclosure clause).
    """
    payloads = {
        # 季报只披露前十大：2 只、合计 20%
        "510300": {
            "ok": True,
            "period": "2026Q3",
            "as_of": "2026-09-30",
            "age_days": 69,
            "stale": False,
            "rows": [
                {"code": "600519", "name": "贵州茅台", "weight_pct": 12.0},
                {"code": "601318", "name": "中国平安", "weight_pct": 8.0},
            ],
        },
        "012349": {
            "ok": True,
            "period": "2025Q4",
            "as_of": "2025-12-31",
            "age_days": 342,
            "stale": True,
            "rows": [{"code": "00700", "name": "腾讯控股", "weight_pct": 27.94}],
        },
        "004043": {
            "ok": True,
            "period": "",
            "as_of": "",
            "age_days": None,
            "stale": False,
            "rows": [],
            "note": "接口无股票投资明细（纯债/货币等无股票持仓）",
        },
    }
    for entry in payloads.values():
        if entry["rows"]:
            entry["note"] = builder._compose_note(entry)
    return payloads


def _pcf_payload() -> dict:
    return {
        "ok": True,
        "source": "pcf",
        "basis": "pcf_basket",
        "as_of": "2026-12-08",
        "rows": [
            {"code": "600519", "name": "贵州茅台", "weight_pct": 60.0},
            {"code": "601318", "name": "中国平安", "weight_pct": 37.0},
        ],
        "security_count": 2,
        "covered_weight_pct": 97.0,
        "cash_weight_pct": 3.0,
        "weight_method": "pcf_nav",
        "basket_value_cny": 970000.0,
        "nav_cny": 1000000.0,
        "cash_substitute_count": 1,
        "cash_substitute_codes": ["688111"],
        "unpriced_count": 0,
        "note": "PCF 每日申赎清单（2026-12-08，2 只成分券）估算的可申赎篮子",
    }


class BuildPipelineTests(unittest.TestCase):
    def _build(self, *, pcf_ok: bool = True):
        payloads = {code: dict(data, note=dict(data)["note"]) for code, data in _holdings_by_symbol().items()}
        pcf_result = _pcf_payload() if pcf_ok else {"ok": False, "reason": "pcf_quote_failed"}

        def _fund_meta(code, cache):
            return _METAS.get(code, {"is_fund": False, "name": ""})

        def _fetch_holdings(code, cache, force=False):
            return payloads[code]

        with patch.object(builder, "fetch_snapshot", return_value=_snapshot()), \
                patch.object(builder, "fund_meta", side_effect=_fund_meta), \
                patch.object(builder, "fetch_holdings", side_effect=_fetch_holdings), \
                patch.object(builder, "fetch_pcf_basket", return_value=pcf_result), \
                patch.object(builder, "load_cache", return_value={}), \
                patch.object(builder, "save_cache"), \
                patch.object(builder, "time", SimpleNamespace(sleep=lambda *_: None)):
            return builder.build()

    def test_pcf_layer_takes_priority_for_etf(self) -> None:
        result = self._build()
        etf = next(p for p in result["positions"] if p["symbol"] == "510300")
        self.assertEqual(etf["source"], "pcf")
        self.assertEqual(etf["basis"], "pcf_basket")
        self.assertEqual(etf["as_of"], "2026-12-08")
        self.assertEqual(etf["holdings_count"], 2)
        self.assertAlmostEqual(etf["covered_weight_pct"], 97.0, places=2)
        self.assertIn("pcf", etf)
        self.assertEqual(etf["pcf"]["cash_substitute_codes"], ["688111"])
        self.assertEqual(etf["report_reference"]["period"], "2026Q3")
        self.assertIn("季报口径对照", etf["note"])
        # PCF 覆盖 97% → 只有 3% 的这部分基金进未披露
        self.assertAlmostEqual(result["sources"]["pcf_market_value"], 100000.0, places=2)
        self.assertEqual(result["sources"]["pcf_fund_count"], 1)

    def test_pcf_failure_falls_back_to_report_and_records_reason(self) -> None:
        result = self._build(pcf_ok=False)
        etf = next(p for p in result["positions"] if p["symbol"] == "510300")
        self.assertEqual(etf["source"], "report")
        self.assertEqual(etf["basis"], "report_top_holdings")
        self.assertEqual(etf["period"], "2026Q3")
        self.assertAlmostEqual(etf["covered_weight_pct"], 20.0, places=2)
        self.assertEqual(etf["pcf_fallback_reason"], "pcf_quote_failed")
        self.assertNotIn("pcf", etf)

    def test_stale_fund_keeps_its_identity_but_merges_into_unpenetrated(self) -> None:
        result = self._build()
        stale = next(p for p in result["positions"] if p["symbol"] == "012349")
        self.assertEqual(stale["kind"], "stale_disclosure")
        self.assertEqual(stale["period"], "2025Q4")
        self.assertEqual(stale["disclosure_age_days"], 342)
        self.assertIn("2025Q4", stale["note"])
        self.assertIn("按披露滞后归入「基金未披露部分」", stale["note"])
        self.assertEqual(result["stale_disclosure_count"], 1)
        self.assertAlmostEqual(result["stale_disclosure_market_value"], 10000.0, places=2)
        # 不再有独立的滞后桶
        self.assertEqual({b["key"] for b in result["buckets"]}, {"unpenetrated", "fixed_income", "non_equity"})
        # 但它的市值确实并进了未披露：3%（ETF 现金）+ 10000（滞后基金）+ 0（无失败基金）
        unpenetrated = next(b for b in result["buckets"] if b["key"] == "unpenetrated")
        self.assertAlmostEqual(unpenetrated["market_value"], 3000.0 + 10000.0, places=2)
        self.assertEqual(result["coverage"]["stale_disclosure_pct"], 0.0)

    def test_four_aggregate_buckets_add_up_to_100(self) -> None:
        result = self._build()
        coverage = result["coverage"]
        total = (
            coverage["penetrated_pct"]
            + coverage["unpenetrated_pct"]
            + coverage["fixed_income_pct"]
            + coverage["non_equity_pct"]
        )
        # 正好 100.00（堆叠条要填满，不能因各自舍入少 0.01）
        self.assertAlmostEqual(total, 100.0, places=6)
        bucket_total = sum(bucket["market_value"] for bucket in result["buckets"])
        self.assertAlmostEqual(bucket_total + result["penetrated_market_value"], result["total_market_value"], places=1)

    def test_direct_holdings_are_marked_as_own_position(self) -> None:
        result = self._build()
        gold = next(p for p in result["positions"] if p["symbol"] == "GOLD_ICBC")
        self.assertEqual(gold["kind"], "non_equity")
        self.assertEqual(gold["source"], "direct_holding")
        bond = next(p for p in result["positions"] if p["symbol"] == "004043")
        self.assertEqual(bond["kind"], "fixed_income")
        self.assertEqual(bond["source"], "report")


if __name__ == "__main__":
    unittest.main()
