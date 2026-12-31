"""Budget ranges and long answers must not stop a website enquiry becoming a Lead (MWP-35)."""

import asyncio
from unittest.mock import MagicMock, patch

import pytest

from webhook_v2.routers import inquiry


def _lead_sent_to_erpnext(**answers) -> dict:
    client = MagicMock()
    client._post.return_value = {"data": {"name": "CRM-LEAD-1"}}
    form = inquiry.WebsiteInquiryForm(firstName="A", lastName="B", email="a@example.com", **answers)
    with patch.object(inquiry, "ERPNextClient", return_value=client), \
         patch.object(inquiry.settings, "website_inquiry_secret", "s"):
        result = asyncio.run(inquiry.create_website_inquiry(form, x_inquiry_secret="s"))
    assert result == {"success": True, "lead": "CRM-LEAD-1"}
    return client._post.call_args.args[1]


@pytest.mark.parametrize("budget", ["550,000,000-630,000,000 vnd", "40,000 USD", "Not sure yet"])
def test_budget_is_stored_only_as_typed(budget):
    lead = _lead_sent_to_erpnext(budget=budget)
    assert lead["custom_budget_raw"] == budget
    # A number parsed from a range overflows the Currency column and loses the whole lead.
    assert "custom_estimated_budget" not in lead


@pytest.mark.parametrize("answer, field", [
    ("budget", "custom_budget_raw"),
    ("venue", "custom_wedding_venue"),
    ("location", "custom_current_location"),
    ("partnerName", "custom_partner_name"),
])
def test_long_answers_are_cut_to_the_field_and_kept_whole_in_the_notes(answer, field):
    text = "x" * 200
    lead = _lead_sent_to_erpnext(**{answer: text})
    assert lead[field] == "x" * 140
    assert text in lead["notes"][0]["note"]


def test_phone_erpnext_accepts_is_stored():
    assert _lead_sent_to_erpnext(phone="+1 (416) 555-1234")["mobile_no"] == "+1 (416) 555-1234"


@pytest.mark.parametrize("phone", ["0901234567 / 0907654321", "zalo 0901234567"])
def test_phone_erpnext_would_reject_goes_to_the_notes_only(phone):
    lead = _lead_sent_to_erpnext(phone=phone)
    assert "mobile_no" not in lead
    assert phone in lead["notes"][0]["note"]
