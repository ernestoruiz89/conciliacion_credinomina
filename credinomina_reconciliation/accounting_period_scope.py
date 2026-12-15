"""Resolve the periods and cash evidence needed for scoped reconciliation."""
import frappe
from frappe import _

from credinomina_reconciliation.deposit_reconciliation import entries


def complementary_period(item, *, rows_by_employer=None):
    """Use the same unique-loan rule as the matcher for legacy unassigned items."""
    if item.get("period"):
        return item.period
    if not item.get("loan_number") or item.get("generic_distribution") or not item.employer:
        return None
    from credinomina_reconciliation.reconciliation import complementary_matches_collection

    # Include closed periods in the uniqueness check. Filtering them out would
    # turn an ambiguous loan into an apparently unique match in an open period.
    if rows_by_employer is None:
        rows_by_employer = {}
    if item.employer not in rows_by_employer:
        names = frappe.get_all("CN Reconciliation Period", filters={"employer": item.employer},
                               pluck="name", limit_page_length=0)
        rows_by_employer[item.employer] = frappe.get_all("CN Collection Row", filters={
            "parenttype": "CN Reconciliation Period", "parentfield": "collection_rows",
            "parent": ["in", names],
        }, fields=["parent", "client", "loan_number", "installment_number"], limit_page_length=0) if names else []
    values = dict(employer=item.employer, loan_number=item.loan_number, client_number=item.get("client_number"),
                  installment_number=item.get("legacy_installment_number") or item.get("installment_number"),
                  reference=item.get("reference"))
    matches = [row.parent for row in rows_by_employer[item.employer] if complementary_matches_collection(
        values, {**row, "employer": item.employer}, values["reference"])]
    return matches[0] if len(matches) == 1 else None


def load_imports(period):
    from credinomina_reconciliation.complementary_cancellation import _load_imports
    return _load_imports([period], [], [], {period.employer})


def selected_rows(document, period_name):
    """Include assigned rows and old links needing cleanup, not auto-assignment."""
    from credinomina_reconciliation.conciliacion_credinomina.doctype.cn_accounting_import import cn_accounting_import as engine
    selected = []
    for row in document.rows:
        if row.event_type != "Aplicacion":
            continue
        assigned = row.historical_period or document.historical_period
        links = set(engine._source_linked_periods(row))
        if assigned != period_name and period_name not in links:
            continue
        if links - {period_name} or (assigned and assigned != period_name):
            frappe.throw(_("La aplicación {0} está vinculada a varios períodos. Revise sus vínculos antes de conciliar únicamente {1}.").format(row.name, period_name))
        selected.append(row)
    return selected


def related_cash(periods, rows, items):
    from credinomina_reconciliation.complementary_cancellation import _related_cash
    deposits = {deposit.name: deposit for deposit in _related_cash([], periods, rows, items)}
    evidence = {period.get(field) for period in periods
                for field in ("deduction_recognition_deposit", "prepared_deposit")} - {None, ""}
    for name in sorted(evidence - set(deposits)):
        deposit = frappe.get_doc("CN Remittance Allocation", name)
        if deposit.docstatus == 1:
            deposits[name] = deposit
    return list(deposits.values())


def cash_evidence_periods(periods, deposits):
    # A single deposit may pay other periods. Read their row keys to validate
    # its full stored distribution, but never recalculate/save those periods.
    result = list(periods)
    known = {period.name for period in periods}
    names = {entry.get("periodo") for deposit in deposits for entry in entries(deposit.allocation_detail)
             if entry.get("tipo") == "Cobranza"} - known - {None, ""}
    for name in sorted(names):
        result.append(frappe.get_doc("CN Reconciliation Period", name))
    return result
