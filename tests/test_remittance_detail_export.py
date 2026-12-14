from io import BytesIO
from unittest.mock import Mock

import frappe
import pytest
from openpyxl import load_workbook

from credinomina_reconciliation import remittance_detail_export as export


def test_download_exports_saved_rows_with_text_identifiers_and_numeric_amounts(monkeypatch):
    document = Mock(name="deposit")
    document.name = "DEP-12-2026-0001"
    document.get.return_value = [
        dict(idx=1, row_kind="Cliente", client_name="=1+1", client_number="0056", loan_number="001234-1",
             amount_usd=49.15, linked_usd=17.62, pending_usd=31.53),
        dict(idx=2, row_kind="Diferencia documentada", difference_amount_usd=-0.01),
    ]
    load = Mock(return_value=document)
    monkeypatch.setattr(frappe, "get_doc", load)
    monkeypatch.setattr(frappe.local, "response", frappe._dict())

    export.download(document.name)

    load.assert_called_once_with("CN Remittance Allocation", document.name)
    document.check_permission.assert_called_once_with("read")
    document.apply_fieldlevel_read_permissions.assert_called_once_with()
    assert frappe.local.response.filename == "Detalle_DEP-12-2026-0001.xlsx"
    assert frappe.local.response.type == "download"
    sheet = load_workbook(BytesIO(frappe.local.response.filecontent)).active
    assert sheet.max_row == 3
    assert sheet.freeze_panes == "A2"
    columns = {field: index for index, (field, _, _) in enumerate(export.COLUMNS, start=1)}
    assert sheet.cell(2, columns["client_name"]).value == "=1+1"
    assert sheet.cell(2, columns["client_name"]).data_type == "s"
    assert sheet.cell(2, columns["client_number"]).value == "0056"
    assert sheet.cell(2, columns["loan_number"]).value == "001234-1"
    assert sheet.cell(2, columns["pending_usd"]).value == 31.53
    assert sheet.cell(3, columns["difference_amount_usd"]).value == -0.01


def test_download_checks_read_permission_before_accessing_detail(monkeypatch):
    document = Mock()
    document.check_permission.side_effect = frappe.PermissionError
    monkeypatch.setattr(frappe, "get_doc", Mock(return_value=document))

    with pytest.raises(frappe.PermissionError):
        export.download("DEP-12-2026-0001")

    document.get.assert_not_called()
