from app.config import Settings
from app.mcp_client import call_tool
from app.models import PropertyRule


async def get_property_rules_for_device(
    settings: Settings,
    device_id: str,
) -> list[PropertyRule]:
    """Fetch the property rule for a device from mcp-backend-service's
    get_property_documents MCP tool — this service never opens a direct
    connection to the database that table (property_rules) actually lives
    in. property_rules is unique per device_id, so this is always 0 or 1
    items, not a paginated list."""
    docs = await call_tool(settings, "get_property_documents", {"device_id": device_id})
    return [PropertyRule(**doc) for doc in (docs or [])]
