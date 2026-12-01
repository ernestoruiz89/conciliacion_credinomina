"""Follow applications from one accounting month through later settlement dates."""
from datetime import date, timedelta
from html import escape

import frappe
from frappe import _
from frappe.utils import cint, nowdate

from credinomina_reconciliation.accounting_client_summary import entries, explicit_collection_cash
from credinomina_reconciliation.client_identity import name_key
from credinomina_reconciliation.historical_cutoff import application_checkpoints
from credinomina_reconciliation.parsers import canonical_credit_number, canonical_identifier
from credinomina_reconciliation.rounding import money, money_float


PERSON_VIEW = 'Detalle por persona'
ZERO = money(0)
METRICS = (
    ('applied_usd', 'Aplicado neto del mes US$'),
    ('linked_before_usd', 'Vinculado antes del mes US$'),
    ('linked_in_month_usd', 'Vinculado en el mes US$'),
    ('expected_usd', 'Esperado en el mes siguiente US$'),
    ('linked_next_usd', 'Vinculado en el mes siguiente US$'),
    ('linked_later_usd', 'Vinculado en meses posteriores US$'),
    ('balance_usd', 'Saldo al corte US$'),
    ('closing_adjustment_usd', 'Ajustes al cierre US$'),
    ('later_adjustment_usd', 'Ajustes posteriores al cierre US$'),
)


def _next_month(month):
    return (month.replace(day=28) + timedelta(days=4)).replace(day=1)


def _dates(filters):
    today = date.fromisoformat(nowdate())
    default_month = (today.replace(day=1) - timedelta(days=1)).replace(day=1)
    try:
        month = str(filters.get('application_month') or default_month)
        first = date.fromisoformat(month + ('-01' if len(month) == 7 else '')).replace(day=1)
        cutoff = date.fromisoformat(str(filters.get('cutoff_date') or today))
    except ValueError:
        frappe.throw(_('Indique un mes de aplicación y una fecha de corte válidos.'))
    if cutoff < first:
        frappe.throw(_('El corte debe ser igual o posterior al inicio del mes de aplicación.'))
    if cutoff > today:
        frappe.throw(_('La fecha de corte no puede ser futura.'))
    return first, cutoff


def _application_ids(row):
    return {name.strip() for name in (row.get('source_rows') or '').split(',') if name.strip()}


def _selected(applications, first, following):
    start, end = str(first), str(following)

    def belongs(row):
        return start <= str(row.get('application_date') or '')[:10] < end

    for row in applications:
        parts = row.get('_statement_parts')
        if not parts:
            if belongs(row):
                yield row
            continue
        cohort = [part for part in parts if belongs(part)]
        if len(cohort) == len(parts):
            yield row
        else:
            # An unsplit claim that covers several months cannot supply an
            # individual month's cash without evidence of the actual allocation.
            for part in cohort:
                yield dict(part, paid_usd=None, amount_usd=None)


def _linked_before(row, first, sources, collections):
    paid = row.get('paid_usd')
    if paid is None or not money(paid):
        return None if paid is None else ZERO
    ids = _application_ids(row)
    dated = []
    claim = collections.get(row.get('collection_row_id'))
    if claim:
        explicit = explicit_collection_cash(claim) is not None
        for entry in entries(claim.get('remittance_detail')):
            if entry.get('destino') == 'Partida complementaria' or entry.get('aplicacion_directa'):
                continue
            amount = (sum((money(part.get('amount_usd')) for part in entries(entry.get('aplicaciones_fifo'))
                           if part.get('application_id') in ids), ZERO) if explicit else money(entry.get('importe_usd')))
            if amount:
                dated.append((entry.get('fecha'), amount))
    else:
        for name in ids:
            for entry in entries(sources.get(name, {}).get('historical_detail')):
                dated.append((entry.get('fecha'), money(entry.get('importe_usd'))))
    if any(not day for day, _ in dated) or sum((amount for _, amount in dated), ZERO) != money(paid):
        return None
    return sum((amount for day, amount in dated if str(day)[:10] < str(first)), ZERO)


def _person(row):
    number = canonical_identifier(row.get('client_number') or row.get('client'))
    if number:
        return number, ('client', number)
    # A matching loan disambiguates equal names without a client identifier.
    return '', ('name_and_loan', name_key(row.get('client_name')), canonical_credit_number(row.get('loan_number')))


def _sum(values):
    total = ZERO
    for value in values:
        if value is None:
            return None
        total += money(value)
    return total


def _position(snapshot, first, following, employer, by_person, opening):
    evidence = snapshot['position_context']
    sources = {row['name']: row for row in evidence['sources']} if opening else {}
    collections = evidence['collections']
    groups = {}
    for row in _selected(snapshot['applications'], first, following):
        company = row.get('employer')
        if employer and company != employer:
            continue
        number, identity = _person(row) if by_person else ('', ())
        key = (company or '', identity)
        group = groups.setdefault(key, dict(employer=company, client_number=number,
            client_name=row.get('client_name') if by_person else '', ids=set(),
            applied=ZERO, linked=ZERO, balance=ZERO, before=ZERO))
        group['ids'].update(_application_ids(row))
        if by_person and not group['client_name']:
            group['client_name'] = row.get('client_name')
        for field, source in (('applied', 'applied_usd'), ('linked', 'paid_usd'), ('balance', 'amount_usd')):
            group[field] = _sum((group[field], row.get(source)))
        if opening and group['before'] is not None:
            group['before'] = _sum((group['before'], _linked_before(row, first, sources, collections)))
    return groups


def _change(after, before):
    return None if after is None or before is None else after - before


def _line(base, next_month, end):
    # Settled rows remain in the cohort. If a grouped claim changes membership
    # across cuts, retain its saldo and avoid inventing a monthly split.
    identity = end or base or next_month
    base, next_month, end = (row or {} for row in (base, next_month, end))
    linked = base.get('linked')
    before = base.get('before')
    next_linked = (_change(next_month.get('linked'), linked)
                   if base.get('ids') == next_month.get('ids') else None)
    later_linked = (_change(end.get('linked'), next_month.get('linked'))
                    if next_month.get('ids') == end.get('ids') else None)
    expected = base.get('balance')
    applied = base.get('applied')
    balance = end.get('balance')
    closing_adjustment = _change(_sum((expected, linked)), applied)
    later_adjustment = _change(_sum((balance, next_linked, later_linked)), expected)
    return dict(employer=identity['employer'], client_number=identity['client_number'],
        client_name=identity['client_name'], usd_currency='USD', applications=len(identity['ids']),
        applied_usd=applied, linked_before_usd=before, linked_in_month_usd=_change(linked, before),
        expected_usd=expected, linked_next_usd=next_linked, linked_later_usd=later_linked, balance_usd=balance,
        closing_adjustment_usd=closing_adjustment, later_adjustment_usd=later_adjustment)


def execute(filters=None):
    filters = filters or {}
    first, cutoff = _dates(filters)
    following = _next_month(first)
    close = min(cutoff, following - timedelta(days=1))
    next_close = min(cutoff, _next_month(following) - timedelta(days=1))
    by_person = filters.get('view_mode') == PERSON_VIEW
    warnings, positions = set(), {}
    for day, snapshot in application_checkpoints((close, next_close, cutoff), application_month=first):
        positions[day] = _position(snapshot, first, following, filters.get('employer'), by_person, day == close)
        warnings.update(snapshot['warnings'])

    base, next_month, end = (positions[day] for day in (close, next_close, cutoff))
    rows = [_line(base.get(key), next_month.get(key), end.get(key)) for key in base.keys() | next_month.keys() | end.keys()]
    if cint(filters.get('only_pending')):
        rows = [row for row in rows if row['balance_usd'] is not None and row['balance_usd'] > ZERO]
    rows.sort(key=lambda row: (row['employer'] or '', row['client_name'] or '', row['client_number']))
    totals = dict(_is_total=True, employer=_('Total general'), usd_currency='USD',
                  applications=sum(row['applications'] for row in rows),
                  **{field: _sum(row[field] for row in rows) for field, _label in METRICS})
    uncertain = sum(any(row[field] is None for field, _label in METRICS) for row in rows)
    if rows:
        rows.append(totals)
    for row in rows:
        for field, _label in METRICS:
            if row[field] is not None:
                row[field] = money_float(row[field])

    message = _('Aplicaciones del {0} al {1}. Mes siguiente {2}. Corte efectivo {3}. '
        'Esperado es el saldo al cierre del mes de aplicación. Los vínculos usan la fecha efectiva '
        'del depósito o del saldo a favor aplicado. Se incluye la cobertura anterior al mes. '
        'Los ajustes muestran el efecto de las compensaciones y el redondeo sobre el saldo.').format(
            first.strftime('%d/%m/%Y'), close.strftime('%d/%m/%Y'), following.strftime('%m/%Y'), cutoff.strftime('%d/%m/%Y'))
    if close < following - timedelta(days=1):
        message += ' ' + _('El mes de aplicación está incompleto al corte.')
    if uncertain:
        message += ' ' + _('{0} filas tienen importes sin determinar por conversión o cobertura compartida.').format(uncertain)
    if warnings:
        message += '<details><summary>' + _('Advertencias de la reconstrucción') + '</summary><ul>' + ''.join(
            '<li>' + escape(warning) + '</li>' for warning in sorted(warnings)) + '</ul></details>'
    return _columns(by_person), rows, message


def _columns(by_person):
    columns = [dict(fieldname='employer', label=_('Empresa'), fieldtype='Link', options='CN Employer', width=185)]
    if by_person:
        columns += [
            dict(fieldname='client_name', label=_('Persona'), fieldtype='Data', width=235),
            dict(fieldname='client_number', label=_('Nro. Cliente'), fieldtype='Data', width=105),
        ]
    columns.append(dict(fieldname='applications', label=_('Aplicaciones'), fieldtype='Int', width=105))
    return columns + [dict(fieldname=field, label=_(label), fieldtype='Currency', options='usd_currency',
                           precision=2, width=150) for field, label in METRICS]
