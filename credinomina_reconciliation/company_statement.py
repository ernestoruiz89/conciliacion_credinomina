"""Current company position, one ledger per component; read-only informational net."""
import frappe
from frappe.utils import getdate, nowdate

from credinomina_reconciliation.application_context import load_application_context
from credinomina_reconciliation.application_aging import application_balances, balance_status
from credinomina_reconciliation.complementary_balances import FIELDS as COMPLEMENTARY_FIELDS, cached_balance_reads, financial_balance, reconciliation_state
from credinomina_reconciliation.core_item_position import load_core_items
from credinomina_reconciliation.deposit_adjustment_receivables import load_receivables
from credinomina_reconciliation.complementary_subcategories import EMPLOYEE_RECEIVABLE
from credinomina_reconciliation.report_records import records
from credinomina_reconciliation.rounding import money, money_float, sum_money


TRANSFERRED_CREDIT = 'transferred_credit_pending_usd'
METRICS = (
    ('application_pending_usd', 'Aplicado sin depósito US$'),
    ('core_pending_usd', 'Partidas del core pendientes US$'),
    ('company_credit_usd', 'Saldo a favor empresa US$'),
    ('client_credit_usd', 'Saldo a favor clientes US$'),
    ('deposit_pending_usd', 'Depósito sin conciliar US$'),
    ('company_receivable_usd', 'Saldo por cobrar a la empresa US$'),
    ('employee_receivable_usd', 'Saldo por cobrar al empleado US$'),
    (TRANSFERRED_CREDIT, 'Pasivo pendiente de gestión US$'),
)
FIELDS = tuple(field for field, label in METRICS)
NET_FIELDS = tuple(field for field in FIELDS if field != TRANSFERRED_CREDIT)
CREDIT_CATEGORIES = {'Saldo a favor de la empresa', 'Saldo a favor del cliente'}
PENDING_REGISTRATION = {'Pendiente de registro', 'Asiento informado'}


def is_transferred_credit(item):
    # These dates are recorded by the validated links to an imported core debit.
    return bool(item.get('accounting_source_key') and item.get('credit_origin_date') and item.get('reclassification_date')
                and not item.get('_reclassification_pending'))


def _origin_type(source, doctype):
    if doctype == 'CN Complementary Item':
        return 'Core' if source.get('accounting_source_key') else 'Complementaria manual'
    if doctype == 'CN Remittance Allocation':
        return 'Core' if source.get('accounting_source_key') else 'Depósito manual'
    return 'Core' if doctype == 'CN Accounting Import' else 'Período'


def _row(source, kind, doctype, document, event_date, field, amount, **extra):
    origin_type = _origin_type(source, doctype)
    result = dict(employer=source.get('employer'), usd_currency='USD',
        event_date=event_date, position_type=kind, source_doctype=doctype,
        source_document=document, client_name=source.get('client_name') or source.get('source_client_name'),
        client_number=source.get('client_number'), loan_number=source.get('loan_number'),
        period=source.get('period'), source_rows=source.get('source_rows'),
        reason_type=source.get('reason_type') or '',
        difference_reason=source.get('difference_reason') or '',
        origin_type=origin_type,
        accounting_pending=(doctype == 'CN Complementary Item' and origin_type == 'Complementaria manual'
                            and source.get('accounting_status') in PENDING_REGISTRATION),
        accounting_status=source.get('accounting_status') or '',
        management_status=source.get('credit_management_status') or '',
        subcategory=source.get('subcategory') or '',
        treatment_status=source.get('treatment_status') or '',
        observation=source.get('observation') or '', **{key: 0.0 for key in FIELDS})
    if field:
        result[field] = None if amount is None else money_float(amount)
    result['_component'] = field
    result['balance_usd'] = result[field] if field in NET_FIELDS else 0.0
    result.update(extra)
    return result


def build_detail(applications, core_items, credits, deposits, filters=None, *, adjustment_receivables=(), accounting_items=()):
    """Compute each remaining amount once; filters act after all-time settlement."""
    filters = filters or {}
    result = []
    for source in applications:
        amount = source.get('amount_usd')
        if amount is not None and not money(amount) and balance_status(source) != 'Revisar distribución':
            continue
        doctype = 'CN Accounting Import' if source.get('source_import') else 'CN Reconciliation Period'
        result.append(_row(source, 'Aplicación', doctype,
            source.get('source_import') or source.get('period'),
            source.get('application_date') or source.get('payroll_month'),
            'application_pending_usd', amount,
            status=balance_status(source), observed_usd=source.get('observed_usd')))
    for item in core_items:
        if item.get('docstatus') == 2:
            continue
        # A documented credit is already represented by its outstanding management
        # balance below. Verified core evidence and used application offsets have
        # zero remaining financial balance, not a second deduction from receivables.
        if (item.get('category') in CREDIT_CATEGORIES and item.get('docstatus') == 1
                and item.get('result') == 'Saldo a favor documentado'):
            continue
        amount = item.get('_signed_pending_usd')
        if amount is not None and not money(amount) and item['_balance']['financial_status'] != 'Revisar distribución':
            continue
        balance = item['_balance']
        invalid_distribution = money(balance.get('pending_usd')) < 0 or money(balance.get('used_usd')) < 0
        observed = money_float(abs(money(balance.get('pending_usd'))) if money(balance.get('pending_usd')) < 0
                               else abs(money(balance.get('used_usd')))) if invalid_distribution else None
        result.append(_row(item, 'Partida del core', 'CN Complementary Item', item['name'],
            item.get('source_date') or item.get('posting_date'), 'core_pending_usd', amount,
            status=reconciliation_state(balance), category=item.get('category'),
            treatment_status=balance['financial_status'], observed_usd=observed,
            reference=item.get('source_voucher') or item.get('voucher'),
            source_rows=str(item.get('source_row') or ''),
            observation='; '.join(filter(None, [balance.get('amount_issue'),
                f'Importe observado US$ {observed:.2f}; saldo no determinable hasta revisar la distribución' if invalid_distribution else '',
                item.get('source_description') or item.get('description')]))))
    for item in credits:
        if (item.get('docstatus') != 1 or item.get('result') != 'Saldo a favor documentado'
                or item.get('category') not in CREDIT_CATEGORIES):
            continue
        amount = (item.get('credit_pending_usd') if item.get('credit_management_status')
                  else item.get('amount_usd'))
        if item.get('credit_usage_issue'):
            amount = None
        balance = financial_balance(item)
        reviewing = balance['financial_status'] == 'Revisar distribución'
        if amount is not None and not money(amount) and not reviewing:
            continue
        company = item['category'] == 'Saldo a favor de la empresa'
        transferred = is_transferred_credit(item)
        field = TRANSFERRED_CREDIT if transferred else ('company_credit_usd' if company else 'client_credit_usd')
        event_date = item['reclassification_date'] if transferred else item.get('credit_origin_date') or item.get('posting_date')
        result.append(_row(item, item['category'], 'CN Complementary Item', item['name'],
            event_date, field, None if amount is None else money(amount) if transferred else -money(amount),
            status=('Pendiente de reclasificación' if item.get('_reclassification_pending')
                else reconciliation_state(balance)), treatment_status=balance['financial_status'],
            management_status=item.get('credit_management_status') or 'Pendiente',
            category=item['category'], reference=item.get('source_voucher') or item.get('reference'),
            related_deposits=item.get('registered_deposit'),
            client_name='' if company else item.get('client_name'),
            client_number='' if company else item.get('client_number'),
            loan_number='' if company else item.get('loan_number'),
            observed_usd=abs(balance['original_usd']) if reviewing else None,
            observation='; '.join(filter(None, [balance.get('amount_issue'),
                f"Importe observado US$ {abs(balance['original_usd']):.2f}; no se suma al saldo" if reviewing else '',
                item.get('description')]))))
    for deposit in deposits:
        if deposit.get('cash_identity_status') == 'Origen vinculado':
            continue  # Its ledger origins remain on the canonical bank receipt.
        confirmed = deposit.get('docstatus') == 1
        if deposit.get('docstatus') == 2 or not (confirmed or deposit.get('accounting_source_key') or deposit.get('linked_core_deposit')):
            continue
        # Imported core deposits are real ledger movements even before confirmation.
        # Manual drafts are not treated as received funds. Unconfirmed targets do not
        # consume cash. Subtract ALL documented surplus, even if already refunded:
        # otherwise a settled credit reappears as unassigned cash.
        amount = deposit.get('amount_usd')
        status = _deposit_status(deposit) if confirmed else 'Importado del core; sin confirmar'
        if confirmed and str(deposit.get('detail_status') or '').startswith('Revisar') and not status.startswith(('Revisar', 'Por revisar')):
            status = 'Revisar detalle'
        observed = None
        observation = deposit.get('notes') or ''
        if deposit.get('cash_identity_status') == 'Revisar identidad':
            observed = money_float(amount) if amount is not None else None
            amount, status = None, 'Revisar identidad del depósito'
            observation = deposit.get('cash_identity_reason') or 'Posible repetición de efectivo. Vincule el origen al depósito correcto o verifique que es independiente; no se suma dos veces.'
        if amount is not None:
            total = money(amount)
            assigned, credit = (money(deposit.get(field)) for field in ('allocated_usd', 'justified_surplus_usd'))
            amount = total - (assigned + credit if confirmed else money(0))
            invalid = total <= 0 or (confirmed and (assigned < 0 or credit < 0 or amount < 0))
            if invalid:
                # Bad distribution evidence is not a new receivable. Preserve
                # the case, but do not publish a plausible net company balance.
                observed = money_float(abs(amount) if amount < 0 else abs(total))
                amount, status = None, 'Revisar distribución'
                observation = '; '.join(filter(None, [observation,
                    f'Importe observado US$ {observed:.2f}; saldo no determinable hasta revisar la distribución']))
            if amount == 0 and status not in {'Por revisar', 'Revisar distribución', 'Revisar detalle', 'Revisar destinos', 'Detalle pendiente'}:
                continue
        result.append(_row(deposit, 'Depósito', 'CN Remittance Allocation', deposit['name'],
            deposit.get('deposit_date'), 'deposit_pending_usd', None if amount is None else -amount,
            status=status, observed_usd=observed,
            _deposit_detail_classification=deposit.get('_deposit_detail_classification'),
            reference=deposit.get('deposit_reference'), observation=observation))
    for item in adjustment_receivables:
        result.append(_row(item, 'CxC por ajuste de depósito', 'CN Complementary Item', item['name'],
            item.get('posting_date'), 'employee_receivable_usd' if item.get('subcategory_effect') == EMPLOYEE_RECEIVABLE else 'company_receivable_usd', item['receivable_usd'],
            status=item['receivable_status'], management_status=item['receivable_status'],
            treatment_status=item.get('treatment_status') or item.get('subcategory_effect') or 'CxC a la empresa', category=item.get('category'),
            reference=item.get('reference'), related_deposits=item.get('related_deposits'),
            observed_usd=item.get('observed_usd'),
            observation='; '.join(filter(None, [item.get('observation'), item.get('description')])),
            accounting_status=item.get('accounting_status')))
    # A complementary item without a financial row here can still need an
    # accounting entry. Keep it searchable without inventing a ledger balance.
    represented = {row['source_document'] for row in result
                   if row['source_doctype'] == 'CN Complementary Item'}
    for item in accounting_items:
        if (item.get('docstatus') != 1 or item.get('accounting_source_key')
                or item.get('accounting_status') not in PENDING_REGISTRATION
                or item['name'] in represented):
            continue
        result.append(_row(item, 'Control contable', 'CN Complementary Item', item['name'],
            item.get('posting_date'), None, 0, status='Solo control contable',
            category=item.get('category'), reference=item.get('reference') or item.get('voucher'),
            observation='; '.join(filter(None, [
                'Fila de control: contribución cero al saldo de este reporte; revise la partida para conocer su saldo financiero',
                item.get('description')]))))
        represented.add(item['name'])
    return filter_detail(result, filters)


def filter_detail(rows, filters=None):
    """Apply the same presentation scope to a freshly built or reused projection."""
    filters = filters or {}

    def matches(row):
        if filters.get('employer') and row.get('employer') != filters['employer']:
            return False
        for field in ('position_type', 'status', 'category', 'subcategory', 'reason_type',
                      'accounting_status', 'management_status', 'treatment_status', 'origin_type'):
            if filters.get(field) and row.get(field) != filters[field]:
                return False
        if str(filters.get('accounting_queue') or '0') in {'1', 'True'} and not row['accounting_pending']:
            return False
        component = filters.get('component')
        if component in FIELDS and row.get('_component') != component:
            return False
        query = str(filters.get('search') or '').strip().casefold()
        if query and query not in ' '.join(str(row.get(field) or '') for field in (
            'client_name', 'client_number', 'loan_number', 'source_document', 'reference', 'observation')).casefold():
            return False
        when = row.get('event_date')
        for field, check in [('from_date', lambda day, edge: day >= edge),
                             ('to_date', lambda day, edge: day <= edge)]:
            if filters.get(field) and (not when or not check(getdate(when), getdate(filters[field]))):
                return False
        return True
    return sorted((row for row in rows if matches(row)), key=lambda row: (
        row.get('employer') or '', str(row.get('event_date') or ''), row['position_type'],
        row.get('source_document') or '', row.get('source_rows') or ''))


def _deposit_status(deposit):
    from credinomina_reconciliation.deposit_presentation import reconciliation_status
    return reconciliation_status(deposit)


def summarize(detail):
    groups = {}
    for row in detail:
        employer = row.get('employer') or ''
        if employer not in groups:
            groups[employer] = dict(employer=employer or None, usd_currency='USD',
                pending_count=0, accounting_pending_count=0, **{field: money(0) for field in FIELDS})
        group = groups[employer]
        if row.get('_component', True):
            group['pending_count'] += 1
        if row.get('accounting_pending'):
            group.setdefault('_accounting_documents', set()).add(row['source_document'])
        for field in FIELDS:
            if group[field] is None or row[field] is None:
                group[field] = None
            elif row[field]:
                group[field] += money(row[field])
    result = []
    for employer in sorted(groups):
        row = groups[employer]
        row['accounting_pending_count'] = len(row.pop('_accounting_documents', set()))
        row['balance_usd'] = (None if any(row[field] is None for field in NET_FIELDS)
                              else sum_money(row[field] for field in NET_FIELDS))
        for field in (*FIELDS, 'balance_usd'):
            if row[field] is not None:
                row[field] = money_float(row[field])
        result.append(row)
    return result


@cached_balance_reads
def load_detail(filters):
    required = ('CN Accounting Import', 'CN Reconciliation Period', 'CN Remittance Allocation',
                'CN Complementary Item')
    if any(not frappe.has_permission(doctype, 'read') for doctype in required):
        frappe.throw('Necesita permiso de lectura de aplicaciones, períodos, depósitos y partidas complementarias.',
                     frappe.PermissionError)
    if filters.get('from_date') and filters.get('to_date') and getdate(filters['from_date']) > getdate(filters['to_date']):
        frappe.throw('La fecha Desde no puede ser posterior a Hasta.')
    component = filters.get('component')
    # Components are independent ledgers. A drill-down must not reload every
    # application when the user is inspecting only deposits or complementary items.
    wanted = lambda field: component not in FIELDS or component == field
    applications = (application_balances(*load_application_context(employer=filters.get('employer')), nowdate(), include_reviews=True)
                    if wanted('application_pending_usd') else [])
    scope = {'employer': filters['employer']} if filters.get('employer') else {}
    core = load_core_items(employer=filters.get('employer')) if wanted('core_pending_usd') else []
    include_credits = any(wanted(field) for field in ('company_credit_usd', 'client_credit_usd', TRANSFERRED_CREDIT))
    credits = list(records('CN Complementary Item', filters={**scope, 'docstatus': 1,
        'category': ['in', sorted(CREDIT_CATEGORIES)], 'result': 'Saldo a favor documentado'},
        fields=list(dict.fromkeys([*COMPLEMENTARY_FIELDS, 'name', 'employer', 'docstatus', 'result', 'category', 'posting_date', 'amount_usd',
                'credit_pending_usd', 'credit_management_status', 'credit_usage_issue', 'client_name', 'client_number',
                'loan_number', 'period', 'reference', 'registered_deposit', 'source_voucher',
                'description', 'reason_type', 'subcategory', 'accounting_status'])))) if include_credits else []
    if include_credits:
        from credinomina_reconciliation.reclassification_distribution import FIELD as RECLASS_FIELD, deposit_credits
        readable_deposits = {row.name for row in records('CN Remittance Allocation', filters={'docstatus': 1}, fields=['name'])}
        for credit in credits:
            if credit.get('registered_deposit') not in readable_deposits:
                credit['registered_deposit'] = None
        parents = list(records('CN Complementary Item', filters={'docstatus': 1,
            RECLASS_FIELD: ['not in', ['', '[]']]}, fields=['name', RECLASS_FIELD, 'accounting_source_key', 'difference_reason', 'source_voucher'],
            journal_deposits=readable_deposits))
        # A readable deposit may have a portion originating in a restricted
        # item. Refuse an incomplete total without revealing that item.
        from credinomina_reconciliation.report_records import require_complete_evidence
        from credinomina_reconciliation.reclassification_distribution import CREDIT_KINDS, allocations
        if readable_deposits:
            require_complete_evidence('CN Complementary Item', {row.name for row in parents},
                filters={'docstatus': 1, RECLASS_FIELD: ['not in', ['', '[]']]}, fields=[RECLASS_FIELD],
                relevant=lambda item: any(entry['kind'] in CREDIT_KINDS and entry['parent_document'] in readable_deposits
                                          for entry in allocations(item)))
        credits.extend(row for row in deposit_credits(parents, readable_deposits)
                       if not filters.get('employer') or row.employer == filters['employer'])
    deposits = list(records('CN Remittance Allocation', filters={**scope, 'docstatus': ['!=', 2]},
        fields=['name', 'employer', 'docstatus', 'accounting_source_key', 'deposit_date', 'deposit_reference',
                'amount_usd', 'allocated_usd', 'justified_surplus_usd', 'unclassified_usd', 'detail_status', 'result', 'notes',
                'cash_identity_status', 'cash_identity_reason', 'consolidated_deposit', 'linked_core_deposit', 'difference_reason',
                *(['allocation_detail'] if filters.get('_include_deposit_details') else [])])) if wanted('deposit_pending_usd') else []
    accounting_items = list(records('CN Complementary Item', filters={**scope, 'docstatus': 1,
        'accounting_source_key': ['is', 'not set'], 'accounting_status': ['in', sorted(PENDING_REGISTRATION)]},
        fields=['name', 'employer', 'docstatus', 'accounting_source_key', 'accounting_status',
                'posting_date', 'category', 'client_name', 'client_number', 'loan_number',
                'period', 'reference', 'voucher', 'description', 'reason_type', 'subcategory', 'difference_reason'])) if component not in FIELDS else []
    detail = build_detail(applications, core, credits, deposits, filters,
                        adjustment_receivables=load_receivables(employer=filters.get('employer')) if wanted('company_receivable_usd') or wanted('employee_receivable_usd') else [],
                        accounting_items=accounting_items)
    if filters.get('_include_deposit_details'):
        from credinomina_reconciliation.deposit_detail_classification import attach_details, prepare_details
        # Read the client breakdown only for deposits that contribute a row.
        # Keep zero-balance deposits flagged for review and all their evidence.
        rows_by_deposit = {row['source_document']: row for row in detail if row['_component'] == 'deposit_pending_usd'}
        shown = [deposit for deposit in deposits if deposit['name'] in rows_by_deposit]
        attach_details(shown)
        for deposit in shown:
            rows_by_deposit[deposit['name']]['_deposit_detail_classification'] = prepare_details(deposit)
    return detail
