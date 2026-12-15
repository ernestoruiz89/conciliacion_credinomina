import json
import unittest
from unittest.mock import Mock, patch

from credinomina_reconciliation import reconciliation_scope as scope
from credinomina_reconciliation.client_identity import ClientIdentityIndex, choose_client
from credinomina_reconciliation.conciliacion_credinomina.doctype.cn_accounting_import import cn_accounting_import as engine
from credinomina_reconciliation.conciliacion_credinomina.doctype.cn_remittance_allocation import cn_remittance_allocation as remittance


class Record(dict):
    __getattr__ = dict.get
    __setattr__ = dict.__setitem__

    def as_dict(self):
        return dict(self)


class ScopedReconciliationTests(unittest.TestCase):
    def test_index_preserves_exact_names_aliases_and_cross_company_conflicts(self):
        clients = [
            dict(name="1", employer="A", client_number="001", national_id="ID1", employee_number="10",
                 client_name="ANA PÉREZ", client_aliases=["ANA MARIA PEREZ"]),
            dict(name="2", employer="B", client_number="002", national_id="ID2", employee_number="10",
                 client_name="ANA PEREZ", client_aliases=[]),
            dict(name="3", employer="A", client_number="003", national_id="ID3", employee_number="30",
                 client_name="CARLOS LOPEZ", client_aliases=["ANA MARIA PEREZ"]),
        ]
        index = ClientIdentityIndex(clients)
        for employer in ("", "A", "B", "C"):
            for number in ("", "001", "002", "999"):
                for national_id in ("", "ID1", "ID2", "UNKNOWN"):
                    for employee in ("", "10", "30", "999"):
                        for name in ("", "Pérez Ana", "ANA MARIA PEREZ", "CARLOS LOPEZ", "OTHER"):
                            record = dict(client_number=number, national_id=national_id,
                                          employee_number=employee, client_name=name)
                            self.assertEqual(choose_client(record, index, employer),
                                             choose_client(record, clients, employer))

    def load(self, imports, rows, companies=("A",), collections=(), items=(), payroll_sources=()):
        queries, loaded = [], []

        def get_all(doctype, **kwargs):
            queries.append((doctype, kwargs))
            if doctype == "CN Accounting Import":
                return imports
            if doctype == "CN Reconciliation Period":
                return [Record(name="PA", employer="A", reconciliation_mode="Operativa",
                               payroll_month="2026-11-01", collection_import_sha256="HASH"),
                        Record(name="PB", employer="B")]
            if doctype == "CN Employer":
                return [Record(name="A", employer_name="A"), Record(name="B", employer_name="B")]
            if doctype == "CN Source Row":
                if "name" in kwargs["filters"]:
                    return payroll_sources
                candidates = [row for row in rows if row.parent in kwargs["filters"]["parent"][1]]
                start = kwargs["limit_start"]
                return candidates[start:start + kwargs["limit_page_length"]]
            if doctype == "CN Collection Row":
                return collections
            if doctype == "CN Complementary Item":
                return items
            return []

        def get_doc(doctype, name):
            loaded.append(name)
            return Record(name=name, check_permission=Mock())

        with (
            patch.object(scope.frappe, "get_all", side_effect=get_all),
            patch.object(scope.frappe, "get_doc", side_effect=get_doc),
            patch.object(scope.frappe, "parse_json", side_effect=json.loads),
            patch.object(scope, "attach_employer_aliases"),
            patch.object(scope, "_", side_effect=lambda value: value),
            patch.object(scope.frappe, "throw", side_effect=ValueError),
        ):
            result = scope.load_scoped_imports(companies)
        return result, loaded, queries

    def test_only_related_documents_are_loaded_and_read_pages_are_bounded(self):
        imports = [Record(name="IA", employer="A"), Record(name="IB", employer="B")]
        rows = [Record(parent="IB", employer_text="B") for _ in range(2001)]
        result, loaded, queries = self.load(imports, rows)
        self.assertEqual(loaded, ["IA"])
        result[0].check_permission.assert_called_once_with("write")
        pages = [kw for dt, kw in queries if dt == "CN Source Row"]
        self.assertEqual([kw["limit_start"] for kw in pages], [0, 1000, 2000])
        self.assertTrue(all(kw["limit_page_length"] == 1000 for kw in pages))
        self.assertTrue(all("source_description" not in kw["fields"] for kw in pages))

    def test_linked_payers_are_loaded_in_original_creation_order(self):
        imports = [Record(name="IB", employer="B"), Record(name="IA", employer="A")]
        self.assertEqual(self.load(imports, [], companies=("A", "B"))[1], ["IB", "IA"])

    def test_outside_import_linked_to_scope_is_not_silently_excluded(self):
        imports = [Record(name="IB", employer="B")]
        cases = [
            Record(parent="IB", historical_period="PA"),
            Record(parent="IB", portfolio_employer="A", employer_text="B"),
            Record(parent="IB", employer_text="A"),
            Record(parent="IB", collection_row_id="CR"),
            Record(parent="IB", application_allocation_detail='[{"collection_row_id":"CR"}]'),
            Record(parent="IB", allocation_detail='[{"partida":"X"}]'),
        ]
        for row in cases:
            with self.subTest(row=row), self.assertRaises(ValueError):
                self.load(imports, [row], collections=[Record(name="CR", parent="PA")],
                          items=[Record(name="X", period="PA")])

    def test_import_header_and_selected_rows_reject_wrong_company(self):
        with self.assertRaises(ValueError):
            self.load([Record(name="IB", employer="B", historical_period="PA")], [])
        with self.assertRaises(ValueError):
            self.load([Record(name="IA", employer="A")], [Record(parent="IA", portfolio_employer="B")])

    def test_imported_payroll_confirms_ownership_for_a_loan_that_changed_company(self):
        imports = [Record(name="IA", employer="A")]
        row = Record(name="SOURCE", parent="IA", event_type="Aplicacion", portfolio_employer="B",
                     collection_period="PA", collection_row_id="CR",
                     application_allocation_detail='[{"collection_row_id":"CR","period":"PA","amount_usd":29.63}]')
        evidence = Record(name="SOURCE", loan_number="0013816-1", client_name="Luis Ramírez", currency="USD",
                          event_date="2026-11-15", accounting_source_key="CORE", amount_usd=29.63,
                          source_description="PAGO APLICADO MEDIANTE COBRANZA # 1816-Detalle")
        collection = Record(name="CR", parent="PA", loan_number="13816-1", client_name="LUIS RAMIREZ",
                            application_reference="1816", expected_usd=29.63, source_row=34)
        _, loaded, _ = self.load(imports, [row], collections=[collection], payroll_sources=[evidence])
        self.assertEqual(loaded, ["IA"])
        self.assertEqual(self.load(imports, [row], companies=("B",), collections=[collection],
                                   payroll_sources=[evidence])[1], [])
        for change in ({"application_reference": "1817"}, {"loan_number": "999-1"}, {"expected_usd": 29.62},
                       {"client_name": "Otro cliente"}, {"source_row": 0}, {"parent": "PB"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.load(imports, [row], collections=[Record({**collection, **change})], payroll_sources=[evidence])
        foreign = Record({**row, "historical_period": "PB"})
        with self.assertRaises(ValueError):
            self.load(imports, [foreign], collections=[collection], payroll_sources=[evidence])

    def test_deposit_destinations_do_not_change_accounting_owner(self):
        _, loaded, _ = self.load([Record(name="IB", employer="B")], [
            Record(parent="IB", employer_text="B", event_type="Deposito", allocation_detail='[{"periodo":"PA"}]'),
        ])
        self.assertEqual(loaded, [])

    def test_portfolio_company_takes_priority_over_description(self):
        _, loaded, _ = self.load([Record(name="IB", employer="B")], [
            Record(parent="IB", employer_text="A", portfolio_employer="B"),
        ])
        self.assertEqual(loaded, [])

    def test_unchanged_documents_are_not_saved_and_transient_fields_are_ignored(self):
        doc = Record(name="IA", rows=[Record(amount_usd=20)], save=Mock())
        doc._reconciliation_original_state = scope.document_state(doc)
        doc.rows[0]._source_import = "IA"
        self.assertFalse(engine._save_reconciled_document(doc))
        doc.save.assert_not_called()
        doc.rows[0].amount_usd = 21
        self.assertTrue(engine._save_reconciled_document(doc))
        doc.save.assert_called_once_with(ignore_permissions=True)

    def test_replaying_another_deposit_does_not_resave_identical_application_evidence(self):
        portions = [dict(referencia='001', importe_usd=30.0, origen='Selección manual'),
                    dict(referencia='002', importe_usd=20.0, origen='Automática FIFO')]
        previous = json.dumps(portions, indent=2, ensure_ascii=False)
        doc = Record(name='IA', rows=[Record(historical_detail=previous)], save=Mock())
        doc._reconciliation_original_state = scope.document_state(doc)
        doc.rows[0].historical_detail = engine._historical_detail_json(list(reversed(portions)), previous)
        self.assertEqual(doc.rows[0].historical_detail, previous)
        self.assertFalse(engine._save_reconciled_document(doc))
        doc.save.assert_not_called()
        portions[1]['importe_usd'] = 20.01
        doc.rows[0].historical_detail = engine._historical_detail_json(portions, previous)
        self.assertTrue(engine._save_reconciled_document(doc))
        doc.save.assert_called_once_with(ignore_permissions=True)

    def test_changed_or_invalid_distribution_evidence_is_never_treated_as_identical(self):
        original = dict(referencia='001', importe_usd=30.0, origen='Selección manual',
                        fecha='2025-05-05', comprobante='V1')
        previous = json.dumps([original], ensure_ascii=False)
        for changed in ([original, original], [], [dict(original, importe_usd=30.01)],
                        [dict(original, referencia='1')], [dict(original, origen='Automática FIFO')],
                        [dict(original, fecha='2025-05-06')], [dict(original, comprobante='V2')]):
            with self.subTest(changed=changed):
                result = engine._historical_detail_json(changed, previous)
                self.assertNotEqual(result, previous)
                self.assertEqual(json.loads(result), changed)
        for invalid in (None, '', 'invalid', '{}', 'null'):
            self.assertEqual(engine._historical_detail_json([], invalid), '[]')

    def test_cancel_rebuilds_only_saved_distributions_including_paid_company(self):
        previous = Record(name="DEP", detail_periods=[Record(period="SELECTED")],
            targets=[Record(period="PLANNED")], allocation_detail=json.dumps([
                dict(periodo="P1", importe_usd=10), dict(periodo="P1", importe_usd=5),
                dict(aplicacion_id="APP", importe_usd=8), dict(partida="X", importe_usd=7)]))
        doc = Record(employer="A", allocation_detail="[]", get_doc_before_save=lambda: previous)
        def lookup(doctype, **kwargs):
            if doctype == "CN Source Row":
                return [Record(historical_period="P2")]
            if doctype == "CN Complementary Item":
                return [Record(period="P3")]
            self.assertEqual(doctype, "CN Reconciliation Period")
            self.assertEqual(kwargs["filters"]["name"], ["in", ["P1", "P2", "P3"]])
            return [Record(name="P1", employer="A"), Record(name="P2", employer="B"),
                    Record(name="P3", employer="B", status=status)]
        with patch.object(remittance.frappe, "has_permission", return_value=True), \
             patch("credinomina_reconciliation.deposit_reconciliation.lock_cash_pool"), \
             patch("credinomina_reconciliation.paying_employers.reconciliation_companies", return_value=["A", "B"]), \
             patch.object(remittance.frappe, "get_all", side_effect=lookup), \
             patch.object(remittance.frappe, "throw", side_effect=ValueError), \
             patch.object(engine, "_reconcile_sources") as run:
            status = "Cerrado"
            with self.assertRaises(ValueError):
                remittance.CNRemittanceAllocation._reconcile(doc)
            run.assert_not_called()
            status = "Pendiente"
            remittance.CNRemittanceAllocation._reconcile(doc)
            self.assertEqual([(call.args[0], call.kwargs["period_name"]) for call in run.call_args_list],
                             [("A", "P1"), ("B", "P2"), ("B", "P3")])
            self.assertTrue(all(call.kwargs["preserve_deposits"] for call in run.call_args_list))
            run.reset_mock()
            previous.allocation_detail = "[]"
            remittance.CNRemittanceAllocation._reconcile(doc)
            run.assert_not_called()

    def test_missing_deposit_company_cannot_fall_back_to_global(self):
        with patch.object(engine, "_reconcile_sources") as run, patch.object(remittance.frappe, "throw", side_effect=ValueError):
            with self.assertRaises(ValueError):
                remittance.CNRemittanceAllocation._reconcile(Record())
        run.assert_not_called()
