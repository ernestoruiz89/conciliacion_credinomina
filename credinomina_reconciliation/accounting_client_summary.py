"""Read-only, import-scoped customer balances; never invent a cash split."""
import json
from collections import defaultdict

import frappe

from credinomina_reconciliation.reconciliation import converted_amount
from credinomina_reconciliation.rounding import money, money_float, sum_money


def entries(value):
    result = json.loads(value or '[]') if isinstance(value, str) else value or []
    if not isinstance(result, list) or any(not isinstance(row, dict) for row in result):
        raise ValueError('Detalle de distribución inválido; revise la conciliación.')
    return result


def collection_links(row, net):
    if row.get('match_status') not in {'Conciliado', 'Enlace provisional'}:
        return []
    links = entries(row.get('application_allocation_detail'))
    if not links and row.get('collection_row_id'):
        links = [{'collection_row_id': row.get('collection_row_id'), 'amount_usd': net}]
    return links


def collection_link_issue(links, net, collections, usage=None):
    """Validate monetary links before any report treats them as applied debt."""
    amounts = defaultdict(lambda: money(0))
    for link in links:
        amount = money(link.get('amount_usd'))
        if amount < 0:
            return 'Vínculos de aplicación inconsistentes: hay un importe negativo; revise la conciliación.'
        amounts[link.get('collection_row_id')] += amount
    linked = sum_money(amounts.values())
    if linked > money(net):
        return (f'Vínculos de aplicación inconsistentes: suman US$ {linked:.2f} '
                f'y el aplicado neto es US$ {money(net):.2f}; revise la conciliación.')
    for claim, amount in amounts.items():
        collection = collections.get(claim)
        if collection is None:
            return 'Distribución no disponible: revise los vínculos de la aplicación y sus permisos.'
        applied = collection.get('applied_usd')
        if applied is not None and (amount > money(applied) or (
                usage is not None and usage.get(claim, 0) > money(applied))):
            return 'Vínculos de aplicación inconsistentes: superan el aplicado de la cobranza; revise la conciliación.'
    return ''


def explicit_collection_cash(collection):
    """Return executed cash by application only when every portion is explicit.

    Direct application cash is projected onto payroll for display, but already
    belongs to its application's own journal. It must not cover a legacy claim
    for a second time. Unsplit legacy cash or tolerance remains unattributable.
    """
    if money(collection.get('rounding_adjustment_usd')):
        return None
    assigned = defaultdict(lambda: money(0))
    for entry in entries(collection.get('remittance_detail')):
        if entry.get('destino') == 'Partida complementaria' or entry.get('aplicacion_directa'):
            continue
        amount = money(entry.get('importe_usd'))
        if not amount:
            continue
        parts = entries(entry.get('aplicaciones_fifo'))
        if not parts:
            return None
        if (amount < 0 or any(not part.get('application_id') or money(part.get('amount_usd')) <= 0 for part in parts)
                or sum_money(part.get('amount_usd') for part in parts) != amount):
            raise ValueError('La distribución por aplicación no coincide con el depósito; revise la cobranza.')
        for part in parts:
            assigned[part['application_id']] += money(part['amount_usd'])
    if collection.get('applied_usd') is not None and sum_money(assigned.values()) > money(collection['applied_usd']):
        raise ValueError('La distribución por aplicación supera el aplicado de la cobranza.')
    return dict(assigned) if assigned else None


def _client_group_key(row, index):
    return next(((field, str(row.get(field))) for field in
                 ('client_number', 'client', 'national_id', 'loan_number') if row.get(field)),
                ('row', row.get('name') or index))


def historical_amounts(row, document):
    """Cash, rounding and customer credit from a linked historical application."""
    if row.get('match_status') != 'Conciliado' or not (row.get('historical_period') or document.get('historical_period')):
        return 0, 0, 0
    detail = entries(row.get('historical_detail'))
    return (row.get('historical_remitted_usd') or 0,
            sum_money(item.get('diferencia_usd') for item in detail),
            sum_money(item.get('importe_usd') for item in detail
                      if item.get('saldo_a_favor') or item.get('origen') == 'Saldo a favor'))


def balance_after_assignment(net, paid, rounding):
    if net is None or paid is None or rounding is None:
        return None, ''
    remaining = money(net) + money(rounding) - money(paid)
    if remaining < 0:
        return money(0), 'Asignación mayor al aplicado neto; revise la distribución.'
    return remaining, ''


def build_summary(document, collections, *, collection_usage=None, group_by_row=False):
    customers, claims = {}, defaultdict(list)

    def add(group, net, paid=0, rounding=0, reason='', credit=0):
        for field, value in [('applied_usd', net), ('assigned_usd', paid), ('rounding_usd', rounding), ('credit_usd', credit)]:
            group[field] = None if value is None or group[field] is None else group[field] + money(value)
        balance, excess = balance_after_assignment(net, paid, rounding)
        group['balance_usd'] = None if balance is None or group['balance_usd'] is None else group['balance_usd'] + balance
        reason = excess or reason
        if reason:
            group['observations'].add(reason)

    for index, row in enumerate(document.get('rows') or []):
        if row.get('event_type') != 'Aplicacion' or not row.get('effective') or row.get('match_status') == 'Ignorado':
            continue
        identity = ('row', row.get('name') or index) if group_by_row else _client_group_key(row, index)
        group = customers.setdefault(identity, dict(client_name=row.get('client_name') or 'Sin identificar',
            client_number=row.get('client_number') or '', source_row_name=row.get('name') or '',
            loans=set(), applications=0,
            applied_usd=money(0), assigned_usd=money(0), rounding_usd=money(0), credit_usd=money(0), balance_usd=money(0), observations=set()))
        group['applications'] += 1
        if row.get('loan_number'):
            group['loans'].add(row.get('loan_number'))
        net = converted_amount(row, 'USD')
        if net is None:
            add(group, None, None, None, 'Falta conversión a US$.')
            continue
        historical = row.get('historical_period') or document.get('historical_period') or document.get('historical_backfill') or row.get('processing_route') == 'Historica'
        if historical:
            paid, rounding, credit = historical_amounts(row, document)
            add(group, net, paid, rounding, credit=credit)
            continue
        links = collection_links(row, net)
        linked = sum_money(link.get('amount_usd') for link in links)
        issue = collection_link_issue(links, net, collections, collection_usage)
        if issue:
            add(group, net, None, None, issue)
            continue
        for link in links:
            claims[link.get('collection_row_id')].append((group, money(link.get('amount_usd')), row.get('name')))
        add(group, money(net) - linked)

    for claim, parts in claims.items():
        collection = collections.get(claim)
        local = sum_money(amount for _, amount, _ in parts)
        groups = {id(group) for group, _, _ in parts}
        explicit = explicit_collection_cash(collection) if collection else None
        if explicit is not None and all(name or not explicit for _, _, name in parts):
            by_application = {}
            for group, amount, name in parts:
                key = (id(group), name)
                previous = by_application.get(key, (group, money(0)))
                by_application[key] = (group, previous[1] + amount)
            for (_group_id, name), (group, amount) in by_application.items():
                credit = sum_money(part.get('amount_usd')
                    for item in entries(collection.get('remittance_detail'))
                    if (item.get('saldo_a_favor') or item.get('origen') == 'Saldo a favor')
                    and item.get('destino') != 'Partida complementaria' and not item.get('aplicacion_directa')
                    for part in entries(item.get('aplicaciones_fifo')) if part.get('application_id') == name)
                add(group, amount, explicit.get(name, 0), credit=credit)
            continue
        cash = sum_money(item.get('importe_usd') for item in entries(collection.get('remittance_detail'))
                         if item.get('destino') != 'Partida complementaria' and not item.get('aplicacion_directa')) if collection else 0
        rounding = money(collection.get('rounding_adjustment_usd')) if collection else 0
        overlinked = collection and collection.get('applied_usd') is not None and local > money(collection['applied_usd'])
        uncertain = not collection or overlinked or len(groups) > 1 or ((cash or rounding) and local != money(collection.get('applied_usd')))
        if uncertain:
            for group, amount, _name in parts:
                add(group, amount, None, None, 'Distribución compartida o no disponible: no se puede atribuir el depósito a esta importación. Consulte el período.')
        else:
            credit = sum_money(item.get('importe_usd') for item in entries(collection.get('remittance_detail'))
                if (item.get('saldo_a_favor') or item.get('origen') == 'Saldo a favor')
                and item.get('destino') != 'Partida complementaria' and not item.get('aplicacion_directa'))
            add(parts[0][0], local, cash, rounding, credit=credit)

    rows = []
    for group in customers.values():
        group['status'] = ('Revisar' if group['observations'] else 'Parcial' if group['balance_usd'] > 0 and group['assigned_usd'] > 0
                           else 'Pendiente' if group['balance_usd'] > 0 else 'Conciliado')
        rows.append({**group, 'loans': sorted(group['loans']), 'observations': sorted(group['observations']),
                     **{field: None if group[field] is None else money_float(group[field]) for field in ('applied_usd', 'assigned_usd', 'rounding_usd', 'credit_usd', 'balance_usd')}})
    rows.sort(key=lambda row: (row['client_name'].casefold(), row['client_number']))
    return rows


def balance_totals(document, rows):
    """Import-level coverage from the same attributable client balances."""
    adjustments = sum_money(row.get('application_adjustment_usd') for row in document.get('rows') or []
                            if row.get('event_type') == 'Aplicacion' and row.get('effective') and row.get('match_status') != 'Ignorado')

    def total(field):
        values = [row.get(field) for row in rows]
        return None if any(value is None for value in values) else sum_money(values)

    net = total('applied_usd')
    deposits = total('assigned_usd')
    rounding = total('rounding_usd')
    balance = total('balance_usd')
    from credinomina_reconciliation.company_conversion import from_rows
    proofs = from_rows(document.get('rows') or [])
    source_ids = {row.get('name') for row in document.get('rows') or []}
    conversion = money(0)
    for proof in proofs:
        if not set(proof['application_ids']) <= source_ids:
            deposits = None  # A shared employer correction cannot be split by import.
            conversion = None
            break
        conversion -= money(proof['amount_usd'])
    if deposits is not None:
        deposits -= conversion
    # Reused customer credit is coverage from a complementary item, not another
    # bank receipt. Its persisted application entries identify the exact amount.
    credits = total('credit_usd')
    if deposits is not None:
        deposits -= credits
    return {
        'amount_usd': money_float(net + adjustments) if net is not None else None,
        'deposits_usd': money_float(deposits) if deposits is not None else None,
        'complementary_usd': money_float(adjustments - rounding + credits) if rounding is not None else None,
        'balance_usd': money_float(balance) if balance is not None else None,
        **({'conversion_usd': money_float(conversion) if conversion is not None else None} if proofs else {}),
    }


def row_amounts(document, collections):
    """Attribute coverage per movement without dividing shared collections."""
    if document.get('docstatus') == 2:
        return {}
    sources = {row.get('name'): row for row in document.get('rows') or []}
    result = {}
    for row in build_summary(document, collections, group_by_row=True):
        name = row['source_row_name']
        if not name:
            continue
        paid, rounding = row['assigned_usd'], row['rounding_usd']
        applied = (money(paid) + money(sources[name].get('application_adjustment_usd')) - money(rounding)
                   if paid is not None and rounding is not None else None)
        result[name] = dict(applied_usd=money_float(applied) if applied is not None else None,
            balance_usd=row['balance_usd'], issue=' · '.join(row['observations']))
    return result


def client_statement_columns(document, rows):
    """Use the import summary's four components for each actual client group.

    Keep build_summary's net/coverage fields intact: reconciliation and row
    balances depend on them. A company correction shared across clients remains
    unattributable, just as it does across imports; never prorate it by amounts.
    """
    grouped, keys = defaultdict(list), {}
    for index, source in enumerate(document.get('rows') or []):
        if source.get('event_type') != 'Aplicacion' or not source.get('effective') or source.get('match_status') == 'Ignorado':
            continue
        key = _client_group_key(source, index)
        grouped[key].append(source)
        keys[source.get('name')] = key
    result = []
    for row in rows:
        sources = grouped.get(keys.get(row['source_row_name']), [])
        amounts = balance_totals({'rows': sources}, [row])
        observations = list(row.get('observations') or [])
        if amounts.get('conversion_usd') is None and 'conversion_usd' in amounts:
            observations.append('Diferencia documentada de empresa compartida: el efectivo por cliente no se puede separar sin inventar un reparto.')
        elif amounts.get('conversion_usd'):
            observations.append(f"Diferencia documentada de empresa: US$ {amounts['conversion_usd']:.2f}. Se conserva por separado; no es una partida complementaria del core.")
        result.append({**row, **{field: amounts[field] for field in ('amount_usd', 'deposits_usd', 'complementary_usd')},
                       'observations': observations})
    return result


def _collections_for_import(document, *, check_permissions=False):
    ids = set()
    for row in document.rows:
        if row.event_type == 'Aplicacion' and row.effective and not (row.historical_period or document.historical_period or document.historical_backfill or row.processing_route == 'Historica'):
            ids.update(link.get('collection_row_id') for link in collection_links(row, converted_amount(row, 'USD')))
    collections, readable = {}, {}
    names = sorted(name for name in ids if name)
    for offset in range(0, len(names), 500):
        for row in frappe.get_all('CN Collection Row', filters={'name': ['in', names[offset:offset + 500]], 'parenttype': 'CN Reconciliation Period', 'parentfield': 'collection_rows'},
                                 fields=['name', 'parent', 'applied_usd', 'remittance_detail', 'rounding_adjustment_usd'], limit_page_length=0):
            if check_permissions and row.parent not in readable:
                readable[row.parent] = frappe.has_permission('CN Reconciliation Period', 'read', doc=row.parent)
            if not check_permissions or readable[row.parent]:
                collections[row.name] = row
    return collections


def stored_balance_totals(document):
    """Calculate the list columns from the same evidence as the form summary."""
    try:
        return balance_totals(document, build_summary(document, _collections_for_import(document)))
    except (TypeError, ValueError, ArithmeticError):
        # Corrupt historical detail must not turn a display column into a
        # blocker for saving or migrating the underlying evidence.
        return {'amount_usd': None, 'deposits_usd': None,
                'complementary_usd': None, 'balance_usd': None}


@frappe.whitelist()
def get_client_summary(import_name):
    document = frappe.get_doc('CN Accounting Import', import_name)
    document.check_permission('read')
    collections = _collections_for_import(document, check_permissions=True)
    rows = build_summary(document, collections)
    return {'rows': client_statement_columns(document, rows), 'totals': balance_totals(document, rows),
            'row_amounts': row_amounts(document, collections)}
