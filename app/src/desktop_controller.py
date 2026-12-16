"""Адаптер существующего сценария к Qt/HTML. Расчётные функции не копируются."""
from __future__ import annotations

import base64
from dataclasses import asdict, replace
import inspect
import io
import json
from pathlib import Path
import queue
import threading
import time
import traceback
import types

from PySide6.QtCore import QCoreApplication, QEventLoop, QObject, QThread, QTimer, Signal, Slot
from PySide6.QtWidgets import QFileDialog, QMessageBox
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.dates import date2num, num2date

import app as workflow
import chart_events_ui as events_ui
from chart_events import (PERIOD_EVENT_PRESETS, PeriodEvent, format_chart_events,
                          period_event_slots, position_period_events)
from station_profiles import StationTariffs, sensor_target_columns, unit_number
from ui_theme import RESULT_TABS
from gas_passport_ui import passport_fields, passport_from_fields, history_rows, history_from_rows
from gas_composition import ch_model
from parameter_mapping import parameter_targets, PRESSURE_UNITS, UNIT_CATALOG, canonical_unit
from correction_profiles_ui import correction_groups, profile_from_fields
from workbook_mapping_ui import dialog_payload, corrections_payload, merge_mapping_rows, formula_view
from workbook_profile import confirm as confirm_book
from compressor_degradation_chart import (
    compressor_empty_reason, compressor_pair_point_counts, compressor_tables_by_period,
    prepare_compressor_plots, selected_compressor_pairs,
)
from compressor_preview import render_compressor_preview
from degradation_preview import degradation_preview
from economics import ANNUALIZATION_LABELS, ANNUALIZE_OPERATING, LocalEconomicsThresholds
from fuel_selection import AnalysisSelection
from pressure_probe import pressure_probe_payload
from rh_display import rh_preview
from time_axis import DateValidationError
from vna_regression import VNARegressionChoice
from vna_units import vna_unit
from workbook_gas import FIELDS as FALLBACK_GAS_FIELDS, WorkbookGasSettings


# Это те же code objects, что и у проверенного сценария. Меняется только
# окружение UI: диалоги и переменные вместо Tkinter общаются с Qt WebChannel.
WORKFLOW_METHODS = (
    "_invalidate_results", "_update_input_controls", "_set_tariff_fields", "_apply_station",
    "_on_station_changed", "_selected_turbine", "_on_unit_changed", "_on_mode_changed", "_on_raw_sheet_changed",
    "clear_raw_file", "choose_file", "review_chart_events", "_clear_mapping",
    "review_book_mapping", "_ensure_book_mapping",
    "choose_raw_file", "review_mapping", "start_calculation", "_parse_tariff",
    "_calculation_worker", "_poll_output", "_periods_text", "_format_cell", "review_gas_passport", "review_corrections",
    "_build_vna_overview", "_show_results", "generate_excel_report",
    "generate_word_report", "_start_export", "_export_worker", "_show_export_result", "_prepare_gas_profile",
)


def reuse_function(function, replacements):
    """Сохраняет байткод и defaults; подменяет только зависимости представления."""
    context = dict(function.__globals__)
    context.update(replacements)
    result = types.FunctionType(function.__code__, context, function.__name__,
                                function.__defaults__, function.__closure__)
    result.__kwdefaults__ = function.__kwdefaults__
    return result


class Value:
    def __init__(self, value="", changed=lambda: None):
        self.value, self.changed = str(value), changed

    def get(self):
        return self.value

    def set(self, value):
        self.value = str(value)
        self.changed()


class Control:
    """Небольшая модель состояния прежнего виджета, без второго окна Tk."""
    def __init__(self, changed=lambda: None, **attributes):
        self.attributes = attributes
        self.changed = changed

    def configure(self, **attributes):
        self.attributes.update(attributes)
        self.changed()

    def __getitem__(self, name):
        return self.attributes[name]

    def pack(self, **_options):
        self.configure(visible=True)

    def pack_forget(self):
        self.configure(visible=False)

    def start(self, _interval):
        self.configure(active=True)

    def stop(self):
        self.configure(active=False)


class Selection:
    def __init__(self, controller):
        self.controller = controller
        self.key = "pressure"

    def select(self, key=None):
        if key is not None:
            self.key = key
            self.controller.changed()
        return self.key


class FileDialogs:
    def __init__(self, window):
        self.window = window

    @staticmethod
    def _filters(options):
        return ";;".join(f"{title} ({patterns})" for title, patterns in options["filetypes"])

    def askopenfilename(self, **options):
        return QFileDialog.getOpenFileName(self.window, options["title"],
                                           options.get("initialdir", ""), self._filters(options))[0]

    def asksaveasfilename(self, **options):
        dialog = QFileDialog(self.window, options["title"], options.get("initialdir", ""))
        dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        dialog.setNameFilter(self._filters(options))
        dialog.setDefaultSuffix(options.get("defaultextension", "").lstrip("."))
        dialog.selectFile(options.get("initialfile", ""))
        return dialog.selectedFiles()[0] if dialog.exec() else ""


class Messages:
    def __init__(self, window):
        self.window = window

    def showerror(self, title, text, **_options):
        QMessageBox.critical(self.window, title, text)

    def showwarning(self, title, text, **_options):
        QMessageBox.warning(self.window, title, text)

    def showinfo(self, title, text, **_options):
        QMessageBox.information(self.window, title, text)


class Dialog:
    def __init__(self, controller, payload):
        self.controller, self.payload = controller, payload
        self.result = None
        self.loop = QEventLoop(controller.window)

    def destroy(self):
        self.controller.dialog = None
        self.controller.dialog_changed.emit("null")
        self.loop.quit()


class PeriodEventsDialog(Dialog):
    def __init__(self, controller):
        super().__init__(controller, {"kind": "periodEvents", "title": "События на перепадах"})
        chart = controller.last_result.pressure_chart
        self.slots = period_event_slots(chart.periods)
        self.payload.update(presets=PERIOD_EVENT_PRESETS, slots=[
            {"key": number, "text": title} for number, title in self.slots.items()
        ])

    def refresh(self):
        events = getattr(self.controller.last_result.pressure_chart, "period_events", ())
        self.payload["events"] = [
            {"text": event.label, "place": self.slots[event.before_period]} for event in events
        ]
        self.controller.dialog_changed.emit(json.dumps(self.payload, ensure_ascii=False))

    def accept(self, payload):
        controller = self.controller
        snapshot = controller.last_result
        chart = snapshot.pressure_chart
        events = getattr(chart, "period_events", ())
        action = payload.get("action")
        if action == "add":
            slot, text = payload.get("slot"), payload.get("text")
            if type(slot) is not int or slot not in self.slots or not isinstance(text, str) or not text.strip():
                return
            events += (PeriodEvent(slot, text.strip()),)
        elif action == "remove":
            index = payload.get("index")
            if type(index) is not int or not 0 <= index < len(events):
                return
            events = events[:index] + events[index + 1:]
        else:
            return
        controller.last_result = replace(snapshot, pressure_chart=replace(chart, period_events=events))
        controller.publish_state()
        self.refresh()


class VNARegressionDialog(Dialog):
    def __init__(self, controller, *, compressor=False):
        self.snapshot = snapshot = controller.last_result
        chart = snapshot.pressure_chart
        self.compressor = compressor
        self.title = "ВНА для ТОП-10" if compressor else "ВНА для регрессий"
        self.unit = vna_unit(chart.rh_values if chart.rh_values is not None else chart.degradation_values)
        choices = chart.compressor_vna_choices if compressor else snapshot.vna_regression_choices
        if compressor:
            counts = chart.compressor_source["period"].value_counts()
        else:
            summaries = snapshot.vna_regression_summary.set_index("Период").to_dict("index")
        self.numbers = set()
        periods = []
        for row in chart.periods.itertuples(index=False):
            number = int(row.period)
            self.numbers.add(number)
            if compressor:
                window = chart.compressor_vna_windows.get(number)
                rule = (window.label if window is not None else "Нет пригодных значений ВНА"
                        if number in choices else "Автоматический подбор ТОП-10")
                summary = {"compressor_rule": rule, "rows": int(counts.get(number, 0))}
            else:
                summary = summaries[number]
            periods.append({
                "number": number,
                "dates": f"{row.date_start:%d.%m.%Y} – {row.date_end:%d.%m.%Y}",
                "choice": asdict(choices.get(number, VNARegressionChoice(unit=self.unit))),
                "summary": summary,
            })
        super().__init__(controller, {"kind": "vnaRegressions", "title": self.title,
                                     "periods": periods, "vna_unit": self.unit, "compressor": compressor})

    def accept(self, payload):
        choices = {}
        try:
            for row in payload.get("choices", []):
                number = row["period"]
                if type(number) is not int or number not in self.numbers or number in choices:
                    raise ValueError("Проверьте список периодов.")
                try:
                    choices[number] = VNARegressionChoice(row["mode"], row.get("lower"), row.get("upper"), unit=self.unit)
                except ValueError as error:
                    raise ValueError(f"Период {number}. {error}") from error
            if set(choices) != self.numbers:
                raise ValueError("Выберите режим ВНА для каждого периода.")
        except (ValueError, TypeError, KeyError) as error:
            self.controller.messages.showerror(self.title, str(error))
            return
        self.destroy()
        if self.snapshot is self.controller.last_result:
            if self.compressor:
                self.controller._start_compressor_vna(choices)
            else:
                self.controller._start_vna_regressions(choices)


class TariffsDialog(Dialog):
    def __init__(self, controller):
        self.snapshot = controller.last_result
        note = self.snapshot.report_data.get("station", {}).get("name") or controller.station_var.get()
        values = {key: workflow.tariff_input_value(value)
                  for key, value in asdict(self.snapshot.station_tariffs).items()}
        super().__init__(controller, {"kind": "tariffs", "title": "Изменить тарифы",
                                      "note": note, "values": values})

    def accept(self, payload):
        controller = self.controller
        if self.snapshot is not controller.last_result or not controller._can_edit_tariffs():
            self.destroy()
            return
        try:
            values = payload["values"]
            tariffs = StationTariffs(
                controller._parse_tariff(values["gas_rub_per_nm3"], "тарифа газа"),
                controller._parse_tariff(values["electricity_rub_per_mwh"], "тарифа электроэнергии"),
                controller._parse_tariff(values["electricity_cost_rub_per_mwh"], "себестоимости электроэнергии"),
            )
        except (KeyError, TypeError):
            controller.messages.showerror("Ошибка тарифа", "Заполните все три тарифа.")
            return
        except ValueError as error:
            controller.messages.showerror("Ошибка тарифа", str(error))
            return
        self.destroy()
        if tariffs == self.snapshot.station_tariffs:
            controller._set_tariff_fields(tariffs)
            return
        controller._start_snapshot_update(lambda: self.snapshot.with_tariffs(tariffs), "Пересчёт экономики")


class EconomicsThresholdsDialog(Dialog):
    def __init__(self, controller):
        self.snapshot = snapshot = controller.last_result
        chart = snapshot.pressure_chart
        self.unit = vna_unit(chart.rh_values)
        self.numbers = set(snapshot.automatic_economics_thresholds)
        periods = []
        for row in chart.periods.itertuples(index=False):
            number = int(row.period)
            periods.append({
                "number": number,
                "dates": f"{row.date_start:%d.%m.%Y} – {row.date_end:%d.%m.%Y}",
                "automatic": asdict(snapshot.automatic_economics_thresholds[number]),
                "manual": asdict(snapshot.local_economics_thresholds.get(number, LocalEconomicsThresholds())),
            })
        super().__init__(controller, {"kind": "economicsThresholds", "title": "Изменить местные пороги",
                                      "periods": periods, "vna_unit": self.unit})

    def accept(self, payload):
        controller = self.controller
        if self.snapshot is not controller.last_result or not controller._can_edit_economics_thresholds():
            self.destroy()
            return
        thresholds = {}
        try:
            for row in payload["periods"]:
                number = row["period"]
                if type(number) is not int or number not in self.numbers or number in thresholds:
                    raise ValueError("Проверьте список периодов.")
                try:
                    thresholds[number] = LocalEconomicsThresholds.from_values(
                        row["power"], row["vna"], self.unit,
                        power_upper=row.get("power_upper"), vna_upper=row.get("vna_upper"))
                    thresholds[number].resolve(self.snapshot.automatic_economics_thresholds[number])
                except ValueError as error:
                    raise ValueError(f"Период {number}. {error}") from error
            if set(thresholds) != self.numbers:
                raise ValueError("Проверьте список периодов.")
        except (KeyError, TypeError):
            controller.messages.showerror("Местные пороги", "Проверьте поля для каждого периода.")
            return
        except ValueError as error:
            controller.messages.showerror("Местные пороги", str(error))
            return
        self.destroy()
        overrides = {number: values for number, values in thresholds.items()
                     if values.active}
        if overrides != self.snapshot.local_economics_thresholds:
            controller._start_snapshot_update(
                lambda: self.snapshot.with_local_economics_thresholds(overrides), "Пересчёт экономики по местным порогам")


class AnalysisSelectionDialog(Dialog):
    def __init__(self, controller):
        self.snapshot = controller.last_result
        selection = self.snapshot.analysis_selection
        super().__init__(controller, {
            "kind": "analysisSelection", "title": "Отбор расхода и РХ",
            "fuel_start": str(selection.fuel.dates.start or ""),
            "fuel_end": str(selection.fuel.dates.end or ""),
            "minimum": selection.fuel.minimum, "maximum": selection.fuel.maximum,
            "rh_start": str(selection.rh_dates.start or ""),
            "rh_end": str(selection.rh_dates.end or ""),
            "hourly": selection.hourly,
            "flow_unit": self.snapshot.pressure_chart.rh_values.attrs.get('fuel_flow_unit', ''),
        })

    def accept(self, payload):
        controller = self.controller
        if self.snapshot is not controller.last_result or not controller._can_edit_tariffs():
            self.destroy()
            return
        try:
            selection = AnalysisSelection.from_fields(payload)
        except ValueError as error:
            controller.messages.showerror("Отбор расхода и РХ", str(error))
            return
        self.destroy()
        if selection != self.snapshot.analysis_selection:
            controller._start_snapshot_update(
                lambda: self.snapshot.with_analysis_selection(selection), "Пересчёт по выбранному отбору")


class MappingDialog(Dialog):
    def __init__(self, parent, suggestions, target_headers, source_headers,
                 verified_duplicates, station_id):
        super().__init__(parent, {"kind": "mapping", "title": "Соответствие каналов датчиков"})
        self._target_headers, self._source_headers = target_headers, source_headers
        self._verified_duplicates = verified_duplicates
        self._allowed_targets = sensor_target_columns(station_id, parent.station_repository)
        self._allowed_targets |= set(parameter_targets(target_headers, station_id).values())
        self._parameter_columns = getattr(parent, 'book_setup', None).sensor_columns if getattr(parent, 'book_setup', None) else {}
        if self._parameter_columns:
            self._allowed_targets = set(self._parameter_columns.values())
        self._suggestions = {item.source: item for item in suggestions}
        self._station_id = station_id
        self._unit_rows = {item.source: (Value(canonical_unit(item.source_unit)), Value(canonical_unit(item.target_unit))) for item in suggestions}
        self._rows = []
        for suggestion in suggestions:
            header = target_headers.get(suggestion.target)
            text = 'Не учитывать' if suggestion.status == 'ignored' else "" if suggestion.status == "deferred" else f"{suggestion.target} — {header}" if suggestion.target and header else suggestion.target
            self._rows.append((suggestion.source, Value(text), Value(f"{suggestion.factor:.10g}")))
        self.payload.update(
            note=getattr(parent, "mapping_source_note", "") + ' Каналы «Не учитывать» не импортируются в расчётную таблицу.',
            choices=['Не учитывать']+[f"{column} — {header}" for column, header in target_headers.items()
                     if header and column in self._allowed_targets],
            pressure_units=PRESSURE_UNITS,
            unit_catalog=UNIT_CATALOG,
            rows=[{"source": source, "target": target.get(), "factor": factor.get(), "offset": self._suggestions[source].offset,
                   "description": getattr(parent, "mapping_channel_info", {}).get(source, {}).get("description", ""),
                   "declared_unit": getattr(parent, "mapping_channel_info", {}).get(source, {}).get("unit", ""),
                   "source_unit": self._unit_rows[source][0].get(), "target_unit": self._unit_rows[source][1].get()}
                  for source, target, factor in self._rows],
        )
        self._accept = types.MethodType(reuse_function(
            workflow.MappingDialog._accept, {"messagebox": parent.messages}), self)

    def accept(self, payload):
        rows = payload.get("rows", [])
        if len(rows) != len(self._rows):
            return
        for (_, target, factor), values in zip(self._rows, rows):
            target.set(values.get("target", ""))
            factor.set(values.get("factor", ""))
        for (source, _, _), values in zip(self._rows, rows):
            for field, variable in zip(("source_unit", "target_unit"), self._unit_rows[source]):
                variable.set(values.get(field, variable.get()))
        self._accept()


class BookMappingDialog(Dialog):
    def __init__(self,parent,layout,rows,station,unit):
        super().__init__(parent,dialog_payload(layout,rows))
        self.layout,self.rows,self.station,self.unit=layout,rows,station,unit
        self.payload['unit_catalog']=UNIT_CATALOG

    def accept(self,payload):
        try:
            rows=merge_mapping_rows(self.layout,self.rows,payload.get('rows',[]))
            self.result=confirm_book(self.layout,self.station,self.unit,rows,save=False)
        except (ValueError,KeyError,TypeError) as error:
            self.controller.messages.showerror('Проверьте основную книгу',str(error))
            return
        self.destroy()


class BookCorrectionsDialog(Dialog):
    def __init__(self,parent,setup):
        super().__init__(parent,corrections_payload(setup))
        parent.dialog=self
        parent.dialog_changed.emit(json.dumps(self.payload,ensure_ascii=False))

    def accept(self,payload):
        self.destroy()


class EventsDialog(Dialog):
    def __init__(self, parent, events, book_name):
        super().__init__(parent, {"kind": "events", "title": "События на графике",
                                  "book": book_name, "text": format_chart_events(events)})
        self.editor = types.SimpleNamespace(get=lambda *_args: self.text)
        self.text = self.payload["text"]
        self._apply = types.MethodType(reuse_function(
            events_ui.ChartEventsDialog._apply, {"messagebox": parent.messages}), self)

    def accept(self, payload):
        self.text = str(payload.get("text", ""))
        self._apply()


class GasPassportDialog(Dialog):
    def __init__(self, parent, passport, station_id, unit, station_name, *, fallback=None):
        super().__init__(parent, {"kind": "gasPassport", "title": f"Паспорт газа — {station_name} ГТ-{unit}",
                                  "entries": history_rows(passport), "empty_fields": passport_fields(None),
                                  'ch_model':ch_model(),
                                  "warning": passport.composition_warning if passport else ""})
        self.station_id, self.unit = station_id, unit
        if fallback is not None:
            self.payload['fallback'] = {'enabled': fallback.settings is not None,
                'values': asdict(fallback.settings or WorkbookGasSettings()),
                'fields': FALLBACK_GAS_FIELDS,
                'methane': fallback.components.get('Methane'), 'summary': fallback.summary()}

    def accept(self, payload):
        try:
            if payload.get('withoutPassport') and 'fallback' in self.payload:
                self.result = WorkbookGasSettings.from_fields(payload.get('fallbackValues', {}))
            elif 'entries' in payload:
                self.result = history_from_rows(payload['entries'], self.station_id, self.unit)
            else:
                self.result = passport_from_fields(payload.get('values', {}), self.station_id, self.unit)
        except ValueError as error:
            self.controller.messages.showerror("Паспорт газа", str(error))
            return
        self.destroy()


class CorrectionDialog(Dialog):
    def __init__(self, parent, profile, station_id, unit, station_name):
        super().__init__(parent, {"kind":"corrections", "title":f"Поправки — {station_name} ГТ-{unit}",
            "groups":correction_groups(profile), "source":profile.source if profile else "Новый профиль",
            "revision":profile.revision if profile else 0})
        self.profile, self.station_id, self.unit = profile, station_id, unit

    def accept(self, payload):
        try:
            self.result = profile_from_fields(payload.get("values",{}), self.station_id,self.unit,self.profile)
        except ValueError as error:
            self.controller.messages.showerror("Поправки",str(error))
            return
        self.destroy()


class PreviewEvents(QObject):
    completed = Signal(object)


class AlgorithmEvents(QObject):
    progress = Signal(object, str)
    completed = Signal(object)


class DesktopController(QObject):
    state_changed = Signal(str)
    view_changed = Signal(str)
    log_changed = Signal(str)
    dialog_changed = Signal(str)

    def __init__(self, window):
        super().__init__(window)
        self.window, self.closed, self.ready = window, False, False
        self._dirty = False
        self.views, self.figures, self.logs = {}, {}, ""
        self._top10_results, self._top10_mode = [], "table"
        self._compressor_preview_cache, self._compressor_preview_busy = {}, False
        self._compressor_point_counts, self._compressor_point_counts_key = {}, None
        self._preview_events = PreviewEvents(self)
        self._preview_events.completed.connect(self._finish_compressor_previews)
        self._algorithm_events = AlgorithmEvents(self)
        self._compressor_algorithm_job = None
        self._algorithm_events.progress.connect(self._algorithm_progress)
        self._algorithm_events.completed.connect(self._finish_compressor_algorithm)
        self._snapshot_events = PreviewEvents(self)
        self._snapshot_events.completed.connect(self._finish_snapshot_update)
        self._snapshot_job = None
        self._degradation_revision = self._rh_revision = 0
        self.dialog, self.period_request = None, None
        self.messages, self.files = Messages(window), FileDialogs(window)
        replacements = {"filedialog": self.files, "messagebox": self.messages,
                        "MappingDialog": MappingDialog, "ChartEventsDialog": EventsDialog,
                        "GasPassportDialog": GasPassportDialog, "CorrectionDialog": CorrectionDialog}
        replacements['BookMappingDialog']=BookMappingDialog
        replacements['BookCorrectionsDialog']=BookCorrectionsDialog
        replacements['read_layout']=self._read_layout
        # Qt builds an interactive RH view from the snapshot.
        replacements['plot_selected_windows'] = lambda *_args, **_kwargs: None
        for name in WORKFLOW_METHODS:
            descriptor = inspect.getattr_static(workflow.CalculationApp, name)
            static = isinstance(descriptor, staticmethod)
            function = descriptor.__func__ if static else descriptor
            copied = reuse_function(function, replacements)
            setattr(self, name, copied if static else types.MethodType(copied, self))

        # Те же исходные значения, что у CalculationApp.__init__.
        self.output_queue = queue.Queue()
        self.selected_file = self.selected_raw_file = None
        self.calculation_mode = Value("ready", self.changed)
        self.calculation_running = self.export_running = self.has_calculation_run = False
        self.source_book_running = False
        self.log_viewer = None
        self.chart_events = ()
        self.selected_raw_sheet = Value("", self.changed)
        self.sensor_mappings = self.mapping_sheet = None
        self.book_setup = None
        self.figure_views = []
        self.last_result = None
        self.station_repository = workflow.get_station_repository()
        self.stations_by_name = {station.name: station for station in self.station_repository.list_stations()}
        self.station_var = Value("", self.changed)
        self.unit_var = Value("", self.changed)
        self.station_manually_selected = False
        self.gas_tariff_var = Value("0", self.changed)
        self.electricity_tariff_var = Value("0", self.changed)
        self.electricity_cost_var = Value("0", self.changed)
        names = ("station_combo", "unit_combo", "unit_model_label", "events_button", "choose_button", "raw_button", "mapping_button", "book_mapping_button", "gas_passport_button", "corrections_button",
                 "clear_raw_button", "raw_sheet_combo", "run_button", "excel_button", "report_button", "source_book_button", "add_station_button",
                 "raw_label", "file_label", "station_hint", "import_controls", "status_label", "progress")
        self.controls = {name: Control(self.changed) for name in names}
        for name, control in self.controls.items():
            setattr(self, name, control)
        self.raw_sheet_combo.configure(values=[])
        self.file_label.configure(text="Файл не выбран")
        self.station_hint.configure(text="Выберите ТЭЦ или загрузите файл.")
        self.mode_buttons = [Control(self.changed), Control(self.changed)]
        self.tariff_entries = [Control(self.changed) for _ in range(3)]
        self.chart_tabs = Selection(self)
        self.tab_frames = {key: key for key, _ in RESULT_TABS}
        self._update_input_controls()
        self.after(100, self._poll_output)

    def changed(self):
        if self.closed or self._dirty:
            return
        self._dirty = True
        QTimer.singleShot(0, self.publish_state)

    def _read_layout(self,path):
        """Parse large books off the UI thread while keeping inputs immutable."""
        if QThread.currentThread()!=self.thread():
            return workflow.read_layout(path)
        result={}; loop=QEventLoop(self.window); timer=QTimer()
        self._preparing_book=True
        states={name:control.attributes.get('state') for name,control in self.controls.items()}
        for control in self.controls.values():
            if 'state' in control.attributes: control.configure(state='disabled')
        self.status_label.configure(text='Чтение параметров и формул книги…');self.progress.start(10)
        def read():
            try: result['value']=workflow.read_layout(path)
            except Exception as error: result['error']=error
        def poll():
            if result or self.closed: loop.quit()
        timer.timeout.connect(poll);timer.start(25)
        threading.Thread(target=read,daemon=True).start()
        try: loop.exec()
        finally:
            timer.stop();self._preparing_book=False
            if not self.closed:
                for name,state in states.items():
                    if state is not None:self.controls[name].configure(state=state)
                self.progress.stop();self._update_input_controls()
        if self.closed: raise RuntimeError('Окно закрыто во время чтения книги.')
        if 'error' in result: raise result['error']
        return result['value']

    def _ask_without_passport(self, details):
        dialog = QMessageBox(QMessageBox.Icon.Warning, 'Паспорт газа отсутствует', details, parent=self.window)
        proceed = dialog.addButton('Продолжить расчёт', QMessageBox.ButtonRole.AcceptRole)
        settings = dialog.addButton('Паспорт газа', QMessageBox.ButtonRole.ActionRole)
        cancel = dialog.addButton('Отмена', QMessageBox.ButtonRole.RejectRole)
        dialog.setDefaultButton(cancel)
        dialog.setEscapeButton(cancel)
        dialog.exec()
        if dialog.clickedButton() is proceed:
            return True
        if dialog.clickedButton() is settings:
            return False
        return None

    def publish_state(self):
        self._dirty = False
        if self.ready and not self.closed:
            self.state_changed.emit(json.dumps(self.state(), ensure_ascii=False))

    def state(self):
        return {
            "controls": {name: control.attributes for name, control in self.controls.items()},
            "values": {name: getattr(self, name).get() for name in (
                "calculation_mode", "selected_raw_sheet", "station_var", "unit_var", "gas_tariff_var",
                "electricity_tariff_var", "electricity_cost_var")},
            "stations": list(self.stations_by_name), "tab": self.chart_tabs.key,
            "file": str(self.selected_file) if self.selected_file else "",
            "filename": self.selected_file.name if self.selected_file else "",
            "station": self.station_var.get(), "unit": self.unit_var.get(),
            "units": self.unit_combo.attributes.get("values", []),
            "modeDisabled": any(button.attributes.get("state") == "disabled" for button in self.mode_buttons),
            "tariffsDisabled": any(entry.attributes.get("state") == "disabled" for entry in self.tariff_entries),
            "running": self.calculation_running, "exporting": self.export_running,
            "hasResult": self.last_result is not None,
            "pressureEvents": self._pressure_events_state(),
            "vnaRegressionAvailable": self._vna_regression_available(),
            "canEditTariffs": self._can_edit_tariffs(),
            "canEditEconomicsThresholds": self._can_edit_economics_thresholds(),
            "economicsAnnualization": {
                "mode": self.last_result.annualization_mode if self.last_result is not None else ANNUALIZE_OPERATING,
                "labels": ANNUALIZATION_LABELS,
            },
        }

    def _pressure_events_state(self):
        chart = self.last_result.pressure_chart if self.last_result is not None else None
        view = self.views.get("pressure", {})
        probe = view.get("probe")
        if chart is None or chart.periods is None or chart.periods.empty or probe is None:
            return {"available": False, "count": 0, "marks": []}
        events = getattr(chart, "period_events", ())
        lower, upper = probe["x_min"], probe["x_max"]
        left_edge = num2date(lower).replace(tzinfo=None)
        marks = [
            {"x": float((date2num(moment.to_datetime64()) - lower) / (upper - lower)),
             "y": 1 - level, "text": label}
            for moment, level, label in position_period_events(events, chart.periods, left_edge)
        ]
        return {"available": True, "count": len(events), "marks": marks}

    def open_period_events(self):
        if self.calculation_running or self.export_running or not self._pressure_events_state()["available"]:
            return
        self.dialog = PeriodEventsDialog(self)
        self.dialog.refresh()

    def _vna_regression_available(self):
        summary = self.last_result.vna_regression_summary if self.last_result is not None else None
        return summary is not None and not summary.empty

    def open_vna_regressions(self):
        if self.calculation_running or self.export_running or not self._vna_regression_available():
            return
        self.dialog = VNARegressionDialog(self)
        self.dialog_changed.emit(json.dumps(self.dialog.payload, ensure_ascii=False))

    def open_compressor_vna(self):
        chart = self.last_result.pressure_chart if self.last_result is not None else None
        if (self.calculation_running or self.export_running or chart is None or
                chart.compressor_source is None or chart.periods.empty):
            return
        self.dialog = VNARegressionDialog(self, compressor=True)
        self.dialog_changed.emit(json.dumps(self.dialog.payload, ensure_ascii=False))

    def _can_edit_tariffs(self):
        snapshot = self.last_result
        station = self.stations_by_name.get(self.station_var.get())
        return (not (self.calculation_running or self.export_running) and
                snapshot is not None and station is not None and station.id == snapshot.tariffs_station_id and
                snapshot.station_tariffs is not None and snapshot.pressure_chart is not None and
                snapshot.pressure_chart.rh_values is not None)

    def open_tariffs(self):
        if not self._can_edit_tariffs():
            return
        self.dialog = TariffsDialog(self)
        self.dialog_changed.emit(json.dumps(self.dialog.payload, ensure_ascii=False))

    def _can_edit_economics_thresholds(self):
        return (self._can_edit_tariffs() and bool(self.last_result.automatic_economics_thresholds) and
                self.last_result.regression_date_column is not None)

    def open_economics_thresholds(self):
        if not self._can_edit_economics_thresholds():
            return
        self.dialog = EconomicsThresholdsDialog(self)
        self.dialog_changed.emit(json.dumps(self.dialog.payload, ensure_ascii=False))

    def _start_vna_regressions(self, choices):
        snapshot = self.last_result
        if {n: choice for n, choice in choices.items() if choice.mode != "auto"} == snapshot.vna_regression_choices:
            return
        self._start_snapshot_update(lambda: snapshot.with_vna_regressions(choices), "Пересчёт регрессий ВНА")

    def _start_compressor_vna(self, choices):
        snapshot = self.last_result
        if {n: choice for n, choice in choices.items() if choice.mode != "auto"} != snapshot.pressure_chart.compressor_vna_choices:
            self._start_snapshot_update(lambda: snapshot.with_compressor_vna(choices), "Подбор ТОП-10 по отбору ВНА")

    def _apply_degradation_filter(self, payload):
        snapshot = self.last_result
        if (snapshot is None or self.calculation_running or self.export_running or
                payload.get("revision") != self.views.get("delta", {}).get("revision")):
            return
        period, metric = payload.get("period"), payload.get("metric")
        bounds = None if payload.get("reset") is True else (payload.get("lower"), payload.get("upper"))
        self._start_snapshot_update(
            lambda: snapshot.with_degradation_filter(period, metric, bounds), "Пересчёт после фильтрации")

    def _set_degradation_axis(self, payload):
        snapshot = self.last_result
        if (snapshot is None or snapshot.pressure_chart is None or self.calculation_running or self.export_running or
                payload.get("revision") != self.views.get("delta", {}).get("revision")):
            return
        chart = snapshot.pressure_chart
        metric = payload.get("metric")
        if metric in ("vna", "eta_gtu") and metric != chart.degradation_secondary:
            self.last_result = replace(snapshot, pressure_chart=replace(chart, degradation_secondary=metric))
            self._show_table("delta", chart.degradation_deltas)

    def _start_snapshot_update(self, operation, title):
        snapshot = self.last_result
        self.calculation_running = True
        self._snapshot_job = snapshot
        self.progress.start(10)
        self.status_label.configure(text=f"{title}…")
        self._update_input_controls()

        def calculate():
            result = {"snapshot": snapshot, "title": title}
            try:
                result["updated"] = operation()
            except Exception as error:
                result.update(error=str(error), traceback=traceback.format_exc())
            try:
                self._snapshot_events.completed.emit(result)
            except RuntimeError:
                pass  # The window may close during the calculation.

        threading.Thread(target=calculate, daemon=True).start()

    @Slot(object)
    def _finish_snapshot_update(self, result):
        if self.closed or result["snapshot"] is not self._snapshot_job:
            return
        self._snapshot_job = None
        self.calculation_running = False
        self.progress.stop()
        self.status_label.configure(text="Завершён")
        self._update_input_controls()
        if result["snapshot"] is not self.last_result:
            return
        if "error" in result:
            self._append_log(result["traceback"])
            self.messages.showerror(result.get("title", "Пересчёт регрессий ВНА"), result["error"])
            return
        updated = result["updated"]
        if updated.station_tariffs != result["snapshot"].station_tariffs:
            self._finish_tariff_update(updated)
            return
        self.last_result = updated
        chart = updated.pressure_chart
        previous = result["snapshot"].pressure_chart
        if chart.compressor_vna_choices != previous.compressor_vna_choices:
            old, new = previous.compressor_vna_choices, chart.compressor_vna_choices
            affected = {number for number in old.keys() | new.keys() if old.get(number) != new.get(number)}
            self._compressor_preview_cache = {key: value for key, value in self._compressor_preview_cache.items()
                                              if key[0] not in affected}
            self._show_top10_tables(chart.vna_top10)
            self._request_compressor_previews()
            self._append_log("ТОП-10 ВНА · пересчитаны пары в периодах "
                             + ", ".join(map(str, sorted(affected))) + ".\n")
            return
        self._show_table("economics", dict(updated.sections)["Экономика"])
        if updated.annualization_mode != result["snapshot"].annualization_mode:
            self.status_label.configure(text="Экономика пересчитана")
            self._append_log(f"Приведение к году — {ANNUALIZATION_LABELS[updated.annualization_mode]}.\n")
            return
        if updated.local_economics_thresholds != result["snapshot"].local_economics_thresholds:
            self.status_label.configure(text="Экономика пересчитана")
            self._append_log("Экономика пересчитана по местным порогам.\n")
            return
        self._show_table("delta", updated.pressure_chart.degradation_deltas)
        if updated.pressure_chart.rh_results is not result["snapshot"].pressure_chart.rh_results:
            self._show_rh()
        self._append_log("\nПересчитаны регрессии деградации и экономики.\n" +
                         updated.vna_regression_summary.to_string(index=False) + "\n")

    def _finish_tariff_update(self, updated):
        try:
            self.station_repository.save_tariffs(updated.tariffs_station_id, updated.station_tariffs)
        except (ValueError, OSError) as error:
            self._append_log(f"Новые тарифы не сохранены: {error}\n")
            self.messages.showerror("Тарифы не обновлены", str(error))
            return
        self.last_result = updated
        self._set_tariff_fields(updated.station_tariffs)
        self._show_table("economics", dict(updated.sections)["Экономика"])
        self.status_label.configure(text="Экономика пересчитана")
        self._append_log("Экономика пересчитана. Тарифы сохранены для ТЭЦ текущего расчёта.\n")

    def after(self, milliseconds, callback):
        timer = QTimer(self)
        timer.setSingleShot(True)
        def invoke():
            timer.deleteLater()
            if not self.closed:
                callback()
        timer.timeout.connect(invoke)
        timer.start(milliseconds)
        return timer

    def update_idletasks(self):
        QCoreApplication.processEvents()

    def wait_window(self, dialog):
        self.dialog = dialog
        self.dialog_changed.emit(json.dumps(dialog.payload, ensure_ascii=False))
        dialog.loop.exec()

    def _append_log(self, text):
        self.logs += text
        if self.ready:
            self.log_changed.emit(json.dumps({"append": text}, ensure_ascii=False))

    def _clear_log(self):
        self.logs = ""
        if self.ready:
            self.log_changed.emit(json.dumps({"replace": ""}))

    def _clear_charts(self):
        if self._compressor_algorithm_job is not None or self._snapshot_job is not None:
            self._compressor_algorithm_job = None
            self._snapshot_job = None
            self.calculation_running = False
            self.progress.stop()
            self._update_input_controls()
        self._top10_results, self._top10_mode = [], "table"
        self._compressor_preview_cache.clear()
        self._compressor_point_counts.clear()
        self._compressor_point_counts_key = None
        for figure in self.figures.values():
            workflow.plt.close(figure)
        self.figures.clear()
        self.views.clear()
        if self.ready:
            self.view_changed.emit(json.dumps({"clear": True}))

    def _show_figure(self, key, figure):
        if figure is None:
            return
        if key in self.figures:
            workflow.plt.close(self.figures[key])
        self.figures[key] = figure
        canvas = FigureCanvasAgg(figure)
        data = io.BytesIO()
        canvas.print_png(data)
        payload = {"type": "figure", "src": "data:image/png;base64," + base64.b64encode(data.getvalue()).decode("ascii")}
        if key == "pressure":
            payload["probe"] = pressure_probe_payload(figure)
        elif key == "vna":
            # Позиции столбцов в итоговом PNG, отсчёт по Y от верхнего края.
            image_coordinates = figure.transFigure.inverted()
            bins = []
            for artist, unit, total, histogram in getattr(figure, "_vna_histograms", ()):
                image = artist.get_window_extent().transformed(image_coordinates)
                for bounds, lower, upper, count in histogram:
                    bins.append({
                        "bounds": [image.x0 + bounds.x0 * image.width,
                                   1 - image.y0 - bounds.y1 * image.height,
                                   image.x0 + bounds.x1 * image.width,
                                   1 - image.y0 - bounds.y0 * image.height],
                        "lower": lower, "upper": upper, "unit": unit,
                        "count": count, "share": 100 * count / total,
                    })
            payload["vnaBins"] = bins
        self.set_view(key, payload)

    def _show_rh(self, _figure=None, *, retain_selection=False):
        chart = self.last_result.pressure_chart
        self._rh_revision += 1
        if chart is None:
            return
        periods = rh_preview(chart.rh_values, chart.rh_results, chart.rh_display)
        self.set_view("rh", {"type": "rh", "revision": self._rh_revision,
                             "periods": periods, "display": chart.rh_display.payload(),
                             "retain_selection": retain_selection})
        if retain_selection:
            return
        shifted_zones = {row["period"]: row["shifted_zones"] for row in chart.rh_results or ()
                         if "shifted_zones" in row}
        for period in periods:
            number = period["period"]
            if number in shifted_zones:
                start, end = shifted_zones[number]
                self._append_log(f"РХ · период {number} · зоны поиска сдвинуты к полным окнам "
                                 f"после отбора ({start:%d.%m.%Y %H:%M} – {end:%d.%m.%Y %H:%M}).\n")
            mapping = ", ".join(f"№{item['number']} (исходный ранг №{item['rank']})"
                                for item in period["variants"])
            self._append_log(f"РХ · период {number} · варианты {mapping}.\n")

    def _set_rh_display(self, payload):
        view = self.views.get("rh")
        if (view is None or self.last_result is None or self.calculation_running or self.export_running or
                payload.get("revision") != view["revision"]):
            return
        snapshot = self.last_result
        fit = payload.get("fit")
        try:
            updated = snapshot.with_rh_display(
                payload.get("period"), payload.get("rank"),
                prefix=payload.get("prefix"), bounds=payload.get("bounds"), fit=fit)
        except (ValueError, OverflowError) as error:
            self.messages.showerror("Отображение РХ", str(error))
            return
        self.last_result = updated
        if fit is not None and updated is not snapshot:
            prefix = payload["prefix"]
            count = len(updated.pressure_chart.rh_display.exclusions.get((payload["period"], payload["rank"], prefix), ()))
            name = "синяя линия" if prefix == "start" else "красная линия"
            self._append_log(f"РХ · период {payload['period']} · {name} · исключено точек {count}.\n")
            self._show_rh(retain_selection=True)
        else:
            view["display"] = updated.pressure_chart.rh_display.payload()

    def _table(self, table, key=""):
        if table is None or table.empty:
            return {"columns": [], "rows": []}
        table = workflow.delta_table_for_display(table) if key == "delta" else table.copy()
        columns = [str(column) for column in table.columns]
        return {"columns": columns, "rows": [[
            self._format_cell(value, 2 if key == "delta" and column in ("ΔNприв, %", "Δbприв, %") else 3)
            for column, value in zip(columns, row)]
            for row in table.itertuples(index=False, name=None)]}

    def _show_table(self, key, table):
        formatted = self._table(table, key)
        if key == "delta" and self.last_result is not None:
            self._degradation_revision += 1
            self.set_view(key, {"type": "degradation", "table": formatted,
                                "revision": self._degradation_revision,
                                "plot": degradation_preview(self.last_result)})
        else:
            self.set_view(key, {"type": "table", **formatted})

    def _show_top10_tables(self, results):
        self._top10_results = results
        self._refresh_top10_view()

    def _refresh_top10_view(self):
        tables = []
        chart = self.last_result.pressure_chart if self.last_result else None
        if chart is not None and chart.periods is not None:
            candidates = chart.compressor_candidates
            counts_key = (id(chart.compressor_source), id(chart.periods),
                          tuple((method, tuple(id(table) for table in (results or ())))
                                for method, results in candidates.items()))
            if counts_key != self._compressor_point_counts_key:
                self._compressor_point_counts = {
                    (period, method, rank): count
                    for method, results in candidates.items()
                    for (period, rank), count in compressor_pair_point_counts(
                        chart.compressor_source, chart.periods, results).items()
                }
                self._compressor_point_counts_key = counts_key
            choices = chart.compressor_pair_ranks or {}
            active = compressor_tables_by_period(chart.vna_top10)
            pending = self._compressor_algorithm_job[1] if self._compressor_algorithm_job else None
            for bounds in chart.periods.itertuples(index=False):
                period = int(bounds.period)
                method = chart.compressor_algorithms.get(period, 1)
                table = active.get(period)
                card = {"period": period, "algorithm": method, "pending": period == pending,
                        "dates": f"{bounds.date_start:%d.%m.%Y} — {bounds.date_end:%d.%m.%Y}",
                        "selected_rank": None, "pairs": []}
                if period in chart.compressor_vna_choices:
                    window = chart.compressor_vna_windows.get(period)
                    card["vna_filter"] = window.label if window is not None else "Нет пригодных значений ВНА"
                if table is None or table.empty:
                    card["message"] = compressor_empty_reason(table)
                else:
                    rank = int(choices.get(period, table.iloc[0].get("rank", 1)))
                    card["selected_rank"] = rank
                    for position, (_, row) in enumerate(table.iterrows(), 1):
                        pair_rank = int(row.get("rank", position))
                        points = self._compressor_point_counts.get((period, method, pair_rank))
                        count_label = str(points) if points is not None else "—"
                        label = (f"Пара №{pair_rank} · точек: {count_label} · "
                                 f"Δдней {self._format_cell(row.get('delta_days'))} · "
                                 f"ΔКПД {self._format_cell(row.get('delta_eta'))} п.п.")
                        card["pairs"].append({"rank": pair_rank, "points": points, "label": label})
                    display = table.drop(columns=["share_percent"], errors="ignore")
                    card.update(self._table(display))
                    if self._top10_mode == "graphs":
                        card["preview"] = self._compressor_preview_cache.get((period, method, rank))
                tables.append(card)
        self.set_view("top10", {"type": "vna_top10", "mode": self._top10_mode, "tables": tables})

    @Slot(object, str)
    def _algorithm_progress(self, job, text):
        if not self.closed and job is self._compressor_algorithm_job:
            self._append_log(text+'\n')
            self.status_label.configure(text=text)

    def select_compressor_algorithm(self, period, algorithm):
        if self.calculation_running or self.export_running or self.last_result is None:
            return
        if isinstance(algorithm, bool) or not isinstance(algorithm, int) or algorithm not in (1, 2):
            self.messages.showerror('ТОП-10 ВНА', 'Номер алгоритма должен быть 1 или 2.')
            return
        snapshot = self.last_result
        chart = snapshot.pressure_chart
        if (chart is None or chart.periods is None or type(period) is not int or
                period not in set(chart.periods.get("period", ()))):
            self.messages.showerror('ТОП-10 ВНА', 'Выберите принятый период расчёта.')
            return
        if algorithm == chart.compressor_algorithms.get(period, 1):
            return
        if algorithm in chart.compressor_candidates:
            self._choose_compressor_algorithm(period, algorithm)
            return
        self.calculation_running = True
        job = self._compressor_algorithm_job = (snapshot, period)
        self.progress.start(10)
        self.status_label.configure(text=f'ВНА · период {period} · подбор алгоритмом 2…')
        self._update_input_controls()
        self._refresh_top10_view()

        def calculate():
            started = time.perf_counter()
            result = {'snapshot': snapshot, 'job': job}
            try:
                from vna_density import calculate_density_top10
                result['tables'] = calculate_density_top10(
                    chart.compressor_source, chart.periods,
                    lambda text: self._algorithm_events.progress.emit(job, text))
            except Exception as error:
                result['error'] = str(error)
            result['seconds'] = time.perf_counter()-started
            try:
                self._algorithm_events.completed.emit(result)
            except RuntimeError:
                pass
        threading.Thread(target=calculate, daemon=True).start()

    @Slot(object)
    def _finish_compressor_algorithm(self, result):
        if self.closed or result.get('job') is not self._compressor_algorithm_job or self._compressor_algorithm_job is None:
            return
        self._compressor_algorithm_job = None
        self.calculation_running = False
        self.progress.stop()
        if result['snapshot'] is self.last_result:
            if 'error' in result:
                self.messages.showerror('Алгоритм 2 ТОП-10 ВНА', result['error'])
            else:
                self._choose_compressor_algorithm(result['job'][1], 2, result['tables'])
                self._append_log(f'ВНА: алгоритм 2 рассчитан за {result["seconds"]:.3f} с.\n')
        self.status_label.configure(text='Завершён' if self.last_result else 'Выберите исходную книгу')
        self._update_input_controls()
        if self.last_result is not None:
            self._refresh_top10_view()

    def _choose_compressor_algorithm(self, period, algorithm, tables=None):
        try:
            updated = self.last_result.with_compressor_algorithm(period, algorithm, tables)
        except ValueError as error:
            self.messages.showerror('ТОП-10 ВНА', str(error))
            return
        self.last_result = updated
        self._append_log(f"ТОП-10 ВНА · период {period} · алгоритм {algorithm}.\n")
        self._show_top10_tables(updated.pressure_chart.vna_top10)
        self._request_compressor_previews()

    def _request_compressor_previews(self):
        if self.closed or self._compressor_preview_busy or self._top10_mode != "graphs" or self.last_result is None:
            return
        snapshot = self.last_result
        chart = snapshot.pressure_chart
        if chart is None:
            return
        selected = selected_compressor_pairs(chart.vna_top10, chart.compressor_pair_ranks)
        requested = [(number, chart.compressor_algorithms.get(number, 1), int(row.get("rank", 1)))
                     for number, row in selected.items()]
        missing = [key for key in requested if key not in self._compressor_preview_cache]
        if not missing:
            return
        self._compressor_preview_busy = True

        def render():
            images = {}
            try:
                periods = chart.periods.loc[chart.periods["period"].isin([key[0] for key in missing])]
                plots = {plot.period: plot for plot in prepare_compressor_plots(
                    chart.compressor_source, periods, chart.vna_top10, chart.compressor_pair_ranks,
                    algorithms=chart.compressor_algorithms)}
                for key in missing:
                    if self.closed or snapshot is not self.last_result:
                        break
                    plot = plots.get(key[0])
                    images[key] = ({"src": "data:image/png;base64," +
                        base64.b64encode(render_compressor_preview(plot)).decode("ascii"),
                        "points": len(plot.points)} if plot is not None else
                        {"message": "Для выбранной пары нет измерений, удовлетворяющих условиям графика."})
            except Exception as error:
                images = {key: {"message": f"Не удалось подготовить график: {error}"} for key in missing}
            try:
                self._preview_events.completed.emit({"snapshot": snapshot, "images": images})
            except RuntimeError:
                pass  # The window was destroyed while the independent renderer finished.

        threading.Thread(target=render, daemon=True).start()

    @Slot(object)
    def _finish_compressor_previews(self, result):
        self._compressor_preview_busy = False
        if self.closed:
            return
        if result["snapshot"] is self.last_result:
            self._compressor_preview_cache.update(result["images"])
        if self.last_result is not None and self._top10_results:
            self._request_compressor_previews()
            self._refresh_top10_view()

    def select_compressor_pair(self, period, rank, viewed_algorithm=None):
        if self.calculation_running or self.export_running or self.last_result is None:
            return
        chart = self.last_result.pressure_chart
        method = chart.compressor_algorithms.get(period, 1) if chart is not None and type(period) is int else None
        if viewed_algorithm is not None and viewed_algorithm != method:
            return
        try:
            updated = self.last_result.with_compressor_pair(period, rank)
        except (ValueError, KeyError, TypeError) as error:
            self.messages.showerror("Пара ТОП-10 ВНА", str(error))
            return
        if updated is self.last_result:
            return
        self.last_result = updated
        self._append_log(f"График компрессора · период {period} · алгоритм {method} · пара №{rank}.\n")
        self._request_compressor_previews()
        self._refresh_top10_view()

    def set_view(self, key, payload):
        self.views[key] = payload
        if self.ready:
            self.view_changed.emit(json.dumps({"key": key, "view": payload}, ensure_ascii=False))

    def _show_period_choice(self, request):
        self.period_request = request
        self.dialog_changed.emit(json.dumps({"kind": "periods", "title": "Проверка периодов",
            "text": self._periods_text(request["periods_df"])}, ensure_ascii=False))

    def resolve_dialog(self, payload):
        if self.period_request is not None:
            request = self.period_request
            manual = payload.get("action") == "manual"
            overrides = None
            if manual:
                lines = [line.strip() for line in payload.get("text", "").splitlines() if line.strip()]
                if not lines:
                    self.messages.showerror("Периоды не заданы", "Введите хотя бы один период или выберите автоматическую разбивку.")
                    return
                try:
                    overrides = workflow.parse_periods_arg("|".join(lines))
                except ValueError as error:
                    self.messages.showerror("Ошибка формата дат", str(error))
                    return
            request["overrides"] = overrides
            self.period_request = None
            self.dialog_changed.emit("null")
            request["event"].set()
        elif self.dialog is not None:
            if payload.get("action") == "cancel":
                self.dialog.destroy()
            else:
                self.dialog.accept(payload)

    @Slot()
    def connect_ui(self):
        self.ready = True
        self.publish_state()
        for key, view in self.views.items():
            self.view_changed.emit(json.dumps({"key": key, "view": view}, ensure_ascii=False))
        self.log_changed.emit(json.dumps({"replace": self.logs}, ensure_ascii=False))

    @Slot(str, str)
    def action(self, name, data):
        # Сначала возвращаем управление WebChannel. Иначе вложенное ожидание
        # диалога держит IPC-вызов открытым, и WebEngine не исполняет ответ JS.
        self.after(0, lambda: self.dispatch(name, data))

    @Slot(str, result=str)
    def preview_workbook_formulas(self, text):
        """Read-only preview of current edits; no file reads or profile writes."""
        if not isinstance(self.dialog,BookMappingDialog):
            return json.dumps({'error':'Окно основной книги закрыто.'},ensure_ascii=False)
        try:
            rows=merge_mapping_rows(self.dialog.layout,self.dialog.rows,json.loads(text))
            return json.dumps(formula_view(self.dialog.layout,rows),ensure_ascii=False)
        except (ValueError,KeyError,TypeError) as error:
            return json.dumps({'error':str(error)},ensure_ascii=False)

    def dispatch(self, name, data):
        if self.closed:
            return
        if name == "fullLog":
            self.open_full_log()
            return
        if getattr(self,'_preparing_book',False):
            return
        payload = json.loads(data or "{}")
        if name == "dialog":
            self.resolve_dialog(payload)
            return
        if self.dialog is not None or self.period_request is not None:
            if name == "tab" and self.period_request is not None:
                self.chart_tabs.select(payload.get("key", "pressure"))
            return
        if name == "top10Mode":
            if payload.get("mode") in ("table", "graphs") and self.last_result is not None:
                self._top10_mode = payload["mode"]
                self._request_compressor_previews()
                self._refresh_top10_view()
            return
        if name == "compressorPair":
            self.select_compressor_pair(payload.get("period"), payload.get("rank"), payload.get("algorithm"))
            return
        if name == 'compressorAlgorithm':
            self.select_compressor_algorithm(payload.get('period'), payload.get('algorithm'))
            return
        if name == "periodEvents":
            self.open_period_events()
            return
        if name == "vnaRegressions":
            self.open_vna_regressions()
            return
        if name == "compressorVna":
            self.open_compressor_vna()
            return
        if name == "degradationFilter":
            self._apply_degradation_filter(payload)
            return
        if name == "degradationAxis":
            self._set_degradation_axis(payload)
            return
        if name == "rhDisplay":
            self._set_rh_display(payload)
            return
        if name == "editTariffs":
            self.open_tariffs()
            return
        if name == "editEconomicsThresholds":
            self.open_economics_thresholds()
            return
        if name == "economicsAnnualization":
            mode = payload.get("mode")
            if self._can_edit_tariffs() and isinstance(mode, str) and mode in ANNUALIZATION_LABELS:
                snapshot = self.last_result
                if mode != snapshot.annualization_mode:
                    self._start_snapshot_update(lambda: snapshot.with_annualization_mode(mode),
                                                "Пересчёт годовой экономики")
            return
        if name == "editAnalysisSelection":
            if self._can_edit_tariffs() and self.last_result.regression_date_column is not None:
                self.dialog = AnalysisSelectionDialog(self)
                self.dialog_changed.emit(json.dumps(self.dialog.payload, ensure_ascii=False))
            return
        actions = {"file": self.choose_file, "raw": self.choose_raw_file,
                   "bookMapping": self.review_book_mapping,
                   "gasPassport": self.review_gas_passport,
                   "corrections": self.review_corrections,
                   "clearRaw": self.clear_raw_file, "mapping": self.review_mapping,
                   "events": self.review_chart_events, "run": self.start_calculation,
                   "excel": self.generate_excel_report, "word": self.generate_word_report,
                   "sourceBook": self.generate_source_book, "addStation": self.add_station}
        guards = {"file": "choose_button", "raw": "raw_button", "clearRaw": "clear_raw_button",
                  "bookMapping": "book_mapping_button",
                  "gasPassport": "gas_passport_button",
                  "corrections": "corrections_button",
                  "mapping": "mapping_button", "events": "events_button", "run": "run_button",
                  "excel": "excel_button", "word": "report_button", "sourceBook": "source_book_button", "addStation": "add_station_button"}
        if name in actions:
            if self.controls[guards[name]].attributes.get("state") != "disabled":
                actions[name]()
        elif name == "tab" and payload.get("key") in self.tab_frames:
            self.chart_tabs.select(payload["key"])
        elif name == "value" and not (self.calculation_running or self.export_running):
            key, value = payload.get("key"), payload.get("value", "")
            fields = {"station": (self.station_var, self._on_station_changed),
                      "unit": (self.unit_var, self._on_unit_changed),
                      "mode": (self.calculation_mode, self._on_mode_changed),
                      "sheet": (self.selected_raw_sheet, self._on_raw_sheet_changed),
                      "gas": (self.gas_tariff_var, self._invalidate_results),
                      "electricity": (self.electricity_tariff_var, self._invalidate_results),
                      "cost": (self.electricity_cost_var, self._invalidate_results)}
            if key in fields:
                variable, callback = fields[key]
                variable.set(value)
                if callback:
                    callback()

    def open_full_log(self):
        from log_viewer import LogViewer
        if self.log_viewer is None:
            self.log_viewer = LogViewer(self)
        self.log_viewer.show()
        self.log_viewer.raise_()
        self.log_viewer.activateWindow()

    def add_station(self):
        if self.calculation_running or self.export_running:
            return
        from station_creation_ui import StationCreationDialog
        dialog = StationCreationDialog(self.window,self.station_repository,
            alias=self.selected_file.stem if self.selected_file else '',
            number=unit_number(self.selected_file) or '' if self.selected_file else '')
        if not dialog.exec() or dialog.created is None:
            return
        station,turbine = dialog.created
        self.stations_by_name = {item.name:item for item in self.station_repository.list_stations()}
        self.station_combo.configure(values=list(self.stations_by_name))
        self._apply_station(station,automatic=False)
        self.unit_var.set(turbine.name)
        self._on_unit_changed()
        self._update_input_controls()
        self._append_log(f'Добавлена ТЭЦ: {station.name}; {turbine.name}, {turbine.model}.\n')

    def generate_source_book(self):
        if self.calculation_running or self.export_running or self.calculation_mode.get() != 'import':
            return
        station = self.stations_by_name.get(self.station_var.get())
        turbine = self._selected_turbine()
        if not all((self.selected_file, self.selected_raw_file, self.selected_raw_sheet.get(), station, turbine)):
            return
        if not self._ensure_book_mapping():
            return
        try:
            raw_stat = self.selected_raw_file.stat()
            book_stat = self.selected_file.stat()
        except OSError as error:
            self.messages.showerror('Не удалось прочитать входные файлы', str(error))
            return
        if (self.sensor_mappings is None or self.mapping_sheet != self.selected_raw_sheet.get()
                or (raw_stat.st_mtime_ns, raw_stat.st_size) != getattr(self, 'mapping_source_stamp', None)
                or (book_stat.st_mtime_ns, book_stat.st_size) != getattr(self, 'mapping_book_stamp', None)):
            if not self.review_mapping():
                return
        directory = workflow.DEFAULT_REPORT_DIR
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            self.messages.showerror('Не удалось открыть папку результатов', str(error))
            return
        suffix = self.selected_file.suffix.lower()
        name = self.files.asksaveasfilename(
            title='Сохранить исходную книгу с новой выгрузкой', initialdir=str(directory),
            initialfile=f'{self.selected_file.stem}_обновлённая{suffix}', defaultextension=suffix,
            filetypes=[('Исходная книга Excel', '*' + suffix)])
        if not name:
            return
        from source_workbook import validate_destination
        try:
            path = validate_destination(self.selected_file, self.selected_raw_file, name)
        except (ValueError, OSError) as error:
            self.messages.showerror('Выберите другой файл', str(error))
            return
        self.export_running = self.source_book_running = True
        self._update_input_controls()
        self.status_label.configure(text='Сохранение исходной книги через Excel…')
        self.progress.start(10)
        self._append_log(f'\nИсходная книга: {path}\n')
        threading.Thread(target=self._source_book_worker, args=(
            self.selected_file, self.selected_raw_file, self.selected_raw_sheet.get(),
            tuple(self.sensor_mappings), path, self.book_setup, station.id, turbine.number), daemon=True).start()

    def _source_book_worker(self, book, source, sheet, mappings, path, setup, station_id, unit):
        from source_workbook import save_source_workbook
        result = dict(kind='Excel (исходная книга)', path=path, error=None)
        try:
            response = save_source_workbook(book, source, sheet, mappings, path, setup=setup,
                station_id=station_id, unit=unit, repository=self.station_repository,
                log=lambda text: self.output_queue.put(('log', text)))
            result['warnings'] = response.get('warnings', [])
        except DateValidationError as error:
            result['error'] = str(error)
        except Exception as error:
            result.update(error=str(error), traceback=traceback.format_exc())
        finally:
            self.source_book_running = False
        self.output_queue.put(('export_finished', result))
