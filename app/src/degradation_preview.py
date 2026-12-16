"""Chart data and controls for the interactive degradation preview."""
import numpy as np
import pandas as pd
from openpyxl.chart.axis import NumericAxis

from degradation_chart import (METRICS, DATA_COLUMNS, _delta_label, _main_scale, _secondary_scale,
                               degradation_axis_titles, prepare_degradation_plot)
from degradation_filters import FUEL_MAX
from vna_units import VNA_PERCENT_MAX, valid_vna, vna_unit


def _milliseconds(date):
    return int(pd.Timestamp(date).value // 1_000_000)


def degradation_preview(snapshot):
    chart = snapshot.pressure_chart
    if (chart is None or chart.periods.empty or chart.degradation_values is None or
            chart.degradation_values.empty or "vna" not in chart.degradation_values):
        return None
    plot = prepare_degradation_plot(chart.degradation_values, chart.periods, chart.degradation_deltas,
                                    filters=chart.degradation_filters, include_original=True)
    keys = [key for key, _, _ in METRICS]
    unit_labels = dict(DATA_COLUMNS)
    unit = vna_unit(chart.degradation_values)
    unit_labels["vna"] = f"ВНА, {unit}"
    axis = NumericAxis()
    points = plot.points if plot is not None else pd.DataFrame(columns=keys)
    right_metric = chart.degradation_secondary
    _main_scale(axis, points, right_metric)
    left_title, right_title = degradation_axis_titles(right_metric, unit)
    date_filter = snapshot.analysis_selection.fuel.dates
    start, end = chart.periods.date_start.min(), chart.periods.date_end.max()
    if plot is not None and date_filter.active:
        start, end = plot.points.date.min(), plot.points.date.max()
    lower = pd.Timestamp(start).normalize() - pd.DateOffset(months=2)
    upper = pd.Timestamp(end).normalize() + pd.DateOffset(months=2)
    span = (upper - lower).days
    step = next((days for days in (1, 2, 5, 10, 20, 25, 50, 100, 150, 200, 365)
                 if days >= span / 8), 365)

    entries = {}
    if plot is not None:
        accepted = points[keys].to_numpy(dtype=float)
        raw = plot.original_points[keys].to_numpy(dtype=float)
        # Bit i denotes a point in the same accepted series as the Excel chart.
        flags = np.isfinite(accepted).dot(1 << np.arange(len(keys)))
        clean = np.where(np.isfinite(raw), raw, None).tolist()
        for date, period, flag, values in zip(points.date, points.period, flags, clean):
            entries.setdefault(int(period), []).append([_milliseconds(date), int(flag), *values])

    sources = chart.degradation_values
    source_dates = pd.to_datetime(sources["date"])
    vna = pd.to_numeric(sources["vna"], errors="coerce")
    periods = []
    descriptions = {item["period"]: item for item in plot.periods} if plot is not None else {}
    for period in chart.periods.itertuples(index=False):
        number = int(period.period)
        item = descriptions.get(number)
        choice = snapshot.vna_regression_choices.get(number)
        window = chart.degradation_deltas.attrs.get("vna_windows", {}).get(number) if chart.degradation_deltas is not None else None
        working = (sources["period"].eq(number) if "period" in sources else
                   source_dates.between(period.date_start, period.date_end))
        vna_rows = working & date_filter.select(source_dates) & valid_vna(vna, unit)
        labels = []
        lower_vna, upper_vna = None, None
        if item is not None:
            lower_vna, upper_vna = item["vna_start"], item["vna_end"]
            labels = [
                _delta_label("ΔNприв", item["delta_n"], "МВт", direction=-1),
                _delta_label("Δbприв", item["delta_b"], "нм³/МВт·ч", direction=1),
                _delta_label("ΔηГТУ", item["delta_eta"], "%", direction=-1),
                item["vna_rule"] or f"{lower_vna:g} {unit} ≤ ВНА < {upper_vna:g} {unit}",
            ]
        elif window is not None:
            lower_vna, upper_vna = window.lower, window.upper
        periods.append({"number": number, "start": _milliseconds(period.date_start),
                        "end": _milliseconds(period.date_end), "points": entries.get(number, []),
                        "labels": labels, "vna_bounds": [lower_vna, upper_vna],
                        "levels": [item["levels"][key] for key in keys] if item is not None else [],
                        "vna_mode": choice.mode if choice is not None else "auto",
                        "vna_points": [[_milliseconds(date), float(value)]
                                       for date, value in zip(source_dates[vna_rows], vna[vna_rows])]})
    return {
        "metrics": [{"key": key, "label": unit_labels[key], "color": f"#{color}"}
                    for key, _, color in METRICS],
        "periods": periods,
        "bands": [{"period": band.period, "metric": band.metric, "lower": band.lower,
                   "upper": band.upper, "count": len(band.dates)} for band in chart.degradation_filters],
        "left": [axis.scaling.min, axis.scaling.max, axis.majorUnit],
        "right": list(_secondary_scale(points, right_metric, unit)),
        "right_metric": right_metric,
        "axis_titles": [left_title, right_title],
        "vna_unit": unit,
        "vna_percent_max": VNA_PERCENT_MAX,
        "time": [_milliseconds(lower), _milliseconds(upper), step * 86_400_000],
        "fuel_max": FUEL_MAX,
    }
