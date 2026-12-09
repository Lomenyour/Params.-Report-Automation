"""Guide vane units for selection, distributions and reporting."""
from decimal import Decimal, ROUND_FLOOR

import numpy as np
import pandas as pd

VNA_PERCENT_MAX = 105


def vna_unit(frame):
    return getattr(frame, "attrs", {}).get("vna_unit", "%")


def valid_vna(values, unit, *, percent_max=VNA_PERCENT_MAX, include_upper=True):
    valid = np.isfinite(values)
    if unit == "%":
        upper = values <= percent_max if include_upper else values < percent_max
        valid &= (values >= 0) & upper
    return valid


def vna_bin_counts(values, unit):
    """Count one-unit intervals, including the percent cap in the final bin."""
    if unit == "%":
        counts, edges = np.histogram(values, bins=np.arange(VNA_PERCENT_MAX + 1, dtype=float))
        return edges[:-1], counts
    return np.unique(np.floor(values), return_counts=True)


def dominant_vna_interval(data):
    unit = vna_unit(data)
    values = pd.to_numeric(data["vna"], errors="coerce")
    values = values[valid_vna(values, unit)]
    if values.empty:
        return None
    starts = np.floor(values)
    if unit == "%":
        starts = starts.clip(upper=VNA_PERCENT_MAX - 1)
    counts = starts.value_counts()
    start = float(counts.index[0])
    return start, start + 1, int(counts.iloc[0])


def vna_interval_mask(values, lower, upper, unit):
    include_upper = unit == "%" and upper == VNA_PERCENT_MAX
    return (values >= lower) & ((values <= upper) if include_upper else (values < upper))


def vna_tenth_cells(values, unit):
    if unit == "%":
        return np.searchsorted(np.arange(1001, dtype=float) / 10., values, side="right") - 1
    # Decimal edges agree with the half-open window used to plot the pair.
    return np.array([int(Decimal(str(value)).scaleb(1).to_integral_value(rounding=ROUND_FLOOR))
                     for value in values], dtype=object)


def vna_window_starts(occupied, width, unit):
    """Enumerate windows with measurements, even if their angles are far apart."""
    first, last = min(occupied), max(occupied)
    if unit == "%":
        last = min(last, 1000 - width)
    return sorted({left for cell in occupied for left in
                   range(max(first, cell - width + 1), min(last, cell) + 1)})


def vna_interval_text(lower, upper, unit):
    interval = f"{lower:.1f}-{upper:.1f}"
    return f"{interval} °" if unit == "°" else interval


def vna_chart_bounds(values, unit):
    values = values[valid_vna(values, unit)]
    if unit == "%":
        return (min(65, 5 * np.floor(values.min() / 5)) if len(values) else 65), VNA_PERCENT_MAX
    if not len(values):
        return 0, 5
    low = 5 * np.floor(values.min() / 5)
    high = 5 * np.ceil(values.max() / 5)
    return float(low), float(max(low + 5, high))
