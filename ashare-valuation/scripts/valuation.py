#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""A-share equity valuation calculator (standard library only).

The script turns a transparent, auditable JSON assumption sheet into:
  1. relative valuation results (PE / PB / PS / PEG / EV-EBITDA / dividend yield);
  2. FCFF DCF, two-stage DDM and residual income model results;
  3. a weighted cross-check range and a Markdown calculation worksheet.

All statement-level monetary inputs are in 亿元, share counts in 亿股,
per-share values in 元/股. The arithmetic is deterministic; judging whether
an assumption is reasonable remains the analyst's responsibility.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from datetime import date
from pathlib import Path
from typing import Any, Iterable


class ValuationError(ValueError):
    """Invalid or internally inconsistent input."""


def _fail(path: str, message: str) -> None:
    raise ValuationError(f"{path}: {message}")


def _round(value: float | None, digits: int = 6) -> float | None:
    if value is None:
        return None
    out = round(float(value), digits)
    if abs(out) < 0.5 * 10 ** (-digits):
        return 0.0
    return out


def _number(
    value: Any,
    path: str,
    *,
    positive: bool = False,
    nonnegative: bool = False,
    min_value: float | None = None,
    max_value: float | None = None,
    upper_inclusive: bool = True,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _fail(path, "必须是数字（JSON number），不能是字符串或布尔值")
    number = float(value)
    if not math.isfinite(number):
        _fail(path, "必须是有限数字")
    if positive and number <= 0:
        _fail(path, "必须大于 0")
    if nonnegative and number < 0:
        _fail(path, "不能小于 0")
    if min_value is not None and number < min_value:
        _fail(path, f"不能小于 {min_value:g}")
    if max_value is not None:
        too_high = number > max_value if upper_inclusive else number >= max_value
        if too_high:
            sign = "≤" if upper_inclusive else "<"
            _fail(path, f"必须 {sign} {max_value:g}")
    return number


def _integer(value: Any, path: str, *, min_value: int, max_value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        _fail(path, "必须是整数")
    if value < min_value or value > max_value:
        _fail(path, f"必须在 {min_value}–{max_value} 之间")
    return value


def _text(value: Any, path: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        _fail(path, "必须是字符串")
    if not allow_empty and not value.strip():
        _fail(path, "不能为空")
    return value.strip()


def _mapping(value: Any, path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        _fail(path, "必须是 JSON 对象")
    return value


def _list(value: Any, path: str, *, nonempty: bool = True) -> list[Any]:
    if not isinstance(value, list):
        _fail(path, "必须是 JSON 数组")
    if nonempty and not value:
        _fail(path, "不能为空数组")
    return value


def _check_keys(
    obj: dict[str, Any],
    path: str,
    allowed: Iterable[str],
    required: Iterable[str] = (),
) -> None:
    allowed_set = set(allowed)
    unknown = sorted(set(obj) - allowed_set)
    if unknown:
        _fail(path, f"存在未知字段 {unknown}；请对照 assets/example-input.json 检查拼写")
    missing = [key for key in required if key not in obj]
    if missing:
        _fail(path, f"缺少必填字段 {missing}")


def _iso_date(value: Any, path: str) -> str:
    text = _text(value, path)
    try:
        date.fromisoformat(text)
    except ValueError as exc:
        _fail(path, f"日期格式应为 YYYY-MM-DD（{exc}）")
    return text


def _range_spec(
    value: Any, path: str, *, label: str = "multiple", positive: bool = True
) -> dict[str, float]:
    obj = _mapping(value, path)
    _check_keys(obj, path, ("low", "mid", "high"), ("low", "mid", "high"))
    out = {
        key: _number(
            obj[key],
            f"{path}.{key}",
            positive=positive,
            nonnegative=not positive,
        )
        for key in ("low", "mid", "high")
    }
    if not (out["low"] <= out["mid"] <= out["high"]):
        _fail(path, f"{label} 必须满足 low ≤ mid ≤ high")
    return out


def _bridge(value: Any, path: str) -> dict[str, float]:
    obj = _mapping(value, path)
    keys = ("debt", "cash", "minority_interest", "preferred_stock")
    _check_keys(obj, path, keys, keys)
    return {
        key: _number(obj[key], f"{path}.{key}", nonnegative=True) for key in keys
    }


def _range_width(low: float, mid: float, high: float) -> float | None:
    if abs(mid) < 1e-12:
        return None
    return _round((high - low) / abs(mid) * 100.0, 4)


def _pick_base(scenarios: list[dict[str, Any]], requested: Any, path: str) -> int:
    names = [item["name"] for item in scenarios]
    if len(names) != len(set(names)):
        _fail(f"{path}.scenarios", "情景 name 不能重复")
    if len(names) == 1:
        if requested is not None and requested != names[0]:
            _fail(f"{path}.base_scenario", f"找不到情景「{requested}」")
        return 0
    if requested is None:
        _fail(
            f"{path}.base_scenario",
            "存在多个情景时必须显式指定基准情景名称（例如「中性」），避免中枢取值不明",
        )
    requested_name = _text(requested, f"{path}.base_scenario")
    if requested_name not in names:
        _fail(
            f"{path}.base_scenario",
            f"找不到情景「{requested_name}」；可选值为 {names}",
        )
    return names.index(requested_name)


COMMON_KEYS = {"id", "type", "label", "weight", "rationale"}


def _common(raw: dict[str, Any], path: str) -> tuple[str, str, float, str]:
    identifier = _text(raw["id"], f"{path}.id")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", identifier):
        _fail(f"{path}.id", "只能使用英文字母、数字、下划线和连字符")
    label = (
        _text(raw["label"], f"{path}.label")
        if "label" in raw
        else identifier
    )
    weight = (
        _number(raw["weight"], f"{path}.weight", nonnegative=True)
        if "weight" in raw
        else 0.0
    )
    rationale = (
        _text(raw["rationale"], f"{path}.rationale", allow_empty=True)
        if "rationale" in raw
        else ""
    )
    return identifier, label, weight, rationale


def _normalize_meta(raw: Any) -> tuple[dict[str, Any], list[str]]:
    obj = _mapping(raw, "meta")
    _check_keys(
        obj,
        "meta",
        (
            "stock_code",
            "stock_name",
            "as_of",
            "price_as_of",
            "currency",
            "current_price",
            "total_shares",
            "data_sources",
            "margin_of_safety_rates",
            "note",
        ),
        ("stock_code", "stock_name", "as_of", "current_price", "total_shares"),
    )
    warnings: list[str] = []
    stock_code = _text(obj["stock_code"], "meta.stock_code")
    if not re.fullmatch(r"\d{6}", stock_code):
        _fail("meta.stock_code", "A 股代码应为 6 位数字字符串，例如 \"600519\"")
    stock_name = _text(obj["stock_name"], "meta.stock_name")
    as_of = _iso_date(obj["as_of"], "meta.as_of")
    price_as_of = (
        _iso_date(obj["price_as_of"], "meta.price_as_of")
        if "price_as_of" in obj
        else as_of
    )
    currency = (
        _text(obj["currency"], "meta.currency").upper()
        if "currency" in obj
        else "CNY"
    )
    current_price = _number(
        obj["current_price"], "meta.current_price", positive=True
    )
    total_shares = _number(
        obj["total_shares"], "meta.total_shares", positive=True
    )
    data_sources: list[Any] = []
    if "data_sources" in obj:
        data_sources = _list(obj["data_sources"], "meta.data_sources", nonempty=False)
    if not data_sources:
        warnings.append("meta.data_sources 为空：最终报告必须补充每项关键数据的来源、日期与口径。")

    margins: list[float] = []
    if "margin_of_safety_rates" in obj:
        rates = _list(
            obj["margin_of_safety_rates"],
            "meta.margin_of_safety_rates",
            nonempty=False,
        )
        for i, item in enumerate(rates):
            rate = _number(
                item,
                f"meta.margin_of_safety_rates[{i}]",
                positive=True,
                max_value=1,
                upper_inclusive=False,
            )
            margins.append(rate)
    note = (
        _text(obj["note"], "meta.note", allow_empty=True) if "note" in obj else ""
    )
    return (
        {
            "stock_code": stock_code,
            "stock_name": stock_name,
            "as_of": as_of,
            "price_as_of": price_as_of,
            "currency": currency,
            "current_price": _round(current_price),
            "total_shares": _round(total_shares),
            "data_sources": data_sources,
            "margin_of_safety_rates": [_round(x) for x in margins],
            "note": note,
            "_margin_rates_raw": margins,
        },
        warnings,
    )


def _evaluate_current(raw: Any, meta: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    obj = _mapping(raw, "current")
    keys = (
        "market_cap",
        "net_profit_parent_ttm",
        "net_profit_parent_ttm_adjusted",
        "revenue_ttm",
        "book_equity_parent_ordinary",
        "dividends_ttm",
    )
    _check_keys(obj, "current", keys, ("market_cap",))
    market_cap = _number(obj["market_cap"], "current.market_cap", positive=True)
    values: dict[str, float | None] = {}
    for key in keys[1:]:
        values[key] = (
            _number(obj[key], f"current.{key}") if key in obj else None
        )
    notes: list[str] = []
    warnings: list[str] = []
    snapshot: dict[str, Any] = {
        "market_cap": _round(market_cap),
        "net_profit_parent_ttm": _round(values["net_profit_parent_ttm"]),
        "net_profit_parent_ttm_adjusted": _round(
            values["net_profit_parent_ttm_adjusted"]
        ),
        "revenue_ttm": _round(values["revenue_ttm"]),
        "book_equity_parent_ordinary": _round(
            values["book_equity_parent_ordinary"]
        ),
        "dividends_ttm": _round(values["dividends_ttm"]),
        "pe_ttm": None,
        "pe_adjusted_ttm": None,
        "pb": None,
        "ps_ttm": None,
        "dividend_yield_pct": None,
        "notes": notes,
    }

    def _ratio(metric_key: str, label: str) -> float | None:
        metric = values[metric_key]
        if metric is None:
            notes.append(f"未提供{label}，未计算。")
            return None
        if metric <= 0:
            notes.append(f"{label} ≤ 0，相应倍数为负或没有经济意义，不计算。")
            return None
        return market_cap / metric

    snapshot["pe_ttm"] = _round(_ratio("net_profit_parent_ttm", "PE 所用归母净利润TTM"))
    snapshot["pe_adjusted_ttm"] = _round(
        _ratio("net_profit_parent_ttm_adjusted", "扣非PE 所用归母净利润TTM")
    )
    snapshot["pb"] = _round(_ratio("book_equity_parent_ordinary", "PB 所用归母普通股权益"))
    snapshot["ps_ttm"] = _round(_ratio("revenue_ttm", "PS 所用营业收入TTM"))

    dividends = values["dividends_ttm"]
    if dividends is None:
        notes.append("未提供现金分红TTM，未计算股息率。")
    elif dividends < 0:
        notes.append("现金分红TTM 为负，不计算股息率。")
    else:
        snapshot["dividend_yield_pct"] = _round(dividends / market_cap * 100.0)

    implied = meta["current_price"] * meta["total_shares"]
    if market_cap > 0 and abs(implied - market_cap) / market_cap > 0.05:
        warnings.append(
            f"现价×总股本={implied:.2f}亿元，与输入的当前总市值{market_cap:.2f}亿元差异超过5%。"
            "请检查股本口径、价格/财报时点，以及是否存在 A+H/B 等多类别股份；"
            "相对倍数必须使用与利润口径匹配的合计总市值。"
        )
    return snapshot, warnings


def _eval_relative(
    raw: dict[str, Any], path: str, meta: dict[str, Any]
) -> dict[str, Any]:
    kind = _text(raw.get("kind"), f"{path}.kind")
    allowed = COMMON_KEYS | {"kind", "metric", "metric_basis"}
    if kind in {"pe", "pb", "ps"}:
        allowed |= {"multiple", "shares"}
    elif kind == "peg":
        allowed |= {"multiple", "shares", "growth_rate_pct"}
    elif kind == "ev_ebitda":
        allowed |= {"multiple", "shares", "bridge"}
    elif kind == "dividend_yield":
        allowed |= {"yield_pct"}
    else:
        _fail(
            f"{path}.kind",
            "必须是 pe、pb、ps、peg、ev_ebitda 或 dividend_yield 之一",
        )
    required = {"id", "type", "kind", "metric"}
    required.add("yield_pct" if kind == "dividend_yield" else "multiple")
    if kind == "peg":
        required.add("growth_rate_pct")
    if kind == "ev_ebitda":
        required.add("bridge")
    _check_keys(raw, path, allowed, required)
    identifier, label, weight, rationale = _common(raw, path)
    metric = _number(raw["metric"], f"{path}.metric", positive=True)
    basis = (
        _text(raw["metric_basis"], f"{path}.metric_basis")
        if "metric_basis" in raw
        else ""
    )
    warnings: list[str] = []
    details: dict[str, Any] = {
        "kind": kind,
        "metric": _round(metric),
        "metric_basis": basis,
    }
    shares = None
    if kind in {"pe", "pb", "ps", "peg", "ev_ebitda"}:
        shares = (
            _number(raw["shares"], f"{path}.shares", positive=True)
            if "shares" in raw
            else meta["total_shares"]
        )
        details["shares"] = _round(shares)

    if kind in {"pe", "pb", "ps", "ev_ebitda"}:
        multiple = _range_spec(raw["multiple"], f"{path}.multiple")
        details["multiple"] = {key: _round(val, 4) for key, val in multiple.items()}
        if kind == "ev_ebitda":
            bridge = _bridge(raw["bridge"], f"{path}.bridge")
            details["bridge"] = {key: _round(val) for key, val in bridge.items()}
            deduction = (
                bridge["debt"]
                - bridge["cash"]
                + bridge["minority_interest"]
                + bridge["preferred_stock"]
            )
            details["net_claim_deduction"] = _round(deduction)
            values = {
                key: (multiple[key] * metric - deduction) / shares
                for key in ("low", "mid", "high")
            }
        else:
            values = {
                key: multiple[key] * metric / shares
                for key in ("low", "mid", "high")
            }
    elif kind == "peg":
        multiple = _range_spec(raw["multiple"], f"{path}.multiple")
        growth_pct = _number(
            raw["growth_rate_pct"], f"{path}.growth_rate_pct", positive=True
        )
        if growth_pct > 50:
            warnings.append("增速假设高于50%，PEG 对高增速极度敏感，请用可持续的多年复合增速复核。")
        details["target_peg"] = {key: _round(val, 4) for key, val in multiple.items()}
        details["growth_rate_pct"] = _round(growth_pct, 4)
        implied_pe = {key: multiple[key] * growth_pct for key in multiple}
        details["implied_pe"] = {key: _round(val, 4) for key, val in implied_pe.items()}
        values = {
            key: implied_pe[key] * metric / shares
            for key in ("low", "mid", "high")
        }
    else:  # dividend_yield
        target = _range_spec(
            raw["yield_pct"], f"{path}.yield_pct", label="目标股息率（%）"
        )
        details["target_yield_pct"] = {key: _round(val, 4) for key, val in target.items()}
        price_high = metric / (target["low"] / 100.0)
        price_mid = metric / (target["mid"] / 100.0)
        price_low = metric / (target["high"] / 100.0)
        values = {"low": price_low, "mid": price_mid, "high": price_high}
        details["pricing_formula"] = "每股价值 = 每股股利 ÷ 目标股息率"

    if values["low"] <= 0:
        warnings.append("按当前输入，估值区间下限 ≤ 0，请检查企业价值桥或盈利/净资产口径。")
    return {
        "id": identifier,
        "type": "relative",
        "kind": kind,
        "label": label,
        "weight": weight,
        "rationale": rationale,
        "low": _round(values["low"]),
        "mid": _round(values["mid"]),
        "high": _round(values["high"]),
        "range_width_pct": _range_width(
            values["low"], values["mid"], values["high"]
        ),
        "details": details,
        "warnings": warnings,
    }


def _dcf_calc(
    fcff: list[float],
    wacc: float,
    growth: float,
    bridge: dict[str, float],
    shares: float,
) -> dict[str, Any]:
    rows = []
    pv_explicit = 0.0
    for year, cash_flow in enumerate(fcff, start=1):
        factor = (1.0 + wacc) ** year
        pv = cash_flow / factor
        pv_explicit += pv
        rows.append({"year": year, "fcff": cash_flow, "pv": pv})
    terminal_value = fcff[-1] * (1.0 + growth) / (wacc - growth)
    pv_terminal = terminal_value / ((1.0 + wacc) ** len(fcff))
    enterprise_value = pv_explicit + pv_terminal
    equity_value = (
        enterprise_value
        - bridge["debt"]
        + bridge["cash"]
        - bridge["minority_interest"]
        - bridge["preferred_stock"]
    )
    per_share = equity_value / shares
    share = pv_terminal / enterprise_value * 100.0 if abs(enterprise_value) > 1e-12 else None
    return {
        "schedule": rows,
        "pv_explicit": pv_explicit,
        "terminal_value": terminal_value,
        "pv_terminal": pv_terminal,
        "enterprise_value": enterprise_value,
        "equity_value": equity_value,
        "per_share": per_share,
        "terminal_value_share_pct": share,
    }


def _eval_dcf(raw: dict[str, Any], path: str, meta: dict[str, Any]) -> dict[str, Any]:
    allowed = COMMON_KEYS | {
        "wacc",
        "terminal_growth",
        "bridge",
        "shares",
        "base_scenario",
        "scenarios",
    }
    _check_keys(
        raw,
        path,
        allowed,
        ("id", "type", "wacc", "terminal_growth", "bridge", "scenarios"),
    )
    identifier, label, weight, rationale = _common(raw, path)
    warnings: list[str] = []
    wacc = _number(raw["wacc"], f"{path}.wacc", positive=True, max_value=1)
    growth = _number(
        raw["terminal_growth"], f"{path}.terminal_growth", min_value=-1, upper_inclusive=False, max_value=1
    )
    if not wacc > growth:
        _fail(f"{path}.terminal_growth", "必须小于 WACC（wacc）")
    bridge = _bridge(raw["bridge"], f"{path}.bridge")
    shares = (
        _number(raw["shares"], f"{path}.shares", positive=True)
        if "shares" in raw
        else meta["total_shares"]
    )
    raw_scenarios = _list(raw["scenarios"], f"{path}.scenarios")
    scenarios: list[dict[str, Any]] = []
    lengths: set[int] = set()
    for j, item in enumerate(raw_scenarios):
        spath = f"{path}.scenarios[{j}]"
        obj = _mapping(item, spath)
        _check_keys(obj, spath, ("name", "fcff", "wacc", "terminal_growth"), ("name", "fcff"))
        name = _text(obj["name"], f"{spath}.name")
        flows_raw = _list(obj["fcff"], f"{spath}.fcff")
        flows = [
            _number(value, f"{spath}.fcff[{k}]")
            for k, value in enumerate(flows_raw)
        ]
        lengths.add(len(flows))
        scenario_wacc = (
            _number(obj["wacc"], f"{spath}.wacc", positive=True, max_value=1)
            if "wacc" in obj
            else wacc
        )
        scenario_growth = (
            _number(
                obj["terminal_growth"],
                f"{spath}.terminal_growth",
                min_value=-1,
                upper_inclusive=False,
                max_value=1,
            )
            if "terminal_growth" in obj
            else growth
        )
        if not scenario_wacc > scenario_growth:
            _fail(f"{spath}.terminal_growth", "必须小于对应情景的 WACC")
        if flows[-1] <= 0:
            _fail(
                f"{spath}.fcff[{len(flows) - 1}]",
                "永续期前最后一年的 FCFF 必须大于 0；否则 Gordon 终值无经济意义",
            )
        scenarios.append(
            {
                "name": name,
                "fcff": flows,
                "wacc": scenario_wacc,
                "growth": scenario_growth,
            }
        )
    if len(lengths) != 1:
        _fail(f"{path}.scenarios", "各情景的 FCFF 预测年数必须一致，便于横向比较")
    n_years = next(iter(lengths))
    if not 3 <= n_years <= 15:
        warnings.append(f"显式预测期为 {n_years} 年，通常建议 3–15 年并在期末接近稳态。")
    base_idx = _pick_base(scenarios, raw.get("base_scenario"), path)
    scenario_results: list[dict[str, Any]] = []
    for j, scenario in enumerate(scenarios):
        spath = f"{path}.scenarios[{j}]"
        if scenario["growth"] > 0.05:
            warnings.append(f"「{scenario['name']}」永续增长率高于5%，请确认与长期名义增长一致。")
        calc = _dcf_calc(
            scenario["fcff"], scenario["wacc"], scenario["growth"], bridge, shares
        )
        if calc["per_share"] <= 0:
            warnings.append(f"「{scenario['name']}」每股价值 ≤ 0，请检查现金流与资本结构桥。")
        if calc["terminal_value_share_pct"] is not None and calc["terminal_value_share_pct"] > 85:
            warnings.append(
                f"「{scenario['name']}」终值现值占企业价值 {calc['terminal_value_share_pct']:.1f}%，"
                "估值过度依赖永续假设，请延长预测期或复核 WACC/增长率。"
            )
        scenario_results.append(
            {
                "name": scenario["name"],
                "wacc": _round(scenario["wacc"]),
                "terminal_growth": _round(scenario["growth"]),
                "fcff": [_round(x) for x in scenario["fcff"]],
                "pv_explicit": _round(calc["pv_explicit"]),
                "terminal_value": _round(calc["terminal_value"]),
                "pv_terminal": _round(calc["pv_terminal"]),
                "enterprise_value": _round(calc["enterprise_value"]),
                "equity_value": _round(calc["equity_value"]),
                "per_share": _round(calc["per_share"]),
                "terminal_value_share_pct": _round(calc["terminal_value_share_pct"], 4),
                "schedule": [
                    {
                        "year": row["year"],
                        "fcff": _round(row["fcff"]),
                        "pv": _round(row["pv"]),
                    }
                    for row in calc["schedule"]
                ],
            }
        )
    base = scenario_results[base_idx]
    base_raw = scenarios[base_idx]
    wacc_grid = [base["wacc"] - 0.01, base["wacc"], base["wacc"] + 0.01]
    growth_grid = [
        base["terminal_growth"] - 0.005,
        base["terminal_growth"],
        base["terminal_growth"] + 0.005,
    ]
    matrix: list[list[float | None]] = []
    for w in wacc_grid:
        row: list[float | None] = []
        for g in growth_grid:
            if w <= 0 or w <= g or g <= -1 or w > 1:
                row.append(None)
            else:
                cell = _dcf_calc(base_raw["fcff"], w, g, bridge, shares)
                row.append(_round(cell["per_share"]))
        matrix.append(row)
    prices = [item["per_share"] for item in scenario_results]
    return {
        "id": identifier,
        "type": "dcf",
        "label": label,
        "weight": weight,
        "rationale": rationale,
        "low": _round(min(prices)),
        "mid": _round(base["per_share"]),
        "high": _round(max(prices)),
        "range_width_pct": _range_width(min(prices), base["per_share"], max(prices)),
        "details": {
            "base_scenario": base["name"],
            "shares": _round(shares),
            "bridge": {key: _round(val) for key, val in bridge.items()},
            "scenarios": scenario_results,
            "sensitivity": {
                "wacc_delta_pp": 1.0,
                "terminal_growth_delta_pp": 0.5,
                "wacc_values": [_round(x) for x in wacc_grid],
                "growth_values": [_round(x) for x in growth_grid],
                "price_matrix": matrix,
            },
        },
        "warnings": warnings,
    }


def _ddm_calc(
    dps0: float, ke: float, g1: float, years: int, g2: float
) -> dict[str, Any]:
    rows = []
    pv_dividends = 0.0
    dividend = dps0
    for year in range(1, years + 1):
        dividend *= 1.0 + g1
        pv = dividend / ((1.0 + ke) ** year)
        pv_dividends += pv
        rows.append({"year": year, "dps": dividend, "pv": pv})
    terminal_value = dividend * (1.0 + g2) / (ke - g2)
    pv_terminal = terminal_value / ((1.0 + ke) ** years)
    value = pv_dividends + pv_terminal
    share = pv_terminal / value * 100.0 if abs(value) > 1e-12 else None
    return {
        "schedule": rows,
        "pv_dividends": pv_dividends,
        "terminal_value": terminal_value,
        "pv_terminal": pv_terminal,
        "per_share": value,
        "terminal_value_share_pct": share,
    }


def _eval_ddm(raw: dict[str, Any], path: str) -> dict[str, Any]:
    fields = (
        "dps0",
        "cost_of_equity",
        "high_growth",
        "high_growth_years",
        "terminal_growth",
    )
    allowed = COMMON_KEYS | set(fields) | {"base_scenario", "scenarios"}
    _check_keys(raw, path, allowed, ("id", "type", "scenarios", *fields))
    identifier, label, weight, rationale = _common(raw, path)
    warnings: list[str] = []

    def validate_values(obj: dict[str, Any], p: str) -> dict[str, Any]:
        dps0 = _number(obj["dps0"], f"{p}.dps0", positive=True)
        ke = _number(obj["cost_of_equity"], f"{p}.cost_of_equity", positive=True, max_value=1)
        g1 = _number(obj["high_growth"], f"{p}.high_growth", min_value=-1, upper_inclusive=False)
        years = _integer(obj["high_growth_years"], f"{p}.high_growth_years", min_value=0, max_value=30)
        g2 = _number(obj["terminal_growth"], f"{p}.terminal_growth", min_value=-1, upper_inclusive=False)
        if not ke > g2:
            _fail(f"{p}.terminal_growth", "必须小于股权成本 cost_of_equity")
        return {"dps0": dps0, "ke": ke, "g1": g1, "years": years, "g2": g2}

    base_values = validate_values(raw, path)
    raw_scenarios = _list(raw["scenarios"], f"{path}.scenarios")
    scenarios: list[dict[str, Any]] = []
    for j, item in enumerate(raw_scenarios):
        spath = f"{path}.scenarios[{j}]"
        override = _mapping(item, spath)
        _check_keys(override, spath, ("name", *fields), ("name",))
        name = _text(override["name"], f"{spath}.name")
        merged = dict(base_values)
        mapping = {
            "dps0": "dps0",
            "cost_of_equity": "ke",
            "high_growth": "g1",
            "high_growth_years": "years",
            "terminal_growth": "g2",
        }
        for key, internal in mapping.items():
            if key in override:
                merged[internal] = override[key]
        # Validate after merging so scenario-level overrides cannot bypass checks.
        lookup = {
            "dps0": merged["dps0"],
            "cost_of_equity": merged["ke"],
            "high_growth": merged["g1"],
            "high_growth_years": merged["years"],
            "terminal_growth": merged["g2"],
        }
        scenarios.append({"name": name, **validate_values(lookup, spath)})
    base_idx = _pick_base(scenarios, raw.get("base_scenario"), path)
    results = []
    for scenario in scenarios:
        calc = _ddm_calc(
            scenario["dps0"],
            scenario["ke"],
            scenario["g1"],
            scenario["years"],
            scenario["g2"],
        )
        if scenario["g1"] > 0.30:
            warnings.append(f"「{scenario['name']}」高增长阶段假设高于30%，请用派息与盈利可持续性复核。")
        if scenario["g2"] > 0.05:
            warnings.append(f"「{scenario['name']}」永续增长率高于5%，请确认与长期名义增长一致。")
        if calc["per_share"] <= 0:
            warnings.append(f"「{scenario['name']}」每股价值 ≤ 0，请检查股利与折现假设。")
        if calc["terminal_value_share_pct"] is not None and calc["terminal_value_share_pct"] > 85:
            warnings.append(
                f"「{scenario['name']}」终值现值占模型价值 {calc['terminal_value_share_pct']:.1f}%，"
                "对永续假设高度敏感。"
            )
        results.append(
            {
                "name": scenario["name"],
                "dps0": _round(scenario["dps0"]),
                "cost_of_equity": _round(scenario["ke"]),
                "high_growth": _round(scenario["g1"]),
                "high_growth_years": scenario["years"],
                "terminal_growth": _round(scenario["g2"]),
                "pv_dividends": _round(calc["pv_dividends"]),
                "terminal_value": _round(calc["terminal_value"]),
                "pv_terminal": _round(calc["pv_terminal"]),
                "per_share": _round(calc["per_share"]),
                "terminal_value_share_pct": _round(calc["terminal_value_share_pct"], 4),
                "schedule": [
                    {
                        "year": row["year"],
                        "dps": _round(row["dps"]),
                        "pv": _round(row["pv"]),
                    }
                    for row in calc["schedule"]
                ],
            }
        )
    base = results[base_idx]
    base_raw = scenarios[base_idx]
    ke_grid = [base["cost_of_equity"] - 0.01, base["cost_of_equity"], base["cost_of_equity"] + 0.01]
    g_grid = [
        base["terminal_growth"] - 0.005,
        base["terminal_growth"],
        base["terminal_growth"] + 0.005,
    ]
    matrix: list[list[float | None]] = []
    for ke in ke_grid:
        row = []
        for g in g_grid:
            if ke <= 0 or ke > 1 or g <= -1 or ke <= g:
                row.append(None)
            else:
                cell = _ddm_calc(
                    base_raw["dps0"], ke, base_raw["g1"], base_raw["years"], g
                )
                row.append(_round(cell["per_share"]))
        matrix.append(row)
    prices = [item["per_share"] for item in results]
    return {
        "id": identifier,
        "type": "ddm",
        "label": label,
        "weight": weight,
        "rationale": rationale,
        "low": _round(min(prices)),
        "mid": _round(base["per_share"]),
        "high": _round(max(prices)),
        "range_width_pct": _range_width(min(prices), base["per_share"], max(prices)),
        "details": {
            "base_scenario": base["name"],
            "scenarios": results,
            "sensitivity": {
                "cost_of_equity_delta_pp": 1.0,
                "terminal_growth_delta_pp": 0.5,
                "cost_of_equity_values": [_round(x) for x in ke_grid],
                "growth_values": [_round(x) for x in g_grid],
                "price_matrix": matrix,
            },
        },
        "warnings": warnings,
    }


def _rim_calc(
    bvps: float,
    ke: float,
    roe_forecast: list[float],
    payout: list[float],
    terminal_growth: float | None,
    path: str,
) -> dict[str, Any]:
    book = bvps
    rows = []
    pv_residual = 0.0
    for year, (roe, payout_ratio) in enumerate(zip(roe_forecast, payout), start=1):
        eps = book * roe
        dps = eps * payout_ratio
        residual = eps - ke * book
        ending_book = book + eps - dps
        if ending_book <= 0:
            _fail(
                f"{path}.roe_forecast/payout_ratio",
                f"按假设第 {year} 年末每股净资产 ≤ 0，剩余收益模型不再适用，请调整 ROE、分红率或资本补充假设",
            )
        pv = residual / ((1.0 + ke) ** year)
        pv_residual += pv
        rows.append(
            {
                "year": year,
                "begin_book": book,
                "roe": roe,
                "eps": eps,
                "payout_ratio": payout_ratio,
                "dps": dps,
                "residual_income": residual,
                "ending_book": ending_book,
                "pv_ri": pv,
            }
        )
        book = ending_book
    last_residual = rows[-1]["residual_income"]
    if terminal_growth is None:
        terminal_value = 0.0
        pv_terminal = 0.0
    else:
        terminal_value = last_residual * (1.0 + terminal_growth) / (ke - terminal_growth)
        pv_terminal = terminal_value / ((1.0 + ke) ** len(rows))
    value = bvps + pv_residual + pv_terminal
    share = pv_terminal / value * 100.0 if abs(value) > 1e-12 else None
    return {
        "rows": rows,
        "pv_residual": pv_residual,
        "terminal_value": terminal_value,
        "pv_terminal": pv_terminal,
        "per_share": value,
        "terminal_value_share_pct": share,
    }


def _eval_rim(raw: dict[str, Any], path: str) -> dict[str, Any]:
    fields = (
        "book_value_per_share",
        "cost_of_equity",
        "roe_forecast",
        "payout_ratio",
        "terminal_growth",
    )
    allowed = COMMON_KEYS | set(fields) | {"base_scenario", "scenarios"}
    _check_keys(
        raw,
        path,
        allowed,
        ("id", "type", "scenarios", "book_value_per_share", "cost_of_equity", "roe_forecast", "payout_ratio"),
    )
    identifier, label, weight, rationale = _common(raw, path)
    warnings: list[str] = []

    def validate_values(obj: dict[str, Any], p: str, *, has_terminal_key: bool = True) -> dict[str, Any]:
        bvps = _number(obj["book_value_per_share"], f"{p}.book_value_per_share", positive=True)
        ke = _number(obj["cost_of_equity"], f"{p}.cost_of_equity", positive=True, max_value=1)
        roe_raw = _list(obj["roe_forecast"], f"{p}.roe_forecast")
        if len(roe_raw) > 20:
            _fail(f"{p}.roe_forecast", "最多 20 年；请把更长期判断放入终值假设")
        roe = [_number(x, f"{p}.roe_forecast[{i}]") for i, x in enumerate(roe_raw)]
        payout_raw = obj["payout_ratio"]
        if isinstance(payout_raw, list):
            if len(payout_raw) != len(roe):
                _fail(f"{p}.payout_ratio", "数组长度必须与 roe_forecast 一致")
            payout = [
                _number(x, f"{p}.payout_ratio[{i}]", nonnegative=True, max_value=1)
                for i, x in enumerate(payout_raw)
            ]
        else:
            payout = [_number(payout_raw, f"{p}.payout_ratio", nonnegative=True, max_value=1)] * len(roe)
        terminal = obj.get("terminal_growth", None)
        if terminal is not None:
            terminal = _number(
                terminal,
                f"{p}.terminal_growth",
                min_value=-1,
                upper_inclusive=False,
            )
            if not ke > terminal:
                _fail(f"{p}.terminal_growth", "必须小于股权成本 cost_of_equity")
        return {"bvps": bvps, "ke": ke, "roe": roe, "payout": payout, "terminal": terminal}

    base_values = validate_values(raw, path)
    base_payout_is_scalar = not isinstance(raw["payout_ratio"], list)
    raw_scenarios = _list(raw["scenarios"], f"{path}.scenarios")
    scenarios: list[dict[str, Any]] = []
    for j, item in enumerate(raw_scenarios):
        spath = f"{path}.scenarios[{j}]"
        override = _mapping(item, spath)
        _check_keys(override, spath, ("name", *fields), ("name",))
        name = _text(override["name"], f"{spath}.name")
        merged = dict(base_values)
        mapping = {
            "book_value_per_share": "bvps",
            "cost_of_equity": "ke",
            "roe_forecast": "roe",
            "payout_ratio": "payout",
            "terminal_growth": "terminal",
        }
        for key, internal in mapping.items():
            if key in override:
                merged[internal] = override[key]
        # A scalar base payout applies to any scenario length. The validated
        # base list above has the base forecast's length and must not leak into
        # a scenario that overrides roe_forecast with a different horizon.
        if base_payout_is_scalar and "payout_ratio" not in override:
            merged["payout"] = raw["payout_ratio"]
        lookup = {
            "book_value_per_share": merged["bvps"],
            "cost_of_equity": merged["ke"],
            "roe_forecast": merged["roe"],
            "payout_ratio": merged["payout"],
            "terminal_growth": merged["terminal"],
        }
        scenarios.append({"name": name, **validate_values(lookup, spath)})
    base_idx = _pick_base(scenarios, raw.get("base_scenario"), path)
    results = []
    for j, scenario in enumerate(scenarios):
        calc = _rim_calc(
            scenario["bvps"],
            scenario["ke"],
            scenario["roe"],
            scenario["payout"],
            scenario["terminal"],
            f"{path}.scenarios[{j}]",
        )
        if scenario["terminal"] is None:
            if scenario["roe"][-1] > scenario["ke"] + 0.02:
                warnings.append(
                    f"「{scenario['name']}」期末 ROE 仍显著高于 Ke，但未设永续剩余收益，结果可能偏保守。"
                )
        else:
            if scenario["terminal"] > 0.05:
                warnings.append(f"「{scenario['name']}」永续增长率高于5%，请确认与长期名义增长一致。")
            if scenario["terminal"] >= 0 and calc["rows"][-1]["residual_income"] <= 0:
                warnings.append(f"「{scenario['name']}」末期剩余收益非正但设非负永续增长，终值可能失真。")
        if calc["per_share"] <= 0:
            warnings.append(f"「{scenario['name']}」每股价值 ≤ 0，请检查账面价值与超额收益假设。")
        if calc["terminal_value_share_pct"] is not None and calc["terminal_value_share_pct"] > 85:
            warnings.append(
                f"「{scenario['name']}」终值现值占模型价值 {calc['terminal_value_share_pct']:.1f}%，"
                "对永续剩余收益假设高度敏感。"
            )
        results.append(
            {
                "name": scenario["name"],
                "book_value_per_share": _round(scenario["bvps"]),
                "cost_of_equity": _round(scenario["ke"]),
                "roe_forecast": [_round(x) for x in scenario["roe"]],
                "payout_ratio": [_round(x) for x in scenario["payout"]],
                "terminal_growth": _round(scenario["terminal"]) if scenario["terminal"] is not None else None,
                "pv_residual": _round(calc["pv_residual"]),
                "terminal_value": _round(calc["terminal_value"]),
                "pv_terminal": _round(calc["pv_terminal"]),
                "per_share": _round(calc["per_share"]),
                "terminal_value_share_pct": _round(calc["terminal_value_share_pct"], 4),
                "schedule": [
                    {
                        "year": row["year"],
                        "begin_book": _round(row["begin_book"]),
                        "roe": _round(row["roe"]),
                        "eps": _round(row["eps"]),
                        "payout_ratio": _round(row["payout_ratio"]),
                        "dps": _round(row["dps"]),
                        "residual_income": _round(row["residual_income"]),
                        "ending_book": _round(row["ending_book"]),
                        "pv_ri": _round(row["pv_ri"]),
                    }
                    for row in calc["rows"]
                ],
            }
        )
    base = results[base_idx]
    prices = [item["per_share"] for item in results]
    return {
        "id": identifier,
        "type": "rim",
        "label": label,
        "weight": weight,
        "rationale": rationale,
        "low": _round(min(prices)),
        "mid": _round(base["per_share"]),
        "high": _round(max(prices)),
        "range_width_pct": _range_width(min(prices), base["per_share"], max(prices)),
        "details": {"base_scenario": base["name"], "scenarios": results},
        "warnings": warnings,
    }


def _evaluate_method(raw: Any, idx: int, meta: dict[str, Any]) -> dict[str, Any]:
    path = f"methods[{idx}]"
    obj = _mapping(raw, path)
    method_type = _text(obj.get("type"), f"{path}.type")
    if method_type == "relative":
        return _eval_relative(obj, path, meta)
    if method_type == "dcf":
        return _eval_dcf(obj, path, meta)
    if method_type == "ddm":
        return _eval_ddm(obj, path)
    if method_type == "rim":
        return _eval_rim(obj, path)
    _fail(f"{path}.type", "必须是 relative、dcf、ddm 或 rim 之一")
    raise AssertionError("unreachable")


def _build_composite(
    methods: list[dict[str, Any]],
    meta: dict[str, Any],
    warnings: list[str],
) -> dict[str, Any] | None:
    included = [item for item in methods if item["weight"] > 0]
    if not included:
        warnings.append("没有任何方法设置正权重，未计算综合估值区间。")
        return None
    total_weight = sum(item["weight"] for item in included)
    low = sum(item["weight"] * item["low"] for item in included) / total_weight
    mid = sum(item["weight"] * item["mid"] for item in included) / total_weight
    high = sum(item["weight"] * item["high"] for item in included) / total_weight
    if any(item["mid"] <= 0 for item in included):
        warnings.append("有纳入加权的方法中间值 ≤ 0，综合区间可能失真，应降低权重或剔除。")
    positive_mids = [item["mid"] for item in included if item["mid"] > 0]
    if positive_mids and max(positive_mids) / min(positive_mids) > 2:
        warnings.append(
            "不同方法的中间值差异超过2倍，不宜机械平均；应复核假设、行业适用性并降低分歧方法的权重。"
        )
    if mid <= 0:
        warnings.append("综合估值中枢 ≤ 0，结果不具备可解释性，请检查输入。")
    price = meta["current_price"]
    if price < low:
        position = "低于模型区间下沿"
    elif price > high:
        position = "高于模型区间上沿"
    else:
        position = "位于模型区间内"
    weights_table = []
    for item in included:
        weights_table.append(
            {
                "id": item["id"],
                "label": item["label"],
                "weight": _round(item["weight"]),
                "normalized_weight_pct": _round(item["weight"] / total_weight * 100.0, 4),
                "low": item["low"],
                "mid": item["mid"],
                "high": item["high"],
            }
        )
    margins = []
    for rate in meta.get("_margin_rates_raw", []):
        margins.append(
            {
                "rate_pct": _round(rate * 100.0, 4),
                "price_from_mid": _round(mid * (1.0 - rate)),
                "price_from_low": _round(low * (1.0 - rate)),
                "price_from_high": _round(high * (1.0 - rate)),
            }
        )
    return {
        "low": _round(low),
        "mid": _round(mid),
        "high": _round(high),
        "range_width_pct": _range_width(low, mid, high),
        "current_price": _round(price),
        "low_upside_pct": _round((low / price - 1.0) * 100.0),
        "mid_upside_pct": _round((mid / price - 1.0) * 100.0),
        "high_upside_pct": _round((high / price - 1.0) * 100.0),
        "position": position,
        "weights": weights_table,
        "margin_of_safety": margins,
    }


def valuate(data: Any) -> dict[str, Any]:
    """Validate the input sheet and return structured valuation results."""
    root = _mapping(data, "root")
    _check_keys(root, "root", ("meta", "current", "methods"), ("meta", "methods"))
    meta, warnings = _normalize_meta(root["meta"])
    snapshot = None
    if "current" in root:
        snapshot, current_warnings = _evaluate_current(root["current"], meta)
        warnings.extend(current_warnings)
    raw_methods = _list(root["methods"], "methods")
    methods: list[dict[str, Any]] = []
    ids: set[str] = set()
    for idx, raw in enumerate(raw_methods):
        method = _evaluate_method(raw, idx, meta)
        if method["id"] in ids:
            _fail(f"methods[{idx}].id", f"方法 id「{method['id']}」重复")
        ids.add(method["id"])
        methods.append(method)
        for warning in method["warnings"]:
            warnings.append(f"【{method['label']}】{warning}")
    composite = _build_composite(methods, meta, warnings)
    # De-duplicate while keeping order (warnings may be repeated by methods).
    warnings = list(dict.fromkeys(warnings))
    public_meta = {key: value for key, value in meta.items() if not key.startswith("_")}
    return {
        "meta": public_meta,
        "current": snapshot,
        "methods": methods,
        "composite": composite,
        "warnings": warnings,
    }


def _md(value: Any) -> str:
    """Make arbitrary user strings safe inside a Markdown table cell."""
    text = "" if value is None else str(value)
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()


def _fmt(value: float | None, digits: int = 2, suffix: str = "") -> str:
    if value is None or not math.isfinite(float(value)):
        return "不适用"
    return f"{float(value):,.{digits}f}{suffix}"


def _fmt_pct(value: float | None, digits: int = 1, signed: bool = False) -> str:
    if value is None or not math.isfinite(float(value)):
        return "不适用"
    pattern = "+.{}f".format(digits) if signed else ".{}f".format(digits)
    return format(float(value), pattern) + "%"


def _fmt_target(value: dict[str, float], digits: int = 2) -> str:
    return f"{_fmt(value['low'], digits)} / {_fmt(value['mid'], digits)} / {_fmt(value['high'], digits)}"


def render_markdown(result: dict[str, Any]) -> str:
    """Render a quantitative calculation worksheet (not the full research report)."""
    meta = result["meta"]
    methods = result["methods"]
    comp = result["composite"]
    lines: list[str] = []
    lines.append(f"# A股估值计算底稿｜{_md(meta['stock_name'])}（{meta['stock_code']}）")
    lines.append("")
    lines.append("> 本底稿只呈现模型算术结果，不是投资建议、买卖推荐或承诺目标价。所有预测均为条件性假设。")
    if meta.get("note"):
        lines.append(f"> 输入备注：{_md(meta['note'])}")
    lines.append("")
    lines.append("## 一、量化摘要")
    lines.append("")
    price = meta["current_price"]
    if comp is not None:
        lines.append(
            f"- **模型综合区间：{_fmt(comp['low'])}–{_fmt(comp['high'])} 元/股，基准中枢 {_fmt(comp['mid'])} 元/股。**"
        )
        lines.append(
            f"- 参考现价 {_fmt(price)} 元/股（价格日期 {meta['price_as_of']}）：{comp['position']}；"
            f"相对中枢空间 {_fmt_pct(comp['mid_upside_pct'], 1, True)}。"
        )
        lines.append(
            "- 加权方法："
            + "；".join(
                f"{_md(item['label'])} {_fmt_pct(item['normalized_weight_pct'], 1)}"
                for item in comp["weights"]
            )
            + "。"
        )
        if comp["margin_of_safety"]:
            lines.append(
                "- 安全边际折算（仅算术变换，不是建议报价）："
                + "；".join(
                    f"较中枢折价 {_fmt_pct(item['rate_pct'], 0)} → {_fmt(item['price_from_mid'])} 元/股"
                    for item in comp["margin_of_safety"]
                )
                + "。"
            )
    else:
        lines.append("- 未设置正权重方法，未计算综合区间；请先完成方法适用性筛选与权重论证。")
    if result["warnings"]:
        lines.append("- **模型提示：** " + " ".join(_md(item) for item in result["warnings"][:3]))
    lines.append("")
    lines.append("## 二、估值基准与当前快照")
    lines.append("")
    lines.append("| 项目 | 数值 |")
    lines.append("| :--- | ---: |")
    lines.append(f"| 数据截止日 | {meta['as_of']} |")
    lines.append(f"| 参考现价（元/股） | {_fmt(price)} |")
    lines.append(f"| 价格日期 | {meta['price_as_of']} |")
    lines.append(f"| 总股本（亿股） | {_fmt(meta['total_shares'], 2)} |")
    lines.append(f"| 币种 | {_md(meta['currency'])} |")
    lines.append("| 统一口径 | 金额：亿元；股数：亿股；每股：元/股 |")
    lines.append("")
    snapshot = result.get("current")
    if snapshot is not None:
        lines.append("| 当前估值快照 | 数值 |")
        lines.append("| :--- | ---: |")
        lines.append(f"| 当前总市值（亿元） | {_fmt(snapshot['market_cap'])} |")
        lines.append(f"| 归母净利润 TTM（亿元） | {_fmt(snapshot['net_profit_parent_ttm'])} |")
        lines.append(f"| 扣非归母净利润 TTM（亿元） | {_fmt(snapshot['net_profit_parent_ttm_adjusted'])} |")
        lines.append(f"| 营业收入 TTM（亿元） | {_fmt(snapshot['revenue_ttm'])} |")
        lines.append(f"| 归母普通股权益（亿元） | {_fmt(snapshot['book_equity_parent_ordinary'])} |")
        lines.append(f"| 现金分红 TTM（亿元） | {_fmt(snapshot['dividends_ttm'])} |")
        lines.append(f"| PE（TTM） | {_fmt(snapshot['pe_ttm'], 2, 'x')} |")
        lines.append(f"| 扣非 PE（TTM） | {_fmt(snapshot['pe_adjusted_ttm'], 2, 'x')} |")
        lines.append(f"| PB | {_fmt(snapshot['pb'], 2, 'x')} |")
        lines.append(f"| PS（TTM） | {_fmt(snapshot['ps_ttm'], 2, 'x')} |")
        lines.append(f"| 股息率（TTM） | {_fmt(snapshot['dividend_yield_pct'], 2, '%')} |")
        lines.append("")
        for note in snapshot.get("notes", []):
            lines.append(f"- {_md(note)}")
        if snapshot.get("notes"):
            lines.append("")
    else:
        lines.append("未提供当前估值快照（`current`）；最终报告应补充当前 PE/PB/PS/股息率并注明口径。")
        lines.append("")
    lines.append("## 三、分方法结果")
    lines.append("")
    lines.append("| 方法 | 类型 | 设定权重 | 低值（元/股） | 中枢（元/股） | 高值（元/股） | 中间值相对现价 |")
    lines.append("| :--- | :--- | ---: | ---: | ---: | ---: | ---: |")
    type_names = {"relative": "相对估值", "dcf": "FCFF DCF", "ddm": "DDM", "rim": "剩余收益 RIM"}
    for item in methods:
        upside = (item["mid"] / price - 1.0) * 100.0
        lines.append(
            f"| {_md(item['label'])} | {type_names[item['type']]} | {_fmt(item['weight'], 2)} | "
            f"{_fmt(item['low'])} | {_fmt(item['mid'])} | {_fmt(item['high'])} | {_fmt_pct(upside, 1, True)} |"
        )
    lines.append("")
    for idx, item in enumerate(methods, start=1):
        lines.append(f"### 3.{idx} {_md(item['label'])}（`{item['id']}`）")
        lines.append("")
        if item.get("rationale"):
            lines.append(f"- 设定理由：{_md(item['rationale'])}")
        lines.append(f"- 权重：{_fmt(item['weight'], 2)}（0 表示仅展示/验证，不参与综合加权）")
        details = item["details"]
        if item["type"] == "relative":
            kind = item["kind"]
            basis = details.get("metric_basis") or "未注明"
            lines.append(f"- 指标口径：{_md(basis)}；指标值 {_fmt(details['metric'], 2)}")
            if kind == "dividend_yield":
                target = details["target_yield_pct"]
                lines.append(
                    f"- 目标股息率（低/中/高）：{_fmt(target['low'], 2, '%')} / {_fmt(target['mid'], 2, '%')} / {_fmt(target['high'], 2, '%')}；"
                    "目标股息率越高，对应每股估值越低。"
                )
            else:
                target = details["target_peg"] if kind == "peg" else details["multiple"]
                unit = "x"
                name = {"pe": "目标 PE", "pb": "目标 PB", "ps": "目标 PS", "ev_ebitda": "目标 EV/EBITDA", "peg": "目标 PEG"}[kind]
                lines.append(f"- {name}（低/中/高）：{_fmt_target(target, 2)} {unit}")
                if kind == "peg":
                    lines.append(
                        f"- 可持续增速假设：{_fmt(details['growth_rate_pct'], 2, '%')}；隐含目标 PE（低/中/高）："
                        f"{_fmt_target(details['implied_pe'], 2)} x。"
                    )
                if kind == "ev_ebitda":
                    b = details["bridge"]
                    lines.append(
                        f"- 企业价值桥：减债务 {_fmt(b['debt'])} + 加现金 {_fmt(b['cash'])} − 少数股东权益 {_fmt(b['minority_interest'])} − 优先股 {_fmt(b['preferred_stock'])}（亿元）；"
                        f"净索取权调整 {_fmt(details['net_claim_deduction'])} 亿元（股权价值 = 企业价值 − 该调整；负值表示净现金增厚）。"
                    )
                lines.append(f"- 计算用总股本（亿股）：{_fmt(details['shares'], 2)}。")
        elif item["type"] == "dcf":
            lines.append(
                f"- 基准情景：{_md(details['base_scenario'])}；总股本（亿股）：{_fmt(details['shares'], 2)}；"
                "FCFF、企业价值、股权价值单位均为亿元。"
            )
            lines.append("")
            lines.append("| 情景 | WACC | 永续增长 | 预测期 FCFF 现值 | 终值现值 | 企业价值 | 股权价值 | 每股价值（元） | 终值现值占比 |")
            lines.append("| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
            for sc in details["scenarios"]:
                lines.append(
                    f"| {_md(sc['name'])} | {_fmt_pct(sc['wacc']*100, 2)} | {_fmt_pct(sc['terminal_growth']*100, 2)} | "
                    f"{_fmt(sc['pv_explicit'])} | {_fmt(sc['pv_terminal'])} | {_fmt(sc['enterprise_value'])} | "
                    f"{_fmt(sc['equity_value'])} | {_fmt(sc['per_share'])} | {_fmt_pct(sc['terminal_value_share_pct'], 1)} |"
                )
            lines.append("")
            base_sc = next(sc for sc in details["scenarios"] if sc["name"] == details["base_scenario"])
            lines.append("基准情景现金流折现：")
            lines.append("")
            lines.append("| 预测年 | FCFF（亿元） | 折现现值（亿元） |")
            lines.append("| ---: | ---: | ---: |")
            for row in base_sc["schedule"]:
                lines.append(f"| {row['year']} | {_fmt(row['fcff'])} | {_fmt(row['pv'])} |")
            lines.append("")
            sens = details["sensitivity"]
            header = "| WACC \\ 永续增长 | " + " | ".join(_fmt_pct(g * 100, 2) for g in sens["growth_values"]) + " |"
            lines.append(f"基准情景单因素敏感性（每股价值，元/股；WACC ±1.0 pct，永续增长 ±0.5 pct）：")
            lines.append("")
            lines.append(header)
            lines.append("| ---: | " + " | ".join("---:" for _ in sens["growth_values"]) + " |")
            for w, row in zip(sens["wacc_values"], sens["price_matrix"]):
                lines.append(f"| {_fmt_pct(w * 100, 2)} | " + " | ".join(_fmt(x) for x in row) + " |")
            lines.append("")
        elif item["type"] == "ddm":
            lines.append(f"- 基准情景：{_md(details['base_scenario'])}；DPS、每股价值单位为元/股。")
            lines.append("")
            lines.append("| 情景 | DPS0 | 股权成本 Ke | 高增长 g1 | 高增长年数 | 永续增长 g2 | 股利现值 | 终值现值 | 每股价值（元） | 终值现值占比 |")
            lines.append("| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
            for sc in details["scenarios"]:
                lines.append(
                    f"| {_md(sc['name'])} | {_fmt(sc['dps0'])} | {_fmt_pct(sc['cost_of_equity']*100, 2)} | "
                    f"{_fmt_pct(sc['high_growth']*100, 2)} | {sc['high_growth_years']} | {_fmt_pct(sc['terminal_growth']*100, 2)} | "
                    f"{_fmt(sc['pv_dividends'])} | {_fmt(sc['pv_terminal'])} | {_fmt(sc['per_share'])} | {_fmt_pct(sc['terminal_value_share_pct'], 1)} |"
                )
            lines.append("")
            base_sc = next(sc for sc in details["scenarios"] if sc["name"] == details["base_scenario"])
            if base_sc["schedule"]:
                lines.append("基准情景高增长阶段股利：")
                lines.append("")
                lines.append("| 预测年 | 每股股利（元） | 折现现值（元） |")
                lines.append("| ---: | ---: | ---: |")
                for row in base_sc["schedule"]:
                    lines.append(f"| {row['year']} | {_fmt(row['dps'])} | {_fmt(row['pv'])} |")
                lines.append("")
            sens = details["sensitivity"]
            lines.append("基准情景敏感性（每股价值，元/股；Ke ±1.0 pct，永续增长 ±0.5 pct）：")
            lines.append("")
            lines.append("| Ke \\ 永续增长 | " + " | ".join(_fmt_pct(g * 100, 2) for g in sens["growth_values"]) + " |")
            lines.append("| ---: | " + " | ".join("---:" for _ in sens["growth_values"]) + " |")
            for ke, row in zip(sens["cost_of_equity_values"], sens["price_matrix"]):
                lines.append(f"| {_fmt_pct(ke * 100, 2)} | " + " | ".join(_fmt(x) for x in row) + " |")
            lines.append("")
        else:  # rim
            lines.append(
                f"- 基准情景：{_md(details['base_scenario'])}；BVPS、EPS、DPS、每股价值单位为元/股。"
            )
            lines.append("")
            lines.append("| 情景 | 期初 BVPS | Ke | 第1年 ROE | 末年 ROE | 分红率 | 永续增长 | 剩余收益现值 | 终值现值 | 每股价值（元） | 终值现值占比 |")
            lines.append("| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
            for sc in details["scenarios"]:
                payouts = sc["payout_ratio"]
                payout_text = _fmt_pct(payouts[0] * 100, 1) if len(set(payouts)) == 1 else "逐年变化"
                terminal_text = _fmt_pct(sc["terminal_growth"] * 100, 2) if sc["terminal_growth"] is not None else "不设（终值 0）"
                lines.append(
                    f"| {_md(sc['name'])} | {_fmt(sc['book_value_per_share'])} | {_fmt_pct(sc['cost_of_equity']*100, 2)} | "
                    f"{_fmt_pct(sc['roe_forecast'][0]*100, 2)} | {_fmt_pct(sc['roe_forecast'][-1]*100, 2)} | {payout_text} | "
                    f"{terminal_text} | {_fmt(sc['pv_residual'])} | {_fmt(sc['pv_terminal'])} | {_fmt(sc['per_share'])} | "
                    f"{_fmt_pct(sc['terminal_value_share_pct'], 1)} |"
                )
            lines.append("")
            base_sc = next(sc for sc in details["scenarios"] if sc["name"] == details["base_scenario"])
            lines.append("基准情景账面价值滚动与剩余收益：")
            lines.append("")
            lines.append("| 预测年 | 期初 BVPS | ROE | EPS | 每股股利 DPS | 剩余收益 RI | 期末 BVPS | RI 现值 |")
            lines.append("| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
            for row in base_sc["schedule"]:
                lines.append(
                    f"| {row['year']} | {_fmt(row['begin_book'])} | {_fmt_pct(row['roe']*100, 2)} | {_fmt(row['eps'])} | "
                    f"{_fmt(row['dps'])} | {_fmt(row['residual_income'])} | {_fmt(row['ending_book'])} | {_fmt(row['pv_ri'])} |"
                )
            lines.append("")
        if item["warnings"]:
            for warning in item["warnings"]:
                lines.append(f"- **模型提示：** {_md(warning)}")
            lines.append("")
        if lines and lines[-1] != "":
            lines.append("")
    lines.append("## 四、综合权重与交叉验证")
    lines.append("")
    if comp is not None:
        lines.append("综合区间 = 各正权重方法的（低值, 中枢, 高值）按权重的加权平均；权重在纳入方法内部归一化。")
        lines.append("")
        lines.append("| 纳入方法 | 原始权重 | 归一化权重 | 低值 | 中枢 | 高值 |")
        lines.append("| :--- | ---: | ---: | ---: | ---: | ---: |")
        for row in comp["weights"]:
            lines.append(
                f"| {_md(row['label'])} | {_fmt(row['weight'], 2)} | {_fmt_pct(row['normalized_weight_pct'], 1)} | "
                f"{_fmt(row['low'])} | {_fmt(row['mid'])} | {_fmt(row['high'])} |"
            )
        lines.append("")
        lines.append(
            f"- 综合低值 {_fmt(comp['low'])} 元/股，中枢 {_fmt(comp['mid'])} 元/股，高值 {_fmt(comp['high'])} 元/股；"
            f"区间宽度（高−低）/中枢 = {_fmt_pct(comp['range_width_pct'], 1)}。"
        )
        lines.append(
            f"- 现价 {_fmt(price)} 元/股：相对低沿/中枢/高沿分别为 "
            f"{_fmt_pct(comp['low_upside_pct'], 1, True)} / {_fmt_pct(comp['mid_upside_pct'], 1, True)} / {_fmt_pct(comp['high_upside_pct'], 1, True)}。"
        )
        for item in comp["margin_of_safety"]:
            lines.append(
                f"- 要求较中枢折价 {_fmt_pct(item['rate_pct'], 0)}：对应 {_fmt(item['price_from_mid'])} 元/股"
                f"（对低/高沿同幅折价为 {_fmt(item['price_from_low'])} / {_fmt(item['price_from_high'])} 元/股）。"
            )
    else:
        lines.append("没有正权重方法，无综合结果。")
    lines.append("")
    lines.append("## 五、输入数据来源")
    lines.append("")
    sources = meta.get("data_sources", [])
    if not sources:
        lines.append("- 未在 `meta.data_sources` 中登记来源。最终报告不得省略关键数据的来源与日期。")
    else:
        for source in sources:
            if isinstance(source, dict):
                parts = []
                for key in ("item", "value", "source", "date", "url"):
                    if key in source and source[key] not in (None, ""):
                        parts.append(f"{key}={_md(source[key])}")
                extras = [f"{_md(k)}={_md(v)}" for k, v in source.items() if k not in {"item", "value", "source", "date", "url"}]
                lines.append("- " + ("；".join(parts + extras) if parts + extras else _md(source)))
            else:
                lines.append(f"- {_md(source)}")
    lines.append("")
    lines.append("## 六、模型提示与待核验事项")
    lines.append("")
    if result["warnings"]:
        for warning in result["warnings"]:
            lines.append(f"- {_md(warning)}")
    else:
        lines.append("- 算术校验未触发额外警告；仍须人工核验数据来源、可比性与假设合理性。")
    lines.append("- 模型没有自动核验输入数据真实性、会计口径、可比公司选择或预测可实现性。")
    lines.append("- 相对估值回答“市场如何定价”，绝对估值回答“在给定假设下值多少”；技术面与情绪面只用于风控/择时辅助，不进入本底稿的综合区间。")
    lines.append("")
    lines.append("---")
    lines.append("生成工具：`scripts/valuation.py`。定量结果以同次运行输出的 JSON 为准，展示四舍五入不改变计算结果。")
    lines.append("")
    return "\n".join(lines)


def _reject_constant(token: str) -> None:
    raise ValuationError(f"JSON 中不允许 {token}；请使用有限数字")


def _write_text(path_value: str, text: str) -> Path:
    path = Path(path_value)
    if path.parent and str(path.parent) not in ("", "."):
        path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    return path


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(
        description="A股估值计算器：输入透明假设 JSON，输出 JSON 结果与 Markdown 计算底稿。"
    )
    parser.add_argument("input", help="输入 JSON 文件路径")
    parser.add_argument("-o", "--output", help="Markdown 底稿输出路径；省略时打印到标准输出")
    parser.add_argument("--json-out", help="结构化 JSON 结果输出路径")
    args = parser.parse_args(argv)
    try:
        with open(args.input, "r", encoding="utf-8-sig") as handle:
            data = json.load(handle, parse_constant=_reject_constant)
    except (OSError, json.JSONDecodeError, ValuationError) as exc:
        print(f"无法读取输入 JSON：{exc}", file=sys.stderr)
        return 2
    try:
        result = valuate(data)
    except ValuationError as exc:
        print(f"估值输入错误：{exc}", file=sys.stderr)
        return 2
    markdown = render_markdown(result)
    json_text = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    try:
        if args.json_out:
            _write_text(args.json_out, json_text)
        if args.output:
            _write_text(args.output, markdown)
            print(f"估值计算完成：\n- Markdown 底稿：{args.output}" + (f"\n- JSON 结果：{args.json_out}" if args.json_out else ""))
        else:
            sys.stdout.write(markdown)
    except OSError as exc:
        print(f"无法写入输出文件：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
