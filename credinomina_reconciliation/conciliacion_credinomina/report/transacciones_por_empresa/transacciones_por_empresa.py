import frappe
from calendar import monthrange
from collections import defaultdict
from datetime import date
from frappe import _
from frappe.utils import cint, nowdate

from credinomina_reconciliation.company_transactions import (
    IMPORTED, application_progress_index, deposit_state, monthly_counts, application_month_amounts, deposit_month_amounts,
)
from credinomina_reconciliation import complementary_transactions
from credinomina_reconciliation import reconciliation_trace
from credinomina_reconciliation.application_context import import_company_scope, application_employer
from credinomina_reconciliation.report_records import records as readable_records
from credinomina_reconciliation.rounding import money, money_float, sum_money

TRANSACTION_DOCTYPES = {"Aplicaciones": "CN Accounting Import", "Depósitos": "CN Remittance Allocation",
                       **{kind: "CN Complementary Item" for kind in complementary_transactions.KINDS}}
STATE_FILTERS = {"Conciliado", "Parcial", "Pendiente", "Revisar distribución", "Distribuciones inconsistentes"}
VISUALIZATIONS = {"Número de transacciones", "Importe"}
AMOUNT_STATES = (("Conciliado", "conciliado", "Conciliadas", "Green"),
                 ("Parcial", "parcial", "Parcialmente conciliadas", "Orange"),
                 ("Pendiente", "pendiente", "Pendientes", "Red"),
                 ("Revisar distribución", "review", "Distribuciones inconsistentes", "Red"))


def normalize_state_filter(value):
    if value in (None, "", "Todos"):
        return ""
    if value == "Distribuciones inconsistentes":
        return "Revisar distribución"
    return value if value in STATE_FILTERS else None


def normalize_cutoff(value):
    if value in (None, ""):
        return ""
    try:
        return date.fromisoformat(str(value)).isoformat()
    except (TypeError, ValueError):
        frappe.throw(_("Indique una fecha de corte válida."))


def _load_window(kind, drafts, scope, year, dates, cutoff, *, detail=False):
    start, end = dates
    if cutoff:
        end = min(end, cutoff)
    if end < start:
        return [], [], {}, {}, {}
    # Shared claims use all applications of the year to detect excessive links.
    # Only the selected dates need a monetary result or contribute to totals.
    visible_dates = [start, end]
    query_dates = [f"{year}-01-01", f"{year}-12-31"] if kind == "Aplicaciones" else visible_dates
    records, annual_sources, parents = load_transactions(kind, drafts, scope, query_dates, detail=detail,
        visible_dates=visible_dates if visible_dates != query_dates else None)
    sources = annual_sources
    if query_dates != visible_dates or cutoff:
        date_field = "deposit_date" if kind == "Depósitos" else "event_date"
        sources = [row for row in sources if start <= str(row.get(date_field) or "")[:10] <= end]
        names = {row["name"] for row in sources}
        records = [record for record in records if record["name"] in names]
    progress, collections = (_application_progress(records, sources, parents, annual_sources=annual_sources)
                             if kind == "Aplicaciones" else ({}, {}))
    return records, sources, parents, progress, collections


def execute(filters=None):
    filters = frappe._dict(filters or {})
    raw_year = str(filters.get("year") or nowdate()[:4])
    if not raw_year.isdigit() or not 1900 <= int(raw_year) <= 9998:
        frappe.throw(_("Indique un año válido entre 1900 y 9998."))
    year = int(raw_year)
    kind = filters.get("transaction_type") or "Aplicaciones"
    if kind not in TRANSACTION_DOCTYPES:
        frappe.throw(_("Seleccione un tipo de transacción válido."))
    visualization = filters.get("visualization") or "Número de transacciones"
    if visualization not in VISUALIZATIONS:
        frappe.throw(_("Seleccione una visualización válida."))
    selected_state = normalize_state_filter(filters.get("state"))
    if selected_state is None:
        frappe.throw(_("Seleccione un estado de conciliación válido."))
    cutoff = normalize_cutoff(filters.get("cutoff_date"))
    drafts = bool(cint(filters.get("include_drafts")))
    pending_only_table = bool(cint(filters.get("pending_only_table")))
    doctype = TRANSACTION_DOCTYPES[kind]
    if not frappe.has_permission(doctype, "read"):
        frappe.throw(_("No tiene permiso para consultar estas transacciones."), frappe.PermissionError)
    dates = [f"{year}-01-01", f"{year}-12-31"]
    scoped = {"employer": filters.employer} if filters.get("employer") else {}
    records, sources, by_name, progress, collections = _load_window(kind, drafts, scoped, year, dates, cutoff)
    user = str(filters.get("reconciled_by") or "").strip()
    if user:
        records, sources = filter_user(kind, records, sources, collections, user)
    if selected_state:
        selected_names = {record["name"] for record in records if record["state"] == selected_state}
        records = [record for record in records if record["name"] in selected_names]
        sources = [source for source in sources if source.get("name") in selected_names]
    amounts = (application_month_amounts(sources, by_name, collections, progress)
               if kind == "Aplicaciones" else complementary_transactions.month_amounts(sources)
               if kind in complementary_transactions.KINDS else deposit_month_amounts(sources))
    data = monthly_counts(records, year, amounts)
    amount_totals = (apply_amount_visualization(data, records, sources, progress, kind, year,
                     pending_balances=pending_only_table)
                     if visualization == "Importe" else None)
    for row in data:
        row["_detail_filters"] = {"year": year, "transaction_type": kind, "include_drafts": int(drafts), "employer": row["employer"]}
        if visualization == "Importe":
            row["_detail_filters"]["visualization"] = visualization
        if cutoff:
            row["_detail_filters"]["cutoff_date"] = cutoff
        if selected_state:
            row["_detail_filters"]["state"] = selected_state
        if user:
            row["_detail_filters"]["reconciled_by"] = user
    if pending_only_table:
        show_pending_only(data, visualization)
    if data:
        keys = ["total", *[f"m{month:02}" for month in range(1, 13)]]
        totals = ({key: None if any(row[key] is None for row in data) else money_float(sum_money(row[key] for row in data))
                   for key in keys} if amount_totals is not None else
                  {key: sum(row[key] for row in data) for key in keys})
        data.append({"employer": _("Total"), "_is_total": True, "_visualization": visualization,
                     "_pending_only_table": pending_only_table,
                     **({"usd_currency": "USD"} if amount_totals is not None else {}), **totals})
    message = _("Verde: todas las transacciones conciliadas. Parciales: naranja si el importe conciliado es menor al 50%; amarillo desde el 50%. "
                "Rojo: todas pendientes. —: sin transacciones. Pulse una celda para ver sus transacciones. "
                "Use Estado de conciliación para limitar la matriz a un estado, por ejemplo Distribuciones inconsistentes. "
                "El porcentaje usa importes US$ del mes, no cantidades de transacciones. Si no se puede atribuir un pago compartido al mes "
                "o falta conversión, el porcentaje no está disponible y se mantiene naranja. "
                "Cada transacción permanece en el mes de su fecha y considera toda su cobertura, aunque los depósitos, aplicaciones o períodos relacionados sean de otros meses. "
                "El color refleja el estado actual, no un corte histórico; no se ejecuta ninguna conciliación.")
    if kind in complementary_transactions.KINDS:
        message += " " + _("Partidas complementarias: un documento por transacción y empresa titular. Las contables usan la fecha original del movimiento; las sin origen contable usan la fecha de la partida. "
            "La separación utiliza la identidad de importación contable, no el comprobante. Se excluyen canceladas y tolerancias revertidas. "
            "La cobertura usa importes absolutos para no compensar signos entre partidas; considera depósitos, ajustes y compensaciones confirmados de cualquier mes. "
            "No conciliatoria conserva su saldo pendiente hasta vincular una liquidación real. Registro contable verificado acredita un asiento, no efectivo recibido. "
            "Un saldo a favor documentado puede estar conciliado aunque su gestión siga pendiente.")
    else:
        message += " " + (_("Aplicaciones: una transacción por fila de aplicación, según Fecha del movimiento; no por documento ni por período. "
                        "Conciliar con la cobranza no equivale a conciliar el depósito. Importaciones fallidas y registros cancelados se excluyen.")
        if kind == "Aplicaciones" else _("Depósitos: un registro por depósito, según Fecha del depósito y empresa pagadora, aunque cubra otras empresas o períodos. "
            "Un saldo a favor completamente documentado puede estar conciliado aunque su devolución siga pendiente. Se excluyen los cancelados."))
    if drafts:
        message += " " + _("Los borradores sin tratamiento confirmado se incluyen como pendientes; en aplicaciones se utiliza el estado Borrador de la importación.")
    message += " " + _("Usuario de conciliación muestra conciliadas y parciales con participación de ese usuario. "
        "La atribución inicial usa el último editor del documento; las operaciones posteriores registran usuario, fecha e importe por asignación.")
    if kind in complementary_transactions.KINDS:
        message += " " + _("Compensaciones confirmadas y tratamientos ya documentados se incluyen aunque el documento permanezca en borrador.")
    if cutoff:
        message += " " + _("Fecha de corte: {0}. Incluye transacciones hasta esa fecha dentro del año seleccionado; el estado y la cobertura son los actuales.").format(cutoff)
    if amount_totals is not None:
        message += " " + _("Importe: los indicadores suman en US$ el importe completo de las transacciones de cada estado, incluida la parte aún pendiente de las parciales. "
            "La tabla muestra ese importe completo cuando Solo pendientes en tabla está desactivado. "
            "El total anual suma los meses; N/D indica que falta un importe válido o convertible y no se presenta un total incompleto. "
            "Los colores y porcentajes siguen indicando la cobertura conciliada.")
    if pending_only_table:
        message += " " + _("Solo pendientes en tabla: con Número de transacciones cuenta las filas en estado Pendiente; con Importe suma los saldos pendientes en US$ de las transacciones, incluidas las parciales. "
            "En depósitos usa Sin distribuir US$; en aplicaciones y partidas complementarias usa Pendiente US$. "
            "N/D indica que algún saldo no se puede determinar. Los indicadores y el detalle al pulsar una celda conservan la selección completa de los demás filtros.")
    summary = amount_summary(amount_totals) if amount_totals is not None else transaction_summary(records)
    return columns(visualization, pending_only_table), data, message, None, summary


def transaction_summary(records):
    return [{"label": _(label), "value": sum(record["state"] == state for record in records), "datatype": "Int", "indicator": color}
        for state, label, color in (("Conciliado", "Conciliadas", "Green"), ("Parcial", "Parcialmente conciliadas", "Orange"),
                                    ("Pendiente", "Pendientes", "Red"), ("Revisar distribución", "Distribuciones inconsistentes", "Red"))]


def transaction_amount_usd(record, by_name, progress, kind):
    source = by_name.get(record["name"])
    if kind == "Aplicaciones":
        raw = progress.get(record["name"], {}).get("total_usd")
    elif kind in complementary_transactions.KINDS:
        raw = source.get("_progress", {}).get("original_usd") if source else None
    else:
        raw = source.get("amount_usd") if source else None
    amount = money(raw) if raw is not None else None
    if amount is not None and (amount < 0 or (kind != "Aplicaciones" and amount == 0)):
        return None
    return amount


def deposit_pending_usd(row, state):
    """Same cash remainder shown as Sin distribuir US$ in the month detail."""
    if row.get("amount_usd") is None or state == "Revisar distribución":
        return None
    total = money(row["amount_usd"])
    if total <= 0:
        return None
    if row.get("docstatus") != 1:
        return total
    assigned = money(row.get("allocated_usd"))
    surplus = money(row.get("justified_surplus_usd"))
    pending = total - assigned - surplus
    if assigned < 0 or surplus < 0 or pending < 0:
        return None
    saved = row.get("unclassified_usd")
    if saved is not None and money(saved) != pending:
        return None
    return pending


def transaction_pending_usd(record, by_name, progress, kind):
    """Outstanding balance by transaction; unknown or invalid coverage stays N/D."""
    source = by_name.get(record["name"])
    if not source or record["state"] == "Revisar distribución":
        return None
    if kind == "Aplicaciones":
        raw = progress.get(record["name"], {}).get("pending_usd")
    elif kind in complementary_transactions.KINDS:
        raw = source.get("_progress", {}).get("pending_usd")
    else:
        return deposit_pending_usd(source, record["state"])
    amount = money(raw) if raw is not None else None
    return amount if amount is not None and amount >= 0 else None


def transaction_amount_summary(records, sources, progress, kind):
    by_name = {source["name"]: source for source in sources}
    totals = {state: money(0) for state, _, _, _ in AMOUNT_STATES}
    for record in records:
        state = record["state"]
        amount = transaction_amount_usd(record, by_name, progress, kind)
        if totals[state] is not None:
            totals[state] = None if amount is None else totals[state] + amount
    return amount_summary(totals)


def show_pending_only(data, visualization):
    """Change only matrix values; leave cards and drill-down scope intact."""
    amount = visualization == "Importe"
    for row in data:
        row["_pending_only_table"] = True
        if not amount:
            row["total_count"] = row["total"]
        values = []
        for month in range(1, 13):
            key = f"m{month:02}"
            if not amount:
                row[key + "_count"] = row[key]
            value = row[key + ("_pending_balance_usd" if amount else "_pendiente")]
            row[key] = value
            values.append(value)
        if amount:
            row["total"] = None if any(value is None for value in values) else money_float(sum_money(values))
        else:
            row["total"] = sum(values)


def apply_amount_visualization(data, records, sources, progress, kind, year, *, pending_balances=False):
    """Sum the full USD amount of each selected transaction by its current state."""
    by_name = {source["name"]: source for source in sources}
    monthly = defaultdict(lambda: {state: money(0) for state, _, _, _ in AMOUNT_STATES})
    outstanding = defaultdict(lambda: money(0))
    for record in records:
        try:
            day = date.fromisoformat(str(record.get("date") or "")[:10])
        except ValueError:
            continue
        if day.year != year:
            continue
        state = record["state"]
        amount = transaction_amount_usd(record, by_name, progress, kind)
        key = (record.get("employer") or "", day.month)
        group = monthly[key]
        if group[state] is not None:
            group[state] = None if amount is None else group[state] + amount
        if pending_balances and outstanding[key] is not None:
            pending = transaction_pending_usd(record, by_name, progress, kind)
            outstanding[key] = None if pending is None else outstanding[key] + pending

    totals = {state: money(0) for state, _, _, _ in AMOUNT_STATES}
    for row in data:
        annual = money(0)
        row["total_count"] = row["total"]
        row["_visualization"] = "Importe"
        row["usd_currency"] = "USD"
        for month in range(1, 13):
            key = f"m{month:02}"
            row[key + "_count"] = row[key]
            group = monthly[(row["employer"], month)]
            if pending_balances:
                pending = outstanding[(row["employer"], month)]
                row[key + "_pending_balance_usd"] = None if pending is None else money_float(pending)
            for state, suffix, _, _ in AMOUNT_STATES:
                amount = group[state]
                row[key + "_" + suffix + "_usd"] = None if amount is None else money_float(amount)
                if totals[state] is not None:
                    totals[state] = None if amount is None else totals[state] + amount
            month_total = None if any(value is None for value in group.values()) else sum_money(group.values())
            row[key] = None if month_total is None else money_float(month_total)
            annual = None if annual is None or month_total is None else annual + month_total
        row["total"] = None if annual is None else money_float(annual)
    return totals


def amount_summary(totals):
    return [{"label": _(label), "value": money_float(totals[state]) if totals[state] is not None else _("N/D"),
             "datatype": "Currency" if totals[state] is not None else "Data", "currency": "USD", "indicator": color}
            for state, suffix, label, color in AMOUNT_STATES]


def filter_user(kind, records, sources, collections, user):
    eligible = {row["name"] for row in records if row["state"] in {"Conciliado", "Parcial"}}
    selected = reconciliation_trace.histories(kind, [row for row in sources if row["name"] in eligible], collections, user)
    return ([row for row in records if row["name"] in selected],
            [row for row in sources if row["name"] in selected])


def _application_rows(parents, dates, visible_dates, detail):
    fields = ["name", "parent", "event_date", "effective", "match_status",
              "historical_remitted_usd", "application_adjustment_usd", "event_type", "amount", "currency",
              "equivalent_amount", "equivalent_currency", "fx_basis", "manual_fx_rate", "historical_period",
              "historical_detail", "processing_route", "collection_row_id", "application_allocation_detail",
              "client", "client_number", "national_id", "client_name", "loan_number", "portfolio_employer"]
    if detail:
        fields += ["idx", "reference", "voucher", "receipt", "deposit_match_status", "deposit_match_reason",
                   "match_reason", "difference_reason"]
    windows = defaultdict(list)
    for parent in parents:
        # Only operative imports can share a collection across months. Historical
        # imports carry their own cash evidence on each application.
        own_evidence = parent.historical_period or parent.historical_backfill or parent.status not in IMPORTED
        window = visible_dates if visible_dates and own_evidence else dates
        windows[tuple(window)].append(parent.name)
    for window, names in windows.items():
        for offset in range(0, len(names), 500):
            yield from frappe.get_all("CN Source Row", filters={"parent": ["in", names[offset:offset + 500]],
                "parenttype": "CN Accounting Import", "parentfield": "rows", "event_type": "Aplicacion",
                "event_date": ["between", list(window)], "docstatus": ["!=", 2]}, fields=fields, limit_page_length=0)


def _linked_collections(ids, periods, fields):
    result = {}
    names = sorted(ids)
    parents = list(periods)
    if parents:
        for offset in range(0, len(names), 500):
            rows = frappe.get_all("CN Collection Row",
                filters={"name": ["in", names[offset:offset + 500]], "parent": ["in", parents],
                         "parenttype": "CN Reconciliation Period", "parentfield": "collection_rows"},
                fields=fields, limit_page_length=0)
            result.update((row.name, row) for row in rows)
    return result


def load_transactions(kind, drafts, scoped, dates, detail=False, *, visible_dates=None):
    """Shared permission-scoped selection for both the grid and its drill-down."""
    if kind in complementary_transactions.KINDS:
        return complementary_transactions.load_transactions(kind, drafts, scoped, dates, detail)
    doctype = TRANSACTION_DOCTYPES[kind]
    records = []
    if kind == "Aplicaciones":
        # Accounting imports are not submittable; their business status defines drafts.
        statuses = sorted(IMPORTED | ({"Borrador"} if drafts else set()))
        company = scoped.get("employer")
        company_filter = import_company_scope(company) if isinstance(company, str) else {}
        parents = frappe.get_list(doctype, filters={"status": ["in", statuses], "docstatus": ["!=", 2]},
            **company_filter,
            fields=["name", "employer", "status", "historical_period", "historical_backfill"], limit_page_length=0)
        by_name = {parent.name: parent for parent in parents}
        # A legacy import can contain rows for several companies. Resolve each
        # row rather than changing its parent or allocating the entire file.
        legacy = any(not parent.get("employer") for parent in parents)
        periods = {row.name: row for row in readable_records("CN Reconciliation Period",
            fields=["name", "employer"])} if legacy and frappe.has_permission("CN Reconciliation Period", "read") else {}
        rows = _application_rows(parents, dates, visible_dates, detail)
        collections = {}
        if periods:
            rows = list(rows)
            # Only legacy rows without a period fall back to the collection's employer.
            claims = {row.collection_row_id for row in rows if row.collection_row_id and not row.historical_period
                      and not by_name[row.parent].employer and not by_name[row.parent].historical_period}
            collections = _linked_collections(claims, periods, ["name", "parent"])
        sources = []
        for row in rows:
            parent = by_name[row.parent]
            period = row.get("historical_period") or parent.get("historical_period")
            if not parent.get("employer") and period and period not in periods:
                continue  # Do not expose an inaccessible legacy period.
            resolved = application_employer(row, parent, periods, collections)
            if (isinstance(company, str) and resolved != company) or (isinstance(company, list) and resolved):
                continue
            row["report_employer"] = resolved
            sources.append(row)
            records.append({"name": row.name, "employer": resolved, "date": row.event_date, "state": "Pendiente"})
        return records, sources, by_name
    else:
        rows = frappe.get_list(doctype, filters={**scoped, "docstatus": ["in", [0, 1]] if drafts else 1,
            "deposit_date": ["between", dates]}, fields=["name", "employer", "deposit_date", "docstatus", "result",
                "amount_usd", "allocated_usd", "justified_surplus_usd", "unclassified_usd", "detail_status", "cash_identity_status"]
                + (["bank_account", "deposit_reference", "deposit_voucher", "deposit_currency", "deposit_amount"] if detail else []),
            limit_page_length=0)
        rows = [row for row in rows if row.get('cash_identity_status') != 'Origen vinculado']
        if detail and rows:
            reasons = {}
            names = [row.name for row in rows]
            for offset in range(0, len(names), 500):
                for classified in frappe.get_all("CN Remittance Detail", filters={
                    "parent": ["in", names[offset:offset + 500]],
                    "parenttype": "CN Remittance Allocation", "parentfield": "detail_rows",
                    "difference_reason": ["is", "set"],
                }, fields=["parent", "difference_reason"], limit_page_length=0):
                    reasons.setdefault(classified.parent, set()).add(classified.difference_reason)
            for row in rows:
                row["difference_reason"] = " · ".join(sorted(reasons.get(row.name, ())))
        records = [{"name": row.name, "employer": row.employer, "date": row.deposit_date, "state": deposit_state(row)} for row in rows]
        return records, rows, {}


def load_application_collections(sources, imports):
    """Batch-read operative claims irrespective of their saved workflow label."""
    from credinomina_reconciliation.accounting_client_summary import collection_links
    ids = set()
    for row in sources:
        parent = imports[row["parent"]]
        historical = row.get("historical_period") or parent.get("historical_period") or parent.get("historical_backfill") or row.get("processing_route") == "Historica"
        if (not historical and parent.get("status") in IMPORTED and row.get("effective")
                and row.get("match_status") != "Ignorado"):
            try:
                ids.update(link.get("collection_row_id") for link in collection_links(row, None))
            except (ValueError, TypeError):
                continue  # Display the row as inconsistent rather than trusting its saved label.
    ids.discard(None)
    ids.discard("")
    if not ids or not frappe.has_permission("CN Reconciliation Period", "read"):
        return {}
    parents = frappe.get_list("CN Reconciliation Period", pluck="name", limit_page_length=0)
    return _linked_collections(ids, parents, ["name", "parent", "applied_usd", "remittance_detail", "rounding_adjustment_usd"])


def _application_progress(records, sources, imports, *, annual_sources=None):
    """One read-only monetary snapshot for filters, counts and displayed detail."""
    if not sources:
        return {}, {}
    context = sources if annual_sources is None else annual_sources
    collections = load_application_collections(context, imports)
    progress = application_progress_index(context, imports, collections, selected_sources=sources)
    for record in records:
        record["state"] = progress[record["name"]]["state"]
    return progress, collections


def columns(visualization="Número de transacciones", pending_only_table=False):
    months = ["Ene", "Feb", "Mar", "Abr", "May", "Jun", "Jul", "Ago", "Sept", "Oct", "Nov", "Dic"]
    amount = visualization == "Importe"
    month_width = (160 if pending_only_table else 135) if amount else (110 if pending_only_table else 70)
    total_width = (170 if pending_only_table else 145) if amount else (115 if pending_only_table else 85)

    def numeric_column(fieldname, label, width):
        column = {"fieldname": fieldname, "label": _(label) + (" US$" if amount else "") + (" pendiente" if pending_only_table else ""),
                  "fieldtype": "Currency" if amount else "Int", "width": width}
        if amount:
            column.update(options="usd_currency", precision=2)
        return column
    return [{"fieldname": "employer", "label": _("Empresa"), "fieldtype": "Link", "options": "CN Employer", "width": 240},
            *[numeric_column(f"m{index:02}", label, month_width)
              for index, label in enumerate(months, 1)],
            numeric_column("total", "Total", total_width)]


@frappe.whitelist()
def get_month_detail(year, month, employer, transaction_type="Aplicaciones", include_drafts=0, state="", search="", start=0,
                     only_differences=0, reconciled_by="", cutoff_date="", visualization="Número de transacciones",
                     include_history=1):
    """Read-only detail of one cell, with the same inclusion rules as the report."""
    from credinomina_reconciliation.rounding import money, money_float

    if not str(year).isdigit() or not 1900 <= int(year) <= 9998 or not str(month).isdigit() or not 1 <= int(month) <= 12:
        frappe.throw(_("Indique un año y mes válidos."))
    normalized_state = normalize_state_filter(state)
    if transaction_type not in TRANSACTION_DOCTYPES or normalized_state is None or visualization not in VISUALIZATIONS:
        frappe.throw(_("Tipo de transacción, estado o visualización inválido."))
    state = normalized_state
    cutoff = normalize_cutoff(cutoff_date)
    doctype = TRANSACTION_DOCTYPES[transaction_type]
    if not frappe.has_permission(doctype, "read"):
        frappe.throw(_("No tiene permiso para consultar estas transacciones."), frappe.PermissionError)
    year, month = int(year), int(month)
    dates = [f"{year}-{month:02}-01", f"{year}-{month:02}-{monthrange(year, month)[1]}"]
    scope = {"employer": employer} if employer else {"employer": ["is", "not set"]}
    records, sources, _parents, progress, collections = _load_window(transaction_type, bool(cint(include_drafts)),
                                                                    scope, year, dates, cutoff, detail=True)
    if reconciled_by:
        records, sources = filter_user(transaction_type, records, sources, collections, str(reconciled_by).strip())
    states = {row["name"]: row["state"] for row in records}
    query = str(search or "").strip().casefold()
    fields = ("name", "parent", "client_name", "client_number", "loan_number", "reference", "voucher", "receipt",
              "deposit_reference", "deposit_voucher", "bank_account", "category", "source_voucher", "source_description", "description", "difference_reason")
    selected = [row for row in sources if (not state or states[row.name] == state)
                and (not cint(only_differences) or states[row.name] in {"Parcial", "Pendiente", "Revisar distribución"})
                and (not query or query in " ".join(str(row.get(field) or "") for field in fields).casefold())]
    selected.sort(key=lambda row: (str(row.get("event_date") or row.get("deposit_date") or ""),
                                  row.get("parent") or "", cint(row.get("idx")), row.name))
    count = len(selected)
    start = max(cint(start), 0)
    history = reconciliation_trace.histories(transaction_type, selected[start:start + 100], collections) if cint(include_history) else {}
    amount_fields = (["original_usd", "adjustment_usd", "net_usd", "assigned_usd", "rounding_usd", "complementary_usd", "pending_usd"]
                     if transaction_type == "Aplicaciones" else ["original_usd", "resolved_usd", "pending_usd"]
                     if transaction_type in complementary_transactions.KINDS else ["original_usd", "assigned_usd", "surplus_usd", "pending_usd"])
    totals = {field: money(0) for field in amount_fields}
    details = []
    for index, row in enumerate(selected):
        item = {"name": row.name, "doctype": doctype, "state": states[row.name]}
        if transaction_type == "Aplicaciones":
            amounts = progress[row.name]
            item.update(document=row.parent, row_index=row.get("idx"), date=row.get("event_date"),
                        client_name=row.get("client_name"), client_number=row.get("client_number"), loan_number=row.get("loan_number"),
                        reference=row.get("reference"), voucher=row.get("voucher"), receipt=row.get("receipt"),
                        **{field: amounts[field] for field in ("original_usd", "adjustment_usd", "net_usd", "assigned_usd", "rounding_usd", "pending_usd")},
                        observations=" · ".join(amounts["observations"]),
                        status_detail=_("Resultado registrado: {0}").format(row.get("deposit_match_status") or "Pendiente"),
                        difference_reason=row.get("difference_reason") or "",
                        reason=row.get("deposit_match_reason") or row.get("match_reason") or "")
            item['complementary_usd'] = (None if amounts['adjustment_usd'] is None or amounts['rounding_usd'] is None
                else money_float(money(amounts['adjustment_usd']) - money(amounts['rounding_usd'])))
        elif transaction_type in complementary_transactions.KINDS:
            balance = row["_balance"]
            item.update(row["_progress"])
            item.update(document=row.name, date=row.get("event_date"), category=row.get("category"),
                        client_name=row.get("client_name"), client_number=row.get("client_number"), loan_number=row.get("loan_number"),
                        voucher=row.get("source_voucher") or row.get("voucher"), reference=row.get("accounting_reference") or row.get("reference"),
                        signed_usd=row.get("amount_usd"), used_label=balance["used_label"],
                        management_pending_usd=balance["management_pending_usd"], management_status=balance["management_status"],
                        reason=row.get("source_description") or row.get("description") or "", observations=row.get("review_notes") or "")
        else:
            confirmed = row.get("docstatus") == 1
            assigned = money(row.get("allocated_usd")) if confirmed else money(0)
            surplus = money(row.get("justified_surplus_usd")) if confirmed else money(0)
            pending = deposit_pending_usd(row, states[row.name])
            item.update(document=row.name, date=row.get("deposit_date"), reference=row.get("deposit_reference"),
                        voucher=row.get("deposit_voucher"), bank_account=row.get("bank_account"),
                        original_currency=row.get("deposit_currency"), original_amount=row.get("deposit_amount"),
                        original_usd=row.get("amount_usd"), assigned_usd=money_float(assigned), surplus_usd=money_float(surplus),
                        pending_usd=None if pending is None else money_float(pending),
                        difference_reason=row.get("difference_reason") or "",
                        status_detail=row.get("result") if confirmed else "Borrador")
        for field in amount_fields:
            # Unknown attribution/conversion must not produce a misleading partial total.
            totals[field] = None if totals[field] is None or item.get(field) is None else totals[field] + money(item[field])
        if start <= index < start + 100:
            item["reconciliation_history"] = history.get(row.name, [])
            details.append(item)
    return {"rows": details, "total": len(records), "filtered_count": count, "start": start, "page_length": 100,
            "summary": transaction_amount_summary(records, sources, progress, transaction_type)
            if visualization == "Importe" else transaction_summary(records),
            "totals": {field: None if value is None else money_float(value) for field, value in totals.items()}}
