"""Render the energy-savings dashboard card as PNG bytes (in memory, nothing written to disk)."""

from __future__ import annotations

import io
from datetime import date, timedelta

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import FancyBboxPatch  # noqa: E402
from matplotlib.ticker import FuncFormatter  # noqa: E402

from .savings_tracker import SavingsReport  # noqa: E402

# Reference palette (light mode): one series → one hue; text in text inks, never series color
SURFACE = "#ffffff"
PAGE = "#f4f5f7"
TEXT = "#191919"
TEXT_2 = "#666666"
GRID = "#e6e6e6"
SERIES = "#257de0"
GOOD = "#0aac23"

plt.rcParams.update(
    {
        "font.family": ["DejaVu Sans", "sans-serif"],
        "axes.edgecolor": GRID,
        "axes.labelcolor": TEXT_2,
        "xtick.color": TEXT_2,
        "ytick.color": TEXT,
        "axes.spines.top": False,
        "axes.spines.right": False,
    }
)

RU_MONTHS = ["янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"]


def fmt_num(value: float, digits: int = 0) -> str:
    s = f"{value:,.{digits}f}".replace(",", " ")
    return s.replace(".", ",") if digits else s


def fmt_money(value: float, currency: str) -> str:
    if currency == "$":
        return f"${fmt_num(value, 2)}"
    return f"{fmt_num(value, 0 if value >= 100 else 2)} {currency}"


def fmt_date(d: date) -> str:
    return f"{d.day} {RU_MONTHS[d.month - 1]}"


def _card(fig, x, y, w, h):
    fig.patches.append(
        FancyBboxPatch(
            (x, y), w, h, boxstyle="round,pad=0,rounding_size=0.012",
            transform=fig.transFigure, facecolor=SURFACE, edgecolor="#e3e5e8", linewidth=1, zorder=-10,
        )
    )


def _day_series(report: SavingsReport) -> list[tuple[date, float]]:
    if not report.by_day and report.period == "today":
        return []
    start = report.local_start
    end = report.local_end
    if report.by_day:
        start = min(start, min(report.by_day))
    days = []
    d = start
    while d <= end:
        days.append((d, report.by_day.get(d, 0.0)))
        d += timedelta(days=1)
    if report.period == "year" and len(days) > 60:  # aggregate to months
        months: dict[tuple[int, int], float] = {}
        for d, v in days:
            months[(d.year, d.month)] = months.get((d.year, d.month), 0.0) + v
        return [(date(y, m, 1), v) for (y, m), v in sorted(months.items())]
    return days


def render_dashboard(report: SavingsReport, title: str = "Экономия энергии") -> bytes:
    W, H, DPI = 1200, 1500, 150
    fig = plt.figure(figsize=(W / DPI, H / DPI), dpi=DPI, facecolor=PAGE)

    # ---- header ----
    fig.text(0.06, 0.955, title, fontsize=17, fontweight="bold", color=TEXT, va="top")
    subtitle = f"{report.period_label.capitalize()} · {fmt_date(report.local_start)} — {fmt_date(report.local_end)}"
    fig.text(0.06, 0.918, subtitle, fontsize=9.5, color=TEXT_2, va="top")

    # ---- hero + stat tiles ----
    _card(fig, 0.05, 0.735, 0.90, 0.16)
    fig.text(0.08, 0.865, "Сэкономлено за период", fontsize=9, color=TEXT_2, va="top")
    hero = fmt_money(report.total_money, report.currency) if report.tariff > 0 else f"{fmt_num(report.total_kwh, 2)} кВт·ч"
    fig.text(0.08, 0.835, hero, fontsize=30, fontweight="bold", color=TEXT, va="top")
    if report.tariff <= 0:
        fig.text(0.08, 0.762, "Укажите тариф в настройках аддона, чтобы видеть сумму", fontsize=8, color=TEXT_2)

    tiles = [
        ("Энергия", f"{fmt_num(report.total_kwh, 2)} кВт·ч"),
        ("Отключений", fmt_num(report.events) if report.source == "addon_tracker" else "—"),
        ("Тариф", f"{fmt_num(report.tariff, 2)} {report.currency}/кВт·ч" if report.tariff > 0 else "не задан"),
    ]
    for i, (label, value) in enumerate(tiles):
        x = 0.60
        y = 0.865 - i * 0.042
        fig.text(x, y, label, fontsize=8.5, color=TEXT_2, va="top")
        fig.text(0.92, y, value, fontsize=9.5, color=TEXT, va="top", ha="right", fontweight="bold")

    if report.total_kwh <= 0:
        _card(fig, 0.05, 0.08, 0.90, 0.63)
        fig.text(0.5, 0.42, "Нет данных об экономии за период", fontsize=13, color=TEXT, ha="center")
        fig.text(
            0.5, 0.385,
            "Экономия фиксируется, когда автоматизация выключает свет или климат\n"
            "в комнате без людей (по датчикам присутствия).",
            fontsize=8.5, color=TEXT_2, ha="center", va="top", linespacing=1.5,
        )
        return _to_png(fig)

    # ---- by area (horizontal bars, sorted) ----
    areas = sorted(report.by_area.items(), key=lambda kv: kv[1], reverse=True)
    if len(areas) > 8:
        other = sum(v for _, v in areas[7:])
        areas = areas[:7] + [("Другие", other)]
    _card(fig, 0.05, 0.415, 0.90, 0.30)
    fig.text(0.08, 0.698, "По комнатам, кВт·ч", fontsize=10.5, fontweight="bold", color=TEXT, va="top")
    ax1 = fig.add_axes([0.25, 0.44, 0.62, 0.225], facecolor=SURFACE)
    names = [a for a, _ in areas][::-1]
    values = [v for _, v in areas][::-1]
    bar_h = 0.62 if len(areas) > 2 else 0.4
    ax1.barh(names, values, height=bar_h, color=SERIES, edgecolor=SURFACE, linewidth=2)
    vmax = max(values) or 1
    for yi, v in enumerate(values):
        share = v / report.total_kwh * 100 if report.total_kwh else 0
        ax1.text(v + vmax * 0.015, yi, f"{fmt_num(v, 2)}  ·  {share:.0f}%", va="center", fontsize=8, color=TEXT)
    ax1.set_xlim(0, vmax * 1.28)
    ax1.xaxis.set_visible(False)
    ax1.spines[["bottom", "left"]].set_visible(False)
    ax1.tick_params(axis="y", length=0, labelsize=9, pad=8)

    # ---- by day (columns) ----
    days = _day_series(report)
    _card(fig, 0.05, 0.08, 0.90, 0.315)
    unit_label = "По месяцам, кВт·ч" if report.period == "year" and days and days[0][0].day == 1 and len(days) < 20 else "По дням, кВт·ч"
    fig.text(0.08, 0.378, unit_label, fontsize=10.5, fontweight="bold", color=TEXT, va="top")
    ax2 = fig.add_axes([0.11, 0.125, 0.80, 0.21], facecolor=SURFACE)
    if days:
        xs = list(range(len(days)))
        vals = [v for _, v in days]
        ax2.bar(xs, vals, width=0.8, color=SERIES, edgecolor=SURFACE, linewidth=1 if len(days) > 20 else 2)
        peak = max(range(len(vals)), key=lambda i: vals[i])
        if vals[peak] > 0:
            ax2.annotate(
                fmt_num(vals[peak], 2), (peak, vals[peak]), xytext=(0, 4), textcoords="offset points",
                ha="center", fontsize=7.5, color=TEXT,
            )
        step = max(1, len(days) // 8)
        ticks = xs[::step]
        monthly = unit_label.startswith("По месяцам")
        ax2.set_xticks(ticks)
        ax2.set_xticklabels(
            [RU_MONTHS[days[i][0].month - 1] if monthly else fmt_date(days[i][0]) for i in ticks], fontsize=7.5
        )
        ax2.set_ylim(0, (max(vals) or 1) * 1.18)
        ax2.set_xlim(-0.6, len(days) - 0.4)
    ax2.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:g}".replace(".", ",")))
    ax2.yaxis.grid(True, color=GRID, linewidth=0.8)
    ax2.set_axisbelow(True)
    ax2.spines[["left"]].set_visible(False)
    ax2.tick_params(axis="y", length=0, labelsize=7.5, colors=TEXT_2)
    ax2.tick_params(axis="x", length=0)

    source = "сенсоры экономии Home Assistant" if report.source == "ha_sensors" else "журнал отключений по датчикам присутствия"
    fig.text(0.06, 0.04, f"Источник: {source}", fontsize=7.5, color=TEXT_2)
    return _to_png(fig)


def _to_png(fig) -> bytes:
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=fig.dpi, facecolor=fig.get_facecolor())
    plt.close(fig)
    return buf.getvalue()
