"""Synthetic spreadsheet examples only. No model, tool execution or local business data."""
import base64
import io
import json
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from openpyxl import Workbook

from service.files import example_analysis as examples
from service.tools import harness_library as library


def csv(text, header=0):
    return text.encode(), 'csv', 0, header


def excel():
    book = Workbook()
    book.active.title = '说明'
    sheet = book.create_sheet('订单')
    sheet.append(['示例标题'])
    sheet.merge_cells('A1:C1')
    for row in [['客户', '金额', '编号'], ['甲公司', 100, '001'], ['甲公司', 20, '002'], ['乙公司', 75, '003']]:
        sheet.append(row)
    book.create_sheet('公式').append(['日期', '税额'])
    book['公式'].append(['2026-05-09', '=200*0.1'])
    data = io.BytesIO()
    book.save(data)
    return data.getvalue()


class TableTests(unittest.TestCase):
    def test_multi_sheet_and_group_sum_no_rows_or_unused_names_in_facts(self):
        result = examples.analyze([(excel(), 'xlsx', 1, 0), csv('客户,合计\n乙公司,75\n甲公司,120')])
        source, target = result['tables']
        self.assertEqual((source['header'], source['rows'], target['rows']), (2, 3, 2))
        self.assertTrue(source['merged'])
        self.assertEqual(source['columns'][2]['type'], 'text')
        self.assertIn({'kind': 'sum', 'name': '客户', 'source': '金额', 'target': '合计'}, result['facts'])
        self.assertNotIn('甲公司', json.dumps(result, ensure_ascii=False))
        self.assertNotIn('120', json.dumps(result))

    def test_formula_and_empty_sheet(self):
        tables = examples.analyze([(excel(), 'xlsx', 0, 0), (excel(), 'xlsx', 2, 1)])['tables']
        self.assertTrue(tables[0]['empty'])
        self.assertEqual(tables[1]['formulas'], [2])
        self.assertNotIn('200*', str(tables))

    def test_csv_header_types_encoding(self):
        data = '备注;示例;表\n编号;日期;金额\n0001;2026-01-02;12.50\n0002;2026-02-10;'.encode('gb18030')
        table = examples.analyze([(data, 'csv', 0, 2)])['tables'][0]
        self.assertEqual(table['separator'], ';')
        self.assertEqual([col['type'] for col in table['columns']], ['text', 'date', 'decimal'])
        self.assertEqual(table['columns'][2]['empty'], 1)

    def test_candidates_require_exact_sample_match(self):
        source = csv('group,price\nA,0.1\nA,0.2\nB,1')
        def matches(target):
            return {f['kind'] for f in examples.analyze([source, csv(target)])['facts']}
        self.assertIn('sum', matches('group,total\nA,0.3\nB,1'))
        self.assertNotIn('sum', matches('group,total\nA,0.3\nB,2'))
        self.assertIn('count', matches('group,count\nA,2\nB,1'))
        self.assertIn('rename', matches('group,cost\nA,0.2\nB,1\nA,0.1'))
        self.assertIn('subset', matches('group,price\nA,0.2'))
        self.assertNotIn('subset', matches('group,price\nA,99'))
        self.assertIn('reorder', matches('price,group\n0.2,A'))
        self.assertIn('ambiguous', matches('x,x\n1,2'))
        self.assertEqual(examples.analyze([csv('x\n1\n1\n2'), csv('x\n2\n1')])['facts'], [{'kind': 'distinct'}])

    def test_limits_and_invalid_files(self):
        stream = io.BytesIO()
        with ZipFile(stream, 'w') as archive:
            archive.writestr('test.xml', '<!DOCTYPE x>')
        for file in [csv('x,' * 66), csv('x\n' * 20001), csv('x\x00'), (stream.getvalue(), 'xlsx', 0, 0)]:
            self.assertEqual(examples.analyze([file]), {'error': 'invalid_example'})
        with patch.object(examples, 'MAX_ROWS', 2):
            table = examples.analyze([(excel(), 'xlsx', 1, 0)])['tables'][0]
            self.assertTrue(table['oversize'])
            self.assertIn('公式', table['sheets'])
        with patch.object(examples, 'MAX_CELLS', 3):
            self.assertIn('error', examples.analyze([csv('a,b\n1,2')]))


class ExampleTransferTests(unittest.IsolatedAsyncioTestCase):
    async def test_example_tickets_are_single_use_and_not_archives(self):
        with patch.object(library, '_tickets', {}):
            ticket = (await library.dispatch('example_begin', {'format': 'csv'}))['ticket']
            params = {'ticket': ticket, 'offset': 0, 'data': base64.b64encode(b'id,price\n01,4').decode()}
            with self.assertRaises(ValueError):
                await library.dispatch('upload', params)
            await library.dispatch('example_upload', params)
            with self.assertRaises(ValueError):
                await library.dispatch('inspect', {'ticket': ticket})
            args = {'items': [{'ticket': ticket, 'sheet': 0, 'header': 0}]}
            result = await library.dispatch('analyze_examples', args)
            self.assertEqual(result['tables'][0]['rows'], 1)
            self.assertFalse(library._tickets)
            with self.assertRaises(ValueError):
                await library.dispatch('analyze_examples', args)
