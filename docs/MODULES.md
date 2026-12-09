# Каталог модулей

Входы, формулы и порядок расчёта описаны в
[руководстве разработчика](../ARCHITECTURE.md). Здесь каждый
модуль указан по его основной ответственности.

## Запуск и интерфейс

| Модуль | Ответственность |
| --- | --- |
| [desktop_bootstrap.py](../scr/desktop_bootstrap.py) | Точка входа Rotor Test, запуск и закрытие заставки, запуск Qt и служебных режимов EXE. |
| [startup_splash.py](../scr/startup_splash.py) | Отрисовка заставки и анимации до готовности рабочего окна. |
| [desktop_app.py](../scr/desktop_app.py) | Окно PySide6, страница QWebEngine, WebChannel и Qt-диалоги. |
| [desktop_resources.py](../scr/desktop_resources.py) | Поиск ресурсов интерфейса при запуске из Python и из PyInstaller. |
| [desktop_controller.py](../scr/desktop_controller.py) | Связь действий в UI с обработчиками. Публикация состояния, диалоги, фоновый предпросмотр, работа со снимками расчёта. |
| [app.py](../scr/app.py) | Общая оркестрация импорта, расчёта и экспорта, очередь событий. Также содержит имеющийся Tkinter-интерфейс. |
| [qt_theme.py](../scr/qt_theme.py), [ui_theme.py](../scr/ui_theme.py) | Оформление нативных окон и параметры прежнего интерфейса. |
| [log_viewer.py](../scr/log_viewer.py) | Полный журнал Qt, поступление новых строк, поиск и копирование. |
| [station_creation_ui.py](../scr/station_creation_ui.py) | Форма добавления станции с первой ГТУ. |
| [gas_passport_ui.py](../scr/gas_passport_ui.py) | Ввод паспорта, сроков и состава газа, управление режимом газа по книге. |
| [chart_events_ui.py](../scr/chart_events_ui.py) | Редактирование ручных событий графика перепадов. |
| [correction_profiles_ui.py](../scr/correction_profiles_ui.py) | Форма редактирования прежних именованных профилей поправок. |
| [workbook_mapping_ui.py](../scr/workbook_mapping_ui.py) | Контракты диалога ролей основной книги, просмотр формул и коэффициентов, Tkinter-форма. |
| [index.html](../scr/desktop_ui/index.html), [style.css](../scr/desktop_ui/style.css) | Разметка и стили локального интерфейса. |
| [app.js](../scr/desktop_ui/app.js) | Таблицы, вкладки, диалоги и передача команд в WebChannel. |
| [choice_field.js](../scr/desktop_ui/choice_field.js) | Общий компонент выпадающих списков, поиск, клавиатура и размеры меню. |
| [degradation_plot.js](../scr/desktop_ui/degradation_plot.js) | Интерактивный график деградации, масштаб, границы отбора и подсветка Хампеля. |

## Книги, датчики и формулы

| Модуль | Ответственность |
| --- | --- |
| [source_readers.py](../scr/source_readers.py) | Чтение датированных выгрузок Excel и CSV, распознавание тегов и метаданных, отбор получаса. |
| [source_variants.py](../scr/source_variants.py) | Подбор известных раскладок каналов по компании и набору тегов. |
| [data_assembly.py](../scr/data_assembly.py) | Проверка маппинга каналов, перенос измерений по датам, журнал импорта и запись построчных экономических вкладов. |
| [parameter_mapping.py](../scr/parameter_mapping.py) | Имена физических параметров, распознавание заголовков, назначение целевых колонок и единиц. |
| [unit_conversions.py](../scr/unit_conversions.py) | Справочник единиц, совместимость размерностей, множители и смещения. |
| [workbook_profile.py](../scr/workbook_profile.py) | Чтение структуры книги и формульных вариантов, предложения и подтверждение ролей, `BookSetup`, канонические измерения. |
| [workbook_formulas.py](../scr/workbook_formulas.py) | Разбор поддерживаемых выражений Excel в дерево, поиск ссылок, вычисление операций и ошибок. |
| [workbook_model.py](../scr/workbook_model.py) | Компиляция зависимостей в нейтральную модель расчёта, проверка графа и порядок выполнения. |
| [workbook_corrections.py](../scr/workbook_corrections.py) | Специальные роли поправок и их распознавание в книге. |
| [formula_display.py](../scr/formula_display.py) | Обозначения переменных и отображение деревьев формул в диалоге. |
| [data_loader.py](../scr/data_loader.py) | Общие имена столбцов и подготовка выборок для РХ и компрессора. |
| [time_axis.py](../scr/time_axis.py) | Приведение дат около получаса, проверка дублей и временной сетки. |
| [source_workbook.py](../scr/source_workbook.py) | Маршрут «Исходная книга», подготовка изменений и вызов Excel. |
| [native_source_excel.ps1](../scr/native_source_excel.ps1) | Отдельный Excel COM, хронологические вставки, форматы, продление формул и диагностика Excel. |

## Настройки, справочники и газ

| Модуль | Ответственность |
| --- | --- |
| [station_profiles.py](../scr/station_profiles.py) | Каталог оборудования, выбор ТЭЦ/ГТУ, тарифы и пользовательские станции. |
| [station_information.py](../scr/station_information.py) | Привязка контактных сведений к станциям и передача в контекст отчёта. |
| [sensor_mapping_store.py](../scr/sensor_mapping_store.py) | Хранение наборов подтверждённых сопоставлений по станции, ГТУ и отпечатку тегов. |
| [gas_passport.py](../scr/gas_passport.py) | История паспортов, выбор по датам, чтение и сохранение параметров газа. |
| [workbook_gas.py](../scr/workbook_gas.py) | Входы газа из книги, продолжение известной истории и настройки режима. |
| [gas_composition.py](../scr/gas_composition.py) | Проверка молярного состава и расчёт массового отношения C/H. |
| [correction_profiles.py](../scr/correction_profiles.py) | Прежние именованные профили поправок, их валидация, чтение и сохранение. |
| [chart_events.py](../scr/chart_events.py) | Модель дат и подписей событий, хранение и размещение отметок. |
| [json_store.py](../scr/json_store.py) | Строгое чтение JSON, запись через временный файл, предыдущая копия и блокировка записи внутри процесса. |
| [project_paths.py](../scr/project_paths.py) | Пути вывода для исходников и автономной сборки. |

## Аналитика

| Модуль | Ответственность |
| --- | --- |
| [periods.py](../scr/periods.py) | Детектор общих периодов по измеренной N, ручные интервалы и разметка строк. |
| [RH_raschet.py](../scr/RH_raschet.py) | РХ, отбор граничных точек, распределение мощности, наработка, регрессии деградации. |
| [VNA_full.py](../scr/VNA_full.py) | Распределение ВНА и первый алгоритм ТОП-10 по разнесению сопоставимых точек. |
| [vna_density.py](../scr/vna_density.py) | Второй алгоритм ТОП-10 с подсчётом точек графика и ограничением размаха пары. |
| [vna_units.py](../scr/vna_units.py) | Единица конкретной выборки, допустимые значения, интервалы и границы шкалы. |
| [vna_regression.py](../scr/vna_regression.py) | Проверка ручных границ ВНА, режимы автоподбора и от максимума, сводка отбора. |
| [degradation.py](../scr/degradation.py) | Расчёт КПД ГТУ для аналитической выборки по приведённым параметрам и теплоте сгорания. |
| [degradation_filters.py](../scr/degradation_filters.py) | Маски физического качества и исключения по ручным коридорам. |
| [economics.py](../scr/economics.py) | Местные пороги, регрессии и построчные потери, стоимость и пересчёт к году. |

## Снимок, графики и отчёты

| Модуль | Ответственность |
| --- | --- |
| [calculation_snapshot.py](../scr/calculation_snapshot.py) | Единый снимок результата и создание согласованной версии после действия пользователя. |
| [result_export.py](../scr/result_export.py) | Чтение листа исходных значений для экспорта, запись таблиц, диаграмм и встроенного профиля. |
| [pressure_chart.py](../scr/pressure_chart.py), [pressure_style.py](../scr/pressure_style.py) | Перепады, граничные подписи, цвета и сетки графиков. |
| [pressure_probe.py](../scr/pressure_probe.py) | Данные обзорной линии по дате, измеренной N и ВНА для GUI. |
| [compressor_degradation_chart.py](../scr/compressor_degradation_chart.py), [compressor_preview.py](../scr/compressor_preview.py) | Отбор точек по выбранной паре, линии трендов и подписи. Вывод в Excel и Qt из общего набора данных. |
| [degradation_chart.py](../scr/degradation_chart.py), [degradation_preview.py](../scr/degradation_preview.py) | Данные графика деградации и тренды в Excel, общий отбор и подготовка точек для интерактивного графика. |
| [rh_chart.py](../scr/rh_chart.py), [rh_display.py](../scr/rh_display.py) | Визуализация расходной характеристики, диапазоны, уравнения и геометрия стрелок. |
| [chart_layout.py](../scr/chart_layout.py), [chart_text.py](../scr/chart_text.py), [excel_chart_shapes.py](../scr/excel_chart_shapes.py) | Размещение и оформление надписей, шкал и редактируемых элементов диаграмм Excel. |
| [correction_sheet.py](../scr/correction_sheet.py) | Табличное представление поправок в итоговой книге. |
| [reporting.py](../scr/reporting.py) | Сбор JSON-контекста и рендеринг Word, совместимость полей шаблона с градусами ВНА. |
| [package_check.py](../scr/package_check.py) | Служебная проверка формирования Word внутри собранного приложения. |

## Другие точки входа

| Модуль | Применение |
| --- | --- |
| [raschet.py](../scr/raschet.py) | Консольный расчёт для разработчика. |
| [merge_data.py](../scr/merge_data.py) | Прежняя вспомогательная сборка книг и словарь соответствий заголовков. |
| [RH.py](../scr/RH.py), [vna.py](../scr/vna.py) | Самостоятельные исторические расчётные сценарии. Рабочую реализацию приложения см. у `RH_raschet.py` и `VNA_full.py`. |

Проверки рабочих модулей и сборки перечислены в [QA.md](QA.md).
