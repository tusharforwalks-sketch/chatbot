"""Deny-by-default tool authorization (packages/ai_layer/tool_registry.py)
and the real role assignments of every registered tool."""
from packages.ai_layer.tool_registry import ToolRegistry, ToolDefinition


def _tool(name, roles, portal_ids=("kiotel_chatbot",), enabled=True):
    return ToolDefinition(
        name=name, description="", keywords=[], intents=[], handler=lambda i: {},
        portal_ids=list(portal_ids), allowed_roles=frozenset(roles), enabled=enabled,
    )


def test_deny_by_default():
    reg = ToolRegistry()
    reg.register(_tool("t", []))
    assert not reg.allowed("t", "admin")


def test_allowed_checks_role_portal_enabled():
    reg = ToolRegistry()
    reg.register(_tool("t", ["agent"]))
    reg.register(_tool("off", ["agent"], enabled=False))
    assert reg.allowed("t", "agent", "kiotel_chatbot")
    assert not reg.allowed("t", "user", "kiotel_chatbot")
    assert not reg.allowed("t", "agent", "other_portal")
    assert not reg.allowed("t", None)
    assert not reg.allowed("off", "agent")
    assert not reg.allowed("missing", "agent")


def test_filter_allowed_drops_unknown_and_duplicates():
    reg = ToolRegistry()
    reg.register(_tool("a", ["agent"]))
    reg.register(_tool("b", ["admin"]))
    assert reg.filter_allowed(["a", "b", "a", "ghost", 3, None], "agent") == ["a"]
    assert reg.filter_allowed(None, "agent") == []


def test_schema_only_lists_allowed_tools():
    reg = ToolRegistry()
    reg.register(_tool("a", ["agent"]))
    reg.register(_tool("b", ["admin"]))
    assert [t["name"] for t in reg.as_llm_schema("kiotel_chatbot", "agent")] == ["a"]
    assert reg.as_llm_schema("kiotel_chatbot", None) == []


def test_real_tool_role_matrix():
    from packages.ai_layer.tool_loader import load_all_tools
    from packages.ai_layer.tool_registry import registry
    load_all_tools()

    def roles(name):
        return set(registry.get(name).allowed_roles)

    assert roles("kiotel_dashboard_rag") == {"user", "agent", "admin", "customer"}
    assert roles("kiotel_customer_module") == {"admin", "customer"}
    assert roles("kiotel_property_docs") == {"agent", "admin"}
    assert roles("lookup_ticket") == {"agent", "admin"}
    assert "user" not in roles("get_account_info")
    for tool in registry.all_tools():
        assert "guest" not in tool.allowed_roles
        assert "*" not in tool.portal_ids
