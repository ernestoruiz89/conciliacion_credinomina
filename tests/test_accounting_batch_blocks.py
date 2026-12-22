import json
import unittest
from unittest.mock import Mock, patch

from credinomina_reconciliation import accounting_batch_store as store
from credinomina_reconciliation import bulk_accounting_import as bulk
from credinomina_reconciliation.accounting_batch import accounting_group_csv
from credinomina_reconciliation.parsers import read_table, _records_from_header


class BatchBlockTests(unittest.TestCase):
    def plan(self, groups=(), complementary=(), deposits=()):
        return {"file_hash": "hash", "file_name": "ledger.csv", "groups": list(groups),
                "complementary": list(complementary), "deposits": list(deposits)}

    def test_bounds_preserve_order_and_independent_similar_rows(self):
        items = [{"source_row": i, "amount": 10} for i in range(26000)]
        blocks = list(store.split_plan(self.plan(complementary=items)))
        self.assertEqual(len(blocks), 1040)
        self.assertTrue(all(len(block["complementary"]) == 25 for block in blocks))
        self.assertEqual([row for block in blocks for row in block["complementary"]], items)

    def test_never_split_one_company_day_document(self):
        groups = [{"rows": [1] * size} for size in (800, 300, 2000, 10)]
        blocks = list(store.split_plan(self.plan(groups=groups, deposits=[1, 2])))
        self.assertEqual([len(b["groups"]) for b in blocks], [1, 1, 1, 1])
        self.assertEqual(blocks[-1]["deposits"], [1, 2])

    def test_mixed_kinds_share_document_limit(self):
        blocks = list(store.split_plan(self.plan(groups=[{"rows": [1]}] * 24,
                                                 complementary=[1, 2], deposits=[3])))
        self.assertEqual(blocks[0]["complementary"], [1])
        self.assertEqual(blocks[1]["complementary"], [2])
        self.assertEqual(blocks[1]["deposits"], [3])

    def test_empty_plan_no_blocks(self):
        self.assertEqual(list(store.split_plan(self.plan())), [])

    def test_manual_company_and_csv_frozen_in_block(self):
        group = {"rows": [{"source_row": 8, "_manual_employer": "Seleccionada"}]}
        with patch.object(store, "insert_internal") as insert:
            count = store.prepare_blocks("token", self.plan(groups=[group]), {8: {"cuenta_contable": "123", "empresa": "Original"}})
        self.assertEqual(count, 1)
        payload = insert.call_args.kwargs["payload"]
        self.assertIn("CN_EMPRESA_ASIGNADA", payload)
        self.assertIn("Seleccionada", payload)
        self.assertIn("Original", payload)
        self.assertNotIn("csv_content", group, "Release temporary CSV after storing each bounded block")

    def test_resume_repairs_old_client_name_before_lookup_and_keeps_frozen_csv(self):
        old_name = "ANA PEREZ N.C.USD 25.00 " + "DETALLE DEL ASIENTO " * 7
        description = f"NOTA AL PRESTAMO 123-1 CLIENTE {old_name} -Creditos M.E."
        row = {"source_row": 87, "client_name": old_name, "source_description": description,
               "amount_usd": 25, "_manual_employer": "Elegida", "accounting_source_key": "original"}
        group = {"employer": "Elegida", "event_date": "2026-12-15", "rows": [row]}
        with patch.object(store, "insert_internal") as insert:
            store.prepare_blocks("token", self.plan(groups=[group]), {87: {"descripcion": description}})
        saved = json.loads(insert.call_args.kwargs["payload"])
        csv_content = saved["groups"][0]["csv_content"].encode()
        self.assertIn(description.encode(), csv_content)

        with (patch.object(bulk, "_required_portfolio_snapshot", return_value="CUT"),
              patch.object(bulk, "_validate_portfolio_companies"),
              patch.object(bulk, "readable_file"), patch.object(bulk, "attach_existing_file"),
              patch.object(bulk, "frappe") as site, patch.object(bulk, "_", side_effect=lambda text: text),
              patch.object(bulk, "enrich_source_import_clients") as lookup):
            site.get_doc.return_value.get_content.return_value = csv_content
            lookup.side_effect = lambda rows: self.assertEqual(rows, [{**row, "client_name": "ANA PEREZ"}])
            bulk._create_imports(saved, {"source_file": "ledger.xlsx", "currency": "NIO"})

        lookup.assert_called_once()
        documents = [call.args[0] for call in site.get_doc.call_args_list if isinstance(call.args[0], dict)]
        application, attachment = documents
        self.assertEqual(application["rows"][0]["client_name"], "ANA PEREZ")
        self.assertEqual(application["employer"], "Elegida")
        self.assertEqual(attachment["content"], csv_content)

    def test_overlap_only_skips_same_physical_rows_and_preserves_csv_positions(self):
        rows = [{"source_row": i, "amount_usd": 10, "_manual_employer": "Elegida"} for i in (2, 20, 200)]
        raw = {i: {"cuenta_contable": "123", "descripcion": "Mismo asiento", "debito_del_mes": 10} for i in (2, 20, 200)}
        group = {"rows": rows, "count": 3, "total_usd": 30,
                 "csv_content": accounting_group_csv(raw, rows).decode("utf-8")}
        plan = self.plan(groups=[group])
        with patch.object(bulk.frappe, "db", Mock(sql=Mock(return_value=[(20,)]))):
            bulk._exclude_completed_applications(plan)
        self.assertEqual([row["source_row"] for row in group["rows"]], [2, 200])
        self.assertEqual(group["total_usd"], 20)
        output = list(_records_from_header(read_table("group.csv", group["csv_content"].encode()), "cuenta_contable"))
        self.assertEqual([int(row["cn_fila_origen"]) for _, row in output], [2, 200])
        self.assertEqual([row["cn_empresa_asignada"] for _, row in output], ["Elegida", "Elegida"])
