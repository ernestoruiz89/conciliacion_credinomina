frappe.query_reports["Seguimiento Mensual de Aplicaciones"] = {
    filters: [
        {
            fieldname: "application_month", label: __("Mes de aplicación"), fieldtype: "Date", reqd: 1,
            default: frappe.datetime.add_months(frappe.datetime.month_start(), -1),
            description: __("Seleccione cualquier fecha del mes que quiere analizar."),
        },
        {fieldname: "cutoff_date", label: __("Fecha de corte"), fieldtype: "Date", default: frappe.datetime.get_today(), reqd: 1},
        {fieldname: "employer", label: __("Empresa"), fieldtype: "Link", options: "CN Employer"},
        {
            fieldname: "view_mode", label: __("Vista"), fieldtype: "Select",
            options: "Resumen por empresa\nDetalle por persona", default: "Resumen por empresa",
        },
        {fieldname: "only_pending", label: __("Solo pendientes"), fieldtype: "Check", default: 0,
            description: __("Muestra las filas con saldo al corte mayor que cero.")},
    ],
    onload(report) {
        report.page.wrapper.addClass("cn-monthly-applications");
        frappe.dom.set_style(`
            .cn-monthly-applications .dt-row-header .dt-cell__content {
                white-space: normal;
                line-height: 1.2;
                padding: 4px 8px;
            }`, "cn-monthly-applications");
        report.page.wrapper.off("click.cn_monthly_person", ".cn-monthly-person");
        report.page.wrapper.on("click.cn_monthly_person", ".cn-monthly-person", function () {
            report.set_filter_value({employer: this.dataset.employer, view_mode: "Detalle por persona"});
        });
    },
    get_datatable_options(options) {
        return {...options, cellHeight: 42};
    },
    formatter(value, row, column, data, default_formatter) {
        if (data && column.fieldtype === "Currency" && data[column.fieldname] == null) {
            return `<span class="text-muted" title="${__("Importe pendiente de determinar")}">N/D</span>`;
        }
        if (data?._is_total && column.fieldname === "employer") {
            return `<strong>${__("Total general")}</strong>`;
        }
        const formatted = default_formatter(value, row, column, data);
        if (data?._is_total) return `<strong>${formatted}</strong>`;
        if (column.fieldname === "employer" && data?.employer &&
                frappe.query_report.get_filter_value("view_mode") === "Resumen por empresa") {
            const employer = frappe.utils.escape_html(data.employer);
            return `<button type="button" class="btn btn-link cn-monthly-person" data-employer="${employer}"
                title="${__("Ver detalle por persona")}">${employer}</button>`;
        }
        return formatted;
    },
};
