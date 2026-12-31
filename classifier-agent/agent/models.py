"""
Request and response models for the API.
"""

from pydantic import BaseModel, Field


class ExtractBillImageRequest(BaseModel):
    """Request to extract expense data from a bill/receipt photo."""

    image_base64: str = Field(..., description="Base64 encoded image (JPEG/PNG)")
    mime_type: str = "image/jpeg"


class ExtractBillImageResult(BaseModel):
    """Result from bill image extraction."""

    amount: float | None = None
    date: str | None = None
    description: str | None = None
    currency: str | None = None
    category: str | None = None
    error: str | None = None


class HealthResponse(BaseModel):
    """Health check response."""

    status: str = "healthy"
    version: str = "1.0.0"
    model: str = ""
