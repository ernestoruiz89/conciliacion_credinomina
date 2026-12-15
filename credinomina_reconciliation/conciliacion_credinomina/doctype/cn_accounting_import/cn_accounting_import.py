from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from contextvars import ContextVar

import frappe
from credinomina_reconciliation.application_quality import (
    COLLECTION, EMPLOYER_DETAIL, VALID_DEDUCTION, source_quality, update_collection_quality, application_cash_covered,
)
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt, getdate, now_datetime

from credinomina_reconciliation.allocation import allocate_cash, can_document_surplus
from credinomina_reconciliation.allocation_origin import DETAIL, FIFO, MANUAL, TOLERANCE
from credinomina_reconciliation.accounting_naming import (
    accounting_month, accounting_prefix, new_accounting_name, rename_accounting_import,
)
from credinomina_reconciliation.company_credit import CATEGORY as COMPANY_CREDIT
from credinomina_reconciliation.client_credit import CATEGORY as CLIENT_CREDIT
from credinomina_reconciliation.tolerance_items import (
    CATEGORY as TOLERANCE_CATEGORY,
)
from credinomina_reconciliation.cadence import unique_full_quincena_pair
from credinomina_reconciliation.client_registry import (
    ClientIndex,
    enrich_source_import_clients,
    load_client_index,
    names_for_claim,
)
from credinomina_reconciliation.client_identity import ClientIdentityIndex, choose_client
from credinomina_reconciliation.application_matching import CollectionCandidateIndex
from credinomina_reconciliation.credit_portfolio import enrich_accounting_records
from credinomina_reconciliation.deduction_recognition import recognition_reason
from credinomina_reconciliation.deposit_scoping import (
    resolved_deposit_employer,
)
from credinomina_reconciliation.employer_naming import (
    AccountingEmployerResolver,
    UNIDENTIFIED_EMPLOYER,
    attach_employer_aliases,
    employer_alias_index,
)
from credinomina_reconciliation.historical import (
    blocked_historical_deposits,
    historical_balance,
    historical_scope_contains,
    historical_status,
    is_historical_date,
)
from credinomina_reconciliation.parsers import (
    SourceFileError,
    canonical_identifier,
    clean_text,
    file_sha256,
    apply_accounting_currency_override,
    parse_accounting_movements,
)
from credinomina_reconciliation.period_lock import period_write_action
from credinomina_reconciliation.period_totals import PeriodTotalsContext, update_period_totals
from credinomina_reconciliation.reconciliation_scope import (
    PERIOD_BOUNDARY_FIELDS, document_state, load_scoped_imports, verified_payroll_match, verified_payroll_owners,
)
from credinomina_reconciliation.reconciliation_writes import update_child_results
from credinomina_reconciliation.reconciliation import (
    AMOUNT_TOLERANCE,
    application_matches_collection,
    complementary_matches_collection,
    converted_amount,
    deposit_pair_result,
    documented_rate,
    matching_exception_notes,
    narrow_deposit_candidates_by_date,
    remittance_fx_basis,
    same_amount,
)
from credinomina_reconciliation.rounding import (
    CASH_EPSILON, decimal_value, money, money_float, rounding_movements, sum_money,
)
from credinomina_reconciliation.remittance_detail import (
    detail_amount_usd,
    suggest_detail_targets,
)


class _RegisteredDeposit(dict):
    """Deposit entered in the app, shaped like an imported source row."""

    def __getattr__(self, key):
        try:
            return self[key]
        except KeyError as exc:
            raise AttributeError(key) from exc

    def __setattr__(self, key, value):
        self[key] = value

    def as_dict(self):
        return dict(self)


PROVISIONAL_APPLICATION = "Enlace provisional"
from credinomina_reconciliation.application_adjustments import net_amount, refresh_rows, guard_source_changes, CATEGORY as APPLICATION_ADJUSTMENT

from credinomina_reconciliation.application_deposit_status import SETTLED as SETTLED_APPLICATION_STATUSES, current as current_deposit_status


def _has_application_adjustment_link(name):
    from credinomina_reconciliation.application_adjustment_links import linked_names
    return bool(linked_names([name]))
LINKED_APPLICATION_STATUSES = {"Conciliado", PROVISIONAL_APPLICATION}
_source_reconcile_verified = ContextVar("cn_source_reconcile_verified", default=False)
_source_import_refresh = ContextVar("cn_source_import_refresh", default=False)

_SOURCE_EVIDENCE_FIELDS = (
    "tmov", "tdoc", "accounting_classification", "classification_reason", "source_classification",
    "source_account", "source_debit", "source_credit", "source_currency", "accounting_reference",
    "accounting_source_key", "complementary_item", "source_description", "source_fx_rate", "remittance_allocation",
    "source_row", "source_key", "event_type", "event_date", "client_name",
    "client_number", "employee_number", "loan_number", "amount",
    "accounting_entry", "receipt", "reference", "voucher", "employer_text",
    "national_id", "installment_number", "currency", "amount_usd",
    "amount_nio", "equivalent_currency", "equivalent_amount", "fx_rate",
    "fx_basis", "manual_fx_rate", "description",
    "processing_route", "historical_period",
    "portfolio_snapshot_used", "portfolio_client_name", "portfolio_client", "client",
    "client_registry_status", "portfolio_employer", "portfolio_credit_status", "portfolio_credit_lifecycle",
    "portfolio_validation_status",
)
_SOURCE_DERIVED_FIELDS = (
    "application_adjustment_usd", "net_applied_usd", "application_adjustment_status",
    "historical_application_id", "effective", "match_status", "match_reason",
    "collection_period", "collection_row_id", "application_allocation_detail",
    "deposit_match_status", "deposit_match_reason", "historical_remitted_usd",
    "historical_balance_usd", "historical_detail", "allocated_usd",
    "unallocated_usd", "justified_surplus_usd", "unclassified_usd",
    "allocation_reason", "allocation_detail", "inherited_exception_comment",
    "complementary_usd", "fx_variance_usd", "rounding_adjustment_usd",
    "rounding_movement_detail",
)
_IMPORT_EVIDENCE_FIELDS = (
    "source_file", "file_hash", "historical_backfill",
    "employer", "historical_period", "currency", "manual_fx_rate",
    "portfolio_snapshot",
)


def _source_linked_periods_batch(rows):
    """Resolve persisted period links with bounded reads shared by all rows."""
    rows = list(rows)
    periods_by_row = []
    collection_ids, item_ids = set(), set()
    for row in rows:
        periods = {row.get("collection_period"), row.get("historical_period")}
        collections = {row.get("collection_row_id")}
        items = set()
        for entry in _detail_entries(row.get("application_allocation_detail")):
            if isinstance(entry, dict):
                periods.add(entry.get("period") or entry.get("periodo"))
                collections.add(entry.get("collection_row_id"))
        for entry in _detail_entries(row.get("allocation_detail")):
            if isinstance(entry, dict):
                periods.add(entry.get("periodo") or entry.get("period"))
                items.add(entry.get("partida"))
        collections.discard(None)
        collections.discard("")
        items.discard(None)
        items.discard("")
        collection_ids.update(collections)
        item_ids.update(items)
        periods_by_row.append((periods, collections, items))

    def parents(doctype, names, field):
        result = {}
        ordered = sorted(names)
        for offset in range(0, len(ordered), 500):
            result.update({record.name: record.get(field) for record in frappe.get_all(
                doctype, filters={"name": ["in", ordered[offset:offset + 500]]},
                fields=["name", field], limit_page_length=0,
            )})
        return result

    collection_periods = parents("CN Collection Row", collection_ids, "parent")
    item_periods = parents("CN Complementary Item", item_ids, "period")
    return [sorted(period for period in (
        direct | {collection_periods.get(name) for name in collections}
        | {item_periods.get(name) for name in items}
    ) if period) for direct, collections, items in periods_by_row]


def _source_linked_periods(row):
    """Resolve all persisted period links, not only the first payroll half."""
    return _source_linked_periods_batch([row])[0]


def _guard_source_removal(document):
    """Dependency checks shared by deletion and inactive draft restoration."""
    document._assert_no_closed_period_links(document.rows or [])
    from credinomina_reconciliation.accounting_cash_guard import guard_cash_changes
    guard_cash_changes(document, deleting=True)
    from credinomina_reconciliation.complementary_exceptions import guard_verified_import
    guard_verified_import(frappe._dict(rows=[]), document, _SOURCE_EVIDENCE_FIELDS)
    from credinomina_reconciliation.application_adjustment_links import linked_names
    if document.rows and linked_names([row.name for row in document.rows]):
        frappe.throw(_("La importación tiene partidas vinculadas a sus aplicaciones; conserve el registro original."))


class CNAccountingImport(Document):
    def autoname(self):
        self.name = new_accounting_name(accounting_prefix(self.employer, accounting_month(self.rows or [])))

    def on_update(self):
        rename_accounting_import(self)

    def on_trash(self):
        from credinomina_reconciliation.accounting_evidence import guard_imported_removal
        guard_imported_removal(self, "eliminar")
        _guard_source_removal(self)

    def before_cancel(self):
        from credinomina_reconciliation.accounting_evidence import guard_imported_removal
        guard_imported_removal(self, "cancelar")
        self._assert_no_closed_period_links(self.rows or [])

    def validate(self):
        self._validate_bulk_scope()
        from credinomina_reconciliation.accounting_cumulative_review import guard_withdrawn_rows
        guard_withdrawn_rows(self)
        self._validate_employer_scope()
        self._validate_historical_periods()
        self._validate_duplicate_file()
        self._validate_manual_rates()
        guard_source_changes(self)
        from credinomina_reconciliation.accounting_cash_guard import guard_cash_changes
        guard_cash_changes(self, verified_reconciliation=_source_reconcile_verified.get(),
                           unpaid_refresh=_source_import_refresh.get())
        from credinomina_reconciliation.complementary_exceptions import guard_verified_import
        guard_verified_import(self, self.get_doc_before_save(), _SOURCE_EVIDENCE_FIELDS)
        refresh_rows(self.rows or [], employer=self.employer or None)
        from credinomina_reconciliation.application_deadlines import freeze_deadlines
        freeze_deadlines(self)
        self._validate_closed_source_edits()
        self.recalculate_summary()

    def _validate_bulk_scope(self):
        previous = self.get_doc_before_save()
        if previous and any(str(previous.get(field) or "") != str(self.get(field) or "")
                            for field in ("bulk_source_hash", "bulk_event_date", "bulk_source_file")):
            frappe.throw(_("No se puede cambiar el origen ni la fecha de una carga masiva."))
        if self.bulk_source_hash and any(
            row.event_type != "Aplicacion" or not row.event_date
            or getdate(row.event_date) != getdate(self.bulk_event_date)
            for row in self.rows or []
        ):
            frappe.throw(_("Todas las filas de la carga masiva deben ser aplicaciones de la misma fecha."))

    def _validate_closed_source_edits(self):
        previous = self.get_doc_before_save()
        if self.historical_period and frappe.db.get_value(
            "CN Reconciliation Period", self.historical_period, "status"
        ) == "Cerrado" and (
            not previous or previous.historical_period != self.historical_period
        ):
            frappe.throw(_(
                "El período histórico {0} está cerrado. Use Reabrir período "
                "antes de asignar una nueva importación."
            ).format(self.historical_period))
        if not previous:
            self._assert_no_closed_period_links(self.rows or [])
            return
        old_rows = {row.name: row for row in previous.rows or [] if row.name}
        new_rows = {row.name: row for row in self.rows or [] if row.name}
        parent_changed = any(
            str(previous.get(field) or "") != str(self.get(field) or "")
            for field in _IMPORT_EVIDENCE_FIELDS
        ) or (
            previous.status != self.status
            and not _source_reconcile_verified.get()
        )
        fields = _SOURCE_EVIDENCE_FIELDS
        if not _source_reconcile_verified.get():
            fields += _SOURCE_DERIVED_FIELDS
        candidates = []
        for name, old_row in old_rows.items():
            new_row = new_rows.get(name)
            if parent_changed or not new_row or any(
                str(old_row.get(field) or "") != str(new_row.get(field) or "")
                for field in fields
            ):
                candidates.append(old_row)
        candidates.extend(
            row for row in self.rows or []
            if not row.name or row.name not in old_rows
        )
        self._assert_no_closed_period_links(candidates)

    def _assert_no_closed_period_links(self, rows):
        rows = list(rows)
        linked = _source_linked_periods_batch(rows)
        period_names = set()
        for row, periods in zip(rows, linked):
            period_names.update(periods)
            # New application rows inherit the import's historical period at
            # reconciliation time, even before a row-level link is persisted.
            if row.get("event_type") == "Aplicacion" and self.historical_period:
                period_names.add(self.historical_period)
        closed = set()
        ordered = sorted(period_names)
        for offset in range(0, len(ordered), 500):
            closed.update(frappe.get_all(
                "CN Reconciliation Period",
                filters={"name": ["in", ordered[offset:offset + 500]], "status": "Cerrado"},
                pluck="name", limit_page_length=0,
            ))
        for row, periods in zip(rows, linked):
            linked_periods = set(periods)
            if row.get("event_type") == "Aplicacion" and self.historical_period:
                linked_periods.add(self.historical_period)
            for period_name in sorted(linked_periods):
                if period_name in closed:
                    frappe.throw(_(
                        "La importación {0} contiene la fila {1} vinculada al período "
                        "cerrado {2}. Use Reabrir período antes de cambiar sus datos "
                        "de origen o su ruta."
                    ).format(self.name, row.name, period_name))

    def _validate_employer_scope(self):
        previous = self.get_doc_before_save()
        if self.portfolio_snapshot and (not previous or previous.portfolio_snapshot != self.portfolio_snapshot):
            if frappe.db.get_value("CN Credit Portfolio Snapshot", self.portfolio_snapshot, "disabled"):
                frappe.throw(_("El corte de cartera está desactivado. Seleccione un corte activo."))
        if self.status == "Borrador" and not self.employer:
            frappe.throw(_("Seleccione la empresa de esta importación."))
        if self.employer and not frappe.db.exists("CN Employer", self.employer):
            frappe.throw(_("La empresa seleccionada no existe."))
        if self.portfolio_snapshot and self.employer and self.employer != UNIDENTIFIED_EMPLOYER:
            has_company_rows = frappe.get_all(
                "CN Credit Portfolio Row",
                filters={"parent": self.portfolio_snapshot, "employer": self.employer},
                fields=["name"], limit_page_length=1,
            )
            if not has_company_rows:
                frappe.throw(_("El corte de cartera seleccionado no contiene créditos de la empresa indicada."))

    def _validate_historical_periods(self):
        if any(
            row.historical_period and row.event_type != "Aplicacion"
            for row in self.rows or []
        ):
            frappe.throw(_("Solo las filas de aplicación pueden tener un período asignado."))
        if any(
            row.processing_route and row.event_type != "Aplicacion"
            for row in self.rows or []
        ):
            frappe.throw(_("La ruta de aplicación no corresponde a un depósito."))
        if any(
            row.processing_route == "Operativa" and is_historical_date(row.event_date)
            for row in self.rows or []
        ):
            frappe.throw(_("Una aplicación fechada antes de septiembre de 2026 no puede usar la ruta Operativa."))
        selected = {self.historical_period} if self.historical_period else set()
        selected.update(
            row.historical_period for row in self.rows or []
            if row.event_type == "Aplicacion" and row.historical_period
        )
        periods = {
            period.name: period for period in frappe.get_all(
                "CN Reconciliation Period",
                filters={"name": ["in", list(selected)]},
                fields=[
                    "name", "reconciliation_mode", "historical_scope",
                    "historical_application_date", "historical_start_date",
                    "historical_end_date", "employer",
                ],
                limit_page_length=max(len(selected), 20),
            )
        } if selected else {}
        for name in selected:
            if name not in periods:
                frappe.throw(_("El período {0} no existe.").format(name))
            if self.employer and periods[name].employer != self.employer:
                frappe.throw(_("El período {0} pertenece a otra empresa.").format(name))
        for row in self.rows or []:
            if row.event_type != "Aplicacion":
                continue
            period_name = row.historical_period or self.historical_period
            if not period_name:
                continue
            period = periods[period_name]
            if row.processing_route and row.processing_route != period.reconciliation_mode:
                frappe.throw(_("La modalidad de la fila {0} no coincide con el período asignado.").format(row.idx))
            if period.reconciliation_mode != "Historica":
                if is_historical_date(row.event_date):
                    frappe.throw(_("Una aplicación histórica no puede asignarse a un período operativo."))
                row.processing_route = "Operativa"
                continue
            if not historical_scope_contains(
                period.historical_scope, row.event_date,
                period.historical_application_date, period.historical_start_date,
                period.historical_end_date,
            ):
                frappe.throw(_(
                    "La fecha de la aplicación en la fila {0} no pertenece al corte histórico {1}."
                ).format(row.idx, period_name))

    def _validate_manual_rates(self):
        for row in self.rows or []:
            rate = flt(row.manual_fx_rate)
            if rate < 0:
                frappe.throw(_("La fila {0} tiene un tipo de cambio negativo.").format(row.idx))
            if rate and row.fx_basis:
                frappe.throw(
                    _("La fila {0} ya tiene un tipo de cambio documentado en el archivo.").format(row.idx)
                )

    def _validate_duplicate_file(self):
        if not self.file_hash:
            return
        duplicate = frappe.db.get_value(
            self.doctype,
            {
                "name": ["!=", self.name or ""],
                "file_hash": self.file_hash,
                "status": ["!=", "Fallido"],
                **({"bulk_source_hash": self.bulk_source_hash} if getattr(self, "bulk_source_hash", None) else {}),
            },
            "name",
        )
        if not duplicate and not getattr(self, "bulk_source_hash", None):
            duplicate = frappe.db.get_value(self.doctype, {
                "name": ["!=", self.name or ""], "bulk_source_hash": self.file_hash,
                "status": ["!=", "Fallido"],
            }, "name")
        if duplicate:
            frappe.throw(_("Este archivo ya fue importado en {0}.").format(duplicate))

    def recalculate_summary(self):
        self.recalculate_reconciliation_summary()
        rows = list(self.rows or [])
        self.total_usd = sum(flt(row.amount_usd) for row in rows if row.effective)
        self.total_nio = sum(flt(row.amount_nio) for row in rows if row.effective)
        self.total_application_adjustment_usd = money_float(sum_money(row.get("application_adjustment_usd") for row in rows if row.effective and row.event_type == "Aplicacion"))
        self.total_net_applied_usd = money_float(sum_money(net_amount(row) for row in rows if row.effective and row.event_type == "Aplicacion"))
        from credinomina_reconciliation.accounting_client_summary import stored_balance_totals
        totals = stored_balance_totals(self)
        self.application_amount_usd = totals["amount_usd"]
        self.deposit_coverage_usd = totals["deposits_usd"]
        self.complementary_coverage_usd = totals["complementary_usd"]
        self.balance_usd = totals["balance_usd"]

    def recalculate_reconciliation_summary(self):
        """Synchronize the header from stored row results without reconciling money."""
        rows = list(self.rows or [])
        self.row_count = len(rows)
        self.matched_count = sum(
            row.match_status == "Conciliado"
            and (
                row.event_type != "Deposito"
                or flt(row.unallocated_usd) <= CASH_EPSILON
            )
            and (
                row.event_type != "Aplicacion"
                or row.deposit_match_status in SETTLED_APPLICATION_STATUSES
            )
            for row in rows
        )
        self.exception_count = sum(
            row.match_status in {"Ambiguo", "Sin coincidencia"}
            or (
                row.event_type == "Deposito"
                and row.effective
                and flt(row.unallocated_usd) > CASH_EPSILON
            )
            or (
                row.event_type == "Aplicacion"
                and row.effective
                and row.deposit_match_status not in SETTLED_APPLICATION_STATUSES
            )
            for row in rows
        )
        self.ignored_count = sum(row.match_status == "Ignorado" for row in rows)
        if self.status in {"Importado", "Importado con excepciones"}:
            self.status = "Importado con excepciones" if self.exception_count else "Importado"


@frappe.whitelist()
def get_company_portfolio_snapshots(doctype, txt, searchfield, start, page_len, filters):
    """Return readable portfolio cuts that contain rows for the chosen company."""
    filters = frappe.parse_json(filters) if isinstance(filters, str) else (filters or {})
    employer = clean_text(filters.get("employer"))
    if not employer or not frappe.has_permission("CN Credit Portfolio Snapshot", "read"):
        return []
    snapshots = frappe.get_list(
        "CN Credit Portfolio Snapshot",
        filters={"disabled": 0, "status": ["in", ["Importado", "Importado con alertas"]]},
        fields=["name", "cut_month", "report_date"],
        order_by="report_date desc, name desc", limit_page_length=100000,
    )
    names = [item.name for item in snapshots]
    eligible = {
        row.parent for row in frappe.get_all(
            "CN Credit Portfolio Row",
            filters={"parent": ["in", names], "employer": employer},
            fields=["parent"], limit_page_length=100000,
        )
    } if names else set()
    needle = clean_text(txt).casefold()
    matches = [
        item for item in snapshots
        if item.name in eligible
        and (not needle or needle in clean_text(item.name).casefold()
             or needle in clean_text(item.cut_month).casefold()
             or needle in clean_text(item.report_date).casefold())
    ]
    offset, limit = int(start or 0), int(page_len or 20)
    return [[item.name, f"{item.cut_month or ''} · {item.report_date or ''}"]
            for item in matches[offset:offset + limit]]


def _attached_file(document):
    if not document.source_file:
        frappe.throw(_("Adjunte el archivo de origen."))
    file_doc = frappe.get_doc("File", {"file_url": document.source_file,
                                      "attached_to_doctype": document.doctype,
                                      "attached_to_name": document.name})
    if (
        file_doc.attached_to_doctype != document.doctype
        or file_doc.attached_to_name != document.name
    ):
        frappe.throw(_("El archivo debe estar adjunto a esta importacion."))
    content = file_doc.get_content()
    if isinstance(content, str):
        content = content.encode("utf-8")
    return file_doc, content


@frappe.whitelist(methods=["POST"])
def import_source_file(import_name: str, apply_default_period: int = 0):
    # A concurrent change to a complementary item can invalidate MariaDB's
    # snapshot while refresh_rows() takes its locking read. Retry the complete
    # request in a fresh transaction, never just the failed SELECT: earlier
    # steps may already have created linked rows.
    for attempt in range(3):
        try:
            return _import_source_file(import_name, apply_default_period=bool(cint(apply_default_period)))
        except frappe.QueryDeadlockError:
            if attempt == 2:
                raise
            frappe.db.rollback()


def _import_source_file(import_name: str, *, apply_default_period=False):
    document = frappe.get_doc("CN Accounting Import", import_name)
    return _load_source_movements(document, apply_default_period=apply_default_period)


def _load_source_movements(document, *, apply_default_period=False):
    document.check_permission("write")
    if apply_default_period and not document.historical_period:
        frappe.throw(_("Seleccione el período predeterminado antes de aplicarlo a todas las filas."))
    from credinomina_reconciliation.accounting_import_scope import linked_periods
    previous_periods = linked_periods(document)
    if document.bulk_source_hash:
        document._assert_no_closed_period_links(document.rows or [])
    file_doc, content = _attached_file(document)
    if document.bulk_source_hash and not file_doc.file_name.lower().endswith(".csv"):
        frappe.throw(_("Use el CSV individual de esta importación, no el archivo masivo original."))
    file_hash = file_sha256(content)
    try:
        parsed = parse_accounting_movements(file_doc.file_name, content)
        from credinomina_reconciliation.accounting_identity import identify_lines

        parsed = apply_accounting_currency_override(
            parsed,
            document.currency,
            document.manual_fx_rate,
        )
        if document.bulk_source_hash and file_hash != document.file_hash:
            # A changed CSV may alter formatting/company choices, but must not
            # claim a different physical ledger line from the same original.
            from credinomina_reconciliation.accounting_origin_repair import assert_csv_origins
            assert_csv_origins(document, parsed)
        identify_lines(parsed, document.bulk_source_hash or file_hash)
        from credinomina_reconciliation.accounting_cumulative_review import keep_active_rows
        parsed = keep_active_rows(document, parsed)
        if not parsed:
            frappe.throw(_("Las filas de este archivo ya fueron retiradas desde la carga acumulada. Consulte los comentarios de la importación."))
        if not document.employer:
            frappe.throw(_("Seleccione la empresa antes de cargar los movimientos contables."))
        rows_by_snapshot = (_validate_bulk_reimport(document, parsed) if document.bulk_source_hash
                            else {document.portfolio_snapshot: parsed})
        client_index = ClientIndex() if any(row.get("event_type") == "Aplicacion" for row in parsed) else None
        for snapshot, rows in rows_by_snapshot.items():
            enrich_accounting_records(
                rows, snapshot, "" if document.employer == UNIDENTIFIED_EMPLOYER else document.employer,
                client_index=client_index,
            )
        parsed = enrich_source_import_clients(parsed, client_index=client_index)
    except SourceFileError as exc:
        document.status = "Fallido"
        document.notes = str(exc)
        document.save()
        frappe.throw(str(exc), title=_("No se pudo importar la fuente"))

    # Do not reclassify/remove a previously linked application behind the user's back.
    new_application_keys = {row["source_key"] for row in parsed if row["event_type"] == "Aplicacion"}
    removed_applications = [row for row in document.rows or []
                            if row.event_type == "Aplicacion" and row.source_key not in new_application_keys]
    for row, linked_periods in zip(removed_applications, _source_linked_periods_batch(removed_applications)):
        if (linked_periods or flt(row.historical_remitted_usd)
                or row.application_allocation_detail not in (None, "", "[]")
                or _has_application_adjustment_link(row.name)):
            frappe.throw(_("La fila {0} ya tiene vínculos de conciliación. Revise y retire esos vínculos antes de reclasificarla o eliminarla al recargar.").format(row.idx))
    adjustments = [row for row in parsed if row["event_type"] == "Ajuste"]
    if adjustments:
        from credinomina_reconciliation.accounting_review import create_review_items, plan_review_items

        employers = frappe.get_list("CN Employer", fields=["name", "employer_name", "employer_code"], limit_page_length=0)
        attach_employer_aliases(employers)
        review = [dict(row, event_type="Aplicacion") for row in adjustments]
        enrich_accounting_records(review, document.portfolio_snapshot, register_clients=False)
        for row in review:
            row["event_type"] = "Ajuste"
        review = plan_review_items(review, employers, document.employer)
        create_review_items(review, document.source_file, file_hash)
        links = {row["accounting_source_key"]: row["complementary_item"] for row in review}
        for row in adjustments:
            row["complementary_item"] = links[row["accounting_source_key"]]
    from credinomina_reconciliation.accounting_deposits import plan_deposits, create_deposits
    deposits = []
    if any(row.get("accounting_classification") == "Depósito" for row in parsed):
        employers = frappe.get_list("CN Employer", fields=["name", "employer_name", "employer_code"], limit_page_length=0)
        attach_employer_aliases(employers)
        deposits = plan_deposits(parsed, employers, document.employer)
    if deposits:
        create_deposits(deposits, document.source_file, file_hash)
    deposit_links = {row["accounting_source_key"]: row["remittance_allocation"] for row in deposits}
    for row in parsed:
        row["remittance_allocation"] = deposit_links.get(row.get("accounting_source_key"), "")
    from credinomina_reconciliation.accounting_reimport_state import reconciliation_state
    existing_settings = defaultdict(list)
    for row in document.rows or []:
        if row.source_key:
            existing_settings[row.source_key].append(
                (
                    row.name, row.manual_fx_rate,
                    row.historical_period,
                    row.processing_route,
                    row.difference_reason, row.get("difference_notes"),
                    row.as_dict(),
                )
            )
    document.file_hash = file_hash
    document.set("rows", [])
    reassigned_rows = []
    for record in parsed:
        previous = existing_settings[record["source_key"]]
        preserved_name, manual_rate, prior_period, prior_route, difference_reason, difference_notes, previous_state = (
            previous.pop(0) if previous else (None, 0, "", "", "", "", {})
        )
        period = ""
        if record["event_type"] == "Aplicacion" and document.historical_period:
            period = document.historical_period if apply_default_period else prior_period or document.historical_period
            if preserved_name and period != prior_period:
                reassigned_rows.append((len(document.rows) + 1, prior_period))
        restored_row = {
            **record,
            **({"name": preserved_name} if preserved_name else {}),
            "manual_fx_rate": record.get("manual_fx_rate", manual_rate),
            "processing_route": prior_route,
            "difference_reason": difference_reason,
            "difference_notes": difference_notes,
            "historical_period": period,
            "effective": int(record["event_type"] != "Ajuste" and not record.get("remittance_allocation")),
            "match_status": "Pendiente",
            "deposit_match_status": "Pendiente",
        }
        restored_row.update(reconciliation_state(previous_state, restored_row))
        document.append("rows", restored_row)
    document.imported_on = now_datetime()
    document.imported_by = frappe.session.user
    document.status = "Importado"
    document.notes = _("Se importaron {0} filas de {1}.").format(
        len(parsed), file_doc.file_name
    )
    if adjustments:
        document.notes += _(" {0} movimientos no son pagos nuevos: revise sus Partidas complementarias vinculadas; no afectan saldos mientras estén en borrador.").format(len(adjustments))
    if deposits:
        document.notes += _(" {0} depósitos vinculados. Revise sus registros y confirme los borradores; la fila contable no aplica efectivo por separado.").format(len(deposits))
    token = _source_import_refresh.set(True)
    try:
        document.save()
    finally:
        _source_import_refresh.reset(token)
    if reassigned_rows:
        document.add_comment("Comment", _(
            "Recarga de movimientos: período predeterminado {0} aplicado a las filas {1}. "
            "Períodos anteriores: {2}. Se conservaron los identificadores de las aplicaciones y sus ajustes vinculados."
        ).format(document.historical_period, ", ".join(str(idx) for idx, _period in reassigned_rows),
                 ", ".join(sorted({period or _("Sin período") for _idx, period in reassigned_rows}))))
    result = _reconcile_sources(
        document.employer, preserve_deposits=True,
        unassigned_import=document.name if not document.historical_period else None,
        import_name=document.name, previous_periods=previous_periods,
    )
    result["import_name"] = document.name
    result["reassigned_rows"] = len(reassigned_rows)
    result["default_period"] = document.historical_period
    return result


def _validate_bulk_reimport(document, records):
    from credinomina_reconciliation.accounting_batch import group_applications
    from credinomina_reconciliation.accounting_assignments import apply_assignments

    if any(not row.get("_csv_original_row") for row in records):
        frappe.throw(_("El CSV individual debe conservar CN_FILA_ORIGEN; no se recargó la importación."))
    # Resolve across all companies first so a file from another company cannot
    # slip through a company-filtered portfolio lookup.
    enrich_accounting_records(records, document.portfolio_snapshot, register_clients=False)
    employers = frappe.get_all(
        "CN Employer", fields=["name", "employer_name", "employer_code"], limit_page_length=0,
    )
    attach_employer_aliases(employers)
    dated_snapshots = _validate_missing_bulk_credits(document, records, AccountingEmployerResolver(employers))
    apply_assignments(records, employers, {str(row["source_row"]): row["_csv_employer_assignment"]
        for row in records if row.get("_csv_employer_assignment")})
    plan = group_applications(records, employers, document.employer)
    groups = plan["groups"]
    # A single unresolved case may have been manually assigned to a real
    # company during review. Preserve that explicit assignment on CSV reload.
    manual_unknown = len(records) == 1 and len(groups) == 1 and groups[0]["employer"] == UNIDENTIFIED_EMPLOYER
    if (plan["issues"] or plan["excluded"] or len(groups) != 1
            or groups[0]["event_date"] != str(document.bulk_event_date)[:10]
            or (groups[0]["employer"] != document.employer and not manual_unknown)):
        frappe.throw(_("El CSV debe contener únicamente aplicaciones de la empresa {0} y fecha {1}. No se recargó el documento.").format(
            document.employer, document.bulk_event_date,
        ))
    rows_by_snapshot = defaultdict(list)
    for record in records:
        if document.employer != UNIDENTIFIED_EMPLOYER and not record.get("_manual_employer") and not record.get("employer_text") and not record.get("portfolio_employer"):
            record["employer_text"] = document.employer
        rows_by_snapshot[dated_snapshots.get(record["source_row"], document.portfolio_snapshot)].append(record)
    return rows_by_snapshot


def _validate_missing_bulk_credits(document, records, resolver):
    """Check the dated cut when the selected cut omits an already imported credit."""
    if not document.portfolio_snapshot or document.employer == UNIDENTIFIED_EMPLOYER:
        return {}
    from credinomina_reconciliation.accounting_evidence import same_ledger_evidence

    previous_rows = {row.source_row: row for row in document.rows or []
                     if row.event_type == "Aplicacion" and row.portfolio_employer == document.employer}
    missing = []
    for record in records:
        if (record.get("portfolio_validation_status") != "Crédito no encontrado en el corte"
                or resolver.resolve_for_import(record, document.employer) == (document.employer, "")):
            continue
        previous = previous_rows.get(record["source_row"])
        if (previous and record["accounting_source_key"] == previous.accounting_source_key
                and record["source_key"] == previous.source_key
                and clean_text(record.get("employer_text")) == clean_text(previous.employer_text)
                and same_ledger_evidence(record, previous)):
            missing.append(record)
    if not missing:
        return {}

    # An alias can name the payer even when the credit belongs to another
    # company. Require the dated cut to confirm the same company as the saved row.
    candidates = [dict(record) for record in missing]
    enrich_accounting_records(candidates, register_clients=False)
    snapshots = {}
    for record, candidate in zip(missing, candidates):
        snapshot = candidate.get("portfolio_snapshot_used")
        if (snapshot and candidate.get("portfolio_employer") == document.employer
                and resolver.resolve(candidate) == (document.employer, "")):
            record.update(candidate)
            snapshots[record["source_row"]] = snapshot
    return snapshots


@frappe.whitelist(methods=["POST"])
def reconcile_all_sources():
    return _reconcile_sources()


@frappe.whitelist(methods=["POST"])
def reconcile_company_sources(import_name: str):
    document = frappe.get_doc("CN Accounting Import", import_name)
    document.check_permission("write")
    employer = clean_text(document.employer)
    if not employer:
        frappe.throw(_("Seleccione y guarde la empresa antes de conciliar."))
    frappe.get_doc("CN Employer", employer).check_permission("read")
    if not document.historical_period:
        frappe.throw(_("Seleccione y guarde el Período predeterminado de aplicaciones antes de conciliar."))
    return _reconcile_sources(employer, preserve_deposits=True, period_name=document.historical_period)


def _company_imports(imports, employer):
    """Reject inconsistent boundaries before recomputing any persisted balance."""
    periods = {row.name: row for row in frappe.get_all(
        "CN Reconciliation Period", fields=PERIOD_BOUNDARY_FIELDS, limit_page_length=0)}
    period_employers = {name: row.employer for name, row in periods.items()}
    employers = frappe.get_all(
        "CN Employer", fields=["name", "employer_name", "employer_code"], limit_page_length=0,
    )
    attach_employer_aliases(employers)
    employer_resolver = AccountingEmployerResolver(employers)
    selected = []
    for document in imports:
        belongs = document.get("employer") == employer
        related = {period_employers.get(document.historical_period)}
        source_rows = list(document.rows)
        payroll_owners = verified_payroll_owners(((row, document.get("employer")) for row in source_rows), periods)
        applications = [row for row in source_rows if row.event_type != "Deposito"]
        linked = dict(zip((id(row) for row in applications), _source_linked_periods_batch(applications)))
        for row in source_rows:
            related.add(payroll_owners.get(row.get("name")) or row.get("portfolio_employer") or employer_resolver.resolve(row)[0])
            # Deposit allocations can pay authorized beneficiaries. They do not
            # change the company that owns this accounting movement.
            if row.event_type != "Deposito":
                related.update(period_employers.get(name) for name in linked[id(row)])
        related.discard(None)
        related.discard("")
        if (belongs and related - {employer}) or (not belongs and employer in related):
            frappe.throw(_(
                "La importación {0} tiene datos o vínculos de {1} que no coinciden con su empresa. "
                "Revise la empresa y los períodos de esa importación antes de conciliar."
            ).format(document.name, employer))
        if belongs:
            document.check_permission("write")
            selected.append(document)
    return selected


def _reconciliation_feedback(rows):
    """Disjoint totals and actionable reasons for every uncompleted source row."""
    matched = ignored = 0
    matched_rows = []
    pending_rows = []
    reasons = defaultdict(int)
    for row in rows:
        if row.match_status == "Ignorado":
            ignored += 1
            continue
        complete = (
            row.match_status == "Conciliado"
            and (row.event_type != "Deposito" or flt(row.unallocated_usd) <= CASH_EPSILON)
            and (row.event_type != "Aplicacion" or row.deposit_match_status in SETTLED_APPLICATION_STATUSES)
        )
        if complete:
            matched += 1
            if len(matched_rows) < 100:
                matched_rows.append({
                    "import_name": row._source_import, "row": row.source_row or row.idx,
                    "client_name": row.client_name or "", "loan_number": row.loan_number or "",
                    "reason": (_("Aplicación compensada totalmente por ajustes confirmados; sin depósito recibido.")
                               if current_deposit_status(row.deposit_match_status) == "Compensada"
                               else _("Aplicación y depósito conciliados.")
                               if row.event_type == "Aplicacion" else _("Movimiento conciliado.")),
                })
            continue
        row_reasons = []
        if row.match_status != "Conciliado":
            row_reasons.append(clean_text(row.match_reason) or _("Aplicación sin coincidencia; revise su identificación y período."))
        if row.event_type == "Aplicacion" and row.deposit_match_status not in SETTLED_APPLICATION_STATUSES:
            row_reasons.append(clean_text(row.deposit_match_reason) or _("Falta conciliar el depósito de esta aplicación."))
        if row.event_type == "Deposito" and flt(row.unallocated_usd) > CASH_EPSILON:
            row_reasons.append(clean_text(row.allocation_reason) or _("Depósito con saldo sin distribuir."))
        reason = " · ".join(dict.fromkeys(row_reasons)) or _("Revise el estado de la fila.")
        reasons[reason] += 1
        pending_rows.append({
            "import_name": row._source_import, "row": row.source_row or row.idx,
            "client_name": row.client_name or "", "loan_number": row.loan_number or "",
            "reason": reason,
        })
    return {
        "matched": matched, "ignored": ignored, "pending": len(pending_rows),
        "pending_rows": pending_rows[:100],
        "matched_rows": matched_rows,
        "pending_reasons": [{"reason": reason, "count": count}
                            for reason, count in sorted(reasons.items(), key=lambda item: (-item[1], item[0]))],
    }


def _save_reconciled_document(document):
    if document.get("doctype") == "CN Reconciliation Period":
        update_period_totals(document)
    original = document.get("_reconciliation_original_state")
    if original is not None and original == document_state(document):
        return False
    document.save(ignore_permissions=True)
    return True


def _reconcile_sources(employer=None, progress=None, *, preserve_deposits=True, unassigned_import=None,
                       period_name=None, import_name=None, previous_periods=()):
    # Kept as an accepted legacy argument; global refreshes never replay cash.
    # Individual deposit actions own the only supported cash reallocation path.
    preserve_deposits = True
    if not frappe.has_permission("CN Accounting Import", "write"):
        frappe.throw(_("No tiene permiso para conciliar importaciones."))

    report = progress or (lambda percent, message: None)
    report(5, _("Validando empresas y cargando movimientos relacionados…"))
    from credinomina_reconciliation.paying_employers import reconciliation_companies
    companies = reconciliation_companies(employer) if employer else []
    scoped_period = None
    scoped_import = None
    import_periods, fixed_rows = [], []
    if import_name and period_name:
        frappe.throw(_("Seleccione una importación o un período para conciliar."))
    if period_name:
        scoped_period = frappe.get_doc("CN Reconciliation Period", period_name)
        scoped_period.check_permission("write")
        if scoped_period.employer != employer:
            frappe.throw(_("El período predeterminado pertenece a otra empresa."))
        if scoped_period.status == "Cerrado":
            frappe.throw(_("Reabra el período predeterminado antes de conciliarlo."))
        preserve_deposits = True
    from credinomina_reconciliation.deposit_reconciliation import lock_cash_pool
    lock_cash_pool(companies or frappe.get_all("CN Employer", pluck="name", limit_page_length=0))
    if import_name:
        from credinomina_reconciliation.accounting_import_scope import load_context
        scoped_import, import_periods, fixed_rows = load_context(import_name, employer, companies, previous_periods)
        imports = [scoped_import]
        preserve_deposits = True
    elif scoped_period:
        from credinomina_reconciliation.accounting_period_scope import load_imports, selected_rows
        imports = load_imports(scoped_period)
    elif employer:
        imports = load_scoped_imports(companies)
    else:
        import_names = frappe.get_all(
            "CN Accounting Import",
            filters={"status": ["in", ["Importado", "Importado con excepciones"]]},
            order_by="creation asc", pluck="name", limit_page_length=0,
        )
        imports = [frappe.get_doc("CN Accounting Import", name) for name in import_names]
    if not preserve_deposits:
        from credinomina_reconciliation.manual_complementary_policy import assert_no_legacy_tolerance
        assert_no_legacy_tolerance({"employer": ["in", companies]} if companies else {})
    for document in imports:
        document._reconciliation_original_state = document_state(document)
    original_source_rows = [
        row.as_dict() for document in imports for row in document.rows
    ]
    all_rows = []
    for document in imports:
        for row in (selected_rows(document, period_name) if scoped_period else document.rows):
            row._source_import = document.name
            row._source_employer = document.employer
            row._historical_backfill = (
                row.processing_route == "Historica"
                or (
                    row.processing_route != "Operativa"
                    and bool(document.historical_backfill or document.historical_period)
                )
            )
            row.effective = 1
            row.match_status = "Pendiente"
            row.match_reason = ""
            row.collection_period = ""
            row.collection_row_id = ""
            row.application_allocation_detail = "[]"
            row.deposit_match_status = "Pendiente"
            row.deposit_match_reason = ""
            row.fx_variance_usd = 0
            row.rounding_adjustment_usd = 0
            row.complementary_usd = 0
            row.rounding_movement_detail = "[]"
            row.allocated_usd = 0
            row.unallocated_usd = 0
            row.justified_surplus_usd = 0
            row.unclassified_usd = 0
            row.allocation_reason = ""
            row.allocation_detail = "[]"
            row.inherited_exception_comment = ""
            row.historical_remitted_usd = 0
            row.historical_balance_usd = 0
            row.historical_detail = "[]"
            row.historical_application_id = (
                row.name if row.event_type == "Aplicacion" and row.historical_period
                else ""
            )
            if row.event_type == "Aplicacion" and not row.historical_period:
                row.historical_period = document.historical_period or ""
                if row.historical_period:
                    row.historical_application_id = row.name
            all_rows.append(row)

    _deduplicate_applications(all_rows)
    rows_by_employer = defaultdict(list)
    for row in all_rows:
        rows_by_employer[row._source_employer or ""].append(row)
    for source_employer, company_rows in sorted(rows_by_employer.items()):
        refresh_rows(company_rows, employer=source_employer or None)
    changed_rows = list(all_rows)
    all_rows.extend(fixed_rows)
    scope_filter = ["in", companies] if len(companies) > 1 else employer
    periods = (import_periods if scoped_import else [scoped_period] if scoped_period
               else _load_open_periods(scope_filter) if employer else _load_open_periods())
    for period in periods:
        period._reconciliation_original_state = document_state(period)
    company_filters = {"employer": employer if scoped_period else scope_filter} if employer else {}
    closed_operative_state = {
        period.name: _operative_period_state(period)
        for period in periods
        if period.reconciliation_mode != "Historica" and period.status == "Cerrado"
    }
    collection_rows = [row for period in periods for row in period.collection_rows]
    complementary_items = frappe.get_all(
        "CN Complementary Item",
        filters={"docstatus": 1, "origin_deposit": ["is", "not set"], "category": ["not in", [COMPANY_CREDIT, CLIENT_CREDIT, TOLERANCE_CATEGORY, APPLICATION_ADJUSTMENT, "Compensación entre partidas", "Vinculado a depósito"]], **company_filters},
        fields=[
            "name", "reference", "amount_usd", "compensated_usd", "employer", "period",
            "client_number", "loan_number", "legacy_installment_number as installment_number",
            "generic_distribution", "receivable_origin", "category", "subcategory_effect", "docstatus", "accounting_source_key",
        ],
    )
    if scoped_period or scoped_import:
        active_periods = {period.name for period in periods}
        complementary_items = [item for item in complementary_items if not item.period or item.period in active_periods]
    complementary_by_target = _allocate_complementary_items(
        complementary_items, periods, scoped=bool(scoped_period or scoped_import)
    )
    if scoped_period or scoped_import:
        from credinomina_reconciliation.accounting_period_scope import related_cash
        manual_allocations = related_cash(periods, all_rows, complementary_items)
    else:
        manual_allocations = frappe.get_all(
            "CN Remittance Allocation",
            filters={"docstatus": 1, "consolidated_deposit": ["is", "not set"], **company_filters},
            fields=[
                "name", "deposit_reference", "deposit_voucher", "reconciliation_identity",
                "amount_usd", "result", "employer", "deposit_date",
                "deposit_currency", "deposit_amount", "fx_rate", "notes",
                "allocated_usd", "unallocated_usd", "justified_surplus_usd", "unclassified_usd",
                "allocation_detail",
                "support_file", "detail_file", "detail_source_file", "detail_hash",
                "detail_status", "detail_total_usd", "detail_count", "apply_fifo", "allow_manual_other_periods",
            ],
            order_by="creation asc",
        )
    from credinomina_reconciliation.reclassification_distribution import load_cash_claims
    complementary_items.extend(load_cash_claims([row.name for row in manual_allocations]))
    closed_operative_links = _operative_links(
        periods, original_source_rows, manual_allocations, complementary_items,
        closed_operative_state,
    )
    surplus_items = frappe.get_all(
        "CN Complementary Item",
        filters={"docstatus": 1, "category": ["in", [COMPANY_CREDIT, CLIENT_CREDIT]], **company_filters},
        fields=[
            "name", "period", "registered_deposit", "reference as deposit_reference", "deposit_voucher",
            "amount_usd", "result", "employer", "category", "credit_detail_row", "credit_client", "client_number", "client_name",
        ],
        order_by="creation asc",
    )
    from credinomina_reconciliation.reclassification_distribution import load_deposit_credits
    surplus_items.extend(load_deposit_credits([row.name for row in manual_allocations]))
    deposit_pairs, registered_ids = _registered_deposit_pairs(all_rows, manual_allocations)
    report(30, _("Conciliando aplicaciones de pago…"))
    # Reloading with an empty parent period explicitly removes row assignments.
    # Recompute the old periods' balances without immediately matching these
    # applications back to payroll. They require an explicit period assignment.
    from credinomina_reconciliation.application_link_preservation import preserve as preserve_application_links
    linked_rows = preserve_application_links(changed_rows, original_source_rows, collection_rows,
                                            exclude_import=unassigned_import)
    linked_names = {row.name for row in linked_rows}
    matchable_rows = [row for row in changed_rows if row._source_import != unassigned_import and row.name not in linked_names]
    _match_applications(
        matchable_rows, collection_rows, deposit_pairs, complementary_by_target, periods,
        **({"fixed_sources": [*fixed_rows, *linked_rows]} if fixed_rows or linked_rows else {}),
    )
    for row in all_rows:
        if row._source_import == unassigned_import and row.event_type == "Aplicacion" and row.effective:
            row.match_status = "Sin coincidencia"
            row.match_reason = _("Movimientos recargados sin período asignado. Seleccione el período predeterminado y use Conciliar período predeterminado para vincularlos nuevamente.")
    if preserve_deposits:
        report(50, _("Conservando las distribuciones de depósitos ya registradas…"))
        from credinomina_reconciliation.deposit_reconciliation import stored_cash_context
        evidence_periods = periods
        if scoped_period or scoped_import:
            from credinomina_reconciliation.accounting_period_scope import cash_evidence_periods
            evidence_periods = cash_evidence_periods(periods, manual_allocations)
        stored = stored_cash_context(manual_allocations, evidence_periods, deposit_pairs)
        # Build application/complement context without passing any deposits to
        # the matcher. Stored cash is evidence, never a new allocation request.
        allocation = _distribute_deposits(
            periods, all_rows, [], complementary_items, complementary_by_target, [], {},
        )
        allocation["allocations"] = stored["allocations"]
        allocation["rounding_movements"] = stored["rounding_movements"]
        allocation["deposit_meta"] = stored["deposit_meta"]
        allocation["balance_registered_ids"] = stored["registered_ids"]
        rounding_by_application = defaultdict(list)
        for item in stored["rounding_movements"]:
            rounding_by_application[item.get("application_id")].append({
                "movimiento": item["name"], "diferencia_usd": item["signed_amount_usd"], "periodo": item["period"],
            })
        for row in all_rows:
            related = rounding_by_application[row.name]
            row.rounding_adjustment_usd = money_float(sum_money(item["diferencia_usd"] for item in related))
            row.rounding_movement_detail = json.dumps(related, ensure_ascii=False)
    else:
        report(50, _("Distribuyendo depósitos y revisando sus detalles…"))
        allocation = _distribute_deposits(
            periods, all_rows, deposit_pairs, complementary_items,
            complementary_by_target, manual_allocations, registered_ids,
        )
    report(75, _("Actualizando saldos y verificando períodos cerrados…"))
    if not preserve_deposits:
        _sync_rounding_movements(allocation["rounding_movements"], allocation, all_rows, employer=scope_filter)
        _classify_surplus(allocation, surplus_items)
    _rebuild_historical_balances(periods, all_rows, allocation)
    status_source_ids = None
    if scoped_import:
        status_source_ids = {row.name for row in changed_rows}
    elif scoped_period:
        status_source_ids = {row.name for row in all_rows if scoped_period.reconciliation_mode != "Historica"}
    _rebuild_period_balances(
        [period for period in periods if period.reconciliation_mode != "Historica"],
        all_rows, deposit_pairs, allocation,
        closed_operative_state, closed_operative_links, complementary_items,
        status_source_ids=status_source_ids,
    )
    from credinomina_reconciliation.application_adjustments import mark_mixed_settlements
    mark_mixed_settlements(all_rows, collection_rows)
    for row in all_rows:
        if row.event_type == "Aplicacion" and row.effective and row.application_adjustment_usd and net_amount(row) == 0:
            row.match_status = "Conciliado"
            row.deposit_match_status = "Compensada"
            row.deposit_match_reason = _("Aplicación compensada totalmente por ajustes confirmados; no es un depósito recibido.")
    if not preserve_deposits:
        _sync_registered_deposit_detail(allocation)

    report(90, _("Guardando únicamente las importaciones modificadas…"))
    saved_imports = 0
    for document in imports:
        document.recalculate_summary()
        document.status = (
            "Importado con excepciones" if document.exception_count else "Importado"
        )
        # The closed-period snapshot was checked above. Only this internal
        # recomputation may refresh the derived child fields after closure.
        token = _source_reconcile_verified.set(True)
        try:
            saved_imports += int(_save_reconciled_document(document))
        finally:
            _source_reconcile_verified.reset(token)

    from credinomina_reconciliation.immaterial_differences import classify_document
    processed_ids = {row.name for row in changed_rows}
    for document in imports:
        classify_document(document, row_names=processed_ids)
    for period in periods:
        classify_document(period)
    if not preserve_deposits:
        for name in allocation["registered_ids"]:
            classify_document(frappe.get_doc("CN Remittance Allocation", name))

    # Related applications were balance evidence, not processed source rows.
    all_rows = changed_rows
    return {
        "imports": len(imports),
        "preserved_deposits": len(manual_allocations) if preserve_deposits else 0,
        "saved_imports": saved_imports,
        "rows": len(all_rows),
        "employer": employer,
        "period": period_name,
        "reconciled_employers": companies,
        "matched": sum(
            row.match_status == "Conciliado"
            and (
                row.event_type != "Deposito"
                or flt(row.unallocated_usd) <= CASH_EPSILON
            )
            and (
                row.event_type != "Aplicacion"
                or row.deposit_match_status in SETTLED_APPLICATION_STATUSES
            )
            for row in all_rows
        ),
        "exceptions": sum(
            row.match_status in {"Ambiguo", "Sin coincidencia"}
            or (
                row.event_type == "Deposito"
                and row.effective
                and flt(row.unallocated_usd) > CASH_EPSILON
            )
            or (
                row.event_type == "Aplicacion"
                and row.effective
                and row.deposit_match_status not in SETTLED_APPLICATION_STATUSES
            )
            for row in all_rows
        ),
        "ignored": sum(row.match_status == "Ignorado" for row in all_rows),
        **(_reconciliation_feedback(all_rows) if employer else {}),
    }


def _deduplicate_applications(rows):
    # Equal amounts/vouchers are not duplicate evidence. All physical payment
    # lines remain effective; only mirrors of non-payment documents are excluded.
    for row in rows:
        if row.get("remittance_allocation"):
            row.effective = 0
            row.match_status = "Ignorado"
            row.match_reason = _("Depósito registrado en {0}; confirme y concilie desde Distribución de Depósito.").format(row.remittance_allocation)
        if row.event_type == "Ajuste":
            row.effective = 0
            row.match_status = "Ignorado"
            row.match_reason = _(
                "Las dispensas y ajustes no son pagos en efectivo y se revisan por separado."
            )
            if row.get("complementary_item"):
                row.match_reason = _("{0}. Revisar partida {1}; no se contabiliza como aplicación de pago.").format(
                    row.get("classification_reason") or "Movimiento no conciliatorio", row.complementary_item)


def _load_open_periods(employer=None):
    names = frappe.get_all(
        "CN Reconciliation Period",
        filters={"employer": employer} if employer else {},
        order_by="payroll_month asc",
        pluck="name",
    )
    return [frappe.get_doc("CN Reconciliation Period", name) for name in names]


def _prepared_collection(period):
    return bool(period and period.get("prepared_deposit") and period.get("application_basis") == COLLECTION)


def _cash_basis_amount(row, period, currency="USD"):
    # Compatibility for existing internal callers: never read legacy deductions.
    return flt(row.get("applied_usd" if currency == "USD" else "applied_nio"))


def _deducted_amount(row, currency):
    if currency == "USD":
        direct = flt(row.deducted_usd)
        if direct > AMOUNT_TOLERANCE:
            return direct
        if flt(row.deducted_nio) and flt(row.expected_nio) and flt(row.expected_usd):
            return money_float(
                decimal_value(row.expected_usd) * decimal_value(row.deducted_nio)
                / decimal_value(row.expected_nio)
            )
    if currency == "NIO":
        direct = flt(row.deducted_nio)
        if direct > AMOUNT_TOLERANCE:
            return direct
        if flt(row.deducted_usd) and flt(row.expected_usd) and flt(row.expected_nio):
            return money_float(
                decimal_value(row.expected_nio) * decimal_value(row.deducted_usd)
                / decimal_value(row.expected_usd)
            )
    return 0


def _allocate_complementary_items(items, periods, *, scoped=False):
    """An optional customer allocation must identify exactly one collection row."""
    from credinomina_reconciliation.provisional_adjustments import explicit_complement_rows
    explicit = explicit_complement_rows(periods)
    rows_by_employer = {}
    row_ids = {row.name for period in periods for row in period.collection_rows}
    allocations = defaultdict(list)
    for item in items:
        if item.get('origin_deposit') or item.get('category') == 'Vinculado a depósito':
            continue
        if explicit.get(item.name) in row_ids:
            allocations[(explicit[item.name], clean_text(item.reference))].append(item)
            continue
        if item.get("generic_distribution") or not item.loan_number:
            continue
        candidates = [
            row
            for period in periods
            for row in period.collection_rows
            if complementary_matches_collection(
                item,
                {**row.as_dict(), "employer": period.employer},
                item.reference,
            )
        ]
        if len(candidates) == 1:
            if scoped and not item.get("period"):
                # Selecting one period must not make a recurring loan unique.
                from credinomina_reconciliation.accounting_period_scope import complementary_period
                if complementary_period(item, rows_by_employer=rows_by_employer) != candidates[0].parent:
                    continue
            allocations[(candidates[0].name, clean_text(item.reference))].append(item)
    return allocations


def _application_allocations(source):
    """Read the auditable USD split, including pre-upgrade single-row links."""
    detail = json.loads(source.application_allocation_detail or "[]")
    if detail:
        return detail
    if source.collection_row_id:
        return [{"collection_row_id": source.collection_row_id,
                 "amount_usd": net_amount(source)}]
    return []


def _match_applications(source_rows, collection_rows, deposit_pairs, complementary_by_target, periods, fixed_sources=()):
    """Direct period assignment funds core applications independently of payroll.

    Keep the legacy storage/claim identifiers for existing cash links. Operative
    assignments also run the first-stage matcher, restricted to their own period.
    Payroll matching never replaces their application-level cash destination.
    """
    period_by_name = {period.name: period for period in periods}
    direct = []
    for source in source_rows:
        period = period_by_name.get(source.historical_period)
        if source.event_type == "Aplicacion" and period and period.reconciliation_mode == "Operativa":
            direct.append((source, source.historical_period, source.get("_historical_backfill")))
            source._assigned_operating_period = source.historical_period
            source.historical_period = ""
            source._historical_backfill = False
    try:
        _match_applications_by_basis(source_rows, collection_rows, deposit_pairs, complementary_by_target, periods, fixed_sources)
    finally:
        for source, period_name, backfill in direct:
            source.historical_period = period_name
            source._historical_backfill = backfill
            source._assigned_operating_period = None
    for source, period_name, _backfill in direct:
        if source.effective and source.currency == "USD" and not is_historical_date(source.event_date):
            first_stage_reason = source.match_reason
            first_stage_linked = bool(source.collection_row_id or json.loads(source.application_allocation_detail or "[]"))
            source.collection_period = period_name
            source.match_status = "Conciliado"
            source.match_reason = _("Aplicación asignada al período operativo {0}. La conciliación con depósitos es independiente del control de la primera conciliación.").format(period_name)
            source.match_reason += " " + (_("Primera conciliación: {0}") if first_stage_linked
                                          else _("Primera conciliación pendiente: {0}")).format(first_stage_reason)


def _match_applications_by_basis(
    source_rows, collection_rows, deposit_pairs, complementary_by_target, periods,
    fixed_sources=(),
):
    has_operating_application = any(
        source.event_type == "Aplicacion" and source.effective
        and source.get("_assigned_operating_period") for source in source_rows
    )
    clients = (load_client_index(employers={period.employer for period in periods if period.employer})
               if has_operating_application else [])
    clients_by_name = {client["name"]: client for client in clients}
    operating_collections = collection_rows if has_operating_application else ()
    aliases_by_target = {
        row.name: (clients_by_name.get(row.get("client")) or {}).get("client_aliases", ())
        for row in operating_collections
    }
    collection_values = {row.name: row.as_dict() for row in operating_collections}
    collection_candidates = CollectionCandidateIndex(operating_collections, aliases_by_target)
    client_candidates = None
    historical_periods = {
        period.name: period for period in periods
        if period.reconciliation_mode == "Historica"
    }
    period_by_name = {period.name: period for period in periods}
    known_employers = frappe.get_all(
        "CN Employer", fields=["name", "employer_name", "employer_code"],
        limit_page_length=100000,
    ) if has_operating_application else []
    attach_employer_aliases(known_employers)
    employer_resolver = AccountingEmployerResolver(known_employers)
    pairs_by_reference = defaultdict(list)
    for account, bank in deposit_pairs:
        pairs_by_reference[clean_text(account.reference)].append((account, bank))
    applied_by_target = defaultdict(float)
    # Scoped adjustment cancellation reserves other applications' existing
    # splits; it must not rematch or displace those applications.
    for fixed in fixed_sources:
        if fixed.event_type == "Aplicacion" and fixed.effective and fixed.match_status in LINKED_APPLICATION_STATUSES:
            for link in _application_allocations(fixed):
                applied_by_target[link["collection_row_id"]] += flt(link["amount_usd"])
    for source in source_rows:
        if source.event_type != "Aplicacion" or not source.effective:
            continue
        source.quality_basis = ""
        source.quality_status = ""
        if source.get("_source_employer") == UNIDENTIFIED_EMPLOYER:
            source.match_status = "Sin coincidencia"
            source.match_reason = _("Empresa pendiente de identificar. Corrija la empresa de esta importación antes de conciliar.")
            continue
        if source.get("application_adjustment_usd") and net_amount(source) == 0 and not source.historical_period:
            source.match_status = "Conciliado"
            source.match_reason = _("Aplicación compensada totalmente por ajustes confirmados.")
            continue
        if source.currency != "USD":
            source.match_status = "Sin coincidencia"
            source.match_reason = _(
                "Las aplicaciones del core deben expresarse en US$. Revise la moneda de esta fila."
            )
            continue
        if source.historical_period:
            period = historical_periods.get(source.historical_period)
            if not period:
                source.match_status = "Sin coincidencia"
                source.match_reason = _("Asigne un período histórico válido a la aplicación.")
                continue
            if not historical_scope_contains(
                period.historical_scope, source.event_date,
                period.historical_application_date, period.historical_start_date,
                period.historical_end_date,
            ):
                source.match_status = "Sin coincidencia"
                source.match_reason = _("La fecha de aplicación no pertenece al corte histórico elegido.")
                continue
            source.match_status = "Conciliado"
            source.match_reason = _(
                "Aplicación histórica asignada a {0}; se conciliará directamente con depósitos."
            ).format(period.name)
            source.collection_period = period.name
            continue
        if source._historical_backfill or is_historical_date(source.event_date):
            source.match_status = "Sin coincidencia"
            source.match_reason = _(
                "Aplicación del histórico: asigne el período de empresa y mes; no se compara con cobranza operativa."
            )
            continue
        if not source.get("_assigned_operating_period"):
            source.match_status = "Sin coincidencia"
            source.match_reason = _(
                "Aplicación sin período operativo asignado. Seleccione el período de la aplicación o el período predeterminado de su importación antes de conciliar contra cobranza."
            )
            continue
        source_employer, _employer_issue = employer_resolver.resolve(source)
        if not source_employer and employer_resolver.resolve_for_import(source)[0] == UNIDENTIFIED_EMPLOYER:
            source_employer = source.get("_source_employer") or ""
        if not source_employer and not any((
            source.loan_number, source.client_number, source.national_id,
        )):
            source.match_status = "Sin coincidencia"
            source.match_reason = _(
                "Falta identificar la empresa para conciliar por nombre o número de empleado."
            )
            continue
        if not any((source.loan_number, source.client_number, source.employee_number, source.national_id)):
            if client_candidates is None:
                client_candidates = ClientIdentityIndex(clients)
            _client, identity_reason = choose_client(source.as_dict(), client_candidates, source_employer)
            if identity_reason.startswith("Nombre ambiguo"):
                source.match_status = "Ambiguo"
                source.match_reason = _(
                    "El nombre corresponde a varios clientes; indique un identificador o corrija sus alias."
                )
                continue
        reference_pairs = pairs_by_reference.get(clean_text(source.reference)) or []
        payment_rate = None
        if len(reference_pairs) == 1:
            account, bank = reference_pairs[0]
            payment_rate = documented_rate(account.as_dict()) or documented_rate(
                bank.as_dict()
            )
        candidates = []
        pair_candidates = []
        quality_candidates = []
        application_values = source.as_dict()
        identity_candidates = []
        for target in collection_candidates.candidates(source._assigned_operating_period, application_values):
            target_period = period_by_name.get(target.parent)
            basis = COLLECTION
            if source_employer and (
                not target_period or target_period.employer != source_employer
            ) and not (
                source.get("portfolio_employer") == source_employer
                and verified_payroll_match(source, target, target_period, source.get("_source_employer"))
            ):
                continue
            if not application_matches_collection(
                application_values, collection_values[target.name],
                aliases_by_target[target.name],
            ):
                continue
            if source.installment_number and canonical_identifier(
                target.installment_number
            ) != canonical_identifier(source.installment_number):
                continue
            identity_candidates.append(target)
        # A payroll number is not necessarily the accounting journal reference.
        # Prefer compatible references; otherwise use a unique credit only in
        # the explicitly assigned period. Identity/instalment guards above still
        # apply, and capacity must not choose between repeated loan quotas.
        reference_candidates = [target for target in identity_candidates
                                if not target.application_reference
                                or clean_text(target.application_reference) == clean_text(source.reference)]
        matched_by_credit = bool(not reference_candidates and len(identity_candidates) == 1
                                 and source.get("_assigned_operating_period") and source.loan_number)
        for target in (identity_candidates if matched_by_credit else reference_candidates):
            target_period = period_by_name.get(target.parent)
            basis = COLLECTION
            # Explicit credit + reference can identify an over-application for
            # quality review. It is not cash coverage and grants no extra claim
            # capacity until a real complementary adjustment is confirmed.
            if (source_employer
                and (len(identity_candidates) == 1 or matched_by_credit or (target.application_reference
                     and clean_text(target.application_reference) == clean_text(source.reference)))
                and target_period and target_period.reconciliation_mode != "Historica"):
                quality_candidates.append(target)
            detail_pending = True
            direct_capacity = max(flt(target.expected_usd), 0)
            converted_capacity = 0
            converted_match = False
            available = max(direct_capacity, converted_capacity) - applied_by_target[target.name]
            if available > AMOUNT_TOLERANCE:
                target_period = period_by_name.get(target.parent)
                if target_period and target_period.reconciliation_mode != "Historica":
                    pair_candidates.append({
                        "target": target,
                        "available_usd": money_float(available),
                        "cycle": target_period.collection_cycle,
                        "employer": target_period.employer,
                        "month": str(target_period.payroll_month)[:7],
                        "detail_pending": detail_pending,
                        "converted_match": converted_match,
                    })
            if net_amount(source) > available + AMOUNT_TOLERANCE:
                continue
            exact = same_amount(net_amount(source), available)
            candidates.append((target, converted_match, exact, detail_pending))
        confirmed_candidates = [candidate for candidate in candidates if not candidate[3]]
        if confirmed_candidates:
            candidates = confirmed_candidates
        exact_candidates = [candidate for candidate in candidates if candidate[2]]
        # Collection is the sole quality basis now. A unique exact amount among
        # already identity-matched quotas no longer requires employer deductions.
        # Repeated exact amounts remain ambiguous; no cash is created here.
        if len(candidates) > 1 and len(exact_candidates) == 1:
            candidates = exact_candidates
        if len(candidates) == 1:
            target, converted_match, _exact, detail_pending = candidates[0]
            applied_by_target[target.name] += net_amount(source)
            source.match_status = "Conciliado"
            if converted_match:
                source.match_reason = _(
                    "Aplicacion parcial o total en US$ enlazada a la deduccion en C$ con tasa documentada de {0} C$ por US$."
                ).format(payment_rate)
            elif detail_pending:
                source.match_reason = _(
                    "Aplicación enlazada de forma única a la cobranza."
                )
            else:
                source.match_reason = _(
                    "Aplicacion parcial o total enlazada por credito y referencia cuando fue informada; no excede la deduccion disponible."
                )
            if detail_pending:
                source.match_reason += " " + _(
                    "Control contra la cobranza seleccionada. Este vínculo no acredita un depósito."
                )
            if matched_by_credit:
                source.match_reason += " " + _(
                    "Cruce único por crédito en el período asignado; la referencia de cobranza {0} y la referencia contable {1} se conservan separadas."
                ).format(target.application_reference, source.reference or "—")
            source.collection_period = target.parent
            source.collection_row_id = target.name
            source.application_allocation_detail = json.dumps([{
                "collection_row_id": target.name,
                "period": target.parent,
                "amount_usd": net_amount(source),
            }], ensure_ascii=False)
        elif not candidates and (
            pair := unique_full_quincena_pair(pair_candidates, net_amount(source))
        ):
            detail = []
            for candidate in pair:
                target = candidate["target"]
                amount = candidate["available_usd"]
                applied_by_target[target.name] += amount
                detail.append({
                    "collection_row_id": target.name,
                    "period": target.parent,
                    "amount_usd": amount,
                })
            source.match_status = "Conciliado"
            source.match_reason = _(
                "Una aplicacion del core cubre las dos quincenas del mismo credito, empresa y mes; reparto completo por saldos disponibles."
            )
            if any(candidate["detail_pending"] for candidate in pair):
                source.match_reason += " " + _(
                    "Control contra la cobranza seleccionada. Este vínculo no acredita un depósito."
                )
            if any(candidate["converted_match"] for candidate in pair):
                source.match_reason += " " + _(
                    "Conversion con tasa documentada de {0} C$ por US$."
                ).format(payment_rate)
            source.collection_period = detail[0]["period"]
            source.application_allocation_detail = json.dumps(detail, ensure_ascii=False)
        elif not candidates and len(quality_candidates) == 1:
            target = quality_candidates[0]
            applied_by_target[target.name] += net_amount(source)
            source.match_status = "Conciliado"
            source.match_reason = (_("Aplicación identificada de forma única por crédito en el período asignado; excede la base. Revise la diferencia en el control de aplicación. No acredita un depósito.")
                                   if matched_by_credit else _("Aplicación identificada de forma única en la cobranza; excede la base. Revise la diferencia en el control de aplicación. No acredita un depósito."))
            source.collection_period, source.collection_row_id = target.parent, target.name
            source.application_allocation_detail = json.dumps([{
                "collection_row_id": target.name, "period": target.parent, "amount_usd": net_amount(source),
            }], ensure_ascii=False)
        elif len(candidates) > 1:
            source.match_status = "Ambiguo"
            source.match_reason = _(
                "Mas de una cuota podria recibir esta aplicacion parcial."
            )
        else:
            source.match_status = "Sin coincidencia"
            source.match_reason = (_("Las referencias de cobranza y contabilidad no coinciden. Para cruzar por crédito, asigne el período y asegúrese de que exista una única cuota compatible por cliente y crédito.")
                                  if identity_candidates and not reference_candidates and not matched_by_credit else _(
                "No existe una cobranza identificada con capacidad disponible para este credito e importe."
            ))


def _registered_deposit_pairs(rows, allocations):
    """Use registered deposits as cash evidence."""
    from credinomina_reconciliation.deposit_accounting_sources import is_linked_origin
    registered = [item for item in allocations if not is_linked_origin(item)]
    if not registered:
        return [], {}
    accounting = [
        row for row in rows
        if row.event_type == "Deposito" and row.effective
    ]
    accounting_by_voucher = defaultdict(list)
    for row in accounting:
        accounting_by_voucher[clean_text(row.voucher)].append(row)
    used_account_ids = set()
    pairs = []
    deposit_ids = {}
    for item in registered:
        fx_basis = remittance_fx_basis(item) if item.deposit_currency == "NIO" else "Moneda original USD"
        registered_row = _RegisteredDeposit(
            name=item.name,
            reconciliation_identity=getattr(item, "reconciliation_identity", None) or item.name,
            reference=clean_text(item.deposit_reference),
            voucher=clean_text(item.deposit_voucher),
            event_date=item.deposit_date,
            currency=item.deposit_currency,
            amount=flt(item.deposit_amount),
            equivalent_currency="USD",
            equivalent_amount=flt(item.amount_usd),
            fx_basis=fx_basis,
            fx_rate=flt(item.fx_rate),
            manual_fx_rate=flt(item.fx_rate),
            employer_text=item.employer,
            effective=1,
            allocated_usd=0,
            unallocated_usd=0,
            justified_surplus_usd=0,
            unclassified_usd=0,
            allocation_reason="",
            allocation_detail="[]",
        )
        candidate_pool = (accounting_by_voucher[clean_text(item.deposit_voucher)]
                          if item.deposit_voucher else accounting)
        candidates = [
            account for account in candidate_pool
            if account.name not in used_account_ids
            and deposit_pair_result(account.as_dict(), registered_row.as_dict())[0]
        ]
        candidates = narrow_deposit_candidates_by_date(registered_row, candidates)
        if len(candidates) == 1:
            account = candidates[0]
            used_account_ids.add(account.name)
            account.match_status = "Conciliado"
            account.match_reason = _("Movimiento contable cotejado con el depósito registrado.")
            pairs.append((registered_row, account))
            deposit_ids[item.name] = item.name
        else:
            # A real deposit may arrive after the core application and need not
            # have an imported accounting deposit row at registration time.
            pairs.append((registered_row, registered_row))
            deposit_ids[item.name] = item.name
    return pairs, deposit_ids


def _prepare_remittance_details(
    remittances, registered_ids, deposits, claims, prior_instructions,
    tolerance_by_employer, client_catalog=None,
):
    """Reserve a deposit for its client detail instead of guessing a split."""
    from credinomina_reconciliation.remittance_detail import DetailClaimIndex, manual_detail_targets
    from credinomina_reconciliation.deposit_difference import is_difference, prepare
    from credinomina_reconciliation.remittance_periods import attach_periods, selected_periods
    from credinomina_reconciliation.paying_employers import allowed_employers, load_payer_map
    # The company engine uses lightweight parent records; the individual engine
    # supplies a complete Document. Load selected periods in one batched query.
    attach_periods(remittances)
    by_deposit = {deposit["id"]: deposit for deposit in deposits}
    payer_map = load_payer_map()
    allowed_by_remittance = {
        item.name: sorted(allowed_employers(item.employer, payer_map))
        for item in remittances
    }
    names = [item.name for item in remittances]
    from credinomina_reconciliation.client_credit import load_credits
    client_credits = load_credits(names)
    credits_by_row = defaultdict(list)
    for credit in client_credits:
        if credit.credit_detail_row:
            credits_by_row[credit.credit_detail_row].append(credit)
    detail_rows = frappe.get_all(
        "CN Remittance Detail",
        filters={"parent": ["in", names]},
        fields=[
            "name", "parent", "employer", "source_row", "row_key", "client", "identity_reason", "client_name", "client_number", "employee_number",
            "national_id", "loan_number", "installment_number",
            "application_reference", "deducted_usd", "deducted_nio",
            "amount_usd", "linked_usd", "pending_usd", "client_credit_usd", "company_credit_usd",
            "match_status", "match_reason", "matched_targets", "matched_targets_summary",
            "row_kind", "difference_amount_usd", "difference_basis", "difference_core_item",
            "difference_core_pending_usd", "difference_core_status",
            "difference_reason", "difference_notes",
            "manual_reconciliation_required", "manual_client_override",
        ],
        order_by="parent asc, idx asc", limit_page_length=100000,
    ) if names else []
    rows_by_parent = defaultdict(list)
    # Identity resolution below mutates the working rows before they are saved.
    stored_rows = {row.name: dict(row) for row in detail_rows}
    for row in detail_rows:
        rows_by_parent[row.parent].append(row)
    from credinomina_reconciliation.remittance_detail_preservation import validate_application_rows
    for item in remittances:
        deposit_id = registered_ids.get(item.name)
        if deposit_id in by_deposit:
            validate_application_rows(item.name, rows_by_parent[item.name], prior_instructions, deposit_id)
    from credinomina_reconciliation.remittance_preserved_fifo import retained_instructions, retained_detail_instructions
    claim_index = DetailClaimIndex(claims)
    retained = retained_instructions(remittances, rows_by_parent, registered_ids, prior_instructions)
    retained.extend(retained_detail_instructions(remittances, rows_by_parent, registered_ids,
                                                prior_instructions, claims, allowed_by_remittance,
                                                claim_index=claim_index))
    prior_instructions = [*retained, *prior_instructions]
    detail_loan_clients = None
    if client_catalog is not None:
        from credinomina_reconciliation.deposit_identity import load_detail_loan_clients
        allowed = {company for companies in allowed_by_remittance.values() for company in companies}
        detail_loan_clients = load_detail_loan_clients(detail_rows, client_catalog, allowed)
    reserved = set()
    reserved_amounts = defaultdict(lambda: money(0))
    prior_by_deposit = defaultdict(list)
    prior_by_row = defaultdict(list)
    for entry in prior_instructions:
        prior_by_deposit[entry["deposit_id"]].append(entry)
        if entry.get("detail_row"):
            prior_by_row[entry["deposit_id"], entry["detail_row"]].append(entry)
        reserved.add((entry["deposit_id"], entry["claim_id"]))
        reserved_amounts[entry["claim_id"]] += money(entry["amount_usd"])
    instructions = []
    blocked = set()
    rounding_eligible = set()
    contexts = {}
    for item in remittances:
        deposit_id = registered_ids.get(item.name)
        if deposit_id not in by_deposit:
            continue
        deposit = by_deposit[deposit_id]
        deposit_instructions = prior_by_deposit[deposit_id]
        periods = selected_periods(item)
        apply_fifo = bool(getattr(item, "apply_fifo", 0))
        rows = rows_by_parent[item.name]
        allowed_groups = allowed_by_remittance.get(item.name, [])
        if client_catalog is not None:
            from credinomina_reconciliation.remittance_credit_selection import complete_detail_clients
            complete_detail_clients(rows, client_catalog, item.employer,
                                    allowed_groups, detail_loan_clients)
        attached_detail = bool(item.detail_file or item.detail_hash)
        # A registered deposit is evidence of cash received, not of its
        # per-client split. Explicit targets (including a documented
        # collection-as-detail recognition) remain valid without a file.
        if not attached_detail:
            blocked.add(deposit_id)
            explicit_amount = sum(flt(entry["amount_usd"]) for entry in deposit_instructions)
            contexts[item.name] = {
                "status": (
                    "Distribución manual"
                    if explicit_amount >= flt(deposit["amount_usd"]) - CASH_EPSILON
                    else "Detalle pendiente"
                ),
                "rows": [],
            }
            continue
        blocked.add(deposit_id)
        if not item.detail_hash or not rows:
            contexts[item.name] = {"status": "Detalle pendiente", "rows": []}
            continue
        if item.detail_source_file != (item.detail_file or item.support_file):
            contexts[item.name] = {"status": "Importar detalle actualizado", "rows": []}
            continue
        plans = []
        total_usd = 0.0
        rate = flt(item.fx_rate) if remittance_fx_basis(item) else 0
        difference = prepare(item, rows, claims, deposit_instructions)
        from credinomina_reconciliation.company_conversion import documented_coverage, PREFIX as CONVERSION_PREFIX
        conversion = (documented_coverage(item, rows, claims, deposit_instructions,
            [credit for credit in client_credits if registered_ids.get(credit.registered_deposit) == deposit_id],
            reserved_amounts, allowed_groups, claim_index=claim_index)
            if difference and not difference["error"] else None)
        if conversion:
            difference["conversion"] = conversion
            claim_id = CONVERSION_PREFIX + item.name
            claims.append(dict(id=claim_id, kind="X", amount_usd=conversion["amount_usd"],
                               group=item.employer, period=conversion["period"], company_conversion=conversion))
            claim_index = DetailClaimIndex(claims)
            instructions.append(dict(id="CONVERSION:" + item.name, deposit_id=deposit_id,
                claim_id=claim_id, amount_usd=conversion["amount_usd"], origin="Diferencia documentada de empresa"))
        fifo_cash_left = None
        if (apply_fifo and difference and not difference["error"]
                and difference["amount"] < 0 and not difference["core"] and not conversion):
            # Documentary shortages do not fund applications. Preserve explicit
            # instructions and reserve credits before planning automatic cash.
            fifo_cash_left = max(money(deposit["amount_usd"]) - sum_money(
                credit.amount_usd for credit in client_credits
                if registered_ids.get(credit.registered_deposit) == deposit_id
            ) - sum_money(entry["amount_usd"] for entry in deposit_instructions), money(0))
        fifo_cash_limited = False
        for row in rows:
            if is_difference(row):
                continue
            amount, explanation = detail_amount_usd(row, rate)
            total_usd = money_float(total_usd + amount)
            plans.append({
                "row": row, "amount_usd": amount, "explanation": explanation,
                "targets": [], "status": "", "reason": "",
                "client_credits": credits_by_row[row.name],
                "client_credit_usd": money_float(sum_money(credit.amount_usd for credit in credits_by_row[row.name] if credit.category == CLIENT_CREDIT)),
                "company_credit_usd": money_float(sum_money(credit.amount_usd for credit in credits_by_row[row.name] if credit.category == COMPANY_CREDIT)),
            })
        # Administrative collections and other signed complements belong to
        # targets, not to fictitious client detail rows. Linked complements
        # are already included in their row's net; count only separate ones.
        outside_complements = [
            entry for entry in deposit_instructions
            if not entry.get("detail_row")
            and entry["claim_id"].startswith("X:")
        ]
        covered_total = money_float(money(total_usd) + sum_money(
            entry["amount_usd"] for entry in outside_complements
        ))
        excessive = covered_total > flt(deposit["amount_usd"]) + CASH_EPSILON
        if difference and not difference["error"]:
            excessive = False
        one_to_one_candidate = (
            not apply_fifo
            and len([plan for plan in plans if plan["amount_usd"] > CASH_EPSILON]) == 1
            and abs(total_usd - flt(deposit["amount_usd"])) <= CASH_EPSILON
            and deposit.get("currency") == "USD"
            and deposit.get("bank_currency") == "USD"
            and not deposit_instructions
        )
        for plan in plans:
            if difference and difference["error"]:
                plan["status"], plan["reason"] = "Revisar", difference["error"]
                continue
            amount = money_float(money(plan["amount_usd"]) - money(plan["client_credit_usd"]) - money(plan["company_credit_usd"]))
            person_credits = [credit for credit in plan["client_credits"] if credit.category == CLIENT_CREDIT]
            if person_credits:
                people = {credit.credit_client for credit in person_credits}
                companies = {credit.employer for credit in person_credits}
                if len(people) == 1 and len(companies) == 1 and not clean_text(plan["row"].identity_reason).startswith("Conflicto"):
                    credit = person_credits[0]
                    plan["row"].client = credit.credit_client
                    plan["row"].client_number = credit.client_number
                    plan["row"].employer = credit.employer
                    plan["row"].identity_reason = "Cliente confirmado en saldo a favor"
            manual = prior_by_row.get((deposit_id, plan["row"].name), [])
            plan["manual_targets"] = manual
            if (plan["row"].get("manual_reconciliation_required") or plan["row"].get("manual_client_override")) and not manual:
                plan["status"] = "Pendiente manual"
                plan["reason"] = "Seleccione destinos manuales; la conciliación automática está desactivada para esta fila"
                continue
            identity_reason = clean_text(plan["row"].identity_reason)
            manual_override = bool(plan["row"].get("manual_client_override") and manual)
            if not manual_override and (identity_reason.startswith("Conflicto") or (
                identity_reason.startswith("Nombre ambiguo") and not clean_text(plan["row"].loan_number)
            )):
                plan["status"] = "Revisar"
                plan["reason"] = plan["row"].identity_reason
                continue
            if amount < 0:
                plan["status"] = "Revisar"
                plan["reason"] = "El saldo a favor supera el importe de la fila del detalle"
                continue
            if not amount and plan["client_credits"] and not manual:
                plan["status"] = "Conciliada"
                plan["reason"] = "Importe documentado íntegramente como saldo a favor; no aplicado al crédito"
                continue
            if not amount:
                plan["status"] = (
                    "No deducido" if plan["explanation"] == "No deducido" and not manual
                    else "Revisar"
                )
                plan["reason"] = ("Hay destinos manuales vinculados a una fila sin importe válido"
                                  if manual else plan["explanation"])
                continue
            if excessive:
                plan["status"] = "Revisar"
                plan["reason"] = "La suma del detalle supera el depósito"
                continue
            if manual:
                plan["targets"], plan["reason"] = manual_detail_targets(
                    plan["row"], claims, [dict(entry, allow_partial=True) for entry in manual], amount, item.employer, periods,
                    allowed_groups=allowed_groups,
                    allow_other_periods=bool(item.get("allow_manual_other_periods")),
                    claim_index=claim_index,
                )
                if not plan["targets"]:
                    plan["status"] = "Revisar"
                elif manual_override:
                    plan["row"].identity_reason = "Cliente exceptuado por vínculo manual"
                elif all(entry.get('retained_detail') for entry in manual):
                    if any(entry.get('retained_company_shortfall') for entry in manual):
                        plan['retained_company_shortfall'] = True
                        plan['reason'] = plan['row'].get('match_reason') or 'Cobertura parcial conservada; diferencia documentada en la empresa'
                    else:
                        plan['reason'] = 'Asignaciones confirmadas conservadas; FIFO solo aplica al efectivo pendiente'
                # These instructions already exist. Only associate their results.
                continue
            requested = amount if fifo_cash_left is None else money_float(min(money(amount), fifo_cash_left))
            if requested < amount:
                fifo_cash_limited = True
            if not requested:
                plan["status"], plan["reason"] = "Revisar", "Sin efectivo disponible; diferencia de empresa pendiente de respaldo del core"
                continue
            targets, reason = suggest_detail_targets(
                plan["row"], claims, requested, item.employer,
                periods,
                tolerance_by_employer.get(plan["row"].get("employer") or item.employer, 0) if one_to_one_candidate else 0,
                allowed_groups=allowed_groups,
                apply_fifo=apply_fifo, reserved_amounts=reserved_amounts,
                claim_index=claim_index,
            )
            if not targets:
                plan["status"] = "Revisar"
                plan["reason"] = reason
                continue
            if not apply_fifo and any((deposit_id, target["claim_id"]) in reserved for target in targets):
                plan["status"] = "Revisar"
                plan["reason"] = "Destino ya cubierto por una distribución manual o depósito coincidente"
                continue
            plan["targets"] = targets
            plan["reason"] = reason + "; " + plan["explanation"]
            if conversion:
                plan["reason"] += "; diferencia documentada en la empresa; importe del cliente conservado íntegramente"
            if fifo_cash_left is not None:
                fifo_cash_left -= sum_money(target["amount_usd"] for target in targets)
                if requested < amount:
                    plan["reason"] += "; efectivo aplicado parcialmente; diferencia de empresa pendiente de respaldo del core"
            for target in targets:
                instruction_id = "D:" + plan["row"].name + ":" + target["claim_id"]
                instructions.append({
                    "id": instruction_id, "deposit_id": deposit_id,
                    "claim_id": target["claim_id"],
                    "amount_usd": target["amount_usd"],
                    "origin": FIFO if apply_fifo else DETAIL,
                    "detail_row": plan["row"].name,
                    **({"fifo_applications": target["fifo_applications"]} if apply_fifo else {}),
                })
                reserved.add((deposit_id, target["claim_id"]))
                reserved_amounts[target["claim_id"]] += money(target["amount_usd"])
        contexts[item.name] = {
            "status": "Detalle supera depósito" if excessive else "",
            "rows": plans, "total_usd": total_usd, "covered_total_usd": covered_total,
            "outside_complements": outside_complements,
            "deposit_usd": flt(deposit["amount_usd"]),
            "difference": difference,
            "fifo_cash_limited": fifo_cash_limited,
        }
        if difference and difference["core"] and not difference["error"]:
            instruction_id = "D:" + difference["row"].name + ":" + difference["core"]["id"]
            difference["instruction_id"] = instruction_id
            instructions.append({"id": instruction_id, "deposit_id": deposit_id,
                "claim_id": difference["core"]["id"], "amount_usd": money_float(difference["amount"]),
                "origin": MANUAL, "detail_row": difference["row"].name, "group": item.employer})
        if difference and not difference["error"]:
            # Do not distribute a company-level shortage across customers.
            # Reject the whole operation before writing if the identified
            # applications and any signed core counterpart exceed actual cash.
            required = sum_money(entry["amount_usd"] for entry in [*prior_instructions, *instructions]
                                 if entry["deposit_id"] == deposit_id)
            reserved_cash = sum_money(credit.amount_usd for credit in client_credits
                if registered_ids.get(credit.registered_deposit) == deposit_id)
            available = max(money(deposit["amount_usd"]) - reserved_cash, money(0))
            if required > available + decimal_value(CASH_EPSILON):
                frappe.throw(_("Las aplicaciones identificadas requieren US$ {0:.2f}, pero el depósito dispone de US$ {1:.2f}. "
                    "Revise los destinos o vincule la partida del core; la diferencia de empresa no se repartirá entre clientes.").format(required, available))
        if one_to_one_candidate and sum(
            bool(plan["targets"]) for plan in plans
        ) == 1:
            rounding_eligible.add(deposit_id)
    plans_by_row = {plan["row"].name: plan for state in contexts.values() for plan in state["rows"]}
    rejected = {}
    for instruction in prior_instructions:
        if not instruction.get("detail_row"):
            continue
        plan = plans_by_row.get(instruction["detail_row"])
        if not plan or not any(target.get("instruction_id") == instruction["id"] for target in plan["targets"]):
            rejected[instruction["id"]] = (plan.get("reason") if plan else "") or "La fila del detalle no pudo validar este destino manual"
    return {
        "instructions": instructions, "blocked_deposits": blocked,
        "retained_instructions": retained,
        "contexts": contexts, "stored_rows": stored_rows, "rounding_eligible": rounding_eligible,
        "rejected_instructions": rejected,
        "client_credit_reservations": {deposit_id: money_float(sum_money(credit.amount_usd for credit in client_credits
                if registered_ids.get(credit.registered_deposit) == deposit_id)) for deposit_id in registered_ids.values()},
    }


def _validated_remittance_instructions(context, instructions):
    """A rejected detail link must never become a financial cash allocation.

    Deposits with signed counterparts are atomic: an invalid positive or
    negative instruction rejects the entire group, including other detail rows.
    """
    rejected = dict(context.get("rejected_instructions") or {})
    signed_deposits = {entry["deposit_id"] for entry in instructions if money(entry.get("amount_usd")) < 0}
    failed_deposits = {entry["deposit_id"] for entry in instructions if entry["id"] in rejected} & signed_deposits
    for entry in instructions:
        if entry["deposit_id"] in failed_deposits:
            rejected.setdefault(entry["id"], "Distribución con contrapartida inválida; revise los vínculos del detalle")
    return [entry for entry in instructions if entry["id"] not in rejected], rejected


def _sync_remittance_details(context, allocation, claims=()):
    from credinomina_reconciliation.remittance_target_summary import describe_targets, load_target_descriptions
    from credinomina_reconciliation.detail_balances import linked_balance
    from credinomina_reconciliation.remittance_detail_status import review_status

    descriptions = load_target_descriptions([
        target for state in context["contexts"].values()
        for plan in state["rows"] for target in plan["targets"]
    ], claims)
    statuses = {}
    claim_companies = {claim["id"]: claim.get("group") for claim in claims}

    def changed_fields(row, updates):
        stored = context.get("stored_rows", {}).get(row.name, {})
        changes = {}
        for field, value in updates.items():
            previous = stored.get(field)
            if previous is not None and field.endswith("_usd"):
                previous, value = decimal_value(previous), decimal_value(value)
            if previous != value:
                changes[field] = updates[field]
        return changes

    for parent, state in context["contexts"].items():
        detail_updates = {}
        difference = state.get("difference")
        if state["rows"]:
            for plan in state["rows"]:
                targets = plan["targets"]
                if targets:
                    results = [
                        allocation["instruction_results"].get(
                            target.get("instruction_id") or "D:" + plan["row"].name + ":" + target["claim_id"],
                            "Pendiente",
                        )
                        for target in targets
                    ]
                    plan["status"] = (
                        "Conciliada" if all(value == "Aplicada" for value in results)
                        else "Revisar"
                    )
                    if plan["status"] == "Revisar":
                        plan["reason"] += "; " + ", ".join(results)
                target_loans = {
                    clean_text(descriptions.get(target.get("claim_id"), {}).get("loan_number"))
                    for target in targets
                    if clean_text(descriptions.get(target.get("claim_id"), {}).get("loan_number"))
                }
                unidentified_application = any(
                    clean_text(target.get("claim_id")).partition(":")[0] in {"H", "C"}
                    and not clean_text(descriptions.get(target.get("claim_id"), {}).get("loan_number"))
                    for target in targets
                )
                updates = {
                    "employer": plan["row"].get("employer") or "",
                    "client": plan["row"].get("client") or "",
                    "client_number": plan["row"].get("client_number") or "",
                    "identity_reason": plan["row"].get("identity_reason") or "",
                    "amount_usd": plan["amount_usd"],
                    "match_status": plan["status"],
                    "match_reason": plan["reason"],
                    "matched_targets": json.dumps(targets, ensure_ascii=False),
                    "matched_targets_summary": describe_targets(targets, descriptions),
                    "client_credit_usd": plan.get("client_credit_usd", 0),
                    "company_credit_usd": plan.get("company_credit_usd", 0),
                }
                updates.update(linked_balance(plan["amount_usd"], plan.get("manual_targets", []), targets))
                for field, category in (("client_credit_usd", CLIENT_CREDIT), ("company_credit_usd", COMPANY_CREDIT)):
                    if not plan.get(field):
                        continue
                    updates["pending_usd"] = money_float(money(updates["pending_usd"]) - money(plan[field]))
                    summary = "; ".join(credit.name for credit in plan["client_credits"] if credit.category == category)
                    updates["match_reason"] += "; {0} documentado: US$ {1} ({2}); gestión independiente".format(category, plan[field], summary)
                    updates["matched_targets_summary"] += "\n{0}: US$ {1} — {2}. No aplicado al crédito.".format(category, plan[field], summary)
                if len(target_loans) == 1 and not unidentified_application and not clean_text(plan["row"].get("loan_number")):
                    updates["loan_number"] = next(iter(target_loans))
                if money(updates["pending_usd"]) > 0 and targets:
                    # Applying every FIFO instruction does not settle a row
                    # whose amount exceeds the available application balance.
                    plan["status"] = updates["match_status"] = (
                        "Cobertura parcial; diferencia de empresa" if (state.get("fifo_cash_limited") or plan.get('retained_company_shortfall'))
                        and all(value == "Aplicada" for value in results) else "Revisar")
                companies = {target.get("group") or claim_companies.get(target.get("claim_id")) for target in targets} - {None, ""}
                if len(companies) == 1:
                    updates["employer"] = next(iter(companies))
                updates["match_status"] = review_status(updates["match_status"])
                changes = changed_fields(plan["row"], updates)
                if changes:
                    detail_updates[plan["row"].name] = changes
            if not state["status"]:
                outside_complements = state.get("outside_complements", [])
                # Planned targets are not evidence of settlement: a draft,
                # cancelled, exhausted or otherwise rejected complement must
                # never make the detail ready for period closure.
                outside_applied = all(
                    allocation["instruction_results"].get(entry["id"]) == "Aplicada"
                    for entry in outside_complements
                )
                covered_total = money(state["total_usd"]) + sum_money(
                    entry["amount_usd"] for entry in outside_complements
                    if allocation["instruction_results"].get(entry["id"]) == "Aplicada"
                )
                if any(
                    plan["status"] not in {"Conciliada", "No deducido", "Cobertura parcial; diferencia de empresa", "Conciliada con diferencia documentada"}
                    for plan in state["rows"]
                ) or not outside_applied:
                    state["status"] = "Revisar filas"
                elif state.get("fifo_cash_limited") or any(plan.get('retained_company_shortfall') for plan in state['rows']):
                    state["status"] = "Parcial; diferencia de empresa pendiente"
                elif difference:
                    from credinomina_reconciliation.deposit_difference import SETTLED
                    core_applied = allocation["instruction_results"].get(difference.get("instruction_id")) == "Aplicada"
                    state["status"] = ("Revisar filas" if difference["error"] or difference["core"] and not core_applied
                                       else "Conciliado" if core_applied else SETTLED)
                elif covered_total < money(state["deposit_usd"]) - decimal_value(CASH_EPSILON):
                    state["status"] = "Parcial; saldo sin detalle"
                else:
                    state["status"] = "Conciliado"
        if difference:
            core_applied = allocation["instruction_results"].get(difference.get("instruction_id")) == "Aplicada"
            amount = money_float(difference["amount"])
            targets = ([{"claim_id": difference["core"]["id"], "amount_usd": amount}]
                       if core_applied else [])
            changes = changed_fields(difference["row"], {
                "amount_usd": amount, "linked_usd": amount if core_applied else 0,
                "pending_usd": 0 if core_applied else amount,
                "difference_core_pending_usd": 0 if core_applied else abs(amount),
                "difference_core_status": "Conciliada contra core" if core_applied else "Pendiente de respaldo del core",
                "match_status": review_status("Conciliada" if core_applied else "Revisar" if difference["error"] else "Diferencia documentada"),
                "match_reason": difference["error"] or ("Partida importada del core conciliada" if core_applied else "Diferencia documentada; no es efectivo ni pago al crédito"),
                "matched_targets": json.dumps(targets, ensure_ascii=False),
                "matched_targets_summary": difference["core"]["id"] if core_applied else "Pendiente de respaldo del core",
            })
            if changes:
                detail_updates[difference["row"].name] = changes
        update_child_results("CN Remittance Detail", detail_updates)
        statuses[parent] = state["status"]
        changes = {"detail_status": state["status"]}
        if "total_usd" in state:
            changes["detail_total_usd"] = state["total_usd"]
            changes["detail_count"] = len(state["rows"])
        frappe.db.set_value(
            "CN Remittance Allocation", parent, changes, update_modified=False,
        )
    return statuses


def _distribute_deposits(
    periods, source_rows, deposit_pairs, complementary_items,
    complementary_by_target, manual_allocations, registered_ids, fixed_coverage=None, fixed_allocations=(),
):
    from credinomina_reconciliation.reconciliation_audit import snapshot
    audit_before = {item.name: snapshot(item) for item in manual_allocations}
    rows_by_name = {
        row.name: row for period in periods for row in period.collection_rows
    }
    employer_by_period = {period.name: period.employer for period in periods}
    period_by_name = {period.name: period for period in periods}
    closed_periods = {period.name for period in periods if period.status == "Cerrado"}
    from credinomina_reconciliation.complementary_distribution import attach_company_scopes, company_scope
    attach_company_scopes(complementary_items)
    historical_applications = {
        row.name: row for row in source_rows
        if row.event_type == "Aplicacion" and row.effective
        and row.historical_period and row.match_status == "Conciliado"
    }
    known_employers = frappe.get_all(
        "CN Employer",
        fields=["name", "employer_name", "employer_code", "rounding_tolerance_usd"],
        limit_page_length=100000,
    )
    attach_employer_aliases(known_employers)
    tolerance_by_employer = {
        employer.name: 0  # Retired: do not accept unmatched detail using a tolerance.
        for employer in known_employers
    }
    employer_by_label, ambiguous_labels = employer_alias_index(known_employers)
    row_by_key = {
        (period.name, clean_text(row.row_key)): row.name
        for period in periods for row in period.collection_rows
    }
    complementary_target = {
        item.name: target_name
        for (target_name, _reference), items in complementary_by_target.items()
        for item in items
    }
    complementary_totals = defaultdict(float)
    from credinomina_reconciliation.complementary_remainders import cash_capacity
    for item in complementary_items:
        target_name = complementary_target.get(item.name)
        if target_name:
            complementary_totals[target_name] += float(cash_capacity(item))

    deposits = []
    from credinomina_reconciliation.paying_employers import load_payer_map, allowed_employers, permits_claim
    payer_map = load_payer_map()
    deposit_meta = {}
    ambiguous_deposit_ids = set()
    unresolved_employer_ids = set()
    for account, bank in deposit_pairs:
        account_usd = converted_amount(account.as_dict(), "USD")
        bank_usd = converted_amount(bank.as_dict(), "USD")
        if account_usd is None and bank_usd is None:
            account.allocation_reason = bank.allocation_reason = _(
                "Falta tipo de cambio para distribuir el deposito."
            )
            for source in (account, bank):
                source.match_status = "Sin coincidencia"
                source.match_reason = source.allocation_reason
            continue
        if (
            account_usd is not None and bank_usd is not None
            and not same_amount(account_usd, bank_usd)
        ):
            account.allocation_reason = bank.allocation_reason = _(
                "Los equivalentes US$ del depósito y el movimiento contable difieren."
            )
            for source in (account, bank):
                source.match_status = "Sin coincidencia"
                source.match_reason = source.allocation_reason
            continue
        amount_usd = money_float(account_usd if account_usd is not None else bank_usd)
        native_nio = (
            flt(account.amount) if account.currency == "NIO"
            else flt(bank.amount) if bank.currency == "NIO" else 0
        )
        employer, unresolved_employer = resolved_deposit_employer(
            account.as_dict(), bank.as_dict(), employer_by_label, ambiguous_labels
        )
        if unresolved_employer:
            ambiguous_deposit_ids.add(account.name)
            unresolved_employer_ids.add(account.name)
        deposits.append(
            {"id": account.name, "reference": clean_text(account.reference),
             "reconciliation_identity": account.get("reconciliation_identity") or account.name,
             "amount_usd": amount_usd,
             "currency": account.currency, "bank_currency": bank.currency,
             "bank_amount_usd": flt(bank.amount) if bank.currency == "USD" else 0,
             "group": employer, "allowed_groups": sorted(allowed_employers(employer, payer_map))}
        )
        deposit_meta[account.name] = {
            "account": account, "bank": bank,
            "employer": employer,
            "amount_usd": amount_usd,
            "nio_per_usd": native_nio / amount_usd if amount_usd else 0,
        }

    references_by_row = defaultdict(set)
    hints_by_row = defaultdict(lambda: defaultdict(float))
    core_amount_by_row = defaultdict(float)
    direct_amount_by_row = defaultdict(float)
    application_ids_by_row = defaultdict(set)
    fifo_applications_by_row = defaultdict(list)
    for source in source_rows:
        if (
            source.event_type == "Aplicacion" and source.effective
            and source.match_status in LINKED_APPLICATION_STATUSES
        ):
            reference = clean_text(source.reference)
            for link in _application_allocations(source):
                row_id = link["collection_row_id"]
                if source.historical_period:
                    direct_amount_by_row[row_id] += flt(link["amount_usd"])
                    continue
                core_amount_by_row[row_id] += flt(link["amount_usd"])
                application_ids_by_row[row_id].add(source.name)
                fifo_applications_by_row[row_id].append({
                    "id": source.name, "event_date": str(source.event_date or ""),
                    "amount_usd": money_float(link["amount_usd"]),
                })
                if reference:
                    references_by_row[row_id].add(reference)
                    hints_by_row[row_id][reference] += flt(link["amount_usd"])

    claims = []
    direct_periods = {row.historical_period for row in historical_applications.values()}
    for row in rows_by_name.values():
        # Only effective linked applications create a credit claim. Direct
        # applications have their own H claim and are excluded from this pool.
        loan_amount = money_float(core_amount_by_row[row.name])
        if loan_amount <= CASH_EPSILON:
            continue
        references = set(references_by_row[row.name])
        if row.application_reference:
            references.add(clean_text(row.application_reference))
        claims.append(
            {"id": "C:" + row.name, "amount_usd": loan_amount,
             "kind": "C", "row_key": row.row_key,
             "client": row.get("client"), "client_name": row.client_name,
             "client_number": row.get("client") or row.get("client_number"), "employee_number": row.employee_number,
             "national_id": row.national_id,
             "loan_number": row.loan_number,
             "installment_number": row.installment_number,
             "references": references, "hints": dict(hints_by_row[row.name]),
             "group": employer_by_period.get(row.parent),
             "period": row.parent,
             "core_applied_usd": money_float(core_amount_by_row[row.name]),
             "application_ids": sorted(application_ids_by_row[row.name]),
             "period_closed": row.parent in closed_periods,
             "fifo_applications": fifo_applications_by_row[row.name]}
        )
    for item in complementary_items:
        claims.append(
            {"id": "X:" + item.name, "amount_usd": float(cash_capacity(item)),
             "kind": "X", "client_number": item.client_number,
             "accounting_source_key": item.get("accounting_source_key"),
             "period_closed": item.period in closed_periods,
             "loan_number": item.loan_number,
             "installment_number": item.get("installment_number"),
             "references": [clean_text(item.reference)], "hints": {},
            "group": item.employer or employer_by_period.get(item.period),
             "period": item.period,
             "manual_only": bool(item.get("generic_distribution") or item.get('receivable_origin')),
             "groups": sorted(company_scope(item))}
        )
    for application in historical_applications.values():
        claims.append(
            {
                "id": "H:" + application.name,
                "amount_usd": net_amount(application),
                "kind": "H", "client_number": application.client_number,
                "client": application.client or application.portfolio_client,
                "employee_number": application.employee_number,
                "national_id": application.national_id,
                "client_name": application.client_name,
                "loan_number": application.loan_number,
                "installment_number": application.installment_number,
                "references": [clean_text(application.reference)],
                "hints": {},
                "group": employer_by_period.get(application.historical_period),
                "period": application.historical_period,
                "core_applied_usd": net_amount(application),
                "application_ids": [application.name],
                "period_closed": application.historical_period in closed_periods,
                "fifo_applications": [{"id": application.name,
                    "event_date": str(application.event_date or ""),
                    "amount_usd": net_amount(application)}],
            }
        )
    # Keep global identifier conflict detection, but resolve each claim through
    # an index rather than scanning every client and normalizing every alias.
    client_lookup = None
    if deposits or manual_allocations:
        client_lookup = ClientIdentityIndex(load_client_index())
        for claim in claims:
            claim["client_names"] = names_for_claim(claim, client_lookup, claim.get("group"))
            client, reason = choose_client(claim, client_lookup, claim.get("group"))
            if client and reason in {"Identificador exacto", "Nombre o alias único"}:
                claim["client"] = client["name"]
                claim["client_number"] = claim.get("client_number") or client["client_number"]
                claim["employee_number"] = claim.get("employee_number") or client["employee_number"]
                claim["national_id"] = claim.get("national_id") or client["national_id"]

    # A single-deposit run can use only the capacity left by other deposits.
    # Signed complements retain their sign; settled claims remain at zero.
    from credinomina_reconciliation.credit_application import funding_totals
    fixed_coverage = dict(fixed_coverage or {})
    fixed_fifo = defaultdict(lambda: defaultdict(lambda: money(0)))
    for entry in fixed_allocations:
        for part in entry.get("fifo_applications") or []:
            fixed_fifo[entry["claim_id"]][part["application_id"]] += money(part["amount_usd"])
    for application, amount in funding_totals(historical_applications).items():
        key = "H:" + application
        fixed_coverage[key] = money(fixed_coverage.get(key)) + amount
    if fixed_coverage:
        for claim in claims:
            covered = money(fixed_coverage.get(claim["id"]))
            claim["fifo_covered_usd"] = money_float(covered)
            claim["fifo_covered_by_application"] = dict(fixed_fifo.get(claim["id"], {}))
            original = money(claim["amount_usd"])
            remaining = original - covered
            claim["amount_usd"] = money_float(min(remaining, 0) if original < 0 else max(remaining, 0))
            claim["core_applied_usd"] = money_float(max(money(claim.get("core_applied_usd")) - covered, 0))
            if covered:
                # Preserve the existing rule: tolerance requires one deposit,
                # not the final installment of a multi-deposit settlement.
                claim["application_ids"] = []
    claims_by_id = {claim["id"]: claim for claim in claims}
    instructions = []
    # Legacy recognition can only replay already executed amounts, never deductions.
    for registered in manual_allocations:
        for index, entry in enumerate(_detail_entries(registered.get("allocation_detail"))):
            period = next((p for p in periods if p.name == entry.get("periodo")
                           and p.get("deduction_recognition_deposit") == registered.name
                           and not p.get("prepared_deposit")), None)
            if not period:
                continue
            row_name = row_by_key.get((period.name, clean_text(entry.get("fila_id"))))
            claim_id = "X:" + entry["partida"] if entry.get("partida") else "C:" + row_name if row_name else ""
            if claim_id in claims_by_id:
                instructions.append({"id": f"LEGACY:{registered.name}:{index}",
                                     "deposit_id": registered_ids.get(registered.name),
                                     "claim_id": claim_id, "amount_usd": flt(entry.get("importe_usd")),
                                     "origin": MANUAL})
    manual_results = {}
    manually_ambiguous_deposits = (
        blocked_historical_deposits(claims, deposits) | ambiguous_deposit_ids
    )
    registered_names = [item.name for item in manual_allocations]
    target_rows = frappe.get_all(
        "CN Remittance Target",
        filters={"parent": ["in", registered_names]},
        fields=[
            "name", "parent", "period", "row_key", "historical_application",
            "complementary_item", "amount_usd", "result", "detail_row", "employer",
        ],
        order_by="parent asc, idx asc",
        limit_page_length=100000,
    ) if registered_names else []
    targets_by_parent = defaultdict(list)
    for target in target_rows:
        targets_by_parent[target.parent].append(target)
    explicit_claims = {
        (registered_ids.get(target.parent),
         "X:" + target.complementary_item if target.complementary_item else
         "H:" + target.historical_application if target.historical_application else
         "C:" + row_by_key.get((target.period, clean_text(target.row_key)), ""))
        for target in target_rows
    }
    # A recorded legacy instruction must not duplicate the same explicit target.
    instructions = [item for item in instructions
                    if (item["deposit_id"], item["claim_id"]) not in explicit_claims]
    deposits_by_id = defaultdict(list)
    for deposit in deposits:
        deposits_by_id[deposit["id"]].append(deposit)
    allocation_instructions = [
        (item, target) for item in manual_allocations
        for target in targets_by_parent[item.name]
    ]
    for parent, item in allocation_instructions:
        candidates = deposits_by_id.get(registered_ids.get(parent.name), [])
        if len(candidates) != 1:
            manual_results[item.name] = (
                "Falta deposito" if not candidates else "Deposito ambiguo"
            )
            manually_ambiguous_deposits.update(
                deposit["id"] for deposit in candidates
            )
            continue
        claim_id = (
            "X:" + item.complementary_item if item.complementary_item
            else "H:" + item.historical_application if item.historical_application
            else "C:" + row_by_key.get((item.period, clean_text(item.row_key)), "")
        )
        if not permits_claim(candidates[0], claims_by_id.get(claim_id, {}), item.get("employer")):
            manual_results[item.name] = "Empresa no coincide"
            manually_ambiguous_deposits.add(candidates[0]["id"])
            # Keep invalid instructions for the allocator's atomic signed-group
            # validation; dropping a negative counterpart could spend only the
            # positive side of an invalid distribution.
        instructions.append(
            {"id": item.name, "deposit_id": candidates[0]["id"],
             "claim_id": claim_id, "amount_usd": flt(item.amount_usd),
             "origin": MANUAL,
             "detail_row": item.get("detail_row"),
             **({"group": item.get("employer")} if claims_by_id.get(claim_id, {}).get("manual_only") and item.get("employer") else {})}
        )

    for item in complementary_items:
        for entry in item.get("_reclassification_entries") or []:
            if entry.get("parent_document") not in registered_names:
                continue
            deposit_id = registered_ids.get(entry["parent_document"])
            candidates = deposits_by_id.get(deposit_id, [])
            claim_id = "X:" + item.name
            if len(candidates) != 1 or not permits_claim(candidates[0], claims_by_id.get(claim_id, {}), entry.get("employer")):
                frappe.throw(_("Una porción del core no tiene un depósito y empresa autorizados para conciliar."))
            instructions.append({"id": "RECLASS:" + entry["operation_id"], "deposit_id": deposit_id,
                "claim_id": claim_id, "amount_usd": flt(entry["amount_usd"]), "origin": MANUAL,
                "detail_row": entry["target"], "group": entry["employer"], "allow_partial": True})

    detail_context = _prepare_remittance_details(
        manual_allocations, registered_ids, deposits, claims, instructions,
        tolerance_by_employer, client_catalog=client_lookup,
    )
    instructions = [*detail_context["retained_instructions"], *instructions, *detail_context["instructions"]]
    claims_by_id.update({claim["id"]: claim for claim in claims})
    previously_blocked = set(manually_ambiguous_deposits)
    manually_ambiguous_deposits.update(detail_context["blocked_deposits"])
    # Client-owned cash is never available for new manual or automatic claims.
    # Keep the original full deposit for evidence/totals and put its reservation
    # back in the residual after distributing only the spendable budget.
    reservations = detail_context.get("client_credit_reservations", {})
    cash_deposits = [{**deposit, "amount_usd": money_float(max(money(deposit["amount_usd"]) - money(reservations.get(deposit["id"])), money(0)))}
                     for deposit in deposits]
    valid_instructions, rejected_instructions = _validated_remittance_instructions(detail_context, instructions)
    result = allocate_cash(cash_deposits, claims, valid_instructions, manually_ambiguous_deposits)
    result["instruction_results"].update(rejected_instructions)
    for deposit_id, amount in reservations.items():
        if deposit_id in result["deposit_remaining"]:
            result["deposit_remaining"][deposit_id] = money_float(money(result["deposit_remaining"][deposit_id]) + money(amount))
    detail_statuses = _sync_remittance_details(detail_context, result, claims)
    detail_context.pop("stored_rows", None)
    detail_identities = {plan["row"].name: plan["row"] for state in detail_context["contexts"].values() for plan in state["rows"]}
    movements = rounding_movements(
        deposits, claims, result["allocations"], result["deposit_remaining"],
        result["claim_remaining"], tolerance_by_employer,
        (result["blocked_deposits"] - (
            detail_context["rounding_eligible"] - previously_blocked
        )) | {deposit_id for deposit_id, amount in reservations.items() if money(amount) > 0},
    )
    result["rounding_movements"] = movements
    for movement in movements:
        deposit_id = movement["deposit_id"]
        result["deposit_remaining"][deposit_id] = money_float(
            result["deposit_remaining"][deposit_id]
            - movement["consumed_residual_usd"]
        )
    manual_results.update(result["instruction_results"])
    cash_by_claim = defaultdict(float)
    for entry in result["allocations"]:
        cash_by_claim[entry["claim_id"]] += flt(entry["amount_usd"])
    target_updates = {}
    for target in target_rows:
        status = manual_results.get(target.name, "Pendiente")
        if target.result != status:
            target_updates[target.name] = {"result": status}
    update_child_results("CN Remittance Target", target_updates)
    for item in manual_allocations:
        deposit_id = registered_ids[item.name]
        allocated = money_float(
            flt(item.amount_usd) - flt(result["deposit_remaining"].get(deposit_id, item.amount_usd))
        )
        remaining = money_float(flt(item.amount_usd) - allocated)
        statuses = [manual_results.get(row.name, "Pendiente") for row in targets_by_parent[item.name]]
        application_pending = any(
            entry["deposit_id"] == deposit_id
            and entry["claim_id"].startswith("C:")
            and cash_by_claim[entry["claim_id"]]
            > flt(claims_by_id[entry["claim_id"]]["core_applied_usd"]) + CASH_EPSILON
            for entry in result["allocations"]
        )
        status = (
            "Revisar destinos" if any(value != "Aplicada" for value in statuses)
            else "Revisar detalle" if detail_statuses.get(item.name) in {
                "Revisar filas", "Detalle supera depósito", "Importar detalle actualizado",
            }
            else "Detalle pendiente" if detail_statuses.get(item.name) == "Detalle pendiente"
            else "Parcial" if detail_statuses.get(item.name) == "Parcial; diferencia de empresa pendiente"
            else (
                "Distribuido, aplicación pendiente" if remaining <= CASH_EPSILON
                else "Parcial, aplicación pendiente"
            ) if application_pending
            else "Conciliado con diferencia documentada" if detail_statuses.get(item.name) == "Conciliado con diferencia documentada"
            else "Conciliado" if remaining <= CASH_EPSILON
            else "Parcial" if allocated > CASH_EPSILON
            else "Sin aplicación"
        )
        if item.result != status or flt(item.allocated_usd) != allocated or flt(item.unallocated_usd) != remaining:
            frappe.db.set_value(
                "CN Remittance Allocation", item.name,
                {"result": status, "allocated_usd": allocated, "unallocated_usd": remaining},
                update_modified=False,
            )

    assigned_by_deposit = defaultdict(float)
    detail_by_deposit = defaultdict(list)
    reclassification_by_id = {entry["operation_id"]: entry for item in complementary_items
                              for entry in (item.get("_reclassification_entries") or [])}
    for entry in result["allocations"]:
        assigned_by_deposit[entry["deposit_id"]] += entry["amount_usd"]
        claim_id = entry["claim_id"]
        if entry.get("company_conversion"):
            from credinomina_reconciliation.company_conversion import journal_entry
            detail_by_deposit[entry["deposit_id"]].append(journal_entry(entry["company_conversion"]))
            continue
        if claim_id.startswith("C:"):
            target = rows_by_name[claim_id[2:]]
            destination = {
                "tipo": "Cobranza", "periodo": target.parent,
                "fila_id": target.row_key, "credito": target.loan_number,
            }
        elif claim_id.startswith("H:"):
            application = historical_applications[claim_id[2:]]
            destination = {
                "tipo": "Aplicacion historica",
                "periodo": application.historical_period,
                "aplicacion_id": application.name,
                "credito": application.loan_number,
            }
        else:
            destination = {
                "tipo": "Partida complementaria", "partida": claim_id[2:]
            }
            if entry.get("detail_row"):
                person = detail_identities.get(entry["detail_row"], {})
                destination.update({"fila_detalle": entry["detail_row"], "cliente": person.get("client_name") or "",
                                    "nro_cliente": person.get("client_number") or "", "credito": person.get("loan_number") or ""})
        if entry.get("detail_row"):
            # Preserve row provenance for manual and exact-detail allocations,
            # too. Several rows can legitimately pay the same application.
            destination["fila_detalle"] = entry["detail_row"]
        detail_by_deposit[entry["deposit_id"]].append(
            {**destination, "empresa": entry.get("group") or claims_by_id[claim_id].get("group"), "importe_usd": entry["amount_usd"],
             "origen": entry["origin"],
             **({"reclassification_operation_id": entry["reclassification_operation_id"],
                 "reclassification_treatment": reclassification_by_id[entry["reclassification_operation_id"]]["kind"]}
                if entry.get("reclassification_operation_id") in reclassification_by_id else {}),
             **({"fila_detalle": entry.get("detail_row"),
                 "aplicaciones_fifo": entry["fifo_applications"]} if entry.get("fifo_applications") else {})}
        )
    for movement in movements:
        deposit_id = movement["deposit_id"]
        assigned_by_deposit[deposit_id] += movement["consumed_residual_usd"]
        detail_by_deposit[deposit_id].append({
            "tipo": "Movimiento de conciliación",
            "periodo": movement["period"],
            "movimiento": movement["name"],
            "diferencia_usd": movement["signed_amount_usd"],
            "importe_usd": movement["consumed_residual_usd"],
            "origen": TOLERANCE,
        })
    from credinomina_reconciliation.receivable_recovery import validate_deposit_distributions
    validate_deposit_distributions(complementary_items, {
        name: detail_by_deposit.get(name, []) for name in deposit_meta})
    for deposit_id, meta in deposit_meta.items():
        assigned = money_float(assigned_by_deposit[deposit_id])
        remaining = money_float(result["deposit_remaining"][deposit_id])
        reason = _("Distribuido {0} US$; pendiente de distribuir {1} US$.").format(
            assigned, remaining
        )
        if deposit_id in result["blocked_deposits"]:
            reason += " " + _("Revise el detalle por cliente o una distribución manual inválida o ambigua.")
        if deposit_id in unresolved_employer_ids:
            reason += " " + _(
                "La empresa del depósito no se identificó de forma única; "
                "se requiere una distribución manual para asignarlo."
            )
        for source in (meta["account"], meta["bank"]):
            source.allocated_usd = assigned
            source.unallocated_usd = remaining
            source.allocation_reason = reason
            source.allocation_detail = json.dumps(
                detail_by_deposit[deposit_id], ensure_ascii=False
            )
    result["deposit_meta"] = deposit_meta
    result["registered_ids"] = registered_ids
    result["complementary_target"] = complementary_target
    result["complementary_totals"] = complementary_totals
    result["client_credit_context"] = detail_context
    result["audit_before"] = audit_before
    return result


def _classify_surplus(allocation, surplus_items):
    from credinomina_reconciliation.complementary_state import mark
    mark([item.name for item in surplus_items])
    from credinomina_reconciliation.paying_employers import allowed_employers
    """Document unapplied cash, without treating it as a loan or fee payment."""
    meta_by_id = allocation["deposit_meta"]
    justified = defaultdict(float)
    client_justified = defaultdict(float)
    credit_results = {}
    for item in surplus_items:
        if item.registered_deposit:
            selected = allocation["registered_ids"].get(item.registered_deposit)
            candidates = [selected] if selected in meta_by_id else []
        else:
            candidates = [
                deposit_id for deposit_id, meta in meta_by_id.items()
                if clean_text(meta["account"].reference) == clean_text(item.deposit_reference)
                and (
                    not item.deposit_voucher
                    or clean_text(meta["account"].voucher)
                    == clean_text(item.deposit_voucher)
                )
            ]
        if len(candidates) != 1:
            status = "Falta deposito" if not candidates else "Deposito ambiguo"
        else:
            deposit_id = candidates[0]
            company = meta_by_id[deposit_id].get("employer")
            client_credit = item.get("category") == CLIENT_CREDIT
            if item.get("employer") and company and item.employer != company and not (
                client_credit and item.employer in allowed_employers(company)
            ):
                status = "Empresa no coincide"
            elif not can_document_surplus(
                allocation["deposit_remaining"][deposit_id],
                justified[deposit_id],
                item.amount_usd,
            ):
                status = "Excede saldo sin distribuir"
            else:
                justified[deposit_id] += flt(item.amount_usd)
                if client_credit:
                    client_justified[deposit_id] += flt(item.amount_usd)
                status = "Saldo a favor documentado"
        if item.get("reclassification_operation_id") and status != "Saldo a favor documentado":
            frappe.throw(_("La porción del core ya no cabe en el depósito; revise su efectivo y destinos."))
        if not item.get("reclassification_operation_id") and item.result != status:
            frappe.db.set_value(
                "CN Complementary Item", item.name, "result", status,
                update_modified=False,
            )
        credit_results[item.name] = status
    for deposit_id, meta in meta_by_id.items():
        total = flt(allocation["deposit_remaining"][deposit_id])
        company_credit = money_float(justified[deposit_id])
        unclassified = money_float(max(total - company_credit, 0))
        for source in (meta["account"], meta["bank"]):
            source.justified_surplus_usd = company_credit
            source.unclassified_usd = unclassified
            if company_credit:
                source.allocation_reason += " " + _(
                    "Saldo a favor documentado: {0} US$; no aplicado al crédito."
                ).format(company_credit)
    allocation["client_credit_totals"] = dict(client_justified)
    # A provisional row plan is not proof: only classified, confirmed credits
    # can explain its excess. Leave invalid classifications visibly under review.
    for parent, state in allocation.get("client_credit_context", {}).get("contexts", {}).items():
        for plan in state["rows"]:
            credits = plan.get("client_credits", [])
            if credits and any(credit_results.get(credit.name) != "Saldo a favor documentado" for credit in credits):
                frappe.db.set_value("CN Remittance Detail", plan["row"].name, {
                    "client_credit_usd": 0, "company_credit_usd": 0, "match_status": "Revisar", "match_reason": "Saldo a favor no documentado; revise la partida complementaria",
                    "pending_usd": money_float(money(plan["amount_usd"]) - sum_money(target["amount_usd"] for target in plan["targets"])),
                }, update_modified=False)
                frappe.db.set_value("CN Remittance Allocation", parent, {"detail_status": "Revisar filas", "result": "Revisar detalle"}, update_modified=False)


def _sync_registered_deposit_detail(allocation):
    from credinomina_reconciliation.complementary_state import deposit_changed
    from credinomina_reconciliation.deposit_presentation import coverage_totals, reconciliation_status
    for name, deposit_id in allocation["registered_ids"].items():
        meta = allocation["deposit_meta"].get(deposit_id)
        if not meta:
            continue
        source = meta["account"]
        current_result = frappe.db.get_value("CN Remittance Allocation", name, "result")
        detail_status = frappe.db.get_value(
            "CN Remittance Allocation", name, "detail_status"
        )
        result = current_result
        client_credit = allocation.get("client_credit_totals", {}).get(deposit_id, 0)
        if (
            current_result in {"Parcial", "Sin aplicación"}
            and flt(source.unallocated_usd) > CASH_EPSILON
            and flt(source.unclassified_usd) <= CASH_EPSILON
            and flt(source.justified_surplus_usd) > CASH_EPSILON
        ):
            result = (
                "Parcial con saldo a favor" if flt(source.allocated_usd) > CASH_EPSILON
                else "Saldo a favor documentado"
            )
        if (
            detail_status == "Parcial; saldo sin detalle"
            and flt(source.unallocated_usd) > CASH_EPSILON
            and flt(source.justified_surplus_usd) > CASH_EPSILON
            and flt(source.unclassified_usd) <= CASH_EPSILON
            and abs(flt(source.unallocated_usd) - flt(source.justified_surplus_usd))
            <= CASH_EPSILON
        ):
            detail_status = "Conciliado; excedente documentado"
        elif (
            detail_status == "Detalle pendiente"
            and current_result == "Detalle pendiente"
            and flt(source.allocated_usd) > CASH_EPSILON
            and flt(source.unallocated_usd) > CASH_EPSILON
            and flt(source.justified_surplus_usd) > CASH_EPSILON
            and flt(source.unclassified_usd) <= CASH_EPSILON
            and abs(flt(source.unallocated_usd) - flt(source.justified_surplus_usd))
            <= CASH_EPSILON
            and not frappe.db.get_value("CN Remittance Allocation", name, "detail_file")
            and not frappe.db.get_value("CN Remittance Allocation", name, "detail_hash")
        ):
            # Explicit targets (or recognized collection) document the loan
            # portion; the submitted surplus explains the remaining cash.
            detail_status = "Distribución manual; excedente documentado"
            result = "Parcial con saldo a favor"
        if client_credit and flt(source.unclassified_usd) <= CASH_EPSILON and detail_status in {
            "Conciliado", "Conciliado; excedente documentado", "Distribución manual; excedente documentado",
        } and current_result not in {"Revisar destinos", "Distribuido, aplicación pendiente", "Parcial, aplicación pendiente"}:
            result = "Conciliado con saldo a favor del cliente"
        frappe.db.set_value(
            "CN Remittance Allocation", name,
            {
                "result": result,
                "financial_status": reconciliation_status({
                    "docstatus": 1, "result": result, "detail_status": detail_status,
                    "amount_usd": source.equivalent_amount, "allocated_usd": source.allocated_usd,
                    "justified_surplus_usd": source.justified_surplus_usd,
                    "unclassified_usd": source.unclassified_usd,
                }),
                "detail_status": detail_status,
                "allocation_detail": source.allocation_detail,
                "inherited_exception_comment": getattr(source, "inherited_exception_comment", ""),
                "justified_surplus_usd": flt(source.justified_surplus_usd),
                "unclassified_usd": flt(source.unclassified_usd),
                **coverage_totals(source),
            },
            update_modified=False,
        )
        if name in allocation.get("audit_before", {}):
            from credinomina_reconciliation.reconciliation_audit import record_transition, snapshot
            before = allocation["audit_before"][name]
            after = snapshot({**before, "allocated_usd": source.allocated_usd,
                              "unallocated_usd": source.unallocated_usd,
                              "allocation_detail": source.allocation_detail,
                              "justified_surplus_usd": source.justified_surplus_usd,
                              "unclassified_usd": source.unclassified_usd,
                              "result": result, "detail_status": detail_status})
            record_transition(name, before, after)
        deposit_changed({"name": name, "allocation_detail": source.allocation_detail},
                        previous=allocation.get("audit_before", {}).get(name))


def _sync_rounding_movements(movements, allocation, source_rows, employer=None, deposit_name=None):
    """Retired writer. Existing evidence is retained for manual review."""
    from credinomina_reconciliation.manual_complementary_policy import assert_no_legacy_tolerance
    assert_no_legacy_tolerance({**({"employer": employer} if employer else {}),
                                **({"deposit_source_row": deposit_name} if deposit_name else {})})
    if movements:
        frappe.throw(_("La generación de partidas por tolerancia está deshabilitada."))


_OPERATIVE_PERIOD_AMOUNTS = (
    "expected_usd", "expected_nio", "deducted_usd", "deducted_nio",
    "applied_usd", "applied_nio", "complementary_usd", "remitted_usd",
    "remitted_nio", "fx_variance_usd", "rounding_adjustment_usd",
)
_OPERATIVE_ROW_AMOUNTS = _OPERATIVE_PERIOD_AMOUNTS
_OPERATIVE_ROW_STATES = (
    "deduction_currency", "deduction_status", "deduction_evidence_date",
    "deduction_match_note", "application_status", "remittance_detail",
    "inherited_exception_comment",
)


def _canonical_detail(value):
    """Treat JSON order and harmless numeric formatting as immaterial."""
    if isinstance(value, str):
        try:
            value = json.loads(value or "[]")
        except (TypeError, ValueError):
            return value
    if isinstance(value, dict):
        return tuple(sorted((key, _canonical_detail(item)) for key, item in value.items()))
    if isinstance(value, list):
        return tuple(sorted((_canonical_detail(item) for item in value), key=repr))
    if isinstance(value, (float, int)) and not isinstance(value, bool):
        return money_float(value)
    return value


def _detail_entries(value):
    try:
        parsed = json.loads(value or "[]") if isinstance(value, str) else value
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _operative_period_state(period):
    """Snapshot persisted balances and per-client evidence before recomputation."""
    rows = []
    for row in period.collection_rows:
        rows.append((
            row.name,
            tuple(money_float(row.get(field)) for field in _OPERATIVE_ROW_AMOUNTS),
            tuple(
                _canonical_detail(row.get(field)) if field == "remittance_detail"
                else str(row.get(field) or "")
                for field in _OPERATIVE_ROW_STATES
            ),
        ))
    return (
        period.status,
        tuple(money_float(period.get(field)) for field in _OPERATIVE_PERIOD_AMOUNTS),
        int(period.exception_count or 0),
        period.deduction_basis or "",
        period.deduction_recognition_deposit or "",
        period.deduction_recognition_reference or "",
        tuple(sorted(rows, key=lambda row: row[0])),
    )


def _operative_links(periods, source_rows, registered_deposits, complementary_items, closed_state):
    """Identify application and cash edges, including their source document IDs.

    Totals alone cannot reveal a deposit or application replaced by a different
    one for the same amount. These edges protect that audit trail after closure.
    """
    closed_names = set(closed_state)
    row_period = {
        row.name: period.name
        for period in periods if period.name in closed_names
        for row in period.collection_rows
    }
    complementary_period = {
        item.name: item.period for item in complementary_items
        if item.period in closed_names
    }
    links = defaultdict(list)
    for source in source_rows:
        if source.get("event_type") == "Aplicacion":
            details = _detail_entries(source.get("application_allocation_detail"))
            if not details and source.get("collection_row_id"):
                details = [{
                    "collection_row_id": source.get("collection_row_id"),
                    "amount_usd": source.get("amount"),
                }]
            for detail in details:
                if not isinstance(detail, dict):
                    continue
                row_id = detail.get("collection_row_id")
                period_name = row_period.get(row_id)
                if period_name:
                    links[period_name].append((
                        "Aplicacion", source.get("name"), row_id,
                        money_float(detail.get("amount_usd")),
                        clean_text(source.get("reference")),
                        clean_text(source.get("voucher")),
                        clean_text(source.get("accounting_entry")),
                        clean_text(source.get("receipt")),
                        str(source.get("event_date") or ""),
                    ))
    registered_names = {item.name for item in registered_deposits}
    for source in list(source_rows) + list(registered_deposits):
        if source.get("event_type") != "Deposito" and source.get("name") not in registered_names:
            continue
        for detail in _detail_entries(source.get("allocation_detail")):
            if not isinstance(detail, dict):
                continue
            period_name = detail.get("periodo")
            if detail.get("tipo") == "Partida complementaria":
                period_name = complementary_period.get(detail.get("partida"))
            if period_name in closed_names:
                links[period_name].append((
                    "Deposito", source.get("name"), _canonical_detail(detail),
                    clean_text(source.get("reference") or source.get("deposit_reference")),
                    clean_text(source.get("voucher") or source.get("deposit_voucher")),
                    str(source.get("event_date") or source.get("deposit_date") or ""),
                    clean_text(source.get("currency") or source.get("deposit_currency")),
                    money_float(source.get("amount") or source.get("deposit_amount")),
                    round(flt(source.get("fx_rate")), 8),
                ))
    return {
        name: tuple(sorted(links[name], key=repr)) for name in closed_names
    }


def _operative_period_fully_reconciled(period):
    """Payment coverage determines the period status; quality stays informational."""
    rows = list(period.collection_rows or [])
    has_application = bool(period.get("applied_usd") or period.get("applied_total_usd") or any(money(row.applied_usd) for row in rows))
    return has_application and not period.exception_count and not period.get("_direct_applications_incomplete") and all(
        row.application_status == "Aplicado y remitido" or (not money(row.applied_usd) and not money(row.remitted_usd))
        for row in rows
    )


def _operative_period_status(period, has_unclassified_surplus=False):
    # Unassigned cash belongs to the deposit, not to this period's balance.
    if _operative_period_fully_reconciled(period):
        return "Conciliado"
    if flt(period.get("remitted_usd")) > CASH_EPSILON or any(flt(row.remitted_usd) > CASH_EPSILON for row in period.collection_rows or []):
        return "Parcial"
    if not period.collection_rows and period.status == "Borrador":
        return "Borrador"
    return "Pendiente"


def _rebuild_period_balances(
    periods, source_rows, deposit_pairs, allocation,
    closed_state, closed_links, complementary_items, source_status_collections=(), status_source_ids=None,
):
    from credinomina_reconciliation.credit_application import with_funding
    allocation = with_funding(allocation, source_rows)
    totals_context = PeriodTotalsContext(periods, source_rows, cash_allocation=allocation)
    period_by_name = {period.name: period for period in periods}
    rows_by_name = {}
    for period in periods:
        for row in period.collection_rows:
            row.applied_usd = 0
            row.applied_nio = 0
            row.complementary_usd = allocation["complementary_totals"][row.name]
            row.remitted_usd = 0
            row.remitted_nio = 0
            row.fx_variance_usd = 0
            row.rounding_adjustment_usd = 0
            row.application_status = "Pendiente"
            row.remittance_detail = "[]"
            row.inherited_exception_comment = ""
            rows_by_name[row.name] = row

    for source in source_rows:
        if (
            source.event_type != "Aplicacion" or not source.effective
            or source.match_status not in LINKED_APPLICATION_STATUSES
        ):
            continue
        for link in _application_allocations(source):
            target = rows_by_name.get(link["collection_row_id"])
            if not target:
                continue
            amount = flt(link["amount_usd"])
            target.applied_usd = flt(target.applied_usd) + amount
            equivalent_currency, equivalent_amount = _equivalent_amount(
                target, source, amount
            )
            if equivalent_currency == "NIO":
                target.applied_nio = flt(target.applied_nio) + equivalent_amount

    # Reflect direct application cash on its uniquely linked payroll row for
    # first-stage review, without creating a second cash allocation.
    direct_targets = {}
    for source in source_rows:
        if source.historical_period in period_by_name:
            links = _application_allocations(source)
            if len(links) == 1:
                direct_targets[source.name] = links[0]["collection_row_id"]
    projected = []
    for entry in allocation["allocations"]:
        if entry["claim_id"].startswith("H:") and entry["claim_id"][2:] in direct_targets:
            projected.append({**entry, "claim_id": "C:" + direct_targets[entry["claim_id"][2:]],
                              "direct_application": entry["claim_id"][2:]})
    detail_by_target = defaultdict(list)
    for entry in [*allocation["allocations"], *projected]:
        claim_id = entry["claim_id"]
        target_name = (
            claim_id[2:] if claim_id.startswith("C:")
            else allocation["complementary_target"].get(claim_id[2:])
        )
        target = rows_by_name.get(target_name)
        if not target:
            continue
        amount = entry["amount_usd"]
        deposit_account = allocation["deposit_meta"][entry["deposit_id"]]["account"]
        detail_by_target[target.name].append(
            {
                "referencia": deposit_account.reference,
                "comprobante": deposit_account.voucher,
                "fecha": str(deposit_account.event_date or ""),
                "importe_usd": amount,
                "destino": "Partida complementaria" if claim_id.startswith("X:") else "Cobranza",
                "origen": entry["origin"],
                **({"saldo_a_favor": entry["credit_item"], "operacion": entry["credit_operation"],
                    "deposito_origen": entry["origin_deposit"]} if entry.get("credit_item") else {}),
                **({"aplicacion_directa": entry["direct_application"]} if entry.get("direct_application") else {}),
                **({"aplicaciones_fifo": entry["fifo_applications"]} if entry.get("fifo_applications") else {}),
            }
        )
        target.remitted_usd = flt(target.remitted_usd) + amount
        deposit_rate = allocation["deposit_meta"][entry["deposit_id"]]["nio_per_usd"]
        collection_rate = (
            flt(target.expected_nio) / flt(target.expected_usd)
            if flt(target.expected_usd) > AMOUNT_TOLERANCE else 0
        )
        target.remitted_nio = money_float(
            decimal_value(target.remitted_nio)
            + decimal_value(amount) * decimal_value(deposit_rate or collection_rate)
        )

    projected_rounding = [{**movement, "claim_id": "C:" + direct_targets[movement["claim_id"][2:]],
                           "direct_application": movement["claim_id"][2:]}
                         for movement in allocation["rounding_movements"]
                         if movement["claim_id"].startswith("H:") and movement["claim_id"][2:] in direct_targets]
    for movement in [*allocation["rounding_movements"], *projected_rounding]:
        if not movement["claim_id"].startswith("C:"):
            continue
        target = rows_by_name.get(movement["claim_id"][2:])
        if not target:
            continue
        delta = flt(movement["signed_amount_usd"])
        consumed = flt(movement["consumed_residual_usd"])
        target.rounding_adjustment_usd = flt(target.rounding_adjustment_usd) + delta
        target.remitted_usd = flt(target.remitted_usd) + consumed
        rate = allocation["deposit_meta"][movement["deposit_id"]]["nio_per_usd"]
        if not rate and flt(target.expected_usd) > CASH_EPSILON:
            rate = flt(target.expected_nio) / flt(target.expected_usd)
        target.remitted_nio = money_float(
            decimal_value(target.remitted_nio) + decimal_value(consumed) * decimal_value(rate)
        )
        account = allocation["deposit_meta"][movement["deposit_id"]]["account"]
        detail_by_target[target.name].append({
            "referencia": account.reference,
            "comprobante": account.voucher,
            "fecha": str(account.event_date or ""),
            "importe_usd": consumed,
            "diferencia_usd": delta,
            "movimiento": movement["name"],
            "destino": "Movimiento de conciliación",
            "origen": TOLERANCE,
            **({"aplicacion_directa": movement["direct_application"]} if movement.get("direct_application") else {}),
        })

    for target in rows_by_name.values():
        from credinomina_reconciliation.application_quality import application_cash_status
        target.application_status = application_cash_status(target, detail_by_target[target.name])

    for period in periods:
        update_collection_quality(period.collection_rows, period.get("application_basis"))
    for target in rows_by_name.values():
        if any(entry.get("aplicacion_directa") for entry in detail_by_target[target.name]):
            paid = sum_money(entry["importe_usd"] for entry in detail_by_target[target.name]
                             if entry.get("destino") != "Partida complementaria")
            due = money(target.applied_usd) + money(target.rounding_adjustment_usd)
            if due > 0 and paid == due and not flt(target.fx_variance_usd):
                target.application_status = "Aplicado y remitido"
    _transfer_matching_exception_notes(rows_by_name, detail_by_target, allocation)

    # Applications covering more than one period still use all their stored
    # collection balances when deriving their deposit status.
    status_rows = {row.name: row for row in source_status_collections}
    status_rows.update(rows_by_name)
    missing_periods = {row.parent for row in source_status_collections} - set(period_by_name)
    if missing_periods:
        for period in frappe.get_all("CN Reconciliation Period", filters={"name": ["in", list(missing_periods)]},
                                     fields=["name", "application_basis", "prepared_deposit"]):
            period_by_name[period.name] = period
    period_bases = {name: period.get("application_basis") for name, period in period_by_name.items()}
    paired_references = {
        clean_text(account.reference) for account, _bank in deposit_pairs
    }
    for source in source_rows:
        if source.event_type != "Aplicacion" or not source.effective:
            continue
        if status_source_ids is not None and source.name not in status_source_ids:
            continue
        targets = [
            status_rows[link["collection_row_id"]]
            for link in _application_allocations(source)
            if link["collection_row_id"] in status_rows
        ]
        if not source.historical_period and not source.get("_historical_backfill"):
            source.update(source_quality(targets, period_bases))
        if source.historical_period:
            if source.historical_period in period_by_name:
                if period_by_name[source.historical_period].get("no_collection"):
                    source.update({"quality_basis": "", "quality_status": "No aplica: período sin cobranza"})
                else:
                    source.update(source_quality(targets, period_bases))
            # Historical periods are deliberately absent from this operative
            # pass. Their application-level cash status was already rebuilt;
            # looking for payroll rows here would overwrite it as unpaid.
            continue  # Application-level cash was rebuilt independently.
        if not targets:
            source.deposit_match_status = (
                "Ambiguo" if clean_text(source.reference) in paired_references
                else "No conciliado"
            )
            source.deposit_match_reason = _(
                "La aplicacion aun no se enlaza de forma unica con una cobranza."
            )
            continue
        complete = all(
            application_cash_covered(target) + CASH_EPSILON >= flt(target.applied_usd)
            for target in targets
        )
        if any(target.application_status == "Diferencia aplicacion vs deposito" for target in targets):
            source.deposit_match_status = "Diferencia de importe"
        elif complete:
            source.deposit_match_status = "Conciliado"
        elif any(flt(target.remitted_usd) > AMOUNT_TOLERANCE for target in targets):
            source.deposit_match_status = "Conciliación parcial"
        else:
            source.deposit_match_status = "No conciliado"
        source.deposit_match_reason = _(
            "{0} cobranza(s): {1} US$ de base respaldada, {2} US$ depositados; {3} US$ aplicados al credito; partida complementaria {4} US$."
        ).format(
            len(targets),
            money_float(sum_money(_cash_basis_amount(target, period_by_name.get(target.parent)) for target in targets)),
            money_float(sum_money(target.remitted_usd for target in targets)),
            money_float(sum_money(target.applied_usd for target in targets)),
            money_float(sum_money(target.rounding_adjustment_usd for target in targets)),
        )
        source.fx_variance_usd = sum(flt(target.fx_variance_usd) for target in targets)

    pending_deposits = defaultdict(dict)
    for entry in allocation["allocations"]:
        if not entry["claim_id"].startswith("C:"):
            continue
        target = rows_by_name.get(entry["claim_id"][2:])
        account = allocation["deposit_meta"][entry["deposit_id"]]["account"]
        if target and flt(account.unclassified_usd) > CASH_EPSILON:
            pending_deposits[target.parent][entry["deposit_id"]] = account.unclassified_usd
    for period in periods:
        with totals_context.use():
            period.recalculate_totals()
        direct = [row for row in source_rows if row.event_type == "Aplicacion" and row.effective
                  and row.historical_period == period.name]
        period._direct_applications_incomplete = any(
            row.match_status != "Conciliado"
            or row.deposit_match_status not in SETTLED_APPLICATION_STATUSES for row in direct)
        period.unassigned_deposit_usd = money_float(sum_money(pending_deposits[period.name].values()))
        if period.status != "Cerrado":
            period.status = _operative_period_status(period)
    if closed_state:
        registered_rows = [
            allocation["deposit_meta"][deposit_id]["account"]
            for deposit_id in allocation.get("balance_registered_ids", allocation["registered_ids"]).values()
            if deposit_id in allocation["deposit_meta"]
        ]
        current_links = _operative_links(
            periods, source_rows, registered_rows, complementary_items, closed_state,
        )
        for period in periods:
            if period.name not in closed_state:
                continue
            if (
                _operative_period_state(period) != closed_state[period.name]
                or current_links[period.name] != closed_links[period.name]
            ):
                frappe.throw(_(
                    "El período operativo {0} está cerrado y esta conciliación cambiaría "
                    "sus saldos, estados o vínculos de aplicación y depósito. "
                    "Use Reabrir período antes de recalcularlo."
                ).format(period.name))

    for period in periods:
        if period.status != "Cerrado":
            with totals_context.use():
                _save_reconciled_document(period)


def _transfer_matching_exception_notes(rows_by_name, detail_by_target, allocation):
    """Show first-stage evidence on related deposits without changing cash balances."""
    exceptions_by_row = defaultdict(list)
    if rows_by_name:
        exceptions = frappe.get_all(
            "CN Reconciliation Exception",
            filters={
                "collection_row_id": ["in", list(rows_by_name)],
                "status": ["in", ["Abierta", "En revision", "Resuelta"]],
            },
            fields=[
                "name", "collection_row_id", "exception_type", "description",
                "resolution", "status",
            ],
            order_by="creation desc",
            limit_page_length=100000,
        )
        for exception in exceptions:
            exceptions_by_row[exception.collection_row_id].append(exception)

    notes_by_key = {}
    for target in rows_by_name.values():
        deduction_notes = [
            {
                "comment": (
                    exception.resolution
                    if exception.status == "Resuelta" and exception.resolution
                    else exception.description
                ),
                "exception_id": exception.name,
            }
            for exception in exceptions_by_row[target.name]
            if exception.exception_type in {
                "Deduccion parcial", "No deducido", "Deduccion en exceso",
                "Moneda no coincide", "Importes inconsistentes",
            }
        ]
        application_notes = [
            {"comment": comment}
            for comment in (target.first_exception_comment, target.application_comment)
            if clean_text(comment)
        ]
        notes = matching_exception_notes(
            expected_usd=flt(target.expected_usd),
            deducted_usd=flt(target.applied_usd),
            applied_usd=flt(target.applied_usd),
            complementary_usd=flt(target.complementary_usd),
            remitted_usd=flt(target.remitted_usd),
            deduction_notes=deduction_notes,
            application_notes=application_notes,
        )
        notes_by_key[(target.parent, clean_text(target.row_key))] = notes
        target.inherited_exception_comment = "\n".join(
            f"{note['origin']}: {note['gap_usd']} US$ — {note['comment']}"
            for note in notes
        )
        for detail in detail_by_target[target.name]:
            if detail["destino"] == "Cobranza" and notes:
                detail["excepciones_heredadas"] = notes
        target.remittance_detail = json.dumps(
            detail_by_target[target.name], ensure_ascii=False
        )

    for meta in allocation["deposit_meta"].values():
        source = meta["account"]
        entries = json.loads(source.allocation_detail or "[]")
        summaries = []
        seen = set()
        for entry in entries:
            if entry.get("tipo") != "Cobranza":
                continue
            notes = notes_by_key.get(
                (entry.get("periodo"), clean_text(entry.get("fila_id"))), []
            )
            if not notes:
                continue
            entry["excepciones_heredadas"] = notes
            for note in notes:
                key = (entry.get("periodo"), entry.get("fila_id"), note["comment"])
                if key not in seen:
                    seen.add(key)
                    summaries.append(
                        f"{entry['periodo']} / {entry['fila_id']}: "
                        f"{note['gap_usd']} US$ — {note['comment']}"
                    )
        encoded = json.dumps(entries, ensure_ascii=False)
        summary = "\n".join(summaries)
        for deposit in (meta["account"], meta["bank"]):
            deposit.allocation_detail = encoded
            deposit.inherited_exception_comment = summary


def _historical_detail_json(details, previous):
    """Keep existing evidence when only the order of deposit portions changed."""
    try:
        stored = json.loads(previous)
    except (TypeError, ValueError):
        stored = None
    if isinstance(stored, list):
        # Compare full entries, including duplicate portions and exact reference
        # strings. Do not normalize identifiers, amounts or nested evidence.
        def portions(rows):
            return sorted(json.dumps(row, sort_keys=True, ensure_ascii=False) for row in rows)
        if portions(stored) == portions(details):
            return previous
    return json.dumps(details, ensure_ascii=False)


def _rebuild_historical_balances(periods, source_rows, allocation):
    """Second-stage-only backfill: core applications versus paired deposits."""
    from credinomina_reconciliation.credit_application import with_funding
    allocation = with_funding(allocation, source_rows)
    historical_periods = {
        period.name: period for period in periods
        if period.reconciliation_mode == "Historica"
    }
    totals_context = PeriodTotalsContext(historical_periods.values(), source_rows, cash_allocation=allocation)
    assigned_periods = {period.name: period for period in periods}
    applications = {
        row.name: row for row in source_rows
        if row.event_type == "Aplicacion" and row.effective
        and row.historical_period in assigned_periods
        and row.match_status == "Conciliado"
    }
    deposits_by_application = defaultdict(list)
    conversions = {entry["deposit_id"]: entry["company_conversion"] for entry in allocation["allocations"]
                   if entry.get("company_conversion")}
    unclassified_deposits_by_period = defaultdict(set)
    for entry in allocation["allocations"]:
        if not entry["claim_id"].startswith("H:"):
            continue
        application_id = entry["claim_id"][2:]
        if application_id not in applications:
            continue
        account = allocation["deposit_meta"][entry["deposit_id"]]["account"]
        if flt(account.unclassified_usd) > CASH_EPSILON:
            unclassified_deposits_by_period[
                applications[application_id].historical_period
            ].add(entry["deposit_id"])
        deposits_by_application[application_id].append(
            {
                "referencia": account.reference,
                "comprobante": account.voucher,
                "fecha": str(account.event_date or ""),
                "importe_usd": entry["amount_usd"],
                "origen": entry["origin"],
                **({"conversion_empresa": conversions[entry["deposit_id"]]}
                   if entry["deposit_id"] in conversions else {}),
                **({"saldo_a_favor": entry["credit_item"], "operacion": entry["credit_operation"],
                    "deposito_origen": entry["origin_deposit"]} if entry.get("credit_item") else {}),
            }
        )

    rounding_by_application = defaultdict(float)
    for movement in allocation["rounding_movements"]:
        if not movement["claim_id"].startswith("H:"):
            continue
        application_id = movement["claim_id"][2:]
        if application_id not in applications:
            continue
        rounding_by_application[application_id] += flt(movement["signed_amount_usd"])
        account = allocation["deposit_meta"][movement["deposit_id"]]["account"]
        deposits_by_application[application_id].append({
            "referencia": account.reference,
            "comprobante": account.voucher,
            "fecha": str(account.event_date or ""),
            "importe_usd": flt(movement["consumed_residual_usd"]),
            "diferencia_usd": flt(movement["signed_amount_usd"]),
            "movimiento": movement["name"],
            "origen": TOLERANCE,
        })

    apps_by_period = defaultdict(list)
    for application in applications.values():
        details = deposits_by_application[application.name]
        remitted = money_float(sum_money(item["importe_usd"] for item in details))
        applied = net_amount(application)
        adjustment = money_float(rounding_by_application[application.name])
        application.historical_remitted_usd = remitted
        application.historical_balance_usd = historical_balance(applied + adjustment, remitted)
        application.historical_detail = _historical_detail_json(details, application.historical_detail)
        application.deposit_match_status = (
            "Diferencia de importe" if money(remitted) > money(applied) + money(adjustment) or money(remitted) < 0
            else "Conciliado" if application.historical_balance_usd <= CASH_EPSILON
            else "Conciliación parcial" if remitted > CASH_EPSILON
            else "No conciliado"
        )
        application.deposit_match_reason = _(
            "Aplicación: {0} US$ aplicados al crédito; ajuste {1} US$; {2} US$ vinculados a depósitos; {3} US$ pendientes de evidencia de depósito."
        ).format(
            money_float(applied), adjustment, remitted, application.historical_balance_usd,
        )
        apps_by_period[application.historical_period].append(application)

    for period in historical_periods.values():
        related = apps_by_period[period.name]
        applied = money_float(sum_money(net_amount(row) for row in related))
        remitted = money_float(sum_money(row.historical_remitted_usd for row in related))
        adjustment = money_float(sum_money(rounding_by_application[row.name] for row in related))
        fingerprint_data = [
            {
                "application_id": row.name,
                "amount_usd": net_amount(row),
                "deposits": sorted(
                    deposits_by_application[row.name],
                    key=lambda item: (
                        clean_text(item["referencia"]),
                        clean_text(item["comprobante"]),
                        clean_text(item["fecha"]),
                        flt(item["importe_usd"]),
                    ),
                ),
            }
            for row in sorted(related, key=lambda item: item.name)
        ]
        fingerprint = hashlib.sha256(
            json.dumps(fingerprint_data, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        if period.status == "Cerrado" and (
            not same_amount(period.applied_usd, applied)
            or not same_amount(period.remitted_usd, remitted)
            or abs(flt(period.rounding_adjustment_usd) - adjustment) > CASH_EPSILON
            or (
                period.historical_fingerprint
                and period.historical_fingerprint != fingerprint
            )
            or bool(unclassified_deposits_by_period[period.name])
        ):
            frappe.throw(
                _("El período histórico {0} está cerrado y su conciliación cambiaría.").format(period.name)
            )
        period.expected_usd = 0
        period.expected_nio = 0
        period.deducted_usd = 0
        period.deducted_nio = 0
        period.applied_usd = applied
        period.applied_nio = 0
        period.remitted_usd = remitted
        period.remitted_nio = 0
        period.fx_variance_usd = 0
        period.rounding_adjustment_usd = adjustment
        period.unassigned_deposit_usd = money_float(sum_money(
            allocation["deposit_meta"][deposit_id]["account"].unclassified_usd
            for deposit_id in unclassified_deposits_by_period[period.name]
        ))
        period.historical_fingerprint = fingerprint
        period.exception_count = sum(
            row.deposit_match_status not in SETTLED_APPLICATION_STATUSES for row in related
        ) + len(unclassified_deposits_by_period[period.name])
        if period.status != "Cerrado":
            # A native amount may round to zero USD without needing an
            # adjustment. It must not unsettle the other, fully compensated rows.
            period.status = (
                "Conciliado" if related and applied == 0 and any(money(row.get("application_adjustment_usd")) > 0 for row in related)
                else historical_status(applied + adjustment, remitted)
            )
            if period.status == "Conciliado" and any(
                    row.deposit_match_status not in SETTLED_APPLICATION_STATUSES for row in related):
                # An excess on one application cannot settle another's shortfall.
                period.status = "Parcial"
        with totals_context.use():
            if period.status == "Cerrado":
                with period_write_action("reconcile"):
                    _save_reconciled_document(period)
            else:
                _save_reconciled_document(period)


def _equivalent_amount(target, source, amount_usd):
    if (
        source.currency == "USD"
        and flt(target.expected_usd) > AMOUNT_TOLERANCE
        and flt(target.expected_nio) > AMOUNT_TOLERANCE
    ):
        return "NIO", money_float(
            decimal_value(amount_usd) * decimal_value(target.expected_nio)
            / decimal_value(target.expected_usd)
        )
    if (
        source.currency == "NIO"
        and flt(target.expected_nio) > AMOUNT_TOLERANCE
        and flt(target.expected_usd) > AMOUNT_TOLERANCE
    ):
        return "USD", money_float(
            decimal_value(amount_usd) * decimal_value(target.expected_usd)
            / decimal_value(target.expected_nio)
        )
    return None, 0
