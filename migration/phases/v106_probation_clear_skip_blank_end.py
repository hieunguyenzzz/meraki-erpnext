"""Stop the probation auto-clear job from un-ticking employees with no end date.

Frappe get_all wraps a "<" date filter in IFNULL, so the v090 filter
custom_probation_end_date < today also matched blank end dates and cleared
probation the next night. A blank end date means probation lasts until HR
un-ticks it, so the job must only act on a real, past end date.
"""


SCRIPT_NAME = "meraki-clear-expired-probation"

# No imports allowed in the Frappe Server Script sandbox.
SCRIPT_BODY = """today = frappe.utils.today()
expired = frappe.get_all(
    "Employee",
    filters=[
        ["custom_is_probation", "=", 1],
        ["custom_probation_end_date", "is", "set"],
        ["custom_probation_end_date", "<", today],
    ],
    fields=["name"],
)
for row in expired:
    frappe.db.set_value("Employee", row["name"], "custom_is_probation", 0)
if expired:
    frappe.db.commit()
"""


def run(client):
    existing = client.get("Server Script", SCRIPT_NAME)
    if not existing:
        print("  ERROR: probation auto-clear Server Script not found")
        return
    if (existing.get("script") or "").strip() == SCRIPT_BODY.strip():
        print("  Probation auto-clear Server Script already skips blank end dates, skipping")
        return
    result = client.update("Server Script", SCRIPT_NAME, {"script": SCRIPT_BODY})
    print("  Probation auto-clear now skips blank end dates" if result else "  ERROR: update failed")
