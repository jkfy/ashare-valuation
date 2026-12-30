#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Render auditable eight-year A-share history charts.

The script is deliberately offline: it does not fetch prices, financials or
valuation multiples.  It consumes a strict JSON sheet whose values have
already been collected with a source and an as-of date, then produces:

  1. a dual-axis chart of an actual share-price line over performance bars;
  2. a PE (TTM) history line with the window mean and +/- one sample standard
     deviation lines.

The eight-year window ends at ``meta.as_of``.  If less history is available,
every available in-window observation is used.  Chart arithmetic is done
here, not by hand.  Rendering requires matplotlib and a CJK font; the core
valuation calculator in ``valuation.py`` remains standard-library only.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import statistics
import sys
from datetime import date
from pathlib import Path
from typing import Any, Iterable

try:  # Keep import failures readable and actionable.
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt
    from matplotlib import font_manager
    from matplotlib.patches import FancyBboxPatch
    from matplotlib.ticker import FuncFormatter, MaxNLocator

    MPL_IMPORT_ERROR: ImportError | None = None
except ImportError as exc:  # pragma: no cover - depends on the host
    MPL_IMPORT_ERROR = exc
    matplotlib = None  # type: ignore[assignment]
    mdates = None  # type: ignore[assignment]
    plt = None  # type: ignore[assignment]
    font_manager = None  # type: ignore[assignment]
    FancyBboxPatch = None  # type: ignore[assignment]
    FuncFormatter = None  # type: ignore[assignment]
    MaxNLocator = None  # type: ignore[assignment]


WINDOW_YEARS = 8
MAX_SOURCE_NOTE = 80
MAX_NOTE = 100
ALLOWED_FORMATS = ("png", "svg")
ALLOWED_CHARTS = ("all", "price_performance", "pe_band")

FONT_CANDIDATES = (
    "Microsoft YaHei",
    "Microsoft YaHei UI",
    "Noto Sans CJK SC",
    "Noto Sans SC",
    "Source Han Sans SC",
    "PingFang SC",
    "WenQuanYi Micro Hei",
    "SimHei",
    "DengXian",
    "Arial Unicode MS",
)

FIG_SIZE = (12.8, 7.7)
FIG_DPI = 170

COLORS = {
    "page": "#f2f5fb",
    "card_edge": "#e3e9f3",
    "title": "#172033",
    "text": "#475569",
    "muted": "#64748b",
    "grid": "#e7edf5",
    "blue": "#2f6ff2",
    "price": "#d95d43",
    "gold": "#c7952e",
    "upper": "#d65752",
    "lower": "#2c9c78",
    "note": "#b45309",
}


class ChartError(ValueError):
    """Invalid chart input or an unavailable rendering dependency."""


def _fail(path: str, message: str) -> None:
    raise ChartError(f"{path}: {message}")


def _round(value: float | None, digits: int = 6) -> float | None:
    if value is None:
        return None
    out = round(float(value), digits)
    if abs(out) < 0.5 * 10 ** (-digits):
        return 0.0
    return out


def _require_matplotlib() -> None:
    if MPL_IMPORT_ERROR is not None:
        raise ChartError(
            "缺少绘图依赖 matplotlib。请在当前 Python 环境安装 "
            "`python -m pip install matplotlib` 后重试；不要用示意图替代真实数据。"
        ) from MPL_IMPORT_ERROR


def _mapping(
    value: Any, path: str, *, required: set[str], optional: set[str] | None = None
) -> dict[str, Any]:
    if not isinstance(value, dict):
        _fail(path, "必须是 JSON 对象")
    allowed = required | (optional or set())
    missing = sorted(required - set(value))
    if missing:
        _fail(path, f"缺少字段 {', '.join(missing)}")
    unknown = sorted(set(value) - allowed)
    if unknown:
        _fail(path, f"未知字段 {', '.join(unknown)}")
    return value


def _list(value: Any, path: str) -> list[Any]:
    if not isinstance(value, list):
        _fail(path, "必须是数组")
    if not value:
        _fail(path, "不能为空数组")
    return value


def _text(value: Any, path: str, *, max_length: int) -> str:
    if not isinstance(value, str):
        _fail(path, "必须是字符串")
    text = value.strip()
    if not text:
        _fail(path, "不能为空")
    if len(text) > max_length:
        _fail(path, f"长度不能超过 {max_length} 个字符")
    return text


def _number(value: Any, path: str, *, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _fail(path, "必须是数字（JSON number），不能是字符串或布尔值")
    number = float(value)
    if not math.isfinite(number):
        _fail(path, "必须是有限数字")
    if positive and number <= 0:
        _fail(path, "必须大于 0")
    return number


def _parse_date(value: Any, path: str) -> date:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        _fail(path, "必须是 YYYY-MM-DD 格式的日期字符串")
    try:
        return date.fromisoformat(value)
    except ValueError:
        _fail(path, "不是有效日历日期")
    raise AssertionError("unreachable")


def _eight_year_cutoff(end: date) -> date:
    """Return the exclusive start of the trailing eight-year window."""
    try:
        return end.replace(year=end.year - WINDOW_YEARS)
    except ValueError:  # 29 February -> 28 February in the non-leap target year
        return date(end.year - WINDOW_YEARS, 2, 28)


def _appears_short_history(rows: list[dict[str, Any]], cutoff: date) -> bool:
    """Distinguish a full window from a genuinely shorter available history.

    The first valid observation can naturally sit after the exclusive cutoff:
    weekends, exchange holidays, month ends or quarter ends.  Comparing the
    opening gap with the series' own median spacing avoids labelling a full
    eight-year weekly series as "short" merely because the cutoff was a Sunday.
    """
    dates = [row["date"] for row in rows]
    if dates[0] <= cutoff:
        return False
    if len(dates) < 2:
        return True
    gaps = [(dates[i] - dates[i - 1]).days for i in range(1, len(dates))]
    spacing = statistics.median(gaps)
    return (dates[0] - cutoff).days > spacing * 1.6 + 7


def _validate_meta(data: Any) -> dict[str, Any]:
    root = _mapping(
        data,
        "$",
        required={"meta"},
        optional={"price_performance", "pe_band"},
    )
    meta_in = _mapping(
        root["meta"],
        "meta",
        required={"stock_code", "stock_name", "as_of", "source_note"},
        optional={"note", "data_sources"},
    )
    code = _text(meta_in["stock_code"], "meta.stock_code", max_length=6)
    if not re.fullmatch(r"\d{6}", code):
        _fail("meta.stock_code", "必须是 6 位数字字符串")
    name = _text(meta_in["stock_name"], "meta.stock_name", max_length=40)
    as_of_text = meta_in["as_of"]
    as_of = _parse_date(as_of_text, "meta.as_of")
    source_note = _text(
        meta_in["source_note"], "meta.source_note", max_length=MAX_SOURCE_NOTE
    )
    note = ""
    if "note" in meta_in and meta_in["note"] is not None:
        note = _text(meta_in["note"], "meta.note", max_length=MAX_NOTE)
    meta: dict[str, Any] = {
        "stock_code": code,
        "stock_name": name,
        "as_of": as_of.isoformat(),
        "source_note": source_note,
        "note": note,
    }
    if "data_sources" in meta_in:
        # Carried through to the summary for traceability.  The chart footer
        # displays only the concise source_note.
        meta["data_sources"] = meta_in["data_sources"]
    return {"_date": as_of, **meta}


def _dated_series(
    items: Any,
    path: str,
    as_of: date,
    *,
    value_positive: bool = False,
    allow_null_value: bool = False,
    has_period: bool = False,
) -> list[dict[str, Any]]:
    values = _list(items, path)
    required = {"date", "value", "period"} if has_period else {"date", "value"}
    parsed: list[dict[str, Any]] = []
    seen: set[date] = set()
    for index, raw in enumerate(values):
        item_path = f"{path}[{index}]"
        item = _mapping(raw, item_path, required=required)
        day = _parse_date(item["date"], f"{item_path}.date")
        if day > as_of:
            _fail(
                f"{item_path}.date",
                f"晚于 meta.as_of（{as_of.isoformat()}），请先核对点时数据",
            )
        if day in seen:
            _fail(f"{item_path}.date", f"日期重复（{day.isoformat()}）")
        seen.add(day)
        value_in = item["value"]
        if value_in is None and allow_null_value:
            value: float | None = None
        else:
            value = _number(
                value_in, f"{item_path}.value", positive=value_positive
            )
        record: dict[str, Any] = {"date": day, "value": value}
        if has_period:
            record["period"] = _text(
                item["period"], f"{item_path}.period", max_length=24
            )
        parsed.append(record)
    parsed.sort(key=lambda row: row["date"])
    return parsed


def prepare_price_performance(data: Any) -> dict[str, Any]:
    """Validate and window the price/performance chart input."""
    meta = _validate_meta(data)
    as_of: date = meta["_date"]
    if "price_performance" not in data:
        _fail("$", "缺少 price_performance，无法绘制股价 × 业绩图")
    block = _mapping(
        data["price_performance"],
        "price_performance",
        required={"price", "performance"},
    )
    price_obj = _mapping(
        block["price"],
        "price_performance.price",
        required={"label", "unit", "points"},
    )
    perf_obj = _mapping(
        block["performance"],
        "price_performance.performance",
        required={"label", "unit", "bars"},
    )
    price_meta = {
        "label": _text(
            price_obj["label"], "price_performance.price.label", max_length=32
        ),
        "unit": _text(
            price_obj["unit"], "price_performance.price.unit", max_length=16
        ),
    }
    perf_meta = {
        "label": _text(
            perf_obj["label"], "price_performance.performance.label", max_length=32
        ),
        "unit": _text(
            perf_obj["unit"], "price_performance.performance.unit", max_length=16
        ),
    }
    price_all = _dated_series(
        price_obj["points"],
        "price_performance.price.points",
        as_of,
        value_positive=True,
    )
    bars_all = _dated_series(
        perf_obj["bars"],
        "price_performance.performance.bars",
        as_of,
        has_period=True,
    )
    cutoff = _eight_year_cutoff(as_of)
    price = [row for row in price_all if row["date"] > cutoff]
    bars = [row for row in bars_all if row["date"] > cutoff]
    if not price:
        _fail("price_performance.price.points", "最近八年窗口内没有股价数据")
    if not bars:
        _fail("price_performance.performance.bars", "最近八年窗口内没有业绩柱数据")

    warnings: list[str] = []
    if _appears_short_history(price_all, cutoff):
        warnings.append(
            f"股价可用历史不足8年，按全部可用价格展示（{price[0]['date'].isoformat()} 至 "
            f"{price[-1]['date'].isoformat()}）。"
        )
    if _appears_short_history(bars_all, cutoff):
        warnings.append(
            f"业绩柱可用历史不足8年，按全部可用数据展示（{bars[0]['period']} 至 "
            f"{bars[-1]['period']}，共 {len(bars)} 根）。"
        )
    if price[0]["date"] > bars[0]["date"]:
        warnings.append(
            f"股价序列起点（{price[0]['date'].isoformat()}）晚于首根业绩柱（"
            f"{bars[0]['period']}，{bars[0]['date'].isoformat()}）；请核对上市日期或缺失行情。"
        )
    if all(row["value"] == 0 for row in bars):
        warnings.append("最近八年窗口内的业绩柱全部为 0，请核对原始数据或单位。")
    return {
        "meta": meta,
        "as_of": as_of,
        "cutoff": cutoff,
        "price_meta": price_meta,
        "perf_meta": perf_meta,
        "price": price,
        "bars": bars,
        "warnings": warnings,
    }


def prepare_pe_band(data: Any) -> dict[str, Any]:
    """Validate PE (TTM) history and compute window mean / sample sigma."""
    meta = _validate_meta(data)
    as_of: date = meta["_date"]
    if "pe_band" not in data:
        _fail("$", "缺少 pe_band，无法绘制滚动市盈率与 ±1σ 区间")
    block = _mapping(
        data["pe_band"],
        "pe_band",
        required={"label", "unit", "points"},
    )
    label = _text(block["label"], "pe_band.label", max_length=32)
    unit = _text(block["unit"], "pe_band.unit", max_length=16)
    all_points = _dated_series(
        block["points"],
        "pe_band.points",
        as_of,
        allow_null_value=True,
    )
    cutoff = _eight_year_cutoff(as_of)
    points = [row for row in all_points if row["date"] > cutoff]
    if not points:
        _fail("pe_band.points", "最近八年窗口内没有滚动市盈率数据")

    valid: list[dict[str, Any]] = []
    invalid_count = 0
    for row in points:
        value = row["value"]
        if value is None or value <= 0:
            invalid_count += 1
        else:
            valid.append(row)
    if len(valid) < 2:
        _fail(
            "pe_band.points",
            "最近八年窗口内至少需要 2 个有限且大于 0 的滚动市盈率观测值，"
            "才能计算样本标准差并绘图",
        )

    values = [float(row["value"]) for row in valid]
    n = len(values)
    mean = math.fsum(values) / n
    variance = math.fsum((value - mean) ** 2 for value in values) / (n - 1)
    std = math.sqrt(variance)
    upper = mean + std
    lower = mean - std
    latest = valid[-1]
    zscore = (float(latest["value"]) - mean) / std if std > 0 else None

    warnings: list[str] = []
    if _appears_short_history(all_points, cutoff):
        warnings.append(
            f"滚动市盈率可用历史不足8年，按全部可用数据展示（{points[0]['date'].isoformat()} 至 "
            f"{points[-1]['date'].isoformat()}，有效正PE {n} 个）。"
        )
    if invalid_count:
        warnings.append(
            f"窗口内 {invalid_count} 个滚动市盈率观测为非正数或空值，已从折线断开，"
            "且不纳入均值和标准差；它们通常对应亏损或数据缺失。"
        )
    if std == 0:
        warnings.append("窗口内有效滚动市盈率恒定，样本标准差为0，三条统计线重合。")
    return {
        "meta": meta,
        "as_of": as_of,
        "cutoff": cutoff,
        "label": label,
        "unit": unit,
        "points": points,
        "valid_count": n,
        "invalid_count": invalid_count,
        "mean": mean,
        "std_sample": std,
        "upper_1sd": upper,
        "lower_1sd": lower,
        "latest_date": latest["date"],
        "latest_pe": float(latest["value"]),
        "latest_zscore": zscore,
        "warnings": warnings,
    }


def _choose_font() -> str:
    _require_matplotlib()
    available = {font.name for font in font_manager.fontManager.ttflist}
    for candidate in FONT_CANDIDATES:
        if candidate in available:
            return candidate
    raise ChartError(
        "未找到支持中文的绘图字体。请安装微软雅黑、Noto Sans CJK SC 或 SimHei 等字体，"
        "确保其出现在 matplotlib font_manager 中后重试。"
    )


def _style_rc(font: str) -> None:
    matplotlib.rcParams.update(
        {
            "font.family": "sans-serif",
            "font.sans-serif": [font, "DejaVu Sans"],
            "axes.unicode_minus": False,
            "svg.fonttype": "path",
            "savefig.facecolor": COLORS["page"],
        }
    )


def _axis_label(label: str, unit: str) -> str:
    return f"{label}（{unit}）"


def _new_figure(
    meta: dict[str, Any], title: str, subtitle: str
) -> Any:
    fig = plt.figure(figsize=FIG_SIZE, dpi=FIG_DPI, facecolor=COLORS["page"])
    card = FancyBboxPatch(
        (0.018, 0.020),
        0.964,
        0.950,
        boxstyle="round,pad=0.0,rounding_size=0.022",
        transform=fig.transFigure,
        facecolor="#ffffff",
        edgecolor=COLORS["card_edge"],
        linewidth=1.2,
        zorder=-100,
    )
    fig.add_artist(card)
    fig.text(
        0.065,
        0.921,
        title,
        fontsize=20,
        fontweight="bold",
        color=COLORS["title"],
        ha="left",
        va="center",
    )
    fig.text(
        0.066,
        0.878,
        subtitle,
        fontsize=10.2,
        color=COLORS["muted"],
        ha="left",
        va="center",
    )
    footer = (
        f"数据来源：{meta['source_note']}    ｜    数据截止：{meta['as_of']}    ｜    "
        f"窗口：最近{WINDOW_YEARS}年（不足按全部可用历史）"
    )
    footer_y = 0.070 if meta["note"] else 0.052
    fig.text(
        0.065,
        footer_y,
        footer,
        fontsize=9.2,
        color=COLORS["muted"],
        ha="left",
        va="center",
    )
    if meta["note"]:
        fig.text(
            0.065,
            0.0445,
            f"备注：{meta['note']}",
            fontsize=9.2,
            color=COLORS["note"],
            ha="left",
            va="center",
        )
    return fig


def _style_axes(ax: Any, *, tick_color: str | None = None) -> None:
    for spine in ax.spines.values():
        spine.set_visible(False)
    ax.tick_params(
        axis="both",
        colors=tick_color or COLORS["muted"],
        labelsize=9.5,
        length=0,
        pad=8,
    )
    ax.grid(axis="y", color=COLORS["grid"], linewidth=1.0)
    ax.set_axisbelow(True)


def _date_axis(ax: Any, start: date, end: date) -> None:
    span = (end - start).days
    if span >= 730:
        ax.xaxis.set_major_locator(mdates.YearLocator())
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))
    elif span >= 365:
        ax.xaxis.set_major_locator(mdates.MonthLocator(bymonth=(1, 4, 7, 10)))
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))
    else:
        interval = max(1, math.ceil(max(span, 30) / 30 / 6))
        ax.xaxis.set_major_locator(mdates.MonthLocator(interval=interval))
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))


def _save_figure(
    fig: Any, stem: Path, formats: Iterable[str], *, title: str, description: str
) -> list[str]:
    files: list[str] = []
    try:
        for fmt in formats:
            path = stem.with_name(f"{stem.name}.{fmt}")
            if fmt == "svg":
                # The SVG writer accepts only a small metadata allow-list
                # (Creator/Date); PNG accepts the richer Dublin Core fields.
                metadata = {"Creator": "ashare-valuation/history_charts.py"}
            else:
                metadata = {
                    "Title": title,
                    "Description": description,
                    "Software": "ashare-valuation/history_charts.py",
                }
            fig.savefig(path, format=fmt, dpi=FIG_DPI, metadata=metadata)
            files.append(path.name)
    finally:
        plt.close(fig)
    return files


def _draw_price_performance(
    prepared: dict[str, Any],
    output_dir: Path,
    formats: tuple[str, ...],
) -> tuple[dict[str, Any], list[str]]:
    meta = prepared["meta"]
    as_of: date = prepared["as_of"]
    price = prepared["price"]
    bars = prepared["bars"]
    price_meta = prepared["price_meta"]
    perf_meta = prepared["perf_meta"]
    first_date = min(price[0]["date"], bars[0]["date"])
    last_date = max(price[-1]["date"], bars[-1]["date"])
    price_label = price_meta["label"]
    perf_label = perf_meta["label"]
    title = "业绩 × 股价 双坐标图"
    subtitle = (
        f"{meta['stock_name']}（{meta['stock_code']}）｜{first_date.isoformat()} 至 "
        f"{last_date.isoformat()}｜柱：{perf_label}（{perf_meta['unit']}）｜"
        f"线：{price_label}（{price_meta['unit']}）"
    )
    fig = _new_figure(meta, title, subtitle)
    ax = fig.add_axes((0.080, 0.155, 0.710, 0.635))
    ax2 = ax.twinx()
    _style_axes(ax)
    _style_axes(ax2, tick_color=COLORS["price"])
    ax2.grid(False)
    for spine in ax2.spines.values():
        spine.set_visible(False)

    x_start = first_date
    x_end = max(as_of, last_date)
    span_days = max((x_end - x_start).days, 1)
    pad_days = max(4.0, span_days * 0.018)
    x_min = mdates.date2num(x_start) - pad_days
    x_max = mdates.date2num(x_end) + pad_days
    ax.set_xlim(x_min, x_max)

    bar_x = [mdates.date2num(row["date"]) for row in bars]
    bar_values = [float(row["value"]) for row in bars]
    if len(bar_x) > 1:
        gap = statistics.median(
            [bar_x[i] - bar_x[i - 1] for i in range(1, len(bar_x))]
        )
        bar_width = max(10.0, gap * 0.52)
    else:
        bar_width = max(18.0, min(90.0, (x_max - x_min) * 0.04))
    bars_artist = ax.bar(
        bar_x,
        bar_values,
        width=bar_width,
        color=COLORS["blue"],
        alpha=0.93,
        linewidth=0,
        zorder=2,
    )

    perf_min = min(bar_values)
    perf_max = max(bar_values)
    if perf_max == perf_min == 0:
        ax.set_ylim(-1.0, 1.0)
    else:
        bottom = perf_min * 1.18 if perf_min < 0 else 0.0
        top = perf_max * 1.18 if perf_max > 0 else abs(perf_min) * 0.15
        if top <= bottom:
            top = bottom + 1.0
        ax.set_ylim(bottom, top)

    price_x = [mdates.date2num(row["date"]) for row in price]
    price_values = [float(row["value"]) for row in price]
    (price_line,) = ax2.plot(
        price_x,
        price_values,
        color=COLORS["price"],
        linewidth=2.0,
        solid_capstyle="round",
        zorder=5,
    )
    p_min = min(price_values)
    p_max = max(price_values)
    if p_min == p_max:
        margin = max(abs(p_min) * 0.05, 0.5)
    else:
        margin = (p_max - p_min) * 0.10
    ax2.set_ylim(max(0.0, p_min - margin), p_max + margin)

    ax.set_ylabel(
        _axis_label(perf_label, perf_meta["unit"]),
        color=COLORS["text"],
        fontsize=10.5,
        labelpad=10,
    )
    ax2.set_ylabel(
        _axis_label(price_label, price_meta["unit"]),
        color="#b44b33",
        fontsize=10.5,
        labelpad=10,
    )
    ax.yaxis.set_major_locator(MaxNLocator(nbins=5, min_n_ticks=4))
    ax2.yaxis.set_major_locator(MaxNLocator(nbins=5, min_n_ticks=4))

    def _bar_tick(value: float, _pos: Any) -> str:
        if abs(value) >= 100 or float(value).is_integer():
            return f"{value:,.0f}"
        return f"{value:,.1f}"

    price_decimals = 2 if p_max - p_min < 10 else 1 if p_max < 100 else 0
    ax.yaxis.set_major_formatter(FuncFormatter(_bar_tick))
    ax2.yaxis.set_major_formatter(
        FuncFormatter(lambda value, _pos: f"{value:,.{price_decimals}f}")
    )
    _date_axis(ax, x_start, x_end)
    ax2.tick_params(axis="x", bottom=False, labelbottom=False)

    handles = [bars_artist, price_line]
    labels = [f"{perf_label}（左轴）", f"{price_label}（右轴）"]
    fig.legend(
        handles,
        labels,
        loc="upper left",
        bbox_to_anchor=(0.062, 0.842),
        ncol=2,
        frameon=False,
        fontsize=10.0,
        handlelength=1.25,
        columnspacing=1.7,
        handletextpad=0.55,
    )

    files = _save_figure(
        fig,
        output_dir / f"{meta['stock_code']}_price_performance_8y",
        formats,
        title=f"{meta['stock_name']} {title}",
        description=(
            f"{subtitle}；数据来源：{meta['source_note']}；数据截止：{meta['as_of']}"
        ),
    )
    summary = {
        "actual_start": first_date.isoformat(),
        "actual_end": last_date.isoformat(),
        "price_points": len(price),
        "performance_bars": len(bars),
        "price_label": price_label,
        "price_unit": price_meta["unit"],
        "price_first": _round(price[0]["value"]),
        "price_last": _round(price[-1]["value"]),
        "performance_label": perf_label,
        "performance_unit": perf_meta["unit"],
        "performance_first": _round(float(bars[0]["value"])),
        "performance_last": _round(float(bars[-1]["value"])),
        "performance_periods": {
            "first": bars[0]["period"],
            "last": bars[-1]["period"],
        },
        "files": files,
    }
    return summary, prepared["warnings"]


def _spread_label_positions(
    values: list[float], *, min_gap: float, low: float, high: float
) -> list[float]:
    """Keep descending right-edge labels from colliding."""
    positions = list(values)
    for index in range(1, len(positions)):
        if positions[index - 1] - positions[index] < min_gap:
            positions[index] = positions[index - 1] - min_gap
    if positions[-1] < low:
        shift = low - positions[-1]
        positions = [position + shift for position in positions]
    if positions[0] > high:
        shift = positions[0] - high
        positions = [position - shift for position in positions]
    return positions


def _draw_pe_band(
    prepared: dict[str, Any],
    output_dir: Path,
    formats: tuple[str, ...],
) -> tuple[dict[str, Any], list[str]]:
    meta = prepared["meta"]
    as_of: date = prepared["as_of"]
    points = prepared["points"]
    label = prepared["label"]
    unit = prepared["unit"]
    mean = prepared["mean"]
    std = prepared["std_sample"]
    upper = prepared["upper_1sd"]
    lower = prepared["lower_1sd"]
    first_date = points[0]["date"]
    last_date = points[-1]["date"]
    title = "公司滚动市盈率趋势"
    extra = "；非正或缺失PE已断开" if prepared["invalid_count"] else ""
    subtitle = (
        f"{meta['stock_name']}（{meta['stock_code']}）｜{first_date.isoformat()} 至 "
        f"{last_date.isoformat()}｜有效正PE {prepared['valid_count']} 个｜"
        f"均值±1σ取展示区间内样本（样本标准差）{extra}"
    )
    fig = _new_figure(meta, title, subtitle)
    ax = fig.add_axes((0.080, 0.155, 0.725, 0.635))
    _style_axes(ax)
    ax.set_facecolor("#ffffff")

    x_start = first_date
    x_end = max(as_of, last_date)
    span_days = max((x_end - x_start).days, 1)
    pad_days = max(4.0, span_days * 0.018)
    ax.set_xlim(
        mdates.date2num(x_start) - pad_days,
        mdates.date2num(x_end) + pad_days,
    )

    pe_x = [mdates.date2num(row["date"]) for row in points]
    pe_values = [
        float(row["value"])
        if row["value"] is not None and float(row["value"]) > 0
        else math.nan
        for row in points
    ]
    top_base = max(max((value for value in pe_values if not math.isnan(value))), upper)
    top = max(top_base * 1.14, 1.0)
    ax.set_ylim(0.0, top)

    (pe_line,) = ax.plot(
        pe_x,
        pe_values,
        color=COLORS["blue"],
        linewidth=2.0,
        solid_capstyle="round",
        zorder=4,
    )
    ax.fill_between(
        pe_x,
        pe_values,
        0,
        color=COLORS["blue"],
        alpha=0.065,
        linewidth=0,
        zorder=1,
    )
    mean_line = ax.axhline(
        mean, color=COLORS["gold"], linewidth=1.8, linestyle="--", zorder=2
    )
    upper_line = ax.axhline(
        upper, color=COLORS["upper"], linewidth=1.8, linestyle="--", zorder=2
    )
    lower_line = ax.axhline(
        lower, color=COLORS["lower"], linewidth=1.8, linestyle="--", zorder=2
    )

    latest_x = mdates.date2num(prepared["latest_date"])
    ax.scatter(
        [latest_x],
        [prepared["latest_pe"]],
        s=28,
        color=COLORS["blue"],
        edgecolors="white",
        linewidths=1.2,
        zorder=6,
    )
    ax.set_ylabel(
        _axis_label(label, unit),
        color=COLORS["text"],
        fontsize=10.5,
        labelpad=10,
    )
    ax.yaxis.set_major_locator(MaxNLocator(nbins=5, min_n_ticks=4))
    if top >= 10:
        ax.yaxis.set_major_formatter(FuncFormatter(lambda value, _p: f"{value:,.0f}"))
    else:
        ax.yaxis.set_major_formatter(FuncFormatter(lambda value, _p: f"{value:,.1f}"))
    _date_axis(ax, x_start, x_end)

    handles = [pe_line, mean_line, upper_line, lower_line]
    labels = [label, "均值", "均值 +1σ", "均值 −1σ"]
    fig.legend(
        handles,
        labels,
        loc="upper left",
        bbox_to_anchor=(0.062, 0.842),
        ncol=4,
        frameon=False,
        fontsize=10.0,
        handlelength=1.3,
        columnspacing=1.35,
        handletextpad=0.55,
    )

    yaxis_transform = ax.get_yaxis_transform()
    if std > 1e-12:
        positions = _spread_label_positions(
            [upper, mean, lower],
            min_gap=0.065 * top,
            low=0.035 * top,
            high=0.92 * top,
        )
        entries = [
            (upper, positions[0], f"均值 +1σ  {upper:,.1f}", COLORS["upper"]),
            (mean, positions[1], f"均值  {mean:,.1f}", COLORS["gold"]),
            (lower, positions[2], f"均值 −1σ  {lower:,.1f}", COLORS["lower"]),
        ]
        for true_y, label_y, text, color in entries:
            if abs(label_y - true_y) > 0.003 * top:
                ax.plot(
                    [1.003, 1.008],
                    [true_y, label_y],
                    transform=yaxis_transform,
                    color=color,
                    linewidth=0.8,
                    clip_on=False,
                )
            ax.text(
                1.018,
                label_y,
                text,
                transform=yaxis_transform,
                color=color,
                fontsize=9.8,
                fontweight="semibold",
                va="center",
                ha="left",
                clip_on=False,
            )
    else:
        ax.text(
            1.018,
            mean,
            f"均值±1σ  {mean:,.1f}\nσ=0，三线重合",
            transform=yaxis_transform,
            color=COLORS["gold"],
            fontsize=9.4,
            fontweight="semibold",
            va="center",
            ha="left",
            clip_on=False,
        )

    files = _save_figure(
        fig,
        output_dir / f"{meta['stock_code']}_pe_band_8y",
        formats,
        title=f"{meta['stock_name']} {title}",
        description=(
            f"{subtitle}；数据来源：{meta['source_note']}；数据截止：{meta['as_of']}"
        ),
    )
    summary = {
        "actual_start": first_date.isoformat(),
        "actual_end": last_date.isoformat(),
        "window_start_exclusive": prepared["cutoff"].isoformat(),
        "input_points_in_window": len(points),
        "valid_positive_observations": prepared["valid_count"],
        "excluded_nonpositive_or_missing": prepared["invalid_count"],
        "mean": _round(mean),
        "std_sample": _round(std),
        "upper_1sd": _round(upper),
        "lower_1sd": _round(lower),
        "latest_date": prepared["latest_date"].isoformat(),
        "latest_pe": _round(prepared["latest_pe"]),
        "latest_zscore": _round(prepared["latest_zscore"]),
        "files": files,
    }
    return summary, prepared["warnings"]


def generate_charts(
    data: Any,
    output_dir: str | Path,
    *,
    formats: Iterable[str] = ("png",),
    chart: str = "all",
) -> dict[str, Any]:
    """Validate all requested inputs, render charts and write a summary JSON."""
    _require_matplotlib()
    selected_formats = tuple(formats)
    if not selected_formats:
        _fail("formats", "至少需要一种输出格式")
    for fmt in selected_formats:
        if fmt not in ALLOWED_FORMATS:
            _fail("formats", f"不支持的格式 {fmt!r}，只允许 {ALLOWED_FORMATS}")
    if len(set(selected_formats)) != len(selected_formats):
        _fail("formats", "输出格式不能重复")
    if chart not in ALLOWED_CHARTS:
        _fail("chart", f"不支持的图表 {chart!r}，只允许 {ALLOWED_CHARTS}")

    meta_raw = _validate_meta(data)
    prepared_price = None
    prepared_pe = None
    if chart in ("all", "price_performance"):
        prepared_price = prepare_price_performance(data)
    if chart in ("all", "pe_band"):
        prepared_pe = prepare_pe_band(data)
    font = _choose_font()
    _style_rc(font)

    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    public_meta = {key: value for key, value in meta_raw.items() if key != "_date"}
    cutoff = _eight_year_cutoff(meta_raw["_date"])
    summary: dict[str, Any] = {
        "meta": public_meta,
        "window_years": WINDOW_YEARS,
        "window_start_exclusive": cutoff.isoformat(),
        "window_end": meta_raw["as_of"],
        "data_sources": meta_raw.get("data_sources"),
        "charts_requested": chart,
        "warnings": [],
        "files": [],
    }
    written: list[Path] = []
    try:
        if prepared_price is not None:
            pp_summary, pp_warnings = _draw_price_performance(
                prepared_price, out, selected_formats
            )
            summary["price_performance"] = pp_summary
            summary["warnings"].extend(pp_warnings)
            summary["files"].extend(
                str(out / name) for name in pp_summary["files"]
            )
            written.extend(out / name for name in pp_summary["files"])
        if prepared_pe is not None:
            pe_summary, pe_warnings = _draw_pe_band(
                prepared_pe, out, selected_formats
            )
            summary["pe_band"] = pe_summary
            summary["warnings"].extend(pe_warnings)
            summary["files"].extend(str(out / name) for name in pe_summary["files"])
            written.extend(out / name for name in pe_summary["files"])
        summary_path = out / f"{meta_raw['stock_code']}_chart_summary.json"
        summary_path.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        summary["files"].append(str(summary_path))
    except Exception:
        # Do not leave a half-finished set of charts that looks complete.
        for path in written:
            try:
                path.unlink()
            except OSError:
                pass
        raise
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "由可追溯的离线 JSON 生成8年股价×业绩叠加图与滚动PE±1σ图；"
            "不联网取数，不编造数据。需要 matplotlib 与中文字体。"
        )
    )
    parser.add_argument("input", help="图表输入 JSON 路径")
    parser.add_argument(
        "-o",
        "--output-dir",
        required=True,
        help="PNG/SVG 与 chart_summary.json 的输出目录（不要写进技能目录）",
    )
    parser.add_argument(
        "--format",
        dest="fmt",
        choices=("png", "svg", "both"),
        default="png",
        help="输出格式：png（默认）、svg 或 both",
    )
    parser.add_argument(
        "--chart",
        choices=ALLOWED_CHARTS,
        default="all",
        help="all（默认，两张都画）或只画某一张；数据缺失时单独画另一张并如实说明",
    )
    args = parser.parse_args(argv)
    try:
        input_path = Path(args.input)
        data = json.loads(input_path.read_text(encoding="utf-8-sig"))
        formats = (
            ("png", "svg") if args.fmt == "both" else (args.fmt,)
        )
        summary = generate_charts(
            data, args.output_dir, formats=formats, chart=args.chart
        )
    except (OSError, json.JSONDecodeError, ChartError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    print("图表已生成：")
    for path in summary["files"]:
        print(f"  - {path}")
    if summary["warnings"]:
        print("必须向阅读者披露的警告：")
        for warning in summary["warnings"]:
            print(f"  - {warning}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
