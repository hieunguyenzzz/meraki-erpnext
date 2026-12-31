"""
Unified payroll generation endpoint.

POST /generate-payroll — orchestrates: Payroll Entry + Salary Slips + Wedding Allowances + Commissions
"""

import json
from datetime import date, timedelta
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from webhook_v2.services.erpnext import ERPNextClient
from webhook_v2.core.logging import get_logger
from webhook_v2.routers.allowance import _get_rate, _get_project_data
from webhook_v2.auth import require_roles, get_current_user, HR
from webhook_v2.services.payroll_pdf import build_report, render_pdf
from webhook_v2.services.payroll_bonus import drop_bonus_rows, has_submitted_slip, upsert_bonus

log = get_logger(__name__)
router = APIRouter()


class GeneratePayrollRequest(BaseModel):
    start_date: str  # YYYY-MM-DD
    end_date: str    # YYYY-MM-DD


COMMISSION_COMPONENTS = [
    "Lead Planner Commission", "Support Planner Commission", "Assistant Commission",
    "Full Package Commission", "Partial Package Commission",
]

# Vietnam PIT 2026 transitional: new deductions, old 7 brackets
PIT_PERSONAL_DEDUCTION = 15_500_000
PIT_DEPENDENT_DEDUCTION = 6_200_000
PIT_BRACKETS = [
    (10_000_000,  0.05, 0),
    (30_000_000,  0.10, 500_000),
    (60_000_000,  0.20, 3_500_000),
    (100_000_000, 0.30, 9_500_000),
    (float("inf"), 0.35, 14_500_000),
]
PIT_COMPONENT = "Income Tax"
PIT_FLAT_RATE = 0.10
PIT_FLAT_MIN_GROSS = 2_000_000  # below this, flat-rate withholding does not apply
STANDARD_WORKING_DAYS = 22  # Working days/month for salary proration (Mon–Fri, ~22/month)


def _working_days_in_range(start: date, end: date) -> int:
    """Count Mon–Fri days in [start, end] inclusive (no holiday deduction — consistent with STANDARD_WORKING_DAYS)."""
    count, d = 0, start
    while d <= end:
        if d.weekday() < 5:
            count += 1
        d += timedelta(days=1)
    return count


def _effective_pit_method(emp: dict, slip_end: date) -> str:
    """Probation through slip_end forces Flat 10%; otherwise the employee's own method."""
    if emp.get("custom_is_probation"):
        prob_end_str = (emp.get("custom_probation_end_date") or "")[:10]
        if not prob_end_str or date.fromisoformat(prob_end_str) >= slip_end:
            return "Flat 10%"
    return emp.get("custom_pit_method") or ""


def _calc_flat_pit(gross: float) -> int:
    """Flat 10% on gross (no deductions); nothing below the minimum gross."""
    return round(gross * PIT_FLAT_RATE) if gross >= PIT_FLAT_MIN_GROSS else 0


def _calc_pit(gross_pay: float, si_deductions: float, dependents: int) -> int:
    """Calculate monthly PIT using Vietnam progressive brackets."""
    tax_reduction = PIT_PERSONAL_DEDUCTION + dependents * PIT_DEPENDENT_DEDUCTION
    taxable = gross_pay - si_deductions - tax_reduction
    if taxable <= 0:
        return 0
    for limit, rate, qd in PIT_BRACKETS:
        if taxable <= limit:
            return round(taxable * rate - qd)
    limit, rate, qd = PIT_BRACKETS[-1]
    return round(taxable * rate - qd)


def _ensure_salary_structure_assignments(client: ERPNextClient):
    """Create SSA for any active employee who doesn't have one yet (base from ctc)."""
    active_emps = client._get("/api/resource/Employee", params={
        "filters": json.dumps([["status", "=", "Active"]]),
        "fields": json.dumps(["name", "date_of_joining", "ctc"]),
        "limit_page_length": 200,
    }).get("data", [])

    existing_ssas = client._get("/api/resource/Salary Structure Assignment", params={
        "filters": json.dumps([["docstatus", "=", 1]]),
        "fields": json.dumps(["employee"]),
        "limit_page_length": 500,
    }).get("data", [])
    has_ssa = {s["employee"] for s in existing_ssas}

    created = 0
    for emp in active_emps:
        if emp["name"] in has_ssa:
            continue
        try:
            from_date = emp.get("date_of_joining") or "2026-01-01"
            ssa = client._post("/api/resource/Salary Structure Assignment", {
                "employee": emp["name"],
                "salary_structure": "Monthly Salary",
                "from_date": from_date,
                "base": emp.get("ctc") or 0,
                "company": "Meraki Wedding Planner",
            })
            client._post("/api/method/frappe.client.submit", {
                "doc": json.dumps(ssa["data"]),
            })
            created += 1
            log.info("ssa_auto_created", employee=emp["name"])
        except Exception as e:
            log.error("ssa_auto_create_failed", employee=emp["name"], error=str(e))

    if created:
        log.info("ssa_auto_created_total", count=created)


def _cancel_additional_salary_allowances(client: ERPNextClient, start_date: str, end_date: str):
    """Cancel submitted Additional Salary 'Wedding Allowance' records in the period.

    The old /generate-allowances endpoint created these, but the payroll flow now
    computes allowances directly. Submitted Additional Salary records cause ERPNext
    to auto-inject duplicate rows during create_salary_slips.
    """
    ads_records = client._get("/api/resource/Additional Salary", params={
        "filters": json.dumps([
            ["salary_component", "=", "Wedding Allowance"],
            ["docstatus", "=", 1],
            ["payroll_date", "between", [start_date, end_date]],
        ]),
        "fields": json.dumps(["name"]),
        "limit_page_length": 500,
    }).get("data", [])

    for ads in ads_records:
        try:
            client._post("/api/method/frappe.client.cancel", {
                "doctype": "Additional Salary", "name": ads["name"],
            })
            log.info("additional_salary_cancelled", name=ads["name"])
        except Exception as e:
            log.warning("additional_salary_cancel_failed", name=ads["name"], error=str(e))

    if ads_records:
        log.info("additional_salary_cleanup", count=len(ads_records), period=f"{start_date}..{end_date}")


@router.post("/generate-payroll")
async def generate_payroll(request: GeneratePayrollRequest, user: str = Depends(require_roles(*HR))):
    """
    Orchestrate full payroll generation for a period:
    1. Get or create Payroll Entry
    2. Fill employees + create salary slips (only for new PE)
    3. Auto-generate wedding allowances (idempotent)
    4. Recalculate commissions (always fresh)
    """
    client = ERPNextClient()
    start_date = request.start_date
    end_date = request.end_date

    # Step 1: Get or create Payroll Entry
    existing = client._get("/api/resource/Payroll Entry", params={
        "filters": json.dumps([
            ["start_date", "=", start_date],
            ["docstatus", "!=", 2],
        ]),
        "fields": json.dumps(["name", "docstatus"]),
        "limit_page_length": 1,
    }).get("data", [])

    if existing:
        pe_name = existing[0]["name"]
        is_new = False
        log.info("payroll_entry_exists", pe=pe_name)
    else:
        pe_resp = client._post("/api/resource/Payroll Entry", {
            "payroll_frequency": "Monthly",
            "posting_date": end_date,
            "start_date": start_date,
            "end_date": end_date,
            "company": "Meraki Wedding Planner",
            "cost_center": "Main - MWP",
            "payment_account": "Cash - MWP",
            "payroll_payable_account": "Payroll Payable - MWP",
            "exchange_rate": 1,
        })
        pe_name = pe_resp["data"]["name"]
        is_new = True
        log.info("payroll_entry_created", pe=pe_name)

    # Step 1b: Auto-create Salary Structure Assignments for employees missing one
    _ensure_salary_structure_assignments(client)

    # Step 1c: Cancel submitted Additional Salary "Wedding Allowance" records in this period.
    # These were created by the old /generate-allowances endpoint and cause ERPNext to
    # auto-inject duplicate Wedding Allowance rows during create_salary_slips.
    _cancel_additional_salary_allowances(client, start_date, end_date)

    # Step 2: Fill employees + create salary slips
    if is_new:
        # fill_employee_details returns updated doc but does NOT persist; save employees back
        fill_resp = client._post("/api/method/run_doc_method", {
            "dt": "Payroll Entry", "dn": pe_name, "method": "fill_employee_details"
        })
        docs = fill_resp.get("docs", [])
        employees = docs[0].get("employees", []) if docs else []
        if employees:
            # Strip client-only fields that cause validation errors
            clean_employees = [
                {k: v for k, v in emp.items() if not k.startswith("__")}
                for emp in employees
            ]
            client._put(f"/api/resource/Payroll Entry/{pe_name}", {"employees": clean_employees})
            log.info("payroll_employees_saved", pe=pe_name, count=len(clean_employees))
        client._post("/api/method/run_doc_method", {
            "dt": "Payroll Entry", "dn": pe_name, "method": "create_salary_slips"
        })
        log.info("salary_slips_created", pe=pe_name)
    else:
        # Re-generate: delete draft slips, re-fill employees, recreate
        existing_slips = client._get("/api/resource/Salary Slip", params={
            "filters": json.dumps([["payroll_entry", "=", pe_name], ["docstatus", "=", 0]]),
            "fields": json.dumps(["name"]),
            "limit_page_length": 200,
        }).get("data", [])
        for slip in existing_slips:
            try:
                client._delete(f"/api/resource/Salary Slip/{slip['name']}")
            except Exception:
                pass
        # Re-fill employees (same as new flow — fill_employee_details does not persist)
        fill_resp = client._post("/api/method/run_doc_method", {
            "dt": "Payroll Entry", "dn": pe_name, "method": "fill_employee_details"
        })
        docs = fill_resp.get("docs", [])
        employees = docs[0].get("employees", []) if docs else []
        if employees:
            clean_employees = [
                {k: v for k, v in emp.items() if not k.startswith("__")}
                for emp in employees
            ]
            client._put(f"/api/resource/Payroll Entry/{pe_name}", {"employees": clean_employees})
        client._post("/api/method/run_doc_method", {
            "dt": "Payroll Entry", "dn": pe_name, "method": "create_salary_slips"
        })
        log.info("salary_slips_regenerated", pe=pe_name, deleted=len(existing_slips))

    # Step 3: Apply allowances + commissions directly to draft salary slips
    extras_result = _apply_allowances_and_commissions(client, pe_name, start_date, end_date)
    log.info("extras_applied", **extras_result)

    # Final slip count
    slips = client._get("/api/resource/Salary Slip", params={
        "filters": json.dumps([["payroll_entry", "=", pe_name], ["docstatus", "!=", 2]]),
        "fields": json.dumps(["name"]),
        "limit_page_length": 200,
    }).get("data", [])

    return {
        "status": "ok",
        "payroll_entry": pe_name,
        "is_new": is_new,
        "slips_count": len(slips),
        "extras": extras_result,
    }


def _on_probation(emp: dict, on_date: str) -> bool:
    """True if the employee is on probation on on_date (blank end date = until HR un-ticks it)."""
    if not emp.get("custom_is_probation"):
        return False
    end = (emp.get("custom_probation_end_date") or "")[:10]
    return not end or end >= (on_date or "")[:10]


def _commission_amount(emp: dict, role: str, is_dest: bool, net_total: float, proj_pct) -> float:
    """Commission one employee earns for one role on one wedding.

    A fixed amount for the role + wedding location (HCM/destination) replaces
    any percentage, including a per-project override. Otherwise the project
    override wins over the employee's own percentage.
    """
    fixed = float(emp.get(f"custom_fixed_{role}_{'dest' if is_dest else 'hcm'}") or 0)
    if fixed > 0:
        return fixed
    pct = float(proj_pct) if proj_pct is not None and proj_pct > 0 else float(emp.get(f"custom_{role}_commission_pct") or 0)
    return net_total * pct / 100


def _apply_allowances_and_commissions(client: ERPNextClient, pe_name: str, start_date: str, end_date: str, employee: str | None = None) -> dict:
    """Calculate and apply wedding allowances + commissions to all draft salary slips (or one employee's).

    Both are written directly as earning rows on the slip (no Additional Salary docs).
    This is idempotent — old rows are stripped and fresh ones written each time.
    """

    # Fetch submitted SOs with delivery_date in period
    so_data = client._get("/api/resource/Sales Order", params={
        "filters": json.dumps([
            ["delivery_date", "between", [start_date, end_date]],
            ["docstatus", "=", 1],
        ]),
        "fields": json.dumps(["name", "net_total", "custom_commission_base", "delivery_date"]),
        "limit_page_length": 500,
    }).get("data", [])
    so_date_map: dict[str, str] = {so["name"]: so.get("delivery_date") or "" for so in so_data}

    so_net_map: dict[str, float] = {
        so["name"]: so.get("custom_commission_base") or so.get("net_total") or 0
        for so in so_data
    }

    # Fetch projects linked to those SOs
    projects = []
    so_names = list(so_net_map.keys())
    if so_names:
        projects = client._get("/api/resource/Project", params={
            "filters": json.dumps([["sales_order", "in", so_names]]),
            "fields": json.dumps([
                "name", "sales_order",
                "custom_lead_planner", "custom_support_planner",
                "custom_assistant_1", "custom_assistant_2",
                "custom_lead_commission_pct", "custom_support_commission_pct",
                "custom_assistant_commission_pct",
                "custom_sales_person",
            ]),
            "limit_page_length": 500,
        }).get("data", [])

    # Fetch draft salary slips for this PE
    slip_filters = [["payroll_entry", "=", pe_name], ["docstatus", "=", 0]]
    if employee:
        slip_filters.append(["employee", "=", employee])
    draft_slips = client._get("/api/resource/Salary Slip", params={
        "filters": json.dumps(slip_filters),
        "fields": json.dumps(["name", "employee"]),
        "limit_page_length": 200,
    }).get("data", [])

    if not draft_slips:
        return {"applied": 0, "commissions": 0, "allowances": 0}

    # Fetch current SSA base per employee (for syncing Basic Salary)
    employee_ids_for_ssa = list({s["employee"] for s in draft_slips})
    ssa_data = client._get("/api/resource/Salary Structure Assignment", params={
        "filters": json.dumps([["employee", "in", employee_ids_for_ssa], ["docstatus", "=", 1]]),
        "fields": json.dumps(["employee", "base"]),
        "order_by": "from_date desc",
        "limit_page_length": 500,
    }).get("data", [])
    # Keep only the latest SSA per employee
    ssa_base_map: dict[str, float] = {}
    for ssa in ssa_data:
        if ssa["employee"] not in ssa_base_map:
            ssa_base_map[ssa["employee"]] = ssa.get("base") or 0

    # Fetch employee data (commission rates + allowance rates)
    employee_ids = [s["employee"] for s in draft_slips]
    emp_data = client._get("/api/resource/Employee", params={
        "filters": json.dumps([["name", "in", employee_ids]]),
        "fields": json.dumps([
            "name",
            "custom_lead_commission_pct",
            "custom_support_commission_pct",
            "custom_assistant_commission_pct",
            "custom_allowance_hcm_full",
            "custom_allowance_hcm_partial",
            "custom_allowance_dest_full",
            "custom_allowance_dest_partial",
            "custom_full_package_commission_pct",
            "custom_partial_package_commission_pct",
            "custom_fixed_lead_hcm",
            "custom_fixed_lead_dest",
            "custom_fixed_support_hcm",
            "custom_fixed_support_dest",
            "custom_fixed_assistant_hcm",
            "custom_fixed_assistant_dest",
            "custom_number_of_dependents",
            "custom_is_probation",
            "custom_probation_end_date",
            "custom_pit_method",
        ]),
        "limit_page_length": 200,
    }).get("data", [])

    emp_map: dict[str, dict] = {emp["name"]: emp for emp in emp_data}

    # Project + SO detail once per project (wedding location for fixed commission, service type for allowance)
    proj_details: dict[str, dict] = {}
    for proj in projects:
        try:
            proj_details[proj["name"]] = _get_project_data(client, proj["name"])
        except Exception as exc:
            log.error("project_detail_fetch_failed", project=proj["name"], error=str(exc))
            raise HTTPException(
                status_code=502,
                detail=f"Could not load wedding {proj['name']}. Payslips are incomplete (no commissions/allowances/tax) — click Recalculate again.",
            )

    # --- Build commission totals per employee ---
    comm_totals: dict[str, dict[str, float]] = {}

    def add_comm(emp_id: str, role: str, net_total: float, proj: dict, is_dest: bool):
        if not emp_id:
            return
        if emp_id not in comm_totals:
            comm_totals[emp_id] = {"lead": 0.0, "support": 0.0, "assistant": 0.0}
        proj_pct = proj.get(f"custom_{role}_commission_pct")
        comm_totals[emp_id][role] += _commission_amount(
            emp_map.get(emp_id, {}), role, is_dest, net_total, proj_pct
        )

    for proj in projects:
        net_total = so_net_map.get(proj["sales_order"], 0)
        is_dest = "destination" in (proj_details[proj["name"]]["wedding_type"] or "").lower()
        add_comm(proj.get("custom_lead_planner"), "lead", net_total, proj, is_dest)
        add_comm(proj.get("custom_support_planner"), "support", net_total, proj, is_dest)
        add_comm(proj.get("custom_assistant_1"), "assistant", net_total, proj, is_dest)
        add_comm(proj.get("custom_assistant_2"), "assistant", net_total, proj, is_dest)

    # --- Build sales commission totals per employee ---
    # Sales commission is based on booking date, not wedding date
    booking_projects = client._get("/api/resource/Project", params={
        "filters": json.dumps([
            ["custom_booking_date", "between", [start_date, end_date]],
            ["status", "!=", "Cancelled"],
        ]),
        "fields": json.dumps(["name", "custom_sales_person"]),
        "limit_page_length": 500,
    }).get("data", [])

    for proj in booking_projects:
        sales_person = proj.get("custom_sales_person")
        if not sales_person:
            continue
        # Determine service type from project detail
        try:
            proj_detail = _get_project_data(client, proj["name"])
        except Exception:
            continue
        service_type = proj_detail.get("service_type", "")
        is_full = "full" in (service_type or "").lower()

        emp = emp_map.get(sales_person, {})
        if is_full:
            amount = float(emp.get("custom_full_package_commission_pct") or 0)
            key = "full_package"
        else:
            amount = float(emp.get("custom_partial_package_commission_pct") or 0)
            key = "partial_package"

        if amount > 0:
            if sales_person not in comm_totals:
                comm_totals[sales_person] = {"lead": 0.0, "support": 0.0, "assistant": 0.0}
            comm_totals[sales_person][key] = comm_totals[sales_person].get(key, 0.0) + amount

    # --- Build allowance totals per employee ---
    allowance_totals: dict[str, float] = {}

    for proj in projects:
        proj_detail = proj_details[proj["name"]]
        wedding_type = proj_detail["wedding_type"]
        service_type = proj_detail["service_type"]

        for field in ["custom_lead_planner", "custom_support_planner",
                      "custom_assistant_1", "custom_assistant_2"]:
            emp_id = proj.get(field)
            if not emp_id or emp_id not in emp_map:
                continue
            wedding_date = so_date_map.get(proj["sales_order"], "")
            if _on_probation(emp_map[emp_id], wedding_date):
                log.info("allowance_skipped_probation", employee=emp_id, project=proj["name"], wedding_date=wedding_date)
                continue
            rate = _get_rate(emp_map[emp_id], wedding_type, service_type)
            if rate > 0:
                allowance_totals[emp_id] = allowance_totals.get(emp_id, 0.0) + rate

    # --- Write earnings to each draft salary slip ---
    STRIP_COMPONENTS = set(COMMISSION_COMPONENTS + ["Wedding Allowance", "Company Insurance Contribution"])
    STRIP_DEDUCTIONS = {PIT_COMPONENT, "Salary Proration Adj"}
    applied = 0
    employees_with_commission = 0
    employees_with_allowance = 0

    for slip in draft_slips:
        try:
            full_slip = client._get(f"/api/resource/Salary Slip/{slip['name']}").get("data", {})
            current_deductions = full_slip.get("deductions", [])

            # Strip old commission + allowance rows, keep base salary rows
            base_earnings = [
                e for e in full_slip.get("earnings", [])
                if e.get("salary_component") not in STRIP_COMPONENTS
            ]

            # Note: ERPNext always recalculates Basic Salary from default_amount
            # (Salary Structure formula) * payment_days / total_working_days.
            # We cannot override amount or default_amount — ERPNext reverts them on save.
            # So probation and /26 proration are applied as a combined deduction below.
            emp_id = slip["employee"]
            orig_total_wd = full_slip.get("total_working_days") or 22
            orig_payment_days = full_slip.get("payment_days") or orig_total_wd
            is_partial_month = orig_payment_days < orig_total_wd
            emp_record = emp_map.get(emp_id, {})
            current_base = ssa_base_map.get(emp_id, 0)

            new_earnings = list(base_earnings)

            # Add commissions
            has_commission = False
            totals = comm_totals.get(emp_id)
            if totals:
                if totals["lead"] > 0:
                    new_earnings.append({"salary_component": "Lead Planner Commission", "amount": round(totals["lead"])})
                    has_commission = True
                if totals["support"] > 0:
                    new_earnings.append({"salary_component": "Support Planner Commission", "amount": round(totals["support"])})
                    has_commission = True
                if totals["assistant"] > 0:
                    new_earnings.append({"salary_component": "Assistant Commission", "amount": round(totals["assistant"])})
                    has_commission = True
                if totals.get("full_package", 0) > 0:
                    new_earnings.append({"salary_component": "Full Package Commission", "amount": round(totals["full_package"])})
                    has_commission = True
                if totals.get("partial_package", 0) > 0:
                    new_earnings.append({"salary_component": "Partial Package Commission", "amount": round(totals["partial_package"])})
                    has_commission = True

            # Add wedding allowance
            has_allowance = False
            allowance_amt = allowance_totals.get(emp_id, 0)
            if allowance_amt > 0:
                new_earnings.append({"salary_component": "Wedding Allowance", "amount": round(allowance_amt)})
                has_allowance = True

            # If base salary is 0 but employee has insurance deductions,
            # add an earning to offset (company covers employee portion)
            if ssa_base_map.get(emp_id, 0) == 0:
                ins_deductions = sum(
                    d.get("amount", 0) for d in current_deductions
                    if d.get("salary_component", "").startswith(("BHXH", "BHYT", "BHTN"))
                    and "Employer" not in d.get("salary_component", "")
                    and "Payable" not in d.get("salary_component", "")
                )
                if ins_deductions > 0:
                    new_earnings.append({"salary_component": "Company Insurance Contribution", "amount": round(ins_deductions)})

            # Pass 1: Write earnings + strip old PIT (let ERPNext recompute gross_pay)
            is_probation = bool(emp_record.get("custom_is_probation"))
            prob_end_str = (emp_record.get("custom_probation_end_date") or "")[:10]
            new_deductions = [d for d in current_deductions if d.get("salary_component") not in STRIP_DEDUCTIONS]
            client._put(f"/api/resource/Salary Slip/{slip['name']}", {
                "earnings": new_earnings,
                "deductions": new_deductions,
            })

            # Pass 2: Combined salary adjustment deduction.
            # ERPNext sets Basic Salary = ssa_base * payment_days / total_working_days.
            # We need: correct_base * payment_days / 22 (where correct_base depends on probation state).
            # The difference is deducted as "Salary Proration Adj".
            PRORATION_COMPONENT = "Salary Proration Adj"
            slip_start = date.fromisoformat(start_date)
            slip_end = date.fromisoformat(end_date)

            if is_probation and prob_end_str:
                prob_end = date.fromisoformat(prob_end_str)
                if prob_end < slip_start:
                    # Probation already ended before this period
                    correct_base = current_base
                elif prob_end >= slip_end:
                    # Still fully in probation for the entire period
                    correct_base = round(current_base * 0.85)
                else:
                    # Mid-month split: partial probation within this period
                    prob_wd = _working_days_in_range(slip_start, prob_end)
                    post_wd = _working_days_in_range(prob_end + timedelta(days=1), slip_end)
                    correct_base = round(current_base * (0.85 * prob_wd + post_wd) / STANDARD_WORKING_DAYS)
            else:
                correct_base = round(current_base * 0.85) if is_probation else current_base

            if current_base > 0:
                erpnext_amount = current_base * orig_payment_days / orig_total_wd  # what ERPNext calculated
                if is_partial_month:
                    correct_amount = correct_base * orig_payment_days / STANDARD_WORKING_DAYS
                else:
                    correct_amount = correct_base  # full month
                proration_adj = round(erpnext_amount - correct_amount)
            else:
                proration_adj = 0

            updated_slip = client._get(f"/api/resource/Salary Slip/{slip['name']}").get("data", {})

            if proration_adj > 0:
                adj_deductions = [d for d in updated_slip.get("deductions", []) if d.get("salary_component") != PRORATION_COMPONENT]
                adj_deductions.append({"salary_component": PRORATION_COMPONENT, "amount": proration_adj})
                client._put(f"/api/resource/Salary Slip/{slip['name']}", {"deductions": adj_deductions})
                updated_slip = client._get(f"/api/resource/Salary Slip/{slip['name']}").get("data", {})

            # Use effective gross (ERPNext gross minus proration/probation adjustment) for PIT
            erpnext_gross = updated_slip.get("gross_pay", 0)
            gross = erpnext_gross - proration_adj  # effective gross after corrections
            si = sum(
                d.get("amount", 0) for d in updated_slip.get("deductions", [])
                if d.get("salary_component", "").startswith(("BHXH", "BHYT", "BHTN"))
                and "Employer" not in d.get("salary_component", "")
            )
            if _effective_pit_method(emp_record, slip_end) == "Flat 10%":
                pit = _calc_flat_pit(gross)
            else:
                dependents = int(emp_map.get(emp_id, {}).get("custom_number_of_dependents") or 0)
                pit = _calc_pit(gross, si, dependents)

            final_deductions = [d for d in updated_slip.get("deductions", []) if d.get("salary_component") != PIT_COMPONENT]
            if pit > 0:
                final_deductions.append({"salary_component": PIT_COMPONENT, "amount": pit})
            client._put(f"/api/resource/Salary Slip/{slip['name']}", {
                "deductions": final_deductions,
            })
            applied += 1
            if has_commission:
                employees_with_commission += 1
            if has_allowance:
                employees_with_allowance += 1
        except Exception as e:
            log.error("extras_apply_failed", slip=slip["name"], error=str(e))

    return {"applied": applied, "commissions": employees_with_commission, "allowances": employees_with_allowance}


class SubmitPayrollRequest(BaseModel):
    payroll_entry: str


@router.post("/payroll/submit-all")
async def submit_payroll(request: SubmitPayrollRequest, user: str = Depends(require_roles(*HR))):
    """
    Submit all draft Salary Slips for a Payroll Entry + create GL accrual JV.

    Uses ERPNext's native submit_salary_slips method which:
    1. Submits all draft slips
    2. Creates the accrual Journal Entry (Debit: Salary Expense, Credit: Payroll Payable)
    This records salary as a company expense in the GL.
    """
    client = ERPNextClient()
    pe_name = request.payroll_entry

    # Count draft slips before submission
    draft_slips = client._get("/api/resource/Salary Slip", params={
        "filters": json.dumps([["payroll_entry", "=", pe_name], ["docstatus", "=", 0]]),
        "fields": json.dumps(["name"]),
        "limit_page_length": 200,
    }).get("data", [])

    if not draft_slips:
        return {"submitted": 0, "failed": [], "jv_name": None, "message": "No draft slips to submit"}

    # Reset "Failed" status so ERPNext allows re-running submit_salary_slips
    pe_doc_pre = client._get(f"/api/resource/Payroll Entry/{pe_name}").get("data", {})
    if pe_doc_pre.get("salary_slips_submitted") == 0 and pe_doc_pre.get("status") == "Failed":
        client._put(f"/api/resource/Payroll Entry/{pe_name}", {"status": "Draft", "error_message": ""})
        log.info("reset_failed_pe", pe=pe_name)

    # Use ERPNext's native method: submits slips + creates accrual JV in one call.
    try:
        resp = client._post("/api/method/run_doc_method", {
            "dt": "Payroll Entry",
            "dn": pe_name,
            "method": "submit_salary_slips",
        })
    except Exception as e:
        error_msg = str(e)
        log.error("submit_salary_slips_failed", pe=pe_name, error=error_msg)
        return {"submitted": 0, "failed": [error_msg], "jv_name": None}

    # Check if PE ended up in "Failed" state (e.g. missing salary component account)
    pe_after = client._get(f"/api/resource/Payroll Entry/{pe_name}").get("data", {})
    if pe_after.get("status") == "Failed":
        error_msg = (pe_after.get("error_message") or "")[:500]
        if not error_msg:
            # Try Error Log for details
            errors = client._get("/api/resource/Error Log", params={
                "filters": json.dumps([["method", "like", f"%{pe_name}%"]]),
                "fields": json.dumps(["error"]),
                "order_by": "creation desc",
                "limit_page_length": 1,
            }).get("data", [])
            error_msg = errors[0]["error"][:500] if errors else "Unknown error — check ERPNext Error Log"
        log.error("pe_failed_after_submit", pe=pe_name, error=error_msg)
        return {"submitted": 0, "failed": [f"ERPNext submission failed: {error_msg}"], "jv_name": None}

    # Count how many were actually submitted
    submitted_slips = client._get("/api/resource/Salary Slip", params={
        "filters": json.dumps([["payroll_entry", "=", pe_name], ["docstatus", "=", 1]]),
        "fields": json.dumps(["name"]),
        "limit_page_length": 200,
    }).get("data", [])

    # Check if accrual JV was created
    jv_name = None
    pe_doc = client._get(f"/api/resource/Payroll Entry/{pe_name}").get("data", {})
    if pe_doc.get("salary_slips_submitted"):
        # ERPNext stores PE dates in user_remark like "Accrual JE for salaries from X to Y"
        start = pe_doc.get("start_date", "")
        end = pe_doc.get("end_date", "")
        jvs = client._get("/api/resource/Journal Entry", params={
            "filters": json.dumps([
                ["user_remark", "like", f"%{start}%{end}%"],
                ["voucher_type", "=", "Journal Entry"],
                ["docstatus", "=", 1],
            ]),
            "fields": json.dumps(["name"]),
            "limit_page_length": 1,
            "order_by": "creation desc",
        }).get("data", [])
        if jvs:
            jv_name = jvs[0]["name"]

    # Step 2: Create and submit Bank Entry (marks salaries as paid)
    # Accrual JV: Dr Salary Expense → Cr Payroll Payable
    # Bank Entry: Dr Payroll Payable → Cr Cash/Bank
    bank_entry_name = None
    if submitted_slips:
        try:
            bank_resp = client._post("/api/method/run_doc_method", {
                "dt": "Payroll Entry",
                "dn": pe_name,
                "method": "make_bank_entry",
            })
            # make_bank_entry returns a draft JV — extract its name
            bank_jv = bank_resp.get("message")
            if isinstance(bank_jv, dict):
                bank_entry_name = bank_jv.get("name")
            if bank_entry_name:
                # Set required reference fields for Bank Entry, then submit
                pe_doc_final = client._get(f"/api/resource/Payroll Entry/{pe_name}").get("data", {})
                ref_date = pe_doc_final.get("end_date") or end_date
                ref_month = ref_date[:7].replace("-", "")  # e.g. "202603"
                client._put(f"/api/resource/Journal Entry/{bank_entry_name}", {
                    "cheque_no": f"SAL-{ref_month}",
                    "cheque_date": ref_date,
                })
                # Fetch fresh doc then submit to avoid timestamp mismatch
                fresh_jv = client._get(f"/api/resource/Journal Entry/{bank_entry_name}").get("data", {})
                client._post("/api/method/frappe.client.submit", {
                    "doc": json.dumps(fresh_jv),
                })
                log.info("bank_entry_submitted", pe=pe_name, jv=bank_entry_name)
        except Exception as e:
            log.warning("bank_entry_failed", pe=pe_name, error=str(e))

    log.info("payroll_submitted", pe=pe_name, submitted=len(submitted_slips), jv=jv_name, bank_entry=bank_entry_name)
    return {
        "submitted": len(submitted_slips),
        "failed": [],
        "jv_name": jv_name,
        "bank_entry": bank_entry_name,
    }


# Employee SI rate constants (Vietnam)
_SI_EMPLOYEE_PCT = 10.5  # BHXH 8% + BHYT 1.5% + BHTN 1%
_SI_EMPLOYER_PCT = 21.5  # BHXH 17.5% + BHYT 3% + BHTN 1%


_EMPLOYEE_INFO_FIELDS = [
    "name", "first_name", "last_name", "employee_name",
    "custom_number_of_dependents", "custom_is_probation", "custom_pit_method",
    "custom_probation_end_date",
]


def _build_emp_info_map(employees: list[dict]) -> dict[str, dict]:
    """Build display name / dependents / probation / PIT method info per employee."""
    emp_info: dict[str, dict] = {}
    for emp in employees:
        display = [emp.get("last_name"), emp.get("first_name")]
        display = " ".join(p for p in display if p)
        if not display or (emp.get("employee_name") or "").startswith("HR-EMP-"):
            display = display or emp.get("employee_name") or emp["name"]
        emp_info[emp["name"]] = {
            "display_name": display,
            "dependents": int(emp.get("custom_number_of_dependents") or 0),
            "is_probation": bool(emp.get("custom_is_probation")),
            "emp": emp,
        }
    return emp_info


def _enrich_slip(full_slip: dict, emp_info: dict) -> dict:
    """Enrich a full Salary Slip doc with pre-computed payroll fields.

    Shared by /payroll/slips (HR, any PE) and /payroll/my-slips (staff self-service).
    """
    emp_id = full_slip.get("employee", "")
    info = emp_info.get(emp_id, {"display_name": emp_id, "dependents": 0, "is_probation": False, "emp": {}})
    slip_end = date.fromisoformat(str(full_slip.get("end_date"))[:10])
    pit_method = _effective_pit_method(info["emp"], slip_end)

    earnings = full_slip.get("earnings", [])
    deductions = full_slip.get("deductions", [])

    # Compute SI total (employee portion)
    si_total = sum(
        d.get("amount", 0) for d in deductions
        if d.get("salary_component", "").startswith(("BHXH", "BHYT", "BHTN"))
        and "Employer" not in d.get("salary_component", "")
    )

    # Employer BHXH = employee SI * (21.5 / 10.5)
    employer_bhxh = round(si_total / _SI_EMPLOYEE_PCT * _SI_EMPLOYER_PCT) if si_total > 0 else 0

    # Proration/probation adjustment (deducted from ERPNext gross)
    proration_adj = sum(
        d.get("amount", 0) for d in deductions
        if d.get("salary_component") == "Salary Proration Adj"
    )

    # Tax computations — use effective gross (after proration/probation correction)
    gross = full_slip.get("gross_pay", 0) - proration_adj
    dependents = info["dependents"]
    if pit_method == "Flat 10%":
        tax_reduction = 0
        taxable_income = gross  # flat 10% on gross, no deductions
    else:
        tax_reduction = PIT_PERSONAL_DEDUCTION + dependents * PIT_DEPENDENT_DEDUCTION
        taxable_income = gross - si_total - tax_reduction

    return {
        "name": full_slip.get("name"),
        "employee": emp_id,
        "employee_name": full_slip.get("employee_name", ""),
        "employee_display_name": info["display_name"],
        "designation": full_slip.get("designation") or "",
        "payment_days": full_slip.get("payment_days") or 0,
        "dependents": dependents,
        "gross_pay": gross,
        "total_deduction": full_slip.get("total_deduction", 0),
        "net_pay": full_slip.get("net_pay", 0),
        "posting_date": full_slip.get("posting_date"),
        "docstatus": full_slip.get("docstatus", 0),
        "modified": full_slip.get("modified"),
        "earnings": [{"salary_component": e.get("salary_component"), "amount": e.get("amount", 0)} for e in earnings],
        "deductions": [{"salary_component": d.get("salary_component"), "amount": d.get("amount", 0)} for d in deductions],
        # Pre-computed fields
        "si_employee": si_total,
        "employer_bhxh": employer_bhxh,
        "tax_reduction": tax_reduction,
        "taxable_income": taxable_income,
        "is_probation": info["is_probation"],
        "pit_method": pit_method,
    }


def _fetch_enriched_slips(client: ERPNextClient, pe_name: str) -> list[dict]:
    """Enriched slips of a Payroll Entry, sorted by display name."""
    # 1. Fetch basic slip list
    slips = client._get("/api/resource/Salary Slip", params={
        "filters": json.dumps([["payroll_entry", "=", pe_name], ["docstatus", "!=", 2]]),
        "fields": json.dumps(["name", "employee"]),
        "limit_page_length": 200,
    }).get("data", [])

    if not slips:
        return []

    # 2. Batch-fetch employee data (dependents, names)
    emp_ids = list({s["employee"] for s in slips})
    employees = client._get("/api/resource/Employee", params={
        "filters": json.dumps([["name", "in", emp_ids]]),
        "fields": json.dumps(_EMPLOYEE_INFO_FIELDS),
        "limit_page_length": 200,
    }).get("data", [])

    emp_info = _build_emp_info_map(employees)

    # 3. Fetch each slip's full doc (earnings + deductions) and enrich
    result = [
        _enrich_slip(client._get(f"/api/resource/Salary Slip/{slip['name']}").get("data", {}), emp_info)
        for slip in slips
    ]

    # Sort by display name
    result.sort(key=lambda s: s["employee_display_name"])
    return result


@router.get("/payroll/slips")
def get_payroll_slips(pe_name: str = Query(..., description="Payroll Entry name"), user: str = Depends(require_roles(*HR))):
    """
    Return enriched salary slips for a Payroll Entry.

    Each slip includes earnings/deductions child tables plus pre-computed fields:
    - employee_display_name, dependents
    - employer_bhxh, tax_reduction, taxable_income
    Eliminates N+1 fetches and frontend business logic.
    """
    return {"data": _fetch_enriched_slips(ERPNextClient(), pe_name)}


class SetBonusRequest(BaseModel):
    pe_name: str
    employee: str
    amount: float = Field(ge=0)


@router.post("/payroll/bonus")
def set_payroll_bonus(request: SetBonusRequest, user: str = Depends(require_roles(*HR))):
    """Set (or clear with 0) one employee's manual Bonus for a Payroll Entry's month, then recompute their draft slip."""
    client = ERPNextClient()
    ctx = {"pe": request.pe_name, "employee": request.employee, "amount": request.amount, "user": user}

    pe = client._get(f"/api/resource/Payroll Entry/{request.pe_name}").get("data", {})
    slips = client._get("/api/resource/Salary Slip", params={
        "filters": json.dumps([
            ["payroll_entry", "=", request.pe_name], ["employee", "=", request.employee], ["docstatus", "!=", 2],
        ]),
        "fields": json.dumps(["name", "docstatus"]),
        "limit_page_length": 10,
    }).get("data", [])
    if not slips:
        log.warning("bonus_no_slip", **ctx)
        raise HTTPException(404, "No salary slip for this employee in this payroll entry")
    if has_submitted_slip(slips):
        log.warning("bonus_slip_submitted", **ctx)
        raise HTTPException(409, "Salary slip is already submitted; bonus can no longer be changed")

    start_date, end_date = str(pe["start_date"])[:10], str(pe["end_date"])[:10]
    log.info("bonus_set_start", **ctx)
    upsert_bonus(client, request.employee, request.amount, start_date, end_date)

    # Re-save so ERPNext re-pulls Additional Salary (dropping a stale Bonus row), then recompute gross/PIT/net.
    for slip in slips:
        full = client._get(f"/api/resource/Salary Slip/{slip['name']}").get("data", {})
        client._put(f"/api/resource/Salary Slip/{slip['name']}", {"earnings": drop_bonus_rows(full.get("earnings", []))})
    result = _apply_allowances_and_commissions(client, request.pe_name, start_date, end_date, employee=request.employee)
    if not result["applied"]:
        log.error("bonus_recompute_failed", **ctx)
        raise HTTPException(500, "Bonus saved but the salary slip could not be recalculated; re-run Recalculate")
    log.info("bonus_set_done", **ctx)

    emp_ids = [request.employee]
    emp_info = _build_emp_info_map(client._get("/api/resource/Employee", params={
        "filters": json.dumps([["name", "in", emp_ids]]),
        "fields": json.dumps(_EMPLOYEE_INFO_FIELDS),
    }).get("data", []))
    return {"data": [
        _enrich_slip(client._get(f"/api/resource/Salary Slip/{s['name']}").get("data", {}), emp_info) for s in slips
    ]}


@router.get("/payroll/slips/pdf")
def get_payroll_slips_pdf(pe_name: str = Query(..., description="Payroll Entry name"), user: str = Depends(require_roles(*HR))):
    """Monthly payroll summary PDF (Vietnamese) for a Payroll Entry; same slips and numbers as /payroll/slips."""
    client = ERPNextClient()
    log.info("payroll_pdf_requested", pe=pe_name, user=user)
    slips = _fetch_enriched_slips(client, pe_name)
    if not slips:
        log.warning("payroll_pdf_no_slips", pe=pe_name, user=user)
        raise HTTPException(status_code=404, detail="No salary slips for this payroll entry")
    month = client._get(f"/api/resource/Payroll Entry/{pe_name}").get("data", {}).get("start_date", "")[:7]
    report = build_report(slips, month)
    pdf = render_pdf(report)
    log.info("payroll_pdf_generated", pe=pe_name, month=month, rows=len(report["rows"]), draft=report["is_draft"], bytes=len(pdf), user=user)
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="bang-luong-{month}.pdf"'})


_EMPTY_MY_SLIPS = {
    "employee": None,
    "commission_components": COMMISSION_COMPONENTS,
    "data": [],
}


def _to_staff_view(slip: dict) -> None:
    """Reduce an enriched slip to what staff may see, in place.

    - Employer-side insurance lines and employer_bhxh are dropped. They are flagged
      do_not_include_in_total in ERPNext, so gross_pay / total_deduction / net_pay
      already exclude them.
    - Employee BHXH/BHYT/BHTN deductions collapse into one "Social Insurance (10.5%)"
      line at the position of the first of them (omitted when the sum is 0).
    - An "Income Tax" deduction line is always present (amount 0 when the slip has none).
    - total_deduction is rebuilt from the lines kept, excluding "Salary Proration Adj".
    """
    slip["earnings"] = [e for e in slip["earnings"] if "Employer" not in (e["salary_component"] or "")]
    deductions = [d for d in slip["deductions"] if "Employer" not in (d["salary_component"] or "")]
    is_si = lambda d: (d["salary_component"] or "").startswith(("BHXH", "BHYT", "BHTN"))
    si_total = sum(d["amount"] for d in deductions if is_si(d))
    first_si = next((i for i, d in enumerate(deductions) if is_si(d)), None)
    collapsed = [d for d in deductions if not is_si(d)]
    if first_si is not None and si_total:
        pos = sum(1 for d in deductions[:first_si] if not is_si(d))
        collapsed.insert(pos, {"salary_component": "Social Insurance (10.5%)", "amount": si_total})
    if not any(d["salary_component"] == "Income Tax" for d in collapsed):
        collapsed.append({"salary_component": "Income Tax", "amount": 0})
    slip["deductions"] = collapsed
    # gross_pay is already net of "Salary Proration Adj" (ERPNext books it as a deduction), so the
    # staff total leaves it out: gross_pay - total_deduction == net_pay.
    slip["total_deduction"] = sum(d["amount"] for d in collapsed if d["salary_component"] != "Salary Proration Adj")
    slip.pop("employer_bhxh", None)


@router.get("/payroll/my-slips")
def get_my_payroll_slips(user: str = Depends(get_current_user)):
    """
    Return the calling user's own submitted salary slips — nobody else's.

    Identity comes only from the `sid` session cookie (via get_current_user);
    this endpoint intentionally accepts no employee/user parameter so a staff
    member cannot request another employee's payslips by changing a query param.
    """
    client = ERPNextClient()

    employees = client._get("/api/resource/Employee", params={
        "filters": json.dumps([["user_id", "=", user]]),
        "fields": json.dumps(_EMPLOYEE_INFO_FIELDS),
        "limit_page_length": 5,
    }).get("data", [])

    if not employees:
        log.info("my_slips_no_employee", user=user)
        return _EMPTY_MY_SLIPS

    if len(employees) > 1:
        log.warning("my_slips_multiple_employees", user=user, count=len(employees))
        return _EMPTY_MY_SLIPS

    emp_id = employees[0]["name"]
    emp_info = _build_emp_info_map(employees)

    slips = client._get("/api/resource/Salary Slip", params={
        "filters": json.dumps([["employee", "=", emp_id], ["docstatus", "=", 1]]),
        "fields": json.dumps(["name"]),
        "order_by": "start_date desc",
        "limit_page_length": 500,
    }).get("data", [])

    result = []
    for slip in slips:
        full = client._get(f"/api/resource/Salary Slip/{slip['name']}").get("data", {})
        # Defence in depth: never return a slip that isn't this employee's.
        if full.get("employee") != emp_id:
            log.warning("my_slips_employee_mismatch", user=user, employee=emp_id, slip=slip["name"])
            continue
        enriched = _enrich_slip(full, emp_info)
        enriched["start_date"] = full.get("start_date")
        enriched["end_date"] = full.get("end_date")
        enriched["payroll_entry"] = full.get("payroll_entry")
        _to_staff_view(enriched)
        result.append(enriched)

    log.info("my_slips_fetched", user=user, employee=emp_id, count=len(result))

    return {
        "employee": {"name": emp_id, "display_name": emp_info[emp_id]["display_name"]},
        "commission_components": COMMISSION_COMPONENTS,
        "data": result,
    }
