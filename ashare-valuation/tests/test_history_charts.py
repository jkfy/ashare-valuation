# -*- coding: utf-8 -*-
"""Tests for the offline eight-year history-chart renderer.

Run from the skill root:
    python -m unittest discover -s tests -v

All numeric fixtures in this file are synthetic and exist only for testing.
The renderer itself requires matplotlib; the core valuation calculator does
not depend on this module.
"""

from __future__ import annotations

import copy
import json
import math
import struct
import subprocess
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
import history_charts as hc  # noqa: E402


EXAMPLE = ROOT / "assets" / "chart-example-input.json"
AS_OF = date(2026, 9, 30)
CUTOFF = date(2018, 9, 30)


def weekly_dates(start: date, end: date) -> list[date]:
    dates: list[date] = []
    current = start
    while current.weekday() != 4:
        current += timedelta(days=1)
    while current <= end:
        dates.append(current)
        current += timedelta(days=7)
    if dates and dates[-1] != end:
        dates.append(end)
    return dates


def base_data() -> dict:
    return {
        "meta": {
            "stock_code": "600001",
            "stock_name": "单元测试虚构公司",
            "as_of": AS_OF.isoformat(),
            "source_note": "单元测试合成数据，非真实数据",
            "note": "仅用于脚本测试。",
        },
        "price_performance": {
            "price": {
                "label": "未复权收盘价",
                "unit": "元/股",
                "points": [
                    {"date": "2018-10-05", "value": 10.0},
                    {"date": "2026-09-30", "value": 12.0},
                ],
            },
            "performance": {
                "label": "TTM 总营收",
                "unit": "亿元",
                "bars": [
                    {"period": "2018Q4", "date": "2018-12-31", "value": 70.0},
                    {"period": "2026Q3", "date": "2026-09-30", "value": 120.0},
                ],
            },
        },
        "pe_band": {
            "label": "滚动市盈率（TTM）",
            "unit": "倍",
            "points": [
                {"date": "2026-09-25", "value": 10.0},
                {"date": "2026-09-28", "value": 12.0},
                {"date": "2026-09-29", "value": 14.0},
                {"date": "2026-09-30", "value": 16.0},
            ],
        },
    }


def pe_points(values: list[float | None], start: date = date(2026, 9, 21)) -> list[dict]:
    return [
        {"date": (start + timedelta(days=index)).isoformat(), "value": value}
        for index, value in enumerate(values)
    ]


class WindowAndSchemaTests(unittest.TestCase):
    def test_eight_year_cutoff_is_exclusive_and_handles_leap_day(self):
        self.assertEqual(hc._eight_year_cutoff(date(2026, 9, 30)), CUTOFF)
        self.assertEqual(hc._eight_year_cutoff(date(2024, 2, 29)), date(2016, 2, 29))
        self.assertEqual(hc._eight_year_cutoff(date(2028, 2, 29)), date(2020, 2, 29))
        self.assertEqual(hc._eight_year_cutoff(date(2027, 2, 28)), date(2019, 2, 28))

    def test_price_and_bars_trim_to_latest_eight_years(self):
        data = base_data()
        data["price_performance"]["price"]["points"] = [
            {"date": "2015-09-30", "value": 5.0},
            {"date": "2018-09-30", "value": 9.0},  # exactly the exclusive cutoff
            {"date": "2018-10-05", "value": 10.0},
            {"date": "2026-09-30", "value": 12.0},
        ]
        data["price_performance"]["performance"]["bars"] = [
            {"period": "2018Q2", "date": "2018-06-30", "value": 60.0},
            {"period": "2018Q3", "date": "2018-09-30", "value": 65.0},  # cutoff
            {"period": "2018Q4", "date": "2018-12-31", "value": 70.0},
            {"period": "2026Q3", "date": "2026-09-30", "value": 120.0},
        ]
        prepared = hc.prepare_price_performance(data)
        self.assertEqual(
            [row["date"].isoformat() for row in prepared["price"]],
            ["2018-10-05", "2026-09-30"],
        )
        self.assertEqual(
            [row["period"] for row in prepared["bars"]], ["2018Q4", "2026Q3"]
        )
        self.assertEqual(prepared["warnings"], [])

    def test_history_shorter_than_eight_years_keeps_all_available_observations(self):
        data = base_data()
        dates = weekly_dates(date(2021, 1, 1), AS_OF)
        data["price_performance"]["price"]["points"] = [
            {"date": day.isoformat(), "value": 20.0 + index * 0.01}
            for index, day in enumerate(dates)
        ]
        data["price_performance"]["performance"]["bars"] = [
            {"period": f"{year}Q1", "date": f"{year}-03-31", "value": 80.0 + year - 2021}
            for year in range(2021, 2027)
            if date(year, 3, 31) <= AS_OF
        ]
        data["pe_band"]["points"] = [
            {"date": day.isoformat(), "value": 15.0 + (index % 5)}
            for index, day in enumerate(weekly_dates(date(2021, 1, 1), AS_OF))
        ]

        price_prepared = hc.prepare_price_performance(data)
        pe_prepared = hc.prepare_pe_band(data)
        self.assertEqual(len(price_prepared["price"]), len(dates))
        self.assertEqual(price_prepared["price"][0]["date"], dates[0])
        self.assertEqual(len(price_prepared["bars"]), 6)
        self.assertEqual(pe_prepared["valid_count"], len(pe_prepared["points"]))
        self.assertTrue(any("股价可用历史不足8年" in w for w in price_prepared["warnings"]))
        self.assertTrue(any("业绩柱可用历史不足8年" in w for w in price_prepared["warnings"]))
        self.assertTrue(any("滚动市盈率可用历史不足8年" in w for w in pe_prepared["warnings"]))

    def test_full_eight_year_weekly_history_is_not_mislabelled_short(self):
        # 2026-09-30 minus eight years is a Sunday; the first trading week is
        # legitimately five days later.  Quarter-end bars start at 2018Q4.
        data = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        price = hc.prepare_price_performance(data)
        pe = hc.prepare_pe_band(data)
        self.assertEqual(len(price["bars"]), 32)
        self.assertEqual(price["bars"][0]["period"], "2018Q4")
        self.assertEqual(price["bars"][-1]["period"], "2026Q3")
        self.assertEqual(len(price["price"]), 418)
        self.assertEqual(price["warnings"], [])
        self.assertEqual(pe["warnings"], [])
        self.assertEqual(pe["valid_count"], 418)

    def test_future_observation_is_rejected(self):
        data = base_data()
        data["price_performance"]["price"]["points"].append(
            {"date": "2026-10-01", "value": 13.0}
        )
        with self.assertRaisesRegex(hc.ChartError, "晚于 meta.as_of"):
            hc.prepare_price_performance(data)

    def test_duplicate_dates_are_rejected(self):
        data = base_data()
        data["pe_band"]["points"].append({"date": "2026-09-30", "value": 15.0})
        with self.assertRaisesRegex(hc.ChartError, "日期重复"):
            hc.prepare_pe_band(data)

    def test_unsorted_points_are_sorted_and_latest_is_chronological(self):
        data = base_data()
        data["pe_band"]["points"] = list(reversed(pe_points([10.0, 12.0, 14.0, 16.0])))
        prepared = hc.prepare_pe_band(data)
        self.assertEqual(prepared["latest_date"], date(2026, 9, 24))
        self.assertEqual(prepared["latest_pe"], 16.0)
        self.assertEqual([row["value"] for row in prepared["points"]], [10.0, 12.0, 14.0, 16.0])

    def test_invalid_stock_code(self):
        data = base_data()
        data["meta"]["stock_code"] = "60001"
        with self.assertRaisesRegex(hc.ChartError, "6 位数字"):
            hc.prepare_price_performance(data)

    def test_source_note_is_required(self):
        data = base_data()
        del data["meta"]["source_note"]
        with self.assertRaisesRegex(hc.ChartError, "缺少字段 source_note"):
            hc.prepare_price_performance(data)

    def test_unknown_fields_are_rejected(self):
        data = base_data()
        data["pe_band"]["point"] = []
        with self.assertRaisesRegex(hc.ChartError, "未知字段 point"):
            hc.prepare_pe_band(data)

    def test_bool_is_not_a_number(self):
        data = base_data()
        data["pe_band"]["points"][0]["value"] = True
        with self.assertRaisesRegex(hc.ChartError, "必须是数字"):
            hc.prepare_pe_band(data)

    def test_nonpositive_price_is_rejected(self):
        data = base_data()
        data["price_performance"]["price"]["points"][0]["value"] = 0
        with self.assertRaisesRegex(hc.ChartError, "必须大于 0"):
            hc.prepare_price_performance(data)

    def test_negative_performance_is_allowed_for_loss_bars(self):
        data = base_data()
        data["price_performance"]["performance"]["bars"][0]["value"] = -8.5
        prepared = hc.prepare_price_performance(data)
        self.assertEqual(prepared["bars"][0]["value"], -8.5)

    def test_missing_required_section(self):
        data = base_data()
        del data["pe_band"]
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "not-created"
            with self.assertRaisesRegex(hc.ChartError, "缺少 pe_band"):
                hc.generate_charts(data, out)
            self.assertFalse(out.exists())


class PeStatisticsTests(unittest.TestCase):
    def test_mean_and_sample_standard_deviation(self):
        data = base_data()
        prepared = hc.prepare_pe_band(data)
        self.assertAlmostEqual(prepared["mean"], 13.0, places=10)
        self.assertAlmostEqual(
            prepared["std_sample"], math.sqrt(20.0 / 3.0), places=10
        )
        self.assertAlmostEqual(
            prepared["upper_1sd"], 13.0 + math.sqrt(20.0 / 3.0), places=10
        )
        self.assertAlmostEqual(
            prepared["lower_1sd"], 13.0 - math.sqrt(20.0 / 3.0), places=10
        )
        self.assertEqual(prepared["latest_date"], AS_OF)
        self.assertEqual(prepared["latest_pe"], 16.0)
        self.assertAlmostEqual(
            prepared["latest_zscore"], 3.0 / math.sqrt(20.0 / 3.0), places=10
        )

    def test_nonpositive_and_null_are_excluded_and_reported(self):
        data = base_data()
        data["pe_band"]["points"] = pe_points([10.0, None, 12.0, -3.0, 0.0, 14.0])
        prepared = hc.prepare_pe_band(data)
        self.assertEqual(prepared["valid_count"], 3)
        self.assertEqual(prepared["invalid_count"], 3)
        self.assertEqual(len(prepared["points"]), 6)  # kept so the line can break
        self.assertAlmostEqual(prepared["mean"], 12.0, places=10)
        self.assertAlmostEqual(prepared["std_sample"], 2.0, places=10)
        self.assertEqual(prepared["upper_1sd"], 14.0)
        self.assertEqual(prepared["lower_1sd"], 10.0)
        self.assertEqual(prepared["latest_pe"], 14.0)
        self.assertTrue(any("3 个" in w for w in prepared["warnings"]))

    def test_fewer_than_two_valid_observations_raises(self):
        data = base_data()
        data["pe_band"]["points"] = pe_points([-1.0, None, 0.0, 5.0])
        with self.assertRaisesRegex(hc.ChartError, "至少需要 2 个"):
            hc.prepare_pe_band(data)

    def test_values_before_window_do_not_affect_statistics(self):
        data = base_data()
        data["pe_band"]["points"] = [
            {"date": "2018-09-30", "value": 1000.0},
            {"date": "2026-09-28", "value": 10.0},
            {"date": "2026-09-29", "value": 12.0},
            {"date": "2026-09-30", "value": 14.0},
        ]
        prepared = hc.prepare_pe_band(data)
        self.assertEqual(prepared["valid_count"], 3)
        self.assertAlmostEqual(prepared["mean"], 12.0, places=10)

    def test_zero_sigma_warns_and_zscore_is_undefined(self):
        data = base_data()
        data["pe_band"]["points"] = pe_points([10.0, 10.0, 10.0])
        prepared = hc.prepare_pe_band(data)
        self.assertEqual(prepared["std_sample"], 0.0)
        self.assertEqual(prepared["upper_1sd"], 10.0)
        self.assertEqual(prepared["lower_1sd"], 10.0)
        self.assertIsNone(prepared["latest_zscore"])
        self.assertTrue(any("标准差为0" in w for w in prepared["warnings"]))

    def test_label_spreading_preserves_order_without_crossing(self):
        positions = hc._spread_label_positions(
            [10.2, 10.1, 10.0], min_gap=1.0, low=0.0, high=20.0
        )
        self.assertEqual(positions, [10.2, 9.2, 8.2])


class RenderingTests(unittest.TestCase):
    def test_generate_both_charts_png_svg_and_summary(self):
        data = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "charts"
            summary = hc.generate_charts(data, out, formats=("png", "svg"))
            names = sorted(path.name for path in out.iterdir())
            expected = sorted(
                [
                    "000000_price_performance_8y.png",
                    "000000_price_performance_8y.svg",
                    "000000_pe_band_8y.png",
                    "000000_pe_band_8y.svg",
                    "000000_chart_summary.json",
                ]
            )
            self.assertEqual(names, expected)
            self.assertEqual(summary["warnings"], [])
            self.assertEqual(len(summary["files"]), 5)
            json_summary = json.loads(
                (out / "000000_chart_summary.json").read_text(encoding="utf-8")
            )
            self.assertEqual(json_summary["price_performance"]["performance_bars"], 32)
            self.assertEqual(json_summary["pe_band"]["valid_positive_observations"], 418)
            self.assertAlmostEqual(json_summary["pe_band"]["mean"], 24.008636, places=6)
            for name in ("000000_price_performance_8y.png", "000000_pe_band_8y.png"):
                blob = (out / name).read_bytes()
                self.assertEqual(blob[:8], b"\x89PNG\r\n\x1a\n")
                width, height = struct.unpack(">II", blob[16:24])
                self.assertEqual((width, height), (2176, 1309))
            for name in ("000000_price_performance_8y.svg", "000000_pe_band_8y.svg"):
                svg = (out / name).read_text(encoding="utf-8")
                self.assertIn("<svg", svg)
                self.assertIn("viewBox", svg)

    def test_each_chart_can_be_rendered_alone_when_other_data_is_missing(self):
        price_data = base_data()
        del price_data["pe_band"]
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "price"
            summary = hc.generate_charts(
                price_data, out, formats=("png",), chart="price_performance"
            )
            self.assertIn("price_performance", summary)
            self.assertNotIn("pe_band", summary)
            self.assertTrue((out / "600001_price_performance_8y.png").exists())
            self.assertEqual(len(list(out.iterdir())), 2)

        pe_data = base_data()
        del pe_data["price_performance"]
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "pe"
            summary = hc.generate_charts(pe_data, out, formats=("png",), chart="pe_band")
            self.assertIn("pe_band", summary)
            self.assertNotIn("price_performance", summary)
            self.assertTrue((out / "600001_pe_band_8y.png").exists())
            self.assertEqual(len(list(out.iterdir())), 2)

    def test_svg_only_and_constant_pe_renders(self):
        data = base_data()
        data["pe_band"]["points"] = pe_points([10.0, 10.0, 10.0])
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp)
            summary = hc.generate_charts(
                data, out, formats=("svg",), chart="pe_band"
            )
            self.assertEqual(summary["pe_band"]["std_sample"], 0.0)
            self.assertTrue(any("标准差为0" in w for w in summary["warnings"]))
            self.assertTrue((out / "600001_pe_band_8y.svg").exists())
            self.assertFalse((out / "600001_pe_band_8y.png").exists())

    def test_invalid_format_rejected_before_writing(self):
        data = base_data()
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "bad"
            with self.assertRaisesRegex(hc.ChartError, "不支持的格式"):
                hc.generate_charts(data, out, formats=("pdf",))
            self.assertFalse(out.exists())

    def test_cli_success(self):
        data = base_data()
        del data["pe_band"]
        data["price_performance"]["price"]["points"] = [
            {"date": day.isoformat(), "value": 20.0 + index * 0.01}
            for index, day in enumerate(weekly_dates(date(2025, 1, 1), AS_OF))
        ]
        with tempfile.TemporaryDirectory() as temp:
            input_path = Path(temp) / "input.json"
            out = Path(temp) / "out"
            input_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            result = subprocess.run(
                [
                    sys.executable,
                    "-X",
                    "utf8",
                    str(SCRIPTS / "history_charts.py"),
                    str(input_path),
                    "-o",
                    str(out),
                    "--chart",
                    "price_performance",
                    "--format",
                    "png",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("图表已生成", result.stdout)
            self.assertIn("必须向阅读者披露的警告", result.stdout)
            self.assertTrue((out / "600001_price_performance_8y.png").exists())

    def test_cli_invalid_json_returns_2(self):
        with tempfile.TemporaryDirectory() as temp:
            bad = Path(temp) / "bad.json"
            bad.write_text("{not json", encoding="utf-8")
            result = subprocess.run(
                [
                    sys.executable,
                    "-X",
                    "utf8",
                    str(SCRIPTS / "history_charts.py"),
                    str(bad),
                    "-o",
                    str(Path(temp) / "out"),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn("错误", result.stderr)


if __name__ == "__main__":
    unittest.main()
