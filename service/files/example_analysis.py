"""Local, bounded table inspection. Only schema and candidate relationships leave this module."""
import csv
import io
import re
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from zipfile import ZipFile

FORMULA = object()
MAX_ROWS = 20_000
MAX_COLUMNS = 64
MAX_CELLS = 200_000
NUMBER = re.compile(r'[+-]?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?')


def _csv(data):
    for encoding in ('utf-8-sig', 'gb18030'):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ValueError('Unsupported encoding')
    if '\x00' in text:
        raise ValueError('Binary content')
    try:
        sep = csv.Sniffer().sniff(text[:8192], delimiters=',;\t|').delimiter
    except csv.Error:
        sep = ','
    return csv.reader(io.StringIO(text, newline=''), delimiter=sep, strict=True), {'encoding': encoding, 'separator': sep}


def _excel(data, sheet, *, exact=False):
    from openpyxl import load_workbook

    merged_sheets = set()
    with ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        if len(entries) > 512 or sum(e.file_size for e in entries) > 32 * 1024 * 1024:
            raise ValueError('Workbook too large')
        for entry in entries:
            if entry.filename.lower().endswith(('.bin', '.xlsm')) or entry.flag_bits & 1:
                raise ValueError('Unsupported workbook')
            if entry.filename.lower().endswith(('.xml', '.rels')):
                xml = archive.read(entry)
                if b'mergeCell' in xml:
                    merged_sheets.add(entry.filename)
                if b'<!DOCTYPE' in xml or b'<!ENTITY' in xml or b'\x00' in xml:
                    raise ValueError('Unexpected XML declarations')
    book = load_workbook(io.BytesIO(data), read_only=True, keep_links=False)
    try:
        sheets = [ws.title for ws in book.worksheets if ws.sheet_state == 'visible']
        if not 0 <= sheet < len(sheets) <= 64:
            raise ValueError('Invalid worksheet')
        ws = book[sheets[sheet]]
        ws.reset_dimensions()
        # Do not trust worksheet dimensions or evaluate formulas.
        formulas = set()

        def rows():
            for row in ws.iter_rows():
                values = []
                for i, cell in enumerate(row):
                    if cell.data_type == 'f':
                        formulas.add(i)
                        values.append(FORMULA)
                    else:
                        values.append(cell.value)
                yield values

        info = {'sheets': sheets, 'sheet': sheet, 'merged': ws._worksheet_path in merged_sheets}
        try:
            records = _table(rows(), exact=exact)
        except OverflowError:
            return [], {**info, 'oversize': True}
        info['formulas'] = sorted(i + 1 for i in formulas)
        return records, info
    finally:
        book.close()


def _table(rows, *, exact=False):
    records = []
    width = 0
    for n, row in enumerate(rows, 1):
        if n > MAX_ROWS or len(row) > MAX_COLUMNS:
            raise OverflowError('Table too large')
        values = list(row) if exact else [v.strip() if isinstance(v, str) else v for v in row]
        while values and values[-1] in ('', None):
            values.pop()
        width = max(width, len(values))
        if n * width > MAX_CELLS:
            raise OverflowError('Table too large')
        records.append(values)
    return records


def _kind(value):
    if isinstance(value, bool):
        return 'boolean'
    if isinstance(value, date):
        return 'date'
    if isinstance(value, (int, float)):
        return 'integer' if isinstance(value, int) else 'decimal'
    text = str(value)
    if len(text) <= 15 and NUMBER.fullmatch(text):
        return 'decimal' if '.' in text else 'integer'
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}', text):
        try:
            date.fromisoformat(text)
            return 'date'
        except ValueError:
            pass
    return 'text'


def _profile(data, fmt, sheet, header):
    if fmt == 'xlsx':
        rows, info = _excel(data, sheet)
    else:
        reader, info = _csv(data)
        rows = _table(reader)
    if not header:
        # Prefer the first broad text row over a single merged title.
        sample = rows[:20]
        first = next((i for i, row in enumerate(sample) if row), 0)
        header = next((i for i, row in enumerate(sample) if sum(v not in ('', None) for v in row) > 1), first) + 1
    if header > len(rows) or not rows[header - 1]:
        return {**info, 'header': header, 'empty': True}, []
    body = [row for row in rows[header:] if row]
    names = rows[header - 1]
    width = max([len(names), *(len(row) for row in body)])
    labels = [str(v if v is not None and v is not FORMULA else '').strip()[:100] for v in names] + [''] * (width - len(names))
    columns, vectors = [], []
    for i, label in enumerate(labels):
        values = [row[i] if i < len(row) and row[i] not in ('', FORMULA) else None for row in body]
        present = [v for v in values if v is not None]
        kinds = {_kind(v) for v in present}
        if kinds == {'integer', 'decimal'}:
            kinds = {'decimal'}
        kind = next(iter(kinds)) if len(kinds) == 1 else 'mixed' if kinds else 'empty'
        columns.append({'name': label, 'type': kind, 'empty': len(body) - len(present),
                        'unique': bool(body) and len(set(present)) == len(body)})
        vectors.append(values)
    return {**info, 'header': header, 'rows': len(body), 'columns': columns}, vectors


def _compare(left, right, a, b):
    names, targets = ([c['name'] for c in table['columns']] for table in (left, right))
    facts = []
    if not all(names + targets) or len(set(names)) != len(names) or len(set(targets)) != len(targets):
        return [{'kind': 'ambiguous'}]
    for name in names:
        if name not in targets:
            facts.append({'kind': 'removed', 'name': name})
    for name in targets:
        if name not in names:
            facts.append({'kind': 'added', 'name': name})
    if set(names) == set(targets) and names != targets:
        facts.append({'kind': 'reorder'})
    if left.get('formulas') or right.get('formulas') or not left['rows'] or not right['rows']:
        return facts
    if left['rows'] == right['rows']:
        sources = {i: Counter(col) for i, col in enumerate(a) if names[i] not in targets and len(set(col)) > 1}
        for j, name in enumerate(targets):
            if name not in names:
                counts = Counter(b[j])
                matches = [names[i] for i, values in sources.items() if values == counts]
                if len(matches) == 1:
                    facts.append({'kind': 'rename', 'name': matches[0], 'target': name})
    elif left['rows'] > right['rows']:
        if set(names) == set(targets):
            before = Counter(zip(*a))
            after = Counter(zip(*(b[targets.index(name)] for name in names)))
            if before.keys() == after.keys() and len(after) == right['rows']:
                facts.append({'kind': 'distinct'})
            elif after <= before:
                facts.append({'kind': 'subset'})
        # Limit the search to a single shared key and a single output measure.
        if len(targets) == 2:
            for j, key in enumerate(targets):
                if key not in names or not right['columns'][j]['unique']:
                    continue
                groups = a[names.index(key)]
                if None in groups or set(groups) != set(b[j]) or right['columns'][1-j]['type'] not in ('integer', 'decimal'):
                    continue
                expected = {k: Decimal(str(v)) for k, v in zip(b[j], b[1-j]) if v is not None}
                if Counter(groups) == expected:
                    facts.append({'kind': 'count', 'name': key, 'target': targets[1-j]})
                for i, col in enumerate(left['columns']):
                    if col['name'] == key or col['empty'] or col['type'] not in ('integer', 'decimal'):
                        continue
                    sums = defaultdict(Decimal)
                    for group, value in zip(groups, a[i]):
                        sums[group] += Decimal(str(value))
                    if sums == expected:
                        facts.append({'kind': 'sum', 'name': key, 'source': names[i], 'target': targets[1-j]})
    return facts


def analyze(examples):
    try:
        tables, vectors = zip(*(_profile(*example) for example in examples))
        facts = _compare(*tables, *vectors) if len(tables) == 2 and all(vectors) else []
        return {'tables': tables, 'facts': facts}
    except Exception:
        # Parser exceptions can contain actual field values. Do not forward them to logs.
        return {'error': 'invalid_example'}
