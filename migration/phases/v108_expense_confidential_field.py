"""Add custom_confidential Check field on Purchase Invoice so Finance can hide sensitive expenses."""


def run(client):
    """Create custom_confidential field on Purchase Invoice if it doesn't exist."""
    if client.exists("Custom Field", {"dt": "Purchase Invoice", "fieldname": "custom_confidential"}):
        print("  Custom Field 'custom_confidential' on Purchase Invoice already exists, skipping")
        return

    client.create_custom_field({
        "dt": "Purchase Invoice",
        "fieldname": "custom_confidential",
        "fieldtype": "Check",
        "label": "Confidential",
        "insert_after": "custom_rejected",
        "default": "0",
        "hidden": 1,
        "allow_on_submit": 1,
    })
    print("  Created Custom Field: custom_confidential on Purchase Invoice")
