import json
import unittest
from pathlib import Path
from unittest.mock import patch

import frappe

from credinomina_reconciliation.company_transactions import application_state, deposit_state, monthly_counts, application_month_amounts, deposit_month_amounts
from credinomina_reconciliation.conciliacion_credinomina.report.transacciones_por_empresa import transacciones_por_empresa as report


class CompanyTransactionsTests(unittest.TestCase):
    def setUp(self):
        history = patch.object(report.reconciliation_trace, "histories", return_value={})
        history.start()
        self.addCleanup(history.stop)

    def test_month_counts_keep_duplicates_year_boundaries_and_all_months(self):
        records = [dict(employer="A", date="2025-01-01", state="Conciliado")] * 5
        records += [dict(employer="A", date="2025-02-01", state=state) for state in ("Conciliado", "Pendiente")]
        records += [dict(employer="A", date="2025-03-31", state="Parcial"),
                    dict(employer="A", date="2025-12-31", state="Pendiente"),
                    dict(employer="A", date="2026-01-01", state="Conciliado"),
                    dict(employer="B", date="2025-04-30", state="Pendiente"),
                    dict(employer=None, date="2025-01-15", state="Pendiente")]
        rows = {row["employer"]: row for row in monthly_counts(records, 2025)}
        self.assertEqual(rows["A"]["total"], 9)
        self.assertEqual((rows["A"]["m01"], rows["A"]["m01_state"]), (5, "Conciliado"))
        self.assertEqual((rows["A"]["m02"], rows["A"]["m02_state"]), (2, "Parcial"))
        self.assertEqual(rows["A"]["m03_state"], "Parcial")
        self.assertEqual(rows["A"]["m12_state"], "Pendiente")
        self.assertEqual((rows["A"]["m04"], rows["A"]["m04_state"]), (0, ""))
        self.assertEqual(rows[""]["m01"], 1)
        self.assertEqual(len([key for key in rows["A"] if len(key) == 3 and key.startswith("m")]), 12)

    def test_applications_use_cash_evidence_not_collection_match_or_saved_label(self):
        parent = {"status": "Importado", "historical_period": "P"}
        row = {"event_type": "Aplicacion", "currency": "USD", "amount": 100,
               "effective": 1, "match_status": "Conciliado"}
        self.assertEqual(application_state(row, parent), "Pendiente")
        for status in ("Depósito conciliado", "Aplicación compensada", "Conciliada: depósito + ajuste"):
            self.assertEqual(application_state(row | {"deposit_match_status": status}, parent), "Pendiente")
            settled = row | {"deposit_match_status": status, "historical_remitted_usd": 100}
            self.assertEqual(application_state(settled, parent), "Conciliado")
            self.assertEqual(application_state(settled, {"status": "Borrador"}), "Pendiente")
            self.assertEqual(application_state(settled | {"effective": 0}, parent), "Pendiente")
            self.assertEqual(application_state(settled | {"match_status": "Ignorado"}, parent), "Pendiente")
        self.assertEqual(application_state(row | {"deposit_match_status": "Depósito parcial"}, parent), "Pendiente")
        for data in ({"application_adjustment_usd": 10}, {"historical_remitted_usd": 10}):
            self.assertEqual(application_state(row | data, parent), "Parcial")
        self.assertEqual(application_state(row | {"application_adjustment_usd": -10}, parent), "Pendiente")

    def test_amount_percentage_is_weighted_not_based_on_count(self):
        imports = {"I": {"status": "Importado", "employer": "A", "historical_period": "P"}}
        rows = [dict(name=str(index), parent="I", event_date="2025-04-30", event_type="Aplicacion", currency="USD", amount=1,
                     effective=1, match_status="Conciliado", historical_remitted_usd=1,
                     deposit_match_status="Depósito conciliado") for index in range(9)]
        rows.append(dict(rows[0], name="BIG", amount=991, historical_remitted_usd=0, deposit_match_status="Pendiente"))
        amounts = application_month_amounts(rows, imports, {})
        self.assertEqual(amounts[("A", "2025-04")], {"total_usd": 1000, "covered_usd": 9})
        records = [dict(employer="A", date=row["event_date"], state=application_state(row, imports["I"])) for row in rows]
        result = monthly_counts(records, 2025, amounts)[0]
        self.assertEqual(result["m04"], 10)
        self.assertEqual(result["m04_percentage"], 0.9)
        self.assertFalse(result["m04_half_covered"])

    def test_amount_view_totals_full_transaction_usd_by_state_and_filter(self):
        rows = [
            frappe._dict(name="C", employer="A", deposit_date="2025-04-01", docstatus=1,
                         amount_usd=100, allocated_usd=100, result="Conciliado"),
            frappe._dict(name="P", employer="A", deposit_date="2025-04-02", docstatus=1,
                         amount_usd=150, allocated_usd=60, result="Parcial"),
            frappe._dict(name="N", employer="A", deposit_date="2025-04-03", docstatus=1,
                         amount_usd=50, allocated_usd=0, result="Pendiente"),
            frappe._dict(name="M", employer="A", deposit_date="2025-05-01", docstatus=1,
                         amount_usd=25, allocated_usd=0, result="Pendiente"),
            frappe._dict(name="B", employer="B", deposit_date="2025-04-01", docstatus=1,
                         amount_usd=40, allocated_usd=40, result="Conciliado"),
        ]
        with patch.object(frappe, "has_permission", return_value=True), patch.object(frappe, "get_list", return_value=rows):
            columns, data, _, _, summary = report.execute(dict(year=2025, transaction_type="Depósitos", visualization="Importe"))
            filtered = report.execute(dict(year=2025, transaction_type="Depósitos", visualization="Importe", state="Parcial"))
            counts = report.execute(dict(year=2025, transaction_type="Depósitos"))
            pending_amount = report.execute(dict(year=2025, transaction_type="Depósitos", visualization="Importe",
                                                 pending_only_table=1))
            pending_counts = report.execute(dict(year=2025, transaction_type="Depósitos", pending_only_table=1))
        a, b, total = data
        self.assertEqual((a["m04"], a["m05"], a["total"]), (300, 25, 325))
        self.assertEqual((a["m04_conciliado_usd"], a["m04_parcial_usd"], a["m04_pendiente_usd"]), (100, 150, 50))
        self.assertEqual((a["m04_count"], a["total_count"], a["m04_percentage"]), (3, 4, 160 / 300 * 100))
        self.assertEqual((b["m04"], b["total"], total["m04"], total["total"]), (40, 40, 340, 365))
        self.assertEqual([item["value"] for item in summary], [140, 150, 75, 0])
        self.assertTrue(all(item["datatype"] == "Currency" and item["currency"] == "USD" for item in summary))
        self.assertEqual((columns[1]["fieldtype"], columns[1]["options"], columns[1]["precision"]), ("Currency", "usd_currency", 2))
        self.assertEqual((a["usd_currency"], total["usd_currency"]), ("USD", "USD"))
        self.assertEqual(filtered[1][0]["m04"], 150)
        self.assertEqual(filtered[1][0]["m04_parcial_usd"], 150)
        self.assertEqual(filtered[4][1]["value"], 150)
        self.assertEqual((counts[1][0]["m04"], counts[1][0]["total"]), (3, 4))
        self.assertEqual(counts[0][1]["fieldtype"], "Int")
        self.assertEqual((pending_amount[1][0]["m04"], pending_amount[1][0]["m05"], pending_amount[1][0]["total"]), (140, 25, 165))
        self.assertEqual((pending_amount[1][1]["m04"], pending_amount[1][-1]["total"]), (0, 165))
        self.assertEqual([item["value"] for item in pending_amount[4]], [140, 150, 75, 0])
        self.assertEqual(pending_amount[1][0]["_detail_filters"]["visualization"], "Importe")
        self.assertNotIn("pending_only_table", pending_amount[1][0]["_detail_filters"])
        self.assertEqual((pending_counts[1][0]["m04"], pending_counts[1][0]["total"], pending_counts[1][-1]["total"]), (1, 2, 2))
        self.assertEqual(pending_counts[1][1]["m04_count"], 1)
        self.assertEqual([item["value"] for item in pending_counts[4]], [2, 1, 2, 0])
        self.assertNotIn("pending_only_table", pending_counts[1][0]["_detail_filters"])
        self.assertIn("pendiente", pending_amount[0][1]["label"])

    def test_amount_view_keeps_missing_usd_undetermined_and_other_months_known(self):
        rows = [frappe._dict(name="UNKNOWN", employer="A", deposit_date="2025-04-01", docstatus=1,
                             amount_usd=None, allocated_usd=0, result="Pendiente"),
                frappe._dict(name="KNOWN", employer="A", deposit_date="2025-05-01", docstatus=1,
                             amount_usd=20, allocated_usd=0, result="Pendiente")]
        with patch.object(frappe, "has_permission", return_value=True), patch.object(frappe, "get_list", return_value=rows):
            _, data, _, _, summary = report.execute(dict(year=2025, transaction_type="Depósitos", visualization="Importe"))
            _, pending, _, _, _ = report.execute(dict(year=2025, transaction_type="Depósitos", visualization="Importe",
                                                       pending_only_table=1))
        self.assertIsNone(data[0]["m04"])
        self.assertEqual(data[0]["m04_count"], 1)
        self.assertEqual(data[0]["m05"], 20)
        self.assertIsNone(data[0]["total"])
        self.assertIsNone(data[-1]["total"])
        self.assertEqual(summary[-1]["value"], "N/D")
        self.assertIsNone(pending[0]["m04"])
        self.assertEqual(pending[0]["m04_count"], 1)

    def test_deposit_pending_amount_subtracts_documented_surplus(self):
        rows = [frappe._dict(name="PARTIAL", employer="A", deposit_date="2025-04-01", docstatus=1,
                             amount_usd=100, allocated_usd=50, justified_surplus_usd=20,
                             unclassified_usd=30, result="Parcial"),
                frappe._dict(name="DRAFT", employer="A", deposit_date="2025-04-02", docstatus=0,
                             amount_usd=40, allocated_usd=0, justified_surplus_usd=0,
                             unclassified_usd=0, result="Pendiente")]
        with patch.object(frappe, "has_permission", return_value=True), patch.object(frappe, "get_list", return_value=rows):
            _, data, _, _, _ = report.execute(dict(year=2025, transaction_type="Depósitos", visualization="Importe",
                                                   pending_only_table=1, include_drafts=1))
            detail = report.get_month_detail(2025, 4, "A", transaction_type="Depósitos", include_drafts=1)
        self.assertEqual((data[0]["m04"], data[0]["total"], data[-1]["total"]), (70, 70, 70))
        self.assertEqual({item["name"]: item["pending_usd"] for item in detail["rows"]},
                         {"PARTIAL": 30, "DRAFT": 40})

    def test_application_amount_view_includes_negative_adjustment_in_original_amount(self):
        parent = frappe._dict(name="I", employer="A", status="Importado", historical_period="P")
        rows = [frappe._dict(name="C", parent="I", event_date="2025-04-01", event_type="Aplicacion",
                             currency="USD", amount=100, effective=1, match_status="Conciliado", historical_remitted_usd=100),
                frappe._dict(name="P", parent="I", event_date="2025-04-02", event_type="Aplicacion",
                             currency="USD", amount=200, effective=1, match_status="Conciliado", historical_remitted_usd=50),
                frappe._dict(name="N", parent="I", event_date="2025-04-03", event_type="Aplicacion",
                             currency="USD", amount=25, application_adjustment_usd=-5, effective=1,
                             match_status="Conciliado", historical_remitted_usd=0)]
        with patch.object(frappe, "has_permission", return_value=True), \
             patch.object(report, "load_transactions", return_value=(
                 [dict(name=row.name, employer="A", date=row.event_date, state="Pendiente") for row in rows], rows, {"I": parent})), \
             patch.object(report, "load_application_collections", return_value={}):
            _, data, _, _, summary = report.execute(dict(year=2025, visualization="Importe"))
            _, pending, _, _, pending_summary = report.execute(dict(year=2025, visualization="Importe", pending_only_table=1))
        self.assertEqual((data[0]["m04"], data[0]["m04_conciliado_usd"], data[0]["m04_parcial_usd"],
                          data[0]["m04_pendiente_usd"]), (330, 100, 200, 30))
        self.assertEqual([item["value"] for item in summary[:3]], [100, 200, 30])
        self.assertEqual((pending[0]["m04"], pending[0]["total"], pending[-1]["total"]), (180, 180, 180))
        self.assertEqual([item["value"] for item in pending_summary[:3]], [100, 200, 30])

    def test_month_detail_cards_follow_visualization_while_pending_table_keeps_all_rows(self):
        rows = [frappe._dict(name="C", employer="A", deposit_date="2025-04-01", docstatus=1,
                             amount_usd=100, allocated_usd=100, result="Conciliado"),
                frappe._dict(name="P", employer="A", deposit_date="2025-04-02", docstatus=1,
                             amount_usd=150, allocated_usd=60, result="Parcial"),
                frappe._dict(name="N", employer="A", deposit_date="2025-04-03", docstatus=1,
                             amount_usd=50, allocated_usd=0, result="Pendiente")]
        with patch.object(frappe, "has_permission", return_value=True), patch.object(frappe, "get_list", return_value=rows):
            pending_count = report.execute(dict(year=2025, transaction_type="Depósitos", pending_only_table=1))[1][0]
            pending_amount = report.execute(dict(year=2025, transaction_type="Depósitos", visualization="Importe",
                                                 pending_only_table=1))[1][0]
            detail_count = report.get_month_detail(2025, 4, "A", transaction_type="Depósitos")
            detail_amount = report.get_month_detail(2025, 4, "A", transaction_type="Depósitos", visualization="Importe")
        self.assertEqual((pending_count["m04"], pending_amount["m04"]), (1, 140))
        self.assertEqual((detail_count["filtered_count"], detail_amount["filtered_count"]), (3, 3))
        self.assertEqual([item["value"] for item in detail_count["summary"]], [1, 1, 1, 0])
        self.assertEqual([item["value"] for item in detail_amount["summary"]], [100, 150, 50, 0])
        self.assertTrue(all(item["datatype"] == "Currency" for item in detail_amount["summary"]))
        self.assertEqual(detail_amount["totals"]["original_usd"], 300)

    def test_zero_applications_are_settled_without_hiding_invalid_distributions(self):
        row = dict(event_type="Aplicacion", currency="USD", amount=0, effective=1, match_status="Conciliado")
        for scope in ({}, {"historical_period": "P"}):
            with self.subTest(scope=scope):
                self.assertEqual(application_state(row, dict(status="Importado", **scope)), "Conciliado")
        parent = dict(status="Importado", historical_period="P")
        for invalid in (dict(historical_remitted_usd=.01), dict(historical_remitted_usd=-.01),
                        dict(application_adjustment_usd=.01), dict(historical_detail="broken"),
                        dict(currency="NIO"), dict(amount=-1)):
            with self.subTest(invalid=invalid):
                self.assertEqual(application_state(row | invalid, parent), "Revisar distribución")
        self.assertEqual(application_state(row | {"application_allocation_detail":
            '[{"collection_row_id":"C","amount_usd":1}]'}, {"status": "Importado"},
            {"C": {"applied_usd": 1}}), "Revisar distribución")
        self.assertEqual(application_state(row, {"status": "Borrador"}), "Pendiente")

    def test_zero_application_keeps_month_amounts_known_and_is_excluded_from_difference_filters(self):
        parent = frappe._dict(name="I", status="Importado", employer="A", historical_period="P")
        zero = frappe._dict(name="ZERO", parent="I", event_date="2025-04-30", event_type="Aplicacion",
            currency="USD", amount=0, effective=1, match_status="Conciliado", historical_remitted_usd=0)
        paid = frappe._dict(zero, name="PAID", amount=100, historical_remitted_usd=100)
        for sources, total, percentage in (([zero], 0, None), ([zero, paid], 100, 100)):
            records = [dict(name=row.name, employer="A", date=row.event_date, state="Pendiente") for row in sources]
            with patch.object(frappe, "has_permission", return_value=True), \
                 patch.object(report, "load_transactions", return_value=(records, sources, {"I": parent})), \
                 patch.object(report, "load_application_collections", return_value={}):
                _, matrix = report.execute(dict(year=2025))[:2]
                detail = report.get_month_detail(2025, 4, "A")
                inconsistent = report.get_month_detail(2025, 4, "A", state="Revisar distribución")
                differences = report.get_month_detail(2025, 4, "A", only_differences=1)
            self.assertEqual(matrix[0]["m04_state"], "Conciliado")
            self.assertEqual(matrix[0]["m04_conciliado"], len(sources))
            self.assertEqual(matrix[0]["m04_review"], 0)
            self.assertEqual(matrix[0]["m04_total_usd"], total)
            self.assertEqual(matrix[0]["m04_covered_usd"], total)
            self.assertEqual(matrix[0]["m04_percentage"], percentage)
            self.assertEqual(detail["totals"]["original_usd"], total)
            self.assertEqual(detail["totals"]["pending_usd"], 0)
            self.assertEqual(inconsistent["rows"], [])
            self.assertEqual(differences["rows"], [])

    def test_deposit_threshold_uses_exact_cents_and_drafts_add_no_coverage(self):
        for paid, yellow in (("49.99", False), ("50", True), ("50.01", True)):
            row = dict(employer="A", deposit_date="2025-04-30", docstatus=1, amount_usd=100, allocated_usd=paid)
            amounts = deposit_month_amounts([row])
            matrix = monthly_counts([dict(employer="A", date=row["deposit_date"], state="Parcial")], 2025, amounts)[0]
            self.assertEqual(matrix["m04_half_covered"], yellow)
        amounts = deposit_month_amounts([row, dict(row, docstatus=0, allocated_usd=100)])
        self.assertEqual(amounts[("A", "2025-04")]["total_usd"], 200)
        self.assertEqual(float(amounts[("A", "2025-04")]["covered_usd"]), 50.01)
        matrix = monthly_counts([dict(employer="A", date="2025-04-30", state="Parcial")], 2025,
            {("A", "2025-04"): {"total_usd": 100001, "covered_usd": 50000}})[0]
        self.assertFalse(matrix["m04_half_covered"])

    def test_historical_cash_and_positive_compensation_count_once(self):
        imports = {"I": {"status": "Importado", "employer": "A", "historical_period": "P"}}
        row = dict(name="R", parent="I", event_date="2025-04-30", event_type="Aplicacion", currency="USD", amount=100,
                   effective=1, match_status="Conciliado", deposit_match_status="Depósito parcial", client_number="1",
                   application_adjustment_usd=20, historical_remitted_usd=30)
        self.assertEqual(application_month_amounts([row], imports, {})[("A", "2025-04")], {"total_usd": 100, "covered_usd": 50})
        row.update(application_adjustment_usd=25, historical_remitted_usd=0)
        self.assertEqual(application_month_amounts([row], imports, {})[("A", "2025-04")]["covered_usd"], 25)
        row.update(application_adjustment_usd=-25, historical_remitted_usd=50)
        self.assertEqual(application_month_amounts([row], imports, {})[("A", "2025-04")], {"total_usd": 125, "covered_usd": 50})

    def test_operative_cash_is_counted_once_and_shared_cross_month_cash_is_unknown(self):
        imports = {"I": {"status": "Importado", "employer": "A"}}
        row = dict(name="R", parent="I", event_date="2025-04-30", event_type="Aplicacion", currency="USD", amount=100,
                   effective=1, match_status="Conciliado", deposit_match_status="Depósito parcial", client_number="1", collection_row_id="C")
        collections = {"C": dict(applied_usd=100, remittance_detail='[{"importe_usd":60},{"destino":"Partida complementaria","importe_usd":10}]')}
        self.assertEqual(application_month_amounts([row], imports, collections)[("A", "2025-04")], {"total_usd": 100, "covered_usd": 60})
        collections["C"]["applied_usd"] = 200
        amounts = application_month_amounts([row, dict(row, name="R2", event_date="2025-05-15")], imports, collections)
        self.assertIsNone(amounts[("A", "2025-04")]["covered_usd"])
        self.assertIsNone(amounts[("A", "2025-05")]["covered_usd"])
        amounts = application_month_amounts([row, dict(row, name="R2")], imports, collections)
        self.assertEqual(amounts[("A", "2025-04")], {"total_usd": 200, "covered_usd": 60})

    def test_conversion_and_missing_fx_do_not_invent_percentages(self):
        imports = {"I": {"status": "Importado", "employer": "A"}}
        row = dict(name="R", parent="I", event_date="2025-04-30", event_type="Aplicacion", currency="NIO", amount=3662.43,
                   manual_fx_rate=36.6243, historical_period="P", historical_remitted_usd=100,
                   effective=1, match_status="Conciliado", deposit_match_status="Depósito conciliado")
        self.assertEqual(application_month_amounts([row], imports, {})[("A", "2025-04")], {"total_usd": 100, "covered_usd": 100})
        self.assertIsNone(application_month_amounts([dict(row, manual_fx_rate=0)], imports, {})[("A", "2025-04")]["total_usd"])

    def test_deposits_require_confirmed_complete_distribution(self):
        row = {"docstatus": 1, "amount_usd": 100, "allocated_usd": 100, "result": "Conciliado"}
        self.assertEqual(deposit_state(row), "Conciliado")
        self.assertEqual(deposit_state(row | {"docstatus": 0}), "Pendiente")
        self.assertEqual(deposit_state(row | {"allocated_usd": 80}), "Parcial")
        self.assertEqual(deposit_state(row | {"allocated_usd": 0, "result": "Pendiente"}), "Pendiente")
        self.assertEqual(deposit_state(row | {"result": "Revisar detalle"}), "Parcial")
        self.assertEqual(deposit_state(row | {"allocated_usd": 110}), "Revisar distribución")
        for result in ("Parcial con saldo a favor", "Saldo a favor documentado", "Conciliado con saldo a favor del cliente"):
            self.assertEqual(deposit_state(row | {"allocated_usd": 80, "justified_surplus_usd": 20, "result": result}), "Conciliado")
            self.assertEqual(deposit_state(row | {"allocated_usd": 70, "justified_surplus_usd": 20, "result": result}), "Parcial")

    def test_import_query_respects_permissions_counts_rows_not_parents_and_draft_business_status(self):
        for drafts in (0, 1):
            with self.subTest(drafts=drafts):
                parents = [frappe._dict(name="IMPORT", employer="A", status="Importado", historical_period="P")]
                rows = [frappe._dict(name=str(index), parent="IMPORT", event_date="2025-04-30", event_type="Aplicacion",
                                    currency="USD", amount=100, historical_remitted_usd=100,
                                    effective=1, match_status="Conciliado", deposit_match_status="Depósito conciliado") for index in range(3)]
                if drafts:
                    parents.append(frappe._dict(name="DRAFT", employer="A", status="Borrador"))
                    rows.append(frappe._dict(name="DRAFT-ROW", parent="DRAFT", event_date="2025-04-15",
                        event_type="Aplicacion", currency="USD", amount=100, effective=1, deposit_match_status="Depósito conciliado"))
                with patch.object(frappe, "has_permission", return_value=True), \
                        patch.object(frappe, "get_list", return_value=parents) as listed, \
                        patch.object(frappe, "get_all", return_value=rows) as children:
                    columns, data, message, _, summary = report.execute({"year": 2025, "employer": "A", "include_drafts": drafts})
                self.assertEqual(data[0]["m04"], 3 + drafts)
                self.assertEqual(data[0]["m04_state"], "Parcial" if drafts else "Conciliado")
                self.assertEqual(len(columns), 14)
                self.assertEqual(listed.call_args.kwargs["or_filters"], [["employer", "=", "A"], ["employer", "is", "not set"]])
                self.assertEqual("Borrador" in listed.call_args.kwargs["filters"]["status"][1], bool(drafts))
                child_filter = children.call_args.kwargs["filters"]
                self.assertEqual(child_filter["parent"][1], [parent.name for parent in parents])
                self.assertEqual(child_filter["event_date"], ["between", ["2025-01-01", "2025-12-31"]])
                self.assertEqual(child_filter["event_type"], "Aplicacion")
                self.assertEqual(child_filter["parentfield"], "rows")
                self.assertEqual(sum(item["value"] for item in summary), 3 + drafts)
                self.assertEqual(data[-1]["_is_total"], True)
                self.assertEqual(data[-1]["m04"], 3 + drafts)
                self.assertEqual(data[-1]["total"], sum(item["value"] for item in summary))
                self.assertEqual(data[0]["_detail_filters"], dict(year=2025, employer="A", transaction_type="Aplicaciones", include_drafts=drafts))

    def test_detail_uses_same_month_scope_permissions_states_and_cash(self):
        parent = frappe._dict(name="IMPORT", employer="A", status="Importado", historical_period="P")
        rows = [frappe._dict(name="R", parent="IMPORT", idx=2, event_type="Aplicacion", event_date="2024-02-29",
            effective=1, match_status="Conciliado", deposit_match_status="Depósito parcial", currency="USD", amount=100,
            application_adjustment_usd=20, historical_remitted_usd=30, client_number="C1", client_name="Ana", loan_number="L1")]
        with patch.object(frappe, "has_permission", return_value=True), \
                patch.object(frappe, "get_list", return_value=[parent]) as listed, \
                patch.object(frappe, "get_all", return_value=rows) as children:
            result = report.get_month_detail("2024", "2", "A", state="Parcial", search="ana")
        self.assertEqual(listed.call_args.kwargs["or_filters"], [["employer", "=", "A"], ["employer", "is", "not set"]])
        self.assertEqual(children.call_args.kwargs["filters"]["event_date"], ["between", ["2024-02-01", "2024-02-29"]])
        self.assertEqual(result["filtered_count"], 1)
        row = result["rows"][0]
        self.assertEqual((row["net_usd"], row["assigned_usd"], row["pending_usd"]), (80, 30, 50))
        self.assertEqual((row["document"], row["name"], row["row_index"]), ("IMPORT", "R", 2))
        self.assertEqual(result["summary"][1]["value"], 1)
        self.assertEqual(result["totals"], dict(original_usd=100, adjustment_usd=20, complementary_usd=20, net_usd=80,
                                               assigned_usd=30, rounding_usd=0, pending_usd=50))

    def test_deposit_detail_paginates_filters_and_preserves_credit_separately(self):
        rows = [frappe._dict(name=f"DEP-{index:03}", employer="A", deposit_date="2025-04-01", docstatus=1,
                            amount_usd=100, allocated_usd=80, justified_surplus_usd=20, result="Conciliado con saldo a favor",
                            deposit_reference=f"REF-{index:03}") for index in range(105)]
        with patch.object(frappe, "has_permission", return_value=True), patch.object(frappe, "get_list", return_value=rows), \
                patch.object(frappe, "get_all") as children:
            first = report.get_month_detail(2025, 4, "A", transaction_type="Depósitos")
            last = report.get_month_detail(2025, 4, "A", transaction_type="Depósitos", start=100)
            found = report.get_month_detail(2025, 4, "A", transaction_type="Depósitos", search="REF-104")
            empty = report.get_month_detail(2025, 4, "A", transaction_type="Depósitos", state="Pendiente")
        self.assertEqual(len(first["rows"]), 100)
        self.assertEqual(len(last["rows"]), 5)
        self.assertEqual(first["total"], 105)
        self.assertEqual(first["totals"], dict(original_usd=10500, assigned_usd=8400, surplus_usd=2100, pending_usd=0))
        self.assertEqual(first["totals"], last["totals"])
        self.assertEqual(found["filtered_count"], 1)
        self.assertEqual(found["totals"], dict(original_usd=100, assigned_usd=80, surplus_usd=20, pending_usd=0))
        row = found["rows"][0]
        self.assertEqual((row["assigned_usd"], row["surplus_usd"], row["pending_usd"]), (80, 20, 0))
        self.assertEqual(empty["rows"], [])
        self.assertEqual(empty["summary"][0]["value"], 105)
        self.assertEqual(empty["totals"], dict(original_usd=0, assigned_usd=0, surplus_usd=0, pending_usd=0))
        self.assertTrue(all(call.args[0] == "CN Remittance Detail" and
                            call.kwargs['fields'] == ['parent', 'difference_reason']
                            for call in children.call_args_list))

    def test_detail_never_exposes_shared_operative_cash_as_individual_cash(self):
        parent = frappe._dict(name="I", employer="A", status="Importado")
        source = frappe._dict(name="R", parent="I", event_type="Aplicacion", event_date="2025-04-30",
            effective=1, match_status="Conciliado", deposit_match_status="Depósito parcial", currency="USD", amount=100,
            client_number="1", collection_row_id="C")
        collections = {"C": dict(applied_usd=200, remittance_detail='[{"importe_usd":60}]')}
        with patch.object(frappe, "has_permission", return_value=True), \
                patch.object(report, "load_transactions", return_value=([dict(name="R", state="Parcial")], [source], {"I": parent})), \
                patch.object(report, "load_application_collections", return_value=collections):
            result = report.get_month_detail(2025, 4, "A")
            row = result["rows"][0]
        self.assertIsNone(row["assigned_usd"])
        self.assertIsNone(row["pending_usd"])
        self.assertIn("compartida", row["observations"])
        self.assertIsNone(result["totals"]["assigned_usd"])
        self.assertIsNone(result["totals"]["pending_usd"])
        self.assertEqual(result["totals"]["original_usd"], 100)

    def test_detail_totals_sum_decimal_cents(self):
        rows = [frappe._dict(name=f"D{index}", employer="A", deposit_date="2025-04-01", docstatus=1,
                            amount_usd=amount, allocated_usd=amount, result="Conciliado")
                for index, amount in enumerate([0.1, 0.2, 46.52, 46.53])]
        with patch.object(frappe, "has_permission", return_value=True), patch.object(frappe, "get_list", return_value=rows):
            totals = report.get_month_detail(2025, 4, "A", transaction_type="Depósitos")["totals"]
        self.assertEqual(totals["original_usd"], 93.35)
        self.assertEqual(totals["assigned_usd"], 93.35)

    def test_only_differences_filters_before_pagination_and_totals(self):
        rows = [frappe._dict(name=f"D{index:03}", employer="A", deposit_date="2025-04-01", docstatus=1,
                            amount_usd=100, allocated_usd=50 if index else 100,
                            result="Parcial" if index else "Conciliado", deposit_reference=f"REF-{index:03}")
                for index in range(106)]
        with patch.object(frappe, "has_permission", return_value=True), patch.object(frappe, "get_list", return_value=rows):
            first = report.get_month_detail(2025, 4, "A", transaction_type="Depósitos", only_differences="1")
            last = report.get_month_detail(2025, 4, "A", transaction_type="Depósitos", only_differences=1, start=100)
            found = report.get_month_detail(2025, 4, "A", transaction_type="Depósitos", only_differences=1,
                                            search="REF-105", state="Parcial")
            all_rows = report.get_month_detail(2025, 4, "A", transaction_type="Depósitos", only_differences="0")
        self.assertEqual((first["total"], first["filtered_count"], len(first["rows"])), (106, 105, 100))
        self.assertEqual(first["rows"][0]["name"], "D001")
        self.assertEqual(len(last["rows"]), 5)
        self.assertEqual(first["totals"], dict(original_usd=10500, assigned_usd=5250, surplus_usd=0, pending_usd=5250))
        self.assertEqual(last["totals"], first["totals"])
        self.assertEqual(found["filtered_count"], 1)
        self.assertEqual(found["rows"][0]["name"], "D105")
        self.assertEqual(all_rows["filtered_count"], 106)

    def test_detail_invalid_filters_and_permission_fail_before_loading(self):
        for values in (dict(year=2025, month=13), dict(year="sql", month=1), dict(year=2025, month=1, state="Otro"),
                       dict(year=2025, month=1, transaction_type="Otro"),
                       dict(year=2025, month=1, visualization="Otra"), dict(year=2025, month=1)):
            with patch.object(frappe, "has_permission", return_value=False), \
                    patch.object(frappe, "throw", side_effect=ValueError), \
                    patch.object(report, "load_transactions") as loader, self.assertRaises(ValueError):
                report.get_month_detail(employer="A", **values)
            loader.assert_not_called()

    def test_deposit_query_uses_deposit_date_payer_and_one_count_per_record(self):
        for drafts in (0, 1):
            rows = [frappe._dict(name="DEP", employer="PAYER", deposit_date="2025-05-01", docstatus=1,
                        amount_usd=100, allocated_usd=100, result="Conciliado")]
            with patch.object(frappe, "has_permission", return_value=True), \
                    patch.object(frappe, "get_list", return_value=rows) as listed, \
                    patch.object(frappe, "get_all") as children:
                data = report.execute({"year": 2025, "transaction_type": "Depósitos", "include_drafts": drafts})[1]
            self.assertEqual((data[0]["employer"], data[0]["m05"]), ("PAYER", 1))
            self.assertIn("deposit_date", listed.call_args.kwargs["filters"])
            self.assertEqual(listed.call_args.kwargs["filters"]["docstatus"], ["in", [0, 1]] if drafts else 1)
            children.assert_not_called()

    def test_report_state_filter_can_isolate_inconsistent_distributions(self):
        rows = [
            frappe._dict(name="D1", employer="A", deposit_date="2025-04-01", docstatus=1,
                         amount_usd=100, allocated_usd=120, justified_surplus_usd=0, unclassified_usd=0,
                         result="Revisar detalle", detail_status="Revisar filas"),
            frappe._dict(name="D2", employer="A", deposit_date="2025-04-02", docstatus=1,
                         amount_usd=100, allocated_usd=100, justified_surplus_usd=0, unclassified_usd=0,
                         result="Conciliado", detail_status="Conciliado"),
            frappe._dict(name="D3", employer="B", deposit_date="2025-05-01", docstatus=1,
                         amount_usd=50, allocated_usd=60, justified_surplus_usd=0, unclassified_usd=0,
                         result="Revisar detalle", detail_status="Revisar filas"),
        ]
        records = [
            {"name": "D1", "employer": "A", "date": "2025-04-01", "state": "Revisar distribución"},
            {"name": "D2", "employer": "A", "date": "2025-04-02", "state": "Conciliado"},
            {"name": "D3", "employer": "B", "date": "2025-05-01", "state": "Revisar distribución"},
        ]
        with patch.object(frappe, "has_permission", return_value=True), \
                patch.object(report, "load_transactions", return_value=(records, rows, {})):
            _, data, _, _, summary = report.execute({"year": 2025, "transaction_type": "Depósitos",
                                                       "state": "Distribuciones inconsistentes"})
        by_employer = {row["employer"]: row for row in data if not row.get("_is_total")}
        self.assertEqual(set(by_employer), {"A", "B"})
        self.assertEqual(by_employer["A"]["m04"], 1)
        self.assertEqual(by_employer["A"]["m04_state"], "Revisar distribución")
        self.assertEqual(by_employer["B"]["m05"], 1)
        self.assertEqual(by_employer["A"]["_detail_filters"]["state"], "Revisar distribución")
        self.assertEqual(sum(item["value"] for item in summary), 2)
        self.assertEqual(data[-1]["total"], 2)

    def test_no_permission_or_invalid_filters_never_load_data(self):
        for filters in ({"year": "2025 OR 1"}, {"year": 2025, "transaction_type": "Otro"},
                        {"year": 2025, "transaction_type": "Depósitos", "state": "Inexistente"},
                        {"year": 2025}, {"year": 2025, "transaction_type": "Depósitos"}):
            with patch.object(frappe, "has_permission", return_value=False), \
                    patch.object(frappe, "throw", side_effect=ValueError), \
                    patch.object(frappe, "get_list") as listed, self.assertRaises(ValueError):
                report.execute(filters)
            listed.assert_not_called()
        with patch.object(frappe, "throw", side_effect=ValueError), \
             patch.object(report, "load_transactions") as loader, self.assertRaises(ValueError):
            report.execute({"year": 2025, "visualization": "Otra"})
        loader.assert_not_called()

    def test_empty_permission_scope_never_reads_child_table(self):
        with patch.object(frappe, "has_permission", return_value=True), \
                patch.object(frappe, "get_list", return_value=[]), patch.object(frappe, "get_all") as children:
            result = report.execute({"year": 2025})
        self.assertEqual(result[1], [])
        children.assert_not_called()

    def test_historical_headers_read_only_visible_dates_and_operative_headers_keep_the_year(self):
        parents = [frappe._dict(name=name, employer="A", status=status, historical_period=period,
                                historical_backfill=backfill) for name, status, period, backfill in (
            ("PERIOD", "Importado", "P", 0), ("BACKFILL", "Importado", "", 1),
            ("DRAFT", "Borrador", "", 0), ("OPERATIVE", "Importado", "", 0))]
        year = ["2025-01-01", "2025-12-31"]
        month = ["2025-10-01", "2025-10-15"]
        with patch.object(frappe, "get_list", return_value=parents), patch.object(frappe, "get_all", return_value=[]) as read:
            report.load_transactions("Aplicaciones", True, {}, year, detail=True, visible_dates=month)
        dates_by_parent = {name: call.kwargs["filters"]["event_date"][1] for call in read.call_args_list
                           for name in call.kwargs["filters"]["parent"][1]}
        self.assertEqual(dates_by_parent, {"PERIOD": month, "BACKFILL": month, "DRAFT": month, "OPERATIVE": year})

    def test_legacy_company_resolution_only_reads_referenced_claims_of_visible_periods(self):
        parents = [frappe._dict(name="I", status="Importado", employer="")]
        rows = [frappe._dict(name=name, parent="I", event_date="2025-08-15", collection_row_id=claim,
                             historical_period=period, portfolio_employer="C") for name, claim, period in (
            ("BY-CLAIM", "CLAIM", ""), ("BY-PERIOD", "UNUSED", "PERIOD"),
            ("RESTRICTED", "OTHER", "HIDDEN"), ("BY-PORTFOLIO", "", ""))]
        periods = [frappe._dict(name="PERIOD", employer="A"), frappe._dict(name="CLAIM-PERIOD", employer="B")]
        def children(doctype, **kwargs):
            if doctype == "CN Source Row":
                return rows
            self.assertEqual(doctype, "CN Collection Row")
            self.assertEqual(kwargs["filters"], {"name": ["in", ["CLAIM"]],
                "parent": ["in", [period.name for period in periods]],
                "parenttype": "CN Reconciliation Period", "parentfield": "collection_rows"})
            return [frappe._dict(name="CLAIM", parent="CLAIM-PERIOD")]
        with patch.object(frappe, "get_list", return_value=parents), patch.object(report, "readable_records", return_value=periods), \
             patch.object(frappe, "has_permission", return_value=True), patch.object(frappe, "get_all", side_effect=children):
            records, _, _ = report.load_transactions("Aplicaciones", False, {}, ["2025-01-01", "2025-12-31"])
        self.assertEqual({row["name"]: row["employer"] for row in records},
                         {"BY-CLAIM": "B", "BY-PERIOD": "A", "BY-PORTFOLIO": "C"})

    def test_report_is_registered_in_workspace_with_operator_roles(self):
        root = Path(__file__).resolve().parents[1] / "credinomina_reconciliation"
        meta = json.loads((root / "conciliacion_credinomina/report/transacciones_por_empresa/transacciones_por_empresa.json").read_text())
        workspace = json.loads((root / "conciliacion_credinomina/workspace/conciliacion_credinomina/conciliacion_credinomina.json").read_text())
        self.assertEqual(meta["report_type"], "Script Report")
        self.assertEqual({row["role"] for row in meta["roles"]}, {"System Manager", "Operador Credinomina", "Supervisor Credinomina"})
        self.assertEqual(sum(row.get("link_to") == meta["name"] for row in workspace["links"]), 1)
        self.assertIn("add_company_transactions_report", (root / "patches.txt").read_text())

    def test_migration_loads_report_before_refreshing_workspace(self):
        from credinomina_reconciliation.patches.v1_0.add_company_transactions_report import execute
        with patch.object(frappe, "reload_doc") as reload, \
                patch("credinomina_reconciliation.patches.v1_0.order_workspace_by_workflow.execute") as refresh:
            execute()
        reload.assert_called_once_with("conciliacion_credinomina", "report", "transacciones_por_empresa")
        refresh.assert_called_once_with()
