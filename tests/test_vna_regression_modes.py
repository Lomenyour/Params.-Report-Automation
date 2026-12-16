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
from degradation_preview import degradation_preview
from economics import FUEL_HOURS, POWER_HOURS, LocalEconomicsThresholds, calculate_economics
from pressure_chart import PressureChartData
from reporting import build_report_data
from result_export import DataSheetValues, collect_result_tables
from RH_raschet import build_boundary_delta_table
from station_profiles import StationTariffs
from vna_regression import (
    REGRESSION_SECTION, VNARegressionChoice, resolve_vna_regression_windows,
    vna_regression_summary,
)


def fixture(assembled=False, spikes=False):
    hours = np.arange(12) / 2
    data = pd.DataFrame({
        'date': pd.date_range('2026-01-01', periods=len(hours), freq='30min'),
        'period': [1] * 6 + [3] * 6,
        'hours': hours,
        'vna': [63, 63.001, 63.5, 64.001, 99, 106, 98, 98, 98.5, 99.8, 100, 106],
        'power_n': [100.] * 4 + [5.] + [100.] * 7,
        'power': 120 - hours ** 2,
        'fuel_specific': 280 + hours ** 2,
        'eta_gtu': 35 - hours / 3,
    })
    if spikes:
        data['date'] += pd.to_timedelta([0, 12, 24, 36, 48, 60, 85, 97, 109, 121, 133, 145], unit='D')
        data['fuel'] = data.fuel_specific * data.power
        data.loc[3, 'vna'] = 63.8
        data.loc[[1, 2], 'fuel_specific'] = [450., 1350.]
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
                               vna_regression_summary=summary, regression_date_column='A',
                               automatic_economics_thresholds=econ['automatic_thresholds'])


class VNARegressionModesTest(unittest.TestCase):
    def test_word_ranges_follow_each_accepted_degradation_window(self):
        snapshot = fixture()
        ranges = [period['deltas']['vna_filter'] for period in snapshot.report_data['periods']]
        self.assertEqual(ranges, ['63 % – 64 %', '98 % – 99 %'])
        revised = snapshot.with_vna_regressions({
            1: VNARegressionChoice('range', 63.001, 64.001),
            3: VNARegressionChoice('above', 98.),
        })
        ranges = [period['deltas']['vna_filter'] for period in revised.report_data['periods']]
        self.assertEqual(ranges, ['63,001 % – 64,001 %', 'ВНА > 98 %'])

    def test_manual_local_thresholds_refresh_both_exports_and_survive_other_updates(self):
        for assembled in (False, True):
            with self.subTest(assembled=assembled):
                snapshot = fixture(assembled=assembled)
                original_values = snapshot.data.values.copy()
                override = {1: LocalEconomicsThresholds(119., 63.25)}
                updated = snapshot.with_local_economics_thresholds(override)
                result = dict(updated.sections)['Экономика'].iloc[0]
                self.assertEqual(result[POWER_HOURS], .5)
                self.assertAlmostEqual(result['Недовыработка, МВт·ч'], .5)
                self.assertAlmostEqual(result['Перерасход, нм³'], 59.5)
                self.assertIs(updated.pressure_chart, snapshot.pressure_chart)
                self.assertIs(updated.vna_regression_summary, snapshot.vna_regression_summary)
                self.assertEqual(updated.local_economics_thresholds, override)
                self.assertEqual(updated.automatic_economics_thresholds, snapshot.automatic_economics_thresholds)
                self.assertIn('ВНА ≥ 63,25 %', updated.report_data['economics']['thresholds_description'])
                rows = updated.data.values
                n, b = (rows.loc[:, ['C', 'E']].sum() if assembled else
                        rows.iloc[1:, [2, 4]].apply(pd.to_numeric).sum())
                table = dict(updated.sections)['Экономика']
                total = table.loc[table['Период'].eq('ИТОГО')].iloc[0]
                self.assertAlmostEqual(n, total['Недовыработка, МВт·ч'])
                self.assertAlmostEqual(b, total['Перерасход, нм³'])
                pd.testing.assert_frame_equal(snapshot.data.values, original_values)
                other = updated.with_tariffs(StationTariffs(4., 100., 20.)).with_vna_regressions({
                    1: VNARegressionChoice('range', 63., 64.)})
                self.assertEqual(other.local_economics_thresholds, override)
                self.assertEqual(dict(other.sections)['Экономика'].iloc[0]['Порог ВНА, %'], 63.25)
                restored = updated.with_local_economics_thresholds({})
                pd.testing.assert_frame_equal(restored.data.values, original_values)
                pd.testing.assert_frame_equal(dict(restored.sections)['Экономика'], dict(snapshot.sections)['Экономика'])

    def test_105_percent_endpoint_in_regression_preview_and_manual_window(self):
        snapshot = fixture()
        chart = snapshot.pressure_chart
        values = chart.rh_values.assign(vna=[103, 104.5, 105, 105, 105.01, 106, 98, 98, 98.5, 99.8, 100, 106])
        deltas = build_boundary_delta_table(values, chart.periods, values)
        plot = prepare_degradation_plot(values, chart.periods, deltas)
        self.assertEqual(plot.points.loc[plot.points.period.eq(1), 'vna'].tolist(), [104.5, 105, 105])
        self.assertIn('ВНА ≤ 105 %', plot.periods[0]['vna_rule'])
        window = resolve_vna_regression_windows(values, chart.periods, {1: VNARegressionChoice('range', 104., 105.)})
        self.assertEqual(values.loc[window[1].select(values.vna), 'vna'].tolist(), [104.5, 105, 105])

    def test_tariff_recalculation_preserves_filtered_quantities_and_updates_exports(self):
        for assembled in (False, True):
            with self.subTest(assembled=assembled):
                snapshot = fixture(assembled=assembled, spikes=True)
                snapshot = snapshot.with_vna_regressions({1: VNARegressionChoice('range', 63., 64.)})
                snapshot = snapshot.with_degradation_filter(1, 'fuel_specific', (280., 400.))
                tariffs = StationTariffs(7.573, 2366.6, 700.)
                updated = snapshot.with_tariffs(tariffs)
                original, recalculated = (dict(result.sections)['Экономика'] for result in (snapshot, updated))
                self.assertIs(updated.pressure_chart, snapshot.pressure_chart)
                self.assertIs(updated.data, snapshot.data)
                self.assertIs(updated.vna_regression_summary, snapshot.vna_regression_summary)
                self.assertEqual(updated.vna_regression_choices, snapshot.vna_regression_choices)
                self.assertEqual(updated.station_tariffs, tariffs)
                self.assertIs(updated.with_tariffs(tariffs), updated)
                pd.testing.assert_frame_equal(original.drop(columns=['Перерасход, руб', 'Недовыработка, руб', 'Общие издержки, руб']),
                                              recalculated.drop(columns=['Перерасход, руб', 'Недовыработка, руб', 'Общие издержки, руб']))
                self.assertGreater(recalculated.iloc[0]['Перерасход, нм³'], 0)
                self.assertGreater(recalculated.iloc[0]['Недовыработка, МВт·ч'], 0)
                np.testing.assert_allclose(recalculated['Перерасход, руб'], recalculated['Перерасход, нм³'] * 7.573)
                np.testing.assert_allclose(recalculated['Недовыработка, руб'], recalculated['Недовыработка, МВт·ч'] * (2366.6 - 700))
                self.assertNotEqual(updated.report_data['economics']['annualized'], snapshot.report_data['economics']['annualized'])
                self.assertEqual(updated.report_data['tariffs']['gas_rub_per_1000_nm3'], '7,573')
                restored = updated.with_degradation_filter(1, 'fuel_specific', None)
                self.assertEqual(restored.station_tariffs, tariffs)
                self.assertEqual(restored.report_data['tariffs'], updated.report_data['tariffs'])

    def test_manual_fuel_exclusions_are_shared_and_reversible_after_vna_changes(self):
        original = fixture(spikes=True)
        chart = original.pressure_chart
        row = chart.rh_values.date.iloc[1]
        initial = original.vna_regression_summary.iloc[0]
        saved = original.with_degradation_filter(1, 'fuel_specific', (280.,400.))
        self.assertEqual(saved.pressure_chart.degradation_filters[0].dates, frozenset({row}))
        self.assertIs(saved.with_degradation_filter(1, 'fuel_specific', (280.,400.)), saved)
        selected = saved.vna_regression_summary.iloc[0]
        self.assertEqual(selected['Точек Nприв'], initial['Точек Nприв'])
        self.assertEqual(selected['Точек bприв'], initial['Точек bприв'] - 1)
        self.assertEqual(selected['Точек bприв (экономика)'], initial['Точек bприв (экономика)'] - 1)
        reference = dict(original.sections)['Экономика'].iloc[0]
        economics = dict(saved.sections)['Экономика'].iloc[0]
        self.assertEqual(economics[FUEL_HOURS], reference[FUEL_HOURS] - .5)
        self.assertEqual(economics[POWER_HOURS], reference[POWER_HOURS])
        self.assertNotEqual(economics['Перерасход, нм³'], reference['Перерасход, нм³'])
        self.assertEqual(chart.rh_values.loc[1,'fuel_specific'],450.)
        self.assertEqual(chart.rh_values.loc[2,'fuel_specific'],1350.)
        preview = degradation_preview(saved)['periods'][0]['points']
        self.assertEqual([(point[3],bool(point[1] & 2)) for point in preview],
                         [(280., True),(450., False),(1350., False),(282.25, True)])
        changed = saved.with_vna_regressions({1: VNARegressionChoice('range', 64, 99)})
        self.assertEqual(changed.pressure_chart.degradation_filters, saved.pressure_chart.degradation_filters)
        restored = changed.with_vna_regressions({}).with_degradation_filter(1, 'fuel_specific', None)
        self.assertFalse(restored.pressure_chart.degradation_filters)
        pd.testing.assert_frame_equal(restored.pressure_chart.degradation_deltas, chart.degradation_deltas)
        pd.testing.assert_frame_equal(dict(restored.sections)['Экономика'], dict(original.sections)['Экономика'])

    def test_power_filter_updates_dependent_hours_and_keeps_other_degradation_values(self):
        original = fixture()
        updated = original.with_degradation_filter(1, 'power', (119.5, 120.))
        before = original.vna_regression_summary.iloc[0]
        after = updated.vna_regression_summary.iloc[0]
        self.assertEqual(after['Точек Nприв'], before['Точек Nприв'] - 1)
        self.assertEqual(after['Точек bприв'], before['Точек bприв'])
        econ_before = dict(original.sections)['Экономика'].iloc[0]
        econ_after = dict(updated.sections)['Экономика'].iloc[0]
        self.assertEqual(econ_after[POWER_HOURS], econ_before[POWER_HOURS] - .5)
        self.assertEqual(econ_after[FUEL_HOURS], econ_before[FUEL_HOURS] - .5)
        self.assertEqual(updated.pressure_chart.rh_values.loc[2,'power'],119.)
        self.assertIn('nominal_power_hours', updated.report_data['summary'])

    def test_max_window_keeps_decimal_endpoints_and_discards_invalid_readings(self):
        snapshot = fixture()
        values, periods = snapshot.pressure_chart.rh_values, snapshot.pressure_chart.periods
        windows = resolve_vna_regression_windows(values, periods, {1: VNARegressionChoice('max')})
        window = windows[1]
        self.assertEqual((window.lower, window.upper), (63.001, 64.001))
        self.assertEqual(values.loc[window.select(values.vna), 'vna'].tolist(), [63.001, 63.5, 64.001])
        zero = values.assign(vna=0.5)
        self.assertEqual(resolve_vna_regression_windows(zero, periods, {1: VNARegressionChoice('max')})[1].lower, 0.)
        missing = values.assign(vna=106.)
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
        for lower, upper in ((-1, 20), (10, 105.01), (60, 50), ('NaN', 100), ('', 100)):
            with self.subTest(lower=lower, upper=upper), self.assertRaises(ValueError):
                VNARegressionChoice('range', lower, upper)


if __name__ == '__main__':
    unittest.main()
