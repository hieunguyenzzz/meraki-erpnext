# webhook_v2

Business-logic backend for Meraki Wedding Planner. The React app calls it at `/inquiry-api/`, the public enquiry forms create Leads through it, and it writes to ERPNext. The container is called `email-processor-v2` for historical reasons; it does not process emails.

```
webhook_v2/
├── main.py        # FastAPI app and router registration
├── auth.py        # Login by default, role gates, public route allowlist
├── config.py      # Pydantic settings (env vars)
├── scheduler.py   # APScheduler: marks past weddings as Completed every 6 hours
├── core/          # Structured logging
├── routers/       # One file per area
├── services/      # ERPNext client, Google Calendar, payroll PDF, bill reading, ...
└── tests/
```

```bash
# Tests, from the repository root
python -m pytest webhook_v2/tests

# Run
docker compose -f docker-compose.yml -f docker-compose.local.yml up email-processor-v2 --build -d
```
