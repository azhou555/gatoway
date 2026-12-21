"""Tool-call pass-through and per-turn routing through the HTTP layer.

A user message starts a turn and a routing decision. Tool-result requests in
that turn reuse its tier: no re-classification, no turn_count bump, and no
extra decision_history row.
"""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

import gatoway.app as app_module
from gatoway.providers import ProviderResponse
from gatoway.router import RoutingDecision

FAKE_EMBEDDING = [0.1] * 384
TOOLS = [{
    "type": "function",
    "function": {
        "name": "read_file",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
    },
}]
TOOL_CALL = {
    "id": "call_1",
    "type": "function",
    "function": {"name": "read_file", "arguments": '{"path": "app.py"}'},
}


class SessionsPool:
    """In-memory stand-in for the two tables the gateway writes."""

    def __init__(self):
        self.sessions: dict[uuid.UUID, dict] = {}
        self.decisions: list[tuple] = []

    async def execute(self, query, *args):
        if "INSERT INTO sessions" in query:
            session_id, team_id, keywords, threshold = args
            self.sessions[session_id] = {
                "task_keywords": keywords, "turn_count": 1,
                "expected_turn_count": None, "current_threshold": threshold,
                "current_tier": None,
            }
        elif "SET turn_count" in query:
            session_id, turn_count, threshold, keywords = args
            self.sessions[session_id].update(
                turn_count=turn_count, current_threshold=threshold, task_keywords=keywords,
            )
        elif "SET current_tier" in query:
            session_id, tier = args
            self.sessions[session_id]["current_tier"] = tier
        elif "INSERT INTO decision_history" in query:
            self.decisions.append(args)
        else:
            raise AssertionError(f"unexpected query: {query}")

    async def fetchrow(self, query, *args):
        return self.sessions.get(args[0])


@pytest.fixture
def pool(monkeypatch):
    pool = SessionsPool()

    async def fake_get_pool():
        return pool

    monkeypatch.setattr(app_module, "get_pool", fake_get_pool)
    monkeypatch.setattr(app_module, "embed", lambda text: list(FAKE_EMBEDDING))
    monkeypatch.setattr(app_module, "breaker", app_module.CircuitBreaker())
    return pool


@pytest.fixture
def gateway(monkeypatch, pool):
    """Routes every new turn to the next tier in `tiers`; records calls."""
    state = {"tiers": ["gemma-small", "kimi"], "classified": [], "calls": [], "replies": []}

    async def fake_classify(text, pool, current_threshold):
        tier = state["tiers"][len(state["classified"])]
        state["classified"].append(text)
        return RoutingDecision(
            tier=tier, confidence=0.9, low_confidence=False, calculated_difficulty=0.1,
            matched_routing_id=uuid.uuid4(), input_embedding=FAKE_EMBEDDING,
        )

    async def fake_breaker_call(self, tier, messages, **kwargs):
        state["calls"].append({"tier": tier, "messages": messages, "kwargs": kwargs})
        return state["replies"].pop(0)

    monkeypatch.setattr(app_module, "classify", fake_classify)
    monkeypatch.setattr(app_module.CircuitBreaker, "call", fake_breaker_call)
    state["client"] = TestClient(app_module.app)
    return state


def reply(content="", tool_calls=None):
    return ProviderResponse(
        content=content, model_id="openai/gemma-small", input_tokens=10, output_tokens=2,
        cost_cents=0.01, raw=None,
        finish_reason="tool_calls" if tool_calls else "stop", tool_calls=tool_calls,
    )


def post(gateway, messages, session_id=None):
    payload = {"messages": messages, "tools": TOOLS}
    if session_id:
        payload["session_id"] = session_id
    resp = gateway["client"].post("/v1/chat/completions", json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_tool_chain_stays_on_the_turns_tier(gateway, pool):
    gateway["replies"] = [reply(tool_calls=[TOOL_CALL]), reply("app.py serves the API")]
    user = {"role": "user", "content": "what does app.py do?"}

    first = post(gateway, [user])
    session_id = first["gatoway"]["session_id"]
    assert first["choices"][0]["message"] == {
        "role": "assistant", "content": None, "tool_calls": [TOOL_CALL],
    }
    assert first["choices"][0]["finish_reason"] == "tool_calls"

    second = post(gateway, [
        user,
        {"role": "assistant", "content": None, "tool_calls": [TOOL_CALL]},
        {"role": "tool", "tool_call_id": "call_1", "content": "from fastapi import FastAPI"},
    ], session_id)

    assert gateway["classified"] == ["what does app.py do?"]
    assert [call["tier"] for call in gateway["calls"]] == ["gemma-small", "gemma-small"]
    assert second["gatoway"]["continued_turn"] is True
    assert second["gatoway"]["turn_count"] == 1
    assert second["choices"][0]["message"]["content"] == "app.py serves the API"
    assert len(pool.decisions) == 1


def test_tools_and_tool_messages_reach_the_provider(gateway, pool):
    gateway["replies"] = [reply(tool_calls=[TOOL_CALL]), reply("done")]
    user = {"role": "user", "content": "read app.py"}
    session_id = post(gateway, [user])["gatoway"]["session_id"]
    post(gateway, [
        user,
        {"role": "assistant", "content": None, "tool_calls": [TOOL_CALL]},
        {"role": "tool", "tool_call_id": "call_1", "content": "source"},
    ], session_id)

    sent = gateway["calls"][1]
    assert sent["kwargs"] == {"tools": TOOLS}
    assert sent["messages"][1] == {"role": "assistant", "tool_calls": [TOOL_CALL]}
    assert sent["messages"][2] == {"role": "tool", "tool_call_id": "call_1", "content": "source"}


def test_next_user_message_starts_a_new_routed_turn(gateway, pool):
    gateway["replies"] = [reply(tool_calls=[TOOL_CALL]), reply("done"), reply("refactored")]
    user = {"role": "user", "content": "read app.py"}
    session_id = post(gateway, [user])["gatoway"]["session_id"]
    history = [
        user,
        {"role": "assistant", "content": None, "tool_calls": [TOOL_CALL]},
        {"role": "tool", "tool_call_id": "call_1", "content": "source"},
    ]
    post(gateway, history, session_id)

    third = post(gateway, history + [
        {"role": "assistant", "content": "done"},
        {"role": "user", "content": "now refactor app.py"},
    ], session_id)

    assert gateway["classified"] == ["read app.py", "now refactor app.py"]
    assert gateway["calls"][2]["tier"] == "kimi"
    assert third["gatoway"]["continued_turn"] is False
    assert third["gatoway"]["turn_count"] == 2
    assert len(pool.decisions) == 2


def test_tool_result_without_session_is_routed_but_not_banked(gateway, pool):
    gateway["replies"] = [reply("done")]
    body = post(gateway, [
        {"role": "user", "content": "read app.py"},
        {"role": "assistant", "content": None, "tool_calls": [TOOL_CALL]},
        {"role": "tool", "tool_call_id": "call_1", "content": "source"},
    ])

    assert gateway["classified"] == ["read app.py"]
    assert body["gatoway"]["continued_turn"] is False
    assert pool.decisions == []
