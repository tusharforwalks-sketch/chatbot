import sys
sys.path.insert(0, "/app")

from dataclasses import dataclass, field
from typing import Callable, Any, Optional


@dataclass
class ToolDefinition:
    name: str
    description: str
    keywords: list[str]
    intents: list[str]
    handler: Callable[[dict], Any]
    input_schema: dict = field(default_factory=dict)
    enabled: bool = True
    portal_ids: list[str] = field(default_factory=lambda: ["kiotel_chatbot"])
    # Roles that MAY use this tool. Deny by default: a tool registered
    # without allowed_roles is usable by nobody, so forgetting to set it
    # fails closed instead of exposing the tool to every role (the old
    # `denied_roles` model failed open for any role nobody thought of).
    allowed_roles: frozenset = field(default_factory=frozenset)
    # True for tools that write data or touch hardware. Informational today;
    # callers must never retry these blindly.
    side_effect: bool = False


class ToolRegistry:
    def __init__(self):
        self._tools: dict[str, ToolDefinition] = {}

    def register(self, tool: ToolDefinition) -> None:
        self._tools[tool.name] = tool

    def get(self, name: str) -> Optional[ToolDefinition]:
        return self._tools.get(name)

    def allowed(self, name: str, user_role: Optional[str], portal_id: Optional[str] = None) -> bool:
        """The single authorization check. Call it right before every tool
        invocation, including the streaming paths -- the classifier's output
        is LLM-written and must never be trusted to only name allowed tools."""
        tool = self.get(name)
        if not tool or not tool.enabled:
            return False
        if not user_role or user_role not in tool.allowed_roles:
            return False
        if portal_id and "*" not in tool.portal_ids and portal_id not in tool.portal_ids:
            return False
        return True

    def all_tools(self, portal_id: str = None, user_role: str = None) -> list[ToolDefinition]:
        """Tools visible to (portal_id, user_role). user_role=None lists every
        enabled tool (diagnostics only -- never feed that to the router)."""
        tools = [t for t in self._tools.values() if t.enabled]
        if portal_id:
            tools = [t for t in tools if "*" in t.portal_ids or portal_id in t.portal_ids]
        if user_role is not None:
            tools = [t for t in tools if user_role in t.allowed_roles]
        return tools

    def filter_allowed(self, names, user_role: str, portal_id: str = None) -> list[str]:
        """Drop anything the role may not use (and unknown/duplicate names),
        preserving order."""
        seen: set[str] = set()
        out: list[str] = []
        for n in names or []:
            if isinstance(n, str) and n not in seen and self.allowed(n, user_role, portal_id):
                seen.add(n)
                out.append(n)
        return out

    def as_llm_schema(self, portal_id: str = None, user_role: str = None) -> list[dict]:
        return [
            {"name": t.name, "description": t.description, "keywords": t.keywords, "intents": t.intents}
            for t in self.all_tools(portal_id, user_role if user_role is not None else "")
        ]


# singleton registry instance used by all tools and the router
registry = ToolRegistry()


def register_tool(
    name,
    description,
    keywords,
    intents,
    input_schema=None,
    portal_ids=None,
    allowed_roles=None,
    side_effect=False,
    enabled=True,
):
    """Decorator -- wraps a handler function and registers it.

    allowed_roles is required in practice: omitting it registers a tool no
    role can use (deny by default)."""
    def decorator(fn: Callable):
        registry.register(ToolDefinition(
            name=name,
            description=description,
            keywords=keywords,
            intents=intents,
            handler=fn,
            input_schema=input_schema or {},
            portal_ids=list(portal_ids or ["kiotel_chatbot"]),
            allowed_roles=frozenset(allowed_roles or ()),
            side_effect=side_effect,
            enabled=enabled,
        ))
        return fn
    return decorator
