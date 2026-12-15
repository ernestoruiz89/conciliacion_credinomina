import unittest
from unittest.mock import Mock, patch

import frappe

from credinomina_reconciliation import accounting_period_scope as scope
from credinomina_reconciliation.conciliacion_credinomina.doctype.cn_accounting_import import cn_accounting_import as api


class AccountingPeriodScopeTests(unittest.TestCase):
    def test_scoped_run_does_not_make_a_recurring_loan_unique(self):
        row = frappe._dict(parent="P", name="R", loan_number="12-1", client="7")
        period = frappe._dict(name="P", employer="E", collection_rows=[
            frappe._dict(row, as_dict=lambda: dict(row))])
        item = frappe._dict(name="X", employer="E", loan_number="12-1", client_number="7", reference="F")
        for other_client, expected in (("7", False), ("8", True)):
            with self.subTest(other_client=other_client), patch.object(frappe, "get_all", side_effect=[
                ["P", "OLD"], [row, frappe._dict(row, parent="OLD", client=other_client)]
            ]):
                mapping = api._allocate_complementary_items([item], [period], scoped=True)
                self.assertEqual(bool(mapping), expected)

    def test_confirm_complement_uses_explicit_or_unique_period_only(self):
        from credinomina_reconciliation.conciliacion_credinomina.doctype.cn_complementary_item.cn_complementary_item import CNComplementaryItem
        item = frappe._dict(employer="E", period="P", loan_number="0012-1", client_number="7")
        row = frappe._dict(parent="P", loan_number="12-1", client="7")
        with patch.object(api, "_reconcile_sources") as reconcile, patch.object(frappe, "get_all") as query:
            CNComplementaryItem._reconcile(item)
            query.assert_not_called()
            reconcile.assert_called_once_with("E", period_name="P", preserve_deposits=True)
            reconcile.reset_mock()
            item.period = ""
            query.side_effect = [["P", "OLD"], [row, frappe._dict(row, parent="OLD", client="8")]]
            CNComplementaryItem._reconcile(item)
            reconcile.assert_called_once_with("E", period_name="P", preserve_deposits=True)
            reconcile.reset_mock()
            for rows in ([], [row, frappe._dict(row, parent="OLD")], [row, row]):
                query.side_effect = [["P", "OLD"], rows]
                CNComplementaryItem._reconcile(item)
            item.generic_distribution = 1
            CNComplementaryItem._reconcile(item)
            reconcile.assert_not_called()

    def test_action_requires_default_period_and_preserves_cash(self):
        for period in (None, "P"):
            document = frappe._dict(employer="E", historical_period=period, check_permission=Mock())
            with patch.object(api.frappe, "get_doc", return_value=document), \
                 patch.object(api.frappe, "throw", side_effect=frappe.ValidationError), \
                 patch.object(api, "_reconcile_sources", return_value={}) as reconcile:
                if period:
                    api.reconcile_company_sources("I")
                    reconcile.assert_called_once_with("E", preserve_deposits=True, period_name="P")
                else:
                    with self.assertRaises(frappe.ValidationError):
                        api.reconcile_company_sources("I")
                    reconcile.assert_not_called()

    def test_default_does_not_override_rows_assigned_elsewhere(self):
        rows = [frappe._dict(name="A", event_type="Aplicacion"),
                frappe._dict(name="B", event_type="Aplicacion", historical_period="OTHER"),
                frappe._dict(name="C", event_type="Deposito")]
        document = frappe._dict(historical_period="P", rows=rows)
        with patch.object(api, "_source_linked_periods", side_effect=lambda row: [row.historical_period] if row.historical_period else []):
            self.assertEqual(scope.selected_rows(document, "P"), [rows[0]])

    def test_unassigned_import_row_linked_to_selected_period_is_included(self):
        row = frappe._dict(name="A", event_type="Aplicacion")
        with patch.object(api, "_source_linked_periods", return_value=["P"]):
            self.assertEqual(scope.selected_rows(frappe._dict(rows=[row]), "P"), [row])

    def test_split_application_cannot_silently_drop_other_period(self):
        row = frappe._dict(name="A", event_type="Aplicacion")
        with patch.object(api, "_source_linked_periods", return_value=["P", "OTHER"]), \
             patch.object(scope.frappe, "throw", side_effect=frappe.ValidationError):
            with self.assertRaises(frappe.ValidationError):
                scope.selected_rows(frappe._dict(rows=[row]), "P")

    def test_related_cash_keeps_recognition_evidence_even_without_allocations(self):
        period = frappe._dict(name="P", deduction_recognition_deposit="DEP")
        deposit = frappe._dict(name="DEP", docstatus=1)
        with patch("credinomina_reconciliation.complementary_cancellation._related_cash", return_value=[]), \
             patch.object(scope.frappe, "get_doc", return_value=deposit):
            self.assertEqual(scope.related_cash([period], [], []), [deposit])

    def test_cross_period_cash_evidence_is_read_only_context(self):
        period = frappe._dict(name="P")
        other = frappe._dict(name="OTHER")
        deposit = frappe._dict(allocation_detail='[{"tipo":"Cobranza","periodo":"P"},{"tipo":"Cobranza","periodo":"OTHER"}]')
        with patch.object(scope.frappe, "get_doc", return_value=other) as get_doc:
            self.assertEqual(scope.cash_evidence_periods([period], [deposit]), [period, other])
        get_doc.assert_called_once_with("CN Reconciliation Period", "OTHER")
