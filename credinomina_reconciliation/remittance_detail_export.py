"""Excel export of the saved deposit detail."""

from io import BytesIO
import re

import frappe
from frappe import _
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill


# Field, heading, Excel column width. Only include business fields shown in the detail.
COLUMNS = (
    ("idx", "Fila", 9),
    ("source_row", "Fila del archivo", 18),
    ("row_kind", "Tipo de fila", 25),
    ("employer", "Empresa beneficiaria", 27),
    ("client_name", "Nombre del cliente", 40),
    ("client_number", "Nro. Cliente", 18),
    ("loan_number", "Nro. Crédito", 20),
    ("employee_number", "Nro. Empleado", 20),
    ("deducted_nio", "Deducido C$", 17),
    ("deducted_usd", "Deducido US$", 17),
    ("amount_usd", "Equivalente US$", 19),
    ("linked_usd", "Vinculado a destinos US$", 23),
    ("client_credit_usd", "Saldo a favor del cliente US$", 25),
    ("company_credit_usd", "Saldo a favor de la empresa US$", 25),
    ("pending_usd", "Importe pendiente US$", 22),
    ("portfolio_credit_status", "Estado del crédito", 22),
    ("match_status", "Estado de conciliación", 32),
    ("match_reason", "Motivo", 52),
    ("difference_reason", "Razón de la diferencia", 33),
    ("difference_notes", "Comentarios de la diferencia", 60),
    ("difference_amount_usd", "Diferencia de empresa US$", 24),
    ("difference_core_item", "Partida del core vinculada", 29),
    ("application_reference", "Referencia de aplicación", 26),
    ("matched_targets_summary", "Destinos identificados", 55),
)


@frappe.whitelist(methods=["GET"])
def download(remittance_name):
    document = frappe.get_doc("CN Remittance Allocation", remittance_name)
    document.check_permission("read")
    document.apply_fieldlevel_read_permissions()
    rows = document.get("detail_rows") or []
    if not rows:
        frappe.throw(_("Este depósito no tiene filas de detalle para descargar."))

    safe_name = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]', "_", document.name).strip(" .")[:150]
    frappe.local.response.filename = f"Detalle_{safe_name}.xlsx"
    frappe.local.response.filecontent = build_workbook(rows)
    frappe.local.response.type = "download"
    frappe.local.response.content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def build_workbook(rows):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = _("Pagos por cliente")
    sheet.append([_(heading) for _field, heading, _width in COLUMNS])
    for cell, (_field, _heading, width) in zip(sheet[1], COLUMNS):
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F4E78")
        cell.alignment = Alignment(wrap_text=True, vertical="center")
        sheet.column_dimensions[cell.column_letter].width = width
    sheet.row_dimensions[1].height = 32

    for index, row in enumerate(rows, start=2):
        for column, (field, _heading, _width) in enumerate(COLUMNS, start=1):
            value = row.get(field)
            if isinstance(value, str):
                value = ILLEGAL_CHARACTERS_RE.sub("", value)
            cell = sheet.cell(index, column, value)
            if isinstance(value, str):
                cell.data_type = "s"
            elif field.endswith(("_usd", "_nio")):
                cell.number_format = "#,##0.00"

    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()
