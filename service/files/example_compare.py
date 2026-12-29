"""Bounded local comparison. Keep cell previews separate from the summary."""
from collections import Counter
from decimal import Decimal
from itertools import zip_longest

from service.files.example_analysis import FORMULA, _csv, _excel, _kind, _table


def _value(value):
    if value is None or value == '':
        return None
    if _kind(value) in ('integer', 'decimal'):
        return ('number', Decimal(str(value)))
    return (_kind(value), str(value))


def _read(data, fmt, sheet, header):
    if fmt == 'xlsx':
        rows, info = _excel(data, sheet, exact=True)
        if info.get('formulas') or info.get('oversize') or info.get('merged'):
            raise ValueError('Unsupported sheet')
        title = info['sheets'][sheet]
    else:
        rows = _table(_csv(data)[0], exact=True)
        title = None
    if not 1 <= header <= len(rows):
        raise ValueError('Invalid header')
    names = rows[header - 1]
    if not names or any(not isinstance(v, str) or not v.strip() for v in names) or len(set(names)) != len(names):
        raise ValueError('Ambiguous header')
    body = []
    for row in rows[header:]:
        if len(row) > len(names) or FORMULA in row:
            raise ValueError('Ambiguous data')
        body.append(tuple(_value(v) for v in row + [None] * (len(names) - len(row))))
    return title, names, body


def compare(expected, actual, order, details=None):
    absent = object()

    def display(value):
        if value is absent:
            return None
        if isinstance(value, tuple):
            value = value[1]
        text = '' if value is None else str(value)
        return text[:120] + ('…' if len(text) > 120 else '')

    def record(row, column, x, y):
        if details is not None and len(details) < 20:
            details.append(dict(row=row, column=column, expected=display(x), actual=display(y)))

    def unmatched(rows, remaining, expected_side):
        for n, row in enumerate(rows, header + 1):
            if remaining[row]:
                remaining[row] -= 1
                i = next((j for j, cell in enumerate(row) if cell is not None), 0)
                record(n, i + 1, row[i] if expected_side else absent, absent if expected_side else row[i])

    data, fmt, sheet, header = expected
    if actual[1] != fmt:
        return {'state': 'mismatch', 'kind': 'format'}
    try:
        title, names, left = _read(data, fmt, sheet, header)
        other, fields, right = _read(actual[0], fmt, sheet, header)
    except Exception:
        return {'state': 'unsupported'}
    counts = {'expected': len(left), 'actual': len(right)}
    if title != other or names != fields:
        if title != other:
            record(0, 0, title, other)
        for i, (x, y) in enumerate(zip_longest(names, fields, fillvalue=absent), 1):
            if x != y:
                record(header, i, x, y)
        return {'state': 'mismatch', 'kind': 'structure', **counts}
    if not left:
        return {'state': 'unsupported'}
    if type(order) is int:
        if not 1 <= order <= len(names):
            return {'state': 'unsupported'}
        key = order - 1
        left_keys = [row[key] for row in left]
        by_key = {row[key]: row for row in right}
        if None in left_keys or None in by_key or len(set(left_keys)) != len(left) or len(by_key) != len(right):
            return {'state': 'ambiguous'}
        expected_keys = set(left_keys)
        missing = len(expected_keys - by_key.keys())
        extra = len(by_key.keys() - expected_keys)
        if missing or extra:
            for n, k in enumerate(left_keys, header + 1):
                if k not in by_key:
                    record(n, order, k, absent)
            for n, k in enumerate(by_key, header + 1):
                if k not in expected_keys:
                    record(n, order, absent, k)
            return {'state': 'mismatch', 'kind': 'rows', 'missing': missing, 'extra': extra, **counts}
        right = [by_key[k] for k in left_keys]
    if order == 'unordered':
        a_counts, b_counts = Counter(left), Counter(right)
        missing = sum((a_counts - b_counts).values())
        extra = len(right) - len(left) + missing
        if missing or extra:
            unmatched(left, a_counts - b_counts, True)
            unmatched(right, b_counts - a_counts, False)
            return {'state': 'mismatch', 'kind': 'rows', 'missing': missing, 'extra': extra, **counts}
    else:
        changes = Counter()
        first = None
        for n, (a, b) in enumerate(zip_longest(left, right), header + 1):
            if a is None or b is None:
                for i, cell in enumerate(a or b, 1):
                    record(n, i, cell if a else absent, cell if b else absent)
                continue
            for column, (x, y) in enumerate(zip(a, b), 1):
                if x != y:
                    record(n, column, x, y)
                    first = first or [n, column]
                    changes[column] += 1
        if changes or len(left) != len(right):
            return {'state': 'mismatch', 'kind': 'values', 'first': first,
                    'columns': list(changes.items()), **counts}
    return {'state': 'passed', **counts}
