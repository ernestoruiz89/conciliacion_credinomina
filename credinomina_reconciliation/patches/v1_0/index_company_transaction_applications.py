"""Index application reads by accounting import, event type and date."""

import frappe


def execute():
    frappe.db.add_index(
        "CN Source Row",
        ["parent", "event_type", "event_date"],
        index_name="cn_transactions_parent_event_date",
    )
