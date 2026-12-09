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
