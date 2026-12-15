import frappe
from frappe import _
from frappe.model.document import Document
from frappe.model.naming import getseries
from frappe.utils import getdate, now_datetime
from credinomina_reconciliation.period_lock import lock_period_companies


_ACTION_FIELDS = (
    "idx", "action_at", "action_by", "action_type", "details",
    "external_reference", "evidence_file",
)


def exception_name_prefix(period, creation=None):
    """Use the period's month, or the original creation year for legacy cases."""
    if period:
        payroll_month = frappe.db.get_value(
            "CN Reconciliation Period", period, "payroll_month"
        )
        if not payroll_month:
            frappe.throw(_("El período seleccionado no tiene mes de cobranza."))
        date = getdate(payroll_month)
        return f"CN-EXC-{date.month}-{date.year}-", 3
    date = getdate(creation or now_datetime())
    return f"CN-EXC-{date.year}-", 4


def new_exception_name(period, creation=None):
    prefix, digits = exception_name_prefix(period, creation)
    while True:
        name = prefix + getseries(prefix, digits)
        if not frappe.db.exists("CN Reconciliation Exception", name):
            return name


class CNReconciliationException(Document):
    def before_insert(self):
        # Frappe runs this before naming/validation. An exception cannot enter
        # a period while another transaction is completing its closure.
        lock_period_companies([self.get('period')])

    def _save(self, *args, **kwargs):
        if self.get('name') and not self.is_new():
            self.check_permission('write')
            previous_period = frappe.db.get_value(self.doctype, self.name, 'period')
            lock_period_companies([previous_period, self.get('period')])
        return super()._save(*args, **kwargs)

    def autoname(self):
        self.name = new_exception_name(self.period)

    def validate(self):
        previous = self.get_doc_before_save()
        from credinomina_reconciliation.exception_policy import validate_policy
        validate_policy(self, previous)
        self._assert_related_periods_open(previous)
        from credinomina_reconciliation.exception_selection import validate_selected_case

        validate_selected_case(self, previous)
        from credinomina_reconciliation.complementary_exceptions import validate_exception
        validate_exception(self, previous)
        if self.status in {"Resuelta", "Descartada"} and not self.resolution:
            frappe.throw(_("Escriba la resolucion antes de cerrar la excepcion."))
        # Existing review/resolution records are grandfathered until edited,
        # but a confirmed field may never be cleared after the transition.
        newly_entered_status = not previous or self.status != previous.status
        if self.status == "En revision" and any(
            not self.get(field) and (newly_entered_status or previous.get(field))
            for field in ("assigned_to", "next_action", "commitment_date")
        ):
            frappe.throw(_(
                "Para poner la excepcion en revision indique responsable, proxima gestion y fecha compromiso."
            ))
        if self.status == "Resuelta" and (
            (not self.assigned_to and (newly_entered_status or previous.assigned_to))
            or (
                self.cause_category in (None, "", "Por determinar")
                and (newly_entered_status or previous.cause_category not in (None, "", "Por determinar"))
            )
        ):
            frappe.throw(_(
                "Para resolver la excepcion indique responsable y causa confirmada."
            ))
        self._validate_follow_up_actions(previous)

    def _assert_related_periods_open(self, previous=None, *, current=False):
        from credinomina_reconciliation.exception_policy import can_follow_up_closed
        periods = {self.period}
        if previous and previous.period:
            periods.add(previous.period)
        for period_name in periods - {None, ""}:
            if frappe.db.get_value(
                "CN Reconciliation Period", period_name, "status",
                **({'for_update': True, 'wait': False} if current else {})
            ) == "Cerrado":
                if can_follow_up_closed(self, previous):
                    continue
                frappe.throw(_(
                    "El período {0} está cerrado. Use Reabrir período antes de modificar "
                    "sus excepciones o gestiones."
                ).format(period_name))

    def on_trash(self):
        # Deletion already holds the exception row lock. Do not acquire the
        # company lock in reverse order; fail fast if closure owns this period.
        self._assert_related_periods_open(current=True)
        if getattr(self, "complementary_item", None):
            frappe.throw(_("Conserve la excepción de registro contable y su historial; no se puede eliminar."))

    def before_cancel(self):
        self._assert_related_periods_open(current=True)

    def before_update_after_submit(self):
        self._assert_related_periods_open(self.get_doc_before_save())

    def after_delete(self):
        self._refresh_period_exception_count(self.period)

    @staticmethod
    def _refresh_period_exception_count(period_name):
        if not period_name or frappe.db.get_value(
            "CN Reconciliation Period", period_name, "reconciliation_mode"
        ) == "Historica":
            return
        if frappe.db.get_value("CN Reconciliation Period", period_name, "status") == "Cerrado":
            return
        count = frappe.db.count(
            "CN Reconciliation Exception",
            {
                "period": period_name,
                "status": ["in", ["Abierta", "En revision"]],
            },
        )
        frappe.db.set_value(
            "CN Reconciliation Period", period_name, "exception_count", count,
            update_modified=False,
        )

    def _validate_follow_up_actions(self, previous):
        old_actions = {
            action.name: action
            for action in (previous.follow_up_actions or [])
        } if previous else {}
        current_names = set()
        for action in self.follow_up_actions or []:
            if not (action.details or "").strip():
                frappe.throw(_("Escriba el detalle de cada gestion de la excepcion."))
            if action.name and action.name in current_names:
                frappe.throw(_("No repita una gestion en el historial."))
            if action.name:
                current_names.add(action.name)
            old = old_actions.get(action.name)
            if old:
                if any(
                    str(action.get(field) or "") != str(old.get(field) or "")
                    for field in _ACTION_FIELDS
                ):
                    frappe.throw(_(
                        "Las gestiones guardadas no se pueden modificar; agregue una nueva."
                    ))
            else:
                action.action_at = now_datetime().replace(microsecond=0)
                action.action_by = frappe.session.user
        if set(old_actions) - current_names:
            frappe.throw(_(
                "Las gestiones guardadas no se pueden eliminar; agregue una nueva."
            ))

    def on_update(self):
        previous = self.get_doc_before_save()
        self._assert_related_periods_open(previous)
        if getattr(self, "complementary_item", None):
            from credinomina_reconciliation.complementary_exceptions import sync_item_registration
            sync_item_registration(self)
            return  # Accounting follow-up never recalculates financial periods.
        if self.period and frappe.db.get_value("CN Reconciliation Period", self.period, "status") == "Cerrado":
            return  # Nonblocking follow-up must not mutate the frozen period.
        self._refresh_period_exception_count(self.period)
        if previous and previous.period and previous.period != self.period:
            self._refresh_period_exception_count(previous.period)
        if self.flags.get("skip_comment_reconciliation"):
            return
        if (
            (self.collection_row_id or (previous and previous.collection_row_id))
            and (
                not previous
                or any(
                    (self.get(field) or "") != (previous.get(field) or "")
                    for field in ("description", "resolution", "status", "collection_row_id", "period")
                )
            )
            and frappe.db.exists(
                "CN Accounting Import",
                {"status": ["in", ["Importado", "Importado con excepciones"]]},
            )
        ):
            from credinomina_reconciliation.conciliacion_credinomina.doctype.cn_accounting_import.cn_accounting_import import (
                _reconcile_sources,
            )

            # A moved or removed note also affects its former collection row.
            affected = set()
            for case in (previous, self):
                if not case or not case.get("collection_row_id"):
                    continue
                period = case.period or frappe.db.get_value("CN Collection Row", case.collection_row_id, "parent")
                if period and case.employer:
                    affected.add((case.employer, period))
            for employer, period in sorted(affected):
                _reconcile_sources(employer, period_name=period, preserve_deposits=True)
