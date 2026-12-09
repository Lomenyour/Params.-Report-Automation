"""Explicit fallback for gas records in a workbook without a passport."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date
import json
import math
import os
from pathlib import Path
import re

import numpy as np
import pandas as pd
from openpyxl.utils import column_index_from_string

from gas_composition import calculate_ch
from gas_passport import COMPONENTS, number
from json_store import read_json, transaction, write_json
from time_axis import normalize_half_hour_dates


DENSITY = 'density_kg_per_nm3'
HEAT = 'q_lower_mj_per_nm3'
RATIO = 'carbon_hydrogen_ratio'
GAS_SHEET = 'Газ из книги'
_DATE_LABELS = {'дата', 'date', 'дата/время', 'датаивремя'}
FIELDS = (('density', 'Плотность для продолжения, кг/нм³'), ('heat', 'Qнр для продолжения, МДж/нм³'),
          ('ratio', 'Известное C/H, кг C/кг H'), ('methane_percent', 'Метан, %'))


@dataclass(frozen=True)
class WorkbookGasSettings:
    density: float | None = None
    heat: float | None = None
    ratio: float | None = None
    methane_percent: float | None = None

    @classmethod
    def from_fields(cls, values):
        if not isinstance(values, dict):
            raise ValueError('Проверьте значения режима без паспорта газа.')
        def positive(key, label):
            value = values.get(key)
            if value is None or not str(value).strip():
                return None
            parsed = number(value, label)
            if parsed <= 0:
                raise ValueError(f'{label} должно быть больше нуля.')
            return parsed

        density = positive('density', 'Значение плотности')
        heat = positive('heat', 'Значение Qнр')
        if (density is None) != (heat is None):
            raise ValueError('Укажите плотность и Qнр вместе либо оставьте оба поля пустыми.')
        methane = positive('methane_percent', 'Содержание метана')
        if methane is not None and methane > 100:
            raise ValueError('Содержание метана указывается в процентах до 100.')
        return cls(density, heat, positive('ratio', 'Значение C/H'), methane)


def _settings_location(book, station, unit):
    base = Path(os.environ.get('LOCALAPPDATA') or Path.home() / '.config')
    return base / 'GTU_Report/workbook_gas_settings.json', json.dumps([str(Path(book).resolve()), station, unit])


def load_workbook_gas_settings(book, station, unit):
    path, key = _settings_location(book, station, unit)
    values = read_json(path, {}).get(key)
    return WorkbookGasSettings.from_fields(values) if values is not None else None


def save_workbook_gas_settings(book, station, unit, settings):
    path, key = _settings_location(book, station, unit)
    with transaction():
        saved = read_json(path, {})
        saved[key] = asdict(settings)
        write_json(path, saved)


def _text(value):
    return re.sub(r'\s+', '', str(value).casefold()).replace('³', '3')


def _gas_role(value, *, units_only):
    text = _text(value)
    if text in ('c/h', 'с/н') or text.startswith(('c/h,', 'с/н,')):
        return RATIO
    for key, names, units in (
        (DENSITY, ('ρ', 'плотность'), ('кг/м3', 'кг/нм3')),
        (HEAT, ('qнр', 'qhp', 'теплотасгорания'), ('мдж/м3', 'мдж/нм3')),
    ):
        if (units_only and text in units) or (text.startswith(names) and text.endswith(units)):
            return key
    return None


def _dates(values):
    values = pd.Series(values, copy=False)
    if not pd.api.types.is_datetime64_any_dtype(values):
        values = values.where(values.map(lambda value: isinstance(value, (date, str, np.datetime64))))
    dates = pd.to_datetime(values, errors='coerce', format='mixed')
    if getattr(dates.dt, 'tz', None) is not None:
        raise ValueError('Часовой пояс истории газа и измерений должен быть согласован явно.')
    return normalize_half_hour_dates(dates.reset_index(drop=True))


def _positive(values):
    parsed = pd.to_numeric(values.astype(str).str.strip().str.replace(',', '.', regex=False), errors='coerce')
    return parsed.where(np.isfinite(parsed) & (parsed > 0)).to_numpy(dtype=float)


def _history(frame, start, date_column, columns):
    rows = frame.iloc[start:]
    dates = _dates(rows.iloc[:, date_column])
    values = {key: _positive(rows.iloc[:, column]) for key, column in columns.items()}
    data = pd.DataFrame(values, index=pd.DatetimeIndex(dates)).reindex(columns=[DENSITY, HEAT, RATIO])
    data = data.loc[data.index.notna() & data.notna().any(axis=1)].sort_index()
    if data.index.has_duplicates:
        raise ValueError('В датированной истории газа повторяются даты.')
    return dates.max(), data


def _find_history(frame, *, units_only=False):
    date_end = pd.NaT
    for row in range(min(len(frame), 10)):
        dates = [i for i, value in enumerate(frame.iloc[row]) if _text(value) in _DATE_LABELS]
        if len(dates) != 1:
            continue
        date_end, empty = _history(frame, row + 1, dates[0], {})
        for header in (row, row - 1) if row > 0 else (row,):
            labels = {}
            for column, value in enumerate(frame.iloc[header]):
                role = _gas_role(value, units_only=units_only)
                if role:
                    labels.setdefault(role, []).append(column)
            if not ({DENSITY, HEAT} <= labels.keys() or RATIO in labels):
                continue
            if any(len(matches) > 1 for matches in labels.values()):
                raise ValueError('В одной строке найдено несколько колонок одного газового параметра.')
            _, data = _history(frame, row + 1, dates[0], {key: cols[0] for key, cols in labels.items()})
            if not data.empty:
                return date_end, data
        return date_end, empty
    return date_end, pd.DataFrame(columns=[DENSITY, HEAT, RATIO])


def _reference_pair(frame):
    """A named pair in a legacy header may be available without dates or C/H."""
    pairs = set()
    for row in range(min(len(frame)-1, 10)):
        header = frame.iloc[row]
        if any(_text(value) in _DATE_LABELS for value in header):
            continue
        roles = [_gas_role(value, units_only=False) for value in header]
        if roles.count(DENSITY) != 1 or roles.count(HEAT) != 1:
            continue
        pair = tuple(_positive(frame.iloc[row+1, [roles.index(DENSITY), roles.index(HEAT)]]))
        if np.isfinite(pair).all():
            pairs.add(tuple(float(value) for value in pair))
    if len(pairs) > 1:
        raise ValueError('Найдено несколько недатированных пар плотности и Qнр. Укажите нужную пару вручную.')
    return next(iter(pairs), None)


def _composition(frame):
    names = {key.casefold(): key for key in COMPONENTS}
    candidates = []
    for row in range(min(len(frame), 10)):
        matched = [(i, names[str(value).strip().casefold()]) for i, value in enumerate(frame.iloc[row])
                   if str(value).strip().casefold() in names]
        if not matched:
            continue
        for other in (row - 1, row + 1):
            if not 0 <= other < len(frame):
                continue
            values = [(key, frame.iat[other, i]) for i, key in matched]
            present = [(key, value) for key, value in values if pd.notna(value) and str(value).strip()]
            try:
                parsed = {key: number(value, key) for key, value in present}
            except ValueError:
                continue
            if parsed and len(parsed) == len(present) and all(0 <= value <= 1 for value in parsed.values()):
                candidates.append(parsed)
    if not candidates:
        return {}
    best = max(len(item) for item in candidates)
    choices = [item for item in candidates if len(item) == best]
    return choices[0] if all(item == choices[0] for item in choices) else {}


@dataclass(frozen=True)
class WorkbookGas:
    history: pd.DataFrame
    history_end: pd.Timestamp
    source: str
    settings: WorkbookGasSettings | None
    components: dict[str, float]
    notices: tuple[str, ...] = ()
    reference_pair: tuple[float, float] | None = None

    @property
    def last_pair(self):
        pairs = self.history.dropna(subset=[DENSITY, HEAT])
        return pairs.iloc[-1] if not pairs.empty else None

    @property
    def continuation(self):
        manual = self.settings or WorkbookGasSettings()
        if manual.density is not None:
            return manual.density, manual.heat
        pair = self.last_pair
        if pair is not None:
            return float(pair[DENSITY]), float(pair[HEAT])
        return self.reference_pair or (None, None)

    @property
    def methane_percent(self):
        if self.settings is not None and self.settings.methane_percent is not None:
            return self.settings.methane_percent
        return self.components.get('Methane', 0.0) * 100 or None

    def ch_fallback(self):
        if self.settings is not None and self.settings.ratio is not None:
            return self.settings.ratio, 'введённое значение'
        recorded = self.history[RATIO].dropna()
        if not recorded.empty:
            return float(recorded.iloc[-1]), 'последнее значение из книги'
        if len(self.components) > 1 and math.isclose(sum(self.components.values()), 1.0, abs_tol=.001):
            try:
                return calculate_ch(self.components), 'полный состав из книги'
            except ValueError:
                pass
        if self.methane_percent is not None:
            return calculate_ch({'Methane': self.methane_percent / 100}), 'приближение по метану'
        return None, 'нет данных'

    def values(self, dates):
        dates = pd.DatetimeIndex(_dates(dates))
        historical = self.history.reindex(dates)
        result = {key: historical[key].to_numpy(dtype=float, copy=True) for key in historical}
        density, heat = self.continuation
        if density is not None:
            has_history = self.last_pair is not None
            tail = dates.notna() & (dates > self.history_end) if has_history else dates.notna()
            result[DENSITY][tail] = density
            result[HEAT][tail] = heat
        ratio, method = self.ch_fallback()
        if ratio is not None:
            fill = dates.notna() & ~np.isfinite(result[RATIO])
            if method == 'последнее значение из книги':
                fill &= dates > self.history[RATIO].last_valid_index()
            result[RATIO][fill] = ratio
        return result

    def summary(self):
        density, heat = self.continuation
        pair = self.last_pair
        ratio, method = self.ch_fallback()
        details = []
        def formatted(value, digits=6):
            return f'{value:.{digits}g}'.replace('.', ',')

        if pair is not None:
            details.append(f'Последняя пара на листе «{self.source}» за {pair.name:%d.%m.%Y %H:%M} — '
                           f'{formatted(pair[DENSITY])} кг/нм³ и {formatted(pair[HEAT])} МДж/нм³.')
        elif self.reference_pair is not None:
            details.append(f'Пара без даты на листе «Результаты» — {formatted(self.reference_pair[0])} кг/нм³ '
                           f'и {formatted(self.reference_pair[1])} МДж/нм³.')
        if density is not None:
            interval = 'для новых дат' if pair is not None else 'на весь диапазон'
            if details and (self.settings is None or self.settings.density is None):
                details[-1] += f' Используем её {interval}.'
            else:
                details.append(f'Введённая пара {interval} — {formatted(density)} кг/нм³ и {formatted(heat)} МДж/нм³.')
        else:
            details.append('Пара плотности и Qнр для продолжения недоступна. Зависящие показатели будут без результата.')
        details.append(f'C/H — {formatted(ratio)} ({method}).' if ratio is not None else 'C/H — нет данных.')
        return '\n'.join([*details, *self.notices])


def read_workbook_gas(path, settings=None, setup=None):
    history_end = pd.NaT
    history = pd.DataFrame(columns=[DENSITY, HEAT, RATIO])
    source, components, notices = '', {}, []
    reference = None
    with pd.ExcelFile(path, engine='calamine') as book:
        for name in ('Данные', 'Результаты', GAS_SHEET):
            if name not in book.sheet_names:
                continue
            frame = book.parse(name, header=None)
            if not components:
                components = _composition(frame)
            try:
                bindings = setup.bindings if setup is not None else {}
                if name == 'Данные' and 'date' in bindings:
                    end, data = _history(frame, setup.header_row + 1,
                                         column_index_from_string(bindings['date']['column']) - 1,
                                         {role: column_index_from_string(bindings[key]['column']) - 1 for key, role in
                                          (('gas_density', DENSITY), ('q_lower', HEAT), ('gas_c_h', RATIO)) if key in bindings})
                    if data.empty:
                        end, data = _find_history(frame)
                else:
                    end, data = _find_history(frame, units_only=(name == 'Результаты'))
            except ValueError as error:
                notices.append(f'Лист «{name}» — {error}')
                continue
            if name == 'Данные':
                history_end = end
            if not data.empty and (history.empty or history.dropna(subset=[DENSITY, HEAT]).empty):
                history, source = data, name
                if pd.isna(history_end) or (pd.notna(end) and end > history_end):
                    history_end = end
            if name == 'Результаты' and history.dropna(subset=[DENSITY, HEAT]).empty:
                try:
                    reference = _reference_pair(frame)
                except ValueError as error:
                    notices.append(str(error))
    return WorkbookGas(history, history_end, source, settings, components, tuple(notices), reference)


def write_workbook_gas(book, gas, dates):
    sheet = book.create_sheet(GAS_SHEET)
    dates = pd.DatetimeIndex(_dates(dates)).dropna().unique().sort_values()
    values = gas.values(dates)
    confirmed_ratio = (values[RATIO] if gas.ch_fallback()[1] in ('введённое значение', 'полный состав из книги')
                       else gas.history[RATIO].reindex(dates))
    for column, width in zip('ABCDEFG', (22, 24, 22, 15, 21, 78, 16)):
        sheet.column_dimensions[column].width = width
    sheet.freeze_panes = 'B2'
    sheet.append(['Дата', 'Плотность, кг/нм³', 'Qнр, МДж/нм³', 'C/H', 'C/H для расчёта', 'Источник',
                  'Methane' if gas.methane_percent is not None else None])
    summary = iter(gas.summary().splitlines())
    methane = gas.methane_percent / 100 if gas.methane_percent is not None else None
    for i, record in enumerate(zip(dates, values[DENSITY], values[HEAT], confirmed_ratio, values[RATIO])):
        moment, *numbers = record
        sheet.append([moment.to_pydatetime(), *[float(n) if np.isfinite(n) else None for n in numbers],
                      next(summary, None), methane if i == 0 else None])
    for line in summary:
        sheet.append([None, None, None, None, None, line])
