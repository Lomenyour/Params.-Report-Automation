"""Редактируемая Excel-диаграмма перепадов и таблицы граничных точек."""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd
from openpyxl.cell import WriteOnlyCell
from openpyxl.chart import Reference, ScatterChart, Series
from openpyxl.chart.label import DataLabelList
from openpyxl.chart.legend import LegendEntry
from openpyxl.chart.layout import Layout, ManualLayout
from openpyxl.chart.axis import ChartLines, NumericAxis
from openpyxl.chart.data_source import NumData, NumVal
from openpyxl.chart.shapes import GraphicalProperties
from openpyxl.chart.text import RichText
from openpyxl.drawing.line import LineEndProperties, LineProperties
from openpyxl.drawing.text import (
    CharacterProperties, Font as DrawingFont, Paragraph, ParagraphProperties,
    RichTextProperties,
)
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.utils.datetime import to_excel
from openpyxl.worksheet.worksheet import Worksheet

from data_loader import SHORT_NAMES, _map_headers, available_pressure_channels
from chart_events import ChartEvent, PeriodEvent, position_period_events
from chart_text import FONT_SIZE, LABEL_SIZE, RichDataLabel, rich_text
from degradation_chart import (
    add_degradation_chart,
    prepare_degradation_plot,
)
from compressor_degradation_chart import (
    add_compressor_charts,
    prepare_compressor_plots,
)
from rh_chart import prepare_rh_plots, add_rh_charts
from rh_display import RHDisplay
from vna_regression import VNARegressionChoice, VNARegressionWindow
from pressure_style import CHANNEL_COLORS, POWER_COLOR, MAJOR_GRID, MINOR_GRID, date_grid, pressure_grid, power_grid
from vna_units import vna_unit

PRESSURE_CHANNELS = {key: (f"{title}, Па", CHANNEL_COLORS[key]) for key, title in (
    ("vlo", "ВЛО"), ("fgo", "ФГО"), ("fso", "ФСО"), ("fto", "ФТО"), ("fgo_fto", "ФГО+ФТО"),
)}
CHART_WIDTH_CM = 42
CHART_HEIGHT_CM = 18
TABLE_START_ROW = 40
HELPER_START_COLUMN = 50  # AX:BH; правее видимых диаграмм и таблиц.
PERIOD_HELPER_COLUMN = 59  # BG:BH: линии и подписи периодов.
DEGRADATION_CHART_COLUMN = 26  # Z: с зазором справа от диаграммы перепадов.
VISIBLE_LAST_COLUMN = DEGRADATION_CHART_COLUMN + 23  # AW: отступ для печати.


@dataclass
class PressureChartData:
    values: pd.DataFrame
    periods: pd.DataFrame
    boundaries: pd.DataFrame | None
    events: tuple[ChartEvent, ...] = ()
    degradation_values: pd.DataFrame | None = None
    degradation_deltas: pd.DataFrame | None = None
    vna_top10: list[pd.DataFrame] | None = None
    rh_values: pd.DataFrame | None = None
    rh_results: list[dict] | None = None
    compressor_pair_ranks: dict[int, int] | None = None
    compressor_algorithms: dict[int, int] = field(default_factory=dict)
    vna_top10_algorithms: dict[int, list[pd.DataFrame]] | None = None
    compressor_pair_ranks_by_algorithm: dict[int, dict[int, int]] | None = None
    period_events: tuple[PeriodEvent, ...] = ()
    degradation_filters: tuple = ()
    rh_display: RHDisplay = field(default_factory=RHDisplay)
    degradation_secondary: str = "vna"
    compressor_vna_choices: dict[int, VNARegressionChoice] = field(default_factory=dict)
    compressor_vna_windows: dict[int, VNARegressionWindow | None] = field(default_factory=dict)
    compressor_values: pd.DataFrame | None = None

    @property
    def compressor_candidates(self):
        return self.vna_top10_algorithms or {1: self.vna_top10}

    @property
    def compressor_source(self):
        return self.degradation_values if self.compressor_values is None else self.compressor_values


def _number(frame, key):
    if key not in frame:
        return pd.Series(np.nan, index=frame.index)
    return pd.to_numeric(frame[key], errors="coerce")


def pressure_channels(frame):
    """Тот же независимый набор перепадов, что на графике приложения."""
    return available_pressure_channels(frame)


def _source_columns(headers):
    mapped, _ = _map_headers(headers)
    result = {}
    for key, aliases in SHORT_NAMES.items():
        for alias in aliases:
            if alias in mapped:
                result[key] = mapped.index(alias) + 1
                break
    return result


def _text(size=FONT_SIZE, bold=False, centered=False):
    return RichText(
        bodyPr=RichTextProperties(lIns=45000, rIns=45000, tIns=35000, bIns=35000),
        p=[Paragraph(r=[], pPr=ParagraphProperties(
            algn="ctr" if centered else None,
            defRPr=CharacterProperties(
                sz=size, b=bold, solidFill="000000",
                latin=DrawingFont(typeface="Times New Roman"),
            ),
        ), endParaRPr=CharacterProperties(lang="ru-RU"))],
    )


def _grid(color, width):
    return ChartLines(spPr=GraphicalProperties(
        ln=LineProperties(solidFill=color, w=width),
    ))


def _axis_title(axis, title):
    axis.title = title
    axis.title.txPr = _text(bold=True)
    axis.title.tx.rich = rich_text(title, bold=True)


def _cache(values, *, dates=False):
    points = []
    for index, value in enumerate(values):
        if pd.isna(value):
            continue
        if dates:
            value = to_excel(pd.Timestamp(value).to_pydatetime())
        else:
            value = pd.to_numeric(value, errors="coerce")
            if pd.isna(value) or not np.isfinite(value) or value < 0:
                continue
        points.append(NumVal(idx=index, v=float(value)))
    return NumData(formatCode="dd-mm-yyyy" if dates else "General",
                   ptCount=len(values), pt=points)


def _point_series(sheet, key, title, color, frame, index, *, marker="circle"):
    row_count = len(frame)
    x = Reference(sheet, min_col=HELPER_START_COLUMN, min_row=2, max_row=row_count + 1)
    y = Reference(sheet, min_col=HELPER_START_COLUMN + index, min_row=2, max_row=row_count + 1)
    series = Series(y, x, title=title)
    series.xVal.numRef.numCache = _cache(frame["date"], dates=True)
    series.yVal.numRef.numCache = _cache(_number(frame, key))
    series.graphicalProperties.line.noFill = True
    series.marker.symbol = marker
    series.marker.size = 2
    series.marker.graphicalProperties.solidFill = color
    series.marker.graphicalProperties.line.solidFill = color
    series.smooth = False
    return series


def _period_series(sheet, row, points, title, label=False, arrow=False, vertical=False, series_title=None):
    count = len(points)
    x = Reference(sheet, min_col=PERIOD_HELPER_COLUMN, min_row=row, max_row=row + count - 1)
    y = Reference(sheet, min_col=PERIOD_HELPER_COLUMN + 1, min_row=row, max_row=row + count - 1)
    series = Series(y, x, title=title if series_title is None else series_title)
    series.xVal.numRef.numCache = _cache([point[0] for point in points], dates=True)
    series.yVal.numRef.numCache = _cache([point[1] for point in points])
    series.marker.symbol = "none"
    if label:
        series.graphicalProperties.line.noFill = True
        series.dLbls = DataLabelList(
            dLbl=[RichDataLabel(title, vertical=vertical)],
            showSerName=False, showVal=False, showCatName=False,
            showLegendKey=False, dLblPos="ctr", txPr=_text(LABEL_SIZE, centered=True),
            spPr=GraphicalProperties(
                solidFill="FFFFFF", ln=LineProperties(solidFill="000000", w=12700),
            ),
        )
        if vertical:
            series.dLbls.txPr.bodyPr.rot = -5400000
    else:
        series.graphicalProperties.line.solidFill = "000000"
        series.graphicalProperties.line.width = 15240
        if arrow:
            series.graphicalProperties.line.headEnd = LineEndProperties(type="triangle", w="sm", len="sm")
            series.graphicalProperties.line.tailEnd = LineEndProperties(type="triangle", w="sm", len="sm")
    return series


def _boundary_record(boundaries, number, tag):
    if boundaries is None or boundaries.empty:
        return None
    found = boundaries[boundaries["Период"].astype(str) == f"{number} {tag}"]
    return None if found.empty else found.iloc[0]


def _callout(record, keys, unit="%"):
    if record is None or str(record.get("дата", "—")) == "—":
        return "Нет подходящей граничной точки"
    date = _boundary_value(record.get("дата"), is_date=True)
    lines = [date.strftime("%d.%m.%Y") if isinstance(date, pd.Timestamp) else str(date)]

    def value(key):
        raw = record.get(key)
        parsed = pd.to_numeric(raw, errors="coerce")
        return f"{parsed:.1f}".replace(".", ",") if pd.notna(parsed) else "—"

    for key in keys:
        title = PRESSURE_CHANNELS[key][0].removesuffix(", Па")
        lines.append(f"ΔP{title} = {value(title)} Па;")
    lines += [f"αВНА = {value('ВНА')} {unit};", f"NГТУ = {value('N')} МВт."]
    return "\n".join(lines)


def _callout_dates(periods, lower, upper):
    """Раздвигает близкие блоки, сохраняя порядок границ по времени."""
    dates = [pd.Timestamp(moment) for period in periods.itertuples(index=False)
             for moment in (period.date_start, period.date_end)]
    if not dates:
        return []
    span = upper - lower
    desired = np.array([(moment - lower) / span for moment in dates], dtype=float)
    margin = 0.065
    gap = min(0.13, (1 - 2 * margin) / max(1, len(dates) - 1))
    order = np.argsort(desired, kind="stable")
    positions = np.clip(desired[order], margin, 1 - margin)
    for index in range(1, len(positions)):
        positions[index] = max(positions[index], positions[index - 1] + gap)
    positions[-1] = min(positions[-1], 1 - margin)
    for index in range(len(positions) - 2, -1, -1):
        positions[index] = min(positions[index], positions[index + 1] - gap)
    restored = np.empty(len(positions))
    restored[order] = positions
    return [lower + span * float(position) for position in restored]


def pressure_display_periods(periods, boundaries):
    """Границы только Excel-диаграммы: по точкам таблицы, без правки периодов."""
    display = periods.copy(deep=True)
    if boundaries is None or boundaries.empty:
        return display
    for index, row in display.iterrows():
        for tag, column in (("нач", "date_start"), ("кон", "date_end")):
            record = _boundary_record(boundaries, int(row["period"]), tag)
            value = None if record is None else _boundary_value(record.get("дата"), is_date=True)
            display.loc[index, column] = value if isinstance(value, pd.Timestamp) else pd.NaT
    return display.dropna(subset=["date_start", "date_end"])


def _table_cell(sheet, value, kind="body"):
    cell = WriteOnlyCell(sheet, value=value)
    cell.font = Font(name="Calibri", size=10, bold=kind != "body",
                     color="FFFFFF" if kind == "header" else "172B3A")
    cell.alignment = Alignment(vertical="center", horizontal="left")
    if kind == "header":
        cell.fill = PatternFill("solid", fgColor="24476A")
    elif kind == "period":
        cell.fill = PatternFill("solid", fgColor="DFEAF4")
    if isinstance(value, pd.Timestamp):
        cell.value = value.to_pydatetime()
        cell.number_format = "dd-mm-yyyy hh:mm"
    elif isinstance(value, float):
        cell.number_format = "0.0"
    return cell


def _boundary_value(value, is_date=False):
    if isinstance(value, str) and not value.strip():
        return None
    if value is None or pd.isna(value) or str(value).strip() == "—":
        return "—"
    if is_date:
        parsed = pd.to_datetime(value, format="%d-%m-%Y %H:%M", errors="coerce")
        return parsed if pd.notna(parsed) else str(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return str(value)


def _boundary_tables(sheet, periods, boundaries):
    cells = {}
    bottom = TABLE_START_ROW

    def put(row, column, value, kind="body"):
        cells.setdefault(row, {})[column] = (value, kind)

    def merge(row, first, last):
        sheet.merged_cells.add(f"{get_column_letter(first)}{row}:{get_column_letter(last)}{row}")

    for index, period in enumerate(periods.itertuples(index=False)):
        number = int(period.period)
        top = TABLE_START_ROW + (index // 2) * 15
        first = 1 + (index % 2) * 12
        merge(top, first, first + 10)
        put(top, first, f"Период {number}", "period")
        sheet.row_dimensions[top].height = 24
        for offset, tag, title in ((0, "нач", "Начало: номинальная точка"),
                                   (6, "кон", "Конец: номинальная точка")):
            column = first + offset
            merge(top + 1, column, column + 4)
            put(top + 1, column, title, "header")
            sheet.row_dimensions[top + 1].height = 23
            record = _boundary_record(boundaries, number, tag)
            parameters = [key for key in boundaries.columns if key != "Период"] if boundaries is not None else ["дата"]
            for row_offset, key in enumerate(parameters, start=2):
                row = top + row_offset
                merge(row, column, column + 1)
                merge(row, column + 2, column + 4)
                label = "Дата точки" if key == "дата" else (
                    f"{key}, Па" if key in {"ВЛО", "ФГО", "ФСО", "ФТО", "ФГО+ФТО"}
                    else f"{key}, МВт" if key in {"N", "Nприв"}
                    else "ВНА, °" if key == "ВНА" and vna_unit(boundaries) == "°" else key
                )
                put(row, column, label)
                put(row, column + 2, _boundary_value(
                    record[key] if record is not None else None, is_date=key == "дата"
                ))
                sheet.row_dimensions[row].height = 19
                bottom = max(bottom, row)
    return cells, bottom + 2


def write_pressure_sheet(book, headers, header_row, row_count, source: PressureChartData | None):
    """Создаёт один лист с нативной XY-диаграммой и связанными диапазонами."""
    sheet = book.create_sheet("Графики")
    sheet.sheet_view.showGridLines = False
    if source is None:
        return sheet
    frame = source.values.copy().sort_values("date").reset_index(drop=True)
    frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
    frame = frame.loc[frame["date"].notna()].reset_index(drop=True)
    columns = _source_columns(headers)
    keys = [key for key in pressure_channels(frame) if key in columns]
    compressor_plots = prepare_compressor_plots(
        source.compressor_source, source.periods, source.vna_top10,
        source.compressor_pair_ranks, algorithms=source.compressor_algorithms,
    ) if source.vna_top10 else []
    rh_plots = prepare_rh_plots(source.rh_values, source.rh_results, ranks=source.rh_display.ranks,
                               display=source.rh_display)
    if frame.empty or not keys:
        plot = prepare_degradation_plot(
            source.degradation_values, source.periods,
            source.degradation_deltas, filters=source.degradation_filters,
        )
        if plot is None and not compressor_plots and not rh_plots:
            sheet.append(["Нет исходных данных для диаграмм."])
            return sheet
        cells, visible_bottom = (
            add_degradation_chart(sheet, plot, 2, right_metric=source.degradation_secondary)
            if plot is not None else ({}, 2)
        )
        compressor_cells, compressor_bottom = add_compressor_charts(
            sheet, compressor_plots, visible_bottom + 3, two_columns=False,
        )
        for row, row_cells in compressor_cells.items():
            cells.setdefault(row, {}).update(row_cells)
        visible_bottom = max(visible_bottom, compressor_bottom)
        rh_cells, rh_bottom = add_rh_charts(sheet, rh_plots, visible_bottom + 3, two_columns=False,
                                           display=source.rh_display)
        for row, row_cells in rh_cells.items():
            cells.setdefault(row, {}).update(row_cells)
        if rh_plots:
            visible_bottom = max(visible_bottom, rh_bottom)
        for column in range(1, 24):
            sheet.column_dimensions[get_column_letter(column)].width = 9.5
        sheet.print_area = f"A1:W{visible_bottom}"
        sheet.append(["Перепады давления: нет исходных данных для диаграммы."])
        for row in range(2, visible_bottom + 1):
            values = {
                column: _table_cell(sheet, value, kind)
                for column, (value, kind) in cells.get(row, {}).items()
            }
            sheet.append([values.get(column) for column in range(1, max(values) + 1)] if values else [])
        return sheet
    series_keys = keys + (["power_n"] if "power_n" in columns and np.isfinite(_number(frame, "power_n")).any() else [])
    pressure_low, pressure_max, pressure_step = pressure_grid(pd.concat(
        [_number(frame, key) for key in keys], ignore_index=True,
    ))
    chart = ScatterChart()
    chart.title = None
    chart.roundedCorners = False
    chart.graphical_properties = GraphicalProperties(
        solidFill="FFFFFF", ln=LineProperties(noFill=True),
    )
    chart.scatterStyle = "lineMarker"
    chart.width = CHART_WIDTH_CM
    chart.height = CHART_HEIGHT_CM
    chart.x_axis.axId = 10
    chart.y_axis.axId = 20
    chart.x_axis.crossAx = 20
    chart.y_axis.crossAx = 10
    chart.x_axis.delete = False
    chart.y_axis.delete = False
    _axis_title(chart.x_axis, "Дата")
    chart.x_axis.axPos = "b"
    _axis_title(chart.y_axis, "Перепады давления на СФ КВОУ ГТУ, Па")
    chart.x_axis.numFmt = "dd.mm.yyyy"
    chart.x_axis.txPr = _text()
    chart.y_axis.txPr = _text()
    chart.y_axis.scaling.min = pressure_low
    chart.y_axis.scaling.max = pressure_max
    chart.y_axis.numFmt = "0"
    chart.y_axis.tickLblPos = "nextTo"
    chart.y_axis.majorUnit = pressure_step
    chart.y_axis.minorUnit = chart.y_axis.majorUnit / 5
    chart.y_axis.majorGridlines = _grid(MAJOR_GRID, 9525)
    chart.y_axis.minorGridlines = _grid(MINOR_GRID, 6350)
    chart.x_axis.majorGridlines = _grid(MAJOR_GRID, 9525)
    chart.x_axis.minorGridlines = _grid(MINOR_GRID, 6350)
    lower, upper, step = date_grid(frame["date"])
    chart.x_axis.scaling.min = to_excel(lower.to_pydatetime())
    chart.x_axis.scaling.max = to_excel(upper.to_pydatetime())
    chart.x_axis.majorUnit = step
    chart.x_axis.minorUnit = chart.x_axis.majorUnit / 5
    chart.x_axis.tickLblPos = "low"
    chart.y_axis.crosses = "min"
    chart.legend.position = "b"
    chart.legend.overlay = False
    chart.legend.txPr = _text()
    multiple_legend_rows = len(series_keys) > 3
    chart.legend.layout = Layout(manualLayout=ManualLayout(
        xMode="edge", yMode="edge",
        x=0.08 if multiple_legend_rows else 0.15,
        y=0.89 if multiple_legend_rows else 0.93,
        w=0.84 if multiple_legend_rows else 0.7,
        h=0.10 if multiple_legend_rows else 0.05,
    ))
    chart.layout = Layout(manualLayout=ManualLayout(
        layoutTarget="inner", xMode="edge", yMode="edge",
        x=0.075, y=0.035, w=0.82 if multiple_legend_rows else 0.845,
        h=0.74 if multiple_legend_rows else 0.80,
    ))
    chart.visible_cells_only = False
    chart.display_blanks = "gap"

    for index, key in enumerate(series_keys, start=1):
        if key == "power_n":
            continue
        title, color = PRESSURE_CHANNELS[key]
        chart.series.append(_point_series(
            sheet, key, f"Перепад давления на {title.removesuffix(', Па')}",
            color, frame, index, marker="diamond" if key == "fgo" and "fgo_fto" in keys else "circle",
        ))
    helper_points = []
    hide_legend = []
    periods = source.periods if source.periods is not None else pd.DataFrame()
    display_periods = pressure_display_periods(periods, source.boundaries)
    callout_dates = _callout_dates(display_periods, lower, upper)

    def add_helper(points, title, **kwargs):
        first = len(helper_points) + 2
        helper_points.extend(points)
        hide_legend.append(len(chart.series))
        chart.series.append(_period_series(sheet, first, points, title, **kwargs))

    title_positions = []
    for index, period in enumerate(display_periods.itertuples(index=False)):
        number = int(period.period)
        for moment in (pd.Timestamp(period.date_start), pd.Timestamp(period.date_end)):
            points = [(moment, 0.0), (moment, pressure_max)]
            add_helper(points, f"Граница периода {number}")
        midpoint = pd.Timestamp(period.date_start) + (pd.Timestamp(period.date_end) - pd.Timestamp(period.date_start)) / 2
        # Соседние короткие периоды не должны перекрывать верхние подписи.
        crowded = any(abs(midpoint - x) < (upper - lower) * .115 and level == .97
                      for x, level in title_positions)
        level = .90 if crowded else .97
        title_positions.append((midpoint, level))
        arrow_y = pressure_max * level
        add_helper([(pd.Timestamp(period.date_start), arrow_y),
                    (pd.Timestamp(period.date_end), arrow_y)],
                   f"Диапазон периода {number}", arrow=True)
        add_helper([(midpoint, arrow_y)],
                   f"{number} период исследования\n"
                   f"{period.date_start:%d.%m.%Y} - {period.date_end:%d.%m.%Y}", label=True)
        for offset, tag in enumerate(("нач", "кон")):
            add_helper([(callout_dates[index * 2 + offset], pressure_max * 0.78)],
                       _callout(_boundary_record(source.boundaries, number, tag), keys, vna_unit(source.values)), label=True)
    grouped_events = {}
    for event in source.events:
        moment = pd.Timestamp(event.date)
        if lower <= moment <= upper:
            grouped_events.setdefault(moment, []).append(event.label)
    for moment, labels in sorted(grouped_events.items()):
        title = " / ".join(labels)
        add_helper([(moment, 0.0), (moment, pressure_max)], f"Событие: {title}")
        add_helper([(moment, pressure_max * 0.52)], title, label=True, vertical=True)
    for moment, level, label in position_period_events(
        getattr(source, "period_events", ()), periods, lower, display_periods,
    ):
        add_helper([(moment, pressure_max * level)], label, label=True, vertical=True,
                   series_title=f"Событие между периодами · {label}")
    chart.legend.legendEntry = [LegendEntry(idx=index, delete=True) for index in hide_legend]

    if "power_n" in series_keys:
        power = ScatterChart()
        power.scatterStyle = "lineMarker"
        power.x_axis = NumericAxis(axId=40, crossAx=30, axPos="b", delete=True)
        power.x_axis.majorGridlines = None
        power.x_axis.scaling.min = chart.x_axis.scaling.min
        power.x_axis.scaling.max = chart.x_axis.scaling.max
        power.y_axis.axId = 30
        power.y_axis.crossAx = 40
        power.y_axis.delete = False
        power.y_axis.axPos = "r"
        _axis_title(power.y_axis, "Мощность ГТУ, МВт")
        power.y_axis.crosses = "max"
        low, high, step = power_grid(_number(frame, "power_n"))
        power.y_axis.scaling.min, power.y_axis.scaling.max, power.y_axis.majorUnit = low, high, step
        power.y_axis.numFmt = "0"
        power.y_axis.tickLblPos = "nextTo"
        power.y_axis.txPr = _text()
        power.y_axis.majorGridlines = None
        power.series.append(_point_series(sheet, "power_n", "Nакт", POWER_COLOR,
                                          frame, series_keys.index("power_n") + 1))
        chart += power
    sheet.add_chart(chart, "A2")
    for column in range(1, 24):
        sheet.column_dimensions[get_column_letter(column)].width = 9.5
    sheet.column_dimensions.group("AX", "BH", hidden=True)
    table_cells, visible_bottom = _boundary_tables(sheet, periods, source.boundaries)
    degradation_plot = prepare_degradation_plot(
        source.degradation_values, periods, source.degradation_deltas,
        filters=source.degradation_filters,
    )
    if degradation_plot is not None:
        degradation_cells, degradation_bottom = add_degradation_chart(
            sheet, degradation_plot, start_row=1,
            start_col=DEGRADATION_CHART_COLUMN, right_metric=source.degradation_secondary,
        )
        for row, cells in degradation_cells.items():
            table_cells.setdefault(row, {}).update(cells)
        visible_bottom = max(visible_bottom, degradation_bottom)
        for column in range(DEGRADATION_CHART_COLUMN, VISIBLE_LAST_COLUMN + 1):
            sheet.column_dimensions[get_column_letter(column)].width = 9.5
        sheet.column_dimensions[get_column_letter(VISIBLE_LAST_COLUMN)].width = 12
    compressor_cells, compressor_bottom = add_compressor_charts(
        sheet, compressor_plots, visible_bottom + 3,
        two_columns=degradation_plot is not None,
    )
    for row, row_cells in compressor_cells.items():
        table_cells.setdefault(row, {}).update(row_cells)
    visible_bottom = max(visible_bottom, compressor_bottom)
    rh_cells, rh_bottom = add_rh_charts(sheet, rh_plots, visible_bottom + 3, display=source.rh_display,
                                     two_columns=degradation_plot is not None)
    for row, row_cells in rh_cells.items():
        table_cells.setdefault(row, {}).update(row_cells)
    if rh_plots:
        visible_bottom = max(visible_bottom, rh_bottom)
    sheet.print_options.horizontalCentered = True
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.paperSize = Worksheet.PAPERSIZE_A3
    sheet.page_setup.fitToWidth = 2 if degradation_plot is not None else 1
    sheet.page_setup.fitToHeight = 0
    last_visible_column = (
        get_column_letter(VISIBLE_LAST_COLUMN)
        if degradation_plot is not None else "W"
    )
    sheet.print_area = f"A1:{last_visible_column}{visible_bottom}"
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    last_row = max(
        visible_bottom, len(frame) + 1, len(helper_points) + 1,
    )
    for row in range(1, last_row + 1):
        values = {}
        if row in table_cells:
            values.update({column: _table_cell(sheet, value, kind)
                           for column, (value, kind) in table_cells[row].items()})
        if row == 1:
            for index, title in enumerate(["Дата"] + [PRESSURE_CHANNELS[key][0] if key in PRESSURE_CHANNELS else "N, МВт" for key in series_keys]):
                values[HELPER_START_COLUMN + index] = title
            values[PERIOD_HELPER_COLUMN] = "Даты границ и подписей"
            values[PERIOD_HELPER_COLUMN + 1] = "Координата по оси Па"
        if 2 <= row <= len(frame) + 1:
            record = frame.iloc[row - 2]
            excel_row = record.get("excel_row")
            linked = pd.notna(excel_row) and "date" in columns
            if linked:
                excel_row = int(excel_row)
                if not header_row + 2 <= excel_row <= row_count:
                    raise ValueError("Строка диаграммы вышла за диапазон листа «Данные».")
                date_ref = f"'Данные'!{get_column_letter(columns['date'])}{excel_row}"
                values[HELPER_START_COLUMN] = f"={date_ref}"
            else:
                values[HELPER_START_COLUMN] = record["date"].to_pydatetime()
            for index, key in enumerate(series_keys, start=1):
                if linked:
                    ref = f"'Данные'!{get_column_letter(columns[key])}{excel_row}"
                    values[HELPER_START_COLUMN + index] = f"=IF(ISNUMBER({ref}),IF({ref}>=0,{ref},NA()),NA())"
                else:
                    value = pd.to_numeric(record.get(key), errors="coerce")
                    values[HELPER_START_COLUMN + index] = float(value) if pd.notna(value) and np.isfinite(value) and value >= 0 else "=NA()"
        if 2 <= row <= len(helper_points) + 1:
            moment, value = helper_points[row - 2]
            values[PERIOD_HELPER_COLUMN] = moment.to_pydatetime()
            values[PERIOD_HELPER_COLUMN + 1] = value
        if row > visible_bottom:
            sheet.row_dimensions[row].hidden = True
        if values:
            sheet.append([values.get(column) for column in range(1, max(values) + 1)])
        else:
            sheet.append([])
    return sheet
