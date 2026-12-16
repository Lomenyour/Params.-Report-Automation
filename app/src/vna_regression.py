"""Per-period guide-vane settings for degradation and economic regressions."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import math

import pandas as pd

from periods import LOW_POWER
from vna_units import VNA_PERCENT_MAX, valid_vna, vna_unit


MODE_LABELS = {"auto": "Как сейчас", "max": "От максимума", "range": "Вручную", "above": "Вручную"}
REGRESSION_SECTION = "Отбор ВНА для регрессий"


def _limit(value, unit):
    try:
        result = float(str(value).strip().replace(",", "."))
    except (ValueError, TypeError) as error:
        raise ValueError(f"Укажите числовую границу ВНА ({unit}).") from error
    if not math.isfinite(result):
        raise ValueError(f"Граница ВНА должна быть конечным числом ({unit}).")
    if unit == "%" and not 0 <= result <= VNA_PERCENT_MAX:
        raise ValueError(f"Граница ВНА должна быть в диапазоне от 0 до {VNA_PERCENT_MAX} %.")
    return result


@dataclass(frozen=True)
class VNARegressionChoice:
    mode: str = "auto"
    lower: float | None = None
    upper: float | None = None
    unit: str = "%"

    def __post_init__(self):
        if self.mode not in MODE_LABELS:
            raise ValueError("Неизвестный режим отбора ВНА.")
        if self.mode in ("range", "above"):
            lower = _limit(self.lower, self.unit)
            upper = _limit(self.upper, self.unit) if self.mode == "range" else (
                float(VNA_PERCENT_MAX) if self.unit == "%" else None
            )
            if upper is not None and lower >= upper:
                raise ValueError("Нижняя граница ВНА должна быть меньше верхней.")
            object.__setattr__(self, "lower", lower)
            object.__setattr__(self, "upper", upper)
        else:
            object.__setattr__(self, "lower", None)
            object.__setattr__(self, "upper", None)


@dataclass(frozen=True)
class VNARegressionWindow:
    lower: float
    upper: float
    strict_lower: bool = False
    unit: str = "%"

    def select(self, values):
        return ((values > self.lower) if self.strict_lower else (values >= self.lower)) & (values <= self.upper)

    @property
    def label(self):
        lower, upper = (f"{value:.12g}".replace(".", ",") for value in (self.lower, self.upper))
        return f"ВНА > {lower} {self.unit}" if self.strict_lower else f"{lower} {self.unit} ≤ ВНА ≤ {upper} {self.unit}"


def resolve_vna_regression_windows(data, periods, choices):
    """Resolve one explicit interval from the accepted working rows for each override."""
    allowed = set(periods["period"]) if not periods.empty else set()
    if any(type(number) is not int or number not in allowed for number in choices):
        raise ValueError("Период в настройках ВНА отсутствует в текущем расчёте.")
    unit = vna_unit(data)
    maxima = {}
    angle_maxima = {}
    if any(choice.mode == "max" for choice in choices.values()):
        vna = pd.to_numeric(data["vna"], errors="coerce")
        power = pd.to_numeric(data["power_n"], errors="coerce")
        working = (power > LOW_POWER) & (power < float("inf")) & valid_vna(vna, unit)
        maxima = vna.loc[working].groupby(data.loc[working, "period"]).max().to_dict()
    if unit == "°" and any(choice.mode == "above" for choice in choices.values()):
        vna = pd.to_numeric(data["vna"], errors="coerce")
        valid = valid_vna(vna, unit)
        angle_maxima = vna.loc[valid].groupby(data.loc[valid, "period"]).max().to_dict()
    windows = {}
    for number, choice in choices.items():
        if choice.mode == "max":
            maximum = maxima.get(number)
            # Subtraction in float can put the lower bound above its measured value.
            if maximum is None:
                windows[number] = None
                continue
            lower = Decimal(str(maximum)) - 1
            if unit == "%":
                lower = max(Decimal(0), lower)
            windows[number] = VNARegressionWindow(float(lower), float(maximum), unit=unit)
        elif choice.mode == "above":
            upper = float(VNA_PERCENT_MAX) if unit == "%" else max(choice.lower, angle_maxima.get(number, choice.lower))
            windows[number] = VNARegressionWindow(choice.lower, upper, strict_lower=True, unit=unit)
        elif choice.mode == "range":
            windows[number] = VNARegressionWindow(choice.lower, choice.upper, unit=unit)
    return windows


def vna_regression_summary(periods, delta, economics, choices=None):
    choices = choices or {}
    degradation = (delta.set_index("Период").to_dict("index")
                   if delta is not None and not delta.empty else {})
    fits = delta.attrs.get("regression_counts", {}) if delta is not None else {}
    economic = {row["Период"]: row for row in economics["periods"]}
    rows = []
    for number in (periods["period"] if not periods.empty else ()):
        mode = choices[number].mode if number in choices else "auto"
        counts = fits.get(number, {})
        economy = economic.get(number, {})
        rows.append({
            "Период": int(number),
            "Режим": MODE_LABELS[mode],
            "ВНА для деградации": degradation.get(number, {}).get("VNA-фильтр", "нет данных"),
            "Точек Nприв": int(counts.get("N", 0)),
            "Точек bприв": int(counts.get("b", 0)),
            "Точек КПД ГТУ": int(counts.get("eta", 0)),
            "ВНА для экономики": economy.get("VNA-интервал регрессии", "нет данных"),
            "Точек Nприв (экономика)": int(economy.get("точек регрессии N", 0)),
            "Точек bприв (экономика)": int(economy.get("точек регрессии b", 0)),
        })
        if "VNA-интервал регрессии газа" in economy:
            rows[-1]["ВНА для перерасхода"] = economy["VNA-интервал регрессии газа"]
    return pd.DataFrame(rows)
