"""A control cut preserves an auditable view without settling the period."""

import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

import frappe

from credinomina_reconciliation.conciliacion_credinomina.doctype.cn_reconciliation_period import (
    cn_reconciliation_period as period_module,
)
from credinomina_reconciliation.period_closure import ClosureScope


class PeriodControlCutTests(unittest.TestCase):
    def setUp(self):
        lock = patch.object(period_module, 'lock_period_companies')
        lock.start()
        self.addCleanup(lock.stop)

    def _period(self):
        return frappe._dict(
            name="PER-1", employer="EMP-1", status="Pendiente",
            application_basis="Cobranza",
            reconciliation_mode="Operativa", collection_rows=[frappe._dict(
                deduction_status="Deduccion parcial", application_status="Depósito parcial",
                expected_usd=50, deducted_usd=30, applied_usd=30, remitted_usd=20,
            )],
            expected_usd=50, deducted_usd=30, applied_usd=30, remitted_usd=20,
            notes="", flags=frappe._dict(), check_permission=Mock(),
            recalculate_totals=Mock(), save=Mock(),
        )

    def test_cut_captures_receivables_and_keeps_period_open(self):
        period = self._period()
        db = SimpleNamespace(count=lambda *_: 1)
        with patch.object(period_module.frappe, "get_doc", return_value=period), \
             patch.object(period_module.frappe, "db", db), \
             patch.object(period_module.frappe, "session", SimpleNamespace(user="auditor")), \
             patch.object(period_module, "_reconcile_if_sources", return_value=None) as reconcile, \
             patch("credinomina_reconciliation.control_cuts.save_cut", return_value={"cut": "CUT"}) as archive, \
             patch.object(period_module, "_pending_remittance_details_for_period", return_value=["R-1"]), \
             patch.object(period_module, "now_datetime", return_value=datetime(2026, 9, 28, 15, 20)):
            result = period_module.record_control_cut(
                period.name, "Gestionar saldo no deducido con empresa"
            )

        reconcile.assert_called_once_with(period.employer, period_name=period.name)
        self.assertEqual(period.status, "Pendiente")
        self.assertEqual(result["status"], period.status)
        self.assertIn("Diferencia cobranza/aplicación (informativo) US$ 20.00", period.control_cut_summary)
        self.assertIn("Aplicado pendiente US$ 10.00", period.control_cut_summary)
        self.assertIn("excepciones abiertas 1", period.control_cut_summary)
        self.assertIn("detalles de depósito pendientes 1", period.control_cut_summary)
        self.assertIn("El período permanece abierto", period.notes)
        period.save.assert_called_once()
        archive.assert_called_once_with(period)
        self.assertEqual(result["cut"], "CUT")

    def test_cut_uses_same_fx_and_rounding_balance_as_aging(self):
        period = self._period()
        period.collection_rows[0].fx_variance_usd = 2
        period.collection_rows[0].rounding_adjustment_usd = -0.01
        summary = period_module._control_cut_summary(period, 0, 0)
        self.assertIn("Aplicado pendiente US$ 9.99", summary)

    def test_history_has_no_invented_employee_receivable(self):
        period = self._period()
        period.reconciliation_mode = "Historica"
        period.collection_rows = []
        summary = period_module._control_cut_summary(period, 0, 1)
        self.assertIn("aplicado US$ 30.00", summary)
        self.assertIn("depositado US$ 20.00", summary)
        self.assertNotIn("remitido US$", summary)
        self.assertNotIn("Cobranza no deducida", summary)

    def test_partial_deduction_is_identified_not_fully_reconciled(self):
        rows = [frappe._dict(deduction_status="Deduccion parcial")]
        self.assertEqual(
            period_module._deduction_stage_status(rows, 0, 0),
            "Pendiente",
        )
        rows[0].deduction_status = "Deduccion total"
        self.assertEqual(
            period_module._deduction_stage_status(rows, 0, 0),
            "Pendiente",
        )

    def test_detail_import_key_changes_after_manual_identity_correction(self):
        row = frappe._dict(
            name="ROW-1", row_key="stable-row", client="CLIENT-1",
            client_number="C-1", employee_number="E-1", client_name="Ana Perez",
            national_id="ID-1", loan_number="LOAN-1", installment_number="1",
            expected_usd=50, expected_nio=1800,
        )
        period = SimpleNamespace(
            deduction_evidence_date="2026-09-30",
            collection_import_sha256="collection-sha", collection_rows=[row],
        )
        before = period_module._employer_response_import_key(period, b"detail")
        row.client_name = "Ana P. Perez"
        self.assertNotEqual(
            before, period_module._employer_response_import_key(period, b"detail")
        )

    def test_detail_import_key_changes_when_linked_client_alias_changes(self):
        row = frappe._dict(
            name="ROW-1", row_key="stable-row", client="CLIENT-1",
            client_number="C-1", employee_number="E-1", client_name="Ana Perez",
            national_id="ID-1", loan_number="LOAN-1", installment_number="1",
            expected_usd=50, expected_nio=1800,
        )
        period = SimpleNamespace(
            employer="EMP-1", deduction_evidence_date="2026-09-30",
            collection_import_sha256="collection-sha", collection_rows=[row],
        )
        client = {
            "name": "CLIENT-1", "employer": "EMP-1", "client_name": "Ana Perez",
            "client_number": "C-1", "employee_number": "E-1",
            "national_id": "ID-1", "client_aliases": [],
        }
        before = period_module._employer_response_import_key(period, b"detail", [client])
        client["client_aliases"].append("Pérez Ana")
        self.assertNotEqual(
            before, period_module._employer_response_import_key(period, b"detail", [client])
        )

    def test_definitive_close_preserves_informational_difference(self):
        period = self._period()
        period.status = "Parcial"
        period.collection_rows[0].update(expected_usd=38.90, deducted_usd=38.90,
                                         applied_usd=38.89, remitted_usd=38.89,
                                         quality_difference_usd=-0.01)
        period.collection_rows[0].application_status = "Aplicado y remitido"
        period.provisional_adjustments = [frappe._dict(amount_usd=0.01, state="Pendiente de revisión")]
        with patch.object(period_module.frappe, "get_doc", return_value=period), \
             patch.object(period_module.frappe, "db", SimpleNamespace(count=lambda *_: 0)), \
             patch.object(period_module.frappe, "get_all", return_value=[]), \
             patch.object(period_module.frappe, "session", SimpleNamespace(user="auditor")), \
             patch.object(period_module, "_reconcile_if_sources", return_value=None), \
             patch.object(period_module, "_pending_remittance_details_for_period", return_value=[]), \
             patch.object(period_module, "_has_operative_application", return_value=True), \
             patch.object(period_module, "_pending_registered_targets", return_value=False):
            result = period_module.close_period(period.name)
        self.assertEqual(result["status"], "Cerrado")
        self.assertEqual(period.status_before_close, "Parcial")
        self.assertEqual(period.collection_rows[0].quality_difference_usd, -0.01)
        self.assertEqual(period.provisional_adjustments[0].state, "Pendiente de revisión")
        period.save.assert_called_once()

    def test_definitive_close_rejects_unsettled_row(self):
        period = self._period()
        with patch.object(period_module.frappe, "get_doc", return_value=period), \
             patch.object(period_module.frappe, "db", SimpleNamespace(count=lambda *_: 0)), \
             patch.object(period_module.frappe, "get_all", return_value=[]), \
             patch.object(period_module.frappe, "throw", side_effect=ValueError) as reject, \
             patch.object(period_module, "_reconcile_if_sources", return_value=None), \
             patch.object(period_module, "_pending_remittance_details_for_period", return_value=[]), \
             patch.object(period_module, "_has_operative_application", return_value=True), \
             patch.object(period_module, "_pending_registered_targets", return_value=False):
            with self.assertRaises(ValueError):
                period_module.close_period(period.name)
        self.assertIn("aplicaciones cubiertas", reject.call_args.args[0].lower())
        period.save.assert_not_called()

    def test_empty_operative_period_cannot_close(self):
        period = SimpleNamespace(
            name="PER-EMPTY", employer="EMP-1", status="Borrador", reconciliation_mode="Operativa",
            collection_rows=[], check_permission=Mock(), recalculate_totals=Mock(),
        )
        with patch.object(period_module.frappe, "get_doc", return_value=period), \
             patch.object(period_module.frappe, "throw", side_effect=ValueError) as reject, \
             patch.object(period_module, "_reconcile_if_sources", return_value=None), \
             patch.object(period_module, "_pending_remittance_details_for_period", return_value=[]), \
             patch.object(period_module.frappe, "db", SimpleNamespace(count=lambda *_: 0)), \
             patch.object(period_module, "_has_operative_application", return_value=False):
            with self.assertRaises(ValueError):
                period_module.close_period(period.name)
        self.assertIn("sin aplicaciones efectivas", reject.call_args.args[0])

    def test_historical_status_alone_cannot_close_without_applications(self):
        period = SimpleNamespace(
            name="HIST-EMPTY", employer="EMP-1", status="Conciliado",
            reconciliation_mode="Historica", check_permission=Mock(),
        )
        with patch.object(period_module.frappe, "get_doc", return_value=period), \
             patch.object(period_module.frappe, "db", SimpleNamespace(count=lambda *_: 0)), \
             patch.object(period_module.frappe, "get_all", return_value=[]), \
             patch.object(period_module, "_reconcile_if_sources", return_value=None), \
             patch.object(period_module, "_pending_remittance_details_for_period", return_value=[]), \
             patch.object(period_module.frappe, "throw", side_effect=ValueError) as reject:
            with self.assertRaises(ValueError):
                period_module.close_period(period.name)
        self.assertIn("sin aplicaciones efectivas", reject.call_args.args[0])

    def test_grouped_application_can_close_second_quincena(self):
        period = SimpleNamespace(
            name="Q2", employer="EMP-1", collection_rows=[SimpleNamespace(name="COL-Q2")],
        )
        db = SimpleNamespace(exists=lambda *_: None)
        sources = [frappe._dict(application_allocation_detail=(
            '[{"period":"Q1","collection_row_id":"COL-Q1","amount_usd":20},'
            '{"period":"Q2","collection_row_id":"COL-Q2","amount_usd":20}]'
        ))]
        def get_all(doctype, *, filters, **kwargs):
            if doctype == "CN Accounting Import":
                self.assertEqual(filters["employer"], ["in", ["EMP-1"]])
                return ["IMPORT-1"]
            self.assertEqual(doctype, "CN Source Row")
            self.assertEqual(filters["parent"], ["in", ["IMPORT-1"]])
            return sources

        with patch.object(period_module.frappe, "db", db), \
             patch.object(period_module.frappe, "get_all", side_effect=get_all):
            self.assertTrue(period_module._has_operative_application(period, ClosureScope(period, ["EMP-1"])))

    def test_problematic_detail_follows_targets_and_allocation_not_just_detail_period(self):
        period = SimpleNamespace(name="PER-1", employer="EMP-1")
        remittances = [
            frappe._dict(name="R-DIRECT", detail_periods=[{"period": "PER-1"}], allocation_detail="[]"),
            frappe._dict(name="R-TARGET", detail_periods=[], allocation_detail="[]"),
            frappe._dict(name="R-AUTO", detail_periods=[{"period": "PER-2"}], allocation_detail='[{"periodo":"PER-1"}]'),
            frappe._dict(name="R-HISTORY", detail_periods=[], allocation_detail="[]"),
            frappe._dict(name="R-COMP", detail_periods=[], allocation_detail='[{"partida":"COMP-1"}]'),
            frappe._dict(name="R-OTHER", detail_periods=[{"period": "PER-2"}], allocation_detail='[{"periodo":"PER-2"}]'),
        ]
        targets = [
            frappe._dict(parent="R-TARGET", period="PER-1", historical_application="", complementary_item=""),
            frappe._dict(parent="R-HISTORY", period="", historical_application="H-1", complementary_item=""),
            frappe._dict(parent="R-OTHER", period="PER-2", historical_application="", complementary_item=""),
        ]

        def get_all(doctype, *, filters, **kwargs):
            if doctype == "CN Remittance Period":
                self.assertEqual(filters["period"], ["in", ["PER-1"]])
                return ["R-DIRECT"]
            if doctype == "CN Remittance Allocation":
                self.assertEqual(filters["employer"], ["in", ["EMP-1", "PAYER"]])
                for deposit in remittances:
                    deposit.detail_status = "Revisar filas"
                return remittances
            if doctype == "CN Remittance Target":
                if "period" in filters:
                    return [row.parent for row in targets if row.period == filters["period"]]
                field = "historical_application" if "historical_application" in filters else "complementary_item"
                return [row.parent for row in targets if row.get(field) in filters[field][1]]
            if doctype == "CN Source Row":
                self.assertEqual(filters["historical_period"], "PER-1")
                return ["H-1"]
            if doctype == "CN Complementary Item":
                self.assertEqual(filters["period"], "PER-1")
                return ["COMP-1"]
            raise AssertionError(doctype)

        with patch.object(period_module.frappe, "get_all", side_effect=get_all):
            self.assertEqual(
                period_module._pending_remittance_details_for_period(period, ClosureScope(period, ["EMP-1", "PAYER"])),
                ["R-AUTO", "R-COMP", "R-DIRECT", "R-HISTORY", "R-TARGET"],
            )

    def test_import_reconciliation_is_triggered_when_sources_exist(self):
        path = (
            "credinomina_reconciliation.conciliacion_credinomina.doctype"
            ".cn_accounting_import.cn_accounting_import._reconcile_sources"
        )
        with patch.object(period_module.frappe, "db", SimpleNamespace(exists=lambda *_: True)), \
             patch("credinomina_reconciliation.paying_employers.reconciliation_companies", return_value=["EMP"]), \
             patch(path, return_value={"matched": 1}) as reconcile:
            self.assertEqual(period_module._reconcile_if_sources("EMP"), {"matched": 1})
        reconcile.assert_called_once_with("EMP", progress=None, preserve_deposits=True)

    def test_reconciliation_runs_when_remittance_precedes_collection(self):
        path = (
            "credinomina_reconciliation.conciliacion_credinomina.doctype"
            ".cn_accounting_import.cn_accounting_import._reconcile_sources"
        )
        db = SimpleNamespace(exists=lambda doctype, *_: doctype == "CN Remittance Allocation")
        with patch.object(period_module.frappe, "db", db), \
             patch("credinomina_reconciliation.paying_employers.reconciliation_companies", return_value=["EMP"]), \
             patch(path, return_value={"cash": 1}) as reconcile:
            self.assertEqual(period_module._reconcile_if_sources("EMP"), {"cash": 1})
        reconcile.assert_called_once_with("EMP", progress=None, preserve_deposits=True)

    def test_comment_change_reconciles_only_the_edited_period(self):
        previous = SimpleNamespace(employer="EMP", collection_rows=[frappe._dict(
            name="ROW-1", first_exception_comment="Antes", application_comment="",
        )])
        current = SimpleNamespace(
            name="EMP-12-2026-01", employer="EMP", flags=frappe._dict(),
            collection_rows=[frappe._dict(previous.collection_rows[0])],
            get_doc_before_save=lambda: previous,
        )
        for field in ("first_exception_comment", "application_comment"):
            with self.subTest(field=field), patch.object(period_module, "_reconcile_if_sources") as reconcile:
                current.collection_rows[0] = frappe._dict(previous.collection_rows[0])
                current.collection_rows[0][field] = "Aclarado con empresa"
                period_module.CNReconciliationPeriod.on_update(current)
                reconcile.assert_called_once_with("EMP", period_name=current.name)

    def test_loaded_operational_period_cannot_change_company_or_month(self):
        previous = SimpleNamespace(
            employer="Original", payroll_month="2026-09-01",
            collection_rows=[frappe._dict(name="ROW-1")],
            status="Pendiente", collection_cycle="Mensual",
            reconciliation_mode="Operativa",
        )
        period = SimpleNamespace(
            name="PER-1", employer="Other", payroll_month="2026-09-01",
            reconciliation_mode="Operativa", collection_cycle="Mensual",
            get_doc_before_save=lambda: previous, is_new=lambda: False,
        )
        with patch.object(period_module.frappe, "throw", side_effect=ValueError) as reject:
            with self.assertRaises(ValueError):
                period_module.CNReconciliationPeriod._validate_mode(period)
        self.assertIn("No cambie empresa ni mes", reject.call_args.args[0])

        period.employer = "Original"
        period.payroll_month = "2026-10-01"
        with patch.object(period_module.frappe, "throw", side_effect=ValueError):
            with self.assertRaises(ValueError):
                period_module.CNReconciliationPeriod._validate_mode(period)


if __name__ == "__main__":
    unittest.main()
