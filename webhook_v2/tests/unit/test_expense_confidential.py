"""Confidential expenses are hidden from non-Finance callers and only Finance can toggle them (MWP-138)."""

import json
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from webhook_v2.routers import expenses

CONF_FILTER = ["custom_confidential", "=", 0]
PI = {"name": "PI-1", "supplier": "S", "supplier_name": "S", "posting_date": "2026-01-01", "grand_total": 100,
      "project": "PROJ-1", "docstatus": 1, "owner": "api", "custom_confidential": 1}


def _list(roles: set[str]):
    client = MagicMock()
    sent = {}

    def get(endpoint, params=None):
        if endpoint == "/api/resource/Purchase Invoice":
            sent["filters"] = params["filters"]
            return {"data": [PI]}
        return {"data": {"items": []}}

    client._get.side_effect = get
    with patch.object(expenses, "has_roles", side_effect=lambda r, wanted: bool(roles & set(wanted))), \
         patch.object(expenses, "ERPNextClient", return_value=client), \
         patch.object(expenses, "reason_if_rejected", return_value={}):
        rows = expenses.list_expenses(MagicMock(), project="PROJ-1")
    return rows, sent["filters"]


def test_planner_list_excludes_confidential_rows_at_source():
    _, filters = _list({"Projects User"})
    assert CONF_FILTER in json.loads(filters)


def test_finance_list_has_no_filter_and_rows_carry_flag():
    rows, filters = _list({"Accounts Manager"})
    assert CONF_FILTER not in json.loads(filters)
    assert rows[0]["confidential"] is True


def _toggle():
    client = MagicMock()
    request = MagicMock()
    request.state.user = "fin@example.com"
    with patch.object(expenses, "ERPNextClient", return_value=client):
        out = expenses.set_expense_confidential("PI-1", expenses.ConfidentialRequest(confidential=True), request)
    return client, out


def test_toggle_sets_value_via_set_value():
    client, out = _toggle()
    client._post.assert_called_once_with("/api/method/frappe.client.set_value", {
        "doctype": "Purchase Invoice", "name": "PI-1", "fieldname": "custom_confidential", "value": 1})
    assert out == {"name": "PI-1", "confidential": True}


def test_toggle_route_is_finance_gated():
    """The route's dependency rejects non-Finance with 403 (real require_roles, mocked role lookup)."""
    route = next(r for r in expenses.router.routes if getattr(r, "path", "") == "/expense/{pi_name}/confidential")
    dep = route.dependant.dependencies[0].call
    request = MagicMock()
    with patch("webhook_v2.auth.get_current_user", return_value="u@example.com"), \
         patch("webhook_v2.auth._get_user_roles", return_value={"Projects User"}):
        with pytest.raises(HTTPException) as e:
            dep(request)
    assert e.value.status_code == 403
    with patch("webhook_v2.auth.get_current_user", return_value="u@example.com"), \
         patch("webhook_v2.auth._get_user_roles", return_value={"Accounts Manager"}):
        dep(request)  # no raise


# --- per-PI routes: a confidential PI is a 404 for non-Finance, whatever the route (MWP-138) ---

CONF_PI = {"name": "PI-1", "project": "PROJ-1", "docstatus": 0, "custom_confidential": 1, "items": [{"item_name": "x"}]}


async def _empty_read():
    return b""


@pytest.mark.parametrize("route", ["attach", "delete_receipt", "edit", "delete"])
def test_non_finance_gets_404_on_confidential_pi(route):
    client = MagicMock()
    client._get.return_value = {"data": dict(CONF_PI)}
    request = MagicMock()
    request.state.user = "u@example.com"
    calls = {
        "attach": lambda: __import__("asyncio").run(expenses.attach_receipt("PI-1", request, file=MagicMock(read=_empty_read))),
        "delete_receipt": lambda: expenses.delete_receipt("PI-1", request),
        "edit": lambda: expenses.edit_expense("PI-1", expenses.EditExpenseRequest(amount=5), request),
        "delete": lambda: expenses.delete_expense("PI-1", request),
    }
    with patch.object(expenses, "ERPNextClient", return_value=client), \
         patch.object(expenses, "has_roles", return_value=False):
        with pytest.raises(HTTPException) as e:
            calls[route]()
    assert (e.value.status_code, e.value.detail) == (404, "Purchase Invoice not found")
    client._delete.assert_not_called()
    client._put.assert_not_called()


def test_finance_passes_the_confidential_check():
    client = MagicMock()
    client._get.return_value = {"data": dict(CONF_PI)}
    request = MagicMock()
    with patch.object(expenses, "has_roles", return_value=True):
        assert expenses._get_pi_or_404(client, "PI-1", "fin@example.com", "edit", request)["name"] == "PI-1"
    # and a non-confidential PI is untouched for planners
    client._get.return_value = {"data": {**CONF_PI, "custom_confidential": 0}}
    with patch.object(expenses, "has_roles", return_value=False):
        assert expenses._get_pi_or_404(client, "PI-1", "u@example.com", "edit", request)["name"] == "PI-1"


# --- marking confidential while adding an expense: Finance only ---

def _add(route, roles, confidential):
    """Post through the real request parsing; returns (response, ERPNext client)."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    client = MagicMock()
    client._post.return_value = {"data": {"name": "PI-1"}}
    client._get.return_value = {"data": {"name": "PI-1"}}
    app = FastAPI()
    app.include_router(expenses.router)
    body = {"date": "2026-12-31", "description": "x", "amount": 45000000, "category": "Lương CTV (Tax Free) - MWP"}
    if confidential is not None:
        body["confidential"] = confidential
    with patch.object(expenses, "ERPNextClient", return_value=client), \
         patch.object(expenses, "resolve_employee", return_value="HR-EMP-1"), \
         patch("webhook_v2.auth.get_current_user", return_value="u@example.com"), \
         patch.object(expenses, "get_current_user", return_value="u@example.com"), \
         patch("webhook_v2.auth._get_user_roles", return_value=roles), \
         patch.object(expenses, "_mark_pi_paid"), patch.object(expenses, "_notify_finance_managers"):
        http = TestClient(app)
        res = http.post(route, json=body) if route == "/expense/wedding" else http.post(route, data=body)
    return res, client


ADD_ROUTES = pytest.mark.parametrize("route", ["/expense/wedding-with-receipt", "/expense/wedding"])


@ADD_ROUTES
@pytest.mark.parametrize("roles", [{"Accounts User"}, {"Accounts Manager"}, {"System Manager"}])
def test_finance_can_add_a_confidential_expense(route, roles):
    """Set in the insert itself, so the expense is never briefly visible."""
    res, client = _add(route, roles, True)
    assert res.status_code == 200, res.text
    endpoint, values = client._post.call_args_list[0].args
    assert endpoint == "/api/resource/Purchase Invoice" and values["custom_confidential"] == 1


@ADD_ROUTES
@pytest.mark.parametrize("roles", [{"Projects User"}, {"Sales Manager"}])
def test_non_finance_cannot_add_a_confidential_expense(route, roles):
    res, client = _add(route, roles, True)
    assert res.status_code == 403
    client._post.assert_not_called()


@ADD_ROUTES
@pytest.mark.parametrize("confidential", [False, None])
def test_planner_can_still_add_a_normal_expense(route, confidential):
    res, client = _add(route, {"Projects User"}, confidential)
    assert res.status_code == 200, res.text
    assert "custom_confidential" not in client._post.call_args_list[0].args[1]


# --- a confidential expense's receipt must be a private file (public ones open without a login) ---

def _receipt():
    import io
    from fastapi import UploadFile
    return UploadFile(file=io.BytesIO(b"x"), filename="bill.jpg", size=1)


@pytest.mark.parametrize("confidential", [True, False])
def test_receipt_privacy_follows_the_flag(confidential):
    import asyncio
    client = MagicMock()
    client._get.return_value = {"data": {**CONF_PI, "custom_confidential": int(confidential)}}
    client.upload_file.return_value = {"message": {"file_url": "/x", "name": "F1"}}
    request = MagicMock()
    request.headers = {}
    with patch.object(expenses, "ERPNextClient", return_value=client), \
         patch.object(expenses, "has_roles", return_value=True), \
         patch.object(expenses, "resolve_employee", return_value="HR-EMP-1"), \
         patch.object(expenses, "_create_wedding_expense_core", return_value={"name": "PI-1", "status": "Approved"}), \
         patch.object(expenses, "to_browser_image", return_value=(b"x", "bill.jpg")):
        asyncio.run(expenses.create_wedding_expense_with_receipt(
            request, MagicMock(headers={}), project="", date="2026-12-31", description="d", amount=1.0,
            category="Khác - MWP", supplier="S", staff="", note="", receipt=_receipt(), confidential=confidential))
        asyncio.run(expenses.attach_receipt("PI-1", request, file=_receipt(), replace=False, is_private=False))
    assert [c.kwargs["is_private"] for c in client.upload_file.call_args_list] == [confidential, confidential]


def _set_confidential(value, files=("F1", "F2"), put_error=None):
    client = MagicMock()
    client._get.side_effect = lambda url, params=None: {"data": [{"name": f} for f in files] if url == "/api/resource/File" else dict(CONF_PI)}
    client._put.side_effect = put_error
    with patch.object(expenses, "ERPNextClient", return_value=client), patch.object(expenses, "has_roles", return_value=True):
        try:
            return client, expenses.set_expense_confidential("PI-1", expenses.ConfidentialRequest(confidential=value), MagicMock())
        except HTTPException as e:
            return client, e


def test_marking_confidential_makes_existing_receipts_private():
    client, out = _set_confidential(True)
    assert out["confidential"] is True
    assert [c.args for c in client._put.call_args_list] == [
        ("/api/resource/File/F1", {"is_private": 1}), ("/api/resource/File/F2", {"is_private": 1})]


def test_failed_receipt_conversion_is_reported_and_flag_stays_set():
    client, out = _set_confidential(True, put_error=RuntimeError("disk"))
    assert out.status_code == 502
    client._post.assert_called_once()


def test_clearing_the_flag_does_not_publish_receipts():
    client, _ = _set_confidential(False)
    client._put.assert_not_called()


@pytest.mark.parametrize("confidential", [True, False])
def test_quick_expense_flag(confidential):
    client = MagicMock()
    client._post.return_value = {"data": {"name": "PI-1"}}
    with patch.object(expenses, "ERPNextClient", return_value=client), patch.object(expenses, "_mark_pi_paid"):
        expenses.create_quick_expense(expenses.QuickExpenseRequest(
            date="2026-12-31", description="x", amount=1, account="Khác - MWP", confidential=confidential))
    assert ("custom_confidential" in client._post.call_args_list[0].args[1]) is confidential
