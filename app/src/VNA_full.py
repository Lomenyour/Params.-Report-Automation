import heapq
import re
import sys

import pandas as pd
import numpy as np
import matplotlib.pyplot as plt
from pathlib import Path

from CoolProp.CoolProp import PropsSI
from chart_text import apply_figure_font

# Разбивка на периоды — общая логика, живёт в scr/periods.py.
import periods as periods_mod
from periods import (
    apply_period_summary,
    build_periods,
    make_periods_display_table,
    parse_periods_arg,
    print_period_overrides_template,
)
from data_loader import load_source_data, prepare_rh_data, prepare_vna_data
from vna_units import (VNA_PERCENT_MAX, valid_vna, vna_bin_counts, vna_interval_text,
                       vna_tenth_cells, vna_unit, vna_window_starts)


# Windows-консоль по умолчанию работает в cp1251 и падает на символах
# вроде 'φ' из заголовков Excel. Заменяем невыводимые символы,
# чтобы лог не ронял скрипт.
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
#     python scr/VNA_full.py --file "data\книга.xlsx" --sheet "Данные"
#
# Своего файла по умолчанию здесь НЕТ намеренно: иначе VNA_full
# и RH_raschet могли бы молча посчитать разные книги за один прогон.
# ============================================================

FILE_NAME = None

# Правило 0.2: читаем только первый лист — "Данные"
SHEET_NAME = "Данные"


def apply_cli_overrides():
    global FILE_NAME, SHEET_NAME

    arguments = sys.argv[1:]

    for index, argument in enumerate(arguments):
        if index + 1 >= len(arguments):
            continue
        if argument == "--file":
            FILE_NAME = Path(arguments[index + 1])
        elif argument == "--sheet":
            SHEET_NAME = arguments[index + 1]
        elif argument == "--periods":
            periods_mod.PERIOD_OVERRIDES = parse_periods_arg(arguments[index + 1])

    if FILE_NAME is None:
        raise SystemExit(
            "Не задана книга с данными.\n"
            "Запускай расчёт через центральный скрипт:\n"
            "    py scr/raschet.py\n"
            "либо передай путь явно:\n"
            "    py scr/VNA_full.py --file \"data\\книга.xlsx\""
        )


MAX_DELTA_T = 0.5      # °C
MAX_DELTA_P = 5.0      # мбар = 500 Па

# Поиск интервалов ВНА выполняется по сетке 0,1 в единицах канала. Ширина интервала
# меняется от 0,1° до 1,0°. Гистограмма ниже остаётся с шагом 1°:
# она нужна как обзор распределения и не участвует в выборе TOP-10.
VNA_INTERVAL_STEP = 0.1
VNA_MIN_INTERVAL_WIDTH = 0.1
VNA_MAX_INTERVAL_WIDTH = 1.0
MAX_DELTA_ETA = 0.8    # п.п.; в TOP-10 проходят только delta_eta < 0.8

TOP_INTERVALS = 10


# ============================================================
# ФУНКЦИЯ РАСЧЕТА КПД ГТУ
# ============================================================

def calculate_gtu_efficiency(power, fuel, gas_temperature, gas_pressure, q_lower):
    """Считает КПД ГТУ по формуле из книги Excel.

    power       — Nприв, МВт;
    fuel        — Bприв, нм³/ч;
    gas_temperature — температура газа, °C;
    gas_pressure — давление газа, МПа;
    q_lower     — Qнр, МДж/нм³.

    Энтальпия топлива рассчитывается для метана, как в текущей формуле книги:
    PropsSI("H", "T", Tгаз + 273.15, "P", Pгаз * 10^6, "HEOS::Methane").
    Ошибки и нулевой знаменатель повторяют поведение ЕСЛИОШИБКА(...;0).

    TODO: уточнить, должна ли формула Excel использовать только пару
    0.9631/Methane или полный состав топливного газа из листа «Результаты».
    Если нужен полный состав, его надо передавать в CoolProp как смесь,
    предварительно проверив единицы и нормировку долей.
    """

    values = [power, fuel, gas_temperature, gas_pressure, q_lower]
    if any(pd.isna(value) for value in values):
        return 0.0

    try:
        power = float(power)
        fuel = float(fuel)
        gas_temperature = float(gas_temperature)
        gas_pressure = float(gas_pressure)
        q_lower = float(q_lower)

        enthalpy = PropsSI(
            "H",
            "T", gas_temperature + 273.15,
            "P", gas_pressure * 1e6,
            "HEOS::Methane",
        ) / 1000.0

        denominator = fuel * q_lower / 3600.0 + enthalpy / 1000.0
        if not np.isfinite(denominator) or denominator == 0:
            return 0.0

        eta = power * 100.0 / denominator
        return float(eta) if np.isfinite(eta) else 0.0
    except (TypeError, ValueError, OverflowError):
        return 0.0


def add_gtu_efficiency(data):
    """Добавляет рассчитанный КПД ГТУ к строкам ВНА."""

    result = data.copy()
    result["eta_gtu"] = [
        calculate_gtu_efficiency(
            row.power,
            row.fuel,
            getattr(row, "gas_temperature", np.nan),
            getattr(row, "gas_pressure", np.nan),
            getattr(row, "q_lower", np.nan),
        )
        for row in result.itertuples(index=False)
    ]
    if result.attrs.get('workbook_gas'):
        # A workbook without an official passport may lack a usable input.
        # The legacy zero placeholder cannot be used as a regression sample.
        unavailable=(result['eta_gtu'] == 0) & result['power'].ne(0)
        for key in ('fuel', 'gas_temperature', 'gas_pressure', 'q_lower'):
            unavailable |= (~np.isfinite(result[key])) if key in result else True
        result.loc[unavailable, 'eta_gtu'] = np.nan
    return result


# ============================================================
# ЗАГРУЗКА И ЗАПУСК РАСЧЁТА
# ============================================================

def load_data(file_path, sheet_name="Данные"):
    """Загружает и подготавливает данные ВНА через общий загрузчик."""
    return prepare_vna_data(load_source_data(file_path, sheet_name))


def run_vna(data, show_plots=True, *, period_source=None):
    """Считает ВНА по уже загруженному DataFrame."""
    data = add_gtu_efficiency(data)
    if period_source is None:
        df, periods_df = build_periods(data)
    else:
        _, periods_df = build_periods(period_source)
        df = apply_period_summary(data, periods_df)

    print()
    print("=" * 80)
    print("ПЕРИОДЫ РАБОТЫ ГТУ")
    print("=" * 80)

    if periods_df.empty:
        print("  Периоды не найдены.")
    else:
        print(make_periods_display_table(periods_df).to_string(index=False))

    print("=" * 80)
    print_period_overrides_template(periods_df, periods_mod.PERIOD_OVERRIDES)

    results = []
    figures = []
    for row in periods_df.itertuples(index=False):
        period_number = int(row.period)
        period_df = df[df["period"] == period_number].copy()
        if period_df.empty:
            print(f"Период {period_number}: нет данных — пропуск.")
            continue
        result_df, figure = analyze_period(
            period_df,
            period_number,
            show_plot=show_plots,
        )
        if figure is not None:
            figures.append(figure)
        if result_df is not None and not result_df.empty:
            result_df.attrs["period_number"] = period_number
            results.append(result_df)

    return df, periods_df, results, figures


def _build_pair_result(dates, temperatures, pressures,
                       vna_values, tkk_values, pi_k_values, eta_values, i, j):
    """Формирует результат для уже найденной допустимой пары точек."""

    date1 = pd.Timestamp(dates[i])
    date2 = pd.Timestamp(dates[j])

    t1 = temperatures[i]
    p1 = pressures[i]
    vna1 = vna_values[i]
    tkk1 = tkk_values[i]
    pi_k1 = pi_k_values[i]

    t2 = temperatures[j]
    p2 = pressures[j]
    vna2 = vna_values[j]
    tkk2 = tkk_values[j]
    pi_k2 = pi_k_values[j]

    delta_t = abs(t2 - t1)
    delta_p = abs(p2 - p1)
    delta_days = (date2 - date1).total_seconds() / 86400

    eta1, eta2 = eta_values[i], eta_values[j]

    return {
        "date_1": date1,
        "t_1": t1,
        "p_1": p1,
        "vna_1": vna1,
        "tkk_1": tkk1,
        "pi_k_1": pi_k1,
        "eta_1": eta1,
        "date_2": date2,
        "t_2": t2,
        "p_2": p2,
        "vna_2": vna2,
        "tkk_2": tkk2,
        "pi_k_2": pi_k2,
        "eta_2": eta2,
        "delta_t": delta_t,
        "delta_p": delta_p,
        "delta_days": delta_days,
        "delta_eta": abs(eta2 - eta1),
    }


def _find_flexible_vna_intervals(df):
    """Находит пары для всех окон ВНА на сетке 0,1 в единицах канала.

    Окна имеют ширину от 0,1 до 1,0 в той же единице. Для каждого окна сохраняется
    наиболее удалённая по времени допустимая пара. Перекрывающиеся окна
    с разными наборами строк сохраняются, а полностью эквивалентные окна
    объединяются.

    Поиск пар выполняется одним проходом для каждой ширины окна. При
    сдвиге окна старые пары удаляются лениво из max-heap, а для новой
    точки добавляются только пары с крайними по времени совместимыми
    точками. Этого достаточно для максимальной разницы дат и не требует
    повторного полного O(n²) поиска для каждого из тысяч окон.
    """

    unit = vna_unit(df)
    interval_df = df.loc[valid_vna(df["vna"], unit, percent_max=100, include_upper=False)].sort_values("date").reset_index(drop=True)

    dates = interval_df["date"].to_numpy(dtype="datetime64[ns]")
    date_ns = dates.astype("int64")
    temperatures = interval_df["t"].to_numpy(dtype=float)
    pressures = interval_df["p"].to_numpy(dtype=float)
    vna_values = interval_df["vna"].to_numpy(dtype=float)
    tkk_values = interval_df["tkk"].to_numpy(dtype=float)
    pi_k_values = interval_df["pi_k"].to_numpy(dtype=float)
    eta_values = pd.to_numeric(
        interval_df["eta_compressor"], errors="coerce",
    ).to_numpy(dtype=float)

    if len(interval_df) < 2:
        return []

    # Каждая точка попадает в ячейку шириной 0,1. Правая граница
    # интервала открыта, как и в прежнем поиске по гистограмме.
    # Decimal edges must match the actual [lower, upper) graph selection.
    # floor(86.1 / 0.1) may otherwise put 86.1 into the excluded right edge.
    groups = {}
    for index, cell in enumerate(vna_tenth_cells(vna_values, unit)):
        groups.setdefault(int(cell), []).append(index)
    # Несколько разных границ могут выбрать один и тот же набор строк,
    # если между ними нет измерений. Храним только один представитель
    # каждого набора; при совпадении оставляем самое узкое окно.
    unique_candidates = {}

    for width_cells in range(
        int(round(VNA_MIN_INTERVAL_WIDTH / VNA_INTERVAL_STEP)),
        int(round(VNA_MAX_INTERVAL_WIDTH / VNA_INTERVAL_STEP)) + 1,
    ):
        active_flags = np.zeros(len(interval_df), dtype=bool)
        active_lists = {}
        pair_heap = []
        active_count = 0

        def push_best_pair(anchor):
            if not np.isfinite(eta_values[anchor]):
                return
            parts = [active_lists[cell] for cell in range(
                current_start, current_start + width_cells,
            ) if cell in active_lists]
            if not parts:
                return
            others = np.asarray([index for part in parts for index in part], dtype=int)
            valid = (
                (others != anchor)
                & (np.round(np.abs(temperatures[others] - temperatures[anchor]), 12) <= MAX_DELTA_T)
                & (np.round(np.abs(pressures[others] - pressures[anchor]), 12) <= MAX_DELTA_P)
                & np.isfinite(eta_values[others])
                # Числа вида 80,8 − 80 не должны обходить строгую границу
                # 0,8 из-за погрешности двоичного представления float.
                & (np.round(np.abs(eta_values[others] - eta_values[anchor]), 12) < MAX_DELTA_ETA)
            )
            compatible = others[valid]
            if not compatible.size:
                return
            extremes = {
                int(compatible[np.argmin(date_ns[compatible])]),
                int(compatible[np.argmax(date_ns[compatible])]),
            }
            candidates = []
            for other in extremes:
                left, right = sorted((int(anchor), other))
                candidates.append((-int(date_ns[right] - date_ns[left]), left, right, int(anchor)))
            heapq.heappush(pair_heap, min(candidates))

        def add_cell(cell):
            nonlocal active_count

            for new_index in groups.get(cell, ()):
                push_best_pair(int(new_index))
                active_flags[new_index] = True
                active_lists.setdefault(cell, []).append(int(new_index))
                active_count += 1

        previous_start = None
        for current_start in vna_window_starts(groups, width_cells, unit):
            if previous_start is None or current_start != previous_start + 1:
                # A skipped window is empty, so no previous row can still be active.
                active_flags.fill(False)
                active_lists.clear()
                pair_heap.clear()
                active_count = 0
                for cell in range(current_start, current_start + width_cells):
                    add_cell(cell)
            else:
                # В предыдущей позиции окна уже были подготовлены все
                # точки, кроме входящей справа ячейки. Здесь меняем окно
                # на одну десятую и добавляем эту ячейку в его контексте.
                leaving_cell = current_start - 1
                leaving_indices = active_lists.pop(leaving_cell, [])
                if leaving_indices:
                    active_flags[leaving_indices] = False
                    active_count -= len(leaving_indices)
                add_cell(current_start + width_cells - 1)

            previous_start = current_start
            # Сначала убираем из heap пары, у которых хотя бы одна точка
            # уже вышла за левую границу окна.
            while pair_heap and (
                not active_flags[pair_heap[0][1]]
                or not active_flags[pair_heap[0][2]]
            ):
                _, left, right, anchor = heapq.heappop(pair_heap)
                if active_flags[anchor]:
                    # Партнёр вышел из окна: восстанавливаем следующую
                    # допустимую пару для оставшейся точки, а не теряем её.
                    push_best_pair(anchor)

            if pair_heap:
                _, best_i, best_j, _ = pair_heap[0]
                start_value = current_start / 10
                end_value = (current_start + width_cells) / 10
                pair = _build_pair_result(
                    dates,
                    temperatures,
                    pressures,
                    vna_values,
                    tkk_values,
                    pi_k_values,
                    eta_values,
                    best_i,
                    best_j,
                )
                pair.update({
                    "vna_from": start_value,
                    "vna_to": end_value,
                    "vna_interval": vna_interval_text(start_value, end_value, unit),
                    "count": int(active_count),
                    "share_percent": active_count / len(df) * 100,
                })
                row_signature = tuple(np.flatnonzero(active_flags).tolist())
                candidate_key = (width_cells, current_start)
                previous = unique_candidates.get(row_signature)
                if previous is None or candidate_key < previous[0]:
                    unique_candidates[row_signature] = (candidate_key, pair)

    return [pair for _, pair in unique_candidates.values()]


def analyze_period(df, period_number, show_plot=True):
    """Считает распределение и гибкие интервалы ВНА внутри периода."""

    print()
    print("ДЕГРАДАЦИЯ")
    print("#" * 80)
    print(
        f"### ПЕРИОД {period_number}: "
        f"{df['date'].min():%d-%m-%Y %H:%M} .. "
        f"{df['date'].max():%d-%m-%Y %H:%M} "
        f"({len(df)} записей)"
    )
    print("#" * 80)

    unit = vna_unit(df)
    df = df.loc[valid_vna(df["vna"], unit)].copy()
    if df.empty:
        raise ValueError("Нет корректных данных.")

    print()
    print("=" * 80)
    print("ИСХОДНЫЕ ДАННЫЕ")
    print("=" * 80)
    print(f"Количество строк: {len(df)}")
    print(f"Минимум VNA: {df['vna'].min():.3f}")
    print(f"Максимум VNA: {df['vna'].max():.3f}")

    # Обзорная гистограмма строится с шагом 1 в единице ВНА.
    starts, counts = vna_bin_counts(df["vna"], unit)
    distribution = pd.DataFrame({
        "vna_from": starts,
        "vna_to": starts + 1,
        "count": counts,
    })
    distribution["interval"] = (
        distribution["vna_from"].astype(int).astype(str)
        + "-"
        + distribution["vna_to"].astype(int).astype(str)
    )
    distribution["share_percent"] = (
        distribution["count"] / distribution["count"].sum() * 100
    )

    figure = plt.figure(figsize=(14, 7))
    bars = plt.bar(
        distribution["vna_from"],
        distribution["count"],
        width=1,
        align="edge",
        edgecolor="black",
    )
    figure._vna_histogram = (period_number, unit, int(distribution["count"].sum()), bars.patches)
    plt.xlabel(f"VNA, {unit}")
    plt.ylabel("Количество измерений")
    plt.title("Распределение времени работы ГТУ по положению VNA")
    if unit == "%":
        plt.xticks(np.arange(0, VNA_PERCENT_MAX + 1, 5))
    plt.grid(axis="y", alpha=0.3)
    apply_figure_font(figure)
    plt.tight_layout()
    if show_plot:
        plt.show()

    candidates = _distance_candidates(df, unit)
    print(
        f"Поиск пар TOP-10: Δt ≤ {MAX_DELTA_T:g} °C, "
        f"Δp ≤ {MAX_DELTA_P:g} мбар, Δη < {MAX_DELTA_ETA:g} п.п.; "
        f"найдено {len(candidates)} различных выборок ВНА"
    )

    result_df = _rank_vna_intervals(candidates, unit)
    if result_df.empty:
        print()
        print("TOP-10 ИНТЕРВАЛОВ VNA ПО МАКСИМАЛЬНОМУ РАССТОЯНИЮ")
        print("Подходящих пар точек не найдено.")
        return result_df, figure

    print()
    print("=" * 100)
    print("TOP-10 ИНТЕРВАЛОВ VNA ПО МАКСИМАЛЬНОМУ РАССТОЯНИЮ")
    print("=" * 100)
    print(
        result_df[
            ["rank", "vna_interval", "count", "share_percent", "delta_days"]
        ].to_string(index=False)
    )
    display_df = result_df.drop(columns=["share_percent"]).copy()
    for column in ["date_1", "date_2"]:
        display_df[column] = pd.to_datetime(display_df[column]).dt.strftime(
            "%d-%m-%Y %H:%M"
        )

    # Разделители группируют метаданные, точку 1, точку 2 и дельты.
    display_df.insert(3, "│₁", "│")
    display_df.insert(display_df.columns.get_loc("eta_1") + 1, "║", "║")
    display_df.insert(display_df.columns.get_loc("eta_2") + 1, "│₂", "│")

    print()
    print("=" * 160)
    print("ИТОГОВАЯ ТАБЛИЦА ПО TOP-10 ИНТЕРВАЛАМ VNA")
    print("=" * 160)
    print(display_df.to_string(index=False))
    return result_df, figure


def _distance_candidates(values, unit):
    accepted = values.loc[valid_vna(values["vna"], unit, percent_max=100)]
    return _find_flexible_vna_intervals(accepted)


def _rank_vna_intervals(candidates, unit):
    result_df = pd.DataFrame(candidates)
    result_df.attrs["vna_unit"] = unit
    if result_df.empty:
        return result_df
    result_df = result_df.drop(columns=["vna_from", "vna_to"])
    result_df = result_df.sort_values(
        by=["delta_days", "count", "delta_eta"],
        ascending=[False, False, True],
    )
    # Разные окна могут дать одну длительность. Отбор выполняется до
    # ограничения TOP-10, на точности итоговой таблицы; порядок прежний.
    result_df = result_df.loc[
        ~result_df["delta_days"].round(3).duplicated()
    ].head(TOP_INTERVALS).reset_index(drop=True)
    result_df.insert(0, "rank", np.arange(1, len(result_df) + 1))

    # Сохраняем прежний состав и порядок полей итоговой таблицы.
    result_df = result_df[
        [
            "rank",
            "vna_interval",
            "count",
            "share_percent",
            "date_1",
            "t_1",
            "p_1",
            "vna_1",
            "tkk_1",
            "pi_k_1",
            "eta_1",
            "date_2",
            "t_2",
            "p_2",
            "vna_2",
            "tkk_2",
            "pi_k_2",
            "eta_2",
            "delta_t",
            "delta_p",
            "delta_days",
            "delta_eta",
        ]
    ]

    # Округляем только числовые столбцы. Даты и timedelta округлять через
    # DataFrame.round нельзя: pandas выдаёт предупреждение.
    numeric_columns = result_df.select_dtypes(include="number").columns
    result_df[numeric_columns] = result_df[numeric_columns].round(3)

    return result_df


def calculate_distance_top10(values, periods):
    """Use algorithm 1 on the accepted periods without drawing VNA distributions."""
    tables = []
    unit = vna_unit(values)
    for period in periods.itertuples(index=False):
        part = values.loc[values["period"].eq(period.period)]
        table = _rank_vna_intervals(_distance_candidates(part, unit), unit)
        table.attrs["period_number"] = int(period.period)
        tables.append(table)
    return tables


# ============================================================
# ПРОГОН ПО КАЖДОМУ ПЕРИОДУ
# ============================================================

def main(file_path=None, sheet_name="Данные", data=None, *, period_source=None):
    if data is None:
        if file_path is None:
            raise ValueError("Не задан файл данных для ВНА.")
        source = load_source_data(file_path, sheet_name)
        data = prepare_vna_data(source)
        if period_source is None:
            period_source = prepare_rh_data(source)
    return run_vna(data, period_source=period_source)


if __name__ == "__main__":
    apply_cli_overrides()
    main(FILE_NAME, SHEET_NAME)
