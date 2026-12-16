"""Графики компрессора по выбранной паре TOP-10 ВНА (по умолчанию первой)."""
from __future__ import annotations

from dataclasses import dataclass
import math
import re
from numbers import Integral

import numpy as np
import pandas as pd
from openpyxl.cell import WriteOnlyCell
from openpyxl.chart import Reference, ScatterChart, Series
from openpyxl.chart.axis import ChartLines, NumericAxis
from openpyxl.chart.data_source import NumData, NumVal
from openpyxl.chart.legend import LegendEntry
from openpyxl.chart.layout import Layout, ManualLayout
from openpyxl.chart.shapes import GraphicalProperties
from openpyxl.chart.text import RichText
from openpyxl.chart.trendline import Trendline
from openpyxl.drawing.line import LineProperties
from openpyxl.drawing.text import (
    CharacterProperties, Font as DrawingFont, Paragraph, ParagraphProperties,
    RichTextProperties,
)
from openpyxl.utils.datetime import to_excel
from openpyxl.styles import Alignment, Font, PatternFill
from chart_text import FONT_SIZE, fitted_label_layout, label_series, rich_text
from chart_layout import cell_anchor, cell_size_points
from excel_chart_shapes import ChartShapes
from vna_units import vna_unit

DATA_COLUMNS = (
    ("date", "Дата"), ("vna", "ВНА, %"), ("t", "tнк, °C"),
    ("p", "Pнк, мбар"), ("eta", "КПД компрессора, %"), ("pi_k", "πк"),
    ("excel_row", "Строка исходного Excel"),
)
CHART_ROWS = 40
LABEL_SIZE = 1400
TREND_END_NAMES = ("Начало трендов", "Конец трендов")


@dataclass
class CompressorPlot:
    period: int
    points: pd.DataFrame
    top: pd.Series
    vna_lower: float
    vna_upper: float
    t_lower: float
    t_upper: float
    p_lower: float
    p_upper: float
    data_first: int = 6
    vna_unit: str = "%"
    algorithm: int = 1

    @property
    def pair_rank(self):
        return int(self.top.get("rank", 1))


@dataclass(frozen=True)
class CompressorTrendEnd:
    date: pd.Timestamp
    eta: float
    pi_k: float


def compressor_trend_ends(plot):
    """Evaluate both plotted regressions at the first and last visible timestamps."""
    dates = plot.points["date"]
    first, last = dates.min(), dates.max()
    if not first < last:
        return ()
    day = pd.Timedelta(days=1)
    days = (dates - first) / day
    slope, intercept = np.polyfit(days, plot.points[["eta", "pi_k"]].to_numpy(dtype=float), 1)
    first_eta, first_pi = intercept
    last_eta, last_pi = slope * ((last - first) / day) + intercept
    return (
        CompressorTrendEnd(first, float(first_eta), float(first_pi)),
        CompressorTrendEnd(last, float(last_eta), float(last_pi)),
    )


def compressor_tables_by_period(top10_results):
    return {int(table.attrs.get("period_number", position)): table
            for position, table in enumerate(top10_results or (), 1) if table is not None}


def compressor_empty_reason(table):
    return (table.attrs.get("empty_reason") if table is not None else None) or "Нет подходящих пар."


def selected_compressor_pairs(top10_results, pair_ranks=None):
    """Resolve ranks without sorting, changing or removing TOP-10 rows."""
    by_period = {
        int(table.attrs["period_number"]): table
        for table in (top10_results or [])
        if table is not None and not table.empty and "period_number" in table.attrs
    }
    selected = {number: table.iloc[0] for number, table in by_period.items()}
    for number, rank in (pair_ranks or {}).items():
        if (isinstance(number, bool) or not isinstance(number, Integral) or number < 1 or
                isinstance(rank, bool) or not isinstance(rank, Integral) or rank < 1):
            raise ValueError("Период и номер пары должны быть положительными целыми числами.")
        if number not in by_period:
            raise ValueError(f"Нет ТОП-10 ВНА для периода {number}.")
        table = by_period[number]
        matching = table.loc[table["rank"] == rank] if "rank" in table else table.iloc[:1] if rank == 1 else table.iloc[:0]
        if len(matching) != 1:
            raise ValueError(f"В периоде {number} нет однозначной пары №{rank}.")
        selected[number] = matching.iloc[0]
    return selected


def prepare_compressor_plots(values, periods, top10_results, pair_ranks=None, *, algorithms=None):
    """Apply the existing filters to the chosen pair of each period."""
    if values is None or values.empty or periods is None or periods.empty:
        return []
    by_period = selected_compressor_pairs(top10_results, pair_ranks)
    plots = []
    dates = pd.to_datetime(values["date"], errors="coerce")
    for period in periods.itertuples(index=False):
        number = int(period.period)
        top = by_period.get(number)
        if top is None:
            continue
        interval = str(top["vna_interval"]).removesuffix("°").strip()
        match = re.fullmatch(r"([+-]?\d+(?:[.,]\d+)?)-([+-]?\d+(?:[.,]\d+)?)", interval)
        if match is None:
            raise ValueError(f"Некорректный интервал ВНА «{interval}».")
        lower, upper = (float(bound.replace(",", ".")) for bound in match.groups())
        t_lower, t_upper = sorted((float(top["t_1"]), float(top["t_2"])))
        p_lower, p_upper = sorted((float(top["p_1"]), float(top["p_2"])))
        vna = pd.to_numeric(values["vna"], errors="coerce")
        temperature = pd.to_numeric(values["t"], errors="coerce").round(3)
        pressure = pd.to_numeric(values["p"], errors="coerce").round(3)
        # Граница интервала ВНА справа открыта, как в поиске TOP-10.
        in_period = (values["period"] == number) if "period" in values else (
            (dates >= pd.Timestamp(period.date_start)) &
            (dates <= pd.Timestamp(period.date_end))
        )
        selected = values.loc[
            in_period & vna.ge(lower) & vna.lt(upper) &
            temperature.between(t_lower, t_upper) &
            pressure.between(p_lower, p_upper)
        ].copy()
        if selected.empty:
            continue
        selected["date"] = pd.to_datetime(selected["date"], errors="coerce")
        selected["pi_k"] = pd.to_numeric(selected["pi_k"], errors="coerce")
        selected["eta"] = pd.to_numeric(selected["eta_compressor"], errors="coerce")
        eta_lower, eta_upper = sorted((float(top["eta_1"]), float(top["eta_2"])))
        selected = selected.loc[
            selected["date"].notna() & np.isfinite(selected["eta"]) &
            np.isfinite(selected["pi_k"]) &
            selected["eta"].round(3).between(eta_lower, eta_upper)
        ].sort_values("date", kind="stable")
        if selected.empty:
            continue
        plots.append(CompressorPlot(
            number, selected[[key for key, _ in DATA_COLUMNS if key in selected]].reset_index(drop=True),
            top, lower, upper, t_lower, t_upper, p_lower, p_upper, vna_unit=vna_unit(values),
            algorithm=(algorithms or {}).get(number, 1),
        ))
    return plots


def compressor_pair_point_counts(values, periods, top10_results):
    """Count every candidate using exactly the GUI/Excel plot selection."""
    counts = {}
    if periods is None or periods.empty:
        return counts
    for table in top10_results or []:
        if table is None or table.empty or "period_number" not in table.attrs:
            continue
        number = int(table.attrs["period_number"])
        selected_period = periods.loc[periods["period"] == number]
        for position, (_, row) in enumerate(table.iterrows(), 1):
            rank = int(row.get("rank", position))
            plots = prepare_compressor_plots(
                values, selected_period, [table], {number: rank},
            )
            counts[number, rank] = len(plots[0].points) if plots else 0
    return counts


def _criteria(plot, *, multiline=False):
    eta_lower, eta_upper = sorted((float(plot.top["eta_1"]), float(plot.top["eta_2"])))
    parts = [
        f"{plot.vna_lower:.1f} ≤ ВНА < {plot.vna_upper:.1f} {plot.vna_unit}",
        f"{plot.t_lower:.3f} ≤ tнк ≤ {plot.t_upper:.3f} °C",
        f"{plot.p_lower:.3f} ≤ Pнк ≤ {plot.p_upper:.3f} мбар",
        f"{eta_lower:.3f} ≤ ηoi ≤ {eta_upper:.3f} %",
    ]
    return ("\n" if multiline else "; ").join(parts)


def _chart_number(value):
    return f"{value:.1f}".replace(".", ",")


def _chart_criteria(plot):
    number = _chart_number
    return (
        f"{number(plot.vna_lower)} {plot.vna_unit} ≤ ВНА ≤ {number(plot.vna_upper)} {plot.vna_unit} = const.\n"
        f"{number(plot.t_lower)} °С ≤ tнк ≤ {number(plot.t_upper)} °С\n"
        f"{number(plot.p_lower)} мбар ≤ Pнк ≤ {number(plot.p_upper)} мбар"
    )


def _write_data_sheets(book, plots):
    sheets = {}
    if not plots:
        return sheets
    sheet = book.create_sheet("Данные компрессора")
    sheet.sheet_view.showGridLines = False
    sheet.freeze_panes = "A6"
    for index, width in enumerate((23, 14, 17, 20, 26, 16, 24), start=1):
        sheet.column_dimensions[_letter(index)].width = width
    offset = 0
    for plot in plots:
        sheet.row_dimensions[offset + 1].height = 26
        sheet.row_dimensions[offset + 2].height = 45
        sheet.merged_cells.add(f"A{offset + 1}:G{offset + 1}")
        sheet.merged_cells.add(f"A{offset + 2}:G{offset + 2}")
        def cell(value, *, header=False):
            if value is None or pd.isna(value):
                value = None
            elif isinstance(value, pd.Timestamp):
                value = value.to_pydatetime()
            elif isinstance(value, np.generic):
                value = value.item()
            item = WriteOnlyCell(sheet, value=value)
            item.font = Font(name="Calibri", size=11, bold=header,
                             color="FFFFFF" if header else "000000")
            item.alignment = Alignment(vertical="center", wrap_text=True)
            if header:
                item.fill = PatternFill("solid", fgColor="24476A")
            return item
        sheet.append([cell(f"Период {plot.period}. Данные деградации компрессора · "
                           f"Алгоритм {plot.algorithm} · Пара №{plot.pair_rank}")])
        sheet.append([cell(_criteria(plot))])
        sheet.append([cell("Сопоставление границ — на точности TOP-10 (3 знака); значения ниже без округления.")])
        sheet.append([])
        sheet.append([cell(f"ВНА, {plot.vna_unit}" if key == "vna" else title, header=True)
                      for key, title in DATA_COLUMNS])
        plot.data_first = offset + 6
        for record in plot.points.to_dict("records"):
            cells = []
            for key, _ in DATA_COLUMNS:
                item = cell(record.get(key))
                item.number_format = "dd.mm.yyyy hh:mm" if key == "date" else (
                    "0" if key == "excel_row" else "0.000"
                )
                cells.append(item)
            sheet.append(cells)
        sheets[plot.period] = sheet
        sheet.append([])
        sheet.append([])
        offset += 7 + len(plot.points)
    return sheets


def _series(sheet, plot, key, title, color, *, trend=False):
    first = plot.data_first
    last = first + len(plot.points) - 1
    column = [name for name, _ in DATA_COLUMNS].index(key) + 1
    series = Series(
        Reference(sheet, min_col=column, min_row=first, max_row=last),
        Reference(sheet, min_col=1, min_row=first, max_row=last),
        title=title,
    )
    series.xVal.numRef.numCache = NumData(
        formatCode="dd.mm.yyyy", ptCount=len(plot.points),
        pt=[NumVal(idx=i, v=to_excel(date.to_pydatetime()))
            for i, date in enumerate(plot.points["date"])],
    )
    series.yVal.numRef.numCache = NumData(
        ptCount=len(plot.points),
        pt=[NumVal(idx=i, v=float(value)) for i, value in
            enumerate(plot.points[key])],
    )
    series.graphicalProperties.line.noFill = True
    series.marker.symbol = "circle"
    series.marker.size = 3
    series.marker.graphicalProperties.solidFill = color
    series.marker.graphicalProperties.line.solidFill = color
    if trend:
        metric = "КПД" if key == "eta" else "Степень сжатия"
        series.trendline = Trendline(
            trendlineType="linear", name=f"Линейная ({metric})",
            dispEq=False, dispRSqr=False,
        )
        series.trendline.spPr = series.graphicalProperties.__class__()
        series.trendline.spPr.ln.solidFill = color
        series.trendline.spPr.ln.width = 25400
    return series


def _text(size=FONT_SIZE, *, bold=False, centered=False):
    return RichText(
        bodyPr=RichTextProperties(),
        p=[Paragraph(pPr=ParagraphProperties(algn="ctr" if centered else None, defRPr=CharacterProperties(
            sz=size, b=bold, solidFill="000000",
            latin=DrawingFont(typeface="Times New Roman"),
        )), endParaRPr=CharacterProperties(lang="ru-RU"))],
    )


def _format_axis(axis, title):
    axis.delete = False
    axis.title = title
    axis.title.tx.rich = rich_text(title, size=FONT_SIZE, bold=True)
    axis.title.txPr = _text(bold=True)
    axis.txPr = _text()
    axis.tickLblPos = "nextTo"
    axis.spPr = GraphicalProperties(
        ln=LineProperties(solidFill="808080", w=9525),
    )


def _value_scale(axis, values, *, upper=False, trend_values=()):
    """Вмещает измерения и значения регрессии на её концах."""
    low = min((float(values.min()), *trend_values))
    high = max((float(values.max()), *trend_values))
    divisions = 6 if upper else 5
    span = max(float(divisions), 5 * (high - low))
    raw_step = max(1., span / divisions)
    magnitude = 10 ** math.floor(math.log10(raw_step))
    step = next(unit * magnitude for unit in (1, 2, 5, 10)
                if unit * magnitude >= raw_step)
    span = max(divisions, math.ceil(span / step)) * step
    center = (low + high) / 2
    fraction = .70 if upper else .25
    lower = math.floor((center - fraction * span) / step + .5) * step
    axis.scaling.min = lower
    axis.scaling.max = lower + span
    axis.majorUnit = step
    axis.minorUnit = step / 5
    axis.numFmt = "0.0"


def _date_scale(axis, dates):
    first, last = dates.min(), dates.max()
    padding = max(pd.Timedelta(days=1), (last - first) * .1)
    axis.scaling.min = to_excel((first - padding).to_pydatetime())
    axis.scaling.max = to_excel((last + padding).to_pydatetime())
    span = axis.scaling.max - axis.scaling.min
    steps = (1, 2, 3, 5, 7, 10, 14, 20, 25, 30, 50, 60, 90, 100, 150, 200, 365)
    axis.majorUnit = min(steps, key=lambda step: abs(span / step + 1 - 9))
    axis.minorUnit = axis.majorUnit / 5


def _add_annotations(chart, secondary, plot, chart_size, ends):
    area = chart.layout.manualLayout

    def chart_x(moment):
        scale = chart.x_axis.scaling
        fraction = (to_excel(moment.to_pydatetime()) - scale.min) / (scale.max - scale.min)
        return area.x + area.w * fraction

    def chart_y(axis, value):
        scale = axis.scaling
        return area.y + area.h * (scale.max - value) / (scale.max - scale.min)

    def label_layout(text, moment, fraction):
        center = chart_x(moment), area.y + area.h * (1 - fraction)
        return fitted_label_layout(text, chart_size, center, size=LABEL_SIZE)

    dates = plot.points["date"]
    middle = dates.min() + (dates.max() - dates.min()) / 2
    criteria = _chart_criteria(plot)
    low, high = chart.y_axis.scaling.min, chart.y_axis.scaling.max
    chart.series.append(label_series(
        middle, low + (high - low) * .90, criteria, dates=True, bold=True, size=LABEL_SIZE,
        layout=label_layout(criteria, middle, .90),
    ))
    chart.legend.legendEntry = [LegendEntry(idx=1, delete=True)]

    if not ends:
        return
    shapes = ChartShapes()
    for name, end in zip(TREND_END_NAMES, ends):
        shapes.add_arrow(f"{name} — стрелка", chart_x(end.date),
                         chart_y(chart.y_axis, end.eta), chart_y(secondary.y_axis, end.pi_k))
    # Put the frames above the arrows so their text remains unobstructed.
    for name, end in zip(TREND_END_NAMES, ends):
        text = f"{end.date:%d.%m.%Y}\nηoi = {_chart_number(end.eta)} %\nπк = {_chart_number(end.pi_k)}"
        shapes.add_label(f"{name} — рамка", text, label_layout(text, end.date, .48).manualLayout,
                         size=LABEL_SIZE)
    chart.chart_shapes = shapes


def add_compressor_charts(sheet, plots, start_row, *, two_columns=True):
    """Добавляет редактируемые Excel-графики и подписи в видимые ячейки."""
    cells = {}
    data_sheets = _write_data_sheets(sheet.parent, plots)
    for index, plot in enumerate(plots):
        column = 1 + (index % 2) * 20 if two_columns else 1
        block_row = start_row + (index // 2 if two_columns else index) * CHART_ROWS
        ends = compressor_trend_ends(plot)
        sheet.merged_cells.add(
            f"{_letter(column)}{block_row}:{_letter(column + 17)}{block_row}"
        )
        cells.setdefault(block_row, {})[column] = (
            f"Период {plot.period}. Деградация компрессора — TOP-{plot.pair_rank} ВНА · Алгоритм {plot.algorithm}", "period"
        )
        sheet.row_dimensions[block_row].height = 25
        criteria = _criteria(plot)
        sheet.merged_cells.add(
            f"{_letter(column)}{block_row + 1}:{_letter(column + 17)}{block_row + 1}"
        )
        cells.setdefault(block_row + 1, {})[column] = (criteria, "body")
        sheet.row_dimensions[block_row + 1].height = 24

        chart = ScatterChart()
        chart.roundedCorners = False
        chart.graphical_properties = GraphicalProperties(
            solidFill="FFFFFF", ln=LineProperties(noFill=True),
        )
        chart.plot_area.spPr = GraphicalProperties(
            solidFill="FFFFFF", ln=LineProperties(solidFill="808080", w=9525),
        )
        chart.scatterStyle = "marker"
        chart.x_axis.axId = 200 + index * 4
        chart.y_axis.axId = 201 + index * 4
        chart.x_axis.crossAx = chart.y_axis.axId
        chart.y_axis.crossAx = chart.x_axis.axId
        _format_axis(chart.x_axis, "Дата")
        chart.x_axis.numFmt = "dd.mm.yyyy"
        chart.x_axis.axPos = "b"
        chart.x_axis.tickLblPos = "low"
        _format_axis(chart.y_axis, "Внутренний относительный КПД ОК, %")
        chart.y_axis.axPos = "l"
        chart.y_axis.crosses = "min"
        _value_scale(chart.y_axis, plot.points["eta"], upper=True,
                     trend_values=tuple(end.eta for end in ends))
        chart.y_axis.majorGridlines = ChartLines(spPr=GraphicalProperties(
            ln=LineProperties(solidFill="000000", w=12700)
        ))
        chart.y_axis.minorGridlines = ChartLines(spPr=GraphicalProperties(
            ln=LineProperties(solidFill="A6A6A6", w=6350)
        ))
        chart.x_axis.majorGridlines = ChartLines(spPr=GraphicalProperties(
            ln=LineProperties(solidFill="000000", w=12700)
        ))
        chart.x_axis.minorGridlines = ChartLines(spPr=GraphicalProperties(
            ln=LineProperties(solidFill="A6A6A6", w=6350)
        ))
        chart.legend.position = "b"
        chart.legend.overlay = False
        chart.legend.txPr = _text()
        chart.legend.layout = Layout(manualLayout=ManualLayout(
            xMode="edge", yMode="edge", x=0.1, y=0.94, w=0.8, h=0.05,
        ))
        chart.layout = Layout(manualLayout=ManualLayout(
            layoutTarget="inner", xMode="edge", yMode="edge",
            x=0.09, y=0.04, w=0.81, h=0.80,
        ))
        chart.visible_cells_only = False
        chart.display_blanks = "gap"
        _date_scale(chart.x_axis, plot.points["date"])
        chart.series.append(_series(
            data_sheets[plot.period], plot, "eta", "КПД", "00B050", trend=bool(ends)
        ))

        secondary = ScatterChart()
        secondary.scatterStyle = "marker"
        secondary.x_axis = NumericAxis(
            axId=203 + index * 4, crossAx=202 + index * 4,
            axPos="b", delete=True,
        )
        secondary.x_axis.majorGridlines = None
        secondary.x_axis.minorGridlines = None
        secondary.y_axis.axId = 202 + index * 4
        secondary.y_axis.crossAx = secondary.x_axis.axId
        secondary.y_axis.axPos = "r"
        secondary.y_axis.crosses = "max"
        _format_axis(secondary.y_axis, "Степень повышения давления, о.е.")
        _value_scale(secondary.y_axis, plot.points["pi_k"],
                     trend_values=tuple(end.pi_k for end in ends))
        secondary.y_axis.majorGridlines = None
        secondary.y_axis.minorGridlines = None
        secondary.x_axis.scaling.min = chart.x_axis.scaling.min
        secondary.x_axis.scaling.max = chart.x_axis.scaling.max
        secondary.series.append(_series(
            data_sheets[plot.period], plot, "pi_k", "Степень сжатия", "7030A0", trend=bool(ends)
        ))
        _add_annotations(chart, secondary, plot,
                         cell_size_points(sheet, column, block_row + 3, 18, 32), ends)
        chart += secondary
        first_trend = sum(len(part.series) for part in chart._charts)
        trend_count = sum(series.trendline is not None
                          for part in chart._charts for series in part.series)
        chart.legend.legendEntry.extend(
            LegendEntry(idx=first_trend + index, delete=True)
            for index in range(trend_count)
        )
        sheet.add_chart(chart, cell_anchor(column, block_row + 3, 18, 32))

        for offset, (side, end) in enumerate(zip(TREND_END_NAMES, ends)):
            row = block_row + 36 + offset
            sheet.merged_cells.add(
                f"{_letter(column)}{row}:{_letter(column + 17)}{row}"
            )
            text = (
                f"{side} {end.date:%d.%m.%Y %H:%M} · "
                f"ηoi = {end.eta:.2f} % · πк = {end.pi_k:.3f}"
            )
            cells.setdefault(row, {})[column] = (text, "body")
            sheet.row_dimensions[row].height = 25
    if not plots:
        return cells, start_row
    rows = (len(plots) + 1) // 2 if two_columns else len(plots)
    return cells, start_row + rows * CHART_ROWS - 1


def _letter(column):
    from openpyxl.utils import get_column_letter
    return get_column_letter(column)
