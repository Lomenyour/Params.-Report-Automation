"""User-selected dates and measured fuel quality for analysis."""
from dataclasses import dataclass
from datetime import date
from math import isfinite

import numpy as np
import pandas as pd

from periods import LOW_POWER


def _optional_day(value):
    if value is None or value == '':
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError as error:
        raise ValueError('Укажите корректную календарную дату.') from error


@dataclass(frozen=True)
class DateRange:
    start: date | None = None
    end: date | None = None

    def __post_init__(self):
        start, end = _optional_day(self.start), _optional_day(self.end)
        if start is not None and end is not None and start > end:
            raise ValueError('Дата начала должна быть не позже даты окончания.')
        object.__setattr__(self, 'start', start)
        object.__setattr__(self, 'end', end)

    @property
    def active(self):
        return self.start is not None or self.end is not None

    def select(self, dates):
        dates = pd.to_datetime(dates, errors='coerce')
        eligible = dates.notna()
        if self.start is not None:
            eligible &= dates >= pd.Timestamp(self.start)
        if self.end is not None:
            eligible &= dates.dt.normalize() <= pd.Timestamp(self.end)
        return eligible

    def overlaps(self, start, end):
        return ((self.start is None or pd.Timestamp(end).date() >= self.start)
                and (self.end is None or pd.Timestamp(start).date() <= self.end))

    @property
    def label(self):
        if not self.active:
            return 'Все даты'
        start = self.start.strftime('%d.%m.%Y') if self.start else 'начало'
        end = self.end.strftime('%d.%m.%Y') if self.end else 'конец'
        return f'{start} – {end}'


def _optional_flow(value):
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        result = float(str(value).strip().replace(',', '.'))
    except ValueError as error:
        raise ValueError('Укажите числовые границы расхода B.') from error
    if not isfinite(result) or result < 0:
        raise ValueError('Границы расхода B должны быть конечными и неотрицательными.')
    return result


def hourly_rows(dates):
    dates = pd.to_datetime(dates, errors='coerce')
    return dates.eq(dates.dt.floor('h')).to_numpy()


@dataclass(frozen=True)
class FuelFilter:
    dates: DateRange = DateRange()
    minimum: float | None = None
    maximum: float | None = None

    def __post_init__(self):
        minimum, maximum = _optional_flow(self.minimum), _optional_flow(self.maximum)
        if minimum is not None and maximum is not None and maximum < minimum:
            raise ValueError('Верхняя граница расхода B должна быть не меньше нижней.')
        object.__setattr__(self, 'minimum', minimum)
        object.__setattr__(self, 'maximum', maximum)

    @property
    def active(self):
        return self.dates.active or self.minimum is not None or self.maximum is not None

    def select(self, frame, *, hourly=False):
        if not (self.active or hourly):
            return np.ones(len(frame), dtype=bool)
        if 'fuel_flow' not in frame or (hourly and 'power_n' not in frame):
            return np.zeros(len(frame), dtype=bool)
        flow = pd.to_numeric(frame['fuel_flow'], errors='coerce').to_numpy(dtype=float)
        eligible = self.dates.select(frame['date']).to_numpy() & np.isfinite(flow) & (flow > 0)
        if self.minimum is not None:
            eligible &= flow >= self.minimum
        if self.maximum is not None:
            eligible &= flow <= self.maximum
        if hourly:
            measured = pd.to_numeric(frame['power_n'], errors='coerce').to_numpy(dtype=float)
            eligible &= hourly_rows(frame['date']) & np.isfinite(measured) & (measured > LOW_POWER)
        return eligible

    def degradation_rows(self, values):
        if values is None or not self.active:
            return values
        scoped = values.loc[self.dates.select(values['date'])].copy()
        rejected = ~self.select(scoped)
        for metric in ('fuel_specific', 'eta_gtu'):
            if metric in scoped:
                scoped.loc[rejected, metric] = np.nan
        if 'eta_gtu' in scoped:
            eta = pd.to_numeric(scoped['eta_gtu'], errors='coerce')
            scoped.loc[~((eta > 0) & (eta <= 100)), 'eta_gtu'] = np.nan
        if 'fuel_specific' in scoped:
            specific = pd.to_numeric(scoped['fuel_specific'], errors='coerce')
            scoped.loc[specific <= 0, 'fuel_specific'] = np.nan
        return scoped


@dataclass(frozen=True)
class AnalysisSelection:
    fuel: FuelFilter = FuelFilter()
    rh_dates: DateRange = DateRange()
    hourly: bool = False

    @property
    def active(self):
        return self.fuel.active or self.rh_dates.active or self.hourly

    def description(self, flow_unit=''):
        return {
            'Даты достоверного расхода': self.fuel.dates.label,
            'Даты РХ': self.rh_dates.label,
            'Минимум B': self.fuel.minimum,
            'Максимум B': self.fuel.maximum,
            'Единицы B': flow_unit,
            'Режим РХ и перерасхода': 'Пары B и N в 00 минут' if self.hourly else 'Получасовой',
            'Вес строки для перерасхода, ч': 1.0 if self.hourly else 0.5,
            'Вес строки для недовыработки, ч': 0.5,
        }

    @classmethod
    def from_fields(cls, fields):
        hourly = fields.get('hourly', False)
        if type(hourly) is not bool:
            raise ValueError('Выберите режим расчёта по времени.')
        return cls(FuelFilter(DateRange(fields.get('fuel_start'), fields.get('fuel_end')),
                              fields.get('minimum'), fields.get('maximum')),
                   DateRange(fields.get('rh_start'), fields.get('rh_end')), hourly)
