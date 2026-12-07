"""Quality exclusions for the measured values used by the report."""
from dataclasses import dataclass
import math

import numpy as np
import pandas as pd

from time_axis import normalize_half_hour_dates


FUEL_MAX = 600.0
FILTER_METRICS = ("power", "fuel_specific", "eta_gtu")


@dataclass(frozen=True)
class DegradationFilter:
    period: int
    metric: str
    lower: float
    upper: float
    dates: frozenset[pd.Timestamp]


def exclusion_mask(data, period, metric, filters):
    """Match a confirmed exclusion by measurement date, independently of row order."""
    dates = next((band.dates for band in filters
                  if band.period == period and band.metric == metric), None)
    if not dates:
        return np.zeros(len(data), dtype=bool)
    return normalize_half_hour_dates(pd.to_datetime(data["date"])).isin(dates).to_numpy()


def quality_values(data, period, metric, filters=()):
    values = pd.to_numeric(data[metric], errors="coerce").to_numpy(dtype=float)
    allowed = ~exclusion_mask(data, period, metric, filters)
    if metric == "fuel_specific":
        allowed &= values < FUEL_MAX
    return np.where(allowed, values, np.nan)


def update_filter(filters, points, period, metric, bounds):
    """Evaluate inclusive bounds on the selected mode's original observations."""
    if metric not in FILTER_METRICS:
        raise ValueError("Выберите показатель деградации.")
    previous = next((band for band in filters if (band.period, band.metric) == (period, metric)), None)
    remaining = tuple(band for band in filters if band is not previous)
    if bounds is None:
        return remaining
    try:
        if any(isinstance(value, bool) for value in bounds):
            raise ValueError
        lower, upper = (float(value) for value in bounds)
    except (TypeError, ValueError) as error:
        raise ValueError("Введите числовые границы фильтра.") from error
    if not math.isfinite(lower) or not math.isfinite(upper) or lower > upper:
        raise ValueError("Проверьте числовые границы фильтра. Нижняя граница должна быть не выше верхней.")
    chosen = points.loc[points["period"].eq(period)]
    visible = np.isfinite(quality_values(chosen, period, metric))
    dates = normalize_half_hour_dates(pd.to_datetime(chosen["date"]))
    outside = visible & ~chosen[metric].between(lower, upper).to_numpy()
    # Editing a filter in another VNA mode leaves previously reviewed dates in effect.
    kept = previous.dates.difference(dates[visible]) if previous else frozenset()
    band = DegradationFilter(period, metric, lower, upper, kept.union(dates[outside]))
    if band == previous:
        return filters
    return (*remaining, band)
