"""Website enquiries must become Leads whatever the couple types as a budget (MWP-35)."""

import asyncio
from unittest.mock import MagicMock, patch

import pytest

from webhook_v2.routers import inquiry


@pytest.mark.parametrize("budget", ["550,000,000-630,000,000 vnd", "40,000 USD", "Not sure yet"])
def test_budget_is_stored_only_as_typed(budget):
    client = MagicMock()
    client._post.return_value = {"data": {"name": "CRM-LEAD-1"}}
    form = inquiry.WebsiteInquiryForm(firstName="A", lastName="B", email="a@example.com", budget=budget)
    with patch.object(inquiry, "ERPNextClient", return_value=client), \
         patch.object(inquiry.settings, "website_inquiry_secret", "s"):
        result = asyncio.run(inquiry.create_website_inquiry(form, x_inquiry_secret="s"))

    lead = client._post.call_args.args[1]
    assert result == {"success": True, "lead": "CRM-LEAD-1"}
    assert lead["custom_budget_raw"] == budget
    # A number parsed from a range overflows the Currency column and loses the whole lead.
    assert "custom_estimated_budget" not in lead
