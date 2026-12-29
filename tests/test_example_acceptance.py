"""Exercise actual draft, private bridge, temporary runtime and local comparison."""
import base64
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook

from backend.harness_bridge import dispatch
from service.files.example_compare import compare
from service.tools import api_contracts
from service.tools import harness_workspace as workspace
from service.tools.harness_library import dispatch as library
from tests.test_tool_bundles import fixture

BACKEND = '''
from fastapi import HTTPException

def setup(app, sdk):
    @app.get('/api/process', operation_id='process', response_model=int)
    def process(file_id: str) -> int:
        raw = sdk.input_path(file_id).read_text()
        if 'bad' in raw:
            raise HTTPException(400, detail={'row': 2, 'field': 'amount', 'reason': 'number'})
        if 'crash' in raw:
            raise RuntimeError('private-marker')
        path = sdk.output_path('result.csv')
        path.write_text(raw.replace('18', '19'))
        sdk.add_result(path)
        return 1
'''


class AcceptanceTests(unittest.IsolatedAsyncioTestCase):
    def test_comparison(self):
        expected = (b'id,n\n01,7.00\n02,4\n01,7\n', 'csv', 0, 1)
        for data, order, state in [
            (b'id,n\n01,7\n02,4\n01,7.0\n', 'ordered', 'passed'),
            (b'id,n\n01,7\n01,7\n02,4\n', 'unordered', 'passed'),
            (b'id,n\n01,7\n02,4\n02,4\n', 'unordered', 'mismatch'),
            (b'id,n\n1,7\n02,4\n01,7\n', 'ordered', 'mismatch'),
            (b'id,n\n01 ,7\n02,4\n01,7\n', 'ordered', 'mismatch'),
        ]:
            self.assertEqual(state, compare(expected, (data, 'csv'), order)['state'])
        self.assertEqual('ambiguous', compare(expected, (expected[0], 'csv'), 1)['state'])
        keyed = (b'id,n\n01,7\n02,4\n', 'csv', 0, 1)
        self.assertEqual('passed', compare(keyed, (b'id,n\n02,4\n01,7\n', 'csv'), 1)['state'])
        details = []
        report = compare(keyed, (b'id,n\n02,4\n01,private-marker\n', 'csv'), 1, details)
        self.assertNotIn('private-marker', str(report))
        self.assertEqual([dict(row=2, column=2, expected='7', actual='private-marker')], details)
        details = []
        compare(keyed, (b'id,n\n02,4\n03,7\n', 'csv'), 'unordered', details)
        self.assertEqual([('01', None), (None, '03')], [(d['expected'], d['actual']) for d in details])
        book = Workbook()
        book.active.append(['n'])
        book.active.append([2])
        stream = io.BytesIO()
        book.save(stream)
        data = stream.getvalue()
        self.assertEqual('passed', compare((data, 'xlsx', 0, 1), (data, 'xlsx'), 'ordered')['state'])
        self.assertEqual('format', compare(expected, (data, 'xlsx'), 'ordered')['kind'])

        book.active['A2'] = 'private-marker'
        stream = io.BytesIO()
        book.save(stream)
        details = []
        report = compare((data, 'xlsx', 0, 1), (stream.getvalue(), 'xlsx'), 'ordered', details)
        self.assertNotIn('private-marker', str(report))
        self.assertEqual([dict(row=2, column=1, expected='2', actual='private-marker')], details)

    def test_contract(self):
        declaration = {'example': {'operation': 'process'}}
        post = 'from pydantic import BaseModel\nclass Input(BaseModel):\n    file_id: str\n' + BACKEND.replace('app.get', 'app.post').replace('file_id: str', 'payload: Input')
        contract = api_contracts.extract({'backend/main.py': post}, example=declaration['example'])
        self.assertEqual('POST', contract['example']['method'])
        for arg in ['count: int', 'file_id: int', 'file_id: str, flag: bool']:
            files = {'backend/main.py': BACKEND.replace('file_id: str', arg)}
            with self.assertRaises(api_contracts.ContractError):
                api_contracts.extract(files, example=declaration['example'])

    async def test_accept_repair_recheck(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HOME=home, USERPROFILE=home):
            session = 'acceptance'
            target = {'project': 'demo', 'name': 'counter'}
            files = fixture()
            files['tool.json'] = json.dumps({**json.loads(files['tool.json']), 'example': {'operation': 'process'}})
            files['backend/main.py'] = BACKEND
            files['MEMORY.md'] = 'Include negative amounts.'

            async def run(revision, *samples):
                items = []
                for data in samples:
                    ticket = (await library('example_begin', {'format': 'csv'}))['ticket']
                    await library('example_upload', {'ticket': ticket, 'offset': 0, 'data': base64.b64encode(data).decode()})
                    items.append({'ticket': ticket, 'sheet': 0, 'header': 1})
                try:
                    return await dispatch('workspace.accept_example', dict(session=session, revision=revision,
                                          items=items, order='ordered', confirmed=True))
                finally:
                    for item in items:
                        await library('discard', {'ticket': item['ticket']})

            try:
                for i, (path, content) in enumerate(files.items()):
                    await workspace.agent_call(session, str(i), 'write_tool_file', dict(target, path=path, content=content))
                old = (await workspace.preview(session))['revision']
                sample = b'name,amount\nprivate-marker,18\n'
                result = await run(old, sample, sample)
                self.assertEqual('mismatch', result['state'], result)
                self.assertEqual([2, 2], result['first'])
                self.assertNotIn('private-marker', str(result))
                request = dict(session=session, revision=old, ticket=result['detailTicket'])
                for invalid in (dict(request, session='other'), dict(request, revision='wrong')):
                    with self.assertRaises(ValueError):
                        await library('example_differences', invalid)
                details = await library('example_differences', request)
                self.assertEqual([dict(row=2, column=2, expected='18', actual='19')], details['details'])
                with self.assertRaises(ValueError):
                    await library('example_differences', request)
                self.assertEqual('executed', (await run(old, sample))['state'])
                self.assertEqual('input', (await run(old, b'bad'))['state'])
                self.assertEqual({'state': 'failed'}, await run(old, b'crash'))
                args = dict(target, path='backend/main.py')
                await workspace.agent_call(session, 'read', 'read_tool_file', args)
                await workspace.agent_call(session, 'fix', 'write_tool_file', dict(args, content=BACKEND.replace("'19'", "'18'")))
                self.assertEqual('stale', (await run(old, sample))['state'])
                new = (await workspace.preview(session, refresh=True))['revision']
                self.assertEqual('passed', (await run(new, sample, sample))['state'])
                self.assertFalse(list(Path(home).rglob('result.csv')))
                self.assertFalse(list(Path(home).rglob('accept-*')))
                self.assertEqual(files['MEMORY.md'], workspace.read_source(**target)['files']['MEMORY.md'])
            finally:
                await dispatch('workspace.close', {'session': session})
                workspace.release(session)
