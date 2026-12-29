"""One user-approved call to a checked draft. SDK isolation, not a Python sandbox."""
import ast
import asyncio
import json
import secrets
import tempfile
from pathlib import Path
from urllib.parse import unquote

import httpx

from backend.tool_worker import create_tool_app
from core.local_paths import app_dir
from service.files.example_compare import compare
from service.tools import api_contracts, harness_workspace, tool_execution
from service.tools.harness_library import difference_ticket, take_examples
from service.tools.shared_runtime import unload
from service.tools.tool_sdk import ToolSDK
from service.tools.tool_workers import workers


def _manual_only(files):
    # Conservative eligibility filter for ordinary generated code, not a sandbox.
    for name, source in files.items():
        if not name.startswith('backend/') or not name.endswith('.py'):
            continue
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import | ast.ImportFrom):
                modules = [node.module or ''] if isinstance(node, ast.ImportFrom) else [a.name for a in node.names]
                if any(m.split('.')[0] in {'httpx', 'requests', 'socket', 'subprocess', 'urllib', 'sqlite3', 'aiohttp'} for m in modules):
                    return True
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == 'sdk':
                if node.attr in {'actions', 'ai', 'start_batch', 'register_task', 'database', 'set_setting', 'get_setting', 'native_inputs'}:
                    return True
    return False


class ExampleSDK(ToolSDK):
    def __init__(self, project, name, root):
        super().__init__(project, name, data_dir=root / 'data')
        self.outputs = self.ai = self.actions = None
        self.generated = []

    def start_batch(self, values, handler):
        raise ValueError('Batch jobs are not available during acceptance')

    def register_task(self, name, title, handler):
        raise ValueError('Scheduled tools require manual verification')

    def add_result(self, path):
        path = Path(path)
        if (self.generated or path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1
                or not path.resolve().is_relative_to(self.data_dir.resolve() / 'outputs')
                or path.stat().st_size > 8 * 1024 * 1024):
            raise ValueError('Expected one small output')
        self.generated.append((path.read_bytes(), path.suffix.lower()[1:]))
        return {'id': 'example', 'name': path.name}


async def _run(root, target, files, route, examples, order, details):
    for name, text in files.items():
        if name.startswith('backend/'):
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding='utf-8')
    sdk = ExampleSDK(**target, root=root)
    config = dict(target, root=str(root), origin='http://127.0.0.1', port=80, token=secrets.token_hex(32))
    app = await tool_execution.io(create_tool_app, config, example_sdk=sdk)
    try:
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=config['origin'], trust_env=False,
            headers={'Authorization': 'Bearer ' + config['token']},
        ) as client:
            if sdk.diagnostics.interfaces == 'failed':
                return {'state': 'failed'}
            data, fmt, _, _ = examples[0]
            uploaded = await client.post('/api/sdk/inputs', files={'file': ('example.' + fmt, data)})
            args = {'file_id': uploaded.raise_for_status().json()['id']}
            response = await client.request(route['method'], route['path'], **({'json': args} if route['body'] else {'params': args}))
            if 'X-Calabash-Validation' in response.headers:
                return {'state': 'input', 'hint': unquote(response.headers['X-Calabash-Validation'])}
            if not response.is_success:
                return {'state': 'failed'}
            if len(examples) == 1:
                return {'state': 'executed'}
            if not sdk.generated:
                return {'state': 'mismatch', 'kind': 'missing'}
            return await tool_execution.io(compare, examples[1], sdk.generated[0], order, details)
    finally:
        unload(app.state.namespace)


async def accept(session, revision, items, order, confirmed):
    if confirmed is not True or not (order in ('ordered', 'unordered') or type(order) is int and 1 <= order <= 64):
        raise ValueError('Explicit example approval required')
    target = harness_workspace.state(session)
    if not target:
        return {'state': 'stale'}
    owner = harness_workspace.owner(session)
    key = workers.key(**target, chat_id=owner)
    worker = workers.items.get(key)

    def current():
        return (worker and worker.alive and workers.items.get(key) is worker and worker.revision == revision
                and harness_workspace.state(session) == target and harness_workspace.read_source(**target)['revision'] == revision)

    if not current():
        return {'state': 'stale'}
    source = harness_workspace.read_source(**target)
    files = source['files']
    manifest = json.loads(files['tool.json'])
    if not manifest.get('example') or manifest.get('requires') or _manual_only(files):
        return {'state': 'unsupported'}
    route = api_contracts.extract(files, example=manifest['example'])['example']
    examples = take_examples(items)
    queue = tool_execution.execution()
    queue.reserve()
    try:
        async with queue.slot(worker.sdk.owner), harness_workspace.checks.verified(**target, chat_id=owner, source=source):
            if not current() or source['revision'] != revision:
                return {'state': 'stale'}
            with tempfile.TemporaryDirectory(dir=app_dir(), prefix='accept-') as folder:
                async with asyncio.timeout(60):
                    details = []
                    result = await _run(Path(folder), target, files, route, examples, order, details)
            if not current():
                return {'state': 'stale'}
            if details:
                result['detailTicket'] = difference_ticket(session, revision, details)
            return result
    except Exception:
        # Do not propagate parser errors, user code exceptions or data into the task journal.
        return {'state': 'failed'}
    finally:
        queue.release()
