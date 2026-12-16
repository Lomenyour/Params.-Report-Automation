# -*- coding: utf-8 -*-
"""Подготовка JSON и генерация Word-отчёта.

Модуль отделён от расчётных алгоритмов. Расчёт передаёт сюда итоговые
таблицы после подтверждения периодов. Модуль превращает их в JSON-контекст
для docxtpl и может сразу отрендерить выбранный шаблон в DOCX.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from docx.oxml.ns import qn
from docxtpl import DocxTemplate
from jinja2 import Environment, StrictUndefined
from project_paths import OUTPUT_DIR
from data_loader import PRESSURE_KEYS, RECORD_HOURS, SHORT_NAMES, available_pressure_channels
from economics import (
    ANNUALIZE_OPERATING, ANNUALIZE_QUALIFIED, POWER_UPPER, VNA_UPPER, format_economics_interval,
)
from periods import period_bounds, select_period_data
from vna_units import vna_unit


if getattr(sys, "frozen", False):
    # Рабочие шаблоны лежат рядом с EXE. Если внешнюю папку не передали,
    # используем копию, встроенную PyInstaller в _internal.
    ROOT = Path(sys.executable).resolve().parent
    _bundle_root = Path(getattr(sys, "_MEIPASS", ROOT))
else:
    _module_path = Path(__file__).resolve()
    ROOT = (
        _module_path.parents[2]
        if _module_path.parent.name == "src"
        else _module_path.parents[1]
    )
    _bundle_root = ROOT
_external_template_dir = ROOT / "word_auto" / "templates"
DEFAULT_TEMPLATE_DIR = (
    _external_template_dir
    if _external_template_dir.exists()
    else _bundle_root / "word_auto" / "templates"
)
DEFAULT_TEMPLATE = DEFAULT_TEMPLATE_DIR / "template_mapped.docx"
DEFAULT_REPORT_DIR = OUTPUT_DIR
DEFAULT_DATA_FILE = ROOT / "data" / "report_runs" / "latest.json"
NOMINAL_VNA_PERCENT = 80.0


class PeriodCollection(list):
    """Список периодов с совместимостью для обращений ``periods.p1``.

    Основной формат JSON — массив, поэтому обращения ``periods[0]`` и
    циклы по ``periods`` остаются рабочими. В Word-шаблонах также встречается
    старый короткий синтаксис ``periods.p1``; он означает первый период.
    """

    def __getattr__(self, name: str):
        if name.startswith("p") and name[1:].isdigit():
            position = int(name[1:]) - 1
            if 0 <= position < len(self):
                return self[position]
            return None
        raise AttributeError(name)


ORDINAL_GENITIVE = {
    1: "первого",
    2: "второго",
    3: "третьего",
    4: "четвёртого",
}
ORDINAL_PREPOSITIONAL = {
    1: "первом",
    2: "втором",
    3: "третьем",
    4: "четвёртом",
}
PERIOD_INTRO = {
    1: "В первом",
    2: "Во втором",
    3: "В третьем",
    4: "В четвёртом",
}
DEGRADATION_PERIOD = {
    1: "в первом",
    2: "во втором",
    3: "в третьем",
    4: "в четвёртом",
}


def _is_missing(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, (float, np.floating)):
        return not math.isfinite(float(value))
    try:
        result = pd.isna(value)
    except (TypeError, ValueError):
        return False
    return bool(result) if isinstance(result, (bool, np.bool_)) else False


def _number(value: Any, decimals: int | None = 3) -> str:
    """Форматирует число для Word с запятой и без лишних нулей."""

    if _is_missing(value):
        return "—"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if not math.isfinite(number):
        return "—"
    text = (str(number).removesuffix(".0") if decimals is None else
            f"{number:.{decimals}f}".rstrip("0").rstrip("."))
    return text.replace(".", ",")


def _fixed_number(value: Any, decimals: int = 2) -> str:
    """Форматирует число с обязательными знаками после запятой."""
    if _is_missing(value):
        return "—"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if not math.isfinite(number):
        return "—"
    return f"{number:.{decimals}f}".replace(".", ",")


def _money(value: Any) -> str:
    if _is_missing(value):
        return "—"
    try:
        return f"{float(value):,.2f}".replace(",", " ").replace(".", ",")
    except (TypeError, ValueError):
        return str(value)


def _date_value(value: Any, short: bool = False) -> str:
    if _is_missing(value):
        return "—"
    try:
        timestamp = pd.Timestamp(value)
    except (TypeError, ValueError):
        return str(value)
    return timestamp.strftime("%d.%m.%Y" if short else "%d-%m-%Y %H:%M")


def _get(row: Any, key: str, default: Any = None) -> Any:
    if row is None:
        return default
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def _find_boundary(table: pd.DataFrame | None, period_number: int, marker: str):
    if table is None or table.empty or "Период" not in table.columns:
        return None
    for _, row in table.iterrows():
        period_value = str(row.get("Период", ""))
        if period_value.startswith(f"{period_number} ") and marker in period_value:
            return row
    return None


def _vna_value(value: str, unit: str) -> dict[str, str]:
    return {"vna_value": value, "vna_percent": value if unit == "%" else "—"}


def _boundary_context(row: Any, unit: str = "%") -> dict[str, str]:
    date = _get(row, "дата")
    if isinstance(date, str) and re.fullmatch(r"\d{2}-\d{2}-\d{4} \d{2}:\d{2}", date):
        date = pd.to_datetime(date, format="%d-%m-%Y %H:%M", errors="coerce")
    return {
        "date": _date_value(date),
        "date_short": _date_value(date, short=True),
        "vlo_pa": _number(_get(row, "ВЛО"), 1),
        "fgo_pa": _number(_get(row, "ФГО"), 1),
        "fso_pa": _number(_get(row, "ФСО"), 1),
        "fto_pa": _number(_get(row, "ФТО"), 1),
        "fgo_fto_pa": _number(_get(row, "ФГО+ФТО"), 1),
        **_vna_value(_number(_get(row, "ВНА"), 1), unit),
        "n_priv_mw": _number(_get(row, "Nприв"), 3),
        "b_priv": _number(_get(row, "bприв"), 3),
        "power_n_mw": _number(_get(row, "N"), 3),
    }


def _pressure_delta_context(values: dict | None) -> dict[str, str]:
    """Разности перепадов в Па; пропуски не превращаются в нули."""
    return {key: _number(_get(values, key), 1)
            for key in ("vlo_pa", "fgo_pa", "fso_pa", "fto_pa", "fgo_fto_pa")}


def _read_report_number(value: Any) -> float | None:
    try:
        number = float(str(value).strip().replace(",", "."))
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _pressure_boundary_text(point, channels, unit, deltas=None):
    readings = []
    missing = []
    for key, title in channels:
        value = _read_report_number(point.get(key))
        if value is None:
            missing.append(title)
            continue
        connector = "—" if readings else "составлял"
        reading = f"на {title} {connector} {_number(value, 1)} Па"
        change = _read_report_number((deltas or {}).get(key))
        if change is not None:
            label = _number(0 if change == 0 else change, 1)
            reading += f" (изменение {'+' if change > 0 else ''}{label} Па)"
        readings.append(reading)

    if not readings:
        return "данные о перепаде давления отсутствуют"

    text = "перепад давления " + ", ".join(readings)
    conditions = []
    vane = _read_report_number(point.get("vna_value", point.get("vna_percent")))
    if vane is not None:
        suffix = "°" if unit == "°" else " %"
        conditions.append(f"положении ВНА = {_number(vane, 1)}{suffix}")
    power = _read_report_number(point.get("power_n_mw"))
    if power is not None:
        conditions.append(f"активной мощности ГТУ = {_number(power, 3)} МВт")
    if conditions:
        text += " при " + " и ".join(conditions)
    if missing:
        text += ". На этой границе отсутствуют данные по " + ", ".join(missing)
    return text


def _add_pressure_text(periods, available, unit):
    if available is None:
        # Legacy snapshots only record the measurements at period boundaries.
        available = [key for key in PRESSURE_KEYS if any(
            _read_report_number(period.get("boundary", {}).get(side, {}).get(f"{key}_pa")) is not None
            for period in periods for side in ("start", "end")
        )]
    selected = set(available)
    if {"fgo", "fto"} <= selected:
        selected.discard("fgo_fto")
    channels = [(f"{key}_pa", SHORT_NAMES[key][0]) for key in PRESSURE_KEYS if key in selected]
    for period in periods:
        boundary = period.get("boundary", {})
        start = boundary.get("start", {})
        end = boundary.get("end", {})
        deltas = {key: value for key, value in boundary.get("delta", {}).items()
                  if _read_report_number(start.get(key)) is not None}
        period["kvou"] = {
            "start": _pressure_boundary_text(start, channels, unit),
            "end": _pressure_boundary_text(end, channels, unit, deltas),
        }
    return ", ".join(title for _, title in channels)


def _delta_context(row: Any) -> dict[str, Any]:
    def clipped(value: Any, direction: int) -> float | None:
        if _is_missing(value):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(number):
            return None
        result = max(direction * number, 0.0)
        return 0.0 if result == 0 else result

    # Регрессия хранит знаковые изменения. Для текста отчёта снижение
    # мощности и рост удельного расхода показываются после отсечки улучшений.
    n_priv = clipped(_get(row, "ΔNприв до отсечки", _get(row, "ΔNприв")), -1)
    b_priv = clipped(_get(row, "Δbприв до отсечки", _get(row, "Δbприв")), 1)
    n_percent = clipped(_get(row, "ΔNприв, %"), -1)
    b_percent = clipped(_get(row, "Δbприв, %"), 1)
    return {
        "n_priv": _number(n_priv, 3),
        "n_priv_percent": _fixed_number(n_percent),
        "b_priv": _number(b_priv, 3),
        "b_priv_percent": _fixed_number(b_percent),
        "show_no_degradation_text": (
            (n_priv is not None and round(n_priv, 3) == 0)
            or (b_priv is not None and round(b_priv, 3) == 0)
        ),
        "eta_gtu_pp": _number(_get(row, "Δη, п.п."), 3),
        "eta_gtu_percent": _number(_get(row, "Δη, %"), 3),
    }


def _vna_top_context(table: Any, unit: str = "%") -> dict[str, Any]:
    empty = {
        "rank": "—",
        "interval": "—",
        "count": "—",
        "share_percent": "—",
        "delta_t_c": "—",
        "delta_p_mbar": "—",
        "delta_days": "—",
        "delta_eta_pp": "—",
        "point_1": {
            "date": "—", "t_nk_c": "—", "p_nk_mbar": "—",
            **_vna_value("—", unit), "t_kk_c": "—", "pi_k": "—",
            "eta_percent": "—",
        },
        "point_2": {
            "date": "—", "t_nk_c": "—", "p_nk_mbar": "—",
            **_vna_value("—", unit), "t_kk_c": "—", "pi_k": "—",
            "eta_percent": "—",
        },
    }
    if table is None:
        return empty
    if isinstance(table, pd.DataFrame):
        if table.empty:
            return empty
        row = table.iloc[0]
    else:
        rows = list(table)
        if not rows:
            return empty
        row = rows[0]

    def num(key: str, decimals: int = 3) -> str:
        return _number(_get(row, key), decimals)

    def dt(key: str) -> str:
        return _date_value(_get(row, key))

    return {
        "rank": num("rank", 0),
        "interval": str(_get(row, "vna_interval", "—")),
        "count": num("count", 0),
        "share_percent": num("share_percent", 2),
        "delta_t_c": num("delta_t", 2),
        "delta_p_mbar": num("delta_p", 2),
        "delta_days": num("delta_days", 2),
        "delta_eta_pp": num("delta_eta", 2),
        "point_1": {
            "date": dt("date_1"),
            "t_nk_c": num("t_1", 2),
            "p_nk_mbar": num("p_1", 2),
            **_vna_value(num("vna_1", 2), unit),
            "t_kk_c": num("tkk_1", 2),
            "pi_k": num("pi_k_1", 3),
            "eta_percent": num("eta_1", 3),
        },
        "point_2": {
            "date": dt("date_2"),
            "t_nk_c": num("t_2", 2),
            "p_nk_mbar": num("p_2", 2),
            **_vna_value(num("vna_2", 2), unit),
            "t_kk_c": num("tkk_2", 2),
            "pi_k": num("pi_k_2", 3),
            "eta_percent": num("eta_2", 3),
        },
    }


def _last_numeric(data: Any, column: str) -> float | None:
    if data is None or not hasattr(data, "columns") or column not in data.columns:
        return None
    values = pd.to_numeric(data[column], errors="coerce").dropna()
    if values.empty:
        return None
    return float(values.iloc[-1])


def _source_date_range(source_data: pd.DataFrame | None) -> tuple[str, str, int]:
    """Крайние даты всех строк с корректной датой, до фильтрации периодов."""

    if source_data is None or "date" not in source_data.columns:
        return "—", "—", 0
    dates = pd.to_datetime(source_data["date"], errors="coerce")
    invalid_rows = int(dates.isna().sum())
    valid = dates.dropna()
    if valid.empty:
        return "—", "—", invalid_rows
    return (
        _date_value(valid.min(), short=True),
        _date_value(valid.max(), short=True),
        invalid_rows,
    )


def _economics_total(table: pd.DataFrame | None) -> Any:
    if table is None or table.empty:
        return None
    if "Период" in table.columns:
        totals = table[table["Период"].astype(str).eq("ИТОГО")]
        if not totals.empty:
            return totals.iloc[-1]
    return table.iloc[-1]


def _station_context(record=None) -> dict[str, Any]:
    """Keep station text in the snapshot; old JSON needs no live catalog lookup."""
    values = dict(record or {})
    names = values.get("contact_names", [])
    if not isinstance(names, (list, tuple)) or any(not isinstance(name, str) for name in names):
        raise ValueError("Поле station.contact_names должно быть списком имён.")
    names = list(names)
    return {
        "id": values.get("id") or "",
        "name": values.get("name") or "",
        "name_genitive": values.get("name_genitive") or "",
        "contact_names": names,
        "contact_persons": "; ".join(names) if names else values.get("contact_persons") or "",
    }


def _degradation_vna_label(delta_table, number):
    attrs = delta_table.attrs if delta_table is not None else {}
    windows = attrs.get("vna_windows", {})
    interval = attrs.get("vna_intervals", {}).get(number)
    window = windows.get(number)
    if window is not None and window.strict_lower:
        label = window.label
    else:
        if window is not None:
            lower, upper, unit = window.lower, window.upper, window.unit
        elif number not in windows and interval is not None:
            lower, upper = interval[:2]
            unit = attrs.get("vna_unit", "%")
        else:
            return "нет данных для отбора"
        suffix = "°" if unit == "°" else " %"
        label = f"{_number(lower, None)}{suffix} – {_number(upper, None)}{suffix}"
    counts = attrs.get("regression_counts", {}).get(number)
    if counts and not any(counts.values()):
        label += " (нет точек для регрессии)"
    return label


def _period_delta_context(delta_table, number):
    row = None
    if delta_table is not None and not delta_table.empty:
        matches = delta_table[delta_table["Период"].astype(str).eq(str(number))]
        if not matches.empty:
            row = matches.iloc[0]
    return {**_delta_context(row), "vna_filter": _degradation_vna_label(delta_table, number)}


def _weighted_deltas_context(delta_table):
    weighted = (
        delta_table.attrs.get("weighted_summary") if delta_table is not None else None
    ) or {}
    return {
        "n_priv": _number(weighted.get("delta_n"), 3),
        "n_priv_percent": _fixed_number(weighted.get("delta_n_percent")),
        "b_priv": _number(weighted.get("delta_b"), 3),
        "b_priv_percent": _fixed_number(weighted.get("delta_b_percent")),
        "eta_gtu_pp": _number(weighted.get("delta_eta"), 3),
        "eta_gtu_percent": _number(weighted.get("delta_eta_percent"), 3),
    }


def _economics_context(economics_result, nominal_power=None):
    total_row = _economics_total(economics_result.get("table"))
    annualized = economics_result.get("annualized") or {}
    vna_threshold = economics_result.get("vna_threshold")
    unit = economics_result.get("vna_unit", "%")
    power_threshold = nominal_power
    if economics_result.get('method') in ('period_thresholds_half_hour_v2', 'period_thresholds_hourly_fuel_v1'):
        power_threshold = economics_result.get('power_threshold')
    if power_threshold is None:
        power_threshold = economics_result.get("power_threshold")
    period_rows = economics_result.get('periods', [])
    vna_lower_key = f'Порог ВНА, {unit}'
    vna_upper_key = VNA_UPPER.format(unit=unit)
    economic_periods = [{
        'number': int(row['Период']),
        'power_threshold_mw': _number(row.get('Порог Nприв, МВт'), None),
        'power_upper_mw': _number(row.get(POWER_UPPER), None),
        'vna_threshold': _number(row.get(vna_lower_key), None),
        'vna_upper': _number(row.get(vna_upper_key), None),
        'vna_threshold_percent': _number(row.get('Порог ВНА, %'), None),
        'underproduction_hours': _number(row.get('Учтено для недовыработки, ч'), 1),
        'fuel_hours': _number(row.get('Учтено для перерасхода, ч'), 1),
        'status': row.get('Статус расчёта', ''),
    } for row in period_rows]
    thresholds_description = ' '.join(
        f'Период {int(row["Период"])}. '
        f'{format_economics_interval("Nприв", row.get("Порог Nприв, МВт"), row.get(POWER_UPPER), "МВт")}, '
        f'{format_economics_interval("ВНА", row.get(vna_lower_key), row.get(vna_upper_key), unit)}.'
        for row in period_rows)
    annual_hours = economics_result.get('annualization_hours') or {}
    annualization_mode = economics_result.get('annualization_mode', ANNUALIZE_QUALIFIED)
    if not annual_hours:
        method_note = 'Для местных порогов и годовых часов требуется перерасчёт сохранённых данных.'
    elif annualization_mode == ANNUALIZE_OPERATING:
        method_note = 'Годовые значения рассчитаны по общей наработке ГТУ за принятые периоды.'
    else:
        method_note = 'Годовые значения рассчитаны по учтённым часам соответствующего вида потерь.'
    return {
        'method': economics_result.get('method', 'legacy'),
        'annualization_mode': annualization_mode,
        'periods': economic_periods,
        'thresholds_description': thresholds_description,
        'method_note': ' '.join(filter(None, (method_note, economics_result.get('fuel_analysis_note')))),
        'annualization_hours': {
            'underproduction': _number(annual_hours.get('underproduction'), 1),
            'fuel': _number(annual_hours.get('fuel'), 1),
        },
        "power_threshold_mw": _number(power_threshold, None),
        "vna_threshold": _number(vna_threshold, None),
        "vna_threshold_percent": _number(vna_threshold if unit == "%" else None, None),
        "vna_nominal_threshold_percent": _number(NOMINAL_VNA_PERCENT, 0),
        "total": {
            "underproduction_mwh": _number(_get(total_row, "Недовыработка, МВт·ч"), 3),
            "underproduction_rub": _money(_get(total_row, "Недовыработка, руб")),
            "fuel_overrun_nm3": _number(_get(total_row, "Перерасход, нм³"), 3),
            "fuel_overrun_rub": _money(_get(total_row, "Перерасход, руб")),
            "total_cost_rub": _money(_get(total_row, "Общие издержки, руб")),
        },
        "annualized": {
            "fuel_overrun_nm3": _number(annualized.get("fuel_overrun_nm3"), 3),
            "fuel_overrun_rub": _money(annualized.get("fuel_overrun_rub")),
            "underproduction_mwh": _number(annualized.get("underproduction_mwh"), 3),
            "underproduction_rub": _money(annualized.get("underproduction_rub")),
            "total_cost_rub": _money(annualized.get("total_cost_rub")),
        },
    }


def _nominal_hours_context(nominal_hours):
    vna_records = nominal_hours.get("vna_records", 0)
    return {
        "nominal_power_hours": _number(nominal_hours.get("power_hours"), 1),
        "nominal_power_records": int(nominal_hours.get("power_records", 0)),
        "nominal_vna_hours": _number(nominal_hours.get("vna_hours"), 1),
        "nominal_vna_records": int(vna_records) if vna_records is not None else "—",
    }


def _tariffs_context(gas_tariff, electricity_tariff, electricity_cost):
    return {
        "gas_rub_per_1000_nm3": _number(gas_tariff, 3),
        "electricity_rub_per_mwh": _number(electricity_tariff, 2),
        "electricity_cost_rub_per_mwh": _number(electricity_cost, 2),
    }


def update_economics_report(context, economics_result):
    tariffs = _tariffs_context(economics_result["gas_price_rub_per_m3"],
                               economics_result["electricity_price_rub_per_mwh"],
                               economics_result["electricity_cost_rub_per_mwh"])
    return {**context, "tariffs": {**context.get("tariffs", {}), **tariffs},
            "economics": _economics_context(economics_result)}


def update_regression_report(context, delta_table, economics_result, *, nominal_hours=None):
    """Refresh the values derived from the accepted analytical selection."""
    periods = [{**period, "deltas": _period_delta_context(delta_table, period["number"])}
               for period in context.get("periods", ())]
    updated = {**context, "periods": periods, "economics": _economics_context(economics_result),
               "weighted_deltas": _weighted_deltas_context(delta_table)}
    if nominal_hours is not None:
        updated["summary"] = {**context.get("summary", {}), **_nominal_hours_context(nominal_hours)}
    return updated


def build_report_data(
    *,
    source_data: pd.DataFrame | None,
    rh_data: pd.DataFrame,
    periods_df: pd.DataFrame,
    boundary_table: pd.DataFrame | None,
    delta_table: pd.DataFrame | None,
    vna_results: list[pd.DataFrame] | None,
    economics_result: dict[str, Any],
    nominal_hours: dict[str, Any],
    gas_tariff: float,
    electricity_tariff: float,
    electricity_cost: float,
    source_file: str | Path | None = None,
    turbine: dict[str, str] | None = None,
    manual_periods=None,
    station: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Собирает JSON-контекст после финального выбора периодов."""

    if manual_periods:
        if source_data is not None:
            source_data = select_period_data(source_data, manual_periods)
        rh_data = select_period_data(rh_data, manual_periods)
    periods: list[dict[str, Any]] = []
    unit = vna_unit(rh_data)
    vna_results = vna_results or []
    vna_by_period = {}
    for position, table in enumerate(vna_results, start=1):
        period_number = table.attrs.get("period_number", position)
        try:
            period_number = int(period_number)
        except (TypeError, ValueError):
            period_number = position
        vna_by_period[period_number] = table
    for position, period_row in enumerate(periods_df.itertuples(index=False), start=1):
        index = int(getattr(period_row, "period", position))
        start = _find_boundary(boundary_table, index, "нач")
        end = _find_boundary(boundary_table, index, "кон")
        periods.append({
            "number": index,
            "ordinal_genitive": ORDINAL_GENITIVE.get(index, f"{index}-го"),
            "ordinal_prepositional": ORDINAL_PREPOSITIONAL.get(index, f"{index}-м"),
            "in_period": PERIOD_INTRO.get(index, f"В {index}-м"),
            "degradation_period": DEGRADATION_PERIOD.get(index, f"в {index}-м"),
            "date_start": _date_value(getattr(period_row, "date_start", None)),
            "date_end": _date_value(getattr(period_row, "date_end", None)),
            "boundary": {
                "start": _boundary_context(start, unit),
                "end": _boundary_context(end, unit),
                "delta": _pressure_delta_context(
                    boundary_table.attrs.get("pressure_deltas_pa", {}).get(index)
                    if boundary_table is not None else None
                ),
            },
            "deltas": _period_delta_context(delta_table, index),
            "compressor_algorithm": 1,
            "vna_top1": _vna_top_context(
                vna_by_period.get(index), unit
            ),
        })

    data_start_date, data_end_date, invalid_date_rows = _source_date_range(source_data)
    if invalid_date_rows:
        print(
            f"WARNING: {invalid_date_rows} строк без корректной даты не вошли "
            "в диапазон дат Word-отчёта."
        )
    input_total = _last_numeric(source_data, "hours_input")
    if input_total is None:
        input_total = _last_numeric(rh_data, "hours_input")
    calculated_total = _last_numeric(rh_data, "hours")
    if manual_periods:
        # Source counters remain cumulative in the full-history Excel. They
        # cannot represent hours of a disjoint manual selection in the report.
        input_total = len(source_data) * RECORD_HOURS if source_data is not None else None
        calculated_total = len(rh_data) * RECORD_HOURS

    pressure_channels = available_pressure_channels(rh_data)
    pressure_labels = _add_pressure_text(periods, pressure_channels, unit)
    return {
        "schema_version": "1.1",
        "vna_unit": unit,
        "pressure_channels": pressure_channels,
        "kvou_channels": pressure_labels,
        "station": _station_context(station),
        "turbine": dict(turbine or {"name": "", "number": "", "model": ""}),
        "source": {
            "file_name": Path(source_file).name if source_file else "",
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "data_start_date": data_start_date,
            "data_end_date": data_end_date,
            "invalid_date_rows": invalid_date_rows,
            **({"selection_mode": "manual", "selected_intervals": [
                {"start": start.isoformat(), "end": end.isoformat()}
                for start, end in period_bounds(manual_periods)
            ]} if manual_periods else {}),
        },
        "period_count": len(periods),
        "tariffs": _tariffs_context(gas_tariff, electricity_tariff, electricity_cost),
        "summary": {
            "total_operating_hours": _number(input_total, 1),
            "calculated_total_hours": _number(calculated_total, 1),
            **_nominal_hours_context(nominal_hours),
        },
        "periods": periods,
        "economics": _economics_context(economics_result, nominal_hours.get("power_threshold")),
        "weighted_deltas": _weighted_deltas_context(delta_table),
    }


def save_report_data(
    report_data: dict[str, Any],
    json_path: str | Path = DEFAULT_DATA_FILE,
) -> Path:
    """Перезаписывает единый JSON последнего завершённого расчёта."""

    path = Path(json_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as stream:
        json.dump(report_data, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")
    return path


def load_report_data(json_path: str | Path) -> dict[str, Any]:
    """Загружает JSON-снимок расчёта."""

    path = Path(json_path)
    with path.open("r", encoding="utf-8") as stream:
        data = json.load(stream)
    if not isinstance(data, dict):
        raise ValueError("Корень JSON с данными отчёта должен быть объектом.")
    data["station"] = _station_context(data.get("station"))
    periods = data.get("periods", [])
    if not isinstance(periods, list):
        raise ValueError("Поле periods в JSON должно быть массивом.")
    for period in periods:
        if isinstance(period, dict) and "ordinal_prepositional" not in period:
            try:
                number = int(period.get("number"))
            except (TypeError, ValueError):
                continue
            period["ordinal_prepositional"] = ORDINAL_PREPOSITIONAL.get(
                number, f"{number}-м"
            )
        if isinstance(period, dict) and "in_period" not in period:
            try:
                number = int(period.get("number"))
            except (TypeError, ValueError):
                continue
            period["in_period"] = PERIOD_INTRO.get(number, f"В {number}-м")
        if isinstance(period, dict) and "degradation_period" not in period:
            try:
                number = int(period.get("number"))
            except (TypeError, ValueError):
                continue
            period["degradation_period"] = DEGRADATION_PERIOD.get(
                number, f"в {number}-м"
            )
    data["periods"] = PeriodCollection(periods)
    return data


def list_templates(template_dir: str | Path = DEFAULT_TEMPLATE_DIR) -> list[Path]:
    """Возвращает DOCX-шаблоны для будущего списка шаблонов."""

    directory = Path(template_dir)
    if not directory.exists():
        return []
    return sorted(path for path in directory.glob("*.docx") if path.is_file())


class _AngleReportTemplate(DocxTemplate):
    # Replace legacy numeric percent tags and their suffix in the rendered copy.
    _ANGLE_FIELD = re.compile(
        r"(\{\{[^{}]*\.)vna_(threshold_)?percent(\s*\}\})"
        r"((?:\s|</?w:(?:r|t)\b[^>]*>|<w:rPr\b[^>]*>.*?</w:rPr>)*)%?",
        re.DOTALL,
    )

    def patch_xml(self, source):
        xml = super().patch_xml(source)

        def replace_field(match):
            prefix, threshold, end, spacing = match.groups()
            name = "vna_threshold" if threshold else "vna_value"
            symbol = "°" if match.group().endswith("%") else ""
            return prefix + name + end + spacing + symbol

        return self._ANGLE_FIELD.sub(replace_field, xml)


def generate_report(
    report_data: dict[str, Any],
    template_path: str | Path = DEFAULT_TEMPLATE,
    output_path: str | Path = DEFAULT_REPORT_DIR / "report.docx",
) -> Path:
    """Рендерит DOCX-шаблон и возвращает путь к результату."""

    template = Path(template_path)
    output = Path(output_path)
    if not template.is_file():
        raise FileNotFoundError(f"Шаблон Word не найден: {template}")
    output.parent.mkdir(parents=True, exist_ok=True)

    template_type = _AngleReportTemplate if report_data.get("vna_unit") == "°" else DocxTemplate
    document = template_type(str(template))
    environment = Environment(
        undefined=StrictUndefined,
        autoescape=False,
        keep_trailing_newline=True,
    )
    context = dict(report_data)
    economic = context['economics'] = dict(context.get('economics') or {})
    economic.setdefault('thresholds_description', '')
    economic.setdefault('method_note', 'Для местных порогов и годовых часов требуется перерасчёт сохранённых данных.')
    economic.setdefault('annualization_hours', {'underproduction': '—', 'fuel': '—'})
    if economic.get('annualization_mode') == ANNUALIZE_OPERATING:
        labels = {
            'Учтённая наработка для расчёта недовыработки по местным порогам, ч':
                'Наработка для приведения недовыработки к году',
            'Учтённая наработка для расчёта перерасхода по местным порогам, ч':
                'Наработка для приведения перерасхода к году',
        }
        for text in document.get_docx().element.body.iter(qn('w:t')):
            if text.text in labels:
                text.text = labels[text.text]
    context["station"] = _station_context(context.get("station"))
    context.setdefault("turbine", {"name": "", "number": "", "model": ""})
    # Дата относится к моменту формирования Word, а не к запуску расчёта.
    context["current_date"] = datetime.now().strftime("%d.%m.%Y")
    periods = PeriodCollection(dict(period) for period in context.get("periods", []))
    context["periods"] = periods
    for period in periods:
        boundary = period["boundary"] = dict(period.get("boundary") or {})
        boundary.setdefault("delta", _pressure_delta_context(None))
        for point in ("start", "end", "delta"):
            boundary[point] = {"fso_pa": "—", **(boundary.get(point) or {})}
        deltas = period["deltas"] = dict(period.get("deltas") or {})
        deltas.setdefault("vna_filter", "нет данных для отбора")
        if "show_no_degradation_text" not in deltas:
            values = (deltas.get("n_priv"), deltas.get("b_priv"))
            deltas["show_no_degradation_text"] = any(
                str(value).strip() in {"0", "0,0", "0,00", "0,000"}
                for value in values
            )
    context["kvou_channels"] = _add_pressure_text(periods, context.get("pressure_channels"),
                                                   context.get("vna_unit", "%"))
    document.render(context, jinja_env=environment)
    document.save(str(output))
    return output


def generate_report_from_json(
    json_path: str | Path,
    template_path: str | Path = DEFAULT_TEMPLATE,
    output_path: str | Path = DEFAULT_REPORT_DIR / "report.docx",
) -> Path:
    """Загружает JSON и формирует DOCX одним вызовом."""

    return generate_report(load_report_data(json_path), template_path, output_path)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Сформировать Word-отчёт из JSON-снимка расчёта."
    )
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA_FILE)
    parser.add_argument("--template", type=Path, default=DEFAULT_TEMPLATE)
    parser.add_argument("--output", type=Path, default=DEFAULT_REPORT_DIR / "report.docx")
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    result = generate_report_from_json(args.data, args.template, args.output)
    print(f"Word-отчёт создан: {result.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
