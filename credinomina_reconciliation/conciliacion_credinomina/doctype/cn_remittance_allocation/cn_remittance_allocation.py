import json

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt, now_datetime

from credinomina_reconciliation.parsers import (
    SourceFileError, clean_text, file_sha256, normalize_returned_credit_number, parse_collection_file,
)
from credinomina_reconciliation.client_registry import load_client_index
from credinomina_reconciliation.deposit_identity import load_detail_loan_clients
from credinomina_reconciliation.paying_employers import allowed_employers, choose_detail_client
from credinomina_reconciliation.reconciliation import remittance_fx_basis
from credinomina_reconciliation.tolerance_items import CATEGORY as TOLERANCE_CATEGORY
from credinomina_reconciliation.remittance_periods import selected_periods
from credinomina_reconciliation.rounding import (
    MONEY_EPSILON, decimal_value, money, money_float,
)


@frappe.whitelist()
def get_pending_targets(remittance_name, targets=None, detail_row_name=None, selected_ids=None):
    from credinomina_reconciliation.remittance_selection import get_pending_targets as load
    return load(remittance_name, targets, detail_row_name=detail_row_name, selected_ids=selected_ids)


@frappe.whitelist()
def get_detail_credits(remittance_name, detail_row_name):
    from credinomina_reconciliation.remittance_credit_selection import get_detail_credits as load
    return load(remittance_name, detail_row_name)


@frappe.whitelist()
def get_linked_complementary_items(remittance_name):
    """Return only readable items explicitly linked to this saved deposit."""
    from credinomina_reconciliation.report_records import PAGE_SIZE, records

    document = frappe.get_doc("CN Remittance Allocation", remittance_name)
    document.check_permission("read")
    if not frappe.has_permission("CN Complementary Item", "read"):
        frappe.throw(_("No tiene permiso para consultar partidas complementarias."), frappe.PermissionError)

    names = {row.get("complementary_item") for row in document.get("targets") or []}
    names.update(row.get("difference_core_item") for row in document.get("detail_rows") or [])
    try:
        allocation = json.loads(document.get("allocation_detail") or "[]")
    except (TypeError, ValueError):
        frappe.throw(_("No se puede consultar las partidas: el detalle de conciliación no es válido."))
    if not isinstance(allocation, list):
        frappe.throw(_("No se puede consultar las partidas: el detalle de conciliación no es válido."))
    names.update(entry.get("partida") for entry in allocation if isinstance(entry, dict)
                 and entry.get("tipo") == "Partida complementaria")
    names.discard(None)
    names.discard("")

    visible = {row.name for row in records("CN Complementary Item", fields=["name"],
        or_filters={"registered_deposit": document.name, "origin_deposit": document.name})}
    ordered = sorted(names)
    for offset in range(0, len(ordered), PAGE_SIZE):
        visible.update(row.name for row in records("CN Complementary Item", fields=["name"],
            filters={"name": ["in", ordered[offset:offset + PAGE_SIZE]]}))
    return sorted(visible)


@frappe.whitelist(methods=["POST"])
def set_detail_credit(remittance_name, detail_row_name, portfolio_row_name, modified):
    from credinomina_reconciliation.remittance_credit_selection import set_detail_credit as assign
    return assign(remittance_name, detail_row_name, portfolio_row_name, modified)


class CNRemittanceAllocation(Document):
    def _save(self, *args, **kwargs):
        # Take the company lock before Frappe's document FOR UPDATE. A normal
        # input edit must invalidate cash snapshots just like reconciliation;
        # taking it in before_update_after_submit would reverse the lock order.
        if self.get('name') and not self.is_new():
            previous = frappe.get_doc(self.doctype, self.name)
            if (self.docstatus == 1 or previous.docstatus == 1) and (
                    self.docstatus != previous.docstatus or self._reconciliation_inputs_changed(previous)):
                self.check_permission('write')
                from credinomina_reconciliation.deposit_reconciliation import lock_cash_pool
                from credinomina_reconciliation.paying_employers import reconciliation_companies
                owners = {previous.get('employer'), self.get('employer')} - {None, ''}
                lock_cash_pool({company for owner in owners for company in reconciliation_companies(owner)})
        return super()._save(*args, **kwargs)

    def insert(self, *args, **kwargs):
        # Frappe validates links before before_insert/validate. Repair only the
        # recovery snapshot, without bypassing normal link validation.
        from credinomina_reconciliation.remittance_restore import prepare_restore
        removed = prepare_restore(self)
        document = super().insert(*args, **kwargs)
        if removed:
            from frappe.utils import escape_html
            document.add_comment("Edit", _(
                "Restauración del histórico: se retiraron destinos de partidas "
                "complementarias anuladas o eliminadas: {0}. "
                "El depósito conserva su origen contable y requiere revisión y conciliación."
            ).format(escape_html(json.dumps(removed, ensure_ascii=False, default=str))))
            frappe.msgprint(_(
                "Se restauró el depósito en borrador, conservando su origen contable. "
                "Se retiraron destinos anulados o eliminados; revise el historial y vuelva a conciliar."
            ))
        return document

    def autoname(self):
        from credinomina_reconciliation.deposit_naming import new_deposit_name
        self.name = new_deposit_name(self.deposit_date)

    def validate(self):
        previous = self.get_doc_before_save()
        from credinomina_reconciliation.deposit_difference import guard_rows
        guard_rows(self, previous)
        from credinomina_reconciliation.difference_reasons import only_detail_reasons_changed
        if only_detail_reasons_changed(self, previous):
            return
        from credinomina_reconciliation.accounting_deposits import validate_evidence
        validate_evidence(self, previous)
        from credinomina_reconciliation.deposit_draft_state import reset_unexecuted
        unexecuted = reset_unexecuted(self, previous)
        if previous and self.get("reconciliation_identity") != previous.get("reconciliation_identity"):
            frappe.throw(_("No se puede modificar la identidad interna del depósito."))
        self.deposit_reference = clean_text(self.deposit_reference)
        self.deposit_voucher = clean_text(self.deposit_voucher)
        self._validate_deposit()
        if unexecuted:
            self.unallocated_usd = self.amount_usd
            self.unclassified_usd = self.amount_usd
        self._invalidate_changed_detail_credits()
        from credinomina_reconciliation.detail_balances import update_detail_balances, assert_detail_capacity
        update_detail_balances(self)
        assert_detail_capacity(self)
        self._update_financial_status()
        self._update_coverage_totals()

    def _update_financial_status(self):
        from credinomina_reconciliation.deposit_presentation import reconciliation_status
        self.financial_status = reconciliation_status(self)

    def _update_coverage_totals(self):
        from credinomina_reconciliation.deposit_presentation import coverage_totals
        self.update(coverage_totals(self))

    def _invalidate_changed_detail_credits(self):
        previous = self.get_doc_before_save()
        if not previous:
            return
        old_rows = {row.get("name"): row for row in previous.get("detail_rows") or []}
        for row in self.get("detail_rows") or []:
            old = old_rows.get(row.get("name"))
            row.loan_number = clean_text(row.get("loan_number"))
            if not old or (row.loan_number == clean_text(old.get("loan_number"))
                           and row.get("employer") == old.get("employer")):
                continue
            if self.flags.get("portfolio_selected_detail") != row.name:
                row.loan_selection_snapshot = None
                row.loan_selection_note = _("{0} — {1}: {2} → {3}. Edición manual.").format(
                    now_datetime(), frappe.session.user,
                    old.get("loan_number") or _("Sin crédito"), row.loan_number or _("Sin crédito"),
                )
            row.match_status = "Pendiente"
            row.match_reason = _("Crédito actualizado; pendiente de conciliación.")
            row.matched_targets = "[]"
            row.matched_targets_summary = _("Use Conciliar para actualizar los destinos. Revise los destinos manuales si cambió el crédito.")
            self.detail_status = "Cargado; pendiente de conciliación"
            self.result = "Pendiente"

    def _validate_deposit(self, *, reversing=False):
        from credinomina_reconciliation.deposit_accounting_sources import is_linked_origin, assert_usable_cash
        if is_linked_origin(self) and (self.docstatus == 1 or any(self.get(field) for field in (
                "targets", "detail_rows", "detail_file", "detail_periods")) or money(self.get("allocated_usd"))):
            assert_usable_cash(self)
        if self.docstatus == 1 and self.get('cash_identity_status') in {'Revisar identidad', 'Origen vinculado'}:
            frappe.throw(_("Revise primero la identidad del efectivo. Un origen vinculado no constituye otro depósito."))
        allowed = allowed_employers(self.employer)
        self.deposit_amount = money(self.deposit_amount)
        if not self.deposit_date:
            frappe.throw(_("Indique la fecha real del depósito."))
        if self.docstatus == 1:
            self._assert_open_related_periods()
        if not self.employer and (self.docstatus != 0 or not self.get("accounting_source_key")):
            frappe.throw(_("Indique la empresa del depósito."))
        if self.get("detail_rows"):
            from credinomina_reconciliation.remittance_credit_selection import complete_detail_clients
            for row in self.detail_rows:
                if not any(clean_text(row.get(field)) for field in (
                    "loan_number", "national_id", "client_number", "employee_number", "client_name",
                )):
                    frappe.throw(_("Fila {0}: indique al menos un identificador del cliente.").format(row.idx))
                if row.get("employer") and row.employer not in allowed:
                    frappe.throw(_("La empresa del detalle no está autorizada por la empresa pagadora."))
                if row.get("manual_client_override"):
                    if row.get("row_kind") == "Diferencia documentada":
                        frappe.throw(_("La opción No validar cliente solo se permite en filas de detalle."))
            # Historical company membership is proved by portfolio/application
            # evidence; today's master company must not exclude transferred staff.
            clients = load_client_index()
            loans = load_detail_loan_clients(self.detail_rows, clients, allowed)
            complete_detail_clients(self.detail_rows, clients, self.employer, allowed, loans)
        selected = [row.period for row in self.get("detail_periods") or []]
        if len(selected) != len(set(selected)):
            frappe.throw(_("No repita períodos en Períodos del detalle."))
        from credinomina_reconciliation.remittance_validation import TargetValidationContext
        context = TargetValidationContext(self.targets or [], self.get("detail_periods") or [])
        self.applied_usd = money(0)
        for row in self.get("detail_periods") or []:
            period = context.periods.get(row.period)
            if not period or period.employer not in allowed:
                frappe.throw(_("El período del detalle debe pertenecer a la pagadora o a una empresa autorizada."))
            if period.status == "Cerrado":
                frappe.throw(_("No se puede asignar un detalle a un período cerrado."))
            row.employer = period.employer
            row.applied_usd = money(period.applied_usd)
            self.applied_usd += row.applied_usd
        if money(self.deposit_amount) <= 0:
            frappe.throw(_("El importe del depósito debe ser mayor que cero."))
        if self.deposit_currency == "NIO":
            if flt(self.fx_rate) <= 0:
                frappe.throw(_("Para un depósito en C$ indique la tasa C$/US$."))
            equivalent = money_float(decimal_value(self.deposit_amount) / decimal_value(self.fx_rate))
        elif self.deposit_currency == "USD":
            equivalent = money_float(self.deposit_amount)
        else:
            frappe.throw(_("La moneda del depósito debe ser USD o NIO."))
        if not reversing and self.docstatus == 1 and money(equivalent) + MONEY_EPSILON < (
                money(self.get('allocated_usd')) + money(self.get('justified_surplus_usd'))):
            frappe.throw(_("El equivalente en US$ es menor que el efectivo ya distribuido o reservado. "
                "Desconcilie y revise sus destinos y saldos a favor antes de cambiar el importe o la tasa."))
        self.amount_usd = equivalent
        duplicates = frappe.get_all(
            "CN Remittance Allocation",
            filters={
                "docstatus": 1,
                "consolidated_deposit": ["is", "not set"],
                "employer": self.employer,
                "deposit_reference": self.deposit_reference,
                "deposit_date": self.deposit_date,
                "deposit_currency": self.deposit_currency,
                "deposit_amount": self.deposit_amount,
            },
            fields=["name", "deposit_voucher", "bank_account", "source_description"],
        )
        if not (self.docstatus == 0 and self.get("accounting_source_key")) and any(
            row.name != self.name
            and clean_text(row.deposit_voucher) == self.deposit_voucher
            and (row.get('bank_account') == self.bank_account or 'NO IDENTIFICADA' in {row.get('bank_account'), self.bank_account})
            for row in duplicates
        ) and self.get('cash_identity_status') != 'Depósito independiente verificado':
            frappe.throw(_("Este depósito ya fue registrado. Si son dos depósitos distintos, indique comprobantes diferentes."))
        assigned = decimal_value(0)
        details_by_name = {}
        for row in self.detail_rows or []:
            details_by_name.setdefault(row.name, row)
        for target in self.targets or []:
            self._validate_target(target, context=context)
            detail_row = details_by_name.get(target.get("detail_row"))
            if target.get("detail_row") and not detail_row:
                frappe.throw(_("La fila de detalle vinculada ya no existe en este depósito. Quite el vínculo y vuelva a seleccionar la fila."))
            target.detail_row_label = (
                _("Fila {0} · {1}").format(detail_row.source_row or detail_row.idx, detail_row.client_name)
                if detail_row else ""
            )
            target_period = target.period
            if target.historical_application:
                target_period = context.applications[target.historical_application].historical_period
            if target.complementary_item:
                target_period = context.complements[target.complementary_item].period
            target_employer = context.period_value(target_period, "employer")
            if target.complementary_item:
                complementary = context.complements[target.complementary_item]
                target_employer = complementary.employer or target_employer
                if complementary.generic_distribution:
                    from credinomina_reconciliation.complementary_distribution import company_scope
                    complementary = context.generic_item(target.complementary_item)
                    scope = company_scope(complementary) & allowed
                    company = (detail_row.get("employer") if detail_row else None) or target.get("employer")
                    if not company and len(scope) == 1:
                        company = next(iter(scope))
                    if not company or company not in scope:
                        frappe.throw(_("Indique una empresa de destino autorizada para la partida genérica."))
                    target.employer = company
                    target_employer = company
            if target_employer and target_employer not in allowed:
                frappe.throw(_("Un destino pertenece a una empresa no autorizada por la pagadora."))
            assigned += money(target.amount_usd)
        from credinomina_reconciliation.client_credit import load_credits
        client_reserved = sum((money(item.amount_usd) for item in load_credits([self.name])), money(0)) if self.name and self.docstatus == 1 else money(0)
        if not reversing and assigned > money(equivalent) - client_reserved + MONEY_EPSILON:
            if client_reserved:
                frappe.throw(_("Los destinos usan efectivo reservado como saldo a favor. Ese saldo no está disponible para nuevos pagos."))
            frappe.throw(_("Los destinos superan el importe del depósito en US$."))
        from credinomina_reconciliation.remittance_portfolio import update_detail_portfolio
        update_detail_portfolio(self)

    @staticmethod
    def _validate_target(target, *, context=None):
        target.amount_usd = money(target.amount_usd)
        target.row_key = clean_text(target.row_key)
        target.historical_application = clean_text(target.historical_application)
        if not money(target.amount_usd) or (money(target.amount_usd) < 0 and not target.complementary_item):
            frappe.throw(_("Solo una partida complementaria puede tener importe negativo; el importe no puede ser cero."))
        collection_target = bool(target.row_key)
        target_count = sum(
            bool(value)
            for value in (collection_target, target.historical_application, target.complementary_item)
        )
        if target_count != 1:
            frappe.throw(
                _("Elija una cobranza, una aplicación histórica o una partida complementaria.")
            )
        if collection_target:
            if not target.period or not target.row_key:
                frappe.throw(_("Indique tanto el periodo como la Fila ID de cobranza."))
            if context is not None:
                period, row_counts = context.collection(target.period)
                match_count = row_counts[target.row_key]
            else:
                period = frappe.get_doc("CN Reconciliation Period", target.period)
                match_count = sum(row.row_key == target.row_key for row in period.collection_rows)
            if period.reconciliation_mode == "Historica":
                frappe.throw(_("En un período histórico distribuya hacia la aplicación, no hacia una fila de cobranza."))
            if period.status == "Cerrado":
                frappe.throw(_("El período de cobranza está cerrado."))
            if match_count != 1:
                frappe.throw(_("La Fila ID no identifica una cobranza unica en el periodo."))
        elif target.historical_application:
            if target.period or target.row_key:
                frappe.throw(_("No combine una aplicación histórica con un destino de cobranza."))
            application = context.applications.get(target.historical_application) if context is not None else frappe.db.get_value(
                "CN Source Row", target.historical_application,
                ["event_type", "historical_period", "currency", "effective"], as_dict=True,
            )
            if (
                not application or application.event_type != "Aplicacion"
                or not application.historical_period or application.currency != "USD"
                or not application.effective
            ):
                frappe.throw(_("El ID no corresponde a una aplicación histórica en US$."))
            status = context.period_value(application.historical_period, "status") if context is not None else frappe.db.get_value(
                "CN Reconciliation Period", application.historical_period, "status"
            )
            if status == "Cerrado":
                frappe.throw(_("El período histórico de la aplicación está cerrado."))
        else:
            if target.period or target.row_key:
                frappe.throw(_("No combine una partida complementaria con una fila de cobranza."))
            complementary = context.complements.get(target.complementary_item) if context is not None else frappe.db.get_value(
                "CN Complementary Item", target.complementary_item,
                ["docstatus", "period", "amount_usd", "category", "origin_deposit"], as_dict=True,
            )
            if not complementary or complementary.docstatus != 1:
                frappe.throw(_("Confirme primero la partida complementaria."))
            if complementary.get('origin_deposit') or complementary.category == 'Vinculado a depósito':
                frappe.throw(_("El origen contable vinculado es evidencia del depósito; no puede asignarse también como destino."))
            if complementary.category in {"Saldo a favor de la empresa", "Saldo a favor del cliente"}:
                frappe.throw(_("El saldo a favor se vincula desde la partida al depósito; no se asigna como pago en Destinos."))
            if complementary.category == TOLERANCE_CATEGORY:
                frappe.throw(_("La diferencia por tolerancia ya se aplica automáticamente; no se puede agregar a Destinos."))
            if complementary.category == "Ajuste de aplicación":
                frappe.throw(_("El ajuste reduce la aplicación; no puede asignarse también como destino de un depósito."))
            if complementary.category == "Compensación entre partidas":
                frappe.throw(_("Una compensación entre partidas no es un destino de depósito."))
            if money(target.amount_usd) * money(complementary.amount_usd) <= 0 or abs(money(target.amount_usd)) > abs(money(complementary.amount_usd)):
                frappe.throw(_("El destino debe tener el signo de la partida complementaria y no superar su importe."))
            status = context.period_value(complementary.period, "status") if context is not None else (
                frappe.db.get_value(
                    "CN Reconciliation Period", complementary.period, "status"
                ) if complementary.period else None
            )
            if status == "Cerrado":
                frappe.throw(_("El período de la partida complementaria está cerrado."))

    def before_cancel(self):
        from credinomina_reconciliation.accounting_evidence import guard_imported_removal
        guard_imported_removal(self, "cancelar")
        self._assert_can_reverse_distribution()
        self.financial_status = "No participa"

    def on_trash(self):
        from credinomina_reconciliation.accounting_evidence import guard_imported_removal
        guard_imported_removal(self, "eliminar")

    def _assert_can_reverse_distribution(self):
        from credinomina_reconciliation.client_credit import guard_detail_replacement
        guard_detail_replacement(self, operation="cancelar el depósito")
        self._assert_open_related_periods()
        for target in self.targets or []:
            self._check_open_target(target)

    @staticmethod
    def _check_open_target(target):
        if target.period and frappe.db.get_value(
            "CN Reconciliation Period", target.period, "status"
        ) == "Cerrado":
            frappe.throw(_("No se puede cancelar un depósito de un periodo cerrado."))
        if target.historical_application:
            period = frappe.db.get_value(
                "CN Source Row", target.historical_application, "historical_period"
            )
            if period and frappe.db.get_value(
                "CN Reconciliation Period", period, "status"
            ) == "Cerrado":
                frappe.throw(_("No se puede cancelar una distribución histórica cerrada."))

    def _assert_open_related_periods(self):
        from credinomina_reconciliation.remittance_validation import allocation_has_closed_period
        persisted = frappe.db.get_value(self.doctype, self.name, "allocation_detail")
        if allocation_has_closed_period(json.loads(persisted or "[]")):
            frappe.throw(_("El depósito participa en un período cerrado; no se puede modificar ni cancelar."))

    def on_cancel(self):
        self._reconcile()

    def before_update_after_submit(self):
        previous = self.get_doc_before_save()
        from credinomina_reconciliation.deposit_difference import guard_rows
        guard_rows(self, previous)
        from credinomina_reconciliation.difference_reasons import only_detail_reasons_changed
        if only_detail_reasons_changed(self, previous):
            return
        from credinomina_reconciliation.accounting_deposits import validate_evidence
        validate_evidence(self, previous)
        from credinomina_reconciliation.client_credit import guard_deposit_changes
        guard_deposit_changes(self, previous)
        if previous:
            # These are server-recorded results, not editable reconciliation
            # inputs. A late detail (or a form sending empty/zero defaults)
            # must not clear cash already distributed or classified. Only the
            # explicit reconciliation writes new results directly to the DB.
            self.update({fieldname: previous.get(fieldname) for fieldname in (
                "allocated_usd", "unallocated_usd", "justified_surplus_usd",
                "unclassified_usd", "allocation_detail", "inherited_exception_comment",
                "result",
            )})
        self.deposit_reference = clean_text(self.deposit_reference)
        self.deposit_voucher = clean_text(self.deposit_voucher)
        self._validate_deposit()
        self._invalidate_changed_detail_credits()
        if previous and self._reconciliation_inputs_changed(previous):
            self.result = "Pendiente"
        from credinomina_reconciliation.detail_balances import update_detail_balances
        update_detail_balances(self)

        self._update_financial_status()
        self._update_coverage_totals()

    def _reconciliation_inputs_changed(self, previous):
        def input_value(document, fieldname):
            value = document.get(fieldname)
            if fieldname == "deposit_amount":
                return money(value)
            if fieldname == "fx_rate":
                return decimal_value(value)
            if fieldname in {"apply_fifo", "allow_manual_other_periods"}:
                return cint(value)
            return str(value or "")

        fields = (
            "employer", "deposit_reference", "deposit_voucher", "deposit_date",
            "deposit_currency", "deposit_amount", "fx_rate",
            "detail_file", "detail_hash", "allow_manual_other_periods", "apply_fifo",
        )
        if any(
            input_value(self, fieldname) != input_value(previous, fieldname)
            for fieldname in fields
        ):
            return True
        if set(selected_periods(self)) != set(selected_periods(previous)):
            return True
        target_fields = (
            "period", "row_key", "historical_application", "complementary_item",
            "amount_usd", "detail_row", "employer",
        )
        current_targets = [
            tuple(money(target.get(fieldname)) if fieldname == "amount_usd"
                  else str(target.get(fieldname) or "") for fieldname in target_fields)
            for target in self.targets or []
        ]
        previous_targets = [
            tuple(money(target.get(fieldname)) if fieldname == "amount_usd"
                  else str(target.get(fieldname) or "") for fieldname in target_fields)
            for target in previous.targets or []
        ]
        if current_targets != previous_targets:
            return True
        detail_fields = ("name", "employer", "client", "client_number", "client_name", "loan_number",
                         "national_id", "employee_number", "installment_number", "application_reference", "row_key",
                         "deducted_usd", "deducted_nio", "manual_reconciliation_required", "manual_client_override", "row_kind",
                         "difference_basis", "difference_amount_usd", "difference_core_item")
        def detail_identity(document):
            return [tuple(money(row.get(field)) if field in {"deducted_usd", "deducted_nio", "difference_amount_usd"}
                          else cint(row.get(field)) if field in {"manual_reconciliation_required", "manual_client_override"}
                          else str(row.get(field) or "") for field in detail_fields)
                    for row in (document.get("detail_rows") or [])]
        return detail_identity(self) != detail_identity(previous)

    def _reconcile(self, progress=None):
        from credinomina_reconciliation.complementary_cancellation import _deposit_periods
        from credinomina_reconciliation.deposit_reconciliation import lock_cash_pool
        from credinomina_reconciliation.paying_employers import reconciliation_companies
        from credinomina_reconciliation.conciliacion_credinomina.doctype.cn_accounting_import.cn_accounting_import import (
            _reconcile_sources,
        )
        if not self.employer:
            frappe.throw(_("Indique la empresa del depósito antes de conciliar."))
        if not frappe.has_permission("CN Accounting Import", "write"):
            frappe.throw(_("No tiene permiso para conciliar importaciones."), frappe.PermissionError)
        companies = reconciliation_companies(self.employer)
        lock_cash_pool(companies)
        # On cancellation the deposit is already excluded from confirmed cash.
        # Only its saved distributions need to be removed from period balances.
        previous = self.get_doc_before_save() or self
        names = sorted(_deposit_periods([previous], posted_only=True))
        if not names:
            return
        periods = {row.name: row for row in frappe.get_all(
            "CN Reconciliation Period", filters={"name": ["in", names]},
            fields=["name", "employer", "status"], limit_page_length=0,
        )}
        for name in names:
            if name not in periods or periods[name].employer not in companies:
                frappe.throw(_("Revise el período {0} y su empresa antes de cancelar el depósito.").format(name))
            if periods[name].status == "Cerrado":
                frappe.throw(_("Reabra el período {0} antes de cancelar el depósito.").format(name))
        for name in names:
            _reconcile_sources(periods[name].employer, period_name=name, preserve_deposits=True, progress=progress)


@frappe.whitelist(methods=["POST"])
def correct_deposit_data(remittance_name: str, modified: str, employer: str,
                         deposit_date: str, deposit_reference: str, reason: str,
                         deposit_amount=None, bank_account=None):
    """Correct submitted deposit data through a validated, audited server action."""
    from credinomina_reconciliation.client_credit import lock_credit_deposit
    from frappe.utils import getdate

    document = lock_credit_deposit(remittance_name)
    document.check_permission("write")
    if document.docstatus != 1:
        frappe.throw(_("Solo se pueden corregir datos de un depósito enviado."))
    if str(document.modified) != str(modified):
        frappe.throw(_("El depósito cambió. Recárguelo antes de corregir sus datos."))
    employer, deposit_reference, reason = map(clean_text, (employer, deposit_reference, reason))
    if not all((employer, deposit_date, deposit_reference, reason)):
        frappe.throw(_("Indique empresa, fecha, referencia y motivo de la corrección."))
    frappe.get_doc("CN Employer", employer).check_permission("read")
    corrected_amount = money(document.deposit_amount if deposit_amount is None else deposit_amount)
    if corrected_amount <= 0:
        frappe.throw(_("El importe del depósito debe ser mayor que cero."))
    corrected_usd = None
    if document.deposit_currency == "USD":
        corrected_usd = corrected_amount
    elif document.deposit_currency == "NIO" and decimal_value(document.fx_rate) > 0:
        corrected_usd = money(decimal_value(corrected_amount) / decimal_value(document.fx_rate))
    if corrected_usd is not None and corrected_usd + MONEY_EPSILON < (
        money(document.allocated_usd) + money(document.justified_surplus_usd)
    ):
        frappe.throw(_("El nuevo importe es menor que el efectivo ya distribuido o reservado. Desconcilie y revise primero sus destinos y saldos a favor."))
    values = {"employer": employer, "deposit_date": getdate(deposit_date),
              "deposit_reference": deposit_reference, "deposit_amount": corrected_amount}
    if bank_account is not None:
        bank_account = clean_text(bank_account)
        if bank_account:
            frappe.get_doc('CN Bank Account', bank_account).check_permission('read')
        values['bank_account'] = bank_account
    def changed(field, value):
        if field == "deposit_amount":
            return money(document.get(field)) != value
        return str(document.get(field) or "") != str(value)

    changes = ["{0}: {1} → {2}".format(field, document.get(field), value)
               for field, value in values.items()
               if changed(field, value)]
    if not changes:
        return {"name": document.name}
    document.update(values)
    # Only this endpoint may bypass Frappe's field lock. Save still runs the
    # deposit validators, credit guards, pending-result hook and versioning.
    document.flags.ignore_validate_update_after_submit = True
    document.save()
    document.add_comment("Comment", _("Corrección de datos del depósito: {0}. Motivo: {1}").format(
        "; ".join(changes), reason,
    ))
    return {"name": document.name}


def _deposit_detail_difference(document):
    """Compare original detail amounts with cash, rounding each row to cents."""
    if not document.detail_rows:
        frappe.throw(_("Cargue el detalle del depósito antes de crear una partida por su diferencia."))
    rate = decimal_value(document.fx_rate)
    total = money(0)
    for row in document.detail_rows:
        usd, nio = money(row.get("deducted_usd")), money(row.get("deducted_nio"))
        if usd < 0 or nio < 0:
            frappe.throw(_("Revise los importes negativos de la fila {0} del detalle.").format(row.idx))
        if usd > 0:
            amount = usd
        elif nio > 0:
            if rate <= 0:
                frappe.throw(_("Complete la tasa C$/US$ para comparar el depósito con el detalle."))
            amount = money(nio / rate)
        else:
            amount = (money(row.get("amount_usd"))
                      if row.get("deducted_usd") is None and row.get("deducted_nio") is None else money(0))
        if amount < 0:
            frappe.throw(_("Revise el importe de la fila {0} del detalle.").format(row.idx))
        total += amount
    return money(document.amount_usd) - total


@frappe.whitelist(methods=["POST"])
def create_complementary_item(remittance_name: str, modified: str, values, from_detail_difference: int = 0):
    """Legacy endpoint retained for stale clients; never create manual movements."""
    frappe.throw(_("Use Clasificar / documentar diferencia. Las partidas nuevas deben proceder del core."))


@frappe.whitelist(methods=["POST"])
def create_client_credit_items_bulk(remittance_name: str, modified: str, rows,
                                    reason_type: str, description: str,
                                    credit_treatment: str, credit_assigned_to: str,
                                    credit_commitment_date: str, posting_date: str):
    """Legacy endpoint retained for stale clients; never create manual movements."""
    frappe.throw(_("Use Clasificar / documentar diferencia. Las partidas nuevas deben proceder del core."))


@frappe.whitelist(methods=["POST"])
def reconcile_remittance(remittance_name: str, progress_id: str = "", reason: str = ""):
    """Run reconciliation only when the user explicitly requests it."""
    for attempt in range(3):
        try:
            return _reconcile_remittance(remittance_name, progress_id, reason)
        except frappe.QueryDeadlockError:
            if attempt == 2:
                raise
            # A retry must read a new snapshot and replay the whole
            # reconciliation, including any rows written before the conflict.
            frappe.db.rollback()


def _reconcile_remittance(remittance_name: str, progress_id: str = "", reason: str = ""):
    document = frappe.get_doc("CN Remittance Allocation", remittance_name)
    document.check_permission("write")
    if document.docstatus != 1:
        frappe.throw(_("Confirme el depósito antes de conciliarlo."))

    def progress(percent, message):
        if progress_id:
            frappe.publish_realtime(
                "cn_remittance_reconciliation_progress",
                {"remittance_name": document.name, "progress_id": progress_id,
                 "percent": percent, "message": message},
                user=frappe.session.user,
            )
    from credinomina_reconciliation.deposit_reconciliation import reconcile_deposit
    from credinomina_reconciliation.reconciliation_audit import audit_reason
    with audit_reason("Conciliar depósito", reason):
        return reconcile_deposit(document, progress=progress)


@frappe.whitelist(methods=["POST"])
def import_remittance_detail(remittance_name: str):
    """Store the company's per-client deductions; reconciliation remains auditable."""
    document = frappe.get_doc("CN Remittance Allocation", remittance_name)
    document.check_permission("write")
    from credinomina_reconciliation.deposit_accounting_sources import assert_usable_cash
    assert_usable_cash(document)
    if not document.deposit_date or document.docstatus == 2:
        frappe.throw(_("Registre primero un depósito válido."))
    source_url = document.detail_file or document.support_file
    if not source_url:
        frappe.throw(_("Adjunte el archivo de detalle por cliente."))
    files = frappe.get_all(
        "File",
        filters={
            "file_url": source_url,
            "attached_to_doctype": document.doctype,
            "attached_to_name": document.name,
        },
        pluck="name", limit_page_length=1,
    )
    if not files:
        frappe.throw(_("El detalle debe estar adjunto a este depósito."))
    file_doc = frappe.get_doc("File", files[0])
    content = file_doc.get_content()
    if isinstance(content, str):
        content = content.encode("utf-8")
    try:
        records = parse_collection_file(
            file_doc.file_name, content,
            require_deduction=True, keep_zero_rows=True, require_identity=True,
        )
    except SourceFileError as exc:
        frappe.throw(str(exc), title=_("Detalle de depósito inválido"))
    for record in records:
        record["loan_number"] = normalize_returned_credit_number(record.get("loan_number"))
    _apply_remittance_detail(document, records, content, source_url)
    return {
        "deposit": document.name,
        "rows": len(records),
        "detail_status": document.detail_status,
    }


def _apply_remittance_detail(document, records, content, source_url, origin="Archivo importado"):
    from credinomina_reconciliation.client_credit import guard_detail_replacement
    from credinomina_reconciliation.remittance_detail import detail_amount_usd
    from credinomina_reconciliation.rounding import sum_money
    detail_hash = file_sha256(content)
    if (document.detail_hash == detail_hash and document.get("detail_rows")
            and document.get("detail_source_file") == source_url):
        # Importing identical bytes must not replace child identities, confirmed
        # client/credit choices, manual links or reconciliation evidence.
        return
    guard_detail_replacement(document)
    from credinomina_reconciliation.deposit_reconciliation import entries
    if document.get("detail_rows") and any(entry.get("fila_detalle") for entry in entries(document.get("allocation_detail"))):
        frappe.throw(_("El depósito tiene filas conciliadas. Conserve el archivo actual; para reemplazarlo por uno distinto, "
            "desconcilie explícitamente el depósito antes de cambiar su detalle."))
    from credinomina_reconciliation.remittance_detail_preservation import preserved_rows
    allowed = allowed_employers(document.employer)
    clients = load_client_index()
    loans = load_detail_loan_clients(records, clients, allowed)
    rate = flt(document.get("fx_rate")) if remittance_fx_basis(document) else 0
    amounts, candidates = [], []
    for record in records:
        client, identity_reason = choose_detail_client(record, clients, document.employer, allowed, loans)
        amount, explanation = detail_amount_usd(record, rate)
        amounts.append(amount)
        candidates.append({
            key: record.get(key) for key in (
                "source_row", "row_key", "client_number", "employee_number", "client_name",
                "national_id", "loan_number", "installment_number",
                "application_reference", "comments", "application_comment",
                "deducted_usd", "deducted_nio",
            )
        } | {
            "client": client["name"] if client else "",
            "employer": client.get("employer") if client else record.get("employer") or "",
            "identity_reason": identity_reason,
            "client_number": record.get("client_number") or (client.get("client_number") if client else ""),
            "client_name": record.get("client_name") or (client.get("client_name") if client else ""),
            # Calculate the imported value without assigning cash or reconciling.
            "amount_usd": amount,
            "linked_usd": 0,
            "client_credit_usd": 0,
            "company_credit_usd": 0,
            "pending_usd": amount,
            "match_status": "Revisar" if not client else "Pendiente" if amount else "No deducido" if explanation == "No deducido" else "Revisar",
            "match_reason": identity_reason if not client else explanation + ("; pendiente de conciliación" if amount else ""),
            "matched_targets": "[]",
        })
    replacement = preserved_rows(document, candidates)
    document.set("detail_rows", [])
    for index, row in enumerate(replacement, 1):
        document.append("detail_rows", row).idx = index
    from credinomina_reconciliation.remittance_portfolio import fill_unique_detail_credits
    fill_unique_detail_credits(document, clients)
    document.detail_hash = detail_hash
    document.detail_source_file = source_url
    document.detail_origin = origin
    document.detail_imported_on = now_datetime()
    document.detail_count = len(records)
    document.detail_total_usd = money_float(sum_money(amounts))
    document.detail_status = "Cargado; pendiente de conciliación"
    document.save()


@frappe.whitelist()
def preview_application_detail(remittance_name: str):
    from credinomina_reconciliation.application_deposit_detail import preview_application_detail as preview
    return preview(remittance_name)


@frappe.whitelist()
def get_paying_companies(employer):
    frappe.get_doc("CN Employer", employer).check_permission("read")
    return frappe.get_list("CN Employer", filters={"name": ["in", sorted(allowed_employers(employer))]},
                           pluck="name", limit_page_length=0)


@frappe.whitelist()
def collection_detail_available(employer, periods):
    from credinomina_reconciliation.collection_deposit_detail import collection_detail_available as available
    return available(employer, periods)


@frappe.whitelist()
def preview_collection_detail(remittance_name):
    from credinomina_reconciliation.collection_deposit_detail import preview_collection_detail as preview
    return preview(remittance_name)


@frappe.whitelist(methods=["POST"])
def use_collection_detail(remittance_name, fingerprint, replace_detail=False, selected_claim_ids=None, selected_amounts=None):
    from credinomina_reconciliation.collection_deposit_detail import use_collection_detail as apply
    return apply(remittance_name, fingerprint, replace_detail, selected_claim_ids, selected_amounts)


@frappe.whitelist(methods=["POST"])
def use_application_detail(remittance_name: str, fingerprint: str, replace_detail=False, selected_claim_ids=None, selected_amounts=None):
    from credinomina_reconciliation.application_deposit_detail import use_application_detail as apply
    return apply(remittance_name, fingerprint, replace_detail, selected_claim_ids, selected_amounts)


@frappe.whitelist(methods=["POST"])
def unreconcile_remittance(remittance_name: str, modified: str, reason: str):
    document = frappe.get_doc("CN Remittance Allocation", remittance_name)
    document.check_permission("write")
    if not str(reason or "").strip():
        frappe.throw(_("Indique el motivo de la desconciliación."))
    from credinomina_reconciliation.deposit_reconciliation import reconcile_deposit, lock_cash_pool
    from credinomina_reconciliation.paying_employers import reconciliation_companies
    from credinomina_reconciliation.reconciliation_audit import audit_reason
    lock_cash_pool(reconciliation_companies(document.employer))
    document.reload()
    if str(document.modified) != str(modified):
        frappe.throw(_("El depósito cambió. Recargue antes de desconciliar."))
    with audit_reason("Desconciliar depósito", reason):
        return reconcile_deposit(document, undo=True)
