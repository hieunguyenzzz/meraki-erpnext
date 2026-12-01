from webhook_v2.routers.payroll import _on_probation


def _emp(prob, end=None):
    return {"custom_is_probation": prob, "custom_probation_end_date": end}


def test_not_on_probation():
    assert _on_probation(_emp(0), "2026-11-26") is False


def test_probation_without_end_date():
    assert _on_probation(_emp(1), "2026-11-26") is True


def test_probation_ending_on_or_after_wedding():
    assert _on_probation(_emp(1, "2026-11-26"), "2026-11-26") is True
    assert _on_probation(_emp(1, "2026-12-31"), "2026-11-26") is True


def test_probation_ended_before_wedding():
    assert _on_probation(_emp(1, "2026-11-25"), "2026-11-26") is False
