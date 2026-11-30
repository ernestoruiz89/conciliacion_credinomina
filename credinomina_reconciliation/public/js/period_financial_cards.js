frappe.credinomina = frappe.credinomina || {};

frappe.credinomina.periodFinancialCards = function (period, isNew = false) {
    const esc = value => frappe.utils.escape_html(String(value ?? ""));
    const known = Number(period.cash_breakdown_known) === 1;
    const cards = [
        [__("Importe US$"), period.applied_total_usd],
        [__("Efectivo de depósitos US$"), known ? period.deposit_coverage_usd : null],
        [__("Cobertura complementaria US$"), known ? period.complementary_coverage_usd : null],
        [__("Saldo US$"), period.pending_usd],
    ];
    return `<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,200px),1fr));gap:12px">
        ${cards.map(([label, value]) => `<div style="padding:12px;border:1px solid var(--border-color);border-radius:8px;background:var(--control-bg)">
            <div class="small text-muted">${esc(label)}</div><div style="font-size:16px;font-weight:600;margin-top:4px">${isNew || value == null ? "—" : esc(format_currency(value, "USD", 2))}</div>
        </div>`).join("")}
    </div>`;
};
