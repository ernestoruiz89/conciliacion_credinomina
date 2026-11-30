"""Register the report and add its link to existing site navigation."""


def execute():
    import frappe
    from credinomina_reconciliation.patches.v1_0.order_workspace_by_workflow import WORKSPACE, execute as refresh_workspace

    frappe.reload_doc('conciliacion_credinomina', 'report', 'seguimiento_mensual_de_aplicaciones')
    refresh_workspace()
    report = 'Seguimiento Mensual de Aplicaciones'
    for doctype in ('Workspace Sidebar', 'Sidebar'):
        if not frappe.db.exists('DocType', doctype) or not frappe.db.exists(doctype, WORKSPACE):
            continue
        sidebar = frappe.get_doc(doctype, WORKSPACE)
        rows = sidebar.get('items')
        if any(row.link_type == 'Report' and row.link_to == report for row in rows):
            continue
        index = next((index + 1 for index, row in enumerate(rows)
                      if row.link_type == 'Report' and row.link_to == 'Estado de Cuenta por Empresa'), len(rows))
        item = sidebar.append('items', dict(type='Link', label='Seguimiento mensual de aplicaciones', link_type='Report',
            link_to=report, icon='calendar', child=1, collapsible=1, keep_closed=0, indent=0, show_arrow=0))
        rows.remove(item)
        rows.insert(index, item)
        for order, row in enumerate(rows, 1):
            row.idx = order
        sidebar.save(ignore_permissions=True)
        frappe.clear_cache()
