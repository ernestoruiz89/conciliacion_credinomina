import unittest
from unittest.mock import Mock, patch

import frappe
from credinomina_reconciliation import report_records as paging


class ReportRecordsTests(unittest.TestCase):
    def test_parent_reads_all_pages_and_uses_permission_aware_query(self):
        population = [frappe._dict(name=str(i)) for i in range(1101)]
        def query(doctype, **kwargs):
            start = kwargs['limit_start']
            self.assertEqual(kwargs['limit_page_length'], 500)
            self.assertEqual(kwargs['filters'], {'employer': 'E'})
            self.assertEqual(kwargs['order_by'], 'payroll_month desc, name asc')
            return population[start:start + 500]
        with patch.object(frappe, 'get_list', side_effect=query) as parents, patch.object(frappe, 'get_all') as unrestricted:
            result = list(paging.records('CN Reconciliation Period', fields=['name'],
                filters={'employer': 'E'}, order_by='payroll_month desc'))
        self.assertEqual(result, population)
        self.assertEqual(parents.call_count, 3)
        unrestricted.assert_not_called()

    def test_child_batches_never_read_outside_readable_parent_scope(self):
        calls = []
        names = ['P' + str(i) for i in range(1001)]
        def query(doctype, **kwargs):
            calls.append(kwargs)
            return []
        with patch.object(frappe, 'get_all', side_effect=query):
            result = list(paging.child_records('CN Collection Row', names, 'CN Reconciliation Period',
                'collection_rows', fields=['name'], filters={'parent': 'forged', 'client_number': '42'}))
        self.assertEqual(result, [])
        self.assertEqual(len(calls), 3)
        queried = []
        for call in calls:
            scope = call['filters']
            self.assertEqual(scope['parenttype'], 'CN Reconciliation Period')
            self.assertEqual(scope['parentfield'], 'collection_rows')
            self.assertEqual(scope['client_number'], '42')
            queried.extend(scope['parent'][1])
        self.assertEqual(set(queried), set(names))
        self.assertEqual(len(queried), len(names))

    def test_empty_parents_no_query_and_exact_page_boundary_not_truncated(self):
        with patch.object(frappe, 'get_all') as query:
            self.assertEqual(list(paging.child_records('Child', [], 'Parent', 'rows', fields=['name'])), [])
            query.assert_not_called()
        with patch.object(frappe, 'get_list', side_effect=[[{'name': str(i)} for i in range(500)], []]) as query:
            self.assertEqual(len(list(paging.records('Parent', fields=['name']))), 500)
            self.assertEqual(query.call_count, 2)

    def test_child_page_size_is_independent_of_parent_batch_size(self):
        def query(doctype, *, filters, limit_start, limit_page_length, **kwargs):
            parent, = filters['parent'][1]
            self.assertEqual(limit_page_length, 2)
            return [(parent, idx) for idx in range(3)][limit_start:limit_start + limit_page_length]

        with patch.object(frappe, 'get_all', side_effect=query) as pages:
            rows = list(paging.child_records('Child', ['B', 'A'], 'Parent', 'rows', fields=['name'],
                                             parent_batch_size=1, page_size=2))
        self.assertEqual(rows, [(parent, idx) for parent in ('A', 'B') for idx in range(3)])
        self.assertEqual([call.kwargs['limit_start'] for call in pages.call_args_list], [0, 2, 0, 2])

    def test_scoped_journal_omits_other_deposits_and_checks_target_permissions(self):
        from credinomina_reconciliation.reclassification_distribution import COMPANY_CREDIT
        entries = [dict(operation_id=dep, kind=COMPANY_CREDIT, target='ROW', parent_document=dep,
                        employer='E', credit_origin_date='2025-04-01', effective_date='2025-05-01', amount_usd=.01)
                   for dep in ('D1', 'SECRET')]
        parent = frappe._dict(name='CORE', category='Compensación entre partidas')
        with patch.object(frappe, 'get_list', return_value=[parent]), \
                patch.object(frappe, 'get_all', return_value=[frappe._dict(name='CORE', reclassification_allocations=entries)]), \
                patch.object(frappe, 'has_permission', side_effect=lambda doctype, ptype, doc: doc == 'D1'):
            rows = list(paging.records('CN Complementary Item', fields=['name', 'category', 'reclassification_allocations'],
                                       journal_deposits={'D1'}))
        self.assertEqual([entry['parent_document'] for entry in rows[0].reclassification_allocations], ['D1'])
        with patch.object(frappe, 'get_list', return_value=[parent]), \
                patch.object(frappe, 'get_all', return_value=[frappe._dict(name='CORE', reclassification_allocations=entries)]), \
                patch.object(frappe, 'has_permission', return_value=False):
            with self.assertRaises(frappe.PermissionError) as error:
                list(paging.records('CN Complementary Item', fields=['name', 'category', 'reclassification_allocations'],
                                    journal_deposits={'D1'}))
        self.assertNotIn('SECRET', str(error.exception))

    def test_summary_includes_period_after_old_ten_thousand_limit(self):
        from credinomina_reconciliation.conciliacion_credinomina.report.resumen_de_conciliacion import resumen_de_conciliacion as report
        def query(doctype, **kwargs):
            if doctype != 'CN Reconciliation Period':
                return []
            start = kwargs['limit_start']
            return [frappe._dict(name='P' + str(i), employer='E', reconciliation_mode='Historica',
                    applied_usd=1, payroll_month='2025-01-01')
                    for i in range(start, min(start + kwargs['limit_page_length'], 10001))]
        with patch.object(frappe, 'get_list', side_effect=query):
            columns, rows = report.execute()[:2]
        self.assertEqual(len(rows), 10001)
        # No source details were supplied: do not invent customer-level amounts.
        self.assertTrue(all(row['application_usd'] is None for row in rows))
        self.assertEqual(rows[-1]['name'], 'P10000')

    def test_operational_aging_includes_row_after_old_hundred_thousand_limit(self):
        from credinomina_reconciliation.conciliacion_credinomina.report.antiguedad_de_saldos import antiguedad_de_saldos as report
        period = frappe._dict(name='P', employer='E', payroll_month='2025-01-01', cutoff_date='2025-01-31')
        def query(doctype, **kwargs):
            start = kwargs['limit_start']
            self.assertEqual(kwargs['filters']['parent'], ['in', ['P']])
            return [frappe._dict(name='R' + str(i), parent='P', client_name='C', loan_number='L',
                        expected_usd=1, deducted_usd=0, deduction_status='No deducido')
                    for i in range(start, min(start + kwargs['limit_page_length'], 100001))]
        with patch.object(frappe, 'get_list', return_value=[period]), patch.object(frappe, 'get_all', side_effect=query):
            columns, rows, message, chart, totals = report.execute({
                'balance_type': 'Diferencia cobranza vs aplicación (informativo)', 'as_of_date': '2026-10-03'})
        self.assertEqual(len(rows), 100001)
        self.assertEqual(totals[0]['value'], 100001)


if __name__ == '__main__':
    unittest.main()
