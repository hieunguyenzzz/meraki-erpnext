from webhook_v2.routers.payroll import _commission_amount

NET = 100_000_000


def _emp(**kw):
    return {
        "custom_lead_commission_pct": 2,
        "custom_support_commission_pct": 1,
        "custom_assistant_commission_pct": 0.5,
        **kw,
    }


def test_fixed_lead_hcm():
    emp = _emp(custom_fixed_lead_hcm=8_000_000, custom_fixed_lead_dest=10_000_000)
    assert _commission_amount(emp, "lead", False, NET, None) == 8_000_000


def test_fixed_lead_dest():
    emp = _emp(custom_fixed_lead_hcm=8_000_000, custom_fixed_lead_dest=10_000_000)
    assert _commission_amount(emp, "lead", True, NET, None) == 10_000_000


def test_fixed_support_and_assistant():
    emp = _emp(
        custom_fixed_support_hcm=2_500_000, custom_fixed_support_dest=2_500_000,
        custom_fixed_assistant_hcm=2_500_000, custom_fixed_assistant_dest=2_500_000,
    )
    for is_dest in (False, True):
        assert _commission_amount(emp, "support", is_dest, NET, None) == 2_500_000
        assert _commission_amount(emp, "assistant", is_dest, NET, None) == 2_500_000


def test_falls_back_to_employee_pct():
    assert _commission_amount(_emp(), "lead", False, NET, None) == 2_000_000
    assert _commission_amount(_emp(custom_fixed_lead_hcm=0), "support", False, NET, 0) == 1_000_000


def test_fallback_for_location_without_fixed_amount():
    emp = _emp(custom_fixed_lead_hcm=8_000_000)
    assert _commission_amount(emp, "lead", True, NET, None) == 2_000_000


def test_falls_back_to_project_pct_override():
    assert _commission_amount(_emp(), "lead", False, NET, 3) == 3_000_000


def test_fixed_wins_over_project_override():
    emp = _emp(custom_fixed_lead_hcm=8_000_000)
    assert _commission_amount(emp, "lead", False, NET, 3) == 8_000_000


def test_fixed_paid_when_net_total_zero():
    emp = _emp(custom_fixed_lead_hcm=8_000_000)
    assert _commission_amount(emp, "lead", False, 0, None) == 8_000_000
    assert _commission_amount(_emp(), "lead", False, 0, None) == 0
