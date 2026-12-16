"""Годовое приведение экономики, проценты Word и строка GUI."""

import sys
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scr"))
from app import delta_table_for_display  # noqa: E402
from economics import (  # noqa: E402
    ANNUALIZE_OPERATING, ANNUALIZE_QUALIFIED, FUEL_HOURS, POWER_HOURS, calculate_economics,
)
from periods import apply_period_summary, describe_periods  # noqa: E402
from reporting import _delta_context, _economics_context, build_report_data  # noqa: E402


class AnnualizedEconomicsTest(unittest.TestCase):
    def setUp(self):
        self.data = pd.DataFrame([
            {
                "period": period,
                "date": pd.Timestamp(f"2026-01-{period:02d}") + pd.Timedelta(hours=offset),
                "hours": first_hour + offset,
                "power": 100.0 - offset,
                "fuel_specific": 300.0 + offset,
                "vna": 86.5,
            }
            for period, first_hour in ((1, 1.0), (2, 10.0))
            for offset in range(4)
        ])
        self.periods = pd.DataFrame([
            {
                "period": period,
                "date_start": rows["date"].iloc[0],
                "date_end": rows["date"].iloc[-1],
            }
            for period, rows in self.data.groupby("period")
        ])
        self.deltas = pd.DataFrame({
            "Период": [1, 2],
            "Часы начала": [1.0, 10.0],
            "Часы конца": [4.0, 13.0],
            "ΔNприв": [-3.0, -3.0],
            "ΔNприв, %": [-3.0, -3.0],
            "Δbприв": [3.0, 3.0],
            "Δbприв, %": [1.0, 1.0],
        })
        self.deltas.attrs["weighted_summary"] = {
            "delta_n": 3.0,
            "delta_n_percent": 3.0,
            "delta_b": 3.0,
            "delta_b_percent": 1.0,
        }

    def calculate(self, delta_table=None):
        return calculate_economics(
            self.data,
            self.periods,
            gas_price_rub_per_m3=2.0,
            electricity_price_rub_per_mwh=100.0,
            electricity_cost_rub_per_mwh=20.0,
            power_threshold=80.0,
            vna_data=self.data,
            delta_table=delta_table,
            nominal_hours={"power_hours": 4.0, "vna_hours": 3.0, "vna_threshold": 80.0},
        )

    def test_annualized_rows_use_qualified_half_hours_and_keep_total(self):
        result = self.calculate(self.deltas)
        table = result["table"]
        self.assertEqual(result["total_period_hours"], 6.0)
        self.assertEqual(len(table), 9)
        total = table.loc[table["Период"] == "ИТОГО"].iloc[0]
        self.assertGreater(total["Недовыработка, МВт·ч"], 0)
        self.assertGreater(total["Перерасход, нм³"], 0)
        self.assertEqual(result['annualization_hours'], {'underproduction': 4., 'fuel': 4.})
        factor = 8760.0 / 4.0
        self.assertAlmostEqual(
            result["annualized"]["underproduction_mwh"],
            total["Недовыработка, МВт·ч"] * factor,
        )
        self.assertAlmostEqual(
            result["annualized"]["underproduction_rub"],
            total["Недовыработка, руб"] * factor,
        )
        self.assertAlmostEqual(
            result["annualized"]["fuel_overrun_nm3"],
            total["Перерасход, нм³"] * factor,
        )
        self.assertAlmostEqual(
            result["annualized"]["fuel_overrun_rub"],
            total["Перерасход, руб"] * factor,
        )
        fuel_annual = table.loc[table["Период"].str.startswith("Суммарные издержки, связанные", na=False)].iloc[0]
        electricity_annual = table.loc[table["Период"].str.startswith("Упущенная выгода", na=False)].iloc[0]
        total_annual = table.loc[table["Период"] == "Суммарные издержки, приведенные к году эксплуатации"].iloc[0]
        self.assertTrue(pd.isna(fuel_annual["Недовыработка, МВт·ч"]))
        self.assertTrue(pd.isna(electricity_annual["Перерасход, нм³"]))
        self.assertAlmostEqual(total_annual["Общие издержки, руб"], total["Общие издержки, руб"] * factor)
        self.assertAlmostEqual(result["annualized"]["total_cost_rub"], total_annual["Общие издержки, руб"])
        hours = table.set_index("Период")["Наработка, ч"]
        self.assertEqual(hours["Длительность принятых периодов"], 6.0)
        self.assertEqual(hours['Учтённые часы недовыработки: местные пороги и качество'],4.)
        self.assertEqual(hours['Учтённые часы перерасхода: местные пороги и качество'],4.)
        self.assertAlmostEqual(
            total["Общие издержки, руб"],
            total["Недовыработка, руб"] + total["Перерасход, руб"],
        )

    def test_reference_delta_hours_do_not_control_annual_denominator(self):
        invalid = self.deltas.copy()
        invalid.loc[0, "Часы конца"] = invalid.loc[0, "Часы начала"]
        result = self.calculate(invalid)
        self.assertEqual(result['annualization_hours'], {'underproduction': 4., 'fuel': 4.})
        self.assertAlmostEqual(result['annualized']['fuel_overrun_nm3'],self.calculate(self.deltas)['annualized']['fuel_overrun_nm3'])

    def test_operating_mode_uses_the_measured_working_rows_in_both_denominators(self):
        source = self.data.assign(power_n=100.)
        extra = source.iloc[[0, 0, 0]].copy()
        extra['date'] = source['date'].iloc[0] + pd.to_timedelta([.5, 1.5, 12], unit='h')
        extra['power_n'] = [100., 0., 100.]
        extra['power'] = [np.nan, 100., 100.]
        marked = apply_period_summary(pd.concat([source, extra], ignore_index=True), self.periods)
        periods = describe_periods(marked)
        self.assertEqual(periods['records'].tolist(), [5, 4])
        data = marked.loc[(marked['period'] > 0) & (marked['power'] > 10)].copy()
        data.loc[data['date'] == self.data['date'].iloc[1], 'fuel_specific'] = np.nan

        operating = calculate_economics(data, periods, 2., 100., delta_table=self.deltas,
                                        annualization_mode=ANNUALIZE_OPERATING)
        qualified = calculate_economics(data, periods, 2., 100., delta_table=self.deltas,
                                        annualization_mode=ANNUALIZE_QUALIFIED)
        self.assertEqual(operating['annualization_hours'], {'underproduction': 4.5, 'fuel': 4.5})
        self.assertEqual(qualified['annualization_hours'], {'underproduction': 4., 'fuel': 3.5})
        self.assertEqual(operating['total_period_hours'], 6.)
        self.assertEqual([row['Наработка, ч'] for row in operating['periods']], [2.5, 2.])
        pd.testing.assert_frame_equal(operating['row_losses'], qualified['row_losses'])
        table = operating['table'].set_index('Период')
        total = table.loc['ИТОГО']
        self.assertEqual(total['Наработка, ч'], 4.5)
        for key, column in (('underproduction_mwh', 'Недовыработка, МВт·ч'),
                            ('underproduction_rub', 'Недовыработка, руб'),
                            ('fuel_overrun_nm3', 'Перерасход, нм³'),
                            ('fuel_overrun_rub', 'Перерасход, руб'),
                            ('total_cost_rub', 'Общие издержки, руб')):
            self.assertAlmostEqual(operating['annualized'][key], total[column] * 8760 / 4.5)
        annual = table.loc['Суммарные издержки, приведенные к году эксплуатации']
        self.assertEqual(annual[[POWER_HOURS, FUEL_HOURS, 'Статус расчёта']].tolist(),
                         [4.5, 4.5, 'По наработке'])
        context = _economics_context(operating)
        self.assertEqual(context['annualization_hours'], {'underproduction': '4,5', 'fuel': '4,5'})
        self.assertIn('по общей наработке', context['method_note'])

    def test_missing_delta_hours_uses_period_duration(self):
        result = self.calculate(pd.DataFrame({"Период": [1, 2]}))
        self.assertEqual(result["total_period_hours"], 6.0)
        self.assertTrue(np.isfinite(result["annualized"]["total_cost_rub"]))

    def test_word_tags_and_gui_footer(self):
        result = self.calculate(self.deltas)
        context = build_report_data(
            source_data=self.data,
            rh_data=self.data,
            periods_df=self.periods,
            boundary_table=None,
            delta_table=self.deltas,
            vna_results=[],
            economics_result=result,
            nominal_hours={},
            gas_tariff=2000.0,
            electricity_tariff=100.0,
            electricity_cost=20.0,
            turbine={"name": "ГТУ-11", "number": "11", "model": "PG6111FA"},
        )
        self.assertEqual(context["turbine"]["name"], "ГТУ-11")
        self.assertEqual(context["turbine"]["model"], "PG6111FA")
        self.assertEqual(set(context["economics"]["annualized"]), {
            "fuel_overrun_nm3", "fuel_overrun_rub",
            "underproduction_mwh", "underproduction_rub",
            "total_cost_rub",
        })
        self.assertEqual(context["weighted_deltas"]["b_priv_percent"], "1,00")
        self.assertEqual(context["periods"][0]["deltas"]["n_priv_percent"], "3,00")
        self.assertEqual(_delta_context({"Δbприв, %": 0.1})["b_priv_percent"], "0,10")
        shown = delta_table_for_display(self.deltas)
        self.assertEqual(len(shown), 3)
        self.assertEqual(shown.iloc[-1]["ΔNприв"], 3.0)
        self.assertEqual(shown.iloc[-1]["Δbприв, %"], 1.0)
        self.assertEqual(len(self.deltas), 2)


if __name__ == "__main__":
    unittest.main()
