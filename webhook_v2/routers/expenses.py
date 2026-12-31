"""
Expense endpoints.

Existing:
  POST /expense/quick            — create + submit Journal Entry atomically
  POST /expense/supplier-invoice — create + submit Purchase Invoice atomically

New (wedding expenses with approval):
  GET  /expenses                 — list Purchase Invoices used as expenses
  POST /expense/wedding          — create Draft PI (pending approval)
  POST /expense/{name}/approve   — submit Draft PI (finance approves)
  POST /expense/{name}/reject    — mark Draft PI as rejected
  DELETE /expense/{name}         — delete expense (Draft or Submitted)
"""

import asyncio
import json
from typing import Annotated, Literal

import requests
from fastapi import APIRouter, Depends, HTTPException, Request, Response, UploadFile, File, Form
from pydantic import BaseModel, Field, field_validator
from webhook_v2.services.erpnext import ERPNextClient
from webhook_v2.services.classifier_client import RemoteClassifierClient
from webhook_v2.services.receipt_image import to_browser_image
from webhook_v2.services.expense_rejection import add_rejection_comment, reason_if_rejected
from webhook_v2.core.logging import get_logger
from webhook_v2.routers.wedding import _cancel, _delete_gl_entries, _delete_payment_ledger_entries
from webhook_v2.routers.my_weddings import require_assigned_unless_privileged, bind_correlation_id
from webhook_v2.auth import get_current_user, require_roles, has_roles, resolve_employee, PLANNER, FINANCE, WEDDING_MANAGER, DIRECTOR

log = get_logger(__name__)
router = APIRouter()

PLANNER_OR_FINANCE = tuple(set(PLANNER) | set(FINANCE))

COMPANY = "Meraki Wedding Planner"
CASH_ACCOUNT = "Cash - MWP"


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

class QuickExpenseRequest(BaseModel):
    date: str              # YYYY-MM-DD
    description: str
    amount: float
    account: str           # GL debit account code
    project: str | None = None
    confidential: bool = False  # hidden from everyone except Finance


class SupplierInvoiceItem(BaseModel):
    description: str
    account: str           # expense account
    amount: float


class SupplierInvoiceRequest(BaseModel):
    supplier: str
    date: str              # YYYY-MM-DD
    items: list[SupplierInvoiceItem]


class WeddingExpenseRequest(BaseModel):
    project: str | None = None  # PROJ-XXXX — optional; blank = company expense
    date: str              # YYYY-MM-DD
    description: str
    amount: float
    category: str          # expense account name (e.g. "Di chuyển - MWP") or legacy label
    supplier: str = "Company Expense"
    staff: str | None = None  # Employee ID (e.g. "HR-EMP-00001") — who incurred the expense
    note: str | None = Field(None, max_length=1000)  # free-text note -> Purchase Invoice.remarks
    confidential: bool = False  # hidden from everyone except Finance; only Finance may set it

    @field_validator("note", mode="before")
    @classmethod
    def _strip_note(cls, v):
        return v.strip() if isinstance(v, str) else v


# Map wedding expense categories → GL expense accounts
CATEGORY_TO_ACCOUNT = {
    "Taxi": "Di chuyển - MWP",
    "Flight Ticket": "Vé máy bay - MWP",
    "Hotel": "Lưu trú - MWP",
    "F&B": "Entertainment Expenses - MWP",
    "Decoration": "Miscellaneous Expenses - MWP",
    "Printing": "Office Expenses - MWP",
    "Tips / Gratuity": "Miscellaneous Expenses - MWP",
    "Equipment Rental": "Equipment Expenses - MWP",
    "Gifts": "Entertainment Expenses - MWP",
    "Other": "Miscellaneous Expenses - MWP",
}
DEFAULT_EXPENSE_ACCOUNT = "Miscellaneous Expenses - MWP"

# Category scopes (MWP-79): categories live under one of two group accounts so the
# wedding picker can hide office-only ones. Created by migration v100.
SCOPE_GROUP_ACCOUNTS = {
    "wedding": "Wedding Categories - MWP",
    "office": "Office Categories - MWP",
}

# Accounts to hide from the category picker (internal/system accounts)
HIDDEN_EXPENSE_ACCOUNTS = {
    "Cost of Goods Sold", "Depreciation", "Exchange Gain/Loss",
    "Expenses Included In Asset Valuation", "Expenses Included In Valuation",
    "Freight and Forwarding Charges", "Gain/Loss on Asset Disposal",
    "Impairment", "Round Off", "Salary", "Social Insurance Expense",
    "Stock Adjustment", "Write Off", "Commission on Sales",
}


def _expense_note(remarks: str | None, expense_account: str | None) -> str:
    """Return the staff-written note held in a PI's remarks, or "".

    Older PIs hold non-notes in remarks: ERPNext's "No Remarks" default, the
    category account name (written before MWP-77), or "Converted from JE-…".
    """
    text = (remarks or "").strip()
    if not text or text == "No Remarks" or text == (expense_account or "") or text.startswith("Converted from "):
        return ""
    return text


def _mark_pi_paid(client: ERPNextClient, pi_name: str) -> str | None:
    """Create + submit a Payment Entry that fully pays a submitted Purchase Invoice.
    Returns the Payment Entry name, or None if already paid."""
    pi = client._get(f"/api/resource/Purchase Invoice/{pi_name}").get("data", {})
    outstanding = pi.get("outstanding_amount", 0)
    if outstanding <= 0:
        return None

    supplier = pi.get("supplier")
    posting_date = pi.get("posting_date")
    currency = pi.get("currency", "VND")

    try:
        pe = client._post("/api/resource/Payment Entry", {
            "payment_type": "Pay",
            "party_type": "Supplier",
            "party": supplier,
            "paid_from": "Cash - MWP",
            "paid_to": "Creditors - MWP",
            "paid_from_account_currency": currency,
            "paid_to_account_currency": currency,
            "paid_amount": outstanding,
            "received_amount": outstanding,
            "posting_date": posting_date,
            "company": COMPANY,
            "references": [{
                "reference_doctype": "Purchase Invoice",
                "reference_name": pi_name,
                "allocated_amount": outstanding,
                "total_amount": outstanding,
                "outstanding_amount": outstanding,
            }],
        }).get("data", {})
        pe_name = pe.get("name")
        if not pe_name:
            raise ValueError("Payment Entry created but name not returned")
        full_pe = client._get(f"/api/resource/Payment Entry/{pe_name}").get("data", {})
        client._post("/api/method/frappe.client.submit", {"doc": full_pe})
        return pe_name
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to mark PI {pi_name} as paid: {e}")


def _get_finance_managers(client: ERPNextClient) -> list[str]:
    """Return email addresses of users with Accounts Manager role."""
    users = client._get("/api/resource/User", params={
        "filters": json.dumps([["enabled", "=", 1], ["user_type", "=", "System User"]]),
        "fields": json.dumps(["name"]),
        "limit_page_length": 0,
    }).get("data", [])
    managers = []
    for u in users:
        user_doc = client._get(f"/api/resource/User/{u['name']}").get("data", {})
        roles = [r.get("role") for r in user_doc.get("roles", [])]
        if "Accounts Manager" in roles:
            managers.append(u["name"])
    return managers


def _notify_finance_managers(client: ERPNextClient, pi_name: str, amount: float, project: str, description: str):
    """Send PWA Notification to all Finance Managers about a new expense."""
    try:
        # Get project name for readable message
        project_name = project or "Company Expense"
        if project:
            proj = client._get(f"/api/resource/Project/{project}", params={
                "fields": json.dumps(["project_name"]),
            }).get("data", {})
            project_name = proj.get("project_name") or project

        managers = _get_finance_managers(client)
        amount_str = f"{amount:,.0f} ₫"
        message = f"New expense pending approval: <b>{amount_str}</b> for <b>{project_name}</b> — {description}"

        for email in managers:
            try:
                client._post("/api/resource/PWA Notification", {
                    "to_user": email,
                    "from_user": "Administrator",
                    "message": message,
                    "read": 0,
                    "reference_document_type": "Purchase Invoice",
                    "reference_document_name": pi_name,
                })
            except Exception as e:
                log.warning("expense_notification_failed", to_user=email, error=str(e))

        log.info("expense_notifications_sent", pi=pi_name, recipients=len(managers))
    except Exception as e:
        log.warning("expense_notification_error", pi=pi_name, error=str(e))


class CreateCategoryRequest(BaseModel):
    name: str  # e.g. "Office Rent"
    scope: Literal["wedding", "office"] = "wedding"  # which picker the category belongs to


@router.post("/expense/scan-bill")
async def scan_bill(file: UploadFile = File(...)):
    """Accept an image upload, send to classifier-agent for OCR, return extracted fields."""
    image_data = await file.read()
    if not image_data:
        raise HTTPException(status_code=400, detail="Empty file")

    mime_type = file.content_type or "image/jpeg"

    classifier = RemoteClassifierClient()
    try:
        result = classifier.extract_bill_image(image_data, mime_type)
    finally:
        classifier.close()

    if not result:
        raise HTTPException(status_code=422, detail="Could not extract data from image")

    return result


def _get_pi_or_404(client: ERPNextClient, pi_name: str, user: str, action: str, request: Request) -> dict:
    """Load a PI; a confidential one is a 404 for non-Finance callers, so its existence never leaks."""
    try:
        pi = client._get(f"/api/resource/Purchase Invoice/{pi_name}").get("data", {})
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 404:
            log.warning(f"receipt_{action}_pi_not_found", pi=pi_name, user=user)
            raise HTTPException(status_code=404, detail="Purchase Invoice not found")
        raise
    if pi.get("custom_confidential") and not has_roles(request, FINANCE):
        log.warning("expense_confidential_hidden", pi=pi_name, user=user, action=action)
        raise HTTPException(status_code=404, detail="Purchase Invoice not found")
    return pi


def _check_receipt_delete_allowed(request: Request, pi: dict, pi_name: str, user: str) -> None:
    """Non-FINANCE callers may only remove receipts from Pending wedding expenses.

    Receipts on approved expenses are audit evidence.
    """
    if has_roles(request, FINANCE):
        return
    if not pi.get("project") or pi.get("docstatus") != 0:
        log.warning("receipt_delete_denied", pi=pi_name, user=user, project=pi.get("project"), docstatus=pi.get("docstatus"))
        raise HTTPException(status_code=403, detail="Only Finance can remove receipts from approved or non-wedding expenses")


class ReceiptDeleteError(Exception):
    """Raised when removing receipt Files fails part-way."""

    def __init__(self, deleted: int, total: int | None, file: str | None, cause: Exception):
        super().__init__(str(cause))
        self.deleted, self.total, self.file = deleted, total, file


def _delete_receipt_files(client: ERPNextClient, pi_name: str, keep: str | None = None) -> int:
    """Delete File docs attached to the PI (except `keep`). Frappe removes the
    physical file only when no other File doc shares the same file_url.
    Raises ReceiptDeleteError (with the partial count) on failure."""
    deleted, names, current = 0, None, None
    try:
        files = client._get("/api/resource/File", params={
            "filters": json.dumps([
                ["attached_to_doctype", "=", "Purchase Invoice"],
                ["attached_to_name", "=", pi_name],
            ]),
            "fields": json.dumps(["name"]),
            "limit_page_length": 0,
        }).get("data", [])
        names = [f["name"] for f in files if f["name"] != keep]
        for current in names:
            client._delete(f"/api/resource/File/{current}")
            deleted += 1
    except Exception as e:
        raise ReceiptDeleteError(deleted, len(names) if names is not None else None, current, e) from e
    return deleted


def _make_receipts_private(client: ERPNextClient, pi_name: str) -> int:
    """Turn the PI's public receipt files private. Frappe moves the file, so the old public URL stops working."""
    files = client._get("/api/resource/File", params={
        "filters": json.dumps([
            ["attached_to_doctype", "=", "Purchase Invoice"],
            ["attached_to_name", "=", pi_name],
            ["is_private", "=", 0],
        ]),
        "fields": json.dumps(["name"]),
        "limit_page_length": 0,
    }).get("data", [])
    for f in files:
        client._put(f"/api/resource/File/{f['name']}", {"is_private": 1})
    return len(files)


@router.post("/expense/{pi_name}/attach", dependencies=[Depends(require_roles(*PLANNER_OR_FINANCE))])
async def attach_receipt(pi_name: str, request: Request, file: UploadFile = File(...), replace: bool = Form(False),
                         is_private: bool = Form(False)):
    """Attach a receipt image to a Purchase Invoice (uses admin API keys).

    Planners may only attach to wedding (project-linked) expenses; expenses
    with no project (overheads) require FINANCE. Planners have no Purchase
    Invoice permission in ERPNext, so the upload goes through here.
    With replace=true, existing receipts are removed after the new upload
    succeeds (same permission rules as delete).
    """
    user = request.state.user
    client = ERPNextClient()

    pi = _get_pi_or_404(client, pi_name, user, "attach", request)

    if not pi.get("project") and not has_roles(request, FINANCE):
        log.warning("receipt_attach_denied", pi=pi_name, user=user, reason="non-wedding expense")
        raise HTTPException(status_code=403, detail="Only Finance can attach receipts to non-wedding expenses")
    if replace:
        _check_receipt_delete_allowed(request, pi, pi_name, user)

    file_data = await file.read()
    if not file_data:
        raise HTTPException(status_code=400, detail="Empty file")

    filename = file.filename or "receipt.jpg"
    file_data, new_name = await asyncio.to_thread(to_browser_image, file_data, filename)
    if new_name != filename:
        log.info("receipt_converted", pi=pi_name, original=filename, converted=new_name)
    filename = new_name

    try:
        result = client.upload_file(
            file_data=file_data,
            filename=filename,
            doctype="Purchase Invoice",
            docname=pi_name,
            is_private=is_private or bool(pi.get("custom_confidential")),
        )
    except Exception as e:
        log.error("receipt_attach_failed", pi=pi_name, user=user, error=str(e))
        raise HTTPException(status_code=400, detail=f"Failed to attach receipt: {e}")

    message = result.get("message", {})
    file_url = message.get("file_url")
    log.info("receipt_attached", pi=pi_name, user=user, file_url=file_url)
    if not replace:
        return {"file_url": file_url}

    try:
        removed = _delete_receipt_files(client, pi_name, keep=message.get("name"))
    except ReceiptDeleteError as e:
        log.error("receipt_replace_cleanup_failed", pi=pi_name, user=user, file=e.file, deleted_so_far=e.deleted, error=str(e))
        return {"file_url": file_url, "warning": "New receipt attached but old receipt could not be removed"}
    log.info("receipt_replaced", pi=pi_name, user=user, removed=removed)
    return {"file_url": file_url}


@router.delete("/expense/{pi_name}/receipt", dependencies=[Depends(require_roles(*PLANNER_OR_FINANCE))])
def delete_receipt(pi_name: str, request: Request):
    """Delete all receipt files attached to a Purchase Invoice."""
    user = request.state.user
    client = ERPNextClient()

    pi = _get_pi_or_404(client, pi_name, user, "delete", request)
    _check_receipt_delete_allowed(request, pi, pi_name, user)

    try:
        count = _delete_receipt_files(client, pi_name)
    except ReceiptDeleteError as e:
        log.error("receipt_delete_failed", pi=pi_name, user=user, file=e.file, deleted_so_far=e.deleted, error=str(e))
        removed_of = f"{e.deleted} of {e.total}" if e.total is not None else "0"
        raise HTTPException(status_code=502, detail=f"Removed {removed_of} receipts; the rest failed, please retry")
    log.info("receipt_deleted", pi=pi_name, user=user, count=count)
    return {"deleted": count}


def _group_exists(client: ERPNextClient, group: str) -> bool:
    found = client._get("/api/resource/Account", params={
        "filters": json.dumps([["name", "=", group], ["is_group", "=", 1]]),
        "fields": json.dumps(["name"]),
        "limit_page_length": 1,
    }).get("data", [])
    return bool(found)


@router.get("/expense/categories")
def list_expense_categories(scope: Literal["wedding", "office"] | None = None):
    """List expense categories. scope=wedding|office filters by group account; no scope = all."""
    client = ERPNextClient()
    filters = [
        ["root_type", "=", "Expense"],
        ["is_group", "=", 0],
        ["is_custom_wedding_expense", "=", 1],
    ]
    if scope and _group_exists(client, SCOPE_GROUP_ACCOUNTS[scope]):
        filters.append(["parent_account", "=", SCOPE_GROUP_ACCOUNTS[scope]])
    elif scope:
        # Migration v100 has not created the groups yet (deploy window): never return an empty picker
        log.warning("expense_category_group_missing", scope=scope, group=SCOPE_GROUP_ACCOUNTS[scope], action="returning all categories")
    accounts = client._get("/api/resource/Account", params={
        "filters": json.dumps(filters),
        "fields": json.dumps(["name", "account_name"]),
        "limit_page_length": 0,
    }).get("data", [])
    return [
        {"name": a["name"], "account_name": a["account_name"].replace(" - MWP", "")}
        for a in accounts
        if a["account_name"] not in HIDDEN_EXPENSE_ACCOUNTS
    ]


@router.post("/expense/categories", dependencies=[Depends(require_roles(*PLANNER_OR_FINANCE))])
def create_expense_category(req: CreateCategoryRequest):
    """Create a new expense category under the group account for its scope."""
    client = ERPNextClient()
    account_name = req.name.strip()
    if not account_name:
        raise HTTPException(status_code=400, detail="Name is required")

    # Check if already exists
    full_name = f"{account_name} - MWP"
    existing = client._get("/api/resource/Account", params={
        "filters": json.dumps([["name", "=", full_name]]),
        "fields": json.dumps(["name", "account_name", "parent_account"]),
        "limit_page_length": 1,
    }).get("data", [])
    if existing:
        other_scope = "office" if req.scope == "wedding" else "wedding"
        if existing[0].get("parent_account") == SCOPE_GROUP_ACCOUNTS[other_scope]:
            raise HTTPException(status_code=409, detail=f"'{account_name}' is already {'an' if other_scope == 'office' else 'a'} {other_scope} category")
        return {"name": existing[0]["name"], "account_name": existing[0]["account_name"]}

    parent = SCOPE_GROUP_ACCOUNTS[req.scope]
    if not _group_exists(client, parent):
        # Migration v100 has not created the groups yet (deploy window): old behaviour
        log.warning("expense_category_group_missing", scope=req.scope, group=parent, action="creating under Indirect Expenses")
        parent = "Indirect Expenses - MWP"

    result = client._post("/api/resource/Account", {
        "account_name": account_name,
        "parent_account": parent,
        "root_type": "Expense",
        "report_type": "Profit and Loss",
        "account_type": "Expense Account",
        "company": COMPANY,
        "is_group": 0,
        "is_custom_wedding_expense": 1,
    }).get("data", {})

    display_name = result.get("account_name", "").replace(" - MWP", "")
    return {"name": result.get("name"), "account_name": display_name}


# ---------------------------------------------------------------------------
# Existing endpoints
# ---------------------------------------------------------------------------

@router.post("/expense/quick", dependencies=[Depends(require_roles(*FINANCE))])
def create_quick_expense(req: QuickExpenseRequest):
    """Create and submit a Purchase Invoice for a quick expense (atomic)."""
    client = ERPNextClient()

    if req.amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be greater than 0")

    amount = round(req.amount)

    pi_values = {
        "supplier": "Company Expense",
        "posting_date": req.date,
        "set_posting_time": 1,
        "company": COMPANY,
        "items": [{
            "item_code": "EXPENSE-ITEM",
            "item_name": req.description,
            "description": req.description,
            "expense_account": req.account,
            "qty": 1,
            "rate": amount,
        }],
    }
    if req.project:
        pi_values["project"] = req.project
        pi_values["items"][0]["project"] = req.project
    if req.confidential:
        pi_values["custom_confidential"] = 1

    try:
        pi_resp = client._post("/api/resource/Purchase Invoice", pi_values)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to create expense: {e}")

    pi_name = pi_resp.get("data", {}).get("name")
    if not pi_name:
        raise HTTPException(status_code=500, detail="Purchase Invoice created but name not returned")

    # Submit
    try:
        full_pi = client._get(f"/api/resource/Purchase Invoice/{pi_name}").get("data", {})
        client._post("/api/method/frappe.client.submit", {"doc": full_pi})
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to submit expense: {e}")

    _mark_pi_paid(client, pi_name)

    log.info("quick_expense_created", pi=pi_name, amount=amount, confidential=req.confidential)
    return {"purchase_invoice": pi_name}


@router.post("/expense/supplier-invoice", dependencies=[Depends(require_roles(*FINANCE))])
def create_supplier_invoice(req: SupplierInvoiceRequest):
    """Create and submit a Purchase Invoice for a supplier expense (atomic)."""
    client = ERPNextClient()

    if not req.items:
        raise HTTPException(status_code=400, detail="At least one item is required")

    for item in req.items:
        if item.amount <= 0:
            raise HTTPException(status_code=400, detail="All amounts must be greater than 0")

    pi_values = {
        "supplier": req.supplier,
        "posting_date": req.date,
        "company": COMPANY,
        "items": [
            {
                "item_code": "EXPENSE-ITEM",
                "item_name": item.description,
                "description": item.description,
                "expense_account": item.account,
                "qty": 1,
                "rate": round(item.amount),
            }
            for item in req.items
        ],
    }

    try:
        pi_resp = client._post("/api/resource/Purchase Invoice", pi_values)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to create purchase invoice: {e}")

    pi_name = pi_resp.get("data", {}).get("name")
    if not pi_name:
        raise HTTPException(status_code=500, detail="Purchase Invoice created but name not returned")

    # Submit
    try:
        full_pi = client._get(f"/api/resource/Purchase Invoice/{pi_name}").get("data", {})
        client._post("/api/method/frappe.client.submit", {"doc": full_pi})
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to submit purchase invoice: {e}")

    _mark_pi_paid(client, pi_name)

    log.info("supplier_invoice_created", pi=pi_name)
    return {"purchase_invoice": pi_name}


# ---------------------------------------------------------------------------
# New: Wedding expense endpoints (with approval workflow)
# ---------------------------------------------------------------------------

@router.get("/payments", dependencies=[Depends(require_roles(*FINANCE))])
def list_payments():
    """List Payment Entries with description/category derived from linked Purchase Invoice."""
    client = ERPNextClient()

    pes = client._get("/api/resource/Payment Entry", params={
        "filters": json.dumps([["docstatus", "in", [0, 1]]]),
        "fields": json.dumps([
            "name", "payment_type", "party", "party_name",
            "posting_date", "paid_amount", "docstatus",
            "base_paid_amount", "paid_from_account_currency", "paid_to_account_currency",
        ]),
        "order_by": "posting_date desc",
        "limit_page_length": 0,
    }).get("data", [])

    expense_pes = [pe["name"] for pe in pes
                   if pe.get("payment_type") == "Pay" and pe.get("party") == "Company Expense"]
    details = _payment_expense_details(client, expense_pes)

    return [
        {
            **pe,
            "description": details.get(pe["name"], {}).get("description", ""),
            "category": details.get(pe["name"], {}).get("category", ""),
            "linked_invoice": details.get(pe["name"], {}).get("linked_invoice", ""),
        }
        for pe in pes
    ]


_LOOKUP_BATCH = 100


def _get_children(client, child_doctype: str, parent_doctype: str, filters: list, fields: list[str]) -> list[dict]:
    return client._get(f"/api/resource/{child_doctype}", params={
        "parent": parent_doctype,
        "filters": json.dumps(filters),
        "fields": json.dumps(fields),
        "limit_page_length": 0,
    }).get("data", [])


def _payment_expense_details(client, pe_names: list[str]) -> dict[str, dict]:
    """pe name -> {description, category, linked_invoice} from the linked Purchase Invoice.

    Two batched child-table queries per _LOOKUP_BATCH payments (instead of two GETs per payment).
    A failing batch is logged and leaves its payments blank; the rest of the list still loads.
    """
    out: dict[str, dict] = {}
    for i in range(0, len(pe_names), _LOOKUP_BATCH):
        batch = pe_names[i:i + _LOOKUP_BATCH]
        try:
            refs = _get_children(
                client, "Payment Entry Reference", "Payment Entry",
                [["parent", "in", batch], ["reference_doctype", "=", "Purchase Invoice"]],
                ["parent", "reference_name", "idx"],
            )
            pi_by_pe: dict[str, str] = {}
            for ref in sorted(refs, key=lambda r: r.get("idx") or 0):
                pi_by_pe.setdefault(ref["parent"], ref["reference_name"])
            if not pi_by_pe:
                continue

            items = _get_children(
                client, "Purchase Invoice Item", "Purchase Invoice",
                [["parent", "in", sorted(set(pi_by_pe.values()))]],
                ["parent", "item_name", "expense_account", "idx"],
            )
            first_item: dict[str, dict] = {}
            for item in sorted(items, key=lambda r: r.get("idx") or 0):
                first_item.setdefault(item["parent"], item)

            for pe_name, pi_name in pi_by_pe.items():
                item = first_item.get(pi_name, {})
                out[pe_name] = {
                    "description": item.get("item_name", ""),
                    "category": (item.get("expense_account") or "").replace(" - MWP", ""),
                    "linked_invoice": pi_name,
                }
        except Exception as e:
            log.warning("payments_enrich_failed", payments=len(batch), first=batch[0], error=str(e))
    return out


@router.get("/expenses")
def list_expenses(request: Request, project: str | None = None):
    """List Purchase Invoices used as expenses (Draft=pending + Submitted=approved).

    Scoped to a project: any PLANNER or FINANCE caller. Unscoped (all
    expenses company-wide): FINANCE only.
    """
    required_roles = PLANNER_OR_FINANCE if project else FINANCE
    if not has_roles(request, required_roles):
        raise HTTPException(status_code=403, detail="Not authorized")

    client = ERPNextClient()

    filters = [["docstatus", "in", [0, 1]]]
    if project:
        filters.append(["project", "=", project])
    if not has_roles(request, FINANCE):
        filters.append(["custom_confidential", "=", 0])  # never fetch what the caller must not see

    pis = client._get("/api/resource/Purchase Invoice", params={
        "filters": json.dumps(filters),
        "fields": json.dumps([
            "name", "supplier", "supplier_name", "posting_date",
            "grand_total", "project", "docstatus", "owner",
            "custom_rejected", "custom_expense_staff", "remarks",
            "custom_confidential",
        ]),
        "order_by": "creation desc",
        "limit_page_length": 0,
    }).get("data", [])

    # Batch-fetch attached files for all PIs (for receipt thumbnails)
    pi_names = [pi["name"] for pi in pis]
    file_map: dict[str, str] = {}  # pi_name -> first image file_url
    if pi_names:
        try:
            files = client._get("/api/resource/File", params={
                "filters": json.dumps([
                    ["attached_to_doctype", "=", "Purchase Invoice"],
                    ["attached_to_name", "in", pi_names],
                    ["file_url", "is", "set"],
                ]),
                "fields": json.dumps(["attached_to_name", "file_url"]),
                "limit_page_length": 0,
            }).get("data", [])
            for f in files:
                doc_name = f.get("attached_to_name")
                if doc_name and doc_name not in file_map:
                    file_map[doc_name] = f["file_url"]
        except Exception:
            pass

    reasons = reason_if_rejected(client, pis)

    result = []
    for pi in pis:
        docstatus = pi.get("docstatus", 0)
        rejected = pi.get("custom_rejected", 0)
        if docstatus == 0 and rejected:
            status = "Rejected"
        elif docstatus == 0:
            status = "Pending"
        elif docstatus == 1:
            status = "Approved"
        else:
            status = "Unknown"

        # Fetch first item from parent doc (child table direct access returns 403)
        pi_doc = client._get(f"/api/resource/Purchase Invoice/{pi['name']}").get("data", {})
        items = pi_doc.get("items", [])
        first_item = items[0] if items else {}

        item_name = first_item.get("item_name", "")
        category = first_item.get("expense_account", "")
        description = item_name
        # Strip category prefix from description for cleaner display
        if category and description.startswith(f"{category}: "):
            description = description[len(f"{category}: "):]

        result.append({
            "name": pi["name"],
            "posting_date": pi["posting_date"],
            "amount": pi["grand_total"],
            "description": description,
            "category": category,
            "account": first_item.get("expense_account", ""),
            "project": pi.get("project", ""),
            "supplier": pi.get("supplier", ""),
            "supplier_name": pi.get("supplier_name", ""),
            "status": status,
            "docstatus": docstatus,
            "submitted_by": pi.get("owner", ""),
            "staff": pi.get("custom_expense_staff", ""),
            "receipt_url": file_map.get(pi["name"]),
            "note": _expense_note(pi.get("remarks"), category),
            "rejected_reason": reasons.get(pi["name"]),
            "confidential": bool(pi.get("custom_confidential")),
        })

    return result


class ConfidentialRequest(BaseModel):
    confidential: bool


@router.post("/expense/{pi_name}/confidential", dependencies=[Depends(require_roles(*FINANCE))])
def set_expense_confidential(pi_name: str, body: ConfidentialRequest, request: Request):
    """Finance marks an expense confidential (hidden from non-Finance) or clears it.

    The field is allow_on_submit, so this works on Draft and Submitted invoices.
    Existing receipts become private too; clearing the flag leaves them private.
    """
    user = request.state.user
    client = ERPNextClient()
    _get_pi_or_404(client, pi_name, user, "confidential", request)
    value = 1 if body.confidential else 0
    client._post("/api/method/frappe.client.set_value", {
        "doctype": "Purchase Invoice", "name": pi_name,
        "fieldname": "custom_confidential", "value": value,
    })
    log.info("expense_confidential_set", user=user, pi=pi_name, value=value)
    if body.confidential:
        # After the flag, so a receipt uploaded meanwhile is already private.
        try:
            converted = _make_receipts_private(client, pi_name)
        except Exception as e:
            log.error("expense_receipts_private_failed", user=user, pi=pi_name, error=str(e), exc_info=True)
            raise HTTPException(status_code=502, detail="Marked confidential, but its bill photo is still public. Please tick it again.")
        log.info("expense_receipts_made_private", user=user, pi=pi_name, files=converted)
    return {"name": pi_name, "confidential": bool(value)}


@router.get("/expense/descriptions", dependencies=[Depends(require_roles(*FINANCE))])
def expense_descriptions():
    """Return a {PI name: {description, staff, note, rejected_reason}} map for Draft/Submitted expenses.

    Both fields need server-side resolution the frontend's parent-only list
    query can't do:
      - description lives on the PI's first line item (item_name), a child table.
      - staff (custom_expense_staff) is an Employee link; resolve it to a name.
        The PI `owner` is always the API user, so it is not a useful author.
    Fetch description + staff in one parent-list query (backtick JOIN, deduped to
    the first item per PI), then resolve employee names in one batch query.
    """
    client = ERPNextClient()

    rows = client._get("/api/resource/Purchase Invoice", params={
        "fields": json.dumps([
            "name",
            "custom_expense_staff",
            "remarks",
            "docstatus",
            "custom_rejected",
            "`tabPurchase Invoice Item`.idx",
            "`tabPurchase Invoice Item`.item_name",
            "`tabPurchase Invoice Item`.expense_account",
        ]),
        "filters": json.dumps([["docstatus", "in", [0, 1]]]),
        "limit_page_length": 0,
    }).get("data", [])

    # Resolve employee ids -> display names in one batch query.
    emps = client._get("/api/resource/Employee", params={
        "fields": json.dumps(["name", "employee_name"]),
        "limit_page_length": 0,
    }).get("data", [])
    emp_names = {e["name"]: (e.get("employee_name") or e["name"]) for e in emps}

    # Keep the lowest-idx (first) item per PI — matches list_expenses semantics.
    first: dict[str, dict] = {}
    for row in rows:
        name = row.get("name")
        if not name:
            continue
        idx = row.get("idx") or 999
        if name not in first or idx < (first[name].get("idx") or 999):
            first[name] = row

    reasons = reason_if_rejected(client, list(first.values()))

    result: dict[str, dict] = {}
    for name, row in first.items():
        description = row.get("item_name") or ""
        category = row.get("expense_account") or ""
        # Strip category prefix for cleaner display (mirrors list_expenses).
        if category and description.startswith(f"{category}: "):
            description = description[len(f"{category}: "):]
        staff_id = row.get("custom_expense_staff") or ""
        result[name] = {
            "description": description,
            "staff": emp_names.get(staff_id, staff_id) if staff_id else "",
            "note": _expense_note(row.get("remarks"), category),
            "rejected_reason": reasons.get(name),
        }

    log.info("expense_descriptions", pi_count=len(result))
    return result


# /expense/wedding-with-receipt (AddExpensePage) always sends the caller's own
# id, so naming someone else there is an edge case reserved for Finance/the
# wedding manager. /expense/wedding (ProjectDetailPage) is used by the whole
# wedding team to log an expense for any teammate on that wedding, so its
# override is the same PLANNER ∪ FINANCE group as the route's own gate.
RECEIPT_STAFF_OVERRIDE_ROLES = FINANCE + WEDDING_MANAGER


def _require_finance_to_mark_confidential(request: Request, req: WeddingExpenseRequest) -> None:
    """Same rule as POST /expense/{pi}/confidential: refuse rather than silently save it visible."""
    if req.confidential and not has_roles(request, FINANCE):
        log.warning("expense_confidential_denied", user=get_current_user(request), project=req.project)
        raise HTTPException(status_code=403, detail="Only Finance can mark an expense confidential")


@router.post("/expense/wedding-with-receipt")
async def create_wedding_expense_with_receipt(
    request: Request,
    response: Response,
    project: str = Form(""),
    date: str = Form(...),
    description: str = Form(...),
    amount: float = Form(...),
    category: str = Form(...),
    supplier: str = Form("Company Expense"),
    staff: str = Form(""),
    note: str = Form(""),
    receipt: UploadFile | None = File(None),
    confidential: Annotated[bool, Form()] = False,
):
    """Create a Draft PI and attach receipt in one atomic request.

    Gated by LOGIN only (no route-level role check): AddExpensePage is open to
    every non-ESS-only staff member logging their own receipt, and the result
    is a Draft that Finance still has to approve. `staff` is always resolved
    from the session — defaulting to the caller's own Employee even when
    omitted — so the expense can never land unattributed or attributed to
    someone else without FINANCE/WEDDING_MANAGER.
    """
    from fastapi import Form as _  # noqa — already imported above

    bind_correlation_id(request, response)
    if len(note.strip()) > 1000:
        raise HTTPException(status_code=400, detail="Note must be 1000 characters or fewer")
    req = WeddingExpenseRequest(
        project=project or None, date=date, description=description,
        amount=amount, category=category, supplier=supplier,
        staff=staff or None, note=note, confidential=confidential,
    )
    _require_finance_to_mark_confidential(request, req)
    req.staff = resolve_employee(request, req.staff, override_roles=RECEIPT_STAFF_OVERRIDE_ROLES)
    if req.project:
        # Staff without a planner/finance/expense-manager role may only log against their own weddings.
        require_assigned_unless_privileged(request, req.project, employee=req.staff)
    # Reuse existing logic (shared core — not the gated route handler)
    result = _create_wedding_expense_core(req, auto_approve=has_roles(request, DIRECTOR))

    # Attach receipt if provided. The expense is already saved, so an upload failure
    # must not fail the request; it is reported as receipt_attached=false instead.
    if receipt and not receipt.size:
        # An empty upload (e.g. a failed camera capture) is not a receipt
        result["receipt_attached"] = False
        log.warning("receipt_attach_failed", pi=result.get("name"), error="empty file")
    elif receipt and result.get("name"):
        result["receipt_attached"] = True
        try:
            file_data = await receipt.read()
            client = ERPNextClient()
            original = receipt.filename or "receipt.jpg"
            file_data, filename = await asyncio.to_thread(to_browser_image, file_data, original)
            if filename != original:
                log.info("receipt_converted", pi=result["name"], original=original, converted=filename)
            client.upload_file(
                file_data=file_data,
                filename=filename,
                doctype="Purchase Invoice",
                docname=result["name"],
                is_private=req.confidential,  # public files open without a login
            )
            log.info("receipt_attached", pi=result["name"])
        except Exception as e:
            result["receipt_attached"] = False
            log.warning("receipt_attach_failed", pi=result["name"], error=str(e), exc_info=True)

    return result


@router.post("/expense/wedding", dependencies=[Depends(require_roles(*PLANNER_OR_FINANCE))])
def create_wedding_expense(req: WeddingExpenseRequest, request: Request):
    """Create a Draft Purchase Invoice for a wedding expense (pending approval).

    `staff` defaults to the caller's own Employee; naming a teammate is open
    to anyone who can reach this route (PLANNER or FINANCE) — the wedding
    team routinely logs expenses for each other, Finance still approves.
    """
    _require_finance_to_mark_confidential(request, req)
    if req.staff:
        req.staff = resolve_employee(request, req.staff, override_roles=PLANNER_OR_FINANCE)
    return _create_wedding_expense_core(req, auto_approve=has_roles(request, DIRECTOR))


def _create_wedding_expense_core(req: WeddingExpenseRequest, auto_approve: bool = False) -> dict:
    """Shared by /expense/wedding and /expense/wedding-with-receipt — no auth here,
    callers are already gated.

    `auto_approve` (the caller is the Director) skips Pending: the draft is submitted
    and marked paid straight away, exactly as the Approve button would.
    """
    client = ERPNextClient()

    if req.amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be greater than 0")

    amount = round(req.amount)

    # Accept either a full account name ("Di chuyển - MWP") or a legacy label ("Taxi")
    if req.category.endswith(" - MWP"):
        expense_account = req.category
    else:
        expense_account = CATEGORY_TO_ACCOUNT.get(req.category, DEFAULT_EXPENSE_ACCOUNT)
    item_name = req.description or "Expense"

    pi_values = {
        "supplier": req.supplier,
        "posting_date": req.date,
        "set_posting_time": 1,
        "company": COMPANY,
        "update_stock": 0,
        "remarks": req.note or "",
        "items": [{
            "item_code": "EXPENSE-ITEM",
            "item_name": item_name,
            "description": item_name,
            "expense_account": expense_account,
            "qty": 1,
            "rate": amount,
        }],
    }
    if req.project:
        pi_values["project"] = req.project
        pi_values["items"][0]["project"] = req.project
    if req.staff:
        pi_values["custom_expense_staff"] = req.staff
    if req.confidential:
        pi_values["custom_confidential"] = 1

    try:
        pi_resp = client._post("/api/resource/Purchase Invoice", pi_values)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to create expense: {e}")

    pi_name = pi_resp.get("data", {}).get("name")
    if not pi_name:
        raise HTTPException(status_code=500, detail="Purchase Invoice created but name not returned")

    log.info("wedding_expense_created", pi=pi_name, project=req.project, amount=amount, has_note=bool(req.note), confidential=req.confidential)

    status = "Pending"
    if auto_approve:
        try:
            full_pi = client._get(f"/api/resource/Purchase Invoice/{pi_name}").get("data", {})
            client._post("/api/method/frappe.client.submit", {"doc": full_pi})
            status = "Approved"
            _mark_pi_paid(client, pi_name)
            log.info("expense_auto_approved", pi=pi_name)
        except Exception as e:
            # The expense is saved either way; a failed submit leaves it Pending for Finance.
            detail = e.detail if isinstance(e, HTTPException) else str(e)
            log.error("expense_auto_approve_failed", pi=pi_name, status=status, error=detail, exc_info=True)

    if status == "Pending":
        # Notify Finance Managers (fire-and-forget)
        _notify_finance_managers(client, pi_name, amount, req.project, req.description or req.category)

    return {"name": pi_name, "status": status}


@router.post("/expense/{pi_name}/approve", dependencies=[Depends(require_roles(*FINANCE))])
def approve_expense(pi_name: str):
    """Approve (submit) a Draft Purchase Invoice."""
    client = ERPNextClient()

    pi = client._get(f"/api/resource/Purchase Invoice/{pi_name}").get("data", {})
    if not pi:
        raise HTTPException(status_code=404, detail="Purchase Invoice not found")
    if pi.get("docstatus") != 0:
        raise HTTPException(status_code=400, detail="Only Draft expenses can be approved")
    if pi.get("custom_rejected"):
        # A stale page can still offer Approve on a draft that was rejected meanwhile.
        log.warning("expense_approve_blocked_rejected", pi=pi_name)
        raise HTTPException(status_code=400, detail="This expense was rejected; ask the submitter to edit and resubmit")

    try:
        client._post("/api/method/frappe.client.submit", {"doc": pi})
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to approve expense: {e}")

    _mark_pi_paid(client, pi_name)

    log.info("expense_approved", pi=pi_name)
    return {"success": True}


@router.post("/expense/approve-all", dependencies=[Depends(require_roles(*FINANCE))])
def approve_all_expenses(project: str):
    """Approve all pending (Draft, non-rejected) Purchase Invoices for a project."""
    client = ERPNextClient()

    pis = client._get("/api/resource/Purchase Invoice", params={
        "filters": json.dumps([
            ["docstatus", "=", 0],
            ["project", "=", project],
            ["custom_rejected", "=", 0],
        ]),
        "fields": json.dumps(["name"]),
        "limit_page_length": 0,
    }).get("data", [])

    approved = []
    failed = []
    for pi_ref in pis:
        pi_name = pi_ref["name"]
        try:
            pi = client._get(f"/api/resource/Purchase Invoice/{pi_name}").get("data", {})
            client._post("/api/method/frappe.client.submit", {"doc": pi})
            try:
                _mark_pi_paid(client, pi_name)
            except HTTPException as pay_err:
                failed.append({"name": pi_name, "error": pay_err.detail})
                continue
            approved.append(pi_name)
        except Exception as e:
            failed.append({"name": pi_name, "error": str(e)})

    log.info("expenses_approve_all", project=project, approved=len(approved), failed=len(failed))
    return {"approved": len(approved), "failed": len(failed), "details": failed}


class RejectExpenseRequest(BaseModel):
    reason: str | None = Field(None, max_length=500)  # required by the endpoint (400 when blank)

    @field_validator("reason", mode="before")
    @classmethod
    def _strip_reason(cls, v):
        return v.strip() or None if isinstance(v, str) else v


@router.post("/expense/{pi_name}/reject", dependencies=[Depends(require_roles(*FINANCE))])
def reject_expense(pi_name: str, req: RejectExpenseRequest | None = None):
    """Reject a Draft Purchase Invoice (marks as rejected, keeps visible).

    A reason is required; it is kept as a Comment on the invoice so the submitter can see why.
    Rejecting an already rejected expense is a no-op, so a retry or double click adds no second Comment.
    """
    reason = req.reason if req else None
    if not reason:
        raise HTTPException(status_code=400, detail="A reason is required to reject an expense")
    client = ERPNextClient()

    pi = client._get(f"/api/resource/Purchase Invoice/{pi_name}").get("data", {})
    if not pi:
        raise HTTPException(status_code=404, detail="Purchase Invoice not found")
    if pi.get("docstatus") != 0:
        raise HTTPException(status_code=400, detail="Only Draft expenses can be rejected")
    if pi.get("custom_rejected"):
        log.info("expense_reject_already_rejected", pi=pi_name)
        return {"success": True}

    try:
        client._put(f"/api/resource/Purchase Invoice/{pi_name}", {"custom_rejected": 1})
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to reject expense: {e}")

    try:
        add_rejection_comment(client, pi_name, reason)
    except Exception as e:
        # The expense is already rejected, so the flag stays; a retry would now be a no-op.
        log.error("expense_rejection_comment_failed", pi=pi_name, error=str(e), exc_info=True)
        raise HTTPException(status_code=502, detail="Expense rejected, but the reason could not be saved.")

    log.info("expense_rejected", pi=pi_name)
    return {"success": True}


class EditExpenseRequest(BaseModel):
    amount: float
    description: str | None = None
    date: str | None = None       # YYYY-MM-DD
    account: str | None = None    # expense account
    staff: str | None = None      # Employee ID
    note: str | None = Field(None, max_length=1000)  # None = keep, "" = clear

    @field_validator("note", mode="before")
    @classmethod
    def _strip_note(cls, v):
        return v.strip() if isinstance(v, str) else v


@router.put("/expense/{pi_name}", dependencies=[Depends(require_roles(*PLANNER_OR_FINANCE))])
def edit_expense(pi_name: str, req: EditExpenseRequest, request: Request):
    """Edit a Draft (pending or rejected) expense in place; a rejected one goes back to Pending. Submitted/paid are refused with 409."""
    client = ERPNextClient()

    if req.amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be greater than 0")

    pi = _get_pi_or_404(client, pi_name, request.state.user, "edit", request)
    if not pi:
        raise HTTPException(status_code=404, detail="Purchase Invoice not found")

    old_items = pi.get("items", [])
    first_item = old_items[0] if old_items else {}
    docstatus = pi.get("docstatus", 0)

    if docstatus != 0:
        # Editing used to delete and re-create an approved PI, losing its receipts and paid state.
        log.warning("expense_edit_blocked", pi=pi_name, docstatus=docstatus)
        raise HTTPException(
            status_code=409,
            detail=f"{'Paid' if pi.get('status') == 'Paid' else 'Approved'} expenses can't be edited — reject or cancel it and add a new one",
        )

    posting_date = req.date or pi.get("posting_date")
    description = req.description if req.description is not None else (first_item.get("item_name") or "Expense")
    expense_account = req.account or first_item.get("expense_account", DEFAULT_EXPENSE_ACCOUNT)
    amount = round(req.amount)
    staff = req.staff if req.staff is not None else pi.get("custom_expense_staff", "")

    # Update in place (preserves creation date and document name). A None note keeps the raw
    # remarks untouched (it may be a migration audit link or legacy text).
    update_values: dict = {
        "posting_date": posting_date,
        "set_posting_time": 1,
        "custom_expense_staff": staff,
        # Editing a rejected expense puts it back in Finance's queue; the old reason stays in history only.
        **({"custom_rejected": 0} if pi.get("custom_rejected") else {}),
        **({"remarks": req.note} if req.note is not None else {}),
        "items": [{
            "name": first_item.get("name"),
            "item_code": "EXPENSE-ITEM",
            "item_name": description,
            "description": description,
            "expense_account": expense_account,
            "qty": 1,
            "rate": amount,
            "project": pi.get("project", ""),
        }],
    }
    try:
        client._put(f"/api/resource/Purchase Invoice/{pi_name}", update_values)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to update expense: {e}")
    log.info("expense_edited_inplace", pi=pi_name, amount=amount, note_changed=req.note is not None, reopened=bool(pi.get("custom_rejected")))
    return {"success": True, "name": pi_name}


@router.delete("/expense/{pi_name}", dependencies=[Depends(require_roles(*PLANNER_OR_FINANCE))])
def delete_expense(pi_name: str, request: Request):
    """Delete a Purchase Invoice (Draft: just delete; Submitted: cancel first).

    Non-FINANCE callers (plain PLANNER) may only delete Draft (pending) expenses —
    an already-approved/submitted expense requires FINANCE.
    """
    client = ERPNextClient()

    pi = _get_pi_or_404(client, pi_name, request.state.user, "delete_expense", request)
    if not pi:
        raise HTTPException(status_code=404, detail="Purchase Invoice not found")

    docstatus = pi.get("docstatus", 0)

    if docstatus != 0 and not has_roles(request, FINANCE):
        raise HTTPException(status_code=403, detail="Only Finance can delete an approved expense")

    if docstatus == 1:
        # Submitted — cancel, then clean up ledger entries
        _cancel(client, "Purchase Invoice", pi_name)
        _delete_gl_entries(client, pi_name)
        _delete_payment_ledger_entries(client, pi_name)

    try:
        client._delete(f"/api/resource/Purchase Invoice/{pi_name}")
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to delete expense: {e}")

    log.info("expense_deleted", pi=pi_name, was_submitted=(docstatus == 1))
    return {"success": True}
