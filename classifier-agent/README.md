# Classifier Agent

Reads expense bill photos with Google Gemini, for the "Read bill to fill in" button on the Add Expense page.
It used to classify emails too; that was removed, and only the service name stayed.

Called by `webhook_v2` (`POST /expense/scan-bill` → `services/classifier_client.py`). Internal only.

| Endpoint | Purpose |
|----------|---------|
| `GET /health` | Health check with version and model info |
| `POST /extract-bill-image` | Amount, date, description, currency and category from a photo (base64) |

| Variable | Default | Description |
|----------|---------|-------------|
| `GEMINI_API_KEY` | (required) | Google Gemini API key |
| `GEMINI_MODEL` | `gemini-2.0-flash` | Gemini model to use |
| `LOG_LEVEL` | `INFO` | Logging level |
| `JSON_LOGS` | `true` | JSON logs (false for coloured dev output) |
