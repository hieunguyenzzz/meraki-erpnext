"""
HTTP client for the classifier-agent service, which reads expense bill photos.
"""

import base64

import httpx

from webhook_v2.config import settings
from webhook_v2.core.logging import get_logger

log = get_logger(__name__)


class RemoteClassifierClient:
    """HTTP client for the remote classifier-agent service."""

    def __init__(
        self,
        base_url: str | None = None,
        timeout: float = 60.0,
    ):
        self.base_url = base_url or settings.classifier_service_url
        self.timeout = timeout
        self._client = httpx.Client(timeout=timeout)

    def extract_bill_image(self, image_data: bytes, mime_type: str = "image/jpeg") -> dict:
        """
        Extract expense data from a bill/receipt photo.

        Args:
            image_data: Raw image file bytes
            mime_type: Image MIME type (image/jpeg or image/png)

        Returns:
            Dict with extracted expense fields (amount, date, description, currency, category)
        """
        payload = {
            "image_base64": base64.b64encode(image_data).decode("utf-8"),
            "mime_type": mime_type,
        }

        try:
            response = self._client.post(
                f"{self.base_url}/extract-bill-image",
                json=payload,
            )
            response.raise_for_status()
            data = response.json()

            if data.get("error"):
                log.warning("extract_bill_image_error", error=data["error"])
                return {}

            return {
                "amount": data.get("amount"),
                "date": data.get("date"),
                "description": data.get("description"),
                "currency": data.get("currency"),
                "category": data.get("category"),
            }

        except Exception as e:
            log.error("extract_bill_image_request_error", error=str(e))
            return {}

    def close(self):
        """Close the HTTP client."""
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
