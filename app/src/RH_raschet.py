#!/usr/bin/env python
# coding: utf-8

# In[4]:


import sys
from pathlib import Path
from decimal import Decimal, ROUND_FLOOR

import pandas as pd
import numpy as np
import matplotlib.pyplot as plt
from matplotlib.dates import DateFormatter, date2num
from matplotlib.ticker import MultipleLocator

# Разбивка на периоды — общая логика, живёт в scr/periods.py,
# потому что нужна и RH_raschet, и VNA_full.
import periods as periods_mod
from pressure_probe import attach_pressure_probe
from chart_text import apply_figure_font
from degradation_filters import quality_values
from fuel_selection import FuelFilter, hourly_rows
from rh_display import rh_equation
from pressure_style import CHANNEL_COLORS, POWER_COLOR, MAJOR_GRID, MINOR_GRID, date_grid, pressure_grid, power_grid
from periods import (
    LOW_POWER,
    build_periods,
    describe_periods,
    parse_periods_arg,
    print_period_overrides_template,
    make_periods_display_table,
)
from data_loader import (
    RECORD_HOURS, load_source_data, prepare_rh_data,
    PRESSURE_KEYS, available_pressure_channels,
)
from vna_units import dominant_vna_interval as _dominant_vna_interval
from vna_units import valid_vna, vna_interval_mask, vna_unit


# Windows-консоль по умолчанию работает в cp1251 и падает
# на символах вроде '→'. Заменяем невыводимые символы,
# чтобы вывод не ронял скрипт.
try:
    sys.stdout.reconfigure(errors="replace")
    sys.stderr.reconfigure(errors="replace")
except AttributeError:
    pass


# ============================================================
# НАСТРОЙКИ
# ============================================================

# ============================================================
# КНИГА С ДАННЫМИ ПРИХОДИТ АРГУМЕНТОМ
#
# Книгу задаёт ЕДИНСТВЕННОЕ место — центральный scr/raschet.py:
#     python scr/RH_raschet.py --file "data\книга.xlsx" --sheet "Данные"
#
# Своего файла по умолчанию здесь НЕТ намеренно: иначе RH_raschet
# и VNA_full могли бы молча посчитать разные книги за один прогон.
# ============================================================

INPUT_FILE = None

# Правило 0.2: читаем только первый лист — "Данные"
SHEET_NAME = "Данные"


def apply_cli_overrides():
    global INPUT_FILE, SHEET_NAME

    arguments = sys.argv[1:]

    for index, argument in enumerate(arguments):
        if index + 1 >= len(arguments):
            continue
        if argument == "--file":
            INPUT_FILE = Path(arguments[index + 1])
        elif argument == "--sheet":
            SHEET_NAME = arguments[index + 1]
        elif argument == "--periods":
            periods_mod.PERIOD_OVERRIDES = parse_periods_arg(arguments[index + 1])

    if INPUT_FILE is None:
        raise SystemExit(
            "Не задана книга с данными.\n"
            "Запускай расчёт через центральный скрипт:\n"
            "    py scr/raschet.py\n"
            "либо передай путь явно:\n"
            "    py scr/RH_raschet.py --file \"data\\книга.xlsx\""
        )


# Окна анализа
WINDOW_SIZE = 48           # одно окно = 48 записей = 1 сутки
DAYS_ZONE = 10             # желаемый размер зоны по умолчанию
ZONE_SIZE = 48 * DAYS_ZONE # 480 записей

# Допуски
K_TOLERANCE = 0.05
K_TOLERANCE_STEPS = (K_TOLERANCE, 0.06, 0.07)
B_TOLERANCE = 0.05

# Сколько ближайших/первых вариантов оставлять для диагностики поиска.
# Пара для графика выбирается из полного списка допустимых, до этого лимита.
TOP_N_EXPORT = 5


# ============================================================
# ПОИСК КОЛОНОК ПО ЗАГОЛОВКАМ
# ============================================================

def normalize_header(value):
    if pd.isna(value):
        return ""

    value = str(value).strip()
    value = value.split(",", 1)[0]
    return value.strip()


COLUMN_ALIASES = {
    "date": ["Дата", "дата"],
    "power": ["Nприв"],
    "fuel": ["Bприв", "Bприв, нм3/ч", "Расход газа"],
}

# Необязательные колонки — нужны только для графика перепадов давления.
# Если колонки в книге нет, она просто не рисуется.
#
# У станций набор разный:
#   НКТЭЦ — отдельные «ВЛО, Па», «ФГО, Па», «ФТО,Па»;
#   СызТЭЦ — «ВЛО, Па» и совмещённая «ФГО+ФТО, Па».
OPTIONAL_ALIASES = {
    "vlo": ["ВЛО"],
    "fgo": ["ФГО"],
    "fso": ["ФСО"],
    "fto": ["ФТО"],
    "fgo_fto": ["ФГО+ФТО"],
    "vna": ["ВНА"],
    "power_n": ["N"],
}

OPTIONAL_TITLES = {
    "vlo": "ВЛО",
    "fgo": "ФГО",
    "fso": "ФСО",
    "fto": "ФТО",
    "fgo_fto": "ФГО+ФТО",
    "vna": "ВНА",
    "power_n": "N",
}

# На графике перепадов рисуем ТОЛЬКО перепады — не ВНА и не мощность.
PRESSURE_SERIES = list(PRESSURE_KEYS)


def find_column(columns, aliases, parameter_name):
    normalized_columns = {}

    for col in columns:
        normalized = normalize_header(col)
        if normalized:
            normalized_columns[col] = normalized

    for original_col, normalized_col in normalized_columns.items():
        if normalized_col in aliases:
            return original_col

    raise ValueError(
        f"\nНе удалось найти колонку '{parameter_name}'.\n"
        f"Искомые варианты: {aliases}\n"
        f"Найденные заголовки:\n"
        f"{list(columns)}"
    )


def find_optional_column(columns, aliases):
    """Как find_column, но возвращает None, если колонки в книге нет."""
    try:
        return find_column(columns, aliases, aliases[0])
    except ValueError:
        return None


def load_data(file_path=None, sheet_name=None, source=None):
    """Возвращает подготовленные данные RH.

    Если source передан центральным запуском, Excel повторно не читается.
    """
    if source is not None:
        return prepare_rh_data(source)

    path = file_path if file_path is not None else INPUT_FILE
    sheet = sheet_name if sheet_name is not None else SHEET_NAME
    if path is None:
        raise ValueError("Для RH не задан файл данных.")
    return prepare_rh_data(load_source_data(path, sheet))


# ============================================================
# ОТНОСИТЕЛЬНАЯ РАЗНИЦА
# ============================================================

def relative_diff(a, b):
    denominator = abs(a)

    if denominator < 1e-12:
        if abs(b) < 1e-12:
            return 0.0
        return np.inf

    return abs(a - b) / denominator * 100


# ============================================================
# АДАПТИВНЫЙ РАЗМЕР ЗОНЫ
# ============================================================

def compute_zone_size(n_records, window_size=WINDOW_SIZE):
    return max(min(ZONE_SIZE * window_size // WINDOW_SIZE, n_records // 2), window_size)


# ============================================================
# РЕГРЕССИЯ ДЛЯ ОКНА
# ============================================================

def calculate_window(window, window_size=WINDOW_SIZE):
    power = pd.to_numeric(window["power"], errors="coerce").to_numpy(dtype=float)
    fuel = pd.to_numeric(window["fuel"], errors="coerce").to_numpy(dtype=float)

    if len(power) != window_size:
        return None

    if not (np.isfinite(power).all() and np.isfinite(fuel).all()):
        return None

    if np.std(power) < 1e-12:
        return None

    k, b = np.polyfit(power, fuel, 1)

    if np.std(fuel) < 1e-12:
        r2 = 0.0
    else:
        r = np.corrcoef(power, fuel)[0, 1]
        r2 = r ** 2

    return k, b, r2


# ============================================================
# СОЗДАНИЕ СКОЛЬЗЯЩИХ ОКОН
# ============================================================

def make_windows(period_df, zone_type, period_number, zone_size, *, hourly=False):
    windows = []
    window_size = WINDOW_SIZE // 2 if hourly else WINDOW_SIZE

    if zone_type == "START":
        zone = period_df.iloc[:zone_size].copy()
    else:
        zone = period_df.iloc[-zone_size:].copy()

    for i in range(len(zone) - window_size + 1):
        window = zone.iloc[i:i + window_size]
        if hourly and not window["date"].diff().iloc[1:].eq(pd.Timedelta(hours=1)).all():
            continue
        metrics = calculate_window(window, window_size)

        if metrics is None:
            continue

        k, b, r2 = metrics
        power = pd.to_numeric(window["power"], errors="coerce")

        windows.append({
            "period": period_number,
            "type": zone_type,
            "window_id": f"{zone_type}_{i + 1:03d}",
            "window_start": window["date"].iloc[0],
            "window_end": window["date"].iloc[-1],
            "k": k,
            "b": b,
            "R2": r2,
            "power_min": float(power.min()),
            "power_max": float(power.max()),
        })

    return pd.DataFrame(windows)


def _usable_rh_span(period_df, window_size, *, hourly):
    """Ищет границы двух крайних полных непересекающихся окон."""
    values = period_df[["power", "fuel"]].apply(pd.to_numeric, errors="coerce")
    usable = np.isfinite(values.to_numpy(dtype=float, na_value=np.nan)).all(axis=1)
    complete = np.lib.stride_tricks.sliding_window_view(usable, window_size).all(axis=1)
    if hourly:
        consecutive = period_df["date"].diff().iloc[1:].eq(pd.Timedelta(hours=1)).to_numpy()
        complete &= np.lib.stride_tricks.sliding_window_view(consecutive, window_size - 1).all(axis=1)
    starts = np.flatnonzero(complete)

    def fitted_starts(indices):
        for start in indices:
            if calculate_window(period_df.iloc[start:start + window_size], window_size) is not None:
                yield start

    first = next(fitted_starts(starts), None)
    if first is not None:
        last = next(fitted_starts(starts[starts >= first + window_size][::-1]), None)
        if last is not None:
            return period_df.iloc[first:last + window_size]
    return None


# ============================================================
# ПОИСК ПАР
# ============================================================

def build_rh_pairs(start_windows, end_windows):
    pairs = []

    for _, start in start_windows.iterrows():
        for _, end in end_windows.iterrows():
            k1 = float(start["k"])
            k2 = float(end["k"])
            b1 = float(start["b"])
            b2 = float(end["b"])

            delta_k = abs(k1 - k2)
            delta_k_pct = relative_diff(k1, k2)
            delta_b = abs(b1 - b2)
            delta_b_pct = relative_diff(b1, b2)

            pairs.append({
                "period": start["period"],
                "start_id": start["window_id"],
                "end_id": end["window_id"],
                "start_begin": start["window_start"],
                "start_end": start["window_end"],
                "end_begin": end["window_start"],
                "end_end": end["window_end"],
                "k_start": k1,
                "k_end": k2,
                "delta_k": delta_k,
                "delta_k_pct": delta_k_pct,
                "b_start": b1,
                "b_end": b2,
                "delta_b": delta_b,
                "delta_b_pct": delta_b_pct,
                "R2_start": start["R2"],
                "R2_end": end["R2"],
                "power_min": min(start["power_min"], end["power_min"]),
                "power_max": max(start["power_max"], end["power_max"]),
            })

    return pd.DataFrame(pairs)


def rank_rh_pairs(pairs_df, k_tolerance=K_TOLERANCE):
    """Apply one k threshold, the unchanged b threshold and the original order."""
    if pairs_df.empty:
        return pd.DataFrame(), pd.DataFrame()

    pairs_k = pairs_df[
        np.isfinite(pairs_df["delta_k_pct"]) &
        (pairs_df["delta_k_pct"] <= k_tolerance * 100)
    ].copy()

    pairs_b = pairs_k[
        np.isfinite(pairs_k["delta_b_pct"]) &
        (pairs_k["delta_b_pct"] <= B_TOLERANCE * 100)
    ].copy()

    if not pairs_b.empty:
        pairs_b = pairs_b.sort_values(
            ["delta_k_pct", "delta_b_pct", "start_id", "end_id"],
            ascending=[True, True, True, True],
            kind="mergesort"
        ).reset_index(drop=True)

        top = pairs_b.head(TOP_N_EXPORT).copy()
        top["status"] = (f"Прошла фильтры Δk ≤ {k_tolerance*100:g}% "
                         f"и Δb ≤ {B_TOLERANCE*100:g}%")
        return top, pairs_b

    nearest = pairs_df.sort_values(
        ["delta_k_pct", "delta_b_pct"],
        na_position="last",
        kind="mergesort"
    ).head(TOP_N_EXPORT).copy()

    nearest["status"] = (f"Нет пары с Δk ≤ {k_tolerance*100:g}% "
                         f"и Δb ≤ {B_TOLERANCE*100:g}%; показаны ближайшие")
    return nearest, pairs_b


def find_pairs(start_windows, end_windows, k_tolerance=K_TOLERANCE):
    return rank_rh_pairs(build_rh_pairs(start_windows, end_windows), k_tolerance)


def select_rh_pair(top_candidates, admissible, *, limit=1):
    """Choose before truncation; retain the rank in the original sorted pool."""
    from rh_display import dirty_above_clean

    candidates = admissible if not admissible.empty else top_candidates
    if candidates.empty:
        return candidates.copy()
    positions = np.array([], dtype=int)
    if not admissible.empty:
        positions = np.flatnonzero(dirty_above_clean(
            admissible, (admissible["power_min"], admissible["power_max"])))
    selection = positions[:limit] if len(positions) else np.array([0])
    selected = candidates.iloc[selection].copy()
    selected["rank"] = selection + 1
    selected["candidate_count"] = len(admissible)
    selected["preferred"] = bool(len(positions))
    selected["status"] = top_candidates["status"].iloc[0]
    return selected


def select_rh_pair_steps(pairs_df, *, limit=1):
    """Try k=5/6/7%, stop at the first successful level, keep the old fallback."""
    attempts = []
    fallback = None
    for k_tolerance in K_TOLERANCE_STEPS:
        k_percent = int(round(k_tolerance * 100))
        top, admissible = rank_rh_pairs(pairs_df, k_tolerance)
        chosen = select_rh_pair(top, admissible, limit=limit)
        chosen["k_tolerance_percent"] = k_percent
        chosen["b_tolerance_percent"] = B_TOLERANCE * 100
        preferred = not chosen.empty and bool(chosen.iloc[0]["preferred"])
        attempts.append(dict(k_tolerance_percent=k_percent,
                             candidate_count=len(admissible), preferred=preferred))
        if fallback is None:
            fallback = chosen.copy()
        if preferred:
            return chosen, tuple(attempts)
    return fallback, tuple(attempts)


# ============================================================
# ГРАФИК ПЕРЕПАДОВ ДАВЛЕНИЯ И МОЩНОСТИ
#
# Нужен, чтобы ГЛАЗАМИ проверить разбивку на периоды.
# Вертикальными линиями отмечаются найденные периоды,
# снизу подписываются их даты.
#
# Если разбивка неверная — правим GAP_SIZE либо задаём
# периоды вручную (см. список PERIOD_OVERRIDES).
# ============================================================

def maximize_window():
    """Разворачивает окно ПОЧТИ на весь экран.

    Полноэкранный режим (full_screen_toggle) НЕ используем: в нём
    пропадает заголовок окна вместе с кнопкой закрытия, и закрыть
    график можно только через панель управления.
    """

    manager = plt.get_current_fig_manager()

    # Qt-бэкенд: развернуть окно, заголовок и крестик остаются
    try:
        manager.window.showMaximized()
        return
    except Exception:
        pass

    # Tk-бэкенд: растянуть на 90% экрана и отцентровать
    try:
        screen_w = manager.window.winfo_screenwidth()
        screen_h = manager.window.winfo_screenheight()

        width = int(screen_w * 0.9)
        height = int(screen_h * 0.9)

        left = int((screen_w - width) / 2)
        top = int((screen_h - height) / 2)

        manager.window.geometry(f"{width}x{height}+{left}+{top}")
    except Exception:
        pass


# Цвета кривых: синий, зелёный, фиолетовый — для перепадов.
# Оранжевый и чёрный намеренно не используются.

# Мощность N — красный


def plot_pressure_drops(df, periods_df, show=True):
    """Перепады давления (ВЛО / ФГО / ФСО / ФТО / ФГО+ФТО) и мощность N.

    Рисуются только те кривые, колонки для которых есть в книге.
    Вертикальные линии — границы найденных периодов работы.
    """

    series = [
        (key, OPTIONAL_TITLES[key])
        for key in available_pressure_channels(df)
    ]

    has_power_n = "power_n" in df.columns

    if not series:
        print("Нет колонок перепадов давления — график пропущен.")
        return

    print()
    print("Построение графика перепадов давления...")

    fig, ax = plt.subplots(figsize=(20, 9))

    keys = {key for key, _ in series}
    for key, title in series:
        ax.plot(
            df["date"],
            df[key],
            "D" if key == "fgo" and "fgo_fto" in keys else ".",
            markersize=3,
            alpha=0.7,
            color=f"#{CHANNEL_COLORS[key]}",
            label=f"Перепад {title}, Па"
        )

    ax.set_xlabel("Дата")
    ax.set_ylabel("Перепад давления, Па")
    lower, upper, days = date_grid(df["date"])
    low, high, step = pressure_grid(pd.concat([df[key] for key, _ in series], ignore_index=True))
    ax.set_xlim(lower, upper)
    ax.set_ylim(low, high)
    ax.xaxis.set_major_locator(MultipleLocator(days, offset=date2num(lower)))
    ax.xaxis.set_minor_locator(MultipleLocator(days / 5, offset=date2num(lower)))
    ax.xaxis.set_major_formatter(DateFormatter("%d.%m.%Y"))
    ax.yaxis.set_major_locator(MultipleLocator(step))
    ax.yaxis.set_minor_locator(MultipleLocator(step / 5))
    ax.grid(which="major", color=f"#{MAJOR_GRID}", linewidth=.75)
    ax.grid(which="minor", color=f"#{MINOR_GRID}", linewidth=.5)

    handles, labels = ax.get_legend_handles_labels()

    # --------------------------------------------------------
    # Мощность N — на второй оси (другие единицы, МВт)
    # --------------------------------------------------------

    if has_power_n:

        ax_power = ax.twinx()

        ax_power.plot(
            df["date"],
            df["power_n"],
            ".",
            markersize=3,
            alpha=0.5,
            color=f"#{POWER_COLOR}",
            label="N, МВт"
        )

        ax_power.set_ylabel("N, МВт")
        low, high, step = power_grid(df["power_n"])
        ax_power.set_ylim(low, high)
        ax_power.yaxis.set_major_locator(MultipleLocator(step))

        power_handles, power_labels = ax_power.get_legend_handles_labels()

        handles = handles + power_handles
        labels = labels + power_labels

    ax.legend(handles, labels, fontsize=9, loc="upper left")

    # --------------------------------------------------------
    # ГРАНИЦЫ ПЕРИОДОВ
    # --------------------------------------------------------

    if periods_df is not None and not periods_df.empty:

        for row in periods_df.itertuples(index=False):

            number = int(row.period)

            # подсветка самого отрезка периода
            ax.axvspan(
                row.date_start,
                row.date_end,
                color="red",
                alpha=0.05
            )

            for moment, caption in (
                (row.date_start, "нач"),
                (row.date_end, "кон"),
            ):

                ax.axvline(
                    moment,
                    color="red",
                    linewidth=1.2,
                    alpha=0.85
                )

                ax.annotate(
                    f"П{number} {caption} {moment:%d-%m-%Y}",
                    xy=(moment, 0),
                    xycoords=("data", "axes fraction"),
                    xytext=(0, -34),
                    textcoords="offset points",
                    rotation=90,
                    ha="center",
                    va="top",
                    fontsize=8,
                    color="red",
                    annotation_clip=False
                )

    apply_figure_font(fig)
    fig.tight_layout()
    attach_pressure_probe(fig, ax, df)
    if show:
        maximize_window()
    if show:
        plt.show()

    return fig


# ============================================================
# ПОСТРОЕНИЕ 48-СТРОЧНЫХ ФРЕЙМОВ ДЛЯ КОНКРЕТНОЙ ПАРЫ
# ============================================================

def build_pair_frames(period_df, zone_size, start_id, end_id, window_size=WINDOW_SIZE):
    """
    Возвращает два DataFrame (START-окно и END-окно)
    с колонками date, power, fuel — ровно те строки,
    которые попали в регрессию для этой пары.
    """
    start_zone = period_df.iloc[:zone_size].copy()
    end_zone = period_df.iloc[-zone_size:].copy()

    def parse_idx(window_id):
        return int(window_id.split("_")[1]) - 1

    s_idx = parse_idx(start_id)
    e_idx = parse_idx(end_id)

    s_win = start_zone.iloc[s_idx:s_idx + window_size].copy()
    e_win = end_zone.iloc[e_idx:e_idx + window_size].copy()

    s_out = s_win[["date", "power", "fuel"]].reset_index(drop=True)
    e_out = e_win[["date", "power", "fuel"]].reset_index(drop=True)

    return s_out, e_out


# ============================================================
# ОСНОВНАЯ ПРОГРАММА
# ============================================================

# Прежний порог отдельного показателя часов по ВНА сохраняется.
VNA_NOMINAL_PERCENT = 80.0
# Только для таблицы граничных точек, без изменения расчётных периодов.
BOUNDARY_VNA_COVERAGE = 0.80

# Порог мощности определяется по распределению рабочих значений:
# из него исключаются строки, которые уже считаются остановом, затем
# верхние интервалы набираются до 80 % рабочих записей.
POWER_DISTRIBUTION_BIN_MW = 10.0
NOMINAL_POWER_TIME_SHARE = 0.80

BOUNDARY_PARAMETERS = [
    ("vlo", "ВЛО"),
    ("fgo", "ФГО"),
    ("fso", "ФСО"),
    ("fto", "ФТО"),
    ("fgo_fto", "ФГО+ФТО"),
    ("vna", "ВНА"),
    ("power", "Nприв"),
    ("fuel_specific", "bприв"),
    ("power_n", "N"),
]


def boundary_vna_rows(df, start, end, period_number=None):
    """Точки ВНА ≥ T: верхние ≥80% допустимых рабочих записей периода.

    Возвращает выборку и диагностику. Исходные строки и метки периодов
    не меняются; при пропусках покрытие относится к доступным показаниям.
    """
    mask = (df["date"] >= start) & (df["date"] <= end)
    if period_number is not None and "period" in df:
        mask &= df["period"] == period_number
    power = pd.to_numeric(df["power"], errors="coerce")
    mask &= np.isfinite(power) & (power > LOW_POWER)
    working = df.loc[mask].sort_values("date", kind="stable")
    vna = pd.to_numeric(working.get("vna", pd.Series(np.nan, index=working.index)), errors="coerce")
    valid = valid_vna(vna, vna_unit(df), percent_max=100)
    values = vna.loc[valid].sort_values(ascending=False, kind="stable")
    summary = {"working_records": len(working), "valid_records": len(values),
               "invalid_records": len(working) - len(values),
               "threshold": np.nan, "coverage_percent": np.nan,
               "availability_percent": 100. * len(values) / len(working) if len(working) else np.nan}
    if values.empty:
        return working.iloc[:0].copy(), summary
    index = int(np.ceil(BOUNDARY_VNA_COVERAGE * len(values))) - 1
    threshold = float(Decimal(str(float(values.iloc[index]))).quantize(
        Decimal("0.1"), rounding=ROUND_FLOOR))
    selected = working.loc[valid & (vna >= threshold)].copy()
    summary.update(threshold=threshold, coverage_percent=100. * len(selected) / len(values))
    return selected, summary


def nominal_row(df, start, end, first):
    selected, _ = boundary_vna_rows(df, start, end)
    return None if selected.empty else selected.iloc[0 if first else -1]


def build_power_distribution(
    df,
    bin_width=POWER_DISTRIBUTION_BIN_MW,
    min_power=LOW_POWER,
):
    """Строит распределение рабочих мощностей и выбирает номинальный порог.

    Строки с мощностью <= min_power не участвуют, чтобы длительные остановы
    не определяли номинальный режим. Интервалы берутся от максимальной
    мощности вниз до тех пор, пока в них не попадёт заданная доля рабочих
    записей. Нижняя граница последнего вошедшего интервала становится
    порогом номинальной мощности.
    """

    columns = [
        "Мощность от, МВт",
        "Мощность до, МВт",
        "Записей",
        "Часов",
        "Доля, %",
        "Накопленная доля сверху, %",
    ]

    if "power" not in df.columns:
        return pd.DataFrame(columns=columns), None

    power = pd.to_numeric(df["power"], errors="coerce")
    operating = power[power > min_power].dropna()
    if operating.empty:
        return pd.DataFrame(columns=columns), None

    bin_starts = np.floor(operating / bin_width) * bin_width
    counts = bin_starts.value_counts().sort_index()
    total_records = int(counts.sum())

    distribution = pd.DataFrame({
        "Мощность от, МВт": counts.index.astype(float),
        "Записей": counts.to_numpy(dtype=int),
    })
    distribution["Мощность до, МВт"] = (
        distribution["Мощность от, МВт"] + bin_width
    )
    distribution["Часов"] = distribution["Записей"] * RECORD_HOURS
    distribution["Доля, %"] = (
        distribution["Записей"] / total_records * 100.0
    )

    descending = distribution.sort_values(
        "Мощность от, МВт", ascending=False
    ).copy()
    descending["Накопленная доля сверху, %"] = (
        descending["Записей"].cumsum() / total_records * 100.0
    )
    distribution = distribution.merge(
        descending[["Мощность от, МВт", "Накопленная доля сверху, %"]],
        on="Мощность от, МВт",
        how="left",
    )
    distribution = distribution[columns]

    target_percent = NOMINAL_POWER_TIME_SHARE * 100.0
    selected = descending[
        descending["Накопленная доля сверху, %"] >= target_percent
    ]
    threshold = float(selected.iloc[0]["Мощность от, МВт"])
    return (
        distribution.sort_values("Мощность от, МВт").reset_index(drop=True),
        threshold,
    )


def calculate_nominal_hours(df):
    """Считает часы при мощности и ВНА не ниже заданных порогов."""

    distribution, power_threshold = build_power_distribution(df)
    power = pd.to_numeric(df.get("power"), errors="coerce")
    working = power > LOW_POWER

    if power_threshold is None:
        power_mask = pd.Series(False, index=df.index)
    else:
        power_mask = power >= power_threshold

    if "vna" in df.columns and vna_unit(df) == "%":
        vna = pd.to_numeric(df["vna"], errors="coerce")
        vna_mask = working & (vna >= VNA_NOMINAL_PERCENT)
    else:
        vna_mask = pd.Series(False, index=df.index)

    vna_records = int(vna_mask.sum()) if vna_unit(df) == "%" else None
    return {
        "distribution": distribution,
        "power_threshold": power_threshold,
        "vna_threshold": VNA_NOMINAL_PERCENT if vna_records is not None else None,
        "power_records": int(power_mask.sum()),
        "power_hours": float(power_mask.sum() * RECORD_HOURS),
        "vna_records": vna_records,
        "vna_hours": vna_records * RECORD_HOURS if vna_records is not None else None,
    }


def print_nominal_hours_summary(df):
    """Печатает распределение мощности и часы номинальной наработки."""

    summary = calculate_nominal_hours(df)

    print()
    print("РАСПРЕДЕЛЕНИЕ МОЩНОСТИ И НАРАБОТКА НА НОМИНАЛЬНОМ РЕЖИМЕ")
    print("=" * 78)

    distribution = summary["distribution"]
    if distribution.empty:
        print("Рабочих значений мощности выше порога останова не найдено.")
    else:
        display = distribution.copy()
        numeric_columns = display.select_dtypes(include="number").columns
        display[numeric_columns] = display[numeric_columns].round(2)
        print(display.to_string(index=False))

        threshold = summary["power_threshold"]
        print()
        print(
            "Динамический порог номинальной мощности: "
            f"Nприв > {threshold:.1f} МВт "
            f"(верхние {NOMINAL_POWER_TIME_SHARE:.0%} рабочих записей "
            f"по интервалам {POWER_DISTRIBUTION_BIN_MW:.0f} МВт)."
        )

    print(
        f"Наработка при Nприв ≥ порога: "
        f"{summary['power_hours']:.1f} ч "
        f"({summary['power_records']} записей)."
    )
    title = f"Наработка при ВНА ≥ {VNA_NOMINAL_PERCENT:.0f} %"
    if summary["vna_hours"] is None:
        print(f"{title} — недоступна для ВНА в градусах.")
    else:
        print(f"{title} — {summary['vna_hours']:.1f} ч ({summary['vna_records']} записей).")
    print("=" * 78)
    return summary


def format_boundary_value(value):
    """Число с одним знаком после запятой; пусто/NaN — прочерк."""

    if value is None:
        return "—"

    if pd.isna(value) or not np.isfinite(value):
        return "—"

    return f"{value:.1f}"


def build_boundary_table(df, periods_df):
    """Таблица параметров на номинале по границам периодов."""

    unit = vna_unit(df)
    vna_column = f"Порог ВНА, {unit}"
    columns = ["Период", "дата", vna_column, "Покрытие, %"] + [title for _, title in BOUNDARY_PARAMETERS]

    rows = []
    summaries = {}
    pressure_deltas = {}
    available_pressures = set(available_pressure_channels(df))

    for row in periods_df.itertuples(index=False):

        number = int(row.period)

        selected, summary = boundary_vna_rows(df, row.date_start, row.date_end, number)
        summaries[number] = summary
        start_row = None if selected.empty else selected.iloc[0]
        end_row = None if selected.empty else selected.iloc[-1]
        pressure_deltas[number] = {}
        for key in PRESSURE_SERIES:
            first = pd.to_numeric(start_row.get(key, np.nan), errors="coerce") if start_row is not None else np.nan
            last = pd.to_numeric(end_row.get(key, np.nan), errors="coerce") if end_row is not None else np.nan
            pressure_deltas[number][f"{key}_pa"] = (
                float(last - first) if pd.notna(first) and pd.notna(last)
                and np.isfinite(first) and np.isfinite(last) else np.nan
            )

        for tag, boundary in (("нач", start_row), ("кон", end_row)):

            record = {"Период": f"{number} {tag}",
                      vna_column: summary["threshold"],
                      "Покрытие, %": round(summary["coverage_percent"], 2)}

            if boundary is None:

                record["дата"] = "—"

                for key, title in BOUNDARY_PARAMETERS:
                    record[title] = "" if key in PRESSURE_SERIES and key not in available_pressures else "—"

            else:

                record["дата"] = f"{boundary['date']:%d-%m-%Y %H:%M}"

                for key, title in BOUNDARY_PARAMETERS:
                    record[title] = (
                        "" if key in PRESSURE_SERIES and key not in available_pressures
                        else format_boundary_value(boundary[key]) if key in df.columns else "—"
                    )

            rows.append(record)

    table = pd.DataFrame(rows, columns=columns)
    table.attrs["vna_unit"] = unit
    table.attrs["vna_boundary_summary"] = summaries
    # Только метаданные для Word: разности до округления, без новых колонок.
    table.attrs["pressure_deltas_pa"] = pressure_deltas
    return table


def _fit_time_regression(data, value_column, period=None, filters=()):
    """Считает y = k*x + c, где x — часы наработки."""

    if value_column not in data.columns or "hours" not in data.columns:
        return np.nan, np.nan, 0

    x = pd.to_numeric(data["hours"], errors="coerce")
    y = quality_values(data, period, value_column, filters)
    mask = np.isfinite(x) & np.isfinite(y)

    if mask.sum() < 2 or x[mask].nunique() < 2:
        return np.nan, np.nan, int(mask.sum())

    slope, intercept = np.polyfit(x[mask], y[mask], 1)
    return float(slope), float(intercept), int(mask.sum())


def _regression_delta(slope, hours_start, hours_end):
    """Возвращает знаковое изменение от начала периода к его концу."""

    if pd.isna(slope) or pd.isna(hours_start) or pd.isna(hours_end):
        return np.nan, np.nan

    delta = float(slope * (hours_end - hours_start))
    return delta, delta


def _regression_value(slope, intercept, hours):
    """Вычисляет значение регрессии в заданный час наработки."""

    if any(pd.isna(value) for value in (slope, intercept, hours)):
        return np.nan

    return float(slope * hours + intercept)


def _relative_delta(delta, initial_value):
    """Возвращает дельту в процентах от значения в начале периода."""

    if pd.isna(delta) or pd.isna(initial_value) or abs(initial_value) < 1e-12:
        return np.nan

    return float(delta / initial_value * 100.0)


def _equation(slope, intercept):
    if pd.isna(slope) or pd.isna(intercept):
        return "нет данных"
    sign = "+" if intercept >= 0 else "-"
    return f"{slope:.10f} × x {sign} {abs(intercept):.10f}"


def build_boundary_delta_table(df, periods_df, vna_data=None, *, vna_windows=None, filters=(),
                               fuel_filter=FuelFilter()):
    """Строит таблицу дельт по автоматическим или явно выбранным интервалам ВНА."""

    rows = []
    period_start_values = {}
    vna_intervals = {}
    regression_counts = {}
    vna_windows = vna_windows or {}
    if fuel_filter.active:
        df = df.loc[fuel_filter.dates.select(df["date"])]
        vna_data = fuel_filter.degradation_rows(vna_data)
    unit = vna_unit(vna_data) if vna_data is not None else vna_unit(df)

    for row in periods_df.itertuples(index=False):
        period_number = int(row.period)
        period_df = df[
            (df["period"] == period_number)
            & (pd.to_numeric(df["power"], errors="coerce") > LOW_POWER)
        ].sort_values("date")

        if period_df.empty or vna_data is None:
            rows.append({"Период": period_number, "VNA-фильтр": "нет данных"})
            continue

        if "period" in vna_data.columns:
            vna_period = vna_data[vna_data["period"] == period_number].copy()
        else:
            dates = pd.to_datetime(vna_data["date"], errors="coerce")
            vna_period = vna_data.loc[dates.between(row.date_start, row.date_end)]

        vna = pd.to_numeric(vna_period["vna"], errors="coerce")
        if period_number in vna_windows:
            window = vna_windows[period_number]
            selected = vna_period.loc[window.select(vna)] if window is not None else vna_period.iloc[:0]
            filter_label = f"{window.label} ({len(selected)})" if window is not None else "нет данных"
        else:
            interval = _dominant_vna_interval(vna_period)
            if interval is None:
                rows.append({"Период": period_number, "VNA-фильтр": "нет данных"})
                continue
            vna_start, vna_end, vna_count = interval
            vna_intervals[period_number] = interval
            selected = vna_period.loc[vna_interval_mask(vna, vna_start, vna_end, unit)]
            filter_label = f"{vna_start:.0f}–{vna_end:.0f} {unit} ({vna_count})"

        hours_start = pd.to_numeric(period_df["hours"], errors="coerce").iloc[0]
        hours_end = pd.to_numeric(period_df["hours"], errors="coerce").iloc[-1]
        ranges = dict.fromkeys(("b", "eta"), (hours_start, hours_end))
        if fuel_filter.active and "hours" in vna_period:
            period_hours = pd.to_numeric(vna_period["hours"], errors="coerce")
            for key, metric in (("b", "fuel_specific"), ("eta", "eta_gtu")):
                if metric in vna_period:
                    usable = np.isfinite(quality_values(vna_period, period_number, metric, filters))
                    valid_hours = period_hours.loc[usable & np.isfinite(period_hours)]
                    ranges[key] = (valid_hours.min(), valid_hours.max())

        regressions = {
            "N": _fit_time_regression(selected, "power", period_number, filters),
            "b": _fit_time_regression(selected, "fuel_specific", period_number, filters),
            "eta": _fit_time_regression(selected, "eta_gtu", period_number, filters),
        }
        regression_counts[period_number] = {key: fit[2] for key, fit in regressions.items()}

        delta_n, raw_n = _regression_delta(
            regressions["N"][0], hours_start, hours_end
        )
        delta_b, raw_b = _regression_delta(
            regressions["b"][0], *ranges["b"]
        )
        delta_eta, raw_eta = _regression_delta(
            regressions["eta"][0], *ranges["eta"]
        )
        # В основных колонках только ухудшение; исходные знаки сохраняются
        # отдельно. NaN остаётся признаком отсутствующего расчёта.
        delta_n = min(raw_n, 0.0) if np.isfinite(raw_n) else raw_n
        delta_b = max(raw_b, 0.0) if np.isfinite(raw_b) else raw_b
        start_n = _regression_value(
            regressions["N"][0], regressions["N"][1], hours_start
        )
        start_b = _regression_value(
            regressions["b"][0], regressions["b"][1], ranges["b"][0]
        )
        start_eta = _regression_value(
            regressions["eta"][0], regressions["eta"][1], ranges["eta"][0]
        )
        period_start_values[period_number] = {
            "N": start_n,
            "b": start_b,
            "eta": start_eta,
        }

        rows.append({
            "Период": period_number,
            "VNA-фильтр": filter_label,
            "Часы начала": hours_start,
            "Часы конца": hours_end,
            "k_Nприв": regressions["N"][0],
            "k_bприв": regressions["b"][0],
            "k_ηГТУ": regressions["eta"][0],
            "Δbприв": delta_b,
            "Δbприв, %": _relative_delta(delta_b, start_b),
            "Δbприв до отсечки": raw_b,
            "ΔNприв": delta_n,
            "ΔNприв, %": _relative_delta(delta_n, start_n),
            "ΔNприв до отсечки": raw_n,
            "Δη, п.п.": delta_eta,
            "Δη, %": _relative_delta(delta_eta, start_eta),
            "Δη до отсечки": raw_eta,
        })

        print()
        print(f"Период {period_number}: регрессии по ВНА {filter_label}")
        print(f"  Nприв = {_equation(*regressions['N'][:2])}")
        print(f"  bприв = {_equation(*regressions['b'][:2])}")
        print(f"  ηГТУ  = {_equation(*regressions['eta'][:2])}")

    result = pd.DataFrame(rows)
    result.attrs["vna_unit"] = unit
    result.attrs["period_start_values"] = period_start_values
    result.attrs["vna_intervals"] = vna_intervals
    result.attrs["vna_windows"] = dict(vna_windows)
    result.attrs["regression_counts"] = regression_counts
    if fuel_filter.active:
        result.attrs["fuel_filter"] = fuel_filter
    result.attrs["weighted_summary"] = (
        build_weighted_delta_summary(result) if not result.empty else None
    )
    if not result.empty:
        for column in ("ΔNприв, %", "Δbприв, %"):
            if column in result:
                result[column] = result[column].round(2)
        numeric_columns = result.select_dtypes(include="number").columns
        result[numeric_columns] = result[numeric_columns].round(3)
    return result


def build_weighted_delta_summary(table):
    """Взвешивает каждый показатель по периодам с доступной для него дельтой."""

    if table is None or table.empty:
        return None

    required_columns = {"Период", "Часы начала", "Часы конца"}
    if not required_columns.issubset(table.columns):
        return None

    duration = pd.to_numeric(table["Часы конца"], errors="coerce") - pd.to_numeric(
        table["Часы начала"], errors="coerce"
    )
    valid_duration = np.isfinite(duration) & (duration > 0)
    period_ids = pd.to_numeric(table["Период"], errors="coerce")
    start_values = table.attrs.get("period_start_values", {})
    contributing = pd.Series(False, index=table.index)
    summary = {}
    for metric, column, start_key, direction in (
        ("n", "ΔNприв", "N", -1),
        ("b", "Δbприв", "b", 1),
        ("eta", "Δη, п.п.", "eta", None),
    ):
        value_key, percent_key = f"delta_{metric}", f"delta_{metric}_percent"
        summary[value_key] = summary[percent_key] = np.nan
        if column not in table:
            continue
        delta = pd.to_numeric(table[column], errors="coerce")
        valid = valid_duration & np.isfinite(delta)
        if not valid.any():
            continue
        contributing |= valid
        weights = duration[valid]
        changes = delta[valid]
        if direction is not None:
            changes = (direction * changes).clip(lower=0)
        weighted = float(np.average(changes, weights=weights))
        first_start = start_values.get(period_ids[valid].min(), {})
        summary[value_key] = weighted
        summary[percent_key] = _relative_delta(weighted, first_start.get(start_key))

    if not contributing.any():
        return None
    summary["hours"] = float(duration[contributing].sum())
    return summary


def print_boundary_delta_table(df, periods_df, vna_data=None):
    """Печатает таблицу изменения параметров по границам периодов."""

    if periods_df.empty:
        return pd.DataFrame()

    print()
    print("Дельты по регрессиям от часов наработки:")
    print("Исходная дельта = k × (часы конца − часы начала), показана в «до отсечки».")
    print("Основные ΔNприв и Δbприв содержат только снижение мощности и рост расхода; улучшения = 0.")
    print("Снижение мощности сохраняет знак минус. Дельта КПД остаётся знаковой.")
    print()

    table = build_boundary_delta_table(df, periods_df, vna_data=vna_data)
    print(table.to_string(index=False))
    summary = table.attrs.get("weighted_summary")
    if summary is None:
        summary = build_weighted_delta_summary(table)
    if summary is None:
        print("Средневзвешенное: нет достаточных данных.")
    else:
        metrics = []
        for key, label in (("n", "снижение Nприв"), ("b", "рост bприв")):
            value, percent = summary[f"delta_{key}"], summary[f"delta_{key}_percent"]
            text = f"{value:.3f}" if np.isfinite(value) else "—"
            if np.isfinite(percent):
                text += f" ({percent:.3f} %)"
            metrics.append(f"{label} = {text}")
        print("Средневзвешенная деградация: " + ", ".join(metrics))
    return table


def print_hours_consistency_check(df):
    """Сверяет рассчитанную наработку с последним числом в колонке A."""

    if "hours" not in df.columns or "hours_input" not in df.columns:
        print("WARNING: не удалось проверить часы наработки с колонкой A.")
        return

    calculated = pd.to_numeric(df["hours"], errors="coerce").dropna()
    input_hours = pd.to_numeric(df["hours_input"], errors="coerce").dropna()

    if calculated.empty or input_hours.empty:
        print("WARNING: в данных нет числовых значений часов наработки.")
        return

    calculated_last = float(calculated.iloc[-1])
    input_last = float(input_hours.iloc[-1])

    if np.isclose(calculated_last, input_last, atol=1e-9):
        print(
            "Проверка часов наработки: OK — "
            f"расчёт = {calculated_last:.1f}, колонка A = {input_last:.1f}."
        )
    else:
        print(
            "WARNING: часы наработки не совпали — "
            f"расчёт = {calculated_last:.1f}, "
            f"последнее значение колонки A = {input_last:.1f}. "
            "Расчёт продолжается."
        )


def main(data=None, periods_only=False, show_plots=True, vna_data=None,
         output_tables=None):
    df = load_data(source=data)

    if not periods_only:
        print_hours_consistency_check(df)

    if periods_mod.PERIOD_OVERRIDES:
        print()
        print(
            "Периоды заданы ВРУЧНУЮ (PERIOD_OVERRIDES) — "
            "автоопределение отключено."
        )

    df, periods_df = build_periods(df)

    print()
    print("=" * 70)
    print("ОПРЕДЕЛЁННЫЕ ПЕРИОДЫ РАБОТЫ ГТУ")
    print("=" * 70)

    if periods_df.empty:
        print("  Периоды не найдены.")
    else:
        print(make_periods_display_table(periods_df).to_string(index=False))

    print("=" * 70)

    # Параметры на номинальном режиме по границам периодов
    if not periods_df.empty:

        print()
        print(
            "Параметры на границах периодов "
            "(ВНА ≥ индивидуального порога покрытия 80 %):"
        )
        print()

        boundary_table = build_boundary_table(df, periods_df)
        for number, summary in boundary_table.attrs["vna_boundary_summary"].items():
            print(f"Период {number}: допустимых ВНА {summary['valid_records']} из "
                  f"{summary['working_records']} рабочих записей; порог "
                  f"{summary['threshold']:.1f} %, покрытие {summary['coverage_percent']:.2f} %.")
            if summary["invalid_records"]:
                print("WARNING: покрытие рассчитано по доступным показаниям ВНА; "
                      f"пропусков/недопустимых значений: {summary['invalid_records']}.")

        print(boundary_table.to_string(index=False))
        delta_table = print_boundary_delta_table(
            df, periods_df, vna_data=vna_data
        )
        if output_tables is not None:
            output_tables["boundary"] = boundary_table
            output_tables["delta"] = delta_table

    print_period_overrides_template(periods_df, periods_mod.PERIOD_OVERRIDES)

    # График перепадов давления — глазами проверить разбивку на периоды
    if show_plots:
        plot_pressure_drops(df, periods_df)

    if periods_only:
        return df, periods_df, [], []

    df = df[(df["period"] > 0) & (df["power"] > LOW_POWER)].copy()
    df = df.reset_index(drop=True)

    nominal_hours = print_nominal_hours_summary(df)
    if output_tables is not None:
        output_tables["nominal_hours"] = pd.DataFrame([{
            "Порог Nприв, МВт": nominal_hours["power_threshold"],
            "Часы Nприв выше порога": nominal_hours["power_hours"],
            "Часы ВНА выше 80 %": nominal_hours["vna_hours"],
        }])

    results, all_windows = calculate_rh_windows(df)
    print()
    print("ГОТОВО!")
    print(f"Найдено периодов: {df['period'].nunique()}")

    if show_plots:
        plot_selected_windows(df, results)

    return df, periods_df, results, all_windows


def calculate_rh_windows(df, *, selection=None):
    """Fit RH windows inside the accepted periods using usable power values."""
    all_windows = []
    results = []
    selected_scope = selection is not None and selection.active
    hourly = bool(selection and selection.hourly)
    window_size = WINDOW_SIZE // 2 if hourly else WINDOW_SIZE
    if selected_scope:
        df = df.loc[selection.rh_dates.select(df["date"]) & selection.fuel.dates.select(df["date"])].copy()
        if hourly:
            df = df.loc[hourly_rows(df["date"])]
        if selection.fuel.active or hourly:
            usable = selection.fuel.select(df, hourly=hourly)
            fuel = pd.to_numeric(df["fuel"], errors="coerce")
            df.loc[~(usable & (fuel > 0)), "fuel"] = np.nan

    for period_number, period_df in df.groupby("period"):
        period_df = period_df.reset_index(drop=True)
        n = len(period_df)

        period_start = period_df["date"].iloc[0]
        period_end = period_df["date"].iloc[-1]
        period_days = (period_end - period_start).total_seconds() / 86400

        zone_size = compute_zone_size(n, window_size)
        zone_days = zone_size / window_size

        print()
        print("-" * 70)
        print(f"Период {period_number}: {n} записей")
        print(f"  Даты: {period_start:%d-%m-%Y %H:%M} → {period_end:%d-%m-%Y %H:%M}")
        print(f"  Длительность: {period_days:.2f} сут")
        print(f"  Зона анализа: {zone_size} записей ({zone_days:.2f} сут)")
        print("-" * 70)

        if n < window_size * 2:
            print("  Период короче 2 суток — не хватает на START и END, пропуск")
            continue

        if n == zone_size * 2:
            print("  Примечание: START и END идут встык, середины периода нет.")

        start_windows = make_windows(period_df, "START", period_number, zone_size, hourly=hourly)
        end_windows = make_windows(period_df, "END", period_number, zone_size, hourly=hourly)
        shifted_zones = None
        if selected_scope and (start_windows.empty or end_windows.empty):
            usable_span = _usable_rh_span(period_df, window_size, hourly=hourly)
            if usable_span is not None:
                period_df = usable_span
                zone_size = compute_zone_size(len(period_df), window_size)
                zone_days = zone_size / window_size
                start_windows = make_windows(period_df, "START", period_number, zone_size, hourly=hourly)
                end_windows = make_windows(period_df, "END", period_number, zone_size, hourly=hourly)
                shifted_zones = period_df["date"].iloc[0], period_df["date"].iloc[-1]
                print(f"  Зоны РХ сдвинуты к полным окнам после отбора: "
                      f"{shifted_zones[0]:%d-%m-%Y %H:%M} → {shifted_zones[1]:%d-%m-%Y %H:%M}, "
                      f"по {zone_size} записей.")

        print(f"  START окон: {len(start_windows)}")
        print(f"  END окон:   {len(end_windows)}")

        if start_windows.empty or end_windows.empty:
            print(f"  Недостаточно корректных окон РХ по {window_size} записей "
                  "в выбранном режиме и датах.")
            continue

        all_windows.append(start_windows)
        all_windows.append(end_windows)

        selected, attempts = select_rh_pair_steps(build_rh_pairs(start_windows, end_windows),
                                                  limit=TOP_N_EXPORT)

        if selected.empty:
            print("  Не удалось подобрать пару")
            continue

        for attempt in attempts:
            outcome = "подходящая пара найдена" if attempt['preferred'] else "подходящей пары нет"
            print(f"  РХ: Δk ≤ {attempt['k_tolerance_percent']:g}%, "
                  f"Δb ≤ {B_TOLERANCE*100:g}% — "
                  f"допустимых пар {attempt['candidate_count']}; {outcome}.")
        choice = selected.iloc[0]
        if choice.preferred:
            print(f"  РХ: при Δk ≤ {choice.k_tolerance_percent:g}% "
                  f"из {int(choice.candidate_count)} допустимых пар выбрана пара с исходным рангом №{int(choice['rank'])}: "
                  "END не ниже START на всём нарисованном участке мощности.")
        else:
            print("  РХ: подходящей пары нет даже при Δk ≤ 7%; "
                  "сохранён первый кандидат исходной ступени 5%"
                  + (" (ближайший, вне допусков)." if choice.candidate_count == 0 else "."))

        for number, row in enumerate(selected.itertuples(index=False), 1):
            rank = int(row.rank)
            results.append({
                "period": period_number,
                "rank": rank,
                "variant_number": number,
                "status": row.status,
                "candidate_count": int(row.candidate_count),
                "preferred": bool(row.preferred),
                "k_tolerance_percent": float(row.k_tolerance_percent),
                "b_tolerance_percent": float(row.b_tolerance_percent),
                "selection_attempts": attempts,

                "period_date_start": period_start,
                "period_date_end": period_end,
                "zone_size": zone_size,
                "zone_days": zone_days,
                **({"hourly": True} if hourly else {}),
                **({"shifted_zones": shifted_zones} if shifted_zones is not None else {}),

                "start_window_id": row.start_id,
                "start_window_begin": row.start_begin,
                "start_window_end": row.start_end,

                "end_window_id": row.end_id,
                "end_window_begin": row.end_begin,
                "end_window_end": row.end_end,

                "k_start": row.k_start,
                "k_end": row.k_end,
                "delta_k": row.delta_k,
                "delta_k_pct": row.delta_k_pct,

                "b_start": row.b_start,
                "b_end": row.b_end,
                "delta_b": row.delta_b,
                "delta_b_pct": row.delta_b_pct,

                "R2_start": row.R2_start,
                "R2_end": row.R2_end,
                "power_min": float(row.power_min),
                "power_max": float(row.power_max),
            })

            print()
            print(f"  Вариант №{rank}")
            print(f"    Период: {period_start:%d-%m-%Y %H:%M} → {period_end:%d-%m-%Y %H:%M}")
            print(f"    START: {row.start_begin:%d-%m-%Y %H:%M} → {row.start_end:%d-%m-%Y %H:%M}")
            print(f"    END:   {row.end_begin:%d-%m-%Y %H:%M} → {row.end_end:%d-%m-%Y %H:%M}")
            print(f"    Δk = {float(row.delta_k_pct):.3f}%")
            print(f"    Δb = {float(row.delta_b_pct):.3f}%")
            print(f"    k_start = {float(row.k_start):.10f}")
            print(f"    k_end   = {float(row.k_end):.10f}")
            print(f"    b_start = {float(row.b_start):.10f}")
            print(f"    b_end   = {float(row.b_end):.10f}")
            print(f"    R²_start = {float(row.R2_start):.6f}")
            print(f"    R²_end   = {float(row.R2_end):.6f}")
            print(f"    {row.status}")

            # ----------------------------------------------------
            # КОНТРОЛЬНЫЕ КОЭФФИЦИЕНТЫ ПО СТРОКАМ ПАРЫ
            # ----------------------------------------------------

            s_df, e_df = build_pair_frames(
                period_df, zone_size,
                row.start_id, row.end_id, window_size
            )

            # Служебные колонки для сверки — коэффициенты
            k_s, b_s = np.polyfit(
                s_df["power"].astype(float).to_numpy(),
                s_df["fuel"].astype(float).to_numpy(),
                1,
            )
            k_e, b_e = np.polyfit(
                e_df["power"].astype(float).to_numpy(),
                e_df["fuel"].astype(float).to_numpy(),
                1,
            )

            print(f"    контроль START: k = {k_s:.10f}, b = {b_s:.10f}")
            print(f"    контроль END:   k = {k_e:.10f}, b = {b_e:.10f}")

    # ========================================================
    # СВОДКА (Excel не пишем — только вывод в консоль)
    # ========================================================

    return results, all_windows


# ============================================================
# НАСТРОЙКИ МАСШТАБА
#
# None = автоматический масштаб
#
# Пример:
# 1: (110000, 150000)
# означает Y от 110000 до 150000
# ============================================================

Y_LIMITS = {
    1: None,
    2: None,
}


# ============================================================
# МАСШТАБ X
#
# None = автоматический
# ============================================================

X_LIMITS = {
    1: None,
    2: None,
}


# ============================================================
# ПОСТРОЕНИЕ ГРАФИКОВ
#
# Все варианты показываются ОДНОЙ картинкой в сетке — так их
# удобно сравнивать между собой и выбирать лучший.
# ============================================================

PLOT_COLS = 3          # колонок в сетке графиков
PLOT_CELL_W = 9.0      # ширина одной ячейки, дюймов, для осей 16 пт
PLOT_CELL_H = 6.0      # высота одной ячейки, дюймов


def select_rh_variants(results, values=None, *, ranks=None):
    """Use the per-period choice, with the ranked default and legacy candidate support."""
    from rh_display import dirty_above_clean, power_bounds
    groups = {}
    for result in results:
        groups.setdefault(result["period"], []).append(result)
    selected = []
    for period, candidates in groups.items():
        rank = (ranks or {}).get(period)
        chosen = next((row for row in candidates if row["rank"] == rank), None)
        if chosen is None:
            chosen = candidates[0]
            if "preferred" not in chosen:
                chosen = next((row for row in candidates
                               if dirty_above_clean(row, power_bounds(values, row))), chosen)
        selected.append(chosen)
    return selected


def plot_selected_windows(df, results, show=True):

    from rh_display import window_points, power_bounds, dirty_above_clean, parallel_state_arrows
    results = select_rh_variants(results, df)

    if not results:
        print("Нет найденных результатов.")
        return None

    n = len(results)
    ncols = min(PLOT_COLS, n)
    nrows = int(np.ceil(n / ncols))

    print(
        f"Построение графиков: "
        f"{len(results)} вариантов одной картинкой "
        f"({nrows}x{ncols})"
    )

    fig, axes = plt.subplots(
        nrows,
        ncols,
        figsize=(PLOT_CELL_W * ncols, PLOT_CELL_H * nrows),
        squeeze=False
    )

    flat_axes = axes.ravel()
    annotations = []

    for position, result in enumerate(results):

        ax = flat_axes[position]

        period = result["period"]
        rank = result["rank"]

        # ====================================================
        # ДАННЫЕ ОКОН
        # ====================================================

        start_begin = result["start_window_begin"]
        start_end = result["start_window_end"]

        end_begin = result["end_window_begin"]
        end_end = result["end_window_end"]

        start_data = window_points(df, result, 'start')
        end_data = window_points(df, result, 'end')

        if start_data.empty or end_data.empty:
            print(
                f"Период {period}, вариант {rank}: "
                f"данные не найдены"
            )
            ax.axis("off")
            continue
        if 'candidate_count' not in result and not dirty_above_clean(result, power_bounds(df, result)):
            print(f"РХ, период {period}: среди переданных кандидатов END не ниже START "
                  "на всём участке не найдено; показан первый кандидат.")

        # ====================================================
        # КОЭФФИЦИЕНТЫ РЕГРЕССИИ
        # ====================================================

        k_start = result["k_start"]
        b_start = result["b_start"]

        k_end = result["k_end"]
        b_end = result["b_end"]

        # ====================================================
        # ТОЧКИ
        # ====================================================

        ax.scatter(
            start_data["power"],
            start_data["fuel"],
            s=14,
            alpha=0.65,
            color="#4472C4", label="Условно-чистая"
        )

        ax.scatter(
            end_data["power"],
            end_data["fuel"],
            s=14,
            alpha=0.65,
            color="#C00000", label="Условно-загрязнённая"
        )

        # ====================================================
        # РЕГРЕССИИ
        # ====================================================

        all_power = pd.concat([
            start_data["power"],
            end_data["power"]
        ])

        x_line = np.linspace(
            all_power.min(),
            all_power.max(),
            100
        )

        ax.plot(
            x_line,
            k_start * x_line + b_start,
            linewidth=1.4,
            color="#4472C4", label="_Регрессия START"
        )

        ax.plot(
            x_line,
            k_end * x_line + b_end,
            linewidth=1.4,
            color="#C00000", label="_Регрессия END"
        )

        # ====================================================
        # РУЧНОЙ / АВТОМАТИЧЕСКИЙ МАСШТАБ
        #
        # None в Y_LIMITS / X_LIMITS = matplotlib сам
        # подбирает масштаб. Чтобы задать вручную, впиши в
        # словарь кортеж (мин, макс), например: 1: (70, 78).
        # ====================================================

        if Y_LIMITS.get(period) is not None:

            ax.set_ylim(
                Y_LIMITS[period][0],
                Y_LIMITS[period][1]
            )

        if X_LIMITS.get(period) is not None:

            ax.set_xlim(
                X_LIMITS[period][0],
                X_LIMITS[period][1]
            )

        # ====================================================
        # ПОДПИСИ
        # ====================================================

        ax.set_xlabel("Приведённая мощность, МВт", fontsize=16)
        ax.set_ylabel("Приведённый расход газа, нм³/ч", fontsize=16)

        ax.set_title(
            f"Период {period} — расходная характеристика, вариант №{result.get('variant_number', rank)}",
            fontsize=10
        )

        # ====================================================
        # ИНФОРМАЦИЯ
        # ====================================================

        boxes = {}
        for prefix, x, y, title, date, k, b, color in (
            ('end', .03, .95, "Условно-загрязнённое", end_begin, k_end, b_end, "#C00000"),
            ('start', .42, .24, "Условно-чистое", start_begin, k_start, b_start, "#4472C4"),
        ):
            text = f"{title} состояние {date:%d.%m.%Y}\n{rh_equation('B', k, b)}"
            boxes[prefix] = ax.text(x, y, text,
                transform=ax.transAxes, va="top", fontsize=10,
                bbox=dict(boxstyle="square,pad=0.3", facecolor="white", edgecolor=color))
        annotations.append((ax, result, boxes, (float(all_power.min()), float(all_power.max()))))

        ax.grid(
            True,
            alpha=0.25
        )

        ax.tick_params(labelsize=16)
        ax.legend(fontsize=16, loc="lower right")

    # ========================================================
    # ГАСИМ НЕИСПОЛЬЗОВАННЫЕ ЯЧЕЙКИ СЕТКИ
    # ========================================================

    for ax in flat_axes[n:]:
        ax.axis("off")

    apply_figure_font(fig)
    fig.tight_layout()
    fig.canvas.draw()
    renderer = fig.canvas.get_renderer()
    for ax, result, boxes, bounds in annotations:
        starts = {}
        for prefix, text in boxes.items():
            frame = text.get_bbox_patch().get_window_extent(renderer)
            edge = (frame.y0 if prefix == 'end' else frame.y1)
            starts[prefix] = tuple(ax.transAxes.inverted().transform(((frame.x0 + frame.x1) / 2, edge)))
        arrows = parallel_state_arrows(result, ax.get_xlim(), ax.get_ylim(), starts, bounds)
        for prefix, color in (('end', '#C00000'), ('start', '#4472C4')):
            beginning, target = arrows[prefix]
            arrow = ax.annotate('', xy=target, xytext=beginning,
                arrowprops=dict(arrowstyle='-|>', mutation_scale=18, color=color, lw=1.2,
                                shrinkA=0, shrinkB=0, connectionstyle='arc3,rad=0'))
            arrow.set_in_layout(False)
    if show:
        maximize_window()
    if show:
        plt.show()

    return fig


if __name__ == "__main__":
    apply_cli_overrides()
    main(
        periods_only="--periods-only" in sys.argv,
        show_plots=True,
    )

