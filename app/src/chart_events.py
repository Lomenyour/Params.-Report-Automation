"""Ручные события для диаграммы; отдельный локальный профиль станции и ГТ."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import re
import tempfile

import pandas as pd


PERIOD_EVENT_PRESETS = (
    "off-line промывка",
    "Замена СФ",
    "Замена ВЛО",
    "Замена ФГО",
    "Замена ФТО",
    "Замена ФСО",
    "Монтаж противомоскитных сеток",
    "Демонтаж противомоскитных сеток",
    "Очистка ТО",
)


@dataclass(frozen=True)
class ChartEvent:
    date: datetime
    label: str


@dataclass(frozen=True)
class PeriodEvent:
    before_period: int
    label: str


def period_event_slots(periods):
    if periods is None or periods.empty:
        return {}
    numbers = periods.sort_values("date_start", kind="stable")["period"].astype(int).tolist()
    return {numbers[0]: f"Перед периодом {numbers[0]}", **{
        right: f"Между периодами {left} и {right}" for left, right in zip(numbers, numbers[1:])
    }}


def position_period_events(events, periods, left_edge, displayed_periods=None):
    """Return the label centers as times and fractions up the plot."""
    if not events or periods is None or periods.empty:
        return []
    ordered = list(periods.sort_values("date_start", kind="stable").itertuples(index=False))
    displayed = ({row.period: row for row in displayed_periods.itertuples(index=False)}
                 if displayed_periods is not None else {})
    grouped = {}
    for event in events:
        grouped.setdefault(event.before_period, []).append(event.label)
    result = []
    for index, period in enumerate(ordered):
        labels = grouped.get(period.period, ())
        if not labels:
            continue
        right = pd.Timestamp(displayed.get(period.period, period).date_start)
        left = pd.Timestamp(left_edge)
        if index:
            previous = ordered[index - 1]
            left = pd.Timestamp(displayed.get(previous.period, previous).date_end)
        center = left + (right - left) / 2
        step = min(.23, .66 / max(1, len(labels) - 1))
        for position, label in enumerate(labels):
            result.append((center, .5 + ((len(labels) - 1) / 2 - position) * step, label))
    return result


def parse_chart_events(text: str) -> tuple[ChartEvent, ...]:
    if not isinstance(text, str):
        raise ValueError("Некорректный формат списка событий.")
    events = []
    formats = ("%d.%m.%Y %H:%M", "%d.%m.%Y", "%d-%m-%Y %H:%M", "%d-%m-%Y")
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        date_text, separator, label = line.partition(";")
        if not separator or not label.strip():
            raise ValueError(f"Строка {number}: укажите дату и подпись через точку с запятой.")
        date = None
        for pattern in formats:
            try:
                date = datetime.strptime(date_text.strip(), pattern)
                break
            except ValueError:
                pass
        if date is None:
            raise ValueError(f"Строка {number}: дата должна иметь вид дд.мм.гггг или дд.мм.гггг чч:мм.")
        event = ChartEvent(date, label.strip())
        if event not in events:
            events.append(event)
    return tuple(sorted(events, key=lambda event: event.date))


def format_chart_events(events: tuple[ChartEvent, ...]) -> str:
    return "\n".join(f"{event.date:%d.%m.%Y %H:%M}; {event.label}" for event in events)


def _events_path() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".config")
    return base / "GTU_Report" / "chart_events.json"


def _key(book_path: str | Path) -> str:
    match = re.search(
        r"^(.*?)[\s_-]+(?:ГТ|GT)[-\s_]*(\d+)(?=$|[^0-9])",
        Path(book_path).stem, re.I,
    )
    if match:
        station = re.sub(r"[\s_]+", " ", match.group(1).strip()).casefold()
        return f"{station}|{match.group(2)}"
    return "file:" + str(Path(book_path).resolve()).casefold()


def load_chart_events(book_path: str | Path) -> tuple[ChartEvent, ...]:
    path = _events_path()
    if not path.exists():
        return ()
    profiles = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(profiles, dict):
        raise ValueError("Некорректный формат профилей событий.")
    return parse_chart_events(profiles.get(_key(book_path), ""))


def save_chart_events(book_path: str | Path, events: tuple[ChartEvent, ...]) -> None:
    path = _events_path()
    profiles = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if not isinstance(profiles, dict):
        raise ValueError("Некорректный формат профилей событий.")
    profiles[_key(book_path)] = format_chart_events(events)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".chart_events_", suffix=".json", delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(profiles, handle, ensure_ascii=False, indent=2)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
