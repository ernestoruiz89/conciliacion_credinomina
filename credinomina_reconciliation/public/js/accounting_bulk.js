frappe.credinomina = frappe.credinomina || {};

frappe.credinomina.openAccountingBulk = function (onComplete) {
    const api = "credinomina_reconciliation.bulk_accounting_import.";
    const absenceApi = "credinomina_reconciliation.accounting_cumulative_review.";
    const esc = value => frappe.utils.escape_html(String(value ?? ""));
    const storageKey = `cn-accounting-bulk:${frappe.session.user}`;
    const choicesKey = storageKey + ":employers";
    let choices = {}, choiceFile = "", choiceHash = "", choicesDirty = false, previewRows = new Map();
    try {
        const saved = JSON.parse(localStorage.getItem(choicesKey) || "null");
        if (saved) ({choices, choiceFile, choiceHash, choicesDirty} = saved);
    } catch (_) { localStorage.removeItem(choicesKey); }
    let token = localStorage.getItem(storageKey);
    let timer, closed = false, running = false, currentPhase = "preview";
    const dialog = new frappe.ui.Dialog({
        title: __("Carga masiva de movimientos contables"), size: "extra-large",
        fields: [
            {fieldtype: "HTML", options: `<p>${__("Cargue un archivo de varios meses. Se creará una importación por empresa y fecha exacta de aplicación. La contabilidad de depósitos se vinculará a los registros existentes cuando la coincidencia sea única y completa, conservando su conciliación.")}</p>`},
            {fieldtype: "Attach", fieldname: "source_file", label: __("Archivo de movimientos contables"), reqd: 1,
                description: __("Puede adjuntar directamente el Excel del reporte Movimiento Contable.")},
            {fieldtype: "Check", fieldname: "cumulative_import", label: __("Archivo acumulado (conservar movimientos ya registrados)"), default: 1,
                description: __("Se comparará con los movimientos registrados del mismo mes, cuenta y moneda hasta la última fecha de cada corte. Desmárquela si el archivo solo contiene movimientos nuevos.")},
            {fieldtype: "Attach", fieldname: "previous_source_file", label: __("Archivo acumulado anterior (opcional)"),
                depends_on: "eval:doc.cumulative_import",
                description: __("Sirve como respaldo adicional, por ejemplo si el nuevo corte está vacío. Adjunte un reporte completo del mismo alcance y moneda.")},
            {fieldtype: "Select", fieldname: "currency", label: __("Moneda del archivo"), options: "\nUSD\nNIO", reqd: 1},
            {fieldtype: "Float", fieldname: "manual_fx_rate", label: __("Tipo de cambio C$ por US$"), precision: 8,
                depends_on: "eval:doc.currency == 'NIO'", mandatory_depends_on: "eval:doc.currency == 'NIO'",
                description: __("Una sola tasa para toda la carga. Si cambia entre fechas, divida el archivo en cargas con la misma tasa.")},
            {fieldtype: "Column Break"},
            {fieldtype: "Link", fieldname: "employer", label: __("Empresa predeterminada (opcional)"), options: "CN Employer",
                description: __("Déjela vacía si el archivo contiene varias empresas. Solo completa movimientos sin empresa identificada; no reemplaza la empresa de la cartera.")},
            {fieldtype: "Link", fieldname: "portfolio_snapshot", label: __("Corte de cartera"), options: "CN Credit Portfolio Snapshot", reqd: 1,
                get_query: () => ({filters: {disabled: 0, status: ["in", ["Importado", "Importado con alertas"]]}}),
                description: __("Obligatorio. Seleccione el corte importado para identificar los créditos y clientes de esta carga.")},
            {fieldtype: "Check", fieldname: "historical_backfill", label: __("Forzar tratamiento histórico"),
                description: __("Las fechas anteriores a septiembre de 2026 ya se tratan como históricas. No se crean ni se cierran períodos en esta carga.")},
            {fieldtype: "Section Break"},
            {fieldtype: "Button", fieldname: "recover_batch", label: __("Recuperar última carga guardada"), click: async () => {
                if (running) return;
                try {
                    const response = await frappe.call({method: api + "latest_bulk_import"});
                    if (!response.message?.token) { frappe.msgprint(__("No tiene cargas guardadas.")); return; }
                    token = response.message.token;
                    localStorage.setItem(storageKey, token);
                    await poll();
                } catch (_) { showError(__("No se pudo recuperar la carga. Revise la conexión e intente nuevamente.")); }
            }},
            {fieldtype: "HTML", fieldname: "result"},
        ],
        primary_action_label: __("Analizar archivo"),
        primary_action: preview,
        onhide() { closed = true; clearTimeout(timer); },
    });
    const result = dialog.fields_dict.result.$wrapper;
    function saveChoices() {
        localStorage.setItem(choicesKey, JSON.stringify({choices, choiceFile, choiceHash, choicesDirty}));
    }
    async function saveDraftChoices() {
        if (!token || !choiceHash) return;
        try {
            await frappe.call({method: api + "save_bulk_employer_choices", args: {
                token, employer_assignments: JSON.stringify(choices), file_hash: choiceHash,
            }});
        } catch (_) {
            frappe.msgprint(__("Las selecciones se conservaron en este navegador, pero no se pudieron guardar en el servidor. Vuelva a analizar para guardarlas con la carga."));
        }
    }
    const attr = value => esc(value).replaceAll('"', "&quot;").replaceAll("'", "&#39;");
    function companyChoice(row) {
        previewRows.set(String(row.row), row);
        const label = choices[String(row.row)] || "NO IDENTIFICADA";
        return `<span tabindex="0" title="${attr(row.description || __("Sin descripción del asiento"))}" style="cursor:help;border-bottom:1px dotted currentColor">${esc(label)}</span><br><button type="button" class="btn btn-xs btn-default cn-change-employer" data-source-row="${attr(row.row)}">${__("Cambiar empresa")}</button> <button type="button" class="btn btn-xs btn-default cn-add-employer-alias" data-source-row="${attr(row.row)}">${__("Agregar alias")}</button>`;
    }
    result.on("click", ".cn-add-employer-alias", function () {
        if (running || currentPhase === "create") return;
        const number = this.getAttribute("data-source-row");
        const row = previewRows.get(number);
        let saving = false;
        const picker = new frappe.ui.Dialog({
            title: __("Agregar alias a una empresa"),
            fields: [
                {fieldtype: "HTML", options: `<p>${__("Busque la empresa a la que pertenece el nombre del archivo. El alias se usará también en próximas cargas.")}</p>${row ? `<div style="white-space:pre-wrap;max-height:180px;overflow:auto">${esc(row.description || "")}</div>` : ""}`},
                {fieldtype: "Link", fieldname: "employer", label: __("Empresa"), options: "CN Employer", reqd: 1,
                    get_query: () => ({filters: {name: ["!=", "NO IDENTIFICADA"]}})},
                {fieldtype: "Data", fieldname: "alias_name", label: __("Alias / nombre en el archivo"), reqd: 1,
                    default: row?.employer_text || ""},
            ],
            primary_action_label: __("Guardar alias y volver a analizar"),
            async primary_action(values) {
                if (saving || running || !values.employer || !values.alias_name?.trim()) return;
                saving = true;
                running = true;
                picker.get_primary_btn().prop("disabled", true);
                dialog.get_primary_btn().prop("disabled", true);
                try {
                    await frappe.call({
                        method: "credinomina_reconciliation.conciliacion_credinomina.doctype.cn_employer.cn_employer.add_employer_alias",
                        args: {employer: values.employer, alias_name: values.alias_name},
                    });
                    choicesDirty = true;
                    saveChoices();
                    picker.hide();
                    frappe.show_alert({message: __("Alias guardado. Actualizando el análisis del archivo."), indicator: "green"});
                    running = false;
                    if (!closed) await preview();
                } catch (_) {
                    running = false;
                    setPreviewAction(lastSummary);
                } finally {
                    saving = false;
                    picker.get_primary_btn().prop("disabled", false);
                }
            },
        });
        picker.show();
    });
    result.on("click", ".cn-change-employer", function () {
        if (running) return;
        const number = this.getAttribute("data-source-row");
        const row = previewRows.get(number);
        if (!row) return;
        const picker = new frappe.ui.Dialog({
            title: __("Asignar empresa al movimiento"),
            fields: [
                {fieldtype: "HTML", options: `<p>${__("Fila")}: ${esc(number)}</p><div style="white-space:pre-wrap;max-height:220px;overflow:auto">${esc(row.description || __("Sin descripción del asiento"))}</div>`},
                {fieldtype: "Link", fieldname: "employer", label: __("Empresa"), options: "CN Employer",
                    default: choices[number] || "", get_query: () => ({filters: {name: ["!=", "NO IDENTIFICADA"]}}),
                    description: __("Deje vacío para mantener NO IDENTIFICADA. La selección se aplicará al volver a analizar este archivo.")},
            ],
            primary_action_label: __("Guardar selección"),
            async primary_action(values) {
                if (values.employer) choices[number] = values.employer;
                else delete choices[number];
                choicesDirty = true;
                saveChoices();
                picker.hide();
                renderSummary(lastSummary);
                setPreviewAction(lastSummary);
                await saveDraftChoices();
            },
        });
        picker.show();
    });
    let lastSummary;
    let reviewStart = 0, reviewSearch = '', reviewKind = '', reviewPage = null, reviewBusy = false;
    result.on('click', '.cn-review-page', async function() {
        if (reviewBusy) return;
        reviewStart = Number(this.getAttribute('data-start')) || 0;
        await loadReviewPage();
    });
    result.on('click', '.cn-review-search', async function() {
        if (reviewBusy) return;
        reviewSearch = result.find('.cn-review-query').val() || '';
        reviewKind = result.find('.cn-review-kind').val() || '';
        reviewStart = 0;
        await loadReviewPage();
    });
    result.on('keydown', '.cn-review-query', function(event) {
        if (event.key === 'Enter') { event.preventDefault(); result.find('.cn-review-search').trigger('click'); }
    });
    async function loadReviewPage() {
        const batch = token;
        if (!batch || running || reviewBusy || currentPhase !== 'preview') return;
        reviewBusy = true;
        result.find('.cn-review-page, .cn-review-search').prop('disabled', true);
        try {
            const response = await frappe.call({method: 'credinomina_reconciliation.accounting_preview.get_unidentified_page',
                args: {token: batch, start: reviewStart, search: reviewSearch, kind: reviewKind}});
            if (token !== batch || closed) return;
            reviewPage = response.message;
            renderSummary(lastSummary);
        } catch (_) {
            frappe.msgprint(__('No se pudo consultar la página. Sus selecciones se conservan; vuelva a intentar.'));
        } finally {
            reviewBusy = false;
            result.find('.cn-review-page, .cn-review-search').prop('disabled', false);
        }
    }
    function reviewControls(section) {
        const page = reviewPage || {rows: [], count: section.rows + section.complementary_count + section.deposit_count, start: 0, page_size: 50};
        let html = `<div class="d-flex flex-wrap align-items-center mb-2" style="gap:8px">
            <input class="form-control cn-review-query" style="max-width:300px" aria-label="${__('Buscar casos no identificados')}" placeholder="${__('Cliente, crédito, asiento o descripción')}" value="${attr(reviewSearch)}">
            <select class="form-control cn-review-kind" style="max-width:210px" aria-label="${__('Tipo de caso')}">
            ${['', 'Aplicación', 'Partida complementaria', 'Depósito'].map(kind => `<option value="${attr(kind)}" ${kind === reviewKind ? 'selected' : ''}>${esc(kind || __('Todos los tipos'))}</option>`).join('')}</select>
            <button type="button" class="btn btn-default cn-review-search">${__('Buscar')}</button></div>`;
        html += table([__('Fila'), __('Tipo'), __('Empresa asignada'), __('Fecha'), __('Cliente'), __('Crédito'), __('Asiento / referencia'), __('US$'), __('Motivo')], page.rows.map(row => [
            esc(row.row), esc(row.kind), companyChoice(row), esc(row.event_date ? frappe.datetime.str_to_user(row.event_date) : '—'),
            esc(row.client_name || '—'), esc(row.loan_number || '—'), esc(row.voucher || row.reference || '—'),
            row.total_usd == null ? '—' : esc(format_currency(row.total_usd, 'USD')), esc(row.reason || '')]));
        html += `<div class="d-flex align-items-center mt-2" style="gap:12px">
            <button type="button" class="btn btn-default cn-review-page" data-start="${Math.max(page.start - page.page_size, 0)}" ${!page.start ? 'disabled' : ''}>${__('Anterior')}</button>
            <span>${page.count ? page.start + 1 : 0}–${Math.min(page.start + page.rows.length, page.count)} / ${esc(page.count)}</span>
            <button type="button" class="btn btn-default cn-review-page" data-start="${page.start + page.page_size}" ${page.start + page.page_size >= page.count ? 'disabled' : ''}>${__('Siguiente')}</button></div>`;
        return html;
    }
    result.on("click", ".cn-clear-employers", async function () {
        if (running || currentPhase === "create") return;
        choices = {}; choicesDirty = true;
        saveChoices();
        if (lastSummary) {
            renderSummary(lastSummary);
            dialog.get_primary_btn().prop("disabled", true);
        } else {
            result.empty();
            dialog.set_primary_action(__("Analizar archivo"), preview);
            dialog.get_primary_btn().prop("disabled", false);
        }
        await saveDraftChoices();
    });
    function lockOptions(locked) {
        for (const field of ["source_file", "currency", "manual_fx_rate", "employer", "portfolio_snapshot", "historical_backfill", "cumulative_import", "previous_source_file"]) {
            dialog.set_df_property(field, "read_only", locked ? 1 : 0);
        }
    }
    function showError(error) {
        running = false;
        result.html(`<div class="alert alert-danger">${esc(error)}</div>` + (currentPhase !== "create" && Object.keys(choices).length
            ? `<button type="button" class="btn btn-default cn-clear-employers">${__("Quitar selecciones de empresa")}</button>` : ""));
        dialog.set_primary_action(__("Analizar archivo"), preview);
        dialog.get_primary_btn().prop("disabled", false);
    }
    function table(headers, rows) {
        return `<div style="max-height:45vh;overflow:auto"><table class="table table-bordered"><thead><tr>${headers.map(h => `<th>${esc(h)}</th>`).join("")}</tr></thead><tbody>${rows.map(row => `<tr>${row.map(cell => `<td>${cell}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
    }
    function renderSummary(summary) {
        lastSummary = summary;
        previewRows = new Map();
        let html = `<p><strong>${__("Importaciones nuevas")}: ${summary.group_count ?? summary.groups.length} · ${__("Aplicaciones nuevas")}: ${summary.rows} · ${__("Partidas en revisión")}: ${summary.complementary_count || 0}</strong></p>`;
        if (summary.cumulative_import) {
            html += `<p class="alert alert-info">${__("El acumulado se cotejó con los movimientos ya registrados. La carga se detiene si hay movimientos ausentes por revisar.")}</p>`;
            if (summary.source_months?.length) html += `<p><strong>${__("Meses del nuevo archivo")}</strong> ${esc(summary.source_months.join(", "))}</p>`;
            if (!Array.isArray(summary.source_months)) html += `<p class="alert alert-warning">${__("Vuelva a analizar para cotejar el archivo con los movimientos registrados.")}</p>`;
        }
        if (summary.previous_sources?.length) html += `<p><strong>${__("Archivo anterior considerado")}</strong> ${summary.previous_sources.map(source =>
            `${esc(source.file_name)}${source.months?.length ? ` (${esc(source.months.join(", "))})` : ""}`).join("; ")}</p>`;
        html += missingOrigins(summary, true);
        if (choicesDirty) html += `<p class="alert alert-warning">${__("Hay selecciones de empresa sin analizar. Pulse Nuevo análisis y luego Analizar archivo para reagrupar antes de importar.")}</p>`;
        if (Object.keys(choices).length) html += `<p>${__("Empresas seleccionadas manualmente")}: ${Object.keys(choices).length} <button type="button" class="btn btn-xs btn-default cn-clear-employers">${__("Quitar selecciones de empresa")}</button></p>`;
        if (!summary.sections) {
            html += `<p class="alert alert-warning">${__("Esta vista previa es anterior a la separación por empresa. Pulse Nuevo análisis para ver los casos identificados y no identificados antes de confirmar.")}</p>`;
        } else {
            html += identificationSection(summary.sections.identified, false);
            html += identificationSection(summary.sections.unidentified, true);
        }
        if (summary.duplicates_count) html += `<p class="alert alert-warning">${__("Hay movimientos similares. Revise las filas indicadas: se importarán todos, aunque coincidan cuenta, asiento e importe.")}</p>`;
        for (const [key, label] of [["issues", __("Filas que requieren corrección")], ["duplicates", __("Posibles duplicados (se importarán)")], ["already_imported", __("Movimientos ya registrados (se conservan)")], ["excluded", __("Movimientos que no son aplicaciones (no se importan)")]]) {
            if (!summary[`${key}_count`]) continue;
            html += `<details${key === "issues" || key === "duplicates" ? " open" : ""}><summary>${esc(label)}: ${summary[`${key}_count`]}</summary>`;
            html += table([__("Fila del archivo"), __("Motivo")], summary[key].map(row => [esc(row.row), esc(row.reason)]));
            if (summary[`${key}_count`] > 100) html += `<p>${__("Se muestran las primeras 100 filas.")}</p>`;
            html += "</details>";
        }
        if (summary.issues_count) html += `<p class="text-danger">${__("Corrija estas filas o los alias de las empresas y vuelva a analizar. No se creará ningún documento mientras existan errores.")}</p>`;
        html += `<p class="text-muted">${__("Solo se muestran movimientos reconocidos por el importador contable. Totales, encabezados y otras líneas del reporte no generan aplicaciones.")}</p>`;
        result.html(html);
    }
    let absenceRows = [];
    function linkedDocument(doctype, name) {
        const route = {
            "CN Remittance Allocation": "cn-remittance-allocation",
            "CN Complementary Item": "cn-complementary-item",
            "CN Accounting Import": "cn-accounting-import",
            "CN Reconciliation Period": "cn-reconciliation-period",
        }[doctype];
        return `<a href="/app/${route}/${encodeURIComponent(name)}" target="_blank" rel="noopener">${esc(name)}</a>`;
    }
    function missingOrigins(summary, actionable = false) {
        if (!summary?.missing_origins_count) return "";
        const url = "/api/method/" + absenceApi + "download_missing_origins?token=" + encodeURIComponent(token);
        const rows = (summary.missing_origins || []).map((row, index) => ({...row, index}));
        if (actionable) absenceRows = rows;
        return `<details open class="alert alert-warning">
            <summary>${actionable ? __("Carga bloqueada por movimientos ausentes") : __("Movimientos ausentes detectados en esta carga")}: ${esc(summary.missing_origins_count)}</summary>
            <p>${__("Verifique el asiento en el core y revise sus vínculos antes de retirarlo. Después, vuelva a analizar el archivo.")}</p>
            <a class="btn btn-default mb-2" href="${attr(url)}" target="_blank" rel="noopener">${__("Descargar lista completa (CSV)")}</a>
            <div class="cn-missing-grid">${missingTable(rows, actionable)}
            ${actionable && summary.missing_origins_count > rows.length ? missingPageButton(1, __("Ver lista completa")) : ""}</div></details>`;
    }
    function missingTable(rows, actionable) {
        return table([__("Documento"), __("Fila original"), __("Empresa"), __("Fecha"), __("Asiento"), __("Moneda"),
            __("Débito"), __("Crédito"), ...(actionable ? [__("Revisión")] : [])], rows.map(row => [
            linkedDocument(row.doctype, row.document), esc(row.row), esc(row.employer), esc(row.event_date), esc(row.voucher),
            esc(row.currency), esc(row.debit), esc(row.credit), ...(actionable ? [row.withdrawn ? __("Retirado") :
                row.origin_name ? `<button type="button" class="btn btn-sm btn-default cn-missing-review" data-index="${row.index}">${__("Revisar retiro")}</button>`
                    : __("Vuelva a analizar el archivo")] : []),
        ]));
    }
    function missingPageButton(page, label) {
        return `<button type="button" class="btn btn-sm btn-default cn-missing-page" data-page="${page}">${esc(label)}</button>`;
    }
    result.on("click", ".cn-missing-page", async function () {
        this.disabled = true;
        const batch = token;
        try {
            const {message: data} = await frappe.call({method: absenceApi + "list_missing_origins",
                args: {token: batch, page: Number(this.getAttribute("data-page"))}});
            if (batch !== token || closed) return;
            absenceRows = data.rows;
            result.find(".cn-missing-grid").html(missingTable(data.rows, true) +
                (data.page > 1 ? missingPageButton(data.page - 1, __("Anterior")) : "") +
                ` <span>${data.page} / ${data.pages}</span> ` +
                (data.page < data.pages ? missingPageButton(data.page + 1, __("Siguiente")) : ""));
        } finally {
            this.disabled = false;
        }
    });
    result.on("click", ".cn-missing-review", async function () {
        const button = this;
        const index = Number(button.getAttribute("data-index"));
        const row = absenceRows.find(item => item.index === index);
        if (!row || running) return;
        const batch = token;
        button.disabled = true;
        try {
            const {message: detail} = await frappe.call({method: absenceApi + "review_missing_origin", args: {token: batch, index}});
            if (batch !== token || closed) return;
            const links = detail.links.map(link => `<li>${linkedDocument(link.doctype, link.name)}
                ${link.detail_rows?.length ? esc(__("Filas del detalle") + " " + link.detail_rows.join(", ")) : ""}</li>`).join("");
            const warnings = detail.blockers.map(message => `<li>${esc(message)}</li>`).join("");
            const info = `<p><strong>${esc(row.voucher || row.document)}</strong> · ${linkedDocument(row.doctype, row.document)}
                · ${esc(__("Fila original"))} ${esc(row.row)}</p><p>${esc(row.description)}</p>
                ${detail.retain_deposit ? `<p>${__("Se retirará esta línea contable y se conservará el depósito con sus otros orígenes.")}</p>` : ""}
                ${links ? `<p>${__("Documentos vinculados")}</p><ul>${links}</ul>` : ""}
                ${warnings ? `<ul class="alert alert-warning">${warnings}</ul>` : ""}`;
            const canWithdraw = !detail.blockers.length;
            const picker = new frappe.ui.Dialog({
                title: __("Revisar movimiento ausente"),
                fields: [{fieldtype: "HTML", options: info}, ...(canWithdraw ? [
                    {fieldtype: "Small Text", fieldname: "reason", label: __("Motivo del retiro"), reqd: 1},
                ] : [])],
                primary_action_label: canWithdraw ? __("Confirmar y eliminar movimiento") : __("Cerrar"),
                async primary_action(values) {
                    if (!canWithdraw) { picker.hide(); return; }
                    if (batch !== token || closed) { picker.hide(); return; }
                    picker.get_primary_btn().prop("disabled", true);
                    try {
                        await frappe.call({method: absenceApi + "withdraw_missing_origin",
                            args: {token: batch, index, modified: detail.modified, reason: values.reason}, freeze: true});
                        row.withdrawn = true;
                        const firstPage = lastSummary?.missing_origins?.[index];
                        if (firstPage) firstPage.withdrawn = true;
                        button.textContent = __("Retirado");
                        button.disabled = true;
                        picker.hide();
                        frappe.show_alert({message: __("Movimiento retirado. Vuelva a analizar el archivo antes de importar."), indicator: "green"});
                    } finally {
                        picker.get_primary_btn().prop("disabled", false);
                    }
                },
            });
            picker.show();
        } finally {
            button.disabled = false;
        }
    });
    function setPreviewAction(summary) {
        if (summary?.missing_origins_count || (summary?.cumulative_import && !Array.isArray(summary.source_months))) {
            dialog.set_primary_action(__("Volver a analizar"), preview);
            dialog.get_primary_btn().prop("disabled", false);
            return;
        }
        dialog.set_primary_action(__("Crear importaciones"), confirm);
        dialog.get_primary_btn().prop("disabled", choicesDirty || !summary?.sections || !!summary?.issues_count ||
            !(summary?.rows || summary?.complementary_count || summary?.deposit_count));
    }
    function identificationSection(section, unidentified) {
        const count = section.rows + section.complementary_count + section.deposit_count;
        const title = unidentified ? __("Casos no identificados") : __("Empresas identificadas");
        let html = `<section data-identification="${unidentified ? "unidentified" : "identified"}" class="mb-4"><h4>${title} · ${esc(count)} ${__("movimientos")}</h4>`;
        if (!count) return html + `<p class="text-muted">${__("No hay movimientos en este grupo.")}</p></section>`;
        if (unidentified) html += `<p class="alert alert-warning">${__("Los casos sin empresa se cargarán como NO IDENTIFICADA; se creará al confirmar si no existe. Cada aplicación tendrá su propia importación, aunque coincida la fecha, para corregir la empresa caso por caso. Se conservarán los datos originales.")}</p><p><button type="button" class="btn btn-sm btn-default cn-add-employer-alias">${__("Agregar alias")}</button></p>`;
        html += `<p><strong>${__("Aplicaciones")}: ${esc(section.rows)} · ${__("Importaciones")}: ${esc(section.group_count ?? section.groups.length)} · ${__("Total aplicado US$")}: ${esc(format_currency(section.application_total_usd, "USD"))}</strong><br>${__("Partidas en revisión")}: ${esc(section.complementary_count)} · ${__("Depósitos detectados")}: ${esc(section.deposit_count)}</p>`;
        if (unidentified && lastSummary.paginated_review) return html + reviewControls(section) + '</section>';
        if (section.rows && unidentified) {
            html += table([__("Fila"), __("Empresa asignada"), __("Fecha"), __("Cliente"), __("Crédito"), __("Empresa en archivo"), __("Asiento"), __("US$"), __("Validación de cartera")], section.applications.map(row => [
                esc(row.row), companyChoice(row), esc(row.event_date ? frappe.datetime.str_to_user(row.event_date) : "—"),
                esc(row.client_name || "—"), esc(row.loan_number || "—"), esc(row.employer_text || __("Sin dato")),
                esc(row.voucher || "—"), esc(format_currency(row.total_usd, "USD")), esc(row.reason || __("Sin empresa identificada")),
            ]));
            if (section.rows > section.applications.length) html += `<p>${__("Se muestran las primeras 100 aplicaciones; las cantidades y totales incluyen todos los casos.")}</p>`;
        } else if (section.rows) {
            html += table([__("Empresa"), __("Fecha de aplicación"), __("Filas"), __("Total US$")], section.groups.map(group => [
                esc(group.employer), esc(frappe.datetime.str_to_user(group.event_date)), esc(group.count), esc(format_currency(group.total_usd, "USD")),
            ]));
            if (section.group_count > section.groups.length) html += `<p>${__("Se muestran las primeras 100 importaciones; los totales incluyen todas.")}</p>`;
        }
        if (section.complementary_count) {
            html += `<h5>${__("Partidas complementarias en borrador")}</h5><p>${__("No afectan saldos ni depósitos hasta confirmar su tratamiento.")}</p>`;
            html += table([__("Fila"), ...(unidentified ? [__("Empresa asignada")] : []), __("Clasificación"), unidentified ? __("Empresa en archivo") : __("Empresa"), __("Motivo")], section.complementary.map(row => [
                esc(row.row), ...(unidentified ? [companyChoice(row)] : []), esc(row.classification), esc((unidentified ? row.employer_text : row.employer) || __("Pendiente de identificar")), esc(row.reason),
            ]));
            if (section.complementary_count > section.complementary.length) html += `<p>${__("Se muestran las primeras 100 filas.")}</p>`;
        }
        if (section.deposit_count) {
            html += `<h5>${__("Depósitos detectados")}</h5><p>${__("Se vincularán a los depósitos manuales con coincidencia única de empresa, cuenta bancaria, referencia, fecha, moneda e importe. Los casos dudosos quedarán en Revisar identidad; los nuevos, en borrador. No se concilian automáticamente.")} ${__("Un depósito puede contener varias líneas contables; el efectivo se cuenta una sola vez.")}</p>`;
            html += table([__("Primera fila"), ...(unidentified ? [__("Empresa asignada")] : []), unidentified ? __("Empresa en archivo") : __("Empresa"), __("Referencia"), __("Importe bancario"), __("Líneas contables")], section.deposits.map(row => [
                esc(row.row), ...(unidentified ? [companyChoice(row)] : []), esc((unidentified ? row.employer_text : row.employer) || __("Por identificar")), esc(row.reference), esc(format_currency(row.amount, row.currency)), esc(row.accounting_line_count || 1),
            ]));
            if (section.deposit_count > section.deposits.length) html += `<p>${__("Se muestran las primeras 100 filas.")}</p>`;
        }
        return html + "</section>";
    }
    async function preview() {
        if (running) return;
        const values = dialog.get_values();
        if (!values) return;
        if (values.source_file !== choiceFile) {
            choices = {}; choiceHash = ""; choicesDirty = false;
        }
        choiceFile = values.source_file;
        values.employer_assignments = JSON.stringify(choices);
        values.assignments_file_hash = choiceHash;
        if (values.currency !== "NIO") values.manual_fx_rate = 0;
        running = true;
        lockOptions(true);
        dialog.get_primary_btn().prop("disabled", true);
        try {
            const response = await frappe.call({method: api + "preview_bulk_import", args: values});
            token = response.message.token;
            localStorage.setItem(storageKey, token);
            await poll();
        } catch (error) { showError(__("No se pudo iniciar el análisis. Revise el mensaje del servidor e intente nuevamente.")); }
    }
    async function confirm() {
        if (running || choicesDirty) return;
        running = true;
        dialog.get_primary_btn().prop("disabled", true);
        try {
            await frappe.call({method: api + "confirm_bulk_import", args: {token}});
            await poll();
        } catch (error) { showError(__("No se pudo confirmar la carga. Revise el mensaje del servidor.")); }
    }
    async function resume() {
        if (running) return;
        running = true;
        dialog.get_primary_btn().prop("disabled", true);
        try {
            await frappe.call({method: api + "resume_bulk_import", args: {token}});
            await poll();
        } catch (_) {
            showError(__("No se pudo reanudar. Si el trabajo sigue activo, espere; consulte su estado antes de volver a intentar."));
            dialog.set_primary_action(__("Consultar estado"), poll);
        }
    }
    async function poll() {
        if (closed) return;
        try {
            const response = await frappe.call({method: api + "get_bulk_import_status", args: {token}});
            const state = response.message;
            if (closed) return;
            currentPhase = state.phase || "preview";
            if (state.options) {
                const {previous_source_files, ...visibleOptions} = state.options;
                await dialog.set_values({...visibleOptions,
                    cumulative_import: state.options.cumulative_import || 0, previous_source_file: state.options.previous_source_file || ""});
            }
            if (state.options && (!choicesDirty || (choiceFile && choiceFile !== state.options.source_file))) {
                choices = state.draft_assignments ?? state.options.employer_assignments ?? {};
                choiceFile = state.options.source_file;
                choiceHash = state.options.assignments_file_hash || state.summary?.file_hash || "";
                choicesDirty = JSON.stringify(choices) !== JSON.stringify(state.options.employer_assignments || {});
                saveChoices();
            }
            if (["En cola", "Procesando"].includes(state.status)) {
                running = true;
                lockOptions(true);
                dialog.get_primary_btn().prop("disabled", true);
                result.html(`<div class="alert alert-info"><strong>${esc(__(state.status))}</strong><br>${esc(state.progress || (state.phase === "preview" ? __("Analizando empresa, fechas y duplicados…") : __("Creando las importaciones…")))}<br>${__("Puede cerrar esta ventana y volver con Carga masiva para consultar el resultado. Si permanece en cola, revise los workers de la cola long.")}</div>`);
                timer = setTimeout(poll, 2500);
            } else if (state.status === "Vista previa") {
                running = false;
                lockOptions(true);
                choiceHash = state.summary.file_hash || choiceHash;
                choiceFile = state.options?.source_file || choiceFile;
                const analyzed = state.options?.employer_assignments || {};
                if (JSON.stringify(analyzed) === JSON.stringify(choices)) choicesDirty = false;
                else if (!choicesDirty) choices = analyzed;
                saveChoices();
                renderSummary(state.summary);
                if (state.summary.paginated_review) {
                    reviewPage = null; reviewStart = 0;
                    await loadReviewPage();
                }
                setPreviewAction(state.summary);
            } else if (state.status === "Completado") {
                running = false;
                let completed = `<div class="alert alert-success">${__("Carga completada. Revise las importaciones, partidas complementarias y depósitos vinculados. Los borradores no afectan saldos hasta confirmar su tratamiento.")}</div>`;
                completed += missingOrigins(state.summary);
                if (state.progress) completed += `<p>${esc(state.progress)}</p>`;
                if (state.created_count > state.created.length) completed += `<p>${__("Se muestran los primeros 200 documentos. El resto está disponible en sus listas de importaciones, partidas y depósitos.")}</p>`;
                for (const unidentified of [false, true]) {
                    const records = state.created.filter(doc => (!doc.employer || doc.employer === "NO IDENTIFICADA") === unidentified);
                    if (!records.length) continue;
                    completed += `<section data-completed="${unidentified ? "unidentified" : "identified"}"><h4>${unidentified ? __("Casos no identificados") : __("Empresas identificadas")}</h4>` + table(
                    [__("Importación"), __("Empresa"), __("Fecha"), __("Filas"), __("Total US$")], records.map(doc => [
                        `<a href="/app/${doc.doctype === "CN Remittance Allocation" ? "cn-remittance-allocation" : doc.doctype === "CN Complementary Item" ? "cn-complementary-item" : "cn-accounting-import"}/${encodeURIComponent(doc.name)}">${esc(doc.name)}</a>`, unidentified
                            ? `<span tabindex="0" title="${attr(doc.description || __("Sin descripción del asiento"))}" style="cursor:help">${esc(doc.employer || __("Por identificar"))}</span>` : esc(doc.employer),
                        esc(frappe.datetime.str_to_user(doc.event_date)), esc(doc.rows), esc(format_currency(doc.total_usd, "USD")),
                    ])) + "</section>";
                }
                result.html(completed);
                dialog.set_primary_action(__("Cerrar"), () => dialog.hide());
                dialog.get_primary_btn().prop("disabled", false);
                if (onComplete) onComplete();
            } else {
                showError(state.error || __("No se pudo completar la carga."));
                if (state.progress) result.append(`<p>${esc(state.progress)}</p>`);
                if (state.resumable) {
                    lockOptions(true);
                    dialog.set_primary_action(__("Reanudar carga"), resume);
                }
            }
        } catch (error) {
            showError(__("No se pudo consultar la carga. El avance y las empresas analizadas permanecen guardados. Reintente la consulta."));
            dialog.set_primary_action(__("Consultar estado"), poll);
        }
    }
    dialog.set_secondary_action(() => {
        if (running) { frappe.msgprint(__("Espere a que termine la carga en curso.")); return; }
        token = null;
        currentPhase = "preview";
        localStorage.removeItem(storageKey);
        result.empty();
        lockOptions(false);
        dialog.set_primary_action(__("Analizar archivo"), preview);
        dialog.get_primary_btn().prop("disabled", false);
    });
    dialog.set_secondary_action_label(__("Nuevo análisis"));
    dialog.show();
    if (token) poll();
};
