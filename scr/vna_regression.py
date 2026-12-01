"""Per-period guide-vane settings for degradation and economic regressions."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import math

import pandas as pd

from periods import LOW_POWER


MODE_LABELS = {"auto": "Как сейчас", "max": "От максимума", "range": "Вручную", "above": "Вручную"}
REGRESSION_SECTION = "Отбор ВНА для регрессий"


def _limit(value):
    try:
        result = float(str(value).strip().replace(",", "."))
    except (ValueError, TypeError) as error:
        raise ValueError("Укажите числовую границу ВНА в процентах.") from error
    if not math.isfinite(result) or not 0 <= result <= 100:
        raise ValueError("Граница ВНА должна быть в диапазоне от 0 до 100 %.")
    return result


@dataclass(frozen=True)
class VNARegressionChoice:
    mode: str = "auto"
    lower: float | None = None
    upper: float | None = None

    def __post_init__(self):
        if self.mode not in MODE_LABELS:
            raise ValueError("Неизвестный режим отбора ВНА.")
        if self.mode in ("range", "above"):
            lower = _limit(self.lower)
            upper = 100. if self.mode == "above" else _limit(self.upper)
            if lower >= upper:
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

    def select(self, values):
        return ((values > self.lower) if self.strict_lower else (values >= self.lower)) & (values <= self.upper)

    @property
    def label(self):
        lower, upper = (f"{value:.12g}".replace(".", ",") for value in (self.lower, self.upper))
        return f"ВНА > {lower} %" if self.strict_lower else f"{lower} % ≤ ВНА ≤ {upper} %"


def resolve_vna_regression_windows(data, periods, choices):
    """Resolve one explicit interval from the accepted working rows for each override."""
    allowed = set(periods["period"]) if not periods.empty else set()
    if any(type(number) is not int or number not in allowed for number in choices):
        raise ValueError("Период в настройках ВНА отсутствует в текущем расчёте.")
    maxima = {}
    if any(choice.mode == "max" for choice in choices.values()):
        vna = pd.to_numeric(data["vna"], errors="coerce")
        power = pd.to_numeric(data["power_n"], errors="coerce")
        working = (power > LOW_POWER) & (power < float("inf")) & vna.between(0, 100)
        maxima = vna.loc[working].groupby(data.loc[working, "period"]).max().to_dict()
    windows = {}
    for number, choice in choices.items():
        if choice.mode == "max":
            maximum = maxima.get(number)
            # Subtraction in float can put the lower bound above its measured value.
            lower = max(Decimal(0), Decimal(str(maximum)) - 1) if maximum is not None else None
            windows[number] = (VNARegressionWindow(float(lower), float(maximum))
                               if lower is not None else None)
        elif choice.mode in ("range", "above"):
            windows[number] = VNARegressionWindow(choice.lower, choice.upper, choice.mode == "above")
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
    return pd.DataFrame(rows)
