from contextlib import contextmanager
from copy import deepcopy
from datetime import date
from unittest.mock import patch

from credinomina_reconciliation import historical_cutoff
from credinomina_reconciliation.conciliacion_credinomina.report.seguimiento_mensual_de_aplicaciones import (
    seguimiento_mensual_de_aplicaciones as report,
)


def application(name, amount, company='EMPRESA', person='1'):
    return dict(name=name, parent=company, event_type='Aplicacion', effective=1, currency='USD',
        amount=amount, event_date='2026-08-15', historical_period=company, match_status='Conciliado',
        client_number=person, client_name=f'Persona {person}')


def deposit(name, when, source, amount):
    return dict(name=name, employer='PAGADORA', docstatus=1, amount_usd=amount, deposit_date=when,
        allocation_detail=[dict(tipo='Aplicacion historica', aplicacion_id=source, importe_usd=amount)])


def evidence(settle_other=False):
    companies = ('EMPRESA', 'OTRA')
    sources = [application('A', 100), application('B', 50, person='2'), application('C', 80, 'OTRA')]
    imports = {company: dict(name=company, employer=company) for company in companies}
    periods = {company: dict(name=company, employer=company, reconciliation_mode='Historica') for company in companies}
    deposits = [
        deposit('PRE', '2026-07-31', 'A', 20),
        deposit('AUG', '2026-08-15', 'A', 10),
        deposit('PAID', '2026-08-16', 'B', 50),
        deposit('SEP', '2026-09-02', 'A', 40),
        deposit('OCT', '2026-10-01', 'A', 15),
        deposit('FUTURE', '2026-12-01', 'A', 15),
    ]
    if settle_other:
        deposits.append(deposit('OTHER-PAID', '2026-09-15', 'C', 80))
    item = dict(name='ADJ', employer='EMPRESA', docstatus=1, category='Ajuste de aplicación',
        posting_date='2026-10-01', amount_usd=5, related_application='A', application_adjustment_usd=5)
    return (sources, imports, periods, {}, {}), deposits, [item], []


@contextmanager
def use_evidence(data):
    with (
        patch.object(historical_cutoff, '_load_evidence', return_value=data),
        patch.object(historical_cutoff, '_check_read_permission'),
        patch('credinomina_reconciliation.cutoff_evidence.require_cutoff_evidence'),
        patch('frappe.utils.nowdate', return_value='2026-11-30'),
        patch.object(report, 'nowdate', return_value='2026-11-30'),
    ):
        yield


def test_company_summary_and_person_detail_follow_the_same_application_cohort():
    filters = dict(application_month='2026-08-15', cutoff_date='2026-10-31')
    with use_evidence(evidence()):
        columns, companies, _ = report.execute(filters)
        detail_columns, people, _ = report.execute(dict(filters, employer='EMPRESA', view_mode=report.PERSON_VIEW))

    assert 'client_name' not in {column['fieldname'] for column in columns}
    assert 'client_name' in {column['fieldname'] for column in detail_columns}
    closed, other, total = companies
    assert closed['employer'] == 'EMPRESA' and other['expected_usd'] == other['balance_usd'] == 80
    assert [closed[field] for field, _ in report.METRICS] == [150, 20, 60, 70, 40, 15, 10, 0, -5]
    assert total['_is_total'] and total['applications'] == 3 and total['balance_usd'] == 90
    first, paid, detail_total = people
    assert (first['client_number'], first['balance_usd']) == ('1', 10)
    assert (paid['client_number'], paid['expected_usd'], paid['balance_usd']) == ('2', 0, 0)
    assert [detail_total[field] for field, _ in report.METRICS] == [closed[field] for field, _ in report.METRICS]


def test_only_pending_uses_cutoff_balance_in_both_views_and_totals():
    filters = dict(application_month='2026-08', cutoff_date='2026-10-31', only_pending='1')
    with use_evidence(evidence(settle_other=True)):
        _, companies, _ = report.execute(filters)
        _, people, _ = report.execute(dict(filters, view_mode=report.PERSON_VIEW))
        _, settled, _ = report.execute(dict(filters, employer='OTRA'))

    company, total = companies
    assert company['employer'] == 'EMPRESA' and company['balance_usd'] == 10
    assert total['_is_total'] and total['expected_usd'] == 70 and total['linked_next_usd'] == 40
    person, person_total = people
    assert person['client_number'] == '1' and person['balance_usd'] == 10
    assert person_total['_is_total'] and person_total['applications'] == 1 and person_total['balance_usd'] == 10
    assert settled == []


def test_cutoff_inside_the_selected_month_leaves_later_coverages_at_zero():
    with use_evidence(evidence()):
        _, rows, message = report.execute(dict(application_month='2026-08', cutoff_date='2026-08-15', employer='EMPRESA'))
    row = rows[0]
    assert row['linked_in_month_usd'] == 10
    assert row['linked_next_usd'] == row['linked_later_usd'] == 0
    assert row['expected_usd'] == row['balance_usd'] == 120
    assert 'incompleto al corte' in message


def test_mixed_legacy_claim_does_not_assign_another_months_payment_to_selected_person():
    part = dict(application_date='2026-08-15', source_rows='A', client_number='1',
        client_name='Persona 1', employer='EMPRESA', applied_usd=50)
    row = dict(application_date='2026-08-15', _statement_parts=[part,
        dict(part, application_date='2026-09-15', source_rows='B')], amount_usd=30, paid_usd=70)
    snapshot = dict(applications=[row], position_context=dict(sources=[], collections={}))
    positions = report._position(snapshot, date(2026, 8, 1), date(2026, 9, 1), None, True, False)
    entry, = positions.values()
    assert entry['applied'] == 50 and entry['balance'] is None and entry['linked'] is None


def test_opening_coverage_uses_only_the_fifo_slice_for_this_application():
    def payment(day, amount_a, amount_b):
        return dict(fecha=day, importe_usd=amount_a + amount_b, aplicaciones_fifo=[
            dict(application_id='A', amount_usd=amount_a), dict(application_id='B', amount_usd=amount_b)])

    collection = {'C': dict(applied_usd=100, remittance_detail=[
        payment('2026-07-31', 10, 20), payment('2026-08-31', 15, 5)])}
    row = dict(collection_row_id='C', source_rows='A', paid_usd=25)
    assert report._linked_before(row, date(2026, 8, 1), {}, collection) == 10


def test_monthly_replay_preserves_shared_claims_and_does_not_mutate_evidence():
    first, following = date(2026, 8, 1), date(2026, 9, 1)
    cutoff = date(2026, 8, 31)
    august = dict(application('A', 50), historical_period='', collection_row_id='C')
    july = dict(august, name='J', event_date='2026-07-15', collection_row_id='',
                application_allocation_detail=[dict(collection_row_id='C', amount_usd=50)])
    unrelated = dict(application('OLD', 80), event_date='2026-06-15')
    claim = dict(name='C', parent='EMPRESA', row_key='key', applied_usd=100)
    context = ([august, july, unrelated], {'EMPRESA': dict(employer='EMPRESA')},
               {'EMPRESA': dict(name='EMPRESA', employer='EMPRESA', reconciliation_mode='Operativa')},
               {'C': claim}, {})
    payment = dict(tipo='Cobranza', periodo='EMPRESA', fila_id='key', importe_usd=50)
    bank = dict(name='D', employer='PAGADORA', deposit_date=first, docstatus=1, amount_usd=50,
                allocation_detail=[payment])
    data = (context, [bank], [], [])
    for fifo in ([], [dict(application_id='J', amount_usd=30), dict(application_id='A', amount_usd=20)]):
        payment['aplicaciones_fifo'] = fifo
        before = deepcopy(data)
        with use_evidence(data):
            _, snapshot = next(report.application_checkpoints([cutoff], application_month=first))
        full = historical_cutoff.reconstruct(*data, cutoff, include_position=True, include_statement=False)
        assert {row['name'] for row in snapshot['position_context']['sources']} == {'A', 'J'}
        args = (first, following, None, True, True)
        assert report._position(snapshot, *args) == report._position(full, *args)
        assert snapshot['warnings'] == full['warnings']
        assert data == before
