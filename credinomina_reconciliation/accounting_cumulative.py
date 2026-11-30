"""Compare cumulative exports without rewriting their live accounting origins.

Use the period, account and currency of the current export to review the ledger.
Exact evidence and occurrence counts distinguish independent lines from mirrors.
"""
from collections import defaultdict, deque

import frappe

from credinomina_reconciliation.accounting_evidence import evidence_signature
from credinomina_reconciliation.parsers import SourceFileError, source_key, canonical_credit_number
from credinomina_reconciliation.rounding import decimal_value

IMPORT = "CN Accounting Import"
COMPLEMENT = "CN Complementary Item"
DEPOSIT = "CN Remittance Allocation"
COMMON = ["accounting_source_key", "source_row", "source_account", "source_currency",
          "source_debit", "source_credit", "source_description", "accounting_reference", "tmov", "tdoc", "source_fx_rate"]
ORIGIN = [*COMMON, "source_date", "source_voucher", "source_file_hash"]


def fingerprint(row):
    return source_key(*evidence_signature(row), canonical_credit_number(row.get("loan_number") or row.get("source_loan_number")))


def _parents(doctype, names, fields):
    result = {}
    names = sorted(set(names))
    for offset in range(0, len(names), 500):
        result.update({row.name: row for row in frappe.get_all(doctype,
            filters={"name": ["in", names[offset:offset + 500]]}, fields=["name", *fields], limit_page_length=0)})
    return result


def live_origins(records, *, registry_scopes=None, employer=""):
    """Read all three origin types; collapse mirrors, never physical repetitions.

    Permission filtering cannot silently turn hidden existing origins into new
    movements. Check access to every matching parent before exposing the result.
    """
    registry_scopes = registry_scopes or {}
    dates = [_posting_date(row) for row in records
             if row.get("event_date") or row.get("source_date")]
    dates.extend(month + "-01" for month, _, _ in registry_scopes)
    dates.extend(registry_scopes.values())
    if not dates:
        return []
    wanted = {fingerprint(row) for row in records}
    period = ["between", [min(dates), max(dates)]]

    def relevant(row):
        return _in_scope(row, registry_scopes) or fingerprint(row) in wanted

    candidates = []
    rows = frappe.get_all("CN Source Row", filters={"parenttype": IMPORT,
        "event_date": period, "accounting_source_key": ["!=", ""]},
        fields=[*COMMON, "name", "parent", "event_date", "voucher", "client_name", "loan_number"], limit_page_length=0)
    rows = [row for row in rows if relevant(row)]
    parents = _parents(IMPORT, [row.parent for row in rows], ["employer", "file_hash", "bulk_source_hash"])
    for row in rows:
        parent = parents.get(row.parent)
        if parent:
            candidates.append(dict(row, doctype=IMPORT, document=row.parent, employer=parent.employer,
                                   source_file_hash=parent.bulk_source_hash or parent.file_hash))
    for row in frappe.get_all(COMPLEMENT, filters={"source_date": period, "accounting_source_key": ["!=", ""]},
            fields=[*ORIGIN, "name", "employer", "client_name", "loan_number"], limit_page_length=0):
        candidates.append(dict(row, doctype=COMPLEMENT, document=row.name))
    deposits = frappe.get_all(DEPOSIT, filters={"source_date": period, "accounting_source_key": ["!=", ""]},
        fields=[*ORIGIN, "name", "employer", "source_client_name", "source_loan_number"], limit_page_length=0)
    sources = frappe.get_all("CN Deposit Accounting Source", filters={"source_date": period,
        "accounting_source_key": ["!=", ""]}, fields=[*ORIGIN, "name", "parent", "source_client_name", "source_loan_number"], limit_page_length=0)
    sources = [row for row in sources if relevant(row)]
    parents = _parents(DEPOSIT, [row.parent for row in sources], ["employer"])
    for row in sources:
        parent = parents.get(row.parent)
        if parent:
            candidates.append(dict(row, doctype=DEPOSIT, document=row.parent, employer=parent.employer))
    for row in deposits:
        candidates.append(dict(row, doctype=DEPOSIT, document=row.name))
    matched = [(row, fingerprint(row)) for row in candidates if row.get("accounting_source_key")]
    # Check all physical representations of a selected movement, including
    # linked documents in another company.
    wanted.update(signature for row, signature in matched if _registered_in_scope(row, registry_scopes, employer))
    registered = [(row, signature) for row, signature in matched if signature in wanted]
    visible = defaultdict(set)
    for row, _signature in registered:
        visible[row["doctype"]].add(row["document"])
    for doctype, names in visible.items():
        names = sorted(names)
        for offset in range(0, len(names), 500):
            batch = names[offset:offset + 500]
            readable = set(frappe.get_list(doctype, filters={"name": ["in", batch]}, pluck="name", limit_page_length=0))
            if readable != set(batch):
                frappe.throw("No tiene acceso a todos los orígenes contables de esta comparación. Solicite la revisión a un usuario con acceso completo.", frappe.PermissionError)
    result, identities, positions = [], {}, {}
    for row, signature in registered:
        key = row["accounting_source_key"]
        position = (row.get("source_file_hash"), row.get("source_row"))
        physical = position if all(position) else None
        previous = identities.get(key) or (positions.get(physical) if physical else None)
        if previous:
            if fingerprint(previous) != signature:
                raise SourceFileError("Hay evidencia contable contradictoria para un mismo origen. Revise los documentos antes de actualizar el acumulado.")
            if (row["doctype"], row["document"]) != (previous["doctype"], previous["document"]):
                mirror = {"doctype": row["doctype"], "document": row["document"]}
                mirrors = previous.setdefault("mirrors", [])
                if mirror not in mirrors:
                    mirrors.append(mirror)
            continue
        identities[key] = row
        if physical:
            positions[physical] = row
        result.append(row)
    for row in result:
        if row.get("mirrors"):
            row["mirrors"].sort(key=lambda mirror: (mirror["doctype"], mirror["document"]))
    return sorted(result, key=lambda row: (str(row.get("source_file_hash") or ""), int(row.get("source_row") or 0), row["document"]))


def _digest(origins, file_hash):
    # Own committed blocks are intentionally excluded. Exact-file retries have
    # their existing idempotency gates; any other concurrent load must reanalyse.
    return source_key(*sorted(f"{row['accounting_source_key']}:{row['doctype']}:{row['document']}:{row.get('source_fx_rate')}"
        for row in origins if row.get("source_file_hash") != file_hash))


def reference(row):
    return {"doctype": row["doctype"], "document": row["document"], "row": row.get("source_row"),
            "event_date": str(row.get("event_date") or row.get("source_date") or "")[:10],
            "employer": row.get("employer"), "voucher": row.get("voucher") or row.get("source_voucher"),
            "account": row.get("source_account"), "currency": row.get("source_currency"),
            "debit": row.get("source_debit"), "credit": row.get("source_credit"),
            "description": row.get("source_description"),
            "client_name": row.get("client_name") or row.get("source_client_name"),
            "loan_number": row.get("loan_number") or row.get("source_loan_number")}


def posting_scope(row):
    return _posting_date(row)[:7], row.get("source_account"), row.get("source_currency")


def _posting_date(row):
    return str(row.get("event_date") or row.get("source_date") or "")[:10]


def registered_scopes(records):
    """An accumulated cut covers the month through its latest supplied posting date."""
    scopes = {}
    for row in records:
        scope = posting_scope(row)
        if all(scope):
            scopes[scope] = max(_posting_date(row), scopes.get(scope, ""))
    return scopes


def _in_scope(row, scopes):
    cutoff = scopes.get(posting_scope(row))
    return bool(cutoff and _posting_date(row) <= cutoff)


def _registered_in_scope(row, scopes, employer):
    return bool(row.get("source_file_hash") and (not employer or row.get("employer") == employer)
                and _in_scope(row, scopes))


def comparable_scopes(records, previous_records):
    if not previous_records:
        return set()

    def bounds(rows):
        dates = {}
        for row in rows:
            date = str(row.get("event_date"))[:10]
            scope = posting_scope(row)
            first, last = dates.get(scope, (date, date))
            dates[scope] = min(first, date), max(last, date)
        return dates

    original = {fingerprint(row) for row in previous_records}
    shared = {posting_scope(row) for row in records if fingerprint(row) in original}
    current = bounds(records)
    return {scope for scope, (first, last) in bounds(previous_records).items()
            if all(scope) and scope in shared and current[scope][0] <= first and current[scope][1] >= last}


def compare(records, previous_records, origins, file_hash, *, verified_scopes=None, registry_scopes=None, employer=""):
    existing, incoming, previous = defaultdict(list), defaultdict(list), defaultdict(list)
    for row in origins:
        existing[fingerprint(row)].append(row)
    for row in records:
        incoming[fingerprint(row)].append(row)
    for row in previous_records:
        previous[fingerprint(row)].append(row)
    if verified_scopes is None:
        verified_scopes = comparable_scopes(records, previous_records)
    kept, skipped, missing, issues = [], [], [], []
    for signature, rows in incoming.items():
        pool = existing[signature]
        # Match already saved rows of this exact file first, so a resumed batch
        # cannot consume a different occurrence when group ordering changes.
        exact = {item.get("source_row"): item for item in pool if item.get("source_file_hash") == file_hash}
        matched = {row["source_row"]: exact[row["source_row"]] for row in rows if row["source_row"] in exact}
        reserved = {item["accounting_source_key"] for item in matched.values()}
        remaining = deque(item for item in pool if item["accounting_source_key"] not in reserved)
        baseline = _digest(existing[signature], file_hash)
        for row in rows:
            origin = matched.get(row["source_row"])
            if origin is None and remaining:
                origin = remaining.popleft()
            if origin is None:
                kept.append(dict(row, _cumulative_baseline=baseline))
                continue
            skipped.append({**reference(origin), "row": row["source_row"],
                "reason": f"Ya registrado en {origin['document']}; se conserva su conciliación"})
            if decimal_value(row.get("source_fx_rate")) != decimal_value(origin.get("source_fx_rate")):
                issues.append({"row": row["source_row"], "reason": "El tipo de cambio difiere del movimiento ya registrado. Use la tasa original; revise las correcciones por separado."})
    registry_scopes = registry_scopes or {}
    for signature, pool in existing.items():
        scoped = [row for row in pool if _registered_in_scope(row, registry_scopes, employer)]
        previous_count = len(previous.get(signature, ()))
        if scoped:
            candidates = scoped
            evidence_count = len(scoped)
        else:
            candidates = [row for row in pool if not employer or row.get("employer") == employer] if previous_count else []
            evidence_count = min(previous_count, len(candidates))
        count = max(evidence_count - len(incoming[signature]), 0)
        for origin in candidates[-count:] if count else []:
            reason = "Confirme en el core que corresponde retirar este movimiento."
            eligible = bool(scoped) or posting_scope(origin) in verified_scopes
            if len(pool) > 1 and (incoming[signature] or len(pool) > evidence_count):
                eligible = False
                reason = "Hay líneas idénticas: este documento es un candidato. Identifique cuál se retiró en el core."
            elif not eligible:
                reason = "Verifique que ambos cortes cubran las mismas fechas, cuenta y moneda."
            missing.append({**reference(origin), "reason": reason, "verified_scope": eligible,
                "origin_name": origin.get("name"), "origin_key": origin["accounting_source_key"],
                "signature": signature,
                "mirrors": origin.get("mirrors", [])})
    return {"records": sorted(kept, key=lambda row: row["source_row"]), "already_imported": skipped,
            "missing_origins": missing, "issues": issues}


def compare_registered(records, previous, file_hash, *, employer="", origin=None):
    scopes = registered_scopes(records)
    if origin is None:
        origins = live_origins(records + previous, registry_scopes=scopes, employer=employer)
        return compare(records, previous, origins, file_hash, registry_scopes=scopes, employer=employer)
    # Revalidate a single physical movement and its equivalent occurrences when
    # the operator confirms. Determine the cut using the complete export first.
    verified = comparable_scopes(records, previous)
    signature = fingerprint(origin)
    current, prior = ([row for row in entries if fingerprint(row) == signature] for entries in (records, previous))
    return compare(current, prior, live_origins([origin]), file_hash, verified_scopes=verified,
                   registry_scopes=scopes, employer=employer)


def guard_block(plan):
    rows = [row for group in plan["groups"] for row in group["rows"]]
    rows += plan.get("complementary", []) + plan.get("deposits", [])
    rows = [row for row in rows if "_cumulative_baseline" in row]
    if not rows:
        return
    existing = defaultdict(list)
    for origin in live_origins(rows):
        existing[fingerprint(origin)].append(origin)
    digests = {key: _digest(origins, plan["file_hash"]) for key, origins in existing.items()}
    empty = _digest([], plan["file_hash"])
    for row in rows:
        if digests.get(fingerprint(row), empty) != row["_cumulative_baseline"]:
            raise SourceFileError("Otra carga modificó los movimientos de este acumulado. Los bloques guardados se conservan; genere un nuevo análisis para evitar duplicados.")
