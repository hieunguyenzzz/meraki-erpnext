"""
ERPNext API client.
"""

import json
import time
from urllib.parse import urlparse

import requests
from typing import Any

from webhook_v2.config import settings
from webhook_v2.core.logging import get_logger

log = get_logger(__name__)


def _extract_erp_message(response) -> str:
    """Extract human-readable message from an ERPNext 4xx/5xx response."""
    try:
        body = response.json()
    except Exception:
        return response.text[:300]
    raw = body.get("_server_messages", "")
    if raw:
        try:
            msgs = json.loads(raw)
            if msgs and isinstance(msgs, list):
                first = msgs[0]
                if isinstance(first, dict):
                    return first.get("message", "") or first.get("msg", "")
                if isinstance(first, str):
                    # May be a message object encoded as string or a raw traceback
                    try:
                        obj = json.loads(first)
                        if isinstance(obj, dict):
                            return obj.get("message", "") or obj.get("msg", "")
                    except Exception:
                        pass
                    # Last non-empty line is the actual error
                    lines = [l.strip() for l in first.splitlines() if l.strip()]
                    if lines:
                        return lines[-1]
        except Exception:
            pass
    if body.get("message"):
        return body["message"]
    exc = body.get("exc", "")
    if exc:
        lines = [l.strip() for l in exc.splitlines() if l.strip()]
        if lines:
            return lines[-1]
    return response.text[:300]


# Retry settings for intermittent 401 errors
MAX_RETRIES = 3
RETRY_DELAY = 0.5  # seconds


class ERPNextClient:
    """Client for ERPNext API operations."""

    def __init__(
        self,
        url: str | None = None,
        api_key: str | None = None,
        api_secret: str | None = None,
    ):
        self.url = (url or settings.erpnext_url).rstrip("/")
        self.api_key = api_key or settings.erpnext_api_key
        self.api_secret = api_secret or settings.erpnext_api_secret
        self.timeout = 30

    @property
    def _site_name(self) -> str:
        """Extract site name from URL or use configured default."""
        if hasattr(settings, 'erpnext_site_name') and settings.erpnext_site_name:
            return settings.erpnext_site_name
        # Extract hostname from URL (e.g., "http://backend:8000" -> use default)
        parsed = urlparse(self.url)
        hostname = parsed.hostname or ""
        # If connecting to internal service name, use the actual site name
        if hostname in ("backend", "meraki-backend", "localhost", "127.0.0.1"):
            return "erp.merakiwp.com"  # Default for internal connections
        return hostname or "erp.merakiwp.com"

    @property
    def _auth_headers(self) -> dict[str, str]:
        """Headers for all requests.

        Includes auth and site name headers required when connecting
        directly to backend (bypassing nginx).
        """
        site_name = self._site_name
        return {
            "Authorization": f"token {self.api_key}:{self.api_secret}",
            "X-Frappe-Site-Name": site_name,
            "Host": site_name,
        }

    def _get(self, endpoint: str, params: dict | None = None) -> dict[str, Any]:
        """Make GET request to ERPNext API with retry for 401 errors."""
        last_error = None
        for attempt in range(MAX_RETRIES):
            try:
                response = requests.get(
                    f"{self.url}{endpoint}",
                    params=params,
                    headers=self._auth_headers,
                    timeout=self.timeout,
                )
                response.raise_for_status()
                return response.json()
            except requests.HTTPError as e:
                if e.response is not None and e.response.status_code == 401:
                    last_error = e
                    if attempt < MAX_RETRIES - 1:
                        time.sleep(RETRY_DELAY)
                        continue
                raise
        raise last_error

    def _post(self, endpoint: str, data: dict) -> dict[str, Any]:
        """Make POST request to ERPNext API with retry for 401 errors."""
        last_error = None
        for attempt in range(MAX_RETRIES):
            try:
                response = requests.post(
                    f"{self.url}{endpoint}",
                    json=data,
                    headers=self._auth_headers,
                    timeout=self.timeout,
                )
                response.raise_for_status()
                return response.json()
            except requests.HTTPError as e:
                if e.response is not None and e.response.status_code in (417, 500):
                    msg = _extract_erp_message(e.response)
                    log.error("erpnext_error", endpoint=endpoint, status=e.response.status_code, message=msg)
                    raise Exception(msg) from e
                if e.response is not None and e.response.status_code == 401:
                    last_error = e
                    if attempt < MAX_RETRIES - 1:
                        time.sleep(RETRY_DELAY)
                        continue
                raise
        raise last_error

    def _put(self, endpoint: str, data: dict) -> dict[str, Any]:
        """Make PUT request to ERPNext API with retry for 401 errors."""
        last_error = None
        for attempt in range(MAX_RETRIES):
            try:
                response = requests.put(
                    f"{self.url}{endpoint}",
                    json=data,
                    headers=self._auth_headers,
                    timeout=self.timeout,
                )
                response.raise_for_status()
                return response.json()
            except requests.HTTPError as e:
                if e.response is not None and e.response.status_code == 401:
                    last_error = e
                    if attempt < MAX_RETRIES - 1:
                        time.sleep(RETRY_DELAY)
                        continue
                raise
        raise last_error

    def _delete(self, endpoint: str) -> dict[str, Any]:
        """Make DELETE request to ERPNext API."""
        response = requests.delete(
            f"{self.url}{endpoint}",
            headers=self._auth_headers,
            timeout=self.timeout,
        )
        response.raise_for_status()
        return response.json()

    def upload_file(self, file_data: bytes, filename: str, doctype: str, docname: str, is_private: bool = False) -> dict[str, Any]:
        """Upload a file and attach it to a document."""
        site_name = self._site_name
        headers = {
            "Authorization": f"token {self.api_key}:{self.api_secret}",
            "X-Frappe-Site-Name": site_name,
        }
        response = requests.post(
            f"{self.url}/api/method/upload_file",
            headers=headers,
            files={"file": (filename, file_data)},
            data={
                "doctype": doctype,
                "docname": docname,
                "is_private": "1" if is_private else "0",
            },
            timeout=60,
        )
        if not response.ok:
            log.error("upload_file_error", status=response.status_code, body=response.text[:500])
        response.raise_for_status()
        return response.json()
