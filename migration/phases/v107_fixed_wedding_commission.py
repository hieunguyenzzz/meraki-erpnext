"""Fixed per-wedding commission per employee (MWP-135).

Six Currency fields on Employee (lead/support/assistant x HCM/destination).
A value > 0 replaces the % commission for that role on that wedding
(see _commission_amount in webhook_v2/routers/payroll.py). Fields sit at
permlevel 2 like the other commission fields (HR write, Finance read), and
are added to the current meraki-set-employee-fields ALLOWED_FIELDS.
"""

PERMLEVEL = 2
SCRIPT_NAME = "meraki-set-employee-fields"

# (fieldname, label); each is inserted after the previous one
FIELDS = [
    ("custom_fixed_lead_hcm", "Fixed Commission – Lead (HCM)"),
    ("custom_fixed_lead_dest", "Fixed Commission – Lead (Destination)"),
    ("custom_fixed_support_hcm", "Fixed Commission – Support (HCM)"),
    ("custom_fixed_support_dest", "Fixed Commission – Support (Destination)"),
    ("custom_fixed_assistant_hcm", "Fixed Commission – Assistant (HCM)"),
    ("custom_fixed_assistant_dest", "Fixed Commission – Assistant (Destination)"),
]
INSERT_AFTER = "custom_partial_package_commission_pct"


def _ensure_custom_fields(client):
    previous = INSERT_AFTER
    for fieldname, label in FIELDS:
        cf_name = f"Employee-{fieldname}"
        existing = client.get("Custom Field", cf_name)
        if not existing:
            client.create_custom_field({
                "dt": "Employee",
                "fieldname": fieldname,
                "fieldtype": "Currency",
                "label": label,
                "insert_after": previous,
                "permlevel": PERMLEVEL,
            })
            print(f"  Created Custom Field: {fieldname} on Employee (permlevel {PERMLEVEL})")
        elif existing.get("permlevel") != PERMLEVEL:
            client.update("Custom Field", cf_name, {"permlevel": PERMLEVEL})
            print(f"  Set Custom Field {cf_name} to permlevel {PERMLEVEL}")
        else:
            print(f"  Custom Field {cf_name} already exists at permlevel {PERMLEVEL}, skipping")
        previous = fieldname


def _extend_set_employee_fields_script(client):
    doc = client.get("Server Script", SCRIPT_NAME)
    if not doc:
        print(f"  ERROR: {SCRIPT_NAME} Server Script not found")
        return
    script = doc.get("script", "")
    missing = [f for f, _ in FIELDS if f'"{f}"' not in script]
    if not missing:
        print(f"  {SCRIPT_NAME} already allows all fixed commission fields, skipping")
        return
    anchor = "}\nDATE_FIELDS"
    if anchor not in script:
        print(f"  ERROR: ALLOWED_FIELDS end marker not found in {SCRIPT_NAME}")
        return
    insertion = "".join(f'    "{f}",\n' for f in missing)
    client.update("Server Script", SCRIPT_NAME, {"script": script.replace(anchor, insertion + anchor, 1)})
    print(f"  Added to {SCRIPT_NAME} ALLOWED_FIELDS: {', '.join(missing)}")


def run(client):
    _ensure_custom_fields(client)
    _extend_set_employee_fields_script(client)
