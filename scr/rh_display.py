"""Points, scales and visual selection shared by the RH tab and Excel."""
from dataclasses import dataclass, field, replace
import math
from numbers import Real

import numpy as np
import pandas as pd
from fuel_selection import hourly_rows


RH_PREFIXES = ("start", "end")


@dataclass(frozen=True)
class RHDisplay:
    ranks: dict[int, int] = field(default_factory=dict)
    bands: dict[tuple[int, int, str], tuple[float, float]] = field(default_factory=dict)
    exclusions: dict[tuple[int, int, str], frozenset[int]] = field(default_factory=dict)

    def updated(self, period, rank, prefix, bounds):
        if prefix is None:
            return replace(self, ranks={**self.ranks, period: rank})
        if prefix not in RH_PREFIXES:
            raise ValueError("Выберите линию РХ.")
        bands = dict(self.bands)
        key = (period, rank, prefix)
        if bounds is None:
            bands.pop(key, None)
        else:
            if (not isinstance(bounds, (list, tuple)) or len(bounds) != 2 or
                    any(isinstance(v, bool) or not isinstance(v, Real) or not math.isfinite(v) for v in bounds)
                    or not bounds[0] <= 0 <= bounds[1]):
                raise ValueError("Границы полосы должны быть конечными и включать линию РХ.")
            bands[key] = tuple(map(float, bounds))
        return replace(self, bands=bands)

    def payload(self):
        return {"ranks": self.ranks, "bands": {
            f"{period}:{rank}:{prefix}": bounds
            for (period, rank, prefix), bounds in self.bands.items()
        }}


@dataclass
class RHPlot:
    result: dict
    start: pd.DataFrame
    end: pd.DataFrame
    segment: tuple[float, float]
    x_axis: tuple[float, float, float]
    y_axis: tuple[float, float, float]

    @property
    def number(self):
        return int(self.result.get("variant_number", self.result["rank"]))

    def visible(self, prefix, display):
        part = getattr(self, prefix)
        bounds = display.bands.get((self.result["period"], self.result["rank"], prefix))
        mask = part["in_fit"]
        if bounds is not None:
            mask = mask & part["residual"].between(*bounds)
        return part.loc[mask]


def rh_equation(name, slope, intercept):
    k = f"{slope:.10f}".replace(".", ",")
    b = f"{abs(intercept):.10f}".replace(".", ",")
    return f"{name} = {k} · Nприв {'+' if intercept >= 0 else '−'} {b}"


def window_points(values, result, prefix):
    dates = pd.to_datetime(values['date'], errors='coerce')
    selected = (values['period'] == result['period'])
    selected &= dates.between(result[f'{prefix}_window_begin'], result[f'{prefix}_window_end'])
    if result.get('hourly'):
        selected &= hourly_rows(dates)
    return values.loc[selected].sort_values('date', kind='stable').copy()


def power_bounds(values, result):
    """The segment actually drawn by both regressions, without extrapolation."""
    if values is None or values.empty:
        return None
    parts = [window_points(values, result, prefix) for prefix in RH_PREFIXES]
    if any(part.empty for part in parts):
        return None
    power = pd.to_numeric(pd.concat([part['power'] for part in parts]), errors='coerce')
    if not np.isfinite(power).all():
        return None
    return float(power.min()), float(power.max())


def _axis_bounds(values):
    low, high = float(np.min(values)), float(np.max(values))
    span = max(high - low, max(abs(low), abs(high)) * .01, .1)
    magnitude = 10 ** math.floor(math.log10(span / 6))
    step = next(unit * magnitude for unit in (1, 2, 5, 10) if unit * magnitude >= span / 6)
    return math.floor((low - .1 * span) / step) * step, math.ceil((high + .1 * span) / step) * step, step


def prepare_rh_plot(values, result, display=None):
    from RH_raschet import calculate_window

    exclusions = display.exclusions if display is not None else {}
    parts = []
    fitted = dict(result)
    for prefix in RH_PREFIXES:
        part = window_points(values, result, prefix).reset_index(drop=True)
        if part.empty:
            return None
        for key in ("power", "fuel"):
            part[key] = pd.to_numeric(part[key], errors="coerce")
            if not np.isfinite(part[key]).all():
                raise ValueError(f"Период {result['period']}: недопустимые данные РХ в {prefix}.")
        excluded = exclusions.get((result["period"], result["rank"], prefix), ())
        part["in_fit"] = ~part.index.isin(excluded)
        if excluded:
            used = part.loc[part["in_fit"]]
            fit = calculate_window(used, len(used)) if len(used) >= 2 else None
            if fit is None or not np.isfinite(fit[:2]).all():
                raise ValueError("Для пересчёта прямой нужно оставить хотя бы две точки с разной мощностью.")
            fitted[f"k_{prefix}"], fitted[f"b_{prefix}"], fitted[f"R2_{prefix}"] = map(float, fit)
        part["residual"] = part["fuel"] - (fitted[f"k_{prefix}"] * part["power"] + fitted[f"b_{prefix}"])
        parts.append(part)
    used = pd.concat([part.loc[part["in_fit"]] for part in parts], ignore_index=True)
    power = used["power"]
    segment = float(power.min()), float(power.max())
    slopes = np.array([fitted[f"k_{prefix}"] for prefix in RH_PREFIXES])
    intercepts = np.array([fitted[f"b_{prefix}"] for prefix in RH_PREFIXES])
    ends = slopes[:, None] * np.array(segment) + intercepts[:, None]
    fuel = np.r_[used["fuel"], ends.ravel()]
    return RHPlot(fitted if any(not part["in_fit"].all() for part in parts) else result,
                  *parts, segment, _axis_bounds(segment), _axis_bounds(fuel))


def refit_rh_line(values, result, display, prefix, action):
    if prefix not in RH_PREFIXES or action not in ("apply", "restore"):
        raise ValueError("Выберите линию и действие для пересчёта РХ.")
    key = result["period"], result["rank"], prefix
    exclusions = dict(display.exclusions)
    if action == "restore":
        exclusions.pop(key, None)
    else:
        if key not in display.bands:
            return display
        plot = prepare_rh_plot(values, result, display)
        if plot is None:
            raise ValueError("Для выбранного варианта РХ нет исходных точек.")
        source = getattr(plot, prefix)
        visible = plot.visible(prefix, display)
        excluded = frozenset(source.index.difference(visible.index))
        if excluded == exclusions.get(key, frozenset()):
            return display
        exclusions[key] = excluded
    updated = replace(display.updated(*key, bounds=None), exclusions=exclusions)
    prepare_rh_plot(values, result, updated)
    return updated


def rh_preview(values, results, display):
    from RH_raschet import select_rh_variants

    groups = {}
    if values is None or values.empty or not results:
        return []
    renderable = []
    for result in results:
        plot = prepare_rh_plot(values, result, display)
        if plot is None:
            continue
        renderable.append(result)
        period, rank = int(result["period"]), int(result["rank"])
        arrows = parallel_state_arrows(plot.result, plot.x_axis[:2], plot.y_axis[:2],
                                       {"end": (.25, .82), "start": (.72, .24)}, plot.segment)
        series = {}
        for prefix, name in zip(RH_PREFIXES, ("Bчист", "Bзагр")):
            slope, intercept = (float(plot.result[f"k_{prefix}"]), float(plot.result[f"b_{prefix}"]))
            begin, end = (result[f"{prefix}_window_{side}"] for side in ("begin", "end"))
            part = getattr(plot, prefix)
            series[prefix] = {
                "slope": slope, "intercept": intercept, "date": f"{begin:%d.%m.%Y}",
                "window": f"{begin:%d.%m.%Y %H:%M} – {end:%d.%m.%Y %H:%M}",
                "equation": rh_equation(name, slope, intercept),
                "excluded": int((~part["in_fit"]).sum()),
                "points": [[float(x), float(y), float(residual), f"{pd.Timestamp(date):%d.%m.%Y %H:%M}"]
                           for x, y, residual, date in part.loc[part["in_fit"], ["power", "fuel", "residual", "date"]]
                           .itertuples(index=False, name=None)],
            }
        start, end = (result[f"{prefix}_window_begin"] for prefix in RH_PREFIXES)
        groups.setdefault(period, []).append({
            "rank": rank, "number": plot.number,
            "label": f"Вариант №{plot.number} · {start:%d.%m.%Y %H:%M} → {end:%d.%m.%Y %H:%M}",
            "x_axis": plot.x_axis, "y_axis": plot.y_axis, "segment": plot.segment,
            "series": series, "arrows": arrows,
            "dirty_below": (any(line["excluded"] for line in series.values()) and
                            not bool(dirty_above_clean(plot.result, plot.segment))),
        })
    selected = select_rh_variants(renderable, values, ranks=display.ranks)
    return [{"period": int(row["period"]), "selected_rank": int(row["rank"]),
             "variants": groups[row["period"]]}
            for row in selected]


def dirty_above_clean(result, bounds):
    """END is never below START on the drawn segment, for a row or whole table."""
    if bounds is None:
        return False
    try:
        ks, ke, bs, be, low, high = np.broadcast_arrays(
            *(np.asarray(result[key], dtype=float)
              for key in ('k_start', 'k_end', 'b_start', 'b_end')),
            *(np.asarray(value, dtype=float) for value in bounds))
    except (KeyError, TypeError, ValueError):
        return False
    valid = np.logical_and.reduce([np.isfinite(value) for value in (ks, ke, bs, be, low, high)])
    with np.errstate(over='ignore', invalid='ignore'):
        left = (ke - ks) * low + (be - bs)
        right = (ke - ks) * high + (be - bs)
    return (valid & (low <= high) & np.isfinite(left) & np.isfinite(right)
            & (left >= 0) & (right >= 0))


def parallel_state_arrows(result, xlim, ylim, starts, line_bounds):
    """Intersect two parallel rays from frame edges with their own regression lines.

    starts are axes fractions (x, y), with y growing upwards. No measured
    points or regression coefficients are changed by this construction.
    """
    xlow, xhigh = xlim
    ylow, yhigh = ylim
    dx, dy = xhigh - xlow, yhigh - ylow
    upper, lower = starts['end'], starts['start']
    slope = -max(1., 1.6 * abs(lower[1] - upper[1]) / max(abs(lower[0] - upper[0]), .1))
    allowed_low = max(0., (line_bounds[0] - xlow) / dx)
    allowed_high = min(1., (line_bounds[1] - xlow) / dx)
    last_complete = {}
    for factor in (1., 1.5, 2., 3., 5., 10., 20.):
        direction = slope * factor
        arrows = {}
        within = True
        for prefix in ('end', 'start'):
            x0, y0 = starts[prefix]
            k, b = result[f'k_{prefix}'], result[f'b_{prefix}']
            a, c = k * dx / dy, (k * xlow + b - ylow) / dy
            if abs(a - direction) < 1e-12:
                within = False
                break
            target_x = (y0 - direction * x0 - c) / (a - direction)
            target_y = a * target_x + c
            within &= allowed_low <= target_x <= allowed_high and 0 <= target_y <= 1
            point_x = xlow + dx * target_x
            arrows[prefix] = ((xlow + dx * x0, ylow + dy * y0), (point_x, k * point_x + b))
        if within:
            return arrows
        if len(arrows) == 2:
            last_complete = arrows
    # Manual axis overrides may hide a curve completely. Preserve the common
    # direction and exact line intersections rather than changing its values.
    return last_complete
