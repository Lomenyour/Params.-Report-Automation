"""Снимок проверяемого расчёта для последующего ручного экспорта."""
from __future__ import annotations

import copy
from dataclasses import dataclass, field, replace
from pathlib import Path
from numbers import Integral
from typing import Any, TYPE_CHECKING

from economics import ANNUALIZE_QUALIFIED
from fuel_selection import AnalysisSelection
from rh_display import RHDisplay

if TYPE_CHECKING:
    import pandas as pd
    from data_assembly import AssembledData
    from economics import LocalEconomicsThresholds
    from pressure_chart import PressureChartData
    from result_export import DataSheetValues
    from station_profiles import StationTariffs
    from vna_regression import VNARegressionChoice


@dataclass(frozen=True)
class CalculationSnapshot:
    data: AssembledData | DataSheetValues
    sections: list[tuple[str, pd.DataFrame | None]]
    pressure_chart: PressureChartData
    report_data: dict[str, Any]
    input_files: tuple[Path, ...]
    filename_stem: str
    correction_sheet: Any = None
    gas_passport: Any = None
    correction_profile: Any = None
    book_profile: Any = None
    tariffs_station_id: str = ''
    station_tariffs: StationTariffs | None = None
    vna_section_slots: tuple = ()
    vna_regression_summary: pd.DataFrame | None = None
    vna_regression_choices: dict[int, VNARegressionChoice] = field(default_factory=dict)
    regression_date_column: str | None = None
    automatic_economics_thresholds: dict[int, LocalEconomicsThresholds] = field(default_factory=dict)
    local_economics_thresholds: dict[int, LocalEconomicsThresholds] = field(default_factory=dict)
    analysis_selection: AnalysisSelection = field(default_factory=AnalysisSelection)
    annualization_mode: str = ANNUALIZE_QUALIFIED

    def with_tariffs(self, tariffs: StationTariffs) -> CalculationSnapshot:
        """Update monetary results with the selection and loss columns already accepted."""
        import numpy as np
        from reporting import update_economics_report
        from vna_regression import resolve_vna_regression_windows

        chart = self.pressure_chart
        if chart is None or chart.rh_values is None or self.station_tariffs is None:
            raise ValueError("Сначала выполните расчёт экономики.")
        if tariffs == self.station_tariffs:
            return self
        windows = resolve_vna_regression_windows(chart.rh_values, chart.periods, self.vna_regression_choices)
        economics = self._calculate_economics(tariffs, chart.degradation_deltas, windows, chart.degradation_filters)
        table = economics["table"]
        if np.isinf(table.filter(regex=r", руб$").to_numpy(dtype=float)).any():
            raise ValueError("Издержки выходят за числовой диапазон. Проверьте тарифы.")
        return replace(self, station_tariffs=tariffs,
                       sections=[(key, table if key == "Экономика" else result) for key, result in self.sections],
                       report_data=update_economics_report(self.report_data, economics))

    def with_annualization_mode(self, mode: str) -> CalculationSnapshot:
        from reporting import update_economics_report
        from vna_regression import resolve_vna_regression_windows

        if mode == self.annualization_mode:
            return self
        chart = self.pressure_chart
        if chart is None or chart.rh_values is None or self.station_tariffs is None:
            raise ValueError("Сначала выполните расчёт экономики.")
        windows = resolve_vna_regression_windows(chart.rh_values, chart.periods, self.vna_regression_choices)
        economics = self._calculate_economics(self.station_tariffs, chart.degradation_deltas,
                                              windows, chart.degradation_filters, annualization_mode=mode)
        return replace(self, annualization_mode=mode,
                       sections=[(key, economics["table"] if key == "Экономика" else result)
                                 for key, result in self.sections],
                       report_data=update_economics_report(self.report_data, economics))

    def with_local_economics_thresholds(self, thresholds: dict[int, LocalEconomicsThresholds]) -> CalculationSnapshot:
        """Recalculate loss rows and economic exports for the current periods."""
        from reporting import update_economics_report
        from vna_regression import resolve_vna_regression_windows

        chart = self.pressure_chart
        if chart is None or chart.rh_values is None or self.station_tariffs is None or self.regression_date_column is None:
            raise ValueError("Сначала выполните расчёт экономики.")
        thresholds = {number: values for number, values in thresholds.items()
                      if values.active}
        if thresholds == self.local_economics_thresholds:
            return self
        windows = resolve_vna_regression_windows(chart.rh_values, chart.periods, self.vna_regression_choices)
        economics = self._calculate_economics(self.station_tariffs, chart.degradation_deltas,
                                              windows, chart.degradation_filters, local_thresholds=thresholds)
        return replace(self, data=self._data_with_economic_result(economics),
                       sections=[(key, economics["table"] if key == "Экономика" else result)
                                 for key, result in self.sections],
                       report_data=update_economics_report(self.report_data, economics),
                       automatic_economics_thresholds=economics["automatic_thresholds"],
                       local_economics_thresholds=thresholds)

    def with_vna_regressions(self, choices: dict[int, VNARegressionChoice]) -> CalculationSnapshot:
        return self._with_regression_selection(choices, getattr(self.pressure_chart, "degradation_filters", ()))

    def with_analysis_selection(self, selection: AnalysisSelection) -> CalculationSnapshot:
        return self._with_regression_selection(
            self.vna_regression_choices, getattr(self.pressure_chart, "degradation_filters", ()),
            analysis=selection)

    def with_rh_display(self, period, rank, *, prefix=None, bounds=None, fit=None) -> CalculationSnapshot:
        from rh_display import refit_rh_line

        chart = self.pressure_chart
        if type(period) is not int or type(rank) is not int or chart is None:
            raise ValueError("Выберите рассчитанный вариант РХ.")
        result = next((row for row in chart.rh_results or ()
                       if row["period"] == period and row["rank"] == rank), None)
        if result is None:
            raise ValueError("Выберите рассчитанный вариант РХ.")
        display = (chart.rh_display.updated(period, rank, prefix, bounds) if fit is None
                   else refit_rh_line(chart.rh_values, result, chart.rh_display, prefix, fit))
        if display == chart.rh_display:
            return self
        return replace(self, pressure_chart=replace(chart, rh_display=display))

    def with_degradation_filter(self, period, metric, bounds) -> CalculationSnapshot:
        from degradation_chart import prepare_degradation_plot
        from degradation_filters import update_filter
        from vna_regression import VNARegressionChoice
        from vna_units import vna_unit

        chart = self.pressure_chart
        if type(period) is not int or chart is None or period not in set(chart.periods["period"]):
            raise ValueError("Выберите принятый период расчёта.")
        if metric == "vna":
            choices = dict(self.vna_regression_choices)
            if bounds is None:
                choices.pop(period, None)
            else:
                choices[period] = VNARegressionChoice("range", *bounds, unit=vna_unit(chart.rh_values))
            return self.with_vna_regressions(choices)
        points = None
        if bounds is not None:
            period_rows = chart.periods.loc[chart.periods["period"].eq(period)]
            plot = prepare_degradation_plot(chart.degradation_values, period_rows,
                                            chart.degradation_deltas, include_original=True)
            if plot is None:
                raise ValueError("В выбранном режиме ВНА нет точек для фильтра.")
            points = plot.original_points
        filters = update_filter(chart.degradation_filters, points, period, metric, bounds)
        return self._with_regression_selection(self.vna_regression_choices, filters)

    def _with_regression_selection(self, choices, filters, *, analysis=None) -> CalculationSnapshot:
        """Update every output from one accepted selection, retaining the input measurements."""
        import pandas as pd
        from reporting import update_regression_report
        from RH_raschet import build_boundary_delta_table, calculate_nominal_hours, calculate_rh_windows
        from degradation_chart import DATA_COLUMNS
        from degradation_filters import quality_values
        from vna_regression import REGRESSION_SECTION, resolve_vna_regression_windows, vna_regression_summary

        chart = self.pressure_chart
        tariffs = self.station_tariffs
        if (chart is None or chart.rh_values is None or chart.degradation_values is None or
                tariffs is None or self.regression_date_column is None):
            raise ValueError("Сначала выполните расчёт с принятыми периодами.")
        analysis = self.analysis_selection if analysis is None else analysis
        if (analysis.fuel.active or analysis.hourly) and "fuel_flow" not in chart.rh_values:
            raise ValueError("Назначьте измеренный расход топлива B в маппинге основной книги.")
        if analysis.hourly and "power_n" not in chart.rh_values:
            raise ValueError("Для часовых пар назначьте измеренную мощность N.")
        windows = resolve_vna_regression_windows(chart.rh_values, chart.periods, choices)
        choices = {number: choice for number, choice in choices.items() if choice.mode != "auto"}
        if (choices == self.vna_regression_choices and filters == chart.degradation_filters and
                analysis == self.analysis_selection):
            return self

        chart_windows = windows
        if analysis.fuel.dates.active and choices:
            chart_values = chart.rh_values.loc[analysis.fuel.dates.select(chart.rh_values["date"])]
            chart_windows = resolve_vna_regression_windows(chart_values, chart.periods, choices)
        delta = build_boundary_delta_table(chart.rh_values, chart.periods,
                                           chart.degradation_values, vna_windows=chart_windows, filters=filters,
                                           fuel_filter=analysis.fuel)
        economics = self._calculate_economics(tariffs, delta, windows, filters, analysis=analysis)
        summary = vna_regression_summary(chart.periods, delta, economics, choices)
        data = self._data_with_economic_result(economics)
        updated_tables = {"Дельты по регрессиям": delta, "Экономика": economics["table"],
                          REGRESSION_SECTION: summary}
        old_power = {band.period: band.dates for band in chart.degradation_filters
                     if band.metric == "power" and band.dates}
        new_power = {band.period: band.dates for band in filters if band.metric == "power" and band.dates}
        rh_results, nominal = chart.rh_results, None
        if old_power != new_power or analysis != self.analysis_selection:
            rh_data = chart.rh_values.copy()
            for period, records in chart.rh_values.groupby("period"):
                rh_data.loc[records.index, "power"] = quality_values(records, period, "power", filters)
            rh_results, _ = calculate_rh_windows(rh_data, selection=analysis)
        if old_power != new_power:
            nominal = calculate_nominal_hours(rh_data)
            updated_tables["Наработка и пороги"] = pd.DataFrame([{
                "Порог Nприв, МВт": nominal["power_threshold"],
                "Часы Nприв выше порога": nominal["power_hours"],
                "Часы ВНА выше 80 %": nominal["vna_hours"],
            }])
        filter_section = "Ручные исключения из расчёта"
        analysis_section = "Отбор расхода и РХ"
        sections = [(key, updated_tables.get(key, table)) for key, table in self.sections
                    if key not in (filter_section, analysis_section)]
        if filters:
            labels = dict(DATA_COLUMNS)
            sections.append((filter_section, pd.DataFrame([
                {"Период": band.period, "Показатель": labels[band.metric],
                 "Текущая нижняя граница": band.lower, "Текущая верхняя граница": band.upper,
                 "Исключённый замер": date.strftime("%d.%m.%Y %H:%M:%S") if date is not None else "—"}
                for band in filters for date in (sorted(band.dates) or [None])
            ])))
        report_data = update_regression_report(self.report_data, delta, economics, nominal_hours=nominal)
        if analysis.active:
            description = analysis.description(chart.rh_values.attrs.get('fuel_flow_unit', ''))
            sections.append((analysis_section, pd.DataFrame(description.items(), columns=['Условие', 'Значение'])))
            report_data['analysis_selection'] = description
        else:
            report_data.pop('analysis_selection', None)
        return replace(
            self, data=data, sections=sections,
            pressure_chart=replace(chart, degradation_deltas=delta, degradation_filters=filters,
                                   rh_results=rh_results,
                                   rh_display=chart.rh_display if rh_results is chart.rh_results else RHDisplay()),
            report_data=report_data,
            vna_regression_summary=summary, vna_regression_choices=choices,
            automatic_economics_thresholds=economics["automatic_thresholds"],
            analysis_selection=analysis,
        )

    def _data_with_economic_result(self, economics):
        from data_assembly import AssembledData, apply_economic_columns

        data = replace(self.data, values=self.data.values.copy())
        if isinstance(data, AssembledData):
            data.headers = dict(data.headers)
            apply_economic_columns(data, economics)
        else:
            data.apply_economic_result(economics, self.regression_date_column)
        return data

    def _calculate_economics(self, tariffs, delta, windows, filters, *, local_thresholds=None,
                             analysis=None, annualization_mode=None):
        from economics import calculate_economics
        from time_axis import book_date_location

        chart = self.pressure_chart
        return calculate_economics(
            chart.rh_values, chart.periods,
            gas_price_rub_per_m3=tariffs.gas_rub_per_nm3,
            electricity_price_rub_per_mwh=tariffs.electricity_rub_per_mwh,
            electricity_cost_rub_per_mwh=tariffs.electricity_cost_rub_per_mwh,
            vna_data=chart.degradation_values, delta_table=delta, vna_windows=windows, filters=filters,
            local_thresholds=self.local_economics_thresholds if local_thresholds is None else local_thresholds,
            analysis=self.analysis_selection if analysis is None else analysis,
            annualization_mode=self.annualization_mode if annualization_mode is None else annualization_mode,
            date_location=book_date_location(self.input_files[0] if self.input_files else None,
                                             self.regression_date_column),
        )

    def with_compressor_pair(self, period: int, rank: int) -> CalculationSnapshot:
        """A new export snapshot; analytical tables and TOP-10 stay untouched."""
        from compressor_degradation_chart import selected_compressor_pairs
        from reporting import _vna_top_context

        if any(isinstance(value, bool) or not isinstance(value, Integral) or value < 1
               for value in (period, rank)):
            raise ValueError("Период и номер пары должны быть положительными целыми числами.")
        chart = self.pressure_chart
        if chart is None:
            raise ValueError("Нет результатов расчёта компрессора.")
        choices = dict(chart.compressor_pair_ranks or {})
        choices[period] = rank
        selected = selected_compressor_pairs(chart.vna_top10, choices)
        current = selected_compressor_pairs(chart.vna_top10, chart.compressor_pair_ranks)
        if rank == int(current[period].get("rank", 1)):
            return self
        context = copy.deepcopy(self.report_data)
        for item in context.get("periods", []):
            if item.get("number") == period:
                # Keep the existing Word field name for template compatibility.
                item["vna_top1"] = _vna_top_context([selected[period]], context.get("vna_unit", "%"))
        algorithm = chart.compressor_algorithms.get(period, 1)
        by_algorithm = dict(chart.compressor_pair_ranks_by_algorithm or {})
        by_algorithm[algorithm] = {**by_algorithm.get(algorithm, {}), period: rank}
        return replace(self, pressure_chart=replace(chart, compressor_pair_ranks=choices,
                       compressor_pair_ranks_by_algorithm=by_algorithm),
                       report_data=context)

    def with_compressor_algorithm(self, period: int, algorithm: int, tables=None) -> CalculationSnapshot:
        """Select one period's TOP-10 method, using the cached candidates of each method."""
        if isinstance(algorithm, bool) or not isinstance(algorithm, Integral) or algorithm not in (1, 2):
            raise ValueError('Номер алгоритма должен быть 1 или 2.')
        chart = self.pressure_chart
        if (chart is None or chart.periods is None or isinstance(period, bool) or
                not isinstance(period, Integral) or period not in set(chart.periods.get("period", ()))):
            raise ValueError("Выберите принятый период расчёта.")
        period, algorithm = int(period), int(algorithm)
        if algorithm == chart.compressor_algorithms.get(period, 1) and tables is None:
            return self
        available = dict(chart.compressor_candidates)
        if tables is not None:
            available[algorithm] = tables
        if algorithm not in available:
            raise ValueError('Алгоритм 2 ещё не рассчитан.')
        algorithms = dict(chart.compressor_algorithms)
        if algorithm == 1:
            algorithms.pop(period, None)
        else:
            algorithms[period] = algorithm
        affected = {period}
        if tables is not None:
            affected.update(number for number in chart.periods["period"] if algorithms.get(number, 1) == algorithm)
        return self._with_compressor_candidates(chart, available, algorithms, affected)

    def with_compressor_vna(self, choices) -> CalculationSnapshot:
        from compressor_degradation_chart import compressor_tables_by_period
        from vna_density import calculate_density_top10
        from vna_regression import resolve_vna_regression_windows
        from VNA_full import calculate_distance_top10

        chart = self.pressure_chart
        if chart is None or chart.degradation_values is None or chart.periods is None:
            raise ValueError("Сначала выполните расчёт ТОП-10 ВНА.")
        reference = chart.rh_values if chart.rh_values is not None else chart.degradation_values
        windows = resolve_vna_regression_windows(reference, chart.periods, choices)
        choices = {number: choice for number, choice in choices.items() if choice.mode != "auto"}
        old = chart.compressor_vna_choices
        affected = {number for number in old.keys() | choices.keys() if old.get(number) != choices.get(number)}
        if not affected:
            return self
        source = chart.degradation_values
        keep = source["period"].notna()
        for number, window in windows.items():
            rows = source["period"].eq(number)
            keep.loc[rows] = False if window is None else window.select(source.loc[rows, "vna"])
        values = source.loc[keep].copy() if windows else source
        cached = chart.compressor_candidates
        available = {}
        changed_periods = chart.periods.loc[chart.periods["period"].isin(affected)]
        for method, calculate in ((1, calculate_distance_top10), (2, calculate_density_top10)):
            refreshed = calculate(values, changed_periods if method in cached else chart.periods)
            tables = compressor_tables_by_period(cached.get(method))
            tables.update(compressor_tables_by_period(refreshed))
            available[method] = [tables[number] for number in chart.periods["period"] if number in tables]
        updated = replace(chart, compressor_vna_choices=choices, compressor_vna_windows=windows,
                          compressor_values=values if windows else None)
        return self._with_compressor_candidates(updated, available, chart.compressor_algorithms,
                                                affected, reset_ranks=True)

    def _with_compressor_candidates(self, chart, available, algorithms, affected, *, reset_ranks=False):
        from compressor_degradation_chart import compressor_tables_by_period, selected_compressor_pairs
        from reporting import _vna_top_context
        from result_export import compressor_result_table

        remembered = {number: dict(ranks)
                      for number, ranks in (chart.compressor_pair_ranks_by_algorithm or {}).items()}
        for number, rank in (chart.compressor_pair_ranks or {}).items():
            remembered.setdefault(chart.compressor_algorithms.get(number, 1), {})[number] = rank
        if reset_ranks:
            remembered = {method: {number: rank for number, rank in ranks.items() if number not in affected}
                          for method, ranks in remembered.items()}
        candidates = {method: compressor_tables_by_period(results) for method, results in available.items()}
        active_by_period = {}
        choices = {}
        for number in chart.periods["period"].tolist():
            method = algorithms.get(number, 1)
            table = candidates[method].get(number)
            if table is None:
                continue
            active_by_period[number] = table
            rank = remembered.get(method, {}).get(number)
            if rank is not None and not table.empty:
                choices[number] = rank
        active = list(active_by_period.values())
        selected = selected_compressor_pairs(active, choices)
        context = copy.deepcopy(self.report_data)
        for item in context.get('periods', []):
            number = item.get('number')
            if number in affected:
                row = selected.get(number)
                item["compressor_algorithm"] = algorithms.get(number, 1)
                item["vna_top1"] = _vna_top_context([row] if row is not None else None, context.get("vna_unit", "%"))
        slots = self.vna_section_slots
        if not slots:
            slots = tuple((index, title, int(table.attrs['period_number']))
                for index, (title, table) in enumerate(self.sections)
                if table is not None and 'period_number' in table.attrs and
                (table.attrs.get("vna_top10") or {'rank', 'vna_interval'} <= set(table.columns)))
        sections = list(self.sections)
        for index, title, number in slots:
            if number in affected:
                heading = title + (' · Алгоритм 2' if algorithms.get(number, 1) == 2 else '')
                sections[index] = (heading, compressor_result_table(number, active_by_period.get(number)))
        return replace(self, sections=sections, report_data=context, vna_section_slots=slots,
            pressure_chart=replace(chart, vna_top10=active, compressor_algorithms=algorithms,
                compressor_pair_ranks=choices, vna_top10_algorithms=available,
                compressor_pair_ranks_by_algorithm=remembered))

    def validate_destination(self, path: Path, suffix: str) -> None:
        if path.suffix.lower() != suffix:
            raise ValueError(f"Сохраните результат в формате {suffix}.")
        if path.resolve() in {source.resolve() for source in self.input_files}:
            raise ValueError("Результат нельзя сохранять поверх входной книги или выгрузки.")
