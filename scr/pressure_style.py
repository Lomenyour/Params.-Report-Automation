"""Palette and axis divisions shared by both pressure charts."""
import math

import numpy as np
import pandas as pd


CHANNEL_COLORS = {"vlo": "1F4E79", "fgo": "00B050", "fso": "0070C0",
                  "fto": "7030A0", "fgo_fto": "00B050"}
POWER_COLOR = "C00000"
MAJOR_GRID = "000000"
MINOR_GRID = "BFBFBF"


def date_grid(dates):
    first, last = pd.to_datetime(dates).min(), pd.to_datetime(dates).max()
    padding = pd.Timedelta(days=max(1, math.ceil((last - first) / pd.Timedelta(days=10))))
    lower, upper = first.normalize() - padding, last.normalize() + padding
    span = (upper - lower).days
    step = min((1, 2, 5, 10, 20, 25, 50, 100, 150, 200, 365),
               key=lambda days: abs(span / days - 8))
    return lower, upper, step


def _nonnegative(values):
    values = np.asarray(pd.to_numeric(values, errors="coerce"), dtype=float)
    return values[np.isfinite(values) & (values >= 0)]


def pressure_grid(values):
    valid = _nonnegative(values)
    high = max(600., valid.max(initial=0.) * 1.18)
    raw_step = high / 8
    base = 10 ** math.floor(math.log10(raw_step))
    step = next(unit * base for unit in (1, 2, 5, 10) if unit * base >= raw_step)
    return 0., math.ceil(high / step) * step, step


def power_grid(values):
    valid = _nonnegative(values)
    low = 50 if valid.min(initial=50.) >= 50 else 0
    high = max(100., valid.max(initial=0.) * 1.18)
    step = 5 if high <= 100 else max(20, math.ceil((high - low) / 160) * 20)
    return low, math.ceil(high / step) * step, step
