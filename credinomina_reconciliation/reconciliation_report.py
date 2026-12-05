"""Two-stage report, with identical client/loan evidence for both views."""
from collections import defaultdict
from decimal import Decimal
import re

import frappe
from frappe.utils import get_last_day, getdate

from credinomina_reconciliation.accounting_client_summary import entries
from credinomina_reconciliation.application_quality import collection_quality
from credinomina_reconciliation.credit_lookup import get_credit_rows
from credinomina_reconciliation.parsers import canonical_credit_number, canonical_identifier
from credinomina_reconciliation.parsers import COLLECTION_COMMENT_FIELDS, collection_comment
from credinomina_reconciliation.reconciliation import converted_amount
from credinomina_reconciliation.report_records import records, child_records, require_complete_evidence, PAGE_SIZE
from credinomina_reconciliation.rounding import money, money_float, sum_money


AMOUNTS = ('collection_usd', 'application_usd', 'deposit_usd', 'credit_used_usd',
           'cash_adjustment_usd', 'conversion_usd', 'open_usd', 'detail_received_usd', 'detail_unassigned_usd')
COMMENTS = (*COLLECTION_COMMENT_FIELDS, 'first_exception_comment', 'deposit_difference_notes')
_NUMERIC_CREDIT = re.compile(r'^([0-9]+)(-[0-9]+)?$')
ZERO = money(0)


def _portfolio_rows(cut, loans):
    """Large numeric loan sets scan a readable cut once with the legacy match."""
    keys = {canonical_credit_number(loan) for loan in loans} - {''}
    fields = ['credit_number', 'credit_status', 'employer']
    filters = {'parent': cut, 'parenttype': 'CN Credit Portfolio Snapshot', 'parentfield': 'rows'}
    numeric = {key for key in keys if re.fullmatch(r'[0-9]+-[0-9]+', key)}
    if len(numeric) < PAGE_SIZE:
        return get_credit_rows('CN Credit Portfolio Row', filters=filters,
                               fields=fields, loan_field='credit_number', loans=keys)
    # Check the stored text before normalizing: the anchored ledger lookup
    # rejects surrounding spaces and quotes. One pattern covers every cycle.
    result = []
    for credit in child_records('CN Credit Portfolio Row', [cut], 'CN Credit Portfolio Snapshot', 'rows',
                                fields=fields, page_size=2000):
        match = _NUMERIC_CREDIT.match(str(credit.get('credit_number') or ''))
        if match and (match[1].lstrip('0') or '0') + (match[2] or '-1') in numeric:
            result.append(credit)
    # Keep database collation/case rules for any alphanumeric credit numbers.
    if keys - numeric:
        result.extend(get_credit_rows('CN Credit Portfolio Row', filters=filters,
                      fields=fields, loan_field='credit_number', loans=keys - numeric))
    return result


def add_portfolio_status(periods, details):
    """Read each credit's original status from the latest accessible monthly cut."""
    if not details:
        return
    for row in details:
        row['portfolio_credit_status'] = 'No aplica' if row.get('_company_conversion') or row.get('_detail_unavailable') else 'Sin corte de cartera aplicable'
    if not frappe.has_permission('CN Credit Portfolio Snapshot', 'read'):
        return
    months = {period['name']: get_last_day(period['payroll_month'] if period.get('reconciliation_mode') == 'Historica'
                                           else period.get('cutoff_date') or period['payroll_month']) for period in periods}
    cuts = list(records('CN Credit Portfolio Snapshot', filters={
        'disabled': 0, 'docstatus': ['!=', 2],
        'status': ['in', ['Importado', 'Importado con alertas']],
        'report_date': ['<=', max(months.values())],
    }, fields=['name', 'report_date'], order_by='report_date desc, name desc'))
    dated_cuts = [(getdate(cut['report_date']), cut['name']) for cut in cuts]
    by_month = {month: next((cut for day, cut in dated_cuts if day <= month), None) for month in set(months.values())}
    by_period = {name: by_month[month] for name, month in months.items()}
    loans_by_cut = defaultdict(set)
    for row in details:
        if by_period[row['name']] and not row.get('_company_conversion') and not row.get('_detail_unavailable'):
            loans_by_cut[by_period[row['name']]].add(row['loan_number'])
    by_credit = defaultdict(list)
    for cut, loans in loans_by_cut.items():
        for credit in _portfolio_rows(cut, loans):
            by_credit[(cut, canonical_credit_number(credit['credit_number']))].append(credit)
    for row in details:
        if row.get('_company_conversion') or row.get('_detail_unavailable'):
            continue
        cut = by_period[row['name']]
        if not cut:
            continue
        matches = by_credit[(cut, row['loan_number'])]
        if not matches:
            status = 'Crédito no encontrado en corte'
        elif len(matches) != 1:
            status = 'Crédito duplicado en corte'
        elif matches[0].get('employer') != row['employer']:
            status = 'Empresa distinta en corte'
        else:
            status = matches[0].get('credit_status') or 'Sin estado en corte'
        row['portfolio_credit_status'] = status


def load_direct_applications(period_names):
    """Discover dependencies without exposing unreadable imports or their amounts."""
    result = []
    names = sorted(period_names)
    for offset in range(0, len(names), PAGE_SIZE):
        scope = {'historical_period': ['in', names[offset:offset + PAGE_SIZE]],
                 'event_type': 'Aplicacion', 'effective': 1, 'match_status': 'Conciliado'}
        parents = sorted({row.parent for row in records_for_dependencies(scope)})
        for start in range(0, len(parents), PAGE_SIZE):
            filters = {'name': ['in', parents[start:start + PAGE_SIZE]], 'docstatus': ['!=', 2]}
            readable = list(records('CN Accounting Import', filters=filters, fields=['name']))
            require_complete_evidence('CN Accounting Import', [row.name for row in readable], filters=filters)
            result.extend(child_records('CN Source Row', [row.name for row in readable],
                'CN Accounting Import', 'rows', filters=scope, parent_batch_size=24, page_size=2000, fields=[
                    'name', 'parent', 'event_type', 'historical_period', 'client', 'client_number', 'client_name',
                    'national_id', 'loan_number', 'currency', 'amount', 'equivalent_currency',
                    'equivalent_amount', 'manual_fx_rate', 'fx_basis', 'application_adjustment_usd',
                    'historical_remitted_usd', 'historical_detail', 'collection_row_id',
                    'application_allocation_detail', 'difference_reason']))
    return result


def records_for_dependencies(scope):
    # Internal IDs only; financial reads below require permission to each parent.
    from credinomina_reconciliation.report_records import _pages
    # The unique parent is also the pagination tiebreaker, not a child row ID.
    return _pages(frappe.get_all, 'CN Source Row', fields=['parent', 'parent as name'],
                  filters={**scope, 'parenttype': 'CN Accounting Import', 'parentfield': 'rows'},
                  group_by='parent', order_by='parent asc')


def _add(row, field, value):
    if row[field] is None or value is None:
        row[field] = None
    elif value:
        # Accumulators already contain cents. Zero adds no financial information.
        row[field] += money(value)


def _collection_projections(applications):
    amounts, uncertain_periods = defaultdict(lambda: money(0)), set()
    for source in applications:
        try:
            detail = source.get('application_allocation_detail')
            if not source.get('collection_row_id') and detail in (None, '', '[]', []):
                continue
            links = entries(detail)
            if not links and not source.get('collection_row_id'):
                continue
            net = converted_amount(source, 'USD')
            if not links:
                links = [dict(collection_row_id=source['collection_row_id'], amount_usd=net)]
            values = [Decimal(str(link.get('amount_usd'))) for link in links]
            if (any(not link.get('collection_row_id') for link in links)
                    or any(not value.is_finite() or value < 0 for value in values)
                    or net is None or sum_money(values) > money(net)):
                raise ValueError('Vínculos de aplicación no determinables')
            for link, value in zip(links, values):
                amounts[link['collection_row_id']] += money(value)
        except (ValueError, ArithmeticError, TypeError):
            uncertain_periods.add(source.get('historical_period'))
    return amounts, uncertain_periods


def _cash(row, details, applied, expected_cash, *, collection_adjustment=None):
    try:
        cash = credit = total = ZERO
        adjustment = money(collection_adjustment) if collection_adjustment is not None else ZERO
        for entry in entries(details):
            amount = Decimal(str(entry.get('importe_usd', 0)))
            difference = Decimal(str(entry.get('diferencia_usd', 0)))
            if not amount.is_finite() or not difference.is_finite():
                raise ValueError('Importe inválido en el detalle de distribución')
            amount = money(amount)
            total += amount
            direct = entry.get('aplicacion_directa')
            if difference:
                if collection_adjustment is None:
                    adjustment += money(difference)
                elif direct:
                    adjustment -= money(difference)
            if not direct and entry.get('destino') != 'Partida complementaria':
                if entry.get('saldo_a_favor'):
                    credit += amount
                else:
                    cash += amount
        if expected_cash is not None and total != money(expected_cash):
            raise ValueError('Cobertura sin detalle verificable')
        if applied is None or cash < 0 or credit < 0:
            raise ValueError('Importes no determinables')
        _add(row, 'deposit_usd', cash)
        _add(row, 'credit_used_usd', credit)
        _add(row, 'cash_adjustment_usd', adjustment)
        # Sum pending claims, never net one customer's excess against another debt.
        _add(row, 'open_usd', max(money(applied) + money(adjustment) - cash - credit, 0))
    except (ArithmeticError, ValueError, TypeError):
        for field in ('deposit_usd', 'credit_used_usd', 'cash_adjustment_usd', 'open_usd'):
            row[field] = None
        row['_notes'].add('Cobertura no determinable: revise el detalle de distribución.')


def _finish(row):
    for field in AMOUNTS:
        if row[field] is not None:
            row[field] = float(row[field])  # _add already rounded each contribution to cents.
    row['collection_difference_usd'] = (None if row['collection_usd'] is None or row['application_usd'] is None
        else money_float(money(row['collection_usd']) - money(row['application_usd'])))
    row['deposit_difference_usd'] = (None if row['application_usd'] is None or row['deposit_usd'] is None
        else money_float(money(row['application_usd']) - money(row['deposit_usd'])))
    row['collection_control'] = ('No aplica' if row['_no_collection'] else 'Sin cobranza' if not row['_has_collection']
        else 'Sin base' if row['collection_difference_usd'] is None
        else 'Con diferencias' if row['collection_difference_usd'] else 'Conforme')
    row['cash_control'] = ('Revisar' if row['open_usd'] is None else 'Pendiente' if row['open_usd'] > 0
        else 'Con excedente' if row['deposit_difference_usd'] is not None
        and money(row['deposit_difference_usd']) + money(row['cash_adjustment_usd']) - money(row['credit_used_usd']) - money(row['conversion_usd']) < 0
        else 'Cubierta' if row['application_usd'] else 'Sin aplicación')
    if row['detail_received_usd'] is None or row['detail_unassigned_usd'] is None:
        row['cash_control'] = 'Revisar detalle del depósito'
    elif row['detail_unassigned_usd'] > 0 and row['open_usd'] is not None:
        row['cash_control'] = ('Pendiente y recibido sin distribuir' if row['open_usd'] else 'Recibido sin distribuir')
    row['observations'] = ' · '.join(sorted(row['_notes']))
    row['has_difference'] = bool(row['_notes'] or row['collection_control'] in {'Sin cobranza', 'Sin base', 'Con diferencias'}
        or row['deposit_difference_usd'] or row['detail_unassigned_usd']
        or row['cash_control'] in {'Revisar', 'Pendiente', 'Con excedente', 'Revisar detalle del depósito'})
    return row


def build_views(periods, collections, applications, deposit_details=(), *, cash_claims=None, source_rows=None,
                detail_labels=True):
    """Remove direct projections once; keep per-loan cash claims even for the unlabeled summary."""
    period_map = {row['name']: row for row in periods}
    direct, uncertain_projections = _collection_projections(applications)
    groups = {}

    def group(period_name, source, *, individual=False):
        period = period_map[period_name]
        client = source.get('client') or source.get('client_number') or ''
        national_id = source.get('national_id') or ''
        loan = canonical_credit_number(source.get('loan_number'))
        identity = ('client', canonical_identifier(client), loan) if client else ('national_id', canonical_identifier(national_id), loan)
        if not client and not national_id and not loan:
            identity = ('row', source.get('name') or id(source))
        # The control workbook retains import and collection row identifiers,
        # even when several applications belong to the same client and loan.
        key = (period_name, 'source', id(source)) if individual and source_rows is not None else (period_name, *identity)
        if key not in groups:
            no_collection = bool(period.get('no_collection') or period.get('reconciliation_mode') == 'Historica')
            groups[key] = dict(name=period_name, collection_cycle=period.get('collection_cycle'),
                employer=period.get('employer'), payroll_month=period.get('payroll_month'),
                closure_state=period.get('closure_state'), client_number=client, national_id=national_id,
                client_name=source.get('client_name') or 'Sin identificar', loan_number=loan,
                loan_number_display=str(source.get('loan_number') or ''),
                usd_currency='USD', _no_collection=no_collection, _has_collection=False, _notes=set(),
                **dict.fromkeys(AMOUNTS, ZERO))
            if detail_labels:
                groups[key]['_difference_reasons'] = set()
                groups[key]['_comments'] = {field: [] for field in COMMENTS}
            if no_collection:
                groups[key]['collection_usd'] = None
        if individual and source_rows is not None:
            source_rows[id(source)] = groups[key]
        return groups[key]

    for source in collections:
        if source['parent'] not in period_map:
            continue
        row = group(source['parent'], source, individual=True)
        if cash_claims is not None and source.get('row_key'):
            key = (source['parent'], 'Cobranza', source['row_key'])
            cash_claims[key] = row if cash_claims.get(key, row) is row else None
        row['_has_collection'] = True
        if detail_labels:
            for field in COMMENTS:
                comment = (collection_comment(source.get(field)) if field in COLLECTION_COMMENT_FIELDS
                           else str(source.get(field) or '').strip())
                if comment and comment not in row['_comments'][field]:
                    row['_comments'][field].append(comment)
        _add(row, 'collection_usd', collection_quality(source)['quality_expected_usd'])
        applied = money(source.get('applied_usd')) - direct[source.get('name')]
        if source['parent'] in uncertain_projections:
            row['_notes'].add('Vínculos de aplicación no determinables en el período. Revise el detalle de cobranza.')
            applied = None
        elif applied < 0:
            row['_notes'].add('Vínculos directos mayores que la aplicación de cobranza; revise la conciliación.')
            applied = None
        _add(row, 'application_usd', applied)
        _cash(row, source.get('remittance_detail'), applied, source.get('remitted_usd'),
              collection_adjustment=source.get('rounding_adjustment_usd') or 0)

    for source in applications:
        if source.get('historical_period') not in period_map:
            continue
        row = group(source['historical_period'], source, individual=True)
        if cash_claims is not None and source.get('name'):
            cash_claims[source['historical_period'], 'Aplicacion historica', source['name']] = row
        if detail_labels and source.get('difference_reason'):
            row['_difference_reasons'].add(source['difference_reason'])
        applied = converted_amount(source, 'USD')
        _add(row, 'application_usd', applied)
        if applied is None:
            row['_notes'].add('Falta conversión de la aplicación a US$.')
        _cash(row, source.get('historical_detail'), applied, source.get('historical_remitted_usd'))

    from credinomina_reconciliation.company_conversion import from_rows
    conversions, participants, invalid_periods = {}, defaultdict(set), set()
    for source in applications:
        if 'conversion_empresa' not in str(source.get('historical_detail') or ''):
            continue
        period_name = source.get('historical_period')
        try:
            for proof in from_rows([source]):
                if proof['period'] != period_name or not proof.get('employer'):
                    raise ValueError('Diferencia de empresa sin atribución verificable.')
                existing = conversions.get(proof['deposit'])
                if existing and existing != proof:
                    invalid_periods.update((existing['period'], period_name))
                conversions[proof['deposit']] = proof
                participants[proof['deposit']].add(source.get('name'))
                if any(not isinstance(name, str) for name in proof['application_ids']):
                    invalid_periods.add(period_name)
        except (ArithmeticError, ValueError, TypeError):
            invalid_periods.add(period_name)
    for deposit, proof in conversions.items():
        if proof['period'] not in invalid_periods and participants[deposit] != set(proof['application_ids']):
            invalid_periods.add(proof['period'])
    for (period_name, *_identity), row in groups.items():
        if period_name in invalid_periods:
            row['deposit_usd'] = row['open_usd'] = None
            row['_notes'].add('La documentación de la diferencia de empresa no permite comprobar el efectivo; revise el depósito.')
    for proof in conversions.values():
        if proof['period'] in invalid_periods or proof['period'] not in period_map:
            continue
        row = group(proof['period'], dict(name='FX:' + proof['deposit'],
            client_name=proof['employer'] + ' · Diferencia documentada de empresa'))
        row['_company_conversion'] = True
        row['_no_collection'] = True
        row['collection_usd'] = None
        _add(row, 'deposit_usd', proof['amount_usd'])
        _add(row, 'conversion_usd', -money(proof['amount_usd']))
        if detail_labels:
            row['_difference_reasons'].add(proof.get('difference_reason') or 'Diferencia Inmaterial')
        row['_notes'].add('Diferencia documentada de la empresa en ' + proof['deposit'] + '; pendiente de respaldo del core. No se distribuye entre clientes.')

    for evidence in deposit_details:
        if evidence['period'] not in period_map:
            continue
        row = group(evidence['period'], evidence['source'])
        source = evidence['source']
        if detail_labels:
            for field in COLLECTION_COMMENT_FIELDS:
                comment = collection_comment(source.get(field))
                if comment and comment not in row['_comments'][field]:
                    row['_comments'][field].append(comment)
            note = collection_comment(source.get('difference_notes'))
            if note and note not in row['_comments']['deposit_difference_notes']:
                row['_comments']['deposit_difference_notes'].append(note)
            if source.get('difference_reason'):
                row['_difference_reasons'].add(source['difference_reason'])
        if evidence.get('unavailable'):
            row['_detail_unavailable'] = True
        _add(row, 'detail_received_usd', evidence['detail_received_usd'])
        _add(row, 'detail_unassigned_usd', evidence['detail_unassigned_usd'])
        if evidence.get('observation'):
            row['_notes'].add(evidence['observation'])

    details = [_finish(row) for row in groups.values()]
    by_period = defaultdict(list)
    for row in details:
        if detail_labels:
            row['difference_reason'] = ' · '.join(sorted(row.pop('_difference_reasons')))
            row.update({field: '\n'.join(comments) for field, comments in row.pop('_comments').items()})
        by_period[row['name']].append(row)
    summary = []
    for period in periods:
        children = by_period[period['name']]
        no_collection = bool(period.get('no_collection') or period.get('reconciliation_mode') == 'Historica')
        row = dict(period, _no_collection=no_collection, _has_collection=any(c['_has_collection'] for c in children), _notes=set(),
                   **dict.fromkeys(AMOUNTS, ZERO))
        if no_collection:
            row['collection_usd'] = None
        for child in children:
            for field in AMOUNTS:
                if field == 'collection_usd' and child['_no_collection']:
                    continue
                _add(row, field, child[field])
            row['_notes'].update(child['_notes'])
        row['credit_count'] = sum(not child.get('_company_conversion') and not child.get('_detail_unavailable') for child in children)
        row['difference_count'] = sum(child['has_difference'] for child in children
                                      if not child.get('_company_conversion') and not child.get('_detail_unavailable'))
        if money(row['application_usd']) != money(period.get('applied_usd')):
            row['_notes'].add('El detalle no coincide con el aplicado del período; revise vínculos y actualice la conciliación.')
            if not any(not child.get('_detail_unavailable') for child in children):
                for field in ('application_usd', 'deposit_usd', 'credit_used_usd', 'cash_adjustment_usd', 'open_usd'):
                    row[field] = None
        _finish(row)
        row['has_difference'] = row['has_difference'] or bool(row['difference_count'])
        if any(child['collection_control'] in {'Sin base', 'Con diferencias'} for child in children):
            row['collection_control'] = 'Con diferencias' if row['collection_usd'] is not None else 'Sin base'
        if any(child['cash_control'] == 'Con excedente' for child in children) and row['cash_control'] == 'Cubierta':
            row['cash_control'] = 'Con excedente'
        summary.append(row)
    if detail_labels:
        order = {row['name']: i for i, row in enumerate(periods)}
        details.sort(key=lambda row: (order[row['name']], row['client_name'].casefold(), str(row['client_number']), row['loan_number']))
    for row in [*details, *summary]:
        row.pop('_notes')
        row.pop('_no_collection')
        row.pop('_has_collection')
    return summary, details
