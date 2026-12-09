"""Validation of the half-hour timeline used by the calculation."""
from pathlib import Path

import numpy as np
import pandas as pd

HALF_HOUR = pd.Timedelta(minutes=30)
DATE_TOLERANCE = pd.Timedelta(seconds=1)


class DateValidationError(ValueError):
    """A date problem the user can locate and correct in the input."""


def book_date_location(path, column=None):
    location = f'Файл «{Path(path).name}», лист «Данные»' if path else 'Лист «Данные»'
    return f'{location}, столбец {column}' if column else location


def _clock_dates(dates):
    return dates.dt.tz_localize(None) if dates.dt.tz is not None else dates


def normalize_half_hour_dates(dates):
    clock = _clock_dates(dates)
    offset = clock.dt.round(HALF_HOUR) - clock
    return dates + offset.where(offset.abs() <= DATE_TOLERANCE, pd.Timedelta(0))


def _row_date(dates, position, excel_rows):
    date = dates.iloc[position].isoformat(sep=' ')
    if excel_rows is not None and pd.notna(excel_rows[position]):
        return f'строка {int(excel_rows[position])} — {date}'
    return f'запись {position + 1} — {date}'


def require_unique_dates(dates, original, location, excel_rows=None):
    repeated = dates.notna() & dates.duplicated(keep=False)
    if not repeated.any():
        return
    first = int(np.flatnonzero(repeated)[0])
    stamp = dates.iloc[first]
    second = int(np.flatnonzero(dates.eq(stamp))[1])
    collided = original.iloc[first] != original.iloc[second]
    cause = 'Совпадение после округления до получаса' if collided else 'Повторяющиеся временные метки'
    left = _row_date(original, first, excel_rows)
    right = _row_date(original, second, excel_rows)
    normalized = f' Обе записи округлены до {stamp.isoformat(sep=" ")}.' if collided else ''
    raise DateValidationError(
        f'{location}. {cause} — {left} и {right}.{normalized} Сверьте даты с исходной выгрузкой.'
    )


def require_half_hour_grid(dates, location, excel_rows=None, *, original=None):
    """Check sorted, valid dates on the local :00/:30 grid."""
    clock = _clock_dates(dates)
    off_grid = clock.ne(clock.dt.round(HALF_HOUR))
    if not off_grid.any():
        return
    original = dates if original is None else original
    if len(dates) > 1:
        gaps = dates.diff().iloc[1:]
        irregular = np.flatnonzero(gaps.mod(HALF_HOUR).ne(pd.Timedelta(0)))
        left = int(irregular[0]) if len(irregular) else min(int(np.flatnonzero(off_grid)[0]), len(dates) - 2)
        interval = original.iloc[left + 1] - original.iloc[left]
        clock_interval = str(interval).split(' days ')[-1]
        interval_label = f'{interval.days} д. {clock_interval}' if interval.days else clock_interval
        detail = f'{_row_date(original, left, excel_rows)} и {_row_date(original, left + 1, excel_rows)}. '
        detail += f'Фактический интервал {interval_label}'
    else:
        detail = _row_date(original, 0, excel_rows)
    raise DateValidationError(
        f'{location}. Требуются получасовые метки :00 и :30 с допуском 1 с — {detail}. '
        'Сверьте время записей с исходной выгрузкой.'
    )
