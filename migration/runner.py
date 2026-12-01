import json, os, tempfile
from pathlib import Path

# Old phases (v001–v039) removed — their setup is baked into the DB dump.
# New phases start fresh from here.
ORDERED_PHASES = [
    "v041_wedding_vendors",
    "v042_vendor_budget_fields",
    "v043_vendor_custom_fields",
    "v044_update_notification_scripts",
    "v045_company_expense_supplier",
    "v046_invoice_category_field",
    "v047_convert_je_expenses_to_pi",
    "v048_expense_rejected_field",
    "v049_update_notification_action_script",
    "v050_expense_staff_field",
    "v051_wedding_expense_category_flag",
    "v052_sales_commission_fields",
    "v053_fix_server_script_allowlist",
    "v054_pit_backend_setup",
    "v055_sales_commission_to_fixed",
    "v056_project_service_wedding_type",
    "v057_company_insurance_contribution",
    "v058_rename_casual_leave_to_annual",
    "v059_notification_action_attendance_request",
    "v060_notification_pending_status",
    "v061_income_tax_account",
    "v062_employee_probation_field",
    "v063_employee_pit_method",
    "v064_proration_salary_component",
    "v065_server_script_probation_pit",
    "v066_unlimited_sick_leave",
    "v067_ensure_annual_leave_allocations",
    "v068_probation_skip_bhxh",
    "v069_salary_component_accounts",
    "v070_meraki_review_outcome_fields",
    "v071_meraki_review_criterion_doctype",
    "v072_meraki_review_criterion_seed",
    "v073_leave_allocation_db_update",
    "v074_relieving_date_allowlist",
    "v075_create_approved_leave_script",
    "v076_pay_unpaid_purchase_invoices",
    "v077_finish_unpaid_pi_backfill",
    "v078_venue_extended_model",
    "v079_venue_gallery_fields",
    "v080_project_planner_auto_share",
    "v081_employee_probation_end_date",
    "v082_probation_end_date_allowlist",
    "v083_attendance_request_status_fields",
    "v084_wfh_decision_notifications",
    "v085_notification_action_wfh_status",
    "v086_disable_custom_leave_submit_notification",
    "v087_set_all_leave_approvers_xuanhoang",
    "v088_leave_submit_notify_hr",
    "v089_project_ignore_employee_user_permissions",
    "v090_probation_auto_clear",
    "v091_ensure_lead_sources",
    "v092_wedding_event_model",
    "v093_restrict_salary_slip_employee_read",
    "v094_employee_field_permissions",
    "v095_guard_api_server_scripts",
    "v097_fix_employee_name_overwrite",
    "v098_notification_type_filter",
    "v099_wedding_expense_manager_role",
    "v100_expense_category_cleanup",
    "v101_leave_calendar_webhooks",
    "v102_bhxh_skip_early_leavers",
    "v103_bonus_not_prorated",
    "v104_supplier_vendor_contact_fields",
    "v105_holiday_list_2027",
    "v106_probation_clear_skip_blank_end",
]

SKIP_PHASES = set()  # phases that should never auto-run


def get_state_file() -> Path:
    return Path(os.getenv("STATE_FILE", "migration_state.json"))


def load_state(state_file: Path) -> list:
    if not state_file.exists():
        return []
    with open(state_file) as f:
        return json.load(f).get("applied", [])


def save_state(state_file: Path, applied: list) -> None:
    """Atomic write — temp file then rename."""
    fd, tmp = tempfile.mkstemp(dir=state_file.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump({"applied": applied}, f, indent=2)
        Path(tmp).rename(state_file)
    except Exception:
        Path(tmp).unlink(missing_ok=True)
        raise


def run_pending(client) -> int:
    try:
        from migration.phases import (
            v041_wedding_vendors, v042_vendor_budget_fields, v043_vendor_custom_fields,
            v044_update_notification_scripts, v045_company_expense_supplier,
            v046_invoice_category_field, v047_convert_je_expenses_to_pi,
            v048_expense_rejected_field,
            v049_update_notification_action_script,
            v050_expense_staff_field,
            v051_wedding_expense_category_flag,
            v052_sales_commission_fields,
            v053_fix_server_script_allowlist,
            v054_pit_backend_setup,
            v055_sales_commission_to_fixed,
            v056_project_service_wedding_type,
            v057_company_insurance_contribution,
            v058_rename_casual_leave_to_annual,
            v059_notification_action_attendance_request,
            v060_notification_pending_status,
            v061_income_tax_account,
            v062_employee_probation_field,
            v063_employee_pit_method,
            v064_proration_salary_component,
            v065_server_script_probation_pit,
            v066_unlimited_sick_leave,
            v067_ensure_annual_leave_allocations,
            v068_probation_skip_bhxh,
            v069_salary_component_accounts,
            v070_meraki_review_outcome_fields,
            v071_meraki_review_criterion_doctype,
            v072_meraki_review_criterion_seed,
            v073_leave_allocation_db_update,
            v074_relieving_date_allowlist,
            v075_create_approved_leave_script,
            v076_pay_unpaid_purchase_invoices,
            v077_finish_unpaid_pi_backfill,
            v078_venue_extended_model,
            v079_venue_gallery_fields,
            v080_project_planner_auto_share,
            v081_employee_probation_end_date,
            v082_probation_end_date_allowlist,
            v083_attendance_request_status_fields,
            v084_wfh_decision_notifications,
            v085_notification_action_wfh_status,
            v086_disable_custom_leave_submit_notification,
            v087_set_all_leave_approvers_xuanhoang,
            v088_leave_submit_notify_hr,
            v089_project_ignore_employee_user_permissions,
            v090_probation_auto_clear,
            v091_ensure_lead_sources,
            v092_wedding_event_model,
            v093_restrict_salary_slip_employee_read,
            v094_employee_field_permissions,
            v095_guard_api_server_scripts,
            v097_fix_employee_name_overwrite,
            v098_notification_type_filter,
            v099_wedding_expense_manager_role,
            v100_expense_category_cleanup,
            v101_leave_calendar_webhooks,
            v102_bhxh_skip_early_leavers,
            v103_bonus_not_prorated,
            v104_supplier_vendor_contact_fields,
            v105_holiday_list_2027,
            v106_probation_clear_skip_blank_end,
        )
    except ModuleNotFoundError:
        from phases import (
            v041_wedding_vendors, v042_vendor_budget_fields, v043_vendor_custom_fields,
            v044_update_notification_scripts, v045_company_expense_supplier,
            v046_invoice_category_field, v047_convert_je_expenses_to_pi,
            v048_expense_rejected_field,
            v049_update_notification_action_script,
            v050_expense_staff_field,
            v051_wedding_expense_category_flag,
            v052_sales_commission_fields,
            v053_fix_server_script_allowlist,
            v054_pit_backend_setup,
            v055_sales_commission_to_fixed,
            v056_project_service_wedding_type,
            v057_company_insurance_contribution,
            v058_rename_casual_leave_to_annual,
            v059_notification_action_attendance_request,
            v060_notification_pending_status,
            v061_income_tax_account,
            v062_employee_probation_field,
            v063_employee_pit_method,
            v064_proration_salary_component,
            v065_server_script_probation_pit,
            v066_unlimited_sick_leave,
            v067_ensure_annual_leave_allocations,
            v068_probation_skip_bhxh,
            v069_salary_component_accounts,
            v070_meraki_review_outcome_fields,
            v071_meraki_review_criterion_doctype,
            v072_meraki_review_criterion_seed,
            v073_leave_allocation_db_update,
            v074_relieving_date_allowlist,
            v075_create_approved_leave_script,
            v076_pay_unpaid_purchase_invoices,
            v077_finish_unpaid_pi_backfill,
            v078_venue_extended_model,
            v079_venue_gallery_fields,
            v080_project_planner_auto_share,
            v081_employee_probation_end_date,
            v082_probation_end_date_allowlist,
            v083_attendance_request_status_fields,
            v084_wfh_decision_notifications,
            v085_notification_action_wfh_status,
            v086_disable_custom_leave_submit_notification,
            v087_set_all_leave_approvers_xuanhoang,
            v088_leave_submit_notify_hr,
            v089_project_ignore_employee_user_permissions,
            v090_probation_auto_clear,
            v091_ensure_lead_sources,
            v092_wedding_event_model,
            v093_restrict_salary_slip_employee_read,
            v094_employee_field_permissions,
            v095_guard_api_server_scripts,
            v097_fix_employee_name_overwrite,
            v098_notification_type_filter,
            v099_wedding_expense_manager_role,
            v100_expense_category_cleanup,
            v101_leave_calendar_webhooks,
            v102_bhxh_skip_early_leavers,
            v103_bonus_not_prorated,
            v104_supplier_vendor_contact_fields,
            v105_holiday_list_2027,
            v106_probation_clear_skip_blank_end,
        )

    phase_fns = {
        "v041_wedding_vendors": v041_wedding_vendors.run,
        "v042_vendor_budget_fields": v042_vendor_budget_fields.run,
        "v043_vendor_custom_fields": v043_vendor_custom_fields.run,
        "v044_update_notification_scripts": v044_update_notification_scripts.run,
        "v045_company_expense_supplier": v045_company_expense_supplier.run,
        "v046_invoice_category_field": v046_invoice_category_field.run,
        "v047_convert_je_expenses_to_pi": v047_convert_je_expenses_to_pi.run,
        "v048_expense_rejected_field": v048_expense_rejected_field.run,
        "v049_update_notification_action_script": v049_update_notification_action_script.run,
        "v050_expense_staff_field": v050_expense_staff_field.run,
        "v051_wedding_expense_category_flag": v051_wedding_expense_category_flag.run,
        "v052_sales_commission_fields": v052_sales_commission_fields.run,
        "v053_fix_server_script_allowlist": v053_fix_server_script_allowlist.run,
        "v054_pit_backend_setup": v054_pit_backend_setup.run,
        "v055_sales_commission_to_fixed": v055_sales_commission_to_fixed.run,
        "v056_project_service_wedding_type": v056_project_service_wedding_type.run,
        "v057_company_insurance_contribution": v057_company_insurance_contribution.run,
        "v058_rename_casual_leave_to_annual": v058_rename_casual_leave_to_annual.run,
        "v059_notification_action_attendance_request": v059_notification_action_attendance_request.run,
        "v060_notification_pending_status": v060_notification_pending_status.run,
        "v061_income_tax_account": v061_income_tax_account.run,
        "v062_employee_probation_field": v062_employee_probation_field.run,
        "v063_employee_pit_method": v063_employee_pit_method.run,
        "v064_proration_salary_component": v064_proration_salary_component.run,
        "v065_server_script_probation_pit": v065_server_script_probation_pit.run,
        "v066_unlimited_sick_leave": v066_unlimited_sick_leave.run,
        "v067_ensure_annual_leave_allocations": v067_ensure_annual_leave_allocations.run,
        "v068_probation_skip_bhxh": v068_probation_skip_bhxh.run,
        "v069_salary_component_accounts": v069_salary_component_accounts.run,
        "v070_meraki_review_outcome_fields": v070_meraki_review_outcome_fields.run,
        "v071_meraki_review_criterion_doctype": v071_meraki_review_criterion_doctype.run,
        "v072_meraki_review_criterion_seed": v072_meraki_review_criterion_seed.run,
        "v073_leave_allocation_db_update": v073_leave_allocation_db_update.run,
        "v074_relieving_date_allowlist": v074_relieving_date_allowlist.run,
        "v075_create_approved_leave_script": v075_create_approved_leave_script.run,
        "v076_pay_unpaid_purchase_invoices": v076_pay_unpaid_purchase_invoices.run,
        "v077_finish_unpaid_pi_backfill": v077_finish_unpaid_pi_backfill.run,
        "v078_venue_extended_model": v078_venue_extended_model.run,
        "v079_venue_gallery_fields": v079_venue_gallery_fields.run,
        "v080_project_planner_auto_share": v080_project_planner_auto_share.run,
        "v081_employee_probation_end_date": v081_employee_probation_end_date.run,
        "v082_probation_end_date_allowlist": v082_probation_end_date_allowlist.run,
        "v083_attendance_request_status_fields": v083_attendance_request_status_fields.run,
        "v084_wfh_decision_notifications": v084_wfh_decision_notifications.run,
        "v085_notification_action_wfh_status": v085_notification_action_wfh_status.run,
        "v086_disable_custom_leave_submit_notification": v086_disable_custom_leave_submit_notification.run,
        "v087_set_all_leave_approvers_xuanhoang": v087_set_all_leave_approvers_xuanhoang.run,
        "v088_leave_submit_notify_hr": v088_leave_submit_notify_hr.run,
        "v089_project_ignore_employee_user_permissions": v089_project_ignore_employee_user_permissions.run,
        "v090_probation_auto_clear": v090_probation_auto_clear.run,
        "v091_ensure_lead_sources": v091_ensure_lead_sources.run,
        "v092_wedding_event_model": v092_wedding_event_model.run,
        "v093_restrict_salary_slip_employee_read": v093_restrict_salary_slip_employee_read.run,
        "v094_employee_field_permissions": v094_employee_field_permissions.run,
        "v095_guard_api_server_scripts": v095_guard_api_server_scripts.run,
        "v097_fix_employee_name_overwrite": v097_fix_employee_name_overwrite.run,
        "v098_notification_type_filter": v098_notification_type_filter.run,
        "v099_wedding_expense_manager_role": v099_wedding_expense_manager_role.run,
        "v100_expense_category_cleanup": v100_expense_category_cleanup.run,
        "v101_leave_calendar_webhooks": v101_leave_calendar_webhooks.run,
        "v102_bhxh_skip_early_leavers": v102_bhxh_skip_early_leavers.run,
        "v103_bonus_not_prorated": v103_bonus_not_prorated.run,
        "v104_supplier_vendor_contact_fields": v104_supplier_vendor_contact_fields.run,
        "v105_holiday_list_2027": v105_holiday_list_2027.run,
        "v106_probation_clear_skip_blank_end": v106_probation_clear_skip_blank_end.run,
    }

    state_file = get_state_file()
    applied = load_state(state_file)
    applied_set = set(applied)
    pending = [p for p in ORDERED_PHASES if p not in applied_set and p not in SKIP_PHASES]

    if not pending:
        print("✓ All seed migrations already applied.")
        return 0

    for phase in pending:
        print(f"Applying: {phase}")
        phase_fns[phase](client)
        applied.append(phase)
        save_state(state_file, applied)   # saved after EACH phase (crash-safe)
        print(f"✓ {phase} done")

    return len(pending)
