# -*- coding: utf-8 -*-
"""Standard-library tests for the A-share valuation skill.

Run from the skill root:
    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import copy
import json
import math
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
import valuation as v  # noqa: E402


def make_input(methods, *, price=10.0, shares=2.0, **meta_extra):
    meta = {
        "stock_code": "600000",
        "stock_name": "单元测试公司",
        "as_of": "2026-12-29",
        "current_price": price,
        "total_shares": shares,
        "data_sources": [
            {"item": "测试数据", "source": "单元测试合成数据", "date": "2026-12-29"}
        ],
    }
    meta.update(meta_extra)
    return {"meta": meta, "methods": methods}


def relative(**overrides):
    base = {
        "id": "rel",
        "type": "relative",
        "kind": "pe",
        "label": "测试相对估值",
        "weight": 1.0,
        "metric": 10.0,
        "multiple": {"low": 1.5, "mid": 2.0, "high": 2.5},
        "shares": 2.0,
    }
    base.update(overrides)
    return base


def bridge():
    return {
        "debt": 50.0,
        "cash": 20.0,
        "minority_interest": 5.0,
        "preferred_stock": 0.0,
    }


class ValidationTests(unittest.TestCase):
    def test_bool_is_not_a_number(self):
        data = make_input([relative(multiple={"low": True, "mid": 2, "high": 3})])
        with self.assertRaisesRegex(v.ValuationError, "必须是数字"):
            v.valuate(data)

    def test_string_number_is_rejected(self):
        data = make_input([relative(metric="10")])
        with self.assertRaisesRegex(v.ValuationError, "不能是字符串"):
            v.valuate(data)

    def test_nan_is_rejected(self):
        data = make_input([relative(metric=float("nan"))])
        with self.assertRaisesRegex(v.ValuationError, "有限数字"):
            v.valuate(data)

    def test_unknown_field_is_rejected(self):
        data = make_input([relative(mulitple={"low": 1, "mid": 2, "high": 3})])
        with self.assertRaisesRegex(v.ValuationError, "未知字段"):
            v.valuate(data)

    def test_stock_code_must_be_six_digits(self):
        data = make_input([relative()])
        data["meta"]["stock_code"] = "SH600000"
        with self.assertRaisesRegex(v.ValuationError, "6 位数字"):
            v.valuate(data)

    def test_bad_date_is_rejected(self):
        data = make_input([relative()], as_of="2026-13-40")
        with self.assertRaisesRegex(v.ValuationError, "YYYY-MM-DD"):
            v.valuate(data)

    def test_duplicate_method_ids_are_rejected(self):
        data = make_input([relative(), relative()])
        with self.assertRaisesRegex(v.ValuationError, "重复"):
            v.valuate(data)

    def test_negative_weight_is_rejected(self):
        data = make_input([relative(weight=-0.1)])
        with self.assertRaisesRegex(v.ValuationError, "不能小于 0"):
            v.valuate(data)

    def test_negative_pe_metric_is_rejected(self):
        data = make_input([relative(metric=-3.0)])
        with self.assertRaisesRegex(v.ValuationError, "必须大于 0"):
            v.valuate(data)

    def test_multiple_order_must_be_ascending(self):
        data = make_input([relative(multiple={"low": 3, "mid": 2, "high": 1})])
        with self.assertRaisesRegex(v.ValuationError, "low ≤ mid ≤ high"):
            v.valuate(data)

    def test_missing_meta_source_is_warning_not_crash(self):
        data = make_input([relative()])
        data["meta"].pop("data_sources")
        result = v.valuate(data)
        self.assertTrue(any("data_sources" in w for w in result["warnings"]))


class CurrentSnapshotTests(unittest.TestCase):
    def test_current_multiples(self):
        data = make_input([relative()], price=10.0, shares=2.0)
        data["current"] = {
            "market_cap": 20.0,
            "net_profit_parent_ttm": 1.0,
            "net_profit_parent_ttm_adjusted": 0.8,
            "revenue_ttm": 10.0,
            "book_equity_parent_ordinary": 8.0,
            "dividends_ttm": 0.4,
        }
        result = v.valuate(data)
        snap = result["current"]
        self.assertAlmostEqual(snap["pe_ttm"], 20.0)
        self.assertAlmostEqual(snap["pe_adjusted_ttm"], 25.0)
        self.assertAlmostEqual(snap["pb"], 2.5)
        self.assertAlmostEqual(snap["ps_ttm"], 2.0)
        self.assertAlmostEqual(snap["dividend_yield_pct"], 2.0)
        self.assertFalse(any("差异超过5%" in w for w in result["warnings"]))

    def test_loss_makes_pe_not_applicable(self):
        data = make_input([relative()])
        data["current"] = {"market_cap": 20.0, "net_profit_parent_ttm": -1.0}
        result = v.valuate(data)
        self.assertIsNone(result["current"]["pe_ttm"])
        self.assertTrue(any("PE" in note and "不计算" in note for note in result["current"]["notes"]))

    def test_market_cap_mismatch_warns_about_share_classes(self):
        data = make_input([relative()], price=10.0, shares=2.0)
        data["current"] = {"market_cap": 24.0, "net_profit_parent_ttm": 1.0}
        result = v.valuate(data)
        self.assertTrue(any("多类别股份" in w for w in result["warnings"]))

    def test_missing_current_is_allowed(self):
        result = v.valuate(make_input([relative()]))
        self.assertIsNone(result["current"])
        self.assertIn("未提供当前估值快照", v.render_markdown(result))


class RelativeTests(unittest.TestCase):
    def test_pe(self):
        data = make_input([relative(kind="pe", metric=10.0, shares=2.0, multiple={"low": 1.5, "mid": 2.0, "high": 2.5})])
        method = v.valuate(data)["methods"][0]
        # 1.5 * 10 / 2 = 7.5, etc.
        self.assertAlmostEqual(method["low"], 7.5)
        self.assertAlmostEqual(method["mid"], 10.0)
        self.assertAlmostEqual(method["high"], 12.5)

    def test_pb(self):
        data = make_input([relative(kind="pb", metric=20.0, shares=2.0, multiple={"low": 1.0, "mid": 2.0, "high": 3.0})])
        method = v.valuate(data)["methods"][0]
        self.assertAlmostEqual(method["low"], 10.0)
        self.assertAlmostEqual(method["mid"], 20.0)
        self.assertAlmostEqual(method["high"], 30.0)

    def test_ps(self):
        data = make_input([relative(kind="ps", metric=40.0, shares=4.0, multiple={"low": 0.5, "mid": 1.0, "high": 1.5})])
        method = v.valuate(data)["methods"][0]
        self.assertAlmostEqual(method["low"], 5.0)
        self.assertAlmostEqual(method["mid"], 10.0)
        self.assertAlmostEqual(method["high"], 15.0)

    def test_peg_converts_percent_growth_to_implied_pe(self):
        data = make_input(
            [
                relative(
                    kind="peg",
                    metric=10.0,
                    shares=10.0,
                    growth_rate_pct=20.0,
                    multiple={"low": 0.8, "mid": 1.0, "high": 1.2},
                )
            ]
        )
        method = v.valuate(data)["methods"][0]
        self.assertAlmostEqual(method["details"]["implied_pe"]["mid"], 20.0)
        self.assertAlmostEqual(method["low"], 16.0)
        self.assertAlmostEqual(method["mid"], 20.0)
        self.assertAlmostEqual(method["high"], 24.0)

    def test_peg_rejects_zero_or_negative_growth(self):
        for growth in (0.0, -5.0):
            data = make_input(
                [relative(kind="peg", growth_rate_pct=growth, multiple={"low": 1, "mid": 1, "high": 1})]
            )
            with self.assertRaisesRegex(v.ValuationError, "growth_rate_pct"):
                v.valuate(data)

    def test_ev_ebitda_bridge(self):
        data = make_input(
            [
                relative(
                    kind="ev_ebitda",
                    metric=30.0,
                    shares=10.0,
                    multiple={"low": 8.0, "mid": 10.0, "high": 12.0},
                    bridge={
                        "debt": 100.0,
                        "cash": 50.0,
                        "minority_interest": 10.0,
                        "preferred_stock": 5.0,
                    },
                )
            ]
        )
        method = v.valuate(data)["methods"][0]
        # EV = 240 / 300 / 360; equity = EV - 100 + 50 - 10 - 5 = EV - 65.
        self.assertAlmostEqual(method["details"]["net_claim_deduction"], 65.0)
        self.assertAlmostEqual(method["low"], 17.5)
        self.assertAlmostEqual(method["mid"], 23.5)
        self.assertAlmostEqual(method["high"], 29.5)

    def test_ev_ebitda_requires_bridge(self):
        data = make_input([relative(kind="ev_ebitda", metric=30.0, shares=10.0)])
        with self.assertRaisesRegex(v.ValuationError, "bridge"):
            v.valuate(data)

    def test_ev_bridge_missing_field_is_rejected(self):
        b = bridge()
        b.pop("minority_interest")
        data = make_input([relative(kind="ev_ebitda", metric=30.0, shares=10.0, bridge=b)])
        with self.assertRaisesRegex(v.ValuationError, "minority_interest"):
            v.valuate(data)

    def test_dividend_yield_orders_price_inversely_to_yield(self):
        data = make_input(
            [
                {
                    "id": "dy",
                    "type": "relative",
                    "kind": "dividend_yield",
                    "weight": 1.0,
                    "metric": 1.2,
                    "yield_pct": {"low": 2.5, "mid": 3.0, "high": 3.5},
                }
            ]
        )
        method = v.valuate(data)["methods"][0]
        self.assertAlmostEqual(method["high"], 48.0)  # 1.2 / 2.5%
        self.assertAlmostEqual(method["mid"], 40.0)  # 1.2 / 3.0%
        self.assertAlmostEqual(method["low"], 1.2 / 0.035, places=5)
        self.assertLess(method["low"], method["mid"])
        self.assertLess(method["mid"], method["high"])

    def test_relative_uses_meta_total_shares_by_default(self):
        item = relative(shares=2.0)
        item.pop("shares")
        result = v.valuate(make_input([item], shares=4.0))
        self.assertAlmostEqual(result["methods"][0]["mid"], 5.0)

    def test_relative_unknown_kind(self):
        data = make_input([relative(kind="ev_sales")])
        with self.assertRaisesRegex(v.ValuationError, "必须是 pe"):
            v.valuate(data)


class DcfTests(unittest.TestCase):
    def method(self, **overrides):
        base = {
            "id": "dcf",
            "type": "dcf",
            "weight": 1.0,
            "wacc": 0.10,
            "terminal_growth": 0.02,
            "bridge": bridge(),
            "shares": 2.0,
            "base_scenario": "基准",
            "scenarios": [{"name": "基准", "fcff": [100.0, 110.0, 120.0]}],
        }
        base.update(overrides)
        return base

    @staticmethod
    def expected(flows, wacc, growth, shares=2.0):
        pv = sum(cf / (1 + wacc) ** (i + 1) for i, cf in enumerate(flows))
        tv = flows[-1] * (1 + growth) / (wacc - growth)
        ev = pv + tv / (1 + wacc) ** len(flows)
        equity = ev - 50.0 + 20.0 - 5.0
        return equity / shares, ev, tv

    def test_dcf_value_matches_closed_form(self):
        result = v.valuate(make_input([self.method()]))
        method = result["methods"][0]
        price, ev, tv = self.expected([100.0, 110.0, 120.0], 0.10, 0.02)
        self.assertAlmostEqual(method["mid"], price, places=5)
        details = method["details"]["scenarios"][0]
        self.assertAlmostEqual(details["enterprise_value"], ev, places=4)
        self.assertAlmostEqual(details["terminal_value"], tv, places=4)
        self.assertAlmostEqual(details["equity_value"], ev - 35.0, places=4)

    def test_dcf_defaults_to_meta_total_shares(self):
        method = self.method()
        method.pop("shares")
        result = v.valuate(make_input([method], shares=4.0))
        price, _, _ = self.expected([100.0, 110.0, 120.0], 0.10, 0.02, shares=4.0)
        self.assertAlmostEqual(result["methods"][0]["mid"], price, places=5)

    def test_dcf_scenarios_use_base_for_mid(self):
        method = self.method(
            wacc=0.09,
            terminal_growth=0.025,
            base_scenario="中性",
            scenarios=[
                {"name": "悲观", "fcff": [60.0, 62.0, 65.0], "wacc": 0.10, "terminal_growth": 0.01},
                {"name": "中性", "fcff": [70.0, 75.0, 80.0]},
                {"name": "乐观", "fcff": [80.0, 88.0, 96.0], "wacc": 0.085, "terminal_growth": 0.03},
            ],
        )
        result = v.valuate(make_input([method]))
        m = result["methods"][0]
        prices = [s["per_share"] for s in m["details"]["scenarios"]]
        self.assertAlmostEqual(m["low"], min(prices), places=5)
        self.assertAlmostEqual(m["high"], max(prices), places=5)
        self.assertEqual(m["details"]["base_scenario"], "中性")
        self.assertAlmostEqual(m["mid"], self.expected([70.0, 75.0, 80.0], 0.09, 0.025)[0], places=5)
        self.assertLess(prices[0], prices[1])
        self.assertLess(prices[1], prices[2])

    def test_dcf_multiple_scenarios_require_explicit_base(self):
        method = self.method(
            scenarios=[
                {"name": "悲观", "fcff": [1.0, 2.0, 3.0]},
                {"name": "乐观", "fcff": [2.0, 3.0, 4.0]},
            ]
        )
        method.pop("base_scenario")
        with self.assertRaisesRegex(v.ValuationError, "必须显式指定基准情景"):
            v.valuate(make_input([method]))

    def test_dcf_unknown_base_is_rejected(self):
        method = self.method(base_scenario="不存在")
        with self.assertRaisesRegex(v.ValuationError, "找不到情景"):
            v.valuate(make_input([method]))

    def test_terminal_growth_must_be_below_wacc(self):
        method = self.method(wacc=0.05, terminal_growth=0.05)
        with self.assertRaisesRegex(v.ValuationError, "必须小于 WACC"):
            v.valuate(make_input([method]))

    def test_negative_terminal_fcff_is_rejected(self):
        method = self.method(scenarios=[{"name": "基准", "fcff": [10.0, 5.0, -1.0]}])
        with self.assertRaisesRegex(v.ValuationError, "必须大于 0"):
            v.valuate(make_input([method]))

    def test_scenario_lengths_must_match(self):
        method = self.method(
            scenarios=[
                {"name": "悲观", "fcff": [1.0, 2.0]},
                {"name": "中性", "fcff": [1.0, 2.0, 3.0]},
            ]
        )
        with self.assertRaisesRegex(v.ValuationError, "预测年数必须一致"):
            v.valuate(make_input([method]))

    def test_sensitivity_matrix_shape_and_center(self):
        result = v.valuate(make_input([self.method()]))
        m = result["methods"][0]
        sens = m["details"]["sensitivity"]
        self.assertEqual(len(sens["price_matrix"]), 3)
        self.assertTrue(all(len(row) == 3 for row in sens["price_matrix"]))
        self.assertAlmostEqual(sens["price_matrix"][1][1], m["mid"], places=5)

    def test_high_terminal_share_warns(self):
        method = self.method(
            wacc=0.10,
            terminal_growth=0.04,
            scenarios=[{"name": "基准", "fcff": [1.0, 0.1, 1.0]}],
        )
        result = v.valuate(make_input([method]))
        self.assertTrue(any("终值现值" in w for w in result["warnings"]))


class DdmTests(unittest.TestCase):
    def method(self, **overrides):
        base = {
            "id": "ddm",
            "type": "ddm",
            "weight": 1.0,
            "dps0": 2.0,
            "cost_of_equity": 0.10,
            "high_growth": 0.08,
            "high_growth_years": 3,
            "terminal_growth": 0.03,
            "base_scenario": "中性",
            "scenarios": [{"name": "中性"}],
        }
        base.update(overrides)
        return base

    @staticmethod
    def expected(dps0=2.0, ke=0.10, g1=0.08, years=3, g2=0.03):
        pv = 0.0
        dps = dps0
        for t in range(1, years + 1):
            dps *= 1 + g1
            pv += dps / (1 + ke) ** t
        tv = dps * (1 + g2) / (ke - g2)
        return pv + tv / (1 + ke) ** years

    def test_ddm_matches_closed_form(self):
        result = v.valuate(make_input([self.method()]))
        m = result["methods"][0]
        self.assertAlmostEqual(m["mid"], self.expected(), places=5)
        details = m["details"]["scenarios"][0]
        self.assertEqual(details["high_growth_years"], 3)
        self.assertEqual(len(details["schedule"]), 3)

    def test_ddm_scenario_overrides_take_effect(self):
        method = self.method(
            scenarios=[
                {"name": "悲观", "high_growth": 0.02, "terminal_growth": 0.01},
                {"name": "中性"},
                {"name": "乐观", "cost_of_equity": 0.085, "high_growth": 0.12, "terminal_growth": 0.035},
            ]
        )
        result = v.valuate(make_input([method]))
        m = result["methods"][0]
        values = {s["name"]: s["per_share"] for s in m["details"]["scenarios"]}
        self.assertAlmostEqual(values["悲观"], self.expected(g1=0.02, g2=0.01), places=5)
        self.assertAlmostEqual(values["中性"], self.expected(), places=5)
        self.assertAlmostEqual(values["乐观"], self.expected(ke=0.085, g1=0.12, g2=0.035), places=5)
        self.assertAlmostEqual(m["mid"], values["中性"], places=5)
        self.assertAlmostEqual(m["low"], min(values.values()), places=5)
        self.assertAlmostEqual(m["high"], max(values.values()), places=5)
        self.assertEqual(len(set(values.values())), 3)

    def test_zero_high_growth_years_reduces_to_gordon(self):
        method = self.method(high_growth_years=0)
        result = v.valuate(make_input([method]))
        expected = 2.0 * 1.03 / (0.10 - 0.03)
        self.assertAlmostEqual(result["methods"][0]["mid"], expected, places=5)

    def test_ke_must_exceed_terminal_growth(self):
        method = self.method(cost_of_equity=0.03, terminal_growth=0.03)
        with self.assertRaisesRegex(v.ValuationError, "必须小于股权成本"):
            v.valuate(make_input([method]))

    def test_scenario_override_cannot_break_ke_constraint(self):
        method = self.method(scenarios=[{"name": "中性", "terminal_growth": 0.11}])
        with self.assertRaisesRegex(v.ValuationError, "必须小于股权成本"):
            v.valuate(make_input([method]))

    def test_years_must_be_integer(self):
        method = self.method(high_growth_years=3.5)
        with self.assertRaisesRegex(v.ValuationError, "必须是整数"):
            v.valuate(make_input([method]))

    def test_zero_dps_is_rejected(self):
        method = self.method(dps0=0.0)
        with self.assertRaisesRegex(v.ValuationError, "必须大于 0"):
            v.valuate(make_input([method]))


class RimTests(unittest.TestCase):
    def method(self, **overrides):
        base = {
            "id": "rim",
            "type": "rim",
            "weight": 1.0,
            "book_value_per_share": 10.0,
            "cost_of_equity": 0.10,
            "roe_forecast": [0.15, 0.14],
            "payout_ratio": 0.4,
            "terminal_growth": None,
            "base_scenario": "中性",
            "scenarios": [{"name": "中性"}],
        }
        base.update(overrides)
        return base

    @staticmethod
    def expected(bvps=10.0, ke=0.10, roe=(0.15, 0.14), payout=0.4, terminal=None):
        book = bvps
        pv = 0.0
        last_ri = 0.0
        for t, r in enumerate(roe, start=1):
            eps = book * r
            ri = eps - ke * book
            last_ri = ri
            pv += ri / (1 + ke) ** t
            book = book + eps - eps * payout
        tv = 0.0 if terminal is None else last_ri * (1 + terminal) / (ke - terminal)
        return bvps + pv + tv / (1 + ke) ** len(roe)

    def test_rim_zero_terminal_matches(self):
        result = v.valuate(make_input([self.method()]))
        m = result["methods"][0]
        self.assertAlmostEqual(m["mid"], self.expected(), places=5)
        sc = m["details"]["scenarios"][0]
        self.assertEqual(sc["pv_terminal"], 0.0)
        self.assertEqual(len(sc["schedule"]), 2)
        # EPS = 10 * 15% = 1.5, DPS = 1.5 * 40% = 0.6, ending book = 10.9.
        self.assertAlmostEqual(sc["schedule"][0]["ending_book"], 10.9, places=5)

    def test_rim_persistent_terminal_matches(self):
        method = self.method(terminal_growth=0.02)
        result = v.valuate(make_input([method]))
        m = result["methods"][0]
        self.assertAlmostEqual(m["mid"], self.expected(terminal=0.02), places=5)
        self.assertGreater(m["details"]["scenarios"][0]["pv_terminal"], 0)

    def test_rim_scenario_overrides_and_arrays(self):
        method = self.method(
            roe_forecast=[0.15, 0.14, 0.13],
            payout_ratio=[0.4, 0.4, 0.35],
            scenarios=[
                {"name": "悲观", "roe_forecast": [0.08, 0.08, 0.08], "terminal_growth": 0.0},
                {"name": "中性"},
                {"name": "乐观", "cost_of_equity": 0.09, "terminal_growth": 0.02},
            ],
        )
        result = v.valuate(make_input([method]))
        m = result["methods"][0]
        values = {s["name"]: s for s in m["details"]["scenarios"]}
        self.assertEqual(values["悲观"]["terminal_growth"], 0.0)
        self.assertIsNone(values["中性"]["terminal_growth"])
        self.assertAlmostEqual(values["中性"]["per_share"], self.expected(roe=(0.15, 0.14, 0.13), payout=0.4, terminal=None), places=4)
        # A changing payout vector is honored in the base schedule.
        self.assertEqual(values["中性"]["payout_ratio"], [0.4, 0.4, 0.35])
        self.assertEqual(len(set(s["per_share"] for s in values.values())), 3)

    def test_scalar_payout_broadcasts_to_scenario_with_new_roe_horizon(self):
        method = self.method(
            payout_ratio=0.4,
            scenarios=[
                {"name": "基准"},
                {"name": "延长", "roe_forecast": [0.15, 0.14, 0.13]},
            ],
            base_scenario="基准",
        )
        result = v.valuate(make_input([method]))
        scenarios = {s["name"]: s for s in result["methods"][0]["details"]["scenarios"]}
        self.assertEqual(scenarios["延长"]["payout_ratio"], [0.4, 0.4, 0.4])
        self.assertAlmostEqual(
            scenarios["延长"]["per_share"], self.expected(roe=(0.15, 0.14, 0.13)), places=4
        )

    def test_negative_roe_earnings_cannot_force_negative_book_value_validation(self):
        # With ROE < -100%, retained losses can wipe out opening book value.
        method = self.method(roe_forecast=[-1.2], payout_ratio=0.0)
        with self.assertRaisesRegex(v.ValuationError, "每股净资产 ≤ 0"):
            v.valuate(make_input([method]))

    def test_payout_list_length_mismatch(self):
        method = self.method(payout_ratio=[0.4])
        with self.assertRaisesRegex(v.ValuationError, "数组长度必须与 roe_forecast 一致"):
            v.valuate(make_input([method]))

    def test_payout_over_one_is_rejected(self):
        method = self.method(payout_ratio=1.2)
        with self.assertRaisesRegex(v.ValuationError, "payout_ratio"):
            v.valuate(make_input([method]))

    def test_rim_terminal_growth_below_ke(self):
        method = self.method(terminal_growth=0.10)
        with self.assertRaisesRegex(v.ValuationError, "必须小于股权成本"):
            v.valuate(make_input([method]))

    def test_rim_conservative_terminal_warning(self):
        method = self.method(roe_forecast=[0.15, 0.14], terminal_growth=None)
        result = v.valuate(make_input([method]))
        self.assertTrue(any("偏保守" in w for w in result["warnings"]))


class CompositeTests(unittest.TestCase):
    def test_weighted_range_and_normalization(self):
        a = relative(id="a", label="A", metric=10.0, shares=1.0, multiple={"low": 1, "mid": 2, "high": 3}, weight=1.0)
        b = relative(id="b", label="B", metric=100.0, shares=1.0, multiple={"low": 1, "mid": 2, "high": 3}, weight=3.0)
        result = v.valuate(
            make_input([a, b], price=100.0, shares=1.0, margin_of_safety_rates=[0.2, 0.3])
        )
        comp = result["composite"]
        self.assertAlmostEqual(comp["low"], 77.5)
        self.assertAlmostEqual(comp["mid"], 155.0)
        self.assertAlmostEqual(comp["high"], 232.5)
        self.assertAlmostEqual(comp["mid_upside_pct"], 55.0)
        self.assertEqual(comp["position"], "位于模型区间内")
        self.assertEqual([w["normalized_weight_pct"] for w in comp["weights"]], [25.0, 75.0])
        self.assertAlmostEqual(comp["margin_of_safety"][0]["price_from_mid"], 124.0)
        self.assertAlmostEqual(comp["margin_of_safety"][1]["price_from_mid"], 108.5)
        # Midpoint dispersion is 10x and must trigger the cross-check warning.
        self.assertTrue(any("差异超过2倍" in w for w in result["warnings"]))

    def test_zero_weight_methods_are_excluded(self):
        a = relative(id="a", label="A", weight=1.0)
        b = relative(id="b", label="B", metric=1000.0, weight=0.0)
        comp = v.valuate(make_input([a, b]))["composite"]
        self.assertEqual(len(comp["weights"]), 1)
        self.assertEqual(comp["weights"][0]["id"], "a")
        self.assertAlmostEqual(comp["weights"][0]["normalized_weight_pct"], 100.0)

    def test_no_positive_weights_gives_no_composite_warning(self):
        result = v.valuate(make_input([relative(weight=0.0)]))
        self.assertIsNone(result["composite"])
        self.assertTrue(any("没有任何方法设置正权重" in w for w in result["warnings"]))

    def test_position_above_and_below_range(self):
        low_price = make_input([relative()], price=1.0)
        high_price = make_input([relative()], price=1000.0)
        self.assertEqual(v.valuate(low_price)["composite"]["position"], "低于模型区间下沿")
        self.assertEqual(v.valuate(high_price)["composite"]["position"], "高于模型区间上沿")


class EndToEndTests(unittest.TestCase):
    def test_example_runs_through_cli(self):
        example = ROOT / "assets" / "example-input.json"
        with tempfile.TemporaryDirectory() as tmp:
            json_out = Path(tmp) / "nested" / "result.json"
            md_out = Path(tmp) / "nested" / "worksheet.md"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS / "valuation.py"),
                    str(example),
                    "--json-out",
                    str(json_out),
                    "--output",
                    str(md_out),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(json_out.exists())
            self.assertTrue(md_out.exists())
            result = json.loads(json_out.read_text(encoding="utf-8"))
            markdown = md_out.read_text(encoding="utf-8")
        self.assertEqual(len(result["methods"]), 9)
        self.assertEqual(result["meta"]["stock_code"], "000000")
        self.assertAlmostEqual(result["composite"]["mid"], 107.595014, places=4)
        self.assertEqual(result["methods"][-1]["id"], "rim")
        self.assertEqual(result["methods"][-1]["weight"], 0.15)
        self.assertEqual(result["warnings"], [])
        for kind in ("pe", "pb", "ps", "peg", "ev_ebitda", "dividend_yield"):
            self.assertIn(kind, {m.get("kind") for m in result["methods"] if m["type"] == "relative"})
        self.assertIn("# A股估值计算底稿｜示例制造（虚构）（000000）", markdown)
        self.assertIn("### 3.9 剩余收益 RIM", markdown)
        self.assertIn("基准情景单因素敏感性", markdown)
        self.assertIn("模型综合区间：89.11–125.42 元/股", markdown)
        self.assertIn("不是投资建议", markdown)

    def test_cli_invalid_input_returns_exit_code_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text(json.dumps({"meta": {}}), encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS / "valuation.py"), str(bad)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn("估值输入错误", proc.stderr)

    def test_cli_nan_constant_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "nan.json"
            bad.write_text('{"meta": {"current_price": NaN}}', encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS / "valuation.py"), str(bad)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn("NaN", proc.stderr)


if __name__ == "__main__":
    unittest.main()
