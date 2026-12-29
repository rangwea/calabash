"""Host-only tool library actions. ZIP transfers are bounded, inert and ephemeral."""
import base64
import json
import time
from difflib import SequenceMatcher
from uuid import uuid4

from core.local_paths import app_dir
from service.files.example_analysis import MAX_ROWS, analyze
from service.tools import harness_workspace as workspace
from service.tools import tool_bundles as bundles
from service.tools import tool_execution, work_drafts
from service.tools.source_credentials import strip_credentials
from service.tools.tool_workers import build_bundle, workers

CHUNK = 192 * 1024
_tickets = {}


def _prune():
    for key, value in tuple(_tickets.items()):
        if value['expires'] < time.monotonic():
            del _tickets[key]


def _ticket(kind, **values):
    _prune()
    if len(_tickets) >= 4:
        raise ValueError('Too many pending archives')
    key = uuid4().hex
    _tickets[key] = {'kind': kind, 'expires': time.monotonic() + 600, **values}
    return key


def _get(key, kind):
    _prune()
    value = _tickets.get(key)
    if not value or value['kind'] != kind:
        raise ValueError('Archive selection expired')
    return value


def conversation(project, name, session=None):
    project, name = bundles.identity(project), bundles.identity(name)
    bundles.read(project, name)
    root = app_dir() / 'harness' / 'tool-conversations'
    path = root / f'{project}.{name}.json'
    for part in (path, *path.parents):
        if part.is_symlink():
            raise ValueError('Linked conversation mapping is forbidden')
        if part == app_dir():
            break
    if session is None:
        if not path.exists():
            return None
        if path.stat().st_size > 2048:
            raise ValueError('Invalid conversation mapping')
        result = json.loads(path.read_text())
        workspace.owner(result)
        return result
    workspace.owner(session)
    workspace.bind(session, project, name)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = root / (uuid4().hex + '.tmp')
    try:
        with temporary.open('x') as handle:
            temporary.chmod(0o600)
            json.dump(session, handle)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return session


def _memory_review(before, after):
    # Compare only the text safe to display. Keep adjacent removals and additions together.
    old = strip_credentials(before).splitlines()
    content = strip_credentials(after)
    new = content.splitlines()
    changes = []
    for tag, i, j, a, b in SequenceMatcher(None, old, new).get_opcodes():
        if tag == 'equal':
            continue
        if i < j:
            changes.append({'kind': 'removed', 'text': '\n'.join(old[i:j])})
        if a < b:
            changes.append({'kind': 'added', 'text': '\n'.join(new[a:b])})
    return {'content': content, 'changes': changes}


def take_examples(items):
    if not isinstance(items, list) or not 1 <= len(items) <= 2:
        raise ValueError('Select one or two tables')
    examples = []
    for item in items:
        value = _get(item['ticket'], 'example')
        sheet, header = item['sheet'], item['header']
        if type(sheet) is not int or not 0 <= sheet < 64 or type(header) is not int or not 0 <= header <= MAX_ROWS:
            raise ValueError('Invalid table selection')
        examples.append((bytes(value['data']), value['format'], sheet, header))
    for item in items:
        _tickets.pop(item['ticket'], None)
    return examples


def difference_ticket(session, revision, details):
    try:
        return _ticket('differences', session=session, revision=revision, details=details)
    except ValueError:
        return None  # A full transfer queue must not invalidate the comparison.


async def dispatch(operation, params):
    if workers.stopping:
        raise ValueError('Calabash is closing')
    if operation == 'example_differences' and set(params) == {'session', 'revision', 'ticket'}:
        value = _get(params['ticket'], 'differences')
        if value['session'] != params['session'] or value['revision'] != params['revision']:
            raise ValueError('Invalid comparison')
        _tickets.pop(params['ticket'])
        target = workspace.state(params['session'])
        if not target or workspace.read_source(**target)['revision'] != value['revision']:
            raise ValueError('Stale comparison')
        return {'details': value['details']}
    if operation == 'memory' and set(params) == {'project', 'name'}:
        source = bundles.read(**params)
        return {'content': strip_credentials(source['files'].get('MEMORY.md', '')), 'revision': source['revision']}
    if operation == 'memory_review' and set(params) == {'session', 'revision', 'published'}:
        target = workspace.state(params['session'])
        if not target:
            raise ValueError('No bound tool')
        draft = work_drafts.snapshot(**target)
        current = bundles.read(**target) if params['published'] else {'files': {}, 'revision': ''}
        if draft['revision'] != params['revision'] or current['revision'] != params['published']:
            raise ValueError('Tool changed before review')
        return _memory_review(current['files'].get('MEMORY.md', ''), draft['files'].get('MEMORY.md', ''))
    if operation == 'conversation' and set(params) == {'project', 'name', 'session'}:
        return conversation(**params)
    if operation == 'delete' and set(params) == {'project', 'name', 'revision', 'confirmed'}:
        if params['confirmed'] is not True:
            raise ValueError('Deletion confirmation required')
        bundles.delete(params['project'], params['name'], params['revision'])
        return {'deleted': True}
    if operation == 'example_begin' and set(params) == {'format'} and params['format'] in ('xlsx', 'csv'):
        return {'ticket': _ticket('example', data=bytearray(), format=params['format'])}
    if operation == 'analyze_examples' and set(params) == {'items'}:
        examples = take_examples(params['items'])
        return await tool_execution.io(analyze, examples)
    if operation == 'begin' and not params:
        return {'ticket': _ticket('upload', data=bytearray())}
    if operation in ('upload', 'example_upload') and set(params) == {'ticket', 'offset', 'data'}:
        value = _get(params['ticket'], 'example' if operation == 'example_upload' else 'upload')
        if type(params['offset']) is not int or params['offset'] != len(value['data']):
            raise ValueError('Unexpected archive offset')
        if not isinstance(params['data'], str) or len(params['data']) > CHUNK * 4 // 3:
            raise ValueError('Archive chunk too large')
        chunk = base64.b64decode(params['data'], validate=True)
        if len(value['data']) + len(chunk) > bundles.MAX_TOTAL:
            raise ValueError('Archive too large')
        value['data'].extend(chunk)
        return {'offset': len(value['data'])}
    if operation == 'inspect' and set(params) == {'ticket'}:
        value = _get(params['ticket'], 'upload')
        files = bundles.inspect_zip(bytes(value['data']))
        meta = bundles.validate(files)
        existing = next((tool for tool in bundles.list_tools() if (tool['project'], tool['name']) == (meta['project'], meta['name'])), None)
        value.update(kind='import', files=files)
        del value['data']
        return {'hasMemory': bool(files.get('MEMORY.md')), 'manifest': {key: meta.get(key, '') for key in ('project', 'name', 'title', 'description')}, 'revision': existing['revision'] if existing else ''}
    if operation == 'import' and set(params) == {'ticket', 'revision', 'confirmed'}:
        if params['confirmed'] is not True:
            raise ValueError('Import confirmation required')
        value = _get(params['ticket'], 'import')
        files = value['files']
        meta = bundles.validate(files)
        project, name = meta['project'], meta['name']
        if workers.is_open(project, name) or await workers.running(project, name):
            raise ValueError('Close this tool before replacing it')
        built = await build_bundle(files)
        async with workers.publication(project, name):
            if workers.is_open(project, name):
                raise ValueError('Close this tool before replacing it')
            result = bundles.write(project, name, files, params['revision'], built_dist=built / 'dist')
        _tickets.pop(params['ticket'], None)
        return result
    if operation == 'export' and set(params) in ({'project', 'name'}, {'project', 'name', 'memory_revision'}):
        data = bundles.export_zip(**params)
        return {'ticket': _ticket('export', data=data), 'size': len(data), 'name': bundles.identity(params['name']) + '.zip'}
    if operation == 'read' and set(params) == {'ticket', 'offset'}:
        value = _get(params['ticket'], 'export')
        offset = params['offset']
        if type(offset) is not int or not 0 <= offset < len(value['data']):
            raise ValueError('Invalid archive offset')
        return {'data': base64.b64encode(value['data'][offset:offset + CHUNK]).decode('ascii')}
    if operation == 'discard' and set(params) == {'ticket'}:
        _tickets.pop(params['ticket'], None)
        return {'discarded': True}
    raise ValueError('Unsupported library operation')
