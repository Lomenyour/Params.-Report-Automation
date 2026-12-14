"""Книга результатов: исходные значения, таблицы расчёта и графики."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
import os
import tempfile
from contextlib import suppress

import numpy as np
import pandas as pd
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import column_index_from_string, get_column_letter

from compressor_degradation_chart import compressor_empty_reason, compressor_tables_by_period
from data_assembly import AssembledData
from data_loader import _find_header_row
from excel_chart_shapes import save_workbook_with_chart_shapes
from pressure_chart import PressureChartData, write_pressure_sheet
from time_axis import normalize_half_hour_dates


@dataclass
class DataSheetValues:
    """Снимок первого листа книги, включая исходную шапку и порядок строк."""

    values: pd.DataFrame
    header_row: int

    def apply_headers(self,headers):
        # Previously unnamed numeric columns need object dtype before adding
        # a confirmed label; pandas 3 rejects implicit string upcasts.
        self.values=self.values.astype(object)
        for index in range(len(self.values.columns)):
            column=get_column_letter(index+1)
            if column in headers:self.values.iat[self.header_row,index]=headers[column]

    def apply_economic_result(self,result,date_column):
        """Write the app's losses, never cached legacy Excel loss formulas."""
        from data_assembly import apply_economic_columns
        from openpyxl.utils import column_index_from_string
        frame=self.values.iloc[self.header_row+1:].copy().astype(object)
        frame.columns=[get_column_letter(i+1) for i in range(len(frame.columns))]
        dates=normalize_half_hour_dates(pd.to_datetime(frame[date_column],errors='coerce'))
        selected=frame.loc[dates.notna()].copy();positions=selected.index
        selected.index=pd.DatetimeIndex(dates.loc[dates.notna()])
        headers={get_column_letter(i+1):None if pd.isna(value) else str(value)
                 for i,value in enumerate(self.values.iloc[self.header_row])}
        data=AssembledData(selected,headers,0,0,{},[])
        apply_economic_columns(data,result)
        for column,header in headers.items():
            if not header or header.strip().lower() not in ('перерасход','перерасход газа','перерасход топлива','недовыработка'):
                continue
            for output in (column,get_column_letter(column_index_from_string(column)+1)):
                if output not in data.values:continue
                i=column_index_from_string(output)-1
                if i>=len(self.values.columns):self.values[i]=None
                destination=self.values.columns[i]
                self.values[destination]=self.values[destination].astype(object)
                self.values.loc[positions,destination]=data.values[output].to_numpy()

    def apply_correction_profile(self, profile):
        """Применяет все именованные коэффициенты; готовую термодинамику сохраняет."""
        from data_assembly import calculate_data_columns
        from openpyxl.utils import column_index_from_string
        frame = self.values.iloc[self.header_row + 1:].copy()
        frame.columns = [get_column_letter(i+1) for i in range(len(frame.columns))]
        selected = frame.loc[pd.to_datetime(frame["B"],errors="coerce").notna()].copy()
        # Та же поддержка старого расположения, что и в assemble_sensor_data,
        # но только в рабочей копии: исходная AC и AD в экспорте не меняются.
        if "AD" in selected and pd.isna(self.values.iat[self.header_row,29]):
            shifted = selected["AC"].isna() & selected["AD"].notna()
            if shifted.any():
                selected["AC"] = selected["AC"].astype(object)
                selected.loc[shifted,"AC"] = selected.loc[shifted,"AD"]
                print(f"Для поправки давления ух.газов использована AD вместо пустой AC: {int(shifted.sum())} строк; исходные колонки сохранены.")
        headers = {get_column_letter(i+1): value for i,value in enumerate(self.values.iloc[self.header_row]) if pd.notna(value)}
        data = AssembledData(selected, headers, 0, 0, {}, [])
        calculate_data_columns(data, profile, thermodynamics=False)
        outputs = ("D","H","N","O","S","T","U","Y","AE","AI","AN",
                   "AJ","AK","AL","AQ","AT","AV","AX","AR","AU","AW")
        for column in outputs:
            index = column_index_from_string(column)-1
            if index >= len(self.values.columns):
                raise ValueError(f"В принятой структуре СызТЭЦ нет колонки {column}.")
            destination = self.values.columns[index]
            self.values[destination] = self.values[destination].astype(object)
            self.values.loc[selected.index,destination] = selected[column].to_numpy()

    def apply_gas_profile(self, profile):
        """Обновляет газозависимые столбцы только датированных строк текущей книги."""
        from data_assembly import recalculate_gas_columns
        frame = self.values.iloc[self.header_row + 1:].copy()
        frame.columns = [get_column_letter(i + 1) for i in range(len(frame.columns))]
        dated = pd.to_datetime(frame["B"], errors="coerce").notna()
        selected = frame.loc[dated].copy()
        recalculate_gas_columns(selected, profile)
        outputs = ("AJ", "AK", "AL", "AQ", "AT", "AV", "AX", "AR", "AU", "AW")
        from openpyxl.utils import column_index_from_string
        for column in outputs:
            index = column_index_from_string(column) - 1
            if index >= len(self.values.columns):
                raise ValueError(f"В структуре книги СызТЭЦ нет расчётной колонки {column}.")
            destination = self.values.columns[index]
            self.values[destination] = self.values[destination].astype(object)
            self.values.loc[selected.index, destination] = selected[column].to_numpy()

    def as_headered_frame(self) -> pd.DataFrame:
        frame = self.values.iloc[self.header_row + 1:].copy()
        frame.columns = self.values.iloc[self.header_row].tolist()
        frame = frame.reset_index(drop=True).infer_objects()
        frame.attrs["excel_header_row"] = self.header_row
        return frame


def read_data_sheet(path: str | Path) -> DataSheetValues:
    with pd.ExcelFile(path, engine="calamine") as book:
        if not book.sheet_names or book.sheet_names[0] != "Данные":
            raise ValueError("Первый лист основной книги должен называться «Данные».")
        values = book.parse("Данные", header=None)
    header_row = _find_header_row(values.head(25))
    if header_row is None:
        raise ValueError("На листе «Данные» не найдена строка заголовков.")
    return DataSheetValues(values, header_row)


def compressor_result_table(period, result):
    if result is None or result.empty:
        table = pd.DataFrame({"Сообщение": [compressor_empty_reason(result)]})
    else:
        table = result.drop(columns=["share_percent"], errors="ignore")
    table.attrs.update(period_number=period, vna_top10=True)
    return table


def collect_result_tables(
    periods: pd.DataFrame,
    output_tables: dict,
    vna_results: list[pd.DataFrame],
    economics_table: pd.DataFrame,
) -> list[tuple[str, pd.DataFrame | None]]:
    """Все строки табличных результатов без экранных разделителей колонок."""
    sections: list[tuple[str, pd.DataFrame | None]] = []
    if periods is not None and not periods.empty:
        period_columns = {
            "period": "Период", "date_start": "Начало", "date_end": "Конец",
            "records": "Количество записей", "duration_days": "Длительность, суток",
        }
        selected = [col for col in period_columns if col in periods]
        sections.append(("Периоды расчёта", periods[selected].rename(columns=period_columns)))
    sections.append(("Параметры на границах периодов", output_tables.get("boundary")))
    vna_by_period = compressor_tables_by_period(vna_results)
    numbers = periods["period"].tolist() if periods is not None and "period" in periods else list(vna_by_period)
    for period in numbers:
        sections.append((
            f"Период {period}: TOP-10 интервалов ВНА",
            compressor_result_table(int(period), vna_by_period.get(period)),
        ))
    if not numbers:
        sections.append(("TOP-10 интервалов ВНА", None))
    sections.extend([
        ("Дельты по регрессиям", output_tables.get("delta")),
        ("Наработка и пороги", output_tables.get("nominal_hours")),
        ("Экономика", economics_table),
    ])
    return sections


_HEADER_FILL = PatternFill("solid", fgColor="24476A")
_TITLE_FILL = PatternFill("solid", fgColor="DFEAF4")
_ALT_FILL = PatternFill("solid", fgColor="F4F7FA")
_VALUE_FONT = Font(name="Calibri", size=11, color="172B3A")
_BOLD_FONT = Font(name="Calibri", size=11, bold=True, color="172B3A")
_HEADER_FONT = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
_VALUE_ALIGNMENT = Alignment(vertical="center")
_WRAP_ALIGNMENT = Alignment(vertical="center", wrap_text=True)


def _cell(sheet, value, *, header=False, title=False, total=False, alternate=False):
    if isinstance(value, np.generic):
        value = value.item()
    if value is None or pd.isna(value):
        value = None
    elif isinstance(value, float) and not np.isfinite(value):
        value = None
    elif isinstance(value, pd.Timestamp):
        value = value.to_pydatetime()
    elif isinstance(value, pd.Timedelta):
        value = value.to_pytimedelta()
    cell = WriteOnlyCell(sheet, value=value)
    # Значения, начинающиеся с '=', остаются текстом, а не формулой Excel.
    if isinstance(value, str) and value.startswith("="):
        cell.data_type = "s"
    cell.font = _HEADER_FONT if header else _BOLD_FONT if title or total else _VALUE_FONT
    cell.alignment = _WRAP_ALIGNMENT if header or title else _VALUE_ALIGNMENT
    if header:
        cell.fill = _HEADER_FILL
    elif title or total:
        cell.fill = _TITLE_FILL
    elif alternate:
        cell.fill = _ALT_FILL
    if isinstance(value, (datetime, date)):
        cell.number_format = "dd-mm-yyyy hh:mm"
    elif isinstance(value, float):
        cell.number_format = "0.000"
    elif isinstance(value, int):
        cell.number_format = "0"
    return cell


def _write_data_sheet(book: Workbook, data: AssembledData | DataSheetValues) -> tuple:
    sheet = book.create_sheet("Данные")
    if isinstance(data, DataSheetValues):
        frame = data.values
        header_row = data.header_row
        rows = frame.itertuples(index=False, name=None)
        headers = frame.iloc[header_row].tolist()
        row_count, column_count = frame.shape
    else:
        from openpyxl.utils import column_index_from_string
        column_count = max(column_index_from_string(col) for col in data.values)
        letters = [get_column_letter(index) for index in range(1, column_count + 1)]
        headers = [data.headers.get(col) for col in letters]
        header_row = 0
        from itertools import chain
        extra = data.undated_rows
        rows = chain(
            [headers], data.values.reindex(columns=letters).itertuples(index=False, name=None),
            extra.reindex(columns=letters).itertuples(index=False, name=None)
            if extra is not None else (),
        )
        row_count = len(data.values) + 1 + (len(extra) if extra is not None else 0)
    sheet.freeze_panes = f"B{header_row + 2}"
    sheet.auto_filter.ref = f"A{header_row + 1}:{get_column_letter(column_count)}{row_count}"
    sheet.sheet_view.showGridLines = False
    for index, header in enumerate(headers, start=1):
        text = "" if pd.isna(header) else str(header)
        sheet.column_dimensions[get_column_letter(index)].width = (
            22 if index == 2 else min(26, max(13, len(text) + 2))
        )
    sheet.row_dimensions[header_row + 1].height = 42
    for index, row in enumerate(rows):
        sheet.append([_cell(sheet, value, header=index == header_row) for value in row])
    return headers, header_row, row_count


def _write_tables_sheet(book: Workbook, sections: list[tuple[str, pd.DataFrame | None]]) -> None:
    sheet = book.create_sheet("Таблицы")
    sheet.sheet_view.showGridLines = False
    sheet.freeze_panes = "A3"
    max_columns = max((len(table.columns) for _, table in sections if table is not None), default=1)
    for index in range(max_columns):
        width = 14
        for _, table in sections:
            if table is None or index >= len(table.columns):
                continue
            values = table.iloc[:, index]
            width = max(width, min(28, len(str(table.columns[index])) + 2))
            if pd.api.types.is_datetime64_any_dtype(values):
                width = max(width, 22)
            elif not pd.api.types.is_numeric_dtype(values):
                width = max(width, min(28, max((len(str(v)) + 2 for v in values.dropna()), default=0)))
        sheet.column_dimensions[get_column_letter(index + 1)].width = width
    row_number = 0
    for title, table in sections:
        count = max(1, len(table.columns)) if table is not None else 1
        sheet.merged_cells.add(
            f"A{row_number + 1}:{get_column_letter(max(count, 3))}{row_number + 1}"
        )
        sheet.row_dimensions[row_number + 1].height = 30
        sheet.append([_cell(sheet, title, title=True)] + [
            _cell(sheet, None, title=True) for _ in range(max(count, 3) - 1)
        ])
        row_number += 1
        if table is None or table.empty:
            sheet.append([_cell(sheet, "Нет данных")])
            row_number += 1
        else:
            sheet.row_dimensions[row_number + 1].height = 60
            sheet.append([_cell(sheet, str(col), header=True) for col in table.columns])
            row_number += 1
            for index, row in enumerate(table.itertuples(index=False, name=None)):
                total = any(
                    isinstance(value, str) and (
                        value.strip().upper() == "ИТОГО" or value.startswith("Средневзвеш")
                    ) for value in row
                )
                sheet.append([_cell(sheet, value, total=total, alternate=index % 2 == 1) for value in row])
                row_number += 1
        sheet.append([])
        sheet.append([])
        row_number += 2


def save_result_workbook(
    data: AssembledData | DataSheetValues,
    sections: list[tuple[str, pd.DataFrame | None]],
    output_path: str | Path,
    *, pressure_chart: PressureChartData | None = None,
    correction_sheet=None, gas_passport=None, correction_profile=None, book_profile=None,
) -> Path:
    """Пишет новую книгу атомарно, сохраняя прежний файл при ошибке экспорта."""
    path = Path(output_path)
    if path.suffix.lower() != ".xlsx":
        raise ValueError("Книга результатов должна иметь расширение .xlsx.")
    path.parent.mkdir(parents=True, exist_ok=True)
    book = Workbook(write_only=True)
    temporary = None
    try:
        layout = _write_data_sheet(book, data)
        _write_tables_sheet(book, sections)
        write_pressure_sheet(book, *layout, pressure_chart)
        from correction_sheet import write_correction_sheet
        from workbook_gas import WorkbookGas, write_workbook_gas
        fallback = isinstance(gas_passport, WorkbookGas)
        write_correction_sheet(book, correction_sheet, None if fallback else gas_passport, correction_profile)
        if fallback:
            if isinstance(data, AssembledData):
                dates = data.values.index
            else:
                date_column = next(row['column'] for row in book_profile['columns'] if row['role'] == 'date')
                dates = data.values.iloc[data.header_row + 1:, column_index_from_string(date_column) - 1]
            write_workbook_gas(book, gas_passport, dates)
        if book_profile is not None:
            import json
            from workbook_profile import PROFILE_SHEET, MARKER
            profile_sheet=book.create_sheet(PROFILE_SHEET)
            encoded=json.dumps(book_profile,ensure_ascii=False,allow_nan=False)
            for offset in range(0,len(encoded),30000):
                profile_sheet.append([MARKER if offset==0 else None,encoded[offset:offset+30000]])
            profile_sheet.sheet_state='hidden'
        with tempfile.NamedTemporaryFile(prefix=".gtu_result_", suffix=".xlsx", dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
        save_workbook_with_chart_shapes(book, temporary)
        os.replace(temporary, path)
    finally:
        for sheet in book.worksheets:
            if not sheet.closed:
                with suppress(Exception):
                    sheet.close()
        book.close()
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return path
