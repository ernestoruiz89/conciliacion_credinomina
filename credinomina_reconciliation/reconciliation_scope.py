"""Bounded, read-only boundary audit before loading scoped reconciliation documents."""
import hashlib
import json
import re

import frappe
from frappe import _

from credinomina_reconciliation.client_identity import name_key
from credinomina_reconciliation.employer_naming import AccountingEmployerResolver, attach_employer_aliases
from credinomina_reconciliation.parsers import canonical_credit_number, canonical_identifier
from credinomina_reconciliation.rounding import money


PERIOD_BOUNDARY_FIELDS = ["name", "employer", "reconciliation_mode", "payroll_month", "collection_import_sha256"]
BOUNDARY_FIELDS = [
    "name", "parent", "portfolio_employer", "portfolio_validation_status", "employer_text",
    "event_type", "historical_period", "collection_period", "collection_row_id",
    "application_allocation_detail", "allocation_detail",
]
PAYROLL_REFERENCE = re.compile(r"\bCOBRANZA\s*#\s*([0-9]+)\b", re.IGNORECASE)


def _entries(value):
    try:
        parsed = json.loads(value or "[]") if isinstance(value, str) else value
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def verified_payroll_match(source, collection, period, employer):
    """Prefer the actual payroll for an exact match when the loan changed company."""
    event_month = str(source.get("event_date") or "")[:7]
    if (not employer or not period or not collection or period.get("employer") != employer
            or period.get("reconciliation_mode") != "Operativa" or not period.get("collection_import_sha256")
            or collection.get("parent") != period.get("name") or not collection.get("source_row")
            or not source.get("accounting_source_key") or source.get("currency") != "USD"
            or not event_month or event_month != str(period.get("payroll_month") or "")[:7]):
        return False

    reference = PAYROLL_REFERENCE.search(source.get("source_description") or "")
    credit = canonical_credit_number(source.get("loan_number"))
    client = name_key(source.get("client_name"))
    amount = money(source.get("amount_usd"))
    return bool(reference and canonical_identifier(reference[1]) == canonical_identifier(collection.get("application_reference"))
                and credit and credit == canonical_credit_number(collection.get("loan_number"))
                and client and client == name_key(collection.get("client_name"))
                and amount > 0 and amount == money(collection.get("expected_usd")))


def verified_payroll_owners(source_rows, periods):
    """Read detailed evidence only for existing payroll links with a portfolio conflict."""
    candidates = {}
    for row, employer in source_rows:
        period = periods.get(row.get("collection_period"))
        if (row.get("event_type") != "Aplicacion" or not row.get("name") or not row.get("collection_row_id")
                or not row.get("portfolio_employer") or row.get("portfolio_employer") == employer
                or not period or period.get("employer") != employer):
            continue
        allocations = _entries(row.get("application_allocation_detail"))
        if len(allocations) != 1 or not isinstance(allocations[0], dict):
            continue
        link = allocations[0]
        if link.get("collection_row_id") == row.collection_row_id and link.get("period") == period.name:
            candidates[row.name] = (employer, period, row.collection_row_id, money(link.get("amount_usd")))
    if not candidates:
        return {}
    collections = {row.name: row for row in frappe.get_all(
        "CN Collection Row", filters={"name": ["in", sorted({item[2] for item in candidates.values()})],
            "parenttype": "CN Reconciliation Period", "parentfield": "collection_rows"},
        fields=["name", "parent", "source_row", "loan_number", "client_name", "application_reference", "expected_usd"],
        limit_page_length=0)}
    sources = frappe.get_all("CN Source Row", filters={"name": ["in", list(candidates)],
        "parenttype": "CN Accounting Import", "effective": 1, "match_status": "Conciliado"},
        fields=["name", "event_date", "source_description", "accounting_source_key", "currency",
                "loan_number", "client_name", "amount_usd"], limit_page_length=0)
    result = {}
    for row in sources:
        employer, period, collection_id, linked_amount = candidates[row.name]
        if 0 < linked_amount <= money(row.amount_usd) and verified_payroll_match(row, collections.get(collection_id), period, employer):
            result[row.name] = employer
    return result


def _link_maps(rows):
    collections, items = set(), set()
    for row in rows:
        if row.event_type == "Deposito":
            continue
        if row.collection_row_id:
            collections.add(row.collection_row_id)
        for entry in _entries(row.application_allocation_detail):
            if isinstance(entry, dict) and entry.get("collection_row_id"):
                collections.add(entry["collection_row_id"])
        for entry in _entries(row.allocation_detail):
            if isinstance(entry, dict) and entry.get("partida"):
                items.add(entry["partida"])
    result = []
    for doctype, names, field in (
        ("CN Collection Row", collections, "parent"),
        ("CN Complementary Item", items, "period"),
    ):
        result.append({row.name: row.get(field) for row in frappe.get_all(
            doctype, filters={"name": ["in", sorted(names)]}, fields=["name", field],
            limit_page_length=0,
        )} if names else {})
    return result


def load_scoped_imports(companies):
    """Keep cross-company guards, without materializing unrelated documents.

    Audit only boundary evidence, in bounded pages. Even an incorrectly assigned
    import outside the scope must block if it already affects this cash pool.
    No dates are excluded: a deposit can settle applications from earlier months.
    """
    companies = set(companies)
    imports = frappe.get_all(
        "CN Accounting Import", filters={"status": ["in", ["Importado", "Importado con excepciones"]]},
        fields=["name", "employer", "historical_period"], order_by="creation asc", limit_page_length=0,
    )
    periods = {row.name: row for row in frappe.get_all(
        "CN Reconciliation Period", fields=PERIOD_BOUNDARY_FIELDS, limit_page_length=0)}
    period_employers = {name: row.employer for name, row in periods.items()}
    employers = frappe.get_all(
        "CN Employer", fields=["name", "employer_name", "employer_code"], limit_page_length=0,
    )
    attach_employer_aliases(employers)
    resolver = AccountingEmployerResolver(employers)

    def check(document, related):
        related = set(related) - {None, ""}
        conflicts = (related - {document.employer} if document.employer in companies
                     else related & companies)
        if conflicts:
            frappe.throw(_(
                "La importación {0} tiene datos o vínculos de {1} que no coinciden con su empresa. "
                "Revise la empresa y los períodos de esa importación antes de conciliar."
            ).format(document.name, ", ".join(sorted(conflicts))))

    for document in imports:
        check(document, [period_employers.get(document.historical_period)])
    for start in range(0, len(imports), 200):
        parents = {doc.name: doc for doc in imports[start:start + 200]}
        offset = 0
        while True:
            rows = frappe.get_all(
                "CN Source Row", filters={"parent": ["in", list(parents)], "parenttype": "CN Accounting Import"},
                fields=BOUNDARY_FIELDS, order_by="name asc", limit_start=offset, limit_page_length=1000,
            )
            if not rows:
                break
            collections, items = _link_maps(rows)
            payroll_owners = verified_payroll_owners(((row, parents[row.parent].employer) for row in rows), periods)
            for row in rows:
                related = {payroll_owners.get(row.name) or row.portfolio_employer or resolver.resolve(row)[0]}
                # Shared-payer destinations do not change ownership of a deposit.
                if row.event_type != "Deposito":
                    linked_periods = {row.historical_period, row.collection_period, collections.get(row.collection_row_id)}
                    for field in ("application_allocation_detail", "allocation_detail"):
                        for entry in _entries(row.get(field)):
                            if isinstance(entry, dict):
                                linked_periods.update((entry.get("period"), entry.get("periodo"),
                                                       collections.get(entry.get("collection_row_id")),
                                                       items.get(entry.get("partida"))))
                    related.update(period_employers.get(period) for period in linked_periods)
                check(parents[row.parent], related)
            offset += len(rows)
            if len(rows) < 1000:
                break
    documents = []
    for item in imports:
        if item.employer in companies:
            document = frappe.get_doc("CN Accounting Import", item.name)
            document.check_permission("write")
            documents.append(document)
    return documents


def document_state(document):
    """Compact fingerprint of stored fields, excluding transient engine attributes."""
    def stored(value):
        if isinstance(value, dict):
            return {key: stored(item) for key, item in value.items() if not key.startswith("_")}
        if isinstance(value, (list, tuple)):
            return [stored(item) for item in value]
        return value

    return hashlib.sha256(json.dumps(
        stored(document.as_dict()), sort_keys=True, ensure_ascii=False, default=str,
    ).encode("utf-8")).digest()
