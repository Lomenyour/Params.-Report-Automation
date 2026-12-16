"""Measured fuel selection shared by the chart, hourly RH and loss calculation."""
import contextlib
import io
from pathlib import Path
import sys
import unittest

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scr'))

from degradation_chart import prepare_degradation_plot
from economics import FUEL_HOURS, POWER_HOURS, LocalEconomicsThresholds, calculate_economics
from fuel_selection import AnalysisSelection
from RH_raschet import build_boundary_delta_table, calculate_rh_windows
from rh_chart import prepare_rh_plots


class FuelSelectionTest(unittest.TestCase):
    def setUp(self):
        dates = pd.date_range('2026-04-01', '2026-04-06 23:30', freq='30min').append(
            pd.date_range('2026-04-16', '2026-04-17 23:30', freq='30min'))
        hours = np.arange(len(dates)) / 2
        working_power = 130 + 4 * np.sin(hours / 24 * 2 * np.pi)
        healthy = dates < pd.Timestamp('2026-04-06')
        on_hour = dates.minute == 0
        power = working_power - hours / 50
        specific = np.where(healthy, 275 + hours / 100, 0.001)
        self.values = pd.DataFrame({
            'period': np.where(dates < pd.Timestamp('2026-04-16'), 1, 2),
            'date': dates, 'hours': hours, 'power_n': working_power, 'power': power,
            'vna': 92.5, 'fuel_flow': np.where(on_hour, np.where(healthy, power * specific, .013), np.nan),
            'fuel': power * specific, 'fuel_specific': specific,
            'eta_gtu': np.where(healthy, 35 - hours / 100, 14000),
        })
        self.values.loc[self.values.date.eq('2026-04-01 11:00'), 'fuel_flow'] = 30.
        self.periods = self.values.groupby('period', as_index=False).agg(
            date_start=('date', 'min'), date_end=('date', 'max'))
        self.selection = AnalysisSelection.from_fields({
            'fuel_end': '2026-04-05', 'minimum': '1000', 'hourly': True,
            'rh_start': '2026-04-02', 'rh_end': '2026-04-04',
        })

    def test_chart_and_hourly_gas_share_quality_while_power_uses_full_periods(self):
        with contextlib.redirect_stdout(io.StringIO()):
            delta = build_boundary_delta_table(self.values, self.periods, self.values,
                                               fuel_filter=self.selection.fuel)
        plot = prepare_degradation_plot(self.values, self.periods, delta)
        self.assertEqual(plot.points.date.max(), pd.Timestamp('2026-04-05 23:30'))
        admitted = plot.points.loc[plot.points.eta_gtu.notna()]
        self.assertTrue(admitted.eta_gtu.between(0, 100).all())
        self.assertTrue(admitted.date.dt.minute.eq(0).all())
        self.assertFalse(admitted.date.eq(pd.Timestamp('2026-04-01 11:00')).any())
        self.assertEqual(admitted.date.max(), pd.Timestamp('2026-04-05 23:00'))

        thresholds = {number: LocalEconomicsThresholds(0, 0) for number in (1, 2)}
        legacy = calculate_economics(self.values, self.periods, 2, 100, local_thresholds=thresholds)
        result = calculate_economics(self.values, self.periods, 2, 100, delta_table=delta,
                                     local_thresholds=thresholds, analysis=self.selection)
        for key in ('power_eligible', 'power_loss_mwh'):
            pd.testing.assert_series_equal(result['row_losses'][key], legacy['row_losses'][key])
        self.assertEqual(result['total_period_hours'], legacy['total_period_hours'])
        gas = result['row_losses'].loc[lambda values: values.fuel_eligible]
        self.assertEqual(gas.date.tolist(), admitted.date.tolist())
        np.testing.assert_allclose(gas.fuel_loss_rate, gas.fuel_loss_nm3)
        self.assertEqual(result['periods'][0][FUEL_HOURS], 119)
        self.assertEqual(result['periods'][1][POWER_HOURS], 48)
        self.assertTrue(np.isnan(result['periods'][1]['Перерасход, нм³']))
        total = result['table'].loc[lambda rows: rows['Период'].eq('ИТОГО')].iloc[0]
        self.assertAlmostEqual(total['Перерасход, нм³'], gas.fuel_loss_nm3.sum())
        self.assertGreater(total['Перерасход, нм³'], 0)

    def test_rh_export_uses_only_hourly_points_inside_its_own_dates(self):
        with contextlib.redirect_stdout(io.StringIO()):
            results, _ = calculate_rh_windows(self.values, selection=self.selection)
        plots = prepare_rh_plots(self.values, results)
        self.assertEqual(len(plots), 1)
        for key, part in (('start', plots[0].start), ('end', plots[0].end)):
            self.assertEqual(len(part), 24)
            self.assertTrue(part.date.dt.minute.eq(0).all())
            self.assertTrue(part.date.diff().iloc[1:].eq(pd.Timedelta(hours=1)).all())
            self.assertGreaterEqual(part.date.min(), pd.Timestamp('2026-04-02'))
            self.assertLess(part.date.max(), pd.Timestamp('2026-04-05'))
            np.testing.assert_allclose(np.polyfit(part.power, part.fuel, 1),
                                       [results[0][f'k_{key}'], results[0][f'b_{key}']])
        interrupted = self.values.loc[~self.values.date.dt.hour.eq(12)]
        with contextlib.redirect_stdout(io.StringIO()):
            results, _ = calculate_rh_windows(interrupted, selection=self.selection)
        self.assertFalse(results)

    def test_rh_finds_last_complete_window_before_an_invalid_fuel_tail(self):
        dates = pd.date_range('2026-03-01', '2026-03-30 23:30', freq='30min')
        power = 130 + np.sin(np.arange(len(dates)))
        healthy = (dates.minute == 0) & dates.day.isin([1, 3, 17])
        fuel = np.where(healthy, 280 * power + 500, .013)
        values = pd.DataFrame({'period': 1, 'date': dates, 'power_n': power, 'power': power,
                               'fuel_flow': fuel, 'fuel': fuel})
        selection = AnalysisSelection.from_fields({'rh_start': '2026-03-02',
                                                   'minimum': '1000', 'hourly': True})

        with contextlib.redirect_stdout(io.StringIO()) as log:
            results, _ = calculate_rh_windows(values, selection=selection)

        self.assertIn('Зоны РХ сдвинуты', log.getvalue())
        self.assertEqual(len(results), 1)
        result = results[0]
        self.assertEqual(result['period_date_end'], pd.Timestamp('2026-03-30 23:00'))
        self.assertEqual(result['shifted_zones'], (pd.Timestamp('2026-03-03'), pd.Timestamp('2026-03-17 23:00')))
        plot, = prepare_rh_plots(values, results)
        for day, points in ((3, plot.start), (17, plot.end)):
            self.assertEqual(len(points), 24)
            self.assertTrue(points.date.dt.day.eq(day).all())
            self.assertTrue(points.date.dt.minute.eq(0).all())
            self.assertTrue(points.fuel.ge(1000).all())

        missing_hour = values.loc[values.date.ne(pd.Timestamp('2026-03-17 12:00'))]
        with contextlib.redirect_stdout(io.StringIO()):
            interrupted, _ = calculate_rh_windows(missing_hour, selection=selection)
        self.assertFalse(interrupted)


if __name__ == '__main__':
    unittest.main()
