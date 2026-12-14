"""Escalations persist a real ticket (packages/ai_layer/task_executor.py)."""
import json

from packages.ai_layer import task_executor
from packages.shared.types import OrchestratorState
from services.ticket import service


def test_escalation_ticket_is_persisted_and_masked(tmp_path, monkeypatch):
    path = tmp_path / "tickets.jsonl"
    monkeypatch.setattr(service, "TICKETS_FILE", str(path))
    state = OrchestratorState(current_input="urgent! call me at 555-123-4567", session_id="s1",
                              user_role="agent", device_id="dev-1")
    state.sanitized_input = state.current_input

    result = task_executor.trigger_escalation(state, "urgent")

    assert result.triggered and result.ticket_id.startswith("ESC-")
    saved = json.loads(path.read_text(encoding="utf-8").strip())
    assert saved["ticket_id"] == result.ticket_id
    assert "555-123-4567" not in saved["description"]
    assert service.get_ticket(result.ticket_id)["found"]


def test_escalation_without_storage_promises_no_ticket(monkeypatch):
    def boom(_):
        raise OSError("disk full")
    monkeypatch.setattr(service, "_write", boom)
    result = task_executor.trigger_escalation(OrchestratorState(current_input="help"), "urgent")
    assert result.triggered and result.ticket_id is None


def test_lookup_rejects_malformed_ids():
    assert service.get_ticket("../../etc/passwd")["found"] is False
