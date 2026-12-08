"""Regression checks for the ordinary analysis path with a degree channel."""
import sys
import tempfile
import unittest
from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from docx import Document

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scr"))
from RH_raschet import build_boundary_delta_table, build_boundary_table, calculate_nominal_hours
from VNA_full import analyze_period
from compressor_degradation_chart import prepare_compressor_plots
from degradation_chart import prepare_degradation_plot
from economics import calculate_economics
from reporting import build_report_data, generate_report
from vna_density import calculate_density_top10
from vna_regression import VNARegressionChoice, resolve_vna_regression_windows


class DegreeVNATests(unittest.TestCase):
    def setUp(self):
        dates = pd.date_range("2026-01-01", periods=16, freq="30min")
        index = np.arange(16)
        period = np.repeat([1, 2], 8)
        self.percent = pd.DataFrame({
            "date": dates, "period": period, "hours": index * .5,
            "power": 170. - index * .1, "power_n": 170. - index * .1,
            "fuel_specific": 320. + index * .1, "eta_gtu": 33. - index * .001,
            "vna": 65. + (index % 8) * .01, "eta_compressor": 89. - index * .001,
            "t": 20., "p": 1010., "tkk": 390., "pi_k": 12.5,
        })
        self.angles = self.percent.assign(vna=(self.percent.vna + np.where(period == 1, -100, 100)).round(2))
        self.angles.attrs["vna_unit"] = "°"
        self.periods = pd.DataFrame({"period": [1, 2], "date_start": dates[[0, 8]], "date_end": dates[[7, 15]]})

    def test_degradation_and_losses_use_angular_selection(self):
        degree_deltas = build_boundary_delta_table(self.angles, self.periods, self.angles)
        percent_deltas = build_boundary_delta_table(self.percent, self.periods, self.percent)
        np.testing.assert_allclose(degree_deltas["k_Nприв"], percent_deltas["k_Nприв"])
        self.assertTrue(degree_deltas["VNA-фильтр"].str.contains("°").all())
        boundary = build_boundary_table(self.angles, self.periods)
        self.assertEqual(boundary.attrs["vna_unit"], "°")
        self.assertEqual(boundary["Порог ВНА, °"].tolist(), [-35., -35., 165., 165.])
        self.assertIsNone(calculate_nominal_hours(self.angles)["vna_hours"])

        degree_economy = calculate_economics(self.angles, self.periods, 8, 2300, electricity_cost_rub_per_mwh=700)
        percent_economy = calculate_economics(self.percent, self.periods, 8, 2300, electricity_cost_rub_per_mwh=700)
        self.assertEqual(degree_economy["table"]["Порог ВНА, °"].iloc[:2].tolist(), [-35., 165.])
        self.assertIn("ВНА от, °", degree_economy["distribution"])
        losses = ["power_loss_mwh", "fuel_loss_nm3", "power_eligible", "fuel_eligible"]
        pd.testing.assert_frame_equal(degree_economy["row_losses"][losses], percent_economy["row_losses"][losses])

    def test_manual_angular_windows_and_both_top10_algorithms(self):
        choices = {1: VNARegressionChoice("range", -35., -34.95, unit="°"),
                   2: VNARegressionChoice("above", 165.04, unit="°")}
        windows = resolve_vna_regression_windows(self.angles, self.periods, choices)
        self.assertEqual(windows[2].label, "ВНА > 165,04 °")
        deltas = build_boundary_delta_table(self.angles, self.periods, self.angles, vna_windows=windows)
        plot = prepare_degradation_plot(self.angles, self.periods, deltas)
        self.assertEqual(plot.vna_unit, "°")
        self.assertEqual(plot.points.groupby("period").size().to_dict(), {1: 6, 2: 3})

        tops = []
        for number, frame in self.angles.groupby("period"):
            table, figure = analyze_period(frame, number, show_plot=False)
            self.addCleanup(plt.close, figure)
            table.attrs["period_number"] = number
            self.assertTrue(table["vna_interval"].str.endswith(" °").all())
            tops.append(table)
        for tables in (tops, calculate_density_top10(self.angles, self.periods)):
            charts = prepare_compressor_plots(self.angles, self.periods, tables)
            self.assertEqual([item.vna_unit for item in charts], ["°", "°"])
            self.assertTrue((charts[0].points.vna < 0).all())
            self.assertTrue((charts[1].points.vna > 100).all())

    def test_word_angle_suffix_and_percent_measures(self):
        data = self.angles
        context = build_report_data(
            source_data=data, rh_data=data, periods_df=self.periods,
            boundary_table=build_boundary_table(data, self.periods),
            delta_table=None, vna_results=None, nominal_hours=calculate_nominal_hours(data),
            economics_result=calculate_economics(data, self.periods, 8, 2300),
            gas_tariff=8, electricity_tariff=2300, electricity_cost=0,
        )
        self.assertEqual(context["periods"][0]["boundary"]["start"]["vna_percent"], "—")
        self.assertIn("ВНА ≥ -35 °", context["economics"]["thresholds_description"])
        with tempfile.TemporaryDirectory() as folder:
            template = Path(folder) / "template.docx"
            output = Path(folder) / "report.docx"
            document = Document()
            paragraph = document.add_paragraph("ВНА {{ periods[0].boundary.start.vna_percent }}")
            paragraph.add_run(" %").bold = True
            paragraph.add_run(". КПД 89 %.")
            document.save(template)
            original = template.read_bytes()
            generate_report(context, template, output)
            self.assertEqual(Document(output).paragraphs[0].text, "ВНА -35 °. КПД 89 %.")
            self.assertEqual(template.read_bytes(), original)
