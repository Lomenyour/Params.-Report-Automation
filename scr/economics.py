"""Потери по местным порогам каждого периода и пригодным получасовым строкам."""
from __future__ import annotations

from dataclasses import dataclass, replace

import numpy as np
import pandas as pd

from degradation_filters import FUEL_MAX as B_MAX, exclusion_mask
from fuel_selection import AnalysisSelection
from periods import LOW_POWER
from time_axis import HALF_HOUR, normalize_half_hour_dates, require_half_hour_grid, require_unique_dates
from vna_units import (VNA_PERCENT_MAX, dominant_vna_interval, valid_vna, vna_bin_counts,
                       vna_interval_mask, vna_unit)

DT_HOURS = 0.5
B_MIN = 150.0
T_MIN, T_MAX = -40.0, 50.0
WORKING_SHARE = .80
ANNUAL_HOURS = 8760.0
ANNUALIZE_OPERATING = 'operating_hours'
ANNUALIZE_QUALIFIED = 'qualified_hours'
ANNUALIZATION_LABELS = {
    ANNUALIZE_OPERATING: 'По наработке',
    ANNUALIZE_QUALIFIED: 'По учтённым часам',
}
POWER_HOURS = 'Учтено для недовыработки, ч'
FUEL_HOURS = 'Учтено для перерасхода, ч'
POWER_UPPER = 'Верхняя граница Nприв, МВт'
VNA_UPPER = 'Верхняя граница ВНА, {unit}'
ECONOMICS_COLUMNS = [
    'Период', 'Начало', 'Конец', 'Недовыработка, МВт·ч', 'Недовыработка, руб',
    'Перерасход, нм³', 'Перерасход, руб', 'Общие издержки, руб', 'Наработка, ч',
    'Порог Nприв, МВт', 'Порог ВНА, %', POWER_HOURS, FUEL_HOURS, 'Статус расчёта',
]


@dataclass(frozen=True)
class LocalEconomicsThresholds:
    power: float | None = None
    vna: float | None = None
    power_upper: float | None = None
    vna_upper: float | None = None

    @property
    def active(self):
        return any(value is not None for value in (self.power, self.vna, self.power_upper, self.vna_upper))

    def _validate_order(self):
        for label, lower, upper in (('Nприв', self.power, self.power_upper),
                                    ('ВНА', self.vna, self.vna_upper)):
            if lower is not None and upper is not None and upper < lower:
                raise ValueError(f'Верхняя граница {label} ({upper:g}) меньше нижней ({lower:g}).')

    def resolve(self, automatic):
        limits = replace(self, power=automatic.power if self.power is None else self.power,
                         vna=automatic.vna if self.vna is None else self.vna)
        limits._validate_order()
        return limits

    @classmethod
    def from_values(cls, power, vna, unit, *, power_upper=None, vna_upper=None):
        def number(value, label):
            if value is None or (isinstance(value, str) and not value.strip()):
                return None
            try:
                if isinstance(value, (bool, np.bool_)):
                    raise ValueError
                result = float(str(value).strip().replace(',', '.'))
            except ValueError as error:
                raise ValueError(f'Введите число для границы {label}.') from error
            if not np.isfinite(result):
                raise ValueError(f'Введите конечное число для границы {label}.')
            return result

        power = number(power, 'Nприв')
        vna = number(vna, 'ВНА')
        power_upper = number(power_upper, 'Nприв')
        vna_upper = number(vna_upper, 'ВНА')
        if any(value is not None and value < 0 for value in (power, power_upper)):
            raise ValueError('Границы Nприв должны быть неотрицательными.')
        if unit == '%' and any(value is not None and not 0 <= value <= VNA_PERCENT_MAX
                               for value in (vna, vna_upper)):
            raise ValueError(f'Границы ВНА должны быть в диапазоне от 0 до {VNA_PERCENT_MAX} %.')
        limits = cls(power, vna, power_upper, vna_upper)
        limits._validate_order()
        return limits


def format_economics_interval(label, lower, upper, unit):
    numbers = [pd.to_numeric(value.replace(',', '.') if isinstance(value, str) else value, errors='coerce')
               for value in (lower, upper)]
    low, high = (f'{value:.12g}'.replace('.', ',') if pd.notna(value) and np.isfinite(value) else ''
                 for value in numbers)
    if low and high:
        return f'{low} ≤ {label} ≤ {high} {unit}'
    if low:
        return f'{label} ≥ {low} {unit}'
    if high:
        return f'{label} ≤ {high} {unit}'
    return f'{label} — границы недоступны'


def _num(data, name):
    if name not in data:
        return np.full(len(data), np.nan)
    return pd.to_numeric(data[name], errors='coerce').to_numpy(dtype=float)


def _bpriv(data):
    b, fuel, power = (_num(data, key) for key in ('fuel_specific', 'fuel', 'power'))
    with np.errstate(divide='ignore', invalid='ignore'):
        derived = fuel / power
    return np.where(np.isfinite(b), b, derived)


def _ambient_temperature(data):
    for key in ('ambient_temperature', 'Токр.воздуха', 't'):
        if key in data:
            return _num(data, key)
    return np.full(len(data), np.nan)


def _ols(y, x):
    y, x = np.asarray(y, dtype=float), np.asarray(x, dtype=float)
    valid = np.isfinite(x) & np.isfinite(y)
    if valid.sum() < 2 or np.unique(x[valid]).size < 2:
        return np.nan, np.nan, int(valid.sum())
    slope, intercept = np.polyfit(x[valid], y[valid], 1)
    return float(slope), float(intercept), int(valid.sum())


def _working_mask(data):
    power = _num(data, 'power')
    return np.isfinite(power) & (power > LOW_POWER)


def build_vna_distribution(data):
    """Верхние целые интервалы ВНА до покрытия 80 % рабочих записей."""
    vna = _num(data, 'vna')
    unit = vna_unit(data)
    valid = _working_mask(data) & valid_vna(vna, unit)
    starts, counts = vna_bin_counts(vna[valid], unit)
    total = int(counts.sum())
    cumulative = np.cumsum(counts[::-1])[::-1]
    distribution = pd.DataFrame({
        f'ВНА от, {unit}': starts, f'ВНА до, {unit}': starts + 1, 'Записей': counts,
        'Доля, %': counts / total * 100 if total else np.zeros(len(counts)),
        'Накопленная доля сверху, %': cumulative / total * 100 if total else np.zeros(len(counts)),
    })
    eligible = np.flatnonzero(cumulative >= total * WORKING_SHARE) if total else []
    return distribution, float(starts[eligible[-1]]) if len(eligible) else None


def _period_mask(data, number, row):
    if 'period' in data:
        return _num(data, 'period') == number
    return pd.to_datetime(data['date']).between(row.date_start, row.date_end).to_numpy()


def _merge_vna(result, vna_data, location):
    if 'vna' in result and pd.to_numeric(result.vna, errors='coerce').notna().any():
        return result
    if vna_data is None or 'vna' not in vna_data:
        result['vna'] = np.nan
        return result
    right = vna_data[['date', 'vna']].copy()
    original = pd.to_datetime(right.date, errors='coerce')
    right['date'] = normalize_half_hour_dates(original)
    rows = vna_data['excel_row'].to_numpy() if 'excel_row' in vna_data else None
    require_unique_dates(right.date, original, f'{location}, данные ВНА', rows)
    combined = result.drop(columns=['vna'], errors='ignore').merge(right, on='date', how='left', sort=False)
    combined.attrs["vna_unit"] = vna_unit(vna_data)
    return combined


def _strict_sum(values):
    values = np.asarray(values, dtype=float)
    return float(values.sum()) if len(values) and np.isfinite(values).all() else np.nan


def _common_threshold(periods, key):
    values = [row[key] for row in periods]
    return values[0] if values and np.isfinite(values).all() and len(set(values)) == 1 else np.nan


def calculate_economics(data, periods_df, gas_price_rub_per_m3,
                        electricity_price_rub_per_mwh, power_threshold=None,
                        vna_data=None, electricity_cost_rub_per_mwh=0.,
                        delta_table=None, nominal_hours=None, *, date_location=None, vna_windows=None,
                        filters=(), local_thresholds=None, analysis=AnalysisSelection(),
                        annualization_mode=ANNUALIZE_QUALIFIED):
    """Своё окно режима/часы для каждого периода и каждого вида потерь.

    power_threshold/nominal_hours оставлены для совместимости вызывающего
    кода; глобальные пороги не управляют экономическими выборками.
    delta_table используется только для справочной длительности периодов.
    """
    from RH_raschet import build_power_distribution

    if annualization_mode not in ANNUALIZATION_LABELS:
        raise ValueError('Выберите режим приведения экономики к году.')
    location = date_location or 'Экономика'
    vna_windows = vna_windows or {}
    original = pd.to_datetime(data['date'], errors='coerce')
    if original.isna().any():
        raise ValueError('Для построчной экономики нужны корректные даты всех строк.')
    combined = data.assign(date=normalize_half_hour_dates(original),
                           date_original=data.get('date_original', original))
    rows = data['excel_row'].to_numpy() if 'excel_row' in data else None
    require_unique_dates(combined.date, original, location, rows)
    combined = _merge_vna(combined, vna_data, location)
    unit = vna_unit(combined)
    vna_column = f'Порог ВНА, {unit}'
    vna_upper_column = VNA_UPPER.format(unit=unit)
    local_thresholds = local_thresholds or {}
    period_numbers = set(periods_df.get('period', ()))
    if any(type(number) is not int or number not in period_numbers for number in local_thresholds):
        raise ValueError('Порог указан для периода вне текущего расчёта.')
    local_thresholds = {
        number: LocalEconomicsThresholds.from_values(values.power, values.vna, unit,
                                                     power_upper=values.power_upper, vna_upper=values.vna_upper)
        for number, values in local_thresholds.items()
    }
    if not periods_df.empty:
        periods_df = periods_df.assign(**{
            column: normalize_half_hour_dates(pd.to_datetime(periods_df[column]))
            for column in ('date_start', 'date_end')
        })
    price = float(gas_price_rub_per_m3)
    electricity_price = float(electricity_price_rub_per_mwh)
    electricity_cost = float(electricity_cost_rub_per_mwh)
    if not np.isfinite([price, electricity_price, electricity_cost]).all():
        raise ValueError('Для экономики нужны конечные числовые тарифы.')
    margin = electricity_price - electricity_cost
    periods, row_losses, distributions, durations = [], [], [], []
    automatic_thresholds = {}
    fuel_scoped = analysis.fuel.active or analysis.hourly
    fuel_dt = 1.0 if analysis.hourly else DT_HOURS
    gas_windows = (delta_table.attrs.get('vna_windows', vna_windows)
                   if analysis.fuel.dates.active and delta_table is not None else vna_windows)
    fuel_periods = set()
    # The period summary counts working rows by measured N before loss filters.
    operating_hours_by_period = _num(periods_df, 'records') * DT_HOURS
    for row, period_operating_hours in zip(periods_df.itertuples(index=False), operating_hours_by_period):
        number = int(row.period)
        if analysis.fuel.dates.overlaps(row.date_start, row.date_end):
            fuel_periods.add(number)
        part = combined.loc[_period_mask(combined, number, row)].sort_values('date', kind='stable').copy()
        if part.empty:
            # An accepted period with no observations must not disappear from totals.
            part = combined.iloc[:0].copy()
        dates = pd.DatetimeIndex(part.date)
        if len(dates) and ((dates < row.date_start) | (dates > row.date_end)).any():
            raise ValueError(f'Экономика: строки периода {number} выходят за его границы.')
        rows = part['excel_row'].to_numpy() if 'excel_row' in part else None
        require_half_hour_grid(part.date, f'{location}, период {number}', rows,
                               original=part.date_original)
        gaps = np.diff(dates.as_unit('ns').asi8)
        step_ns = HALF_HOUR.value
        hours = _num(part, 'hours')
        finite_hours = hours[np.isfinite(hours)]
        if np.any(np.diff(finite_hours) <= 0):
            raise ValueError(f'Экономика: счётчик часов периода {number} должен возрастать.')
        tau = hours - hours[0] if len(hours) else hours
        durations.append(float(hours[-1] - hours[0]) if len(hours) else np.nan)
        power, b, vna = _num(part, 'power'), _bpriv(part), _num(part, 'vna')
        temperature = _ambient_temperature(part)
        power_excluded = exclusion_mask(part, number, 'power', filters)
        fuel_excluded = exclusion_mask(part, number, 'fuel_specific', filters)
        working = np.isfinite(power) & (power > LOW_POWER) & ~power_excluded
        power_distribution, auto_power = build_power_distribution(part.loc[working])
        vna_distribution, auto_vna = build_vna_distribution(part)
        automatic = automatic_thresholds[number] = LocalEconomicsThresholds(auto_power, auto_vna)
        try:
            limits = local_thresholds.get(number, LocalEconomicsThresholds()).resolve(automatic)
        except ValueError as error:
            raise ValueError(f'Период {number}. {error}') from error
        n_limit = np.nan if limits.power is None else float(limits.power)
        vna_limit = np.nan if limits.vna is None else float(limits.vna)
        for name, table in (('power', power_distribution), ('vna', vna_distribution)):
            table = table.copy(); table.insert(0, 'Период', number)
            distributions.append((name, table))
        vna_valid = valid_vna(vna, unit)
        temperature_ok = np.isnan(temperature) | ((temperature > T_MIN) & (temperature < T_MAX))
        time_ok = np.isfinite(tau) & (tau >= 0)
        power_quality = working & vna_valid & temperature_ok & time_ok
        fuel_scope = analysis.fuel.select(part, hourly=analysis.hourly)
        if fuel_scoped:
            corrected_flow = _num(part, 'fuel')
            fuel_scope &= np.isfinite(corrected_flow) & (corrected_flow > 0)
        fuel_quality = power_quality & np.isfinite(b) & (b > B_MIN) & (b < B_MAX) & ~fuel_excluded & fuel_scope
        # The regression interval and the hours eligible for losses are separate.
        in_interval = np.zeros(len(part), dtype=bool)
        interval_label = 'нет данных'
        if number in vna_windows:
            window = vna_windows[number]
            if window is not None:
                in_interval = window.select(vna)
                interval_label = f'{window.label} ({int((power_quality & in_interval).sum())})'
        else:
            interval = dominant_vna_interval(part.loc[power_quality])
            if interval is not None:
                left, right, count = interval
                in_interval = vna_interval_mask(vna, left, right, unit)
                interval_label = f'{left:.0f}–{right:.0f} {unit} ({count})'
        k_n, _, n_count = _ols(power[power_quality & in_interval], tau[power_quality & in_interval])
        fuel_interval = in_interval
        fuel_interval_label = interval_label
        if fuel_scoped:
            fuel_interval = np.zeros(len(part), dtype=bool)
            fuel_interval_label = 'нет данных'
            if number in gas_windows:
                gas_window = gas_windows[number]
                if gas_window is not None:
                    fuel_interval = gas_window.select(vna)
                    fuel_interval_label = f'{gas_window.label} ({int((fuel_quality & fuel_interval).sum())})'
            else:
                gas_interval = dominant_vna_interval(part.loc[fuel_quality])
                if gas_interval is not None:
                    left, right, count = gas_interval
                    fuel_interval = vna_interval_mask(vna, left, right, unit)
                    fuel_interval_label = f'{left:.0f}–{right:.0f} {unit} ({count})'
        k_b, _, b_count = _ols(b[fuel_quality & fuel_interval], tau[fuel_quality & fuel_interval])
        thresholds_known = np.isfinite(n_limit) and np.isfinite(vna_limit)
        regime = working & vna_valid & (power >= n_limit) & (vna >= vna_limit)
        if limits.power_upper is not None:
            regime &= power <= limits.power_upper
        if limits.vna_upper is not None:
            regime &= vna <= limits.vna_upper
        n_mask, b_mask = regime & power_quality, regime & fuel_quality
        n_hours, b_hours = float(n_mask.sum() * DT_HOURS), float(b_mask.sum() * fuel_dt)
        gas_tau = tau - tau[fuel_quality][0] if fuel_scoped and fuel_quality.any() else tau

        def losses(slope, eligible, fuel=False):
            rates = np.zeros(len(part), dtype=float)
            rates[power_excluded | ((fuel_excluded | ~fuel_scope) if fuel else False)] = np.nan
            # Unavailable observations stay distinguishable from a valid zero.
            rates[~np.isfinite(power) | (working & (~vna_valid | ~time_ok | ~temperature_ok))] = np.nan
            rates[regime & ~eligible] = np.nan
            available = thresholds_known and np.isfinite(slope) and eligible.any()
            if available:
                duration = gas_tau if fuel else tau
                rates[eligible] = np.maximum((slope if fuel else -slope) * duration[eligible], 0.)
                if fuel:
                    rates[eligible] *= power[eligible]
                quantity = float(rates[eligible].sum() * (fuel_dt if fuel else DT_HOURS))
                status = 'рассчитано'
            else:
                rates[working if not thresholds_known else regime] = np.nan
                quantity, status = np.nan, 'нет данных'
            return rates, quantity, status

        n_rates, n_mwh, n_status = losses(k_n, n_mask)
        b_rates, b_nm3, b_status = losses(k_b, b_mask, fuel=True)
        if number not in fuel_periods:
            b_status = 'вне выбранных дат'
        n_money, b_money = n_mwh * margin, b_nm3 * price
        quality = dict(rows=len(part), gap_count=int((gaps > step_ns).sum()),
            missing_half_hours=int(np.maximum(gaps // step_ns - 1, 0).sum()),
            invalid_power=int((~np.isfinite(power)).sum()),
            invalid_vna=int((~vna_valid).sum()), invalid_b=int((~np.isfinite(b) | (b <= B_MIN) | (b >= B_MAX)).sum()),
            invalid_temperature=int((~temperature_ok).sum()), missing_temperature=int(np.isnan(temperature).sum()),
            invalid_hours=int((~time_ok).sum()), timezone=str(dates.tz) if dates.tz else None)
        period = {
            'Период': number, 'Начало': pd.Timestamp(row.date_start), 'Конец': pd.Timestamp(row.date_end),
            'Недовыработка, МВт·ч': n_mwh, 'Недовыработка, руб': n_money,
            'Перерасход, нм³': b_nm3, 'Перерасход, руб': b_money, 'Общие издержки, руб': n_money + b_money,
            'Наработка, ч': period_operating_hours if np.isfinite(period_operating_hours) else None,
            'Порог Nприв, МВт': n_limit, vna_column: vna_limit,
            POWER_UPPER: limits.power_upper, vna_upper_column: limits.vna_upper,
            POWER_HOURS: n_hours, FUEL_HOURS: b_hours,
            'Статус расчёта': f'Мощность: {n_status}; газ: {b_status}',
            'k_Nприв': k_n, 'k_bприв': k_b, 'точек регрессии N': n_count,
            'точек регрессии b': b_count, 'VNA-интервал регрессии': interval_label, 'quality': quality,
        }
        if fuel_scoped:
            period['VNA-интервал регрессии газа'] = fuel_interval_label
        periods.append(period)
        for index, date in enumerate(dates):
            row_losses.append(dict(date=date, period=number, tau_hours=float(tau[index]),
                power_threshold=n_limit, vna_threshold=vna_limit,
                power_eligible=bool(n_mask[index]), fuel_eligible=bool(b_mask[index]),
                power_loss_rate=float(n_rates[index]), fuel_loss_rate=float(b_rates[index]),
                power_loss_mwh=float(n_rates[index] * DT_HOURS),
                fuel_loss_nm3=float(b_rates[index] * fuel_dt)))

    total = {'Период': 'ИТОГО'}
    quantities = ('Недовыработка, МВт·ч', 'Недовыработка, руб', 'Перерасход, нм³', 'Перерасход, руб', 'Общие издержки, руб')
    for key in quantities[:2]:
        total[key] = _strict_sum([part[key] for part in periods])
    for key in quantities[2:4]:
        total[key] = _strict_sum([part[key] for part in periods if part['Период'] in fuel_periods])
    total['Общие издержки, руб'] = (
        total['Недовыработка, руб'] + total['Перерасход, руб'] if analysis.fuel.dates.active
        else _strict_sum([part['Общие издержки, руб'] for part in periods])
    )
    n_hours = float(sum(part[POWER_HOURS] for part in periods))
    b_hours = float(sum(part[FUEL_HOURS] for part in periods))
    operating_hours = _strict_sum(operating_hours_by_period)
    total.update({'Наработка, ч': operating_hours, POWER_HOURS: n_hours, FUEL_HOURS: b_hours,
                  'Статус расчёта': 'рассчитано' if all(np.isfinite(total[k]) for k in quantities) else 'есть недоступные результаты'})
    annual_n_hours, annual_b_hours = (
        (operating_hours, operating_hours) if annualization_mode == ANNUALIZE_OPERATING else (n_hours, b_hours)
    )
    annualized = {}
    for name, key, denominator in (
        ('underproduction_mwh', 'Недовыработка, МВт·ч', annual_n_hours),
        ('underproduction_rub', 'Недовыработка, руб', annual_n_hours),
        ('fuel_overrun_nm3', 'Перерасход, нм³', annual_b_hours),
        ('fuel_overrun_rub', 'Перерасход, руб', annual_b_hours),
    ):
        annualized[name] = total[key] * ANNUAL_HOURS / denominator if denominator > 0 else np.nan
    annualized['total_cost_rub'] = annualized['underproduction_rub'] + annualized['fuel_overrun_rub']
    if not analysis.fuel.dates.active and delta_table is not None and {'Часы начала', 'Часы конца'} <= set(delta_table.columns):
        durations = (pd.to_numeric(delta_table['Часы конца'], errors='coerce') -
                     pd.to_numeric(delta_table['Часы начала'], errors='coerce')).tolist()
    total_period_hours = _strict_sum(durations)
    extras = [total,
        {'Период': 'Суммарные издержки, связанные с перерасходом, приведенные к году эксплуатации',
         'Перерасход, нм³': annualized['fuel_overrun_nm3'], 'Перерасход, руб': annualized['fuel_overrun_rub']},
        {'Период': 'Упущенная выгода, связанная с недопоставкой электроэнергии в сеть, приведенная к году эксплуатации',
         'Недовыработка, МВт·ч': annualized['underproduction_mwh'], 'Недовыработка, руб': annualized['underproduction_rub']},
        {'Период': 'Суммарные издержки, приведенные к году эксплуатации',
         'Общие издержки, руб': annualized['total_cost_rub'], POWER_HOURS: annual_n_hours, FUEL_HOURS: annual_b_hours,
         'Статус расчёта': ANNUALIZATION_LABELS[annualization_mode]},
        {'Период': 'Длительность принятых периодов', 'Наработка, ч': total_period_hours},
        {'Период': 'Учтённые часы недовыработки: местные пороги и качество', 'Наработка, ч': n_hours},
        {'Период': 'Учтённые часы перерасхода: местные пороги и качество', 'Наработка, ч': b_hours},
    ] if periods else []
    columns = [vna_column if column == 'Порог ВНА, %' else column for column in ECONOMICS_COLUMNS]
    if any(limits.power_upper is not None for limits in local_thresholds.values()):
        columns.insert(columns.index('Порог Nприв, МВт') + 1, POWER_UPPER)
    if any(limits.vna_upper is not None for limits in local_thresholds.values()):
        columns.insert(columns.index(vna_column) + 1, vna_upper_column)
    notes = []
    if analysis.fuel.active:
        notes.append(f'Перерасход по достоверному расходу: {analysis.fuel.dates.label}.')
        for label, value in (('B ≥', analysis.fuel.minimum), ('B ≤', analysis.fuel.maximum)):
            if value is not None:
                notes.append(f'{label} {value:g} {combined.attrs.get("fuel_flow_unit") or "(единицы книги)"}.')
    if analysis.hourly:
        notes.append('Перерасход по парам B и N в 00 минут, принятая точка представляет 1 ч.')
    if periods and notes:
        extras.append({'Период': ' '.join(notes)})
    table = pd.DataFrame(periods + extras).reindex(columns=columns)
    return dict(table=table, annualized=annualized, total_period_hours=total_period_hours,
        annualization_mode=annualization_mode, operating_hours=operating_hours,
        annualization_hours={'underproduction': annual_n_hours, 'fuel': annual_b_hours}, periods=periods,
        automatic_thresholds=automatic_thresholds,
        row_losses=pd.DataFrame(row_losses),
        distribution=pd.concat([table for name, table in distributions if name == 'vna'], ignore_index=True) if distributions else pd.DataFrame(),
        power_distributions=pd.concat([table for name, table in distributions if name == 'power'], ignore_index=True) if distributions else pd.DataFrame(),
        vna_unit=unit, vna_threshold=_common_threshold(periods, vna_column),
        power_threshold=_common_threshold(periods, 'Порог Nприв, МВт'),
        gas_price_rub_per_m3=price, electricity_price_rub_per_mwh=electricity_price,
        electricity_cost_rub_per_mwh=electricity_cost, electricity_margin_rub_per_mwh=margin,
        fuel_analysis_note=' '.join(notes), fuel_sample_hours=fuel_dt,
        method='period_thresholds_hourly_fuel_v1' if analysis.hourly else 'period_thresholds_half_hour_v2')


def print_economics(result):
    print('\n' + '=' * 90)
    print('ЭКОНОМИКА: местные пороги каждого периода; каждая пригодная строка × 0,5 ч.')
    print(f'Приведение к году — {ANNUALIZATION_LABELS[result["annualization_mode"]]}.')
    unit = result.get('vna_unit', '%')
    vna_column = f'Порог ВНА, {unit}'
    for period in result['periods']:
        quality = period['quality']
        power = format_economics_interval('Nприв', period['Порог Nприв, МВт'], period.get(POWER_UPPER), 'МВт')
        vna = format_economics_interval('ВНА', period[vna_column], period.get(VNA_UPPER.format(unit=unit)), unit)
        print(f'Период {period["Период"]}. {power}, {vna}. {period["Статус расчёта"]}.')
        print(f'  Контроль: {quality}')
    display = result['table'].copy()
    numeric = display.select_dtypes(include='number').columns
    display[numeric] = display[numeric].round(3)
    print(display.to_string(index=False, na_rep='—'))
    print('=' * 90)
