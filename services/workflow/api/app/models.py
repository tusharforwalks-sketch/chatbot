from datetime import datetime

from pydantic import BaseModel


class PropertyRule(BaseModel):
    """A device's property rule, as returned by mcp-backend-service's
    get_property_documents MCP tool (see app/repository.py) — backed by the
    property_rules table, one row per device_id (UNIQUE). This service
    holds no direct database connection of its own; property_rules replaced
    the old multi-document property_documents/property_document_contents/
    property_document_devices tables.
    """

    id: int
    device_id: str
    title: str | None = None
    content: str
    created_by_admin_id: int | None = None
    updated_by_admin_id: int | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
