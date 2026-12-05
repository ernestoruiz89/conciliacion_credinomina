import unittest
from unittest.mock import patch

from credinomina_reconciliation import unallocated_deposit_position as deposits
from credinomina_reconciliation.unallocated_deposit_position import build
from credinomina_reconciliation.client_position import build_position, summary


class UnallocatedDepositTests(unittest.TestCase):
    def test_current_drafts_use_the_recorded_amount_and_no_detail(self):
        draft = dict(name='DRAFT', employer='E', docstatus=0, accounting_source_key='key', amount_usd=50,
                     allocated_usd=15, justified_surplus_usd=5)
        confirmed = dict(draft, name='CONFIRMED', docstatus=1, allocated_usd=0, justified_surplus_usd=0)
        def records(_doctype, *, filters, **kwargs):
            rows = [draft, confirmed, dict(draft, name='MANUAL', accounting_source_key=''),
                    dict(draft, name='CONSOLIDATED', consolidated_deposit='CONFIRMED')]
            return rows if filters['docstatus'] == ['in', [0, 1]] else [confirmed]
        with patch.object(deposits.frappe, 'has_permission', return_value=True), \
                patch.object(deposits, 'records', side_effect=records), \
                patch.object(deposits, 'child_records', return_value=[]) as children, \
                patch.object(deposits, 'load_manual_targets', return_value=[]):
            off = deposits.load()
            on = deposits.load(include_drafts=True)
        assert [row['source_document'] for row in off] == ['CONFIRMED']
        assert {row['source_document']: row['deposit_pending_usd'] for row in on} == {'CONFIRMED': 50, 'DRAFT': 50}
        assert children.call_args.args[1] == ['CONFIRMED']

    def test_customer_and_company_portions_do_not_double_count_covered_or_documented_cash(self):
        deposit = dict(name='D', employer='E', deposit_date='2025-04-10', amount_usd=100,
                       allocated_usd=30, justified_surplus_usd=10, unclassified_usd=60,
                       allocation_detail=[dict(tipo='Aplicacion historica', aplicacion_id='OTHER', fila_detalle='OTHER', importe_usd=30)])
        details = [dict(name='R', parent='D', client_name='Ana', client_number='1', amount_usd=35, pending_usd=35),
                   dict(name='OTHER', parent='D', amount_usd=40, client_credit_usd=10, pending_usd=0),
                   dict(name='X', parent='D', row_kind='Diferencia documentada', pending_usd=200)]
        rows = build([deposit], details)
        self.assertEqual([(r['client_name'], r['deposit_pending_usd']) for r in rows],
                         [('Ana', 35), ('Sin cliente individual', 25)])
        all_rows = build_position([], [], [], {}, [], {}, unallocated_deposits=rows)
        self.assertEqual(summary(all_rows)[0]['value'], 60)
        filtered = build_position([], [], [], {}, [], {'client_number': '1'}, unallocated_deposits=rows)
        self.assertEqual(sum(r['deposit_pending_usd'] for r in filtered), 35)

    def test_inconsistent_details_do_not_invent_client_attribution(self):
        deposit = dict(name='D', employer='E', amount_usd=100, allocated_usd=80,
                       justified_surplus_usd=0, unclassified_usd=20)
        details = [dict(name='R', parent='D', client_number='1', amount_usd=50, pending_usd=50)]
        rows = build([deposit], details)
        self.assertEqual(len(rows), 2)
        self.assertIsNone(rows[0]['deposit_pending_usd'])
        self.assertEqual(rows[0]['deposit_detail_pending_usd'], 50)
        self.assertEqual(rows[1]['deposit_pending_usd'], 20)
        self.assertEqual(rows[1]['client_name'], 'Sin cliente individual')
        self.assertIn('Revise', rows[0]['observation'])
        self.assertEqual(build([dict(deposit, cash_identity_status='Origen vinculado')], details), [])

    def test_customer_pending_is_visible_when_detail_exceeds_cash_pool(self):
        deposit = dict(name='D', employer='E', amount_usd=5503.64, allocated_usd=4040.04,
                       justified_surplus_usd=0, unclassified_usd=1463.60,
                       allocation_detail=[dict(tipo='Aplicacion historica', aplicacion_id='APP', fila_detalle='A', importe_usd=49.52),
                                          dict(tipo='Aplicacion historica', aplicacion_id='OTHER', importe_usd=3990.52)])
        details = [dict(name='A', parent='D', client_number='2839', amount_usd=662.23, pending_usd=612.71),
                   dict(name='B', parent='D', client_number='other', amount_usd=856.27, pending_usd=856.27)]
        rows = build([deposit], details)
        result = build_position([], [], [], {}, [], {'client_number': '2839', 'only_open': 1}, unallocated_deposits=rows)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['deposit_detail_pending_usd'], 612.71)
        self.assertIsNone(result[0]['deposit_pending_usd'])
        self.assertEqual(result[0]['operational_status'], 'Revisar distribución')

    def test_rejected_planned_target_does_not_hide_actual_client_cash(self):
        deposit = dict(name='D', employer='E', amount_usd=100, allocated_usd=0,
                       justified_surplus_usd=0, unclassified_usd=100, allocation_detail='[]')
        details = [dict(name='R', parent='D', client_number='1', amount_usd=100,
                        linked_usd=100, pending_usd=0, match_status='Revisar')]
        rows = build([deposit], details)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['deposit_pending_usd'], 100)
        self.assertEqual(rows[0]['client_number'], '1')

    def test_unattributed_legacy_cash_keeps_client_amount_uncertain(self):
        deposit = dict(name='D', employer='E', amount_usd=100, allocated_usd=50,
                       justified_surplus_usd=0, unclassified_usd=50,
                       allocation_detail=[dict(tipo='Aplicacion historica', aplicacion_id='APP', importe_usd=50)])
        rows = build([deposit], [dict(name='R', parent='D', client_number='1', amount_usd=100, pending_usd=0)])
        self.assertIsNone(rows[0]['deposit_pending_usd'])
        self.assertEqual(rows[0]['deposit_detail_pending_usd'], 100)
        self.assertEqual(rows[1]['deposit_pending_usd'], 50)
        for invalid in ('NaN', None):
            with self.subTest(invalid=invalid):
                corrupt = dict(deposit, allocated_usd=0, unclassified_usd=100,
                    allocation_detail=[dict(tipo='Aplicacion historica', fila_detalle='R', importe_usd=invalid)])
                result = build([corrupt], [dict(name='R', parent='D', client_number='1', amount_usd=100)])
                self.assertIsNone(result[0]['deposit_pending_usd'])
