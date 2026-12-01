"""Period-specific regression choices survive partial recalculation and export."""
from pathlib import Path
import sys
import unittest

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scr'))

from calculation_snapshot import CalculationSnapshot
from chart_events import PeriodEvent
from data_assembly import AssembledData, apply_economic_columns
from degradation_chart import prepare_degradation_plot
from economics import FUEL_HOURS, POWER_HOURS, calculate_economics
from pressure_chart import PressureChartData
from reporting import build_report_data
from result_export import DataSheetValues, collect_result_tables
from RH_raschet import build_boundary_delta_table
from station_profiles import StationTariffs
from vna_regression import (
    REGRESSION_SECTION, VNARegressionChoice, resolve_vna_regression_windows,
    vna_regression_summary,
)


def fixture(assembled=False):
    hours = np.arange(12) / 2
    data = pd.DataFrame({
        'date': pd.date_range('2026-01-01', periods=len(hours), freq='30min'),
        'period': [1] * 6 + [3] * 6,
        'hours': hours,
        'vna': [63, 63.001, 63.5, 64.001, 99, 101, 98, 98, 98.5, 99.8, 100, 101],
        'power_n': [100.] * 4 + [5.] + [100.] * 7,
        'power': 120 - hours ** 2,
        'fuel_specific': 280 + hours ** 2,
        'eta_gtu': 35 - hours / 3,
    })
    vna = data.loc[data['power_n'] > 10].copy()
    periods = vna.groupby('period', as_index=False).agg(date_start=('date', 'min'), date_end=('date', 'max'))
    delta = build_boundary_delta_table(data, periods, vna)
    tariffs = StationTariffs(2., 100., 20.)
    econ = calculate_economics(data, periods, 2., 100., electricity_cost_rub_per_mwh=20.,
                               vna_data=vna, delta_table=delta)
    headers = dict(A='Дата', B='Недовыработка', C=None, D='Перерасход газа', E=None)
    if assembled:
        frame = pd.DataFrame({'A': data.date.to_numpy()}, index=pd.DatetimeIndex(data.date))
        export = AssembledData(frame, headers, 0, 0, {}, [])
        apply_economic_columns(export, econ)
    else:
        frame = pd.DataFrame([list(headers.values()), *[[date, None, None, None, None] for date in data.date]])
        export = DataSheetValues(frame, 0)
        export.apply_economic_result(econ, 'A')
    top = pd.DataFrame({'rank': [1]})
    top.attrs['period_number'] = 1
    sections = collect_result_tables(periods, {'delta': delta}, [top], econ['table'])
    summary = vna_regression_summary(periods, delta, econ)
    sections.append((REGRESSION_SECTION, summary))
    context = build_report_data(source_data=data, rh_data=data, periods_df=periods,
                                boundary_table=None, delta_table=delta, vna_results=[],
                                economics_result=econ, nominal_hours={}, gas_tariff=2.,
                                electricity_tariff=100., electricity_cost=20.)
    chart = PressureChartData(data, periods, None, degradation_values=vna, degradation_deltas=delta,
                              vna_top10=[top], rh_values=data, period_events=(PeriodEvent(1, 'Замена СФ'),))
    return CalculationSnapshot(export, sections, chart, context, (), 'test', station_tariffs=tariffs,
                               vna_regression_summary=summary, regression_date_column='A')


class VNARegressionModesTest(unittest.TestCase):
    def test_max_window_keeps_decimal_endpoints_and_discards_invalid_readings(self):
        snapshot = fixture()
        values, periods = snapshot.pressure_chart.rh_values, snapshot.pressure_chart.periods
        windows = resolve_vna_regression_windows(values, periods, {1: VNARegressionChoice('max')})
        window = windows[1]
        self.assertEqual((window.lower, window.upper), (63.001, 64.001))
        self.assertEqual(values.loc[window.select(values.vna), 'vna'].tolist(), [63.001, 63.5, 64.001])
        zero = values.assign(vna=0.5)
        self.assertEqual(resolve_vna_regression_windows(zero, periods, {1: VNARegressionChoice('max')})[1].lower, 0.)
        missing = values.assign(vna=101.)
        self.assertIsNone(resolve_vna_regression_windows(missing, periods, {1: VNARegressionChoice('max')})[1])
        with self.assertRaises(ValueError):
            resolve_vna_regression_windows(values, periods, {2: VNARegressionChoice('max')})

    def test_partial_recalculation_updates_both_workbook_modes_and_can_restore_auto(self):
        for assembled in (False, True):
            with self.subTest(assembled=assembled):
                original = fixture(assembled)
                before = original.data.values.copy()
                choices = {1: VNARegressionChoice('range', '63,001', '64,001'), 3: VNARegressionChoice('above', '98')}
                updated = original.with_vna_regressions(choices)
                self.assertIs(updated.with_vna_regressions(choices), updated)
                chart = updated.pressure_chart
                self.assertIs(chart.periods, original.pressure_chart.periods)
                self.assertIs(chart.vna_top10, original.pressure_chart.vna_top10)
                self.assertEqual(chart.period_events, original.pressure_chart.period_events)
                self.assertEqual(updated.vna_regression_summary['Точек Nприв'].tolist(), [3, 3])
                self.assertEqual(updated.vna_regression_summary['Точек Nприв (экономика)'].tolist(), [3, 3])
                chart_points = prepare_degradation_plot(chart.degradation_values, chart.periods, chart.degradation_deltas)
                self.assertEqual(chart_points.points.vna.tolist(), [63.001, 63.5, 64.001, 98.5, 99.8, 100])
                hours_and_thresholds = [POWER_HOURS, FUEL_HOURS, 'Порог Nприв, МВт', 'Порог ВНА, %']
                pd.testing.assert_frame_equal(dict(original.sections)['Экономика'][hours_and_thresholds],
                                              dict(updated.sections)['Экономика'][hours_and_thresholds])
                pd.testing.assert_frame_equal(original.data.values, before)
                self.assertFalse(updated.data.values.equals(before))
                self.assertNotEqual(updated.report_data['periods'][1]['deltas'], original.report_data['periods'][1]['deltas'])
                restored = updated.with_vna_regressions({})
                self.assertEqual(restored.report_data, original.report_data)
                pd.testing.assert_frame_equal(restored.data.values, before)
                pd.testing.assert_frame_equal(restored.vna_regression_summary, original.vna_regression_summary)

    def test_empty_or_single_point_has_no_automatic_fallback(self):
        snapshot = fixture()
        updated = snapshot.with_vna_regressions({1: VNARegressionChoice('above', 97),
                                                 3: VNARegressionChoice('above', 99.9)})
        self.assertEqual(updated.vna_regression_summary['Точек Nприв'].tolist(), [0, 1])
        self.assertTrue(updated.pressure_chart.degradation_deltas['ΔNприв'].isna().all())
        self.assertTrue(dict(updated.sections)['Экономика']['Недовыработка, МВт·ч'].isna().all())
        for lower, upper in ((-1, 20), (10, 101), (60, 50), ('NaN', 100), ('', 100)):
            with self.subTest(lower=lower, upper=upper), self.assertRaises(ValueError):
                VNARegressionChoice('range', lower, upper)


if __name__ == '__main__':
    unittest.main()
