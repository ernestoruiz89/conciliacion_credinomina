"""Review and explicitly withdraw individual movements missing from an accumulated export."""
import csv
import io
import json

import frappe
from frappe import _
from frappe.utils import escape_html, now_datetime

from credinomina_reconciliation.accounting_batch_store import BATCH, BLOCK, dumps, ensure_mutex, insert_internal, lock_creation
from credinomina_reconciliation.accounting_cumulative import (
    COMPLEMENT, DEPOSIT, IMPORT, comparable_scopes, compare, fingerprint, live_origins,
)
from credinomina_reconciliation.accounting_evidence import evidence_signature, verified_accumulated_removal
from credinomina_reconciliation.parsers import (
    apply_accounting_currency_override, clean_text, file_sha256, parse_accounting_movements, source_key,
)
from credinomina_reconciliation.rounding import money

CHUNK_SIZE = 250
WITHDRAWN = "withdrawn_accounting_rows"
PERIOD = "CN Reconciliation Period"


def save_missing(token, rows):
    count = 0
    for offset in range(0, len(rows), CHUNK_SIZE):
        count += 1
        name = f"{token}-missing-{count}"
        payload = dumps(rows[offset:offset + CHUNK_SIZE])
        saved = frappe.db.get_value(BLOCK, name, "payload")
        if saved:
            if saved != payload:
                frappe.throw("La comparación cambió. Genere un nuevo análisis.")
        else:
            insert_internal(BLOCK, name, batch=token, block_index=-100000 - count, payload=payload)
    return count


def _chunk(token, index):
    name = f"{token}-missing-{index}"
    saved = frappe.db.get_value(BLOCK, name, ["payload", "result_json"], as_dict=True)
    if not saved or not saved.payload:
        frappe.throw(_("No se encontró la comparación guardada. Genere un nuevo análisis."))
    return name, json.loads(saved.payload), json.loads(saved.result_json or "{}")


def _review_state(token, *, for_update=False):
    from credinomina_reconciliation.bulk_accounting_import import _state
    state = _state(token, for_update=for_update)
    if state.get("status") != "Vista previa" or state.get("phase") != "preview" or not state["options"].get("cumulative_import"):
        frappe.throw(_("Genere una vista previa de la carga acumulada para revisar los movimientos ausentes."))
    return state


@frappe.whitelist()
def list_missing_origins(token: str, page: int = 1):
    state = _review_state(token)
    pages = state.get("missing_chunks", 0)
    if not 1 <= page <= pages:
        frappe.throw(_("La página solicitada no corresponde a la comparación."))
    _name, rows, removed = _chunk(token, page)
    return {"page": page, "pages": pages, "rows": [
        {**row, "index": (page - 1) * CHUNK_SIZE + offset, "withdrawn": str(offset) in removed}
        for offset, row in enumerate(rows)
    ]}


def _case(token, index, state):
    if not 0 <= index < state["summary"]["missing_origins_count"]:
        frappe.throw(_("El movimiento no corresponde a la comparación."))
    page, offset = divmod(index, CHUNK_SIZE)
    name, rows, removed = _chunk(token, page + 1)
    if str(offset) in removed:
        frappe.throw(_("El movimiento ya fue retirado. Vuelva a analizar la carga."))
    row = rows[offset]
    if not row.get("origin_name") or not row.get("origin_key"):
        frappe.throw(_("Genere un nuevo análisis para identificar la línea de origen."))
    return row, name, str(offset), removed


def _source(doc, case):
    sources = doc.rows if doc.doctype == IMPORT else [doc, *(doc.get("accounting_sources") or [])]
    row = next((row for row in sources if row.name == case["origin_name"]), None)
    if not row or row.get("accounting_source_key") != case["origin_key"] or fingerprint(row) != case["signature"]:
        frappe.throw(_("Cambió la línea original. Vuelva a analizar la carga."))
    return row


def _still_absent(state, case):
    from credinomina_reconciliation.bulk_accounting_import import _file, _previous_export
    options = dict(state["options"])
    file, content = _file(options["source_file"])
    digest = file_sha256(content)
    if digest != state["summary"]["file_hash"]:
        frappe.throw(_("Cambió el archivo de carga. Vuelva a analizarlo."))
    records = apply_accounting_currency_override(
        parse_accounting_movements(file.file_name, content, allow_empty=True),
        options["currency"], options.get("manual_fx_rate", 0))
    previous, previous_hash, *_coverage = _previous_export(options, records)
    if previous_hash != state["summary"].get("previous_file_hash"):
        frappe.throw(_("Cambió el archivo anterior. Vuelva a analizar la carga."))
    scopes = comparable_scopes(records, previous)
    current, original = ([row for row in rows if fingerprint(row) == case["signature"]] for rows in (records, previous))
    matches = compare(current, original, live_origins(current + original), digest, verified_scopes=scopes)["missing_origins"]
    if not any(row["origin_name"] == case["origin_name"] and row["origin_key"] == case["origin_key"]
               and row["doctype"] == case["doctype"] and row["document"] == case["document"]
               and row["verified_scope"] and row["mirrors"] == case["mirrors"] for row in matches):
        frappe.throw(_("La ausencia de esta línea ya no se puede comprobar. Vuelva a analizar la carga."))


def _withdrawn_signature(row):
    return source_key(row.get("source_row"), *evidence_signature(row))


def keep_active_rows(document, records):
    withdrawn = set(json.loads(document.get(WITHDRAWN) or "[]"))
    return [row for row in records if _withdrawn_signature(row) not in withdrawn] if withdrawn else records


def guard_withdrawn_rows(doc):
    previous = doc.get_doc_before_save()
    if (doc.get(WITHDRAWN) != (previous and previous.get(WITHDRAWN))
            and (doc.get(WITHDRAWN) or previous and previous.get(WITHDRAWN))
            and verified_accumulated_removal.get() != (doc.doctype, doc.name)):
        frappe.throw(_("Use la revisión de la carga acumulada para retirar movimientos contables."))
    if doc.get(WITHDRAWN) and len(keep_active_rows(doc, doc.rows or [])) != len(doc.rows or []):
        frappe.throw(_("Esta importación contiene una línea retirada de la carga acumulada."))


def _application_dependencies(doc, row, links, blockers):
    from credinomina_reconciliation.application_adjustment_links import linked_names
    from credinomina_reconciliation.application_adjustments import cash_coverage
    from credinomina_reconciliation.conciliacion_credinomina.doctype.cn_accounting_import import cn_accounting_import as engine

    periods = set(engine._source_linked_periods(row)) | {doc.historical_period}
    collections = {entry.get("collection_row_id") for entry in frappe.parse_json(row.application_allocation_detail or "[]")}
    collections.add(row.collection_row_id)
    claims = {("Aplicacion historica", row.name)}
    target_filters = [{"historical_application": row.name}]
    for collection in sorted(collections - {None, ""}):
        info = frappe.db.get_value("CN Collection Row", collection, ["parent", "row_key"], as_dict=True)
        if info:
            claims.add(("Cobranza", collection))
            target_filters.append({"period": info.parent, "row_key": info.row_key})

    coverage = cash_coverage(row)
    deposits = {name: set() for name in coverage["snapshots"]}
    for filters in target_filters:
        for target in frappe.get_all("CN Remittance Target", filters={**filters, "docstatus": ["<", 2]},
                                     fields=["parent", "detail_row"], limit_page_length=0):
            deposits.setdefault(target.parent, set()).add(target.detail_row)
    for name, detail_ids in sorted(deposits.items()):
        deposit = frappe.get_doc(DEPOSIT, name)
        deposit.check_permission("read")
        for entry in frappe.parse_json(deposit.allocation_detail or "[]"):
            if (entry.get("tipo"), entry.get("aplicacion_id") or entry.get("fila_id")) in claims:
                detail_ids.add(entry.get("fila_detalle"))
        numbers = sorted(row.idx for row in deposit.detail_rows if row.name in detail_ids)
        links.append({"doctype": DEPOSIT, "name": name, "detail_rows": numbers})
    if deposits or money(coverage["protected_usd"]):
        blockers.append(_("Retire los vínculos y destinos de la aplicación antes de eliminar la fila. US$ {0} asignados o reservados.").format(
            coverage["protected_usd"]))
    if row.name in linked_names([row.name]):
        blockers.append(_("La aplicación tiene ajustes de partidas complementarias. Retire esos vínculos antes de eliminarla."))
    return periods - {None, ""}


def _remaining_deposit_sources(doc, row):
    sources = doc.get("accounting_sources") or []
    if row.doctype != "CN Deposit Accounting Source" or len(sources) < 2:
        return []
    return [source for source in sources if source.name != row.name]


def _review_document(doc, row, case):
    blockers, links = [], []
    periods = set()
    remaining_sources = _remaining_deposit_sources(doc, row) if doc.doctype == DEPOSIT else []
    if not case["verified_scope"]:
        blockers.append(case["reason"])
    for mirror in case["mirrors"]:
        other = frappe.get_doc(mirror["doctype"], mirror["document"])
        other.check_permission("read")
        links.append({"doctype": other.doctype, "name": other.name})
    if case["mirrors"]:
        blockers.append(_("El asiento tiene evidencia en varios documentos. Revise el origen vinculado antes del retiro."))
    if doc.doctype == IMPORT:
        if row.event_type == "Aplicacion":
            periods = _application_dependencies(doc, row, links, blockers)
        else:
            blockers.append(_("La fila remite a otro origen contable. Revise sus documentos relacionados."))
    else:
        if doc.doctype == DEPOSIT:
            sources = doc.get("accounting_sources") or []
            if (doc.get("consolidated_deposit") or doc.get("cash_identity_status") == "Origen vinculado"
                    or any(source.get("origin_complementary_item") for source in sources)
                    or not remaining_sources and (doc.get("detail_rows") or doc.get("detail_source_file") or doc.get("detail_file"))):
                blockers.append(_("Revise el origen contable por separado. El depósito respalda detalle de pago, otros movimientos o efectivo vinculado."))
            if money(doc.get("allocated_usd")) or doc.get("targets"):
                blockers.append(_("Desconcilie el depósito y retire sus destinos antes de eliminarlo."))
        if doc.get("period"):
            periods.add(doc.period)

    for name in sorted(periods):
        period = frappe.get_doc(PERIOD, name)
        period.check_permission("read")
        links.append({"doctype": PERIOD, "name": name})
        if period.status == "Cerrado":
            blockers.append(_("Reabra el período {0} antes de retirar el movimiento.").format(name))
        elif doc.doctype == IMPORT and not period.has_permission("write"):
            blockers.append(_("Necesita permisos para recalcular el período {0}.").format(name))
    permissions = ["write"]
    if doc.doctype != IMPORT and not remaining_sources:
        permissions += ["delete"] + (["cancel"] if doc.docstatus == 1 else [])
    if any(not doc.has_permission(permission) for permission in permissions):
        blockers.append(_("Su usuario necesita los permisos habituales sobre el documento para retirar el movimiento."))
    return {"blockers": blockers, "links": links, "modified": str(doc.modified),
            "retain_deposit": bool(remaining_sources)}, periods


def _withdraw_deposit_source(doc, row):
    from credinomina_reconciliation.accounting_deposits import EVIDENCE_FIELDS
    from credinomina_reconciliation.manual_origin_link import guard_removal
    remaining = _remaining_deposit_sources(doc, row)
    guard_removal(doc)
    doc._assert_can_reverse_distribution()
    updates = {}
    if doc.get("accounting_source_key") == row.accounting_source_key:
        updates = {field: remaining[0].get(field) for field in EVIDENCE_FIELDS}
    frappe.db.delete(row.doctype, {"name": row.name, "parent": doc.name,
                                  "parenttype": DEPOSIT, "parentfield": "accounting_sources"})
    # Only ledger evidence changes. Other origins and bank data retain their
    # values, and the next analysis sees the remaining ledger lines independently.
    frappe.db.set_value(DEPOSIT, doc.name, {**updates, "modified": now_datetime(),
                                           "modified_by": frappe.session.user})


@frappe.whitelist()
def review_missing_origin(token: str, index: int):
    state = _review_state(token)
    case, _, _, _ = _case(token, index, state)
    doc = frappe.get_doc(case["doctype"], case["document"])
    doc.check_permission("read")
    row = _source(doc, case)
    details, _ = _review_document(doc, row, case)
    return details


@frappe.whitelist(methods=["POST"])
def withdraw_missing_origin(token: str, index: int, modified: str, reason: str):
    reason = clean_text(reason)
    if not reason:
        frappe.throw(_("Indique cómo verificó que el movimiento debe retirarse."))
    _review_state(token)
    ensure_mutex()
    state = _review_state(token, for_update=True)
    lock_creation()
    case, name, offset, removed = _case(token, index, state)
    before = frappe.get_doc(case["doctype"], case["document"])
    before.check_permission("write")
    from credinomina_reconciliation.deposit_reconciliation import lock_cash_pool
    from credinomina_reconciliation.paying_employers import reconciliation_companies
    lock_cash_pool(reconciliation_companies(before.employer))
    doc = frappe.get_doc(case["doctype"], case["document"], for_update=True)
    doc.check_permission("write")
    if str(doc.modified) != modified:
        frappe.throw(_("El documento cambió. Vuelva a revisar el movimiento."))
    row = _source(doc, case)
    _still_absent(state, case)
    details, periods = _review_document(doc, row, case)
    if details["blockers"]:
        frappe.throw("<br>".join(escape_html(message) for message in details["blockers"]))

    audit = {"user": frappe.session.user, "reason": reason, "movement": row.as_dict()}
    context = verified_accumulated_removal.set((doc.doctype, doc.name))
    try:
        if doc.doctype == IMPORT:
            doc.set(WITHDRAWN, dumps([*json.loads(doc.get(WITHDRAWN) or "[]"), _withdrawn_signature(row)]))
            doc.remove(row)
            doc.save()
            doc.add_comment("Comment", _("Retiro desde carga acumulada. Asiento {0}, fila original {1}. Motivo: {2}").format(
                escape_html(case["voucher"] or ""), case["row"], escape_html(reason)))
            from credinomina_reconciliation.conciliacion_credinomina.doctype.cn_accounting_import import cn_accounting_import as engine
            for period in sorted(periods):
                company = frappe.db.get_value(PERIOD, period, "employer")
                engine._reconcile_sources(company, period_name=period)
        elif details["retain_deposit"]:
            _withdraw_deposit_source(doc, row)
        else:
            doc.check_permission("delete")
            if doc.docstatus == 1:
                doc.check_permission("cancel")
                doc.cancel()
            # Keep the original evidence accessible to the batch owner. Frappe
            # normally deletes attachments along with their parent.
            attachments = frappe.get_all("File", filters={"attached_to_doctype": doc.doctype,
                "attached_to_name": doc.name}, pluck="name")
            for attachment in attachments:
                frappe.db.set_value("File", attachment, {"attached_to_doctype": BATCH,
                    "attached_to_name": token, "attached_to_field": None})
            audit["attachments"] = attachments
            doc.delete()
    finally:
        verified_accumulated_removal.reset(context)
    frappe.db.set_value(BLOCK, name, "result_json", dumps({**removed, offset: audit}))
    return {"withdrawn": True}


@frappe.whitelist()
def download_missing_origins(token):
    from credinomina_reconciliation.bulk_accounting_import import _state
    state = _state(token)
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    columns = [("doctype", "Tipo"), ("document", "Documento"), ("row", "Fila original"),
               ("event_date", "Fecha"), ("employer", "Empresa"), ("voucher", "Asiento"),
               ("account", "Cuenta"), ("currency", "Moneda"), ("debit", "Débito"),
               ("credit", "Crédito"), ("client_name", "Cliente"), ("loan_number", "Crédito del cliente"),
               ("description", "Descripción"), ("reason", "Revisión pendiente")]
    writer.writerow([label for _, label in columns])
    checked = set()
    for index in range(1, state.get("missing_chunks", 0) + 1):
        _, rows, removed = _chunk(token, index)
        for offset, row in enumerate(rows):
            if str(offset) in removed:
                continue
            ref = row["doctype"], row["document"]
            if ref not in checked:
                frappe.get_doc(*ref).check_permission("read")
                checked.add(ref)
            values = [str(row.get(key) if row.get(key) is not None else "") for key, _ in columns]
            writer.writerow(["'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value for value in values])
    frappe.local.response.update(type="download", filename="movimientos_ausentes_del_acumulado.csv",
                                 filecontent=stream.getvalue().encode("utf-8-sig"))
