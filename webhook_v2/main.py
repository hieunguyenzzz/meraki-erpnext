"""
FastAPI application: the business-logic backend behind /inquiry-api/.
"""

from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from webhook_v2.auth import require_login
from webhook_v2.core.logging import configure_logging, get_logger
from webhook_v2.scheduler import start_scheduler, stop_scheduler
from webhook_v2.routers.inquiry import router as inquiry_router
from webhook_v2.routers.wedding import router as wedding_router
from webhook_v2.routers.employee import router as employee_router
from webhook_v2.routers.review import router as review_router
from webhook_v2.routers.allowance import router as allowance_router
from webhook_v2.routers.employee_order import router as employee_order_router
from webhook_v2.routers.employee_status import router as employee_status_router
from webhook_v2.routers.payroll import router as payroll_router
from webhook_v2.routers.notification_test import router as notification_test_router
from webhook_v2.routers.wedding_ops import router as wedding_ops_router
from webhook_v2.routers.tasks import router as tasks_router
from webhook_v2.routers.leaves import router as leaves_router
from webhook_v2.routers.wfh import router as wfh_router
from webhook_v2.routers.applicants import router as applicants_router
from webhook_v2.routers.expenses import router as expenses_router
from webhook_v2.routers.financial import router as financial_router
from webhook_v2.routers.holidays import router as holidays_router
from webhook_v2.routers.jobs import router as jobs_router
from webhook_v2.routers.referral import router as referral_router
from webhook_v2.routers.dashboard import router as dashboard_router
from webhook_v2.routers.reports import router as reports_router
from webhook_v2.routers.staff_overview import router as staff_overview_router
from webhook_v2.routers.projects import router as projects_router
from webhook_v2.routers.venues import router as venues_router
from webhook_v2.routers.wedding_events import router as wedding_events_router
from webhook_v2.routers.notifications import router as notifications_router
from webhook_v2.routers.me import router as me_router
from webhook_v2.routers.chats import router as chats_router
from webhook_v2.routers.my_weddings import router as my_weddings_router
from webhook_v2.routers.expense_weddings import router as expense_weddings_router
from webhook_v2.routers.home import router as home_router

log = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup and shutdown events."""
    # Startup
    configure_logging()
    log.info("application_starting")

    start_scheduler()

    yield

    # Shutdown
    stop_scheduler()
    log.info("application_stopped")


app = FastAPI(
    title="Meraki Backend",
    description="Business-logic backend for Meraki Wedding Planner",
    version="2.0.0",
    lifespan=lifespan,
    dependencies=[Depends(require_login)],
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["POST", "GET", "DELETE", "PATCH", "OPTIONS"],
    allow_headers=["*"],
)

app.include_router(inquiry_router)
app.include_router(wedding_router)
app.include_router(employee_router)
app.include_router(review_router)
app.include_router(allowance_router)
app.include_router(employee_order_router)
app.include_router(employee_status_router)
app.include_router(payroll_router)
app.include_router(notification_test_router)
app.include_router(wedding_ops_router)
app.include_router(tasks_router)
app.include_router(leaves_router)
app.include_router(wfh_router)
app.include_router(applicants_router)
app.include_router(expenses_router)
app.include_router(financial_router)
app.include_router(holidays_router)
app.include_router(jobs_router)
app.include_router(referral_router)
app.include_router(dashboard_router)
app.include_router(reports_router)
app.include_router(staff_overview_router)
app.include_router(projects_router)
app.include_router(venues_router)
app.include_router(wedding_events_router)
app.include_router(notifications_router)
app.include_router(me_router)
app.include_router(chats_router)
app.include_router(my_weddings_router)
app.include_router(expense_weddings_router)
app.include_router(home_router)


@app.get("/health")
async def health():
    """Health check endpoint."""
    return {"status": "healthy", "version": "2.0.0"}


# Run with: uvicorn webhook_v2.main:app --host 0.0.0.0 --port 8001
