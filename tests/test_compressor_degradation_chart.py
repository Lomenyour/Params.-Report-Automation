"""TOP-1 каждого периода определяет собственную выборку для Excel-графика."""
import io
import sys
import unittest
from pathlib import Path
import xml.etree.ElementTree as ET
from zipfile import ZipFile

import pandas as pd
from matplotlib.dates import date2num
from matplotlib.text import Annotation
from openpyxl import Workbook, load_workbook
from openpyxl.utils.datetime import from_excel, to_excel

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scr"))
from compressor_degradation_chart import (  # noqa: E402
    CompressorPlot, add_compressor_charts, prepare_compressor_plots,
)
from compressor_preview import compressor_preview_figure  # noqa: E402
from excel_chart_shapes import save_workbook_with_chart_shapes  # noqa: E402
from pressure_chart import PressureChartData, write_pressure_sheet  # noqa: E402

NS = {"c": "http://schemas.openxmlformats.org/drawingml/2006/chart",
      "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
      "cdr": "http://schemas.openxmlformats.org/drawingml/2006/chartDrawing",
      "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
      "pr": "http://schemas.openxmlformats.org/package/2006/relationships"}


class CompressorDegradationChartTest(unittest.TestCase):
    def test_period_filters_and_exported_charts(self):
        records = []
        results = []
        for period in range(1, 4):
            first = pd.Timestamp(2026, period, 1)
            for index, (vna, t, pressure, eta) in enumerate((
                (86.21, 10.1, 990.1, 84.01),
                (86.29, 10.4, 990.4, 84.02),
                (86.31, 10.2, 990.2, 84.01),  # вне TOP-1 ВНА
                (86.22, 11.0, 990.2, 84.01),  # вне температуры
                (86.23, 10.2, 991.0, 84.01),  # вне давления
                (86.23, 10.2, 990.2, 84.89),  # только КПД вне диапазона
                (86.23, 10.2, 990.2, 82.86),  # только КПД вне диапазона
            )):
                records.append({
                    "period": period, "date": first + pd.Timedelta(hours=index),
                    "vna": vna, "t": t, "p": pressure, "tkk": 370.0,
                    "pkk": 13.0, "pi_k": 13.1 + index / 10,
                    "eta_compressor": eta, "excel_row": (period - 1) * 7 + index + 2,
                    "vlo": 200.0, "fgo_fto": 225.0, "power_n": 85.0,
                })
            table = pd.DataFrame([{
                "vna_interval": "86.2-86.3", "t_1": 10.1, "t_2": 10.4,
                "p_1": 990.1, "p_2": 990.4,
                "date_1": first, "date_2": first + pd.Timedelta(hours=1),
                "eta_1": 84.01, "eta_2": 84.02,
                "pi_k_1": 13.1, "pi_k_2": 13.2,
            }])
            table.attrs["period_number"] = period
            results.append(table)
        values = pd.DataFrame(records)
        periods = pd.DataFrame([{
            "period": period,
            "date_start": pd.Timestamp(2026, period, 1),
            "date_end": pd.Timestamp(2026, period, 1, 6),
        } for period in range(1, 4)])

        plots = prepare_compressor_plots(values, periods, results)
        self.assertEqual([len(plot.points) for plot in plots], [2, 2, 2])
        self.assertEqual(plots[0].points["pi_k"].tolist(), [13.1, 13.2])
        self.assertEqual(plots[0].points["eta"].round(2).tolist(), [84.01, 84.02])

        book = Workbook(write_only=True)
        data_sheet = book.create_sheet("Данные")
        headers = ["Дата", "ВЛО, Па", "ФГО+ФТО, Па", "N, МВт"]
        data_sheet.append(headers)
        for row in values.itertuples(index=False):
            data_sheet.append([row.date.to_pydatetime(), row.vlo,
                               row.fgo_fto, row.power_n])
        write_pressure_sheet(
            book, headers, 0, len(values) + 1,
            PressureChartData(values, periods, None, vna_top10=results,
                              degradation_values=values),
        )
        output = io.BytesIO()
        save_workbook_with_chart_shapes(book, output)

        # openpyxl не восстанавливает оформление plotArea при чтении;
        # проверяем именно XML, который получит Excel.
        with ZipFile(output) as archive:
            for index in range(3, 6):
                root = ET.fromstring(archive.read(f"xl/charts/chart{index}.xml"))
                fill = root.find("c:chart/c:plotArea/c:spPr/a:solidFill/a:srgbClr", NS)
                self.assertEqual(fill.get("val"), "FFFFFF")
                criteria, = root.findall(".//c:dLbl/c:tx/c:rich", NS)
                shapes = ET.fromstring(archive.read(f"xl/drawings/chartShapes{index}.xml"))
                rich_labels = shapes.findall(".//cdr:txBody", NS) + [criteria]
                self.assertEqual(len(rich_labels), 3)
                for rich in rich_labels:
                    for paragraph in rich.findall("a:p", NS):
                        style = paragraph.find("a:pPr/a:defRPr", NS)
                        self.assertEqual(style.get("sz"), "1400")
                        self.assertEqual(style.find("a:latin", NS).get("typeface"), "Times New Roman")
                self.assertTrue(shapes.findall(".//a:rPr[@baseline='-25000']", NS))
                criteria_lines = ["".join(node.itertext())
                                  for node in criteria.findall("a:p", NS)]
                self.assertEqual(criteria_lines, [
                    "86,2 % ≤ ВНА ≤ 86,3 % = const.",
                    "10,1 °С ≤ tнк ≤ 10,4 °С",
                    "990,1 мбар ≤ Pнк ≤ 990,4 мбар",
                ])
        output.seek(0)
        saved = load_workbook(output)
        sheet = saved["Графики"]
        self.assertEqual(saved.sheetnames, ["Данные", "Графики", "Данные деградации ГТУ", "Данные компрессора"])
        self.assertEqual(len(sheet._charts), 5)  # Перепады, общая деградация, 3 периода
        for number, chart in enumerate(sheet._charts[2:], start=1):
            self.assertEqual(len(chart._charts), 2)
            self.assertEqual(len(chart.series), 2)  # КПД и блок условий
            first = 6 + (number - 1) * 9
            source = saved["Данные компрессора"]
            self.assertEqual(source.sheet_state, "visible")
            self.assertEqual(source[f"A{first}"].value, pd.Timestamp(2026, number, 1))
            self.assertAlmostEqual(source[f"E{first}"].value, 84.01)
            self.assertAlmostEqual(source[f"F{first}"].value, 13.1)
            self.assertEqual(source[f"G{first}"].value, (number - 1) * 7 + 2)
            self.assertIn(f"'Данные компрессора'!$E${first}:$E${first+1}", chart.series[0].yVal.numRef.f)
            self.assertIn(f"'Данные компрессора'!$F${first}:$F${first+1}", chart._charts[1].series[0].yVal.numRef.f)
            self.assertEqual(chart.anchor.to.col - chart.anchor._from.col, 18)
            self.assertEqual(chart.anchor.to.row - chart.anchor._from.row, 32)
            self.assertEqual(chart.anchor.editAs, "twoCell")
            label = chart.series[1]
            self.assertEqual(label.dLbls.spPr.solidFill.srgbClr, "FFFFFF")
            self.assertFalse(label.dLbls.showSerName)
            self.assertIsNotNone(label.xVal.numLit)
            self.assertIn("10,1 °С ≤ tнк ≤ 10,4 °С", label.tx.v)
            self.assertNotIn("ηoi", label.tx.v)
            self.assertIsNotNone(chart.series[0].trendline)
            self.assertIsNotNone(chart._charts[1].series[0].trendline)
            self.assertEqual(chart.graphical_properties.solidFill.srgbClr, "FFFFFF")
            self.assertFalse(chart.x_axis.delete)
            for part in chart._charts:
                axis = part.y_axis
                self.assertFalse(axis.delete)
                self.assertGreater(axis.majorUnit, 0)
                span = axis.scaling.max - axis.scaling.min
                self.assertLessEqual(span / axis.majorUnit, 10)
                self.assertLessEqual(span / axis.minorUnit, 50)
                self.assertEqual(axis.txPr.p[0].pPr.defRPr.solidFill.srgbClr, "000000")
                self.assertEqual(axis.txPr.p[0].pPr.defRPr.sz, 1600)
                values = part.series[0].yVal.numRef.numCache.pt
                self.assertTrue(all(axis.scaling.min <= point.v <= axis.scaling.max
                                    for point in values))
            self.assertIsNone(chart._charts[1].y_axis.majorGridlines)
            self.assertIsNone(chart._charts[1].y_axis.minorGridlines)
            for part in chart._charts:
                self.assertFalse(part.series[0].trendline.dispEq)
                self.assertFalse(part.series[0].trendline.dispRSqr)
        descriptions = [row[0].value for row in sheet.iter_rows(min_col=1, max_col=1)
                        if isinstance(row[0].value, str)]
        self.assertTrue(any("10.100 ≤ tнк ≤ 10.400" in text
                            for text in descriptions))
        self.assertTrue(all(cell.value is None for row in sheet.iter_rows(min_col=67, max_col=69)
                            for cell in row))
        self.assertAlmostEqual(sheet._charts[2].series[0].yVal.numRef.numCache.pt[0].v, 84.01)

    def test_trend_ends_use_extreme_plotted_dates_and_movable_shapes(self):
        dates = pd.date_range("2026-01-01 23:30", periods=5, freq="D")
        points = pd.DataFrame({"date": dates, "eta": [89, 90, 86, 88, 87],
                               "pi_k": [12, 13, 12.5, 12.2, 10.2]})
        top = pd.Series({"date_1": dates[1], "date_2": dates[3], "eta_1": 90,
                         "eta_2": 88, "pi_k_1": 13, "pi_k_2": 12.2})
        plot = CompressorPlot(1, points, top, 91., 91.1, 0., 1., 986.2, 989.7)
        expected = [(dates[0], 89.2, 12.86), (dates[-1], 86.8, 11.1)]

        preview = compressor_preview_figure(plot)
        left, right = preview.axes
        arrows = [text for text in left.texts if isinstance(text, Annotation)]
        self.assertEqual(len(arrows), 2)
        eta_low, eta_high = left.get_ylim()
        pi_low, pi_high = right.get_ylim()
        for idx, (date, eta, pi) in enumerate(expected):
            x = date2num(date.to_datetime64())
            self.assertEqual(left.lines[1].get_xdata()[idx], x)
            self.assertAlmostEqual(left.lines[1].get_ydata()[idx], eta)
            self.assertAlmostEqual(right.lines[1].get_ydata()[idx], pi)
            self.assertEqual(arrows[idx].xy[0], x)
            self.assertAlmostEqual(arrows[idx].xy[1], eta)
            self.assertAlmostEqual(arrows[idx].xyann[1], eta_low +
                                   (pi - pi_low) / (pi_high - pi_low) * (eta_high - eta_low))
            self.assertIn(f"{date:%d.%m.%Y}\nηoi = {eta:.1f} %\nπк = {pi:.1f}",
                          [text.get_text() for text in left.texts])

        book = Workbook()
        cells, _ = add_compressor_charts(book.active, [plot], 1)
        chart = book.active._charts[0]
        output = io.BytesIO()
        save_workbook_with_chart_shapes(book, output)
        with ZipFile(output) as archive:
            root = ET.fromstring(archive.read("xl/charts/chart1.xml"))
            relation_id = root.find("c:userShapes", NS).get(f"{{{NS['r']}}}id")
            relations = ET.fromstring(archive.read("xl/charts/_rels/chart1.xml.rels"))
            relation, = relations.findall(f"pr:Relationship[@Id='{relation_id}']", NS)
            self.assertEqual(relation.attrib["Type"], NS["r"] + "/chartUserShapes")
            drawing_path = "xl/" + relation.attrib["Target"].removeprefix("../")
            drawings = ET.fromstring(archive.read(drawing_path))
        self.assertEqual(drawings.tag, f"{{{NS['c']}}}userShapes")
        anchors = drawings.findall("cdr:relSizeAnchor", NS)
        self.assertEqual(len(anchors), 4)
        area = chart.layout.manualLayout
        eta_axis = chart.y_axis.scaling
        pi_axis = chart._charts[1].y_axis.scaling
        x_axis = chart.x_axis.scaling
        for idx, (date, eta, pi) in enumerate(expected):
            arrow = anchors[idx]
            self.assertIsNotNone(arrow.find("cdr:cxnSp", NS))
            line = arrow.find("cdr:cxnSp/cdr:spPr/a:ln", NS)
            for tag in ("a:headEnd", "a:tailEnd"):
                self.assertEqual(line.find(tag, NS).get("type"), "triangle")
            x = area.x + area.w * (to_excel(date) - x_axis.min) / (x_axis.max - x_axis.min)
            self.assertAlmostEqual(float(arrow.findtext("cdr:from/cdr:x", namespaces=NS)), x)
            self.assertAlmostEqual(float(arrow.findtext("cdr:to/cdr:x", namespaces=NS)), x)
            self.assertAlmostEqual(float(arrow.findtext("cdr:from/cdr:y", namespaces=NS)),
                                   area.y + area.h * (eta_axis.max - eta) / (eta_axis.max - eta_axis.min))
            self.assertAlmostEqual(float(arrow.findtext("cdr:to/cdr:y", namespaces=NS)),
                                   area.y + area.h * (pi_axis.max - pi) / (pi_axis.max - pi_axis.min))
            frame = anchors[idx + 2].find("cdr:sp/cdr:txBody", NS)
            self.assertEqual(["".join(p.itertext()) for p in frame.findall("a:p", NS)], [
                f"{date:%d.%m.%Y}", f"ηoi = {eta:.1f} %".replace(".", ","),
                f"πк = {pi:.1f}".replace(".", ","),
            ])
            self.assertIn(f"{date:%d.%m.%Y %H:%M}", cells[37 + idx][1][0])

    def test_eta_filter_preserves_unrounded_boundary_values_and_source(self):
        dates = pd.date_range("2026-01-01", periods=4, freq="h")
        values = pd.DataFrame({
            "date": dates, "vna": [86.2] * 4, "t": [10.0] * 4,
            "p": [990.0] * 4, "pi_k": [14.0] * 4,
            "eta_compressor": [84.0096, 84.0204, 84.89, 82.86],
        })
        original = values.copy(deep=True)
        periods = pd.DataFrame([{"period": 1, "date_start": dates[0], "date_end": dates[-1]}])
        table = pd.DataFrame([{
            "vna_interval": "86.0-87.0", "t_1": 10, "t_2": 10, "p_1": 990, "p_2": 990,
            "date_1": dates[0], "date_2": dates[1], "eta_1": 84.010, "eta_2": 84.020,
        }])
        table.attrs["period_number"] = 1
        plots = prepare_compressor_plots(values, periods, [table])
        self.assertEqual(plots[0].points.eta.tolist(), [84.0096, 84.0204])
        pd.testing.assert_frame_equal(values, original)

    def test_value_axes_cover_flat_single_and_wide_series(self):
        for eta, pi_k in (([85.0], [14.0]),
                          ([85.0, 85.0], [14.0, 14.0]),
                          ([82.0, 89.0], [12.5, 21.0])):
            with self.subTest(eta=eta):
                points = pd.DataFrame({
                    "date": pd.date_range("2026-01-01", periods=len(eta)),
                    "eta": eta, "pi_k": pi_k,
                })
                top = pd.Series({
                    "date_1": points.date.iloc[0], "date_2": points.date.iloc[-1],
                    "eta_1": eta[0], "eta_2": eta[-1],
                    "pi_k_1": pi_k[0], "pi_k_2": pi_k[-1],
                })
                plot = CompressorPlot(1, points, top, 86, 87, 10, 11, 990, 991, 2)
                book = Workbook()
                sheet = book.active
                add_compressor_charts(sheet, [plot], 1)
                chart = sheet._charts[0]
                for axis, values in ((chart.y_axis, eta),
                                     (chart._charts[1].y_axis, pi_k)):
                    self.assertLessEqual(axis.scaling.min, min(values))
                    self.assertGreaterEqual(axis.scaling.max, max(values))
                    self.assertGreater(axis.scaling.max, axis.scaling.min)
                    self.assertLessEqual(
                        (axis.scaling.max - axis.scaling.min) / axis.majorUnit, 10,
                    )
                    self.assertGreaterEqual(axis.majorUnit, 1)
                self.assertGreaterEqual(chart.y_axis.scaling.max - chart.y_axis.scaling.min, 6)
                self.assertGreaterEqual(chart._charts[1].y_axis.scaling.max - chart._charts[1].y_axis.scaling.min, 5)
                left, right = chart.y_axis.scaling, chart._charts[1].y_axis.scaling
                eta_bottom = (min(eta) - left.min) / (left.max - left.min)
                pi_top = (max(pi_k) - right.min) / (right.max - right.min)
                self.assertGreater(eta_bottom, pi_top)

    def test_short_and_long_periods_use_ten_percent_date_padding_and_readable_ticks(self):
        for days in (0, 22, 138, 365):
            with self.subTest(days=days):
                dates = pd.Series([pd.Timestamp("2026-01-01 12:00"),
                                   pd.Timestamp("2026-01-01 12:00") + pd.Timedelta(days=days)])
                points = pd.DataFrame({"date": dates, "eta": [86.09, 86.13], "pi_k": [13.35, 13.33]})
                top = pd.Series({"date_1": dates[0], "date_2": dates[1],
                    "eta_1": 86.09, "eta_2": 86.13, "pi_k_1": 13.35, "pi_k_2": 13.33})
                book = Workbook()
                add_compressor_charts(book.active,
                    [CompressorPlot(1, points, top, 85.3, 86.3, 27., 27.3, 997., 1001.7)], 1)
                chart = book.active._charts[0]
                self.assertEqual(hasattr(chart, "chart_shapes"), days > 0)
                for part in chart._charts:
                    self.assertEqual(part.series[0].trendline is not None, days > 0)
                axis = chart.x_axis
                expected = pd.Timedelta(days=max(1, days * .1))
                self.assertEqual(from_excel(axis.scaling.min), dates[0] - expected)
                self.assertEqual(from_excel(axis.scaling.max), dates[1] + expected)
                self.assertGreaterEqual(axis.majorUnit, 1)
                if days >= 22:
                    ticks = (axis.scaling.max - axis.scaling.min) / axis.majorUnit + 1
                    self.assertGreaterEqual(ticks, 8)
                    self.assertLessEqual(ticks, 10)

    def test_combined_data_sheet_handles_period_blocks_of_different_lengths(self):
        plots = []
        for number, count in enumerate((1, 4, 2), 1):
            dates = pd.date_range(pd.Timestamp(2026, number, 1), periods=count, freq="D")
            points = pd.DataFrame({"date": dates, "vna": 86.2, "t": 10., "p": 990.,
                                  "eta": 84. + number / 10, "pi_k": 14. + number / 10,
                                  "excel_row": [number * 100 + i for i in range(count)]})
            top = pd.Series({"date_1": dates[0], "date_2": dates[-1],
                "eta_1": points.eta.iloc[0], "eta_2": points.eta.iloc[-1],
                "pi_k_1": points.pi_k.iloc[0], "pi_k_2": points.pi_k.iloc[-1]})
            plots.append(CompressorPlot(number, points, top, 86, 87, 10, 10, 990, 990))
        originals = [plot.points.copy(deep=True) for plot in plots]
        book = Workbook(write_only=True)
        sheet = book.create_sheet("Графики")
        _, bottom = add_compressor_charts(sheet, plots, 1)
        for _ in range(bottom):
            sheet.append([])
        output = io.BytesIO()
        book.save(output)
        output.seek(0)
        saved = load_workbook(output)
        self.assertEqual(saved.sheetnames, ["Графики", "Данные компрессора"])
        source = saved["Данные компрессора"]
        for plot, original, chart, first in zip(plots, originals, saved["Графики"]._charts, (6, 14, 25)):
            last = first + len(original) - 1
            address = f"$E${first}" + (f":$E${last}" if last != first else "")
            self.assertEqual(chart.series[0].yVal.numRef.f,
                             f"'Данные компрессора'!{address}")
            for offset, expected in enumerate(original.itertuples(index=False)):
                self.assertEqual(source.cell(first + offset, 1).value, expected.date)
                self.assertAlmostEqual(source.cell(first + offset, 5).value, expected.eta)
                self.assertEqual(source.cell(first + offset, 7).value, expected.excel_row)
            pd.testing.assert_frame_equal(plot.points, original)


if __name__ == "__main__":
    unittest.main()
