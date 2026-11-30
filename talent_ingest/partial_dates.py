"""Shared partial-date parsing and comparison, used by any pure planner that matches an
observation's effective/event date against a stored (year, month, day, precision) field group -
today history_updates.py (start/end) and risk_records.py (event); factored out so neither module
depends on the other for date logic that belongs to both equally.

A partial date is (year, month, day, precision); month/day are 0 when the precision doesn't
carry them (mirrors how a stored row represents year/month precision: the unused *_month/*_day
fields are 0, not null - see config/relational_schema.json and existing test fixtures). Only
'day'/'month'/'year' are ever matched against; 'estimated_year' and 'unknown' remain excluded -
too uncertain to compare, not merely coarse.
"""
import calendar
from datetime import date
import re

COMPARABLE_PRECISIONS = ('day', 'month', 'year')


def parse_effective(value):
    """Accepts an ISO date (YYYY-MM-DD), an ISO month (YYYY-MM) or a bare year (YYYY) - the
    precision an observation can honestly claim is whatever the source actually states, not
    always a fabricated day. Never infers a day/month that wasn't in the source string."""
    if isinstance(value, str) and re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
        year, month, day = (int(part) for part in value.split('-'))
        date(year, month, day)  # raises ValueError on an impossible calendar date (incl. year 0)
        return (year, month, day, 'day')
    if isinstance(value, str) and re.fullmatch(r'[0-9]{4}-[0-9]{2}', value):
        year, month = (int(part) for part in value.split('-'))
        if not 1 <= year <= 9999:
            raise ValueError('year out of range')
        if not 1 <= month <= 12:
            raise ValueError('invalid month')
        return (year, month, 0, 'month')
    if isinstance(value, str) and re.fullmatch(r'[0-9]{4}', value):
        year = int(value)
        if not 1 <= year <= 9999:
            raise ValueError('year out of range')
        return (year, 0, 0, 'year')
    raise ValueError('exact or partial (year/month/day) effective date required')


def record_partial(row, prefix):
    """The stored counterpart of parse_effective: reads prefix_year/_month/_day/_precision off
    an existing row into the same (year, month, day, precision) shape, or None if the precision
    isn't one of the three this module matches against, or the stored value is malformed. Never
    guesses a missing/invalid component."""
    precision = row.get(prefix + '_precision')
    if precision not in COMPARABLE_PRECISIONS:
        return None
    year = row.get(prefix + '_year')
    if type(year) is not int:
        return None
    month = row.get(prefix + '_month') if precision in ('month', 'day') else 0
    day = row.get(prefix + '_day') if precision == 'day' else 0
    if precision in ('month', 'day') and type(month) is not int:
        return None
    if precision == 'day' and type(day) is not int:
        return None
    try:
        if precision == 'day':
            date(year, month, day)
    except (ValueError, TypeError):
        return None
    return (year, month or 0, day or 0, precision)


def partial_equal(a, b):
    """Exact match: same precision AND identical specified components. A coarser and a finer
    date are never treated as equal, even when the finer one falls inside the coarser one's
    range - that would be guessing which day/month within the coarser date is meant."""
    return a is not None and b is not None and a == b


def comparable(a, b):
    """Ordering (before/after) between two partial dates is only safe when both were recorded
    at the SAME precision. "2020" and "2020-06-15" cannot be safely ordered - the year could be
    before, after, or (most likely) contain the day - so any ordering comparison between
    different precisions must be treated as unknown, not guessed via one endpoint of the
    coarser range."""
    return a is not None and b is not None and a[3] == b[3]


def partial_before(a, b):
    """a strictly precedes b. Caller must already know comparable(a, b) is True."""
    return (a[0], a[1], a[2]) < (b[0], b[1], b[2])


def interval(partial):
    """The inclusive [start, end] real-date range a partial date could mean."""
    year, month, day, precision = partial
    if precision == 'day':
        exact = date(year, month, day)
        return exact, exact
    if precision == 'month':
        return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])
    return date(year, 1, 1), date(year, 12, 31)


def is_future(partial, as_of):
    """True only when the partial date's ENTIRE possible range is after as_of - i.e. genuinely,
    unambiguously future."""
    lo, _hi = interval(partial)
    return lo > as_of


def is_definitely_past_or_present(partial, as_of):
    """True only when the partial date's ENTIRE possible range is at or before as_of - i.e.
    genuinely, unambiguously not future.

    A partial date is NEITHER is_future NOR is_definitely_past_or_present exactly when as_of
    falls strictly inside its range (e.g. effective='2026', as_of=2026-01-02: the year could
    still resolve to any later date in 2026, including one still ahead of as_of). That case is
    genuinely uncertain, not "probably current" - callers MUST check both predicates and treat
    "neither" as unknown (hold), matching this module's rule that an unresolvable date is never
    guessed in either direction. A day-precision partial never straddles (its range is a single
    point), so this reduces exactly to the original exact-day comparison for 'day' precision.
    """
    _lo, hi = interval(partial)
    return hi <= as_of


def date_fields(prefix, partial):
    """Builds prefix_year/_month/_day/_precision from a partial date honestly: a field the
    precision doesn't carry is omitted from the dict entirely (never sent as a fabricated 0),
    matching entity_apply's own contract where an omitted key is simply not checked."""
    year, month, day, precision = partial
    fields = {prefix + '_year': year, prefix + '_precision': precision}
    if precision in ('month', 'day'):
        fields[prefix + '_month'] = month
    if precision == 'day':
        fields[prefix + '_day'] = day
    return fields
