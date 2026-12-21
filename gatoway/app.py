"""Gateway API (SPEC.md §3 "Gateway API", TASKS.md Subtask 4).

OpenAI-compatible `POST /v1/chat/completions` that wires together the pieces
built in earlier subtasks:

    SessionTracker -> router.classify() -> CircuitBreaker.call()
        -> decision_history write

Per SPEC.md §5's fallback state machine:
- `classify()` raising (embedding/DB error) -> `call_with_classifier_fallback`
  (`gpt-oss` rung, single request, bypasses the breaker entirely).
- `classify()` succeeding -> the chosen rung is called through the
  `CircuitBreaker`, which itself retries once with a different provider in
  the rung and trips a 60s cooldown after 3 consecutive failures
  (`TierInCooldownError`).
- If every avenue is exhausted, the endpoint returns a 503 in an
  OpenAI-compatible error shape instead of crashing.

No auth/rate-limiting/DI framework -- explicitly out of scope per SPEC.md
non-goals and TASKS.md's MVP cut list.
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, model_validator

from gatoway.circuit_breaker import (
    REQUEST_REJECTED,
    CircuitBreaker,
    TierInCooldownError,
    call_with_classifier_fallback,
)
from gatoway.db import close_pool, get_pool
from gatoway.embeddings import embed
from gatoway.providers import ProviderResponse
from gatoway.router import (
    RequestTooLargeError,
    _env_flag,
    classify,
    estimate_tokens,
    fallback_rung_for_tokens,
)
from gatoway.session import DEFAULT_THRESHOLD, SessionTracker, TurnResult

logger = logging.getLogger("gatoway")

# Placeholder team_id used when a request doesn't supply one. Auth/team
# resolution is out of scope for the MVP (SPEC.md non-goals).
DEFAULT_TEAM_ID = uuid.UUID("00000000-0000-0000-0000-000000000000")

# Tool calling stays off until every gateway DB is migrated (tool_call_routes)
# and a live round trip passes for every model that can serve tool traffic.
# Off: any request that declares tools or carries tool history is a 400,
# before any DB write or provider call.
TOOL_ROUTING = _env_flag("GATOWAY_TOOL_ROUTING")

# Single process-wide breaker instance: circuit state is meant to persist
# across requests (that's the whole point of the cooldown), per
# gatoway/circuit_breaker.py's "in-process state is fine for MVP" note.
breaker = CircuitBreaker()


@asynccontextmanager
async def _lifespan(app: FastAPI):
    yield
    await close_pool()


app = FastAPI(title="gatoway", version="0.1.0", lifespan=_lifespan)


class ChatMessage(BaseModel):
    role: str
    content: str | None = None
    tool_calls: list[dict[str, Any]] | None = None
    tool_call_id: str | None = None
    name: str | None = None

    @model_validator(mode="after")
    def _content_present(self) -> "ChatMessage":
        # Only an assistant message that calls tools may omit its text.
        if self.content is None and not (self.role == "assistant" and self.tool_calls):
            raise ValueError(f"{self.role} message requires string content")
        return self


class ChatCompletionRequest(BaseModel):
    messages: list[ChatMessage] = Field(min_length=1)
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | dict[str, Any] | None = None
    session_id: uuid.UUID | None = None
    team_id: uuid.UUID | None = None
    model: str | None = None  # accepted for OpenAI-shape compat, unused: gatoway picks the model
    extra: dict[str, Any] = Field(default_factory=dict)


def _uses_tools(request: ChatCompletionRequest) -> bool:
    return (request.tools is not None or request.tool_choice is not None
            or any(m.role == "tool" or m.tool_calls for m in request.messages))


def _last_user_text(messages: list[ChatMessage]) -> str:
    for msg in reversed(messages):
        if msg.role == "user":
            return msg.content or ""
    # Fall back to the last message of any role if no "user" turn is present.
    return messages[-1].content or ""


# A whole response that is a single fenced block, optionally tagged ```json.
_WHOLE_FENCE = re.compile(r"^```[^\n`]*\n(.*)\n```$", re.DOTALL)


def unwrap_fenced_json(content: str) -> str:
    """Unwrap a response that is one code fence around valid JSON.

    Some models (notably gemma-small) return correct JSON wrapped in a
    ```json ... ``` block, which a JSON-expecting caller then has to strip.
    Unwrap only when the whole response is a single fence AND its inner text
    parses as JSON; prose, mixed text, and non-JSON code blocks (e.g. a
    ```python answer) are returned unchanged, so a legitimately fenced answer
    is never corrupted.
    """
    match = _WHOLE_FENCE.match(content.strip())
    if not match:
        return content
    inner = match.group(1).strip()
    try:
        json.loads(inner)
    except ValueError:
        return content
    return inner


def _error_response(status_code: int, message: str, error_type: str) -> JSONResponse:
    """OpenAI-compatible error shape."""
    return JSONResponse(
        status_code=status_code,
        content={"error": {"message": message, "type": error_type, "code": status_code}},
    )


@app.post("/v1/chat/completions")
async def chat_completions(request: ChatCompletionRequest) -> JSONResponse:
    start = time.monotonic()
    if not TOOL_ROUTING and _uses_tools(request):
        return _error_response(
            400, "tool calling is disabled on this gateway (GATOWAY_TOOL_ROUTING)",
            "invalid_request_error")
    pool = await get_pool()

    session_id = request.session_id or uuid.uuid4()
    team_id = request.team_id or DEFAULT_TEAM_ID
    is_new_session = request.session_id is None
    messages = [m.model_dump(exclude_none=True) for m in request.messages]
    input_text = _last_user_text(request.messages)
    provider_kwargs = {
        key: value
        for key, value in (("tools", request.tools), ("tool_choice", request.tool_choice))
        if value is not None
    }
    # A tool result continues the user turn that started it; only a new user
    # message starts a turn (and a routing decision).
    last_message = request.messages[-1]
    continues_turn = last_message.role == "tool"

    tracker = SessionTracker(pool)
    tier: str | None = None
    if continues_turn:
        # Never starts a turn or writes session state. Reuse the tier that
        # issued this tool call; a call this session never issued is routed
        # statelessly on the turn's text.
        known = None
        if not is_new_session and last_message.tool_call_id:
            known = await tracker.resume_tool_call(session_id, last_message.tool_call_id)
        turn, tier = known or (
            TurnResult(same_session=False, turn_count=0,
                       current_threshold=DEFAULT_THRESHOLD, task_keywords=[]),
            None,
        )
    elif is_new_session:
        turn = await tracker.start_session(session_id, team_id, input_text)
    else:
        try:
            turn = await tracker.process_turn(session_id, input_text)
        except ValueError:
            # Client supplied a session_id we've never seen -- treat it as
            # the start of a new (client-named) session rather than 500ing.
            turn = await tracker.start_session(session_id, team_id, input_text)
    reused_tier = tier is not None

    classifier_failed = False
    confidence = None
    calculated_difficulty = None
    input_embedding = None
    if tier is None:
        try:
            decision = await classify(input_text, pool, turn.current_threshold)
            tier = decision.tier
            confidence = decision.confidence
            calculated_difficulty = decision.calculated_difficulty
            input_embedding = decision.input_embedding
        except RequestTooLargeError as exc:
            return _error_response(400, str(exc), "context_length_exceeded")
        except Exception as exc:  # noqa: BLE001 - classifier errors are opaque by contract
            try:
                tier = fallback_rung_for_tokens(estimate_tokens(input_text))
            except RequestTooLargeError as context_exc:
                return _error_response(400, str(context_exc), "context_length_exceeded")
            logger.warning("classifier failed, falling back to %s: %s", tier, exc)
            classifier_failed = True

    provider_error: str | None = None
    response: ProviderResponse | None = None
    try:
        if classifier_failed:
            response = await call_with_classifier_fallback(messages, rung=tier, **provider_kwargs)
        else:
            response = await breaker.call(tier, messages, **provider_kwargs)
    except RequestTooLargeError as exc:
        return _error_response(400, str(exc), "context_length_exceeded")
    except REQUEST_REJECTED as exc:
        return _error_response(400, f"provider rejected the request: {exc}", "invalid_request_error")
    except TierInCooldownError as exc:
        provider_error = f"tier '{exc.tier}' is temporarily unavailable (cooldown for {exc.retry_after:.0f}s more)"
    except Exception as exc:  # noqa: BLE001 - provider/breaker errors are opaque
        provider_error = f"all providers for tier '{tier}' failed: {exc}"

    latency_ms = (time.monotonic() - start) * 1000

    if response is None:
        logger.error(
            "request failed session=%s tier=%s classifier_failed=%s error=%s latency_ms=%.1f",
            session_id, tier, classifier_failed, provider_error, latency_ms,
        )
        return _error_response(503, provider_error or "provider call failed", "provider_error")

    routing_id = uuid.uuid4()
    content = unwrap_fenced_json(response.content)
    # One bank row per user turn: every step of a tool chain embeds the same
    # user text, so writing each would fabricate neighbor evidence.
    if not continues_turn:
        await pool.execute(
            """
            INSERT INTO decision_history
                (routing_id, session_id, model_id, calculated_difficulty, confidence,
                 input_embedding, response_embedding)
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            """,
            routing_id, session_id, response.model_id, calculated_difficulty, confidence,
            input_embedding if input_embedding is not None else embed(input_text),
            embed(content or (json.dumps(response.tool_calls) if response.tool_calls else "")),
        )

    # Bind the calls to this tier so their results continue the turn here.
    # A stateless continuation (no recorded session turn) writes nothing.
    issued_ids = [call["id"] for call in response.tool_calls or [] if call.get("id")]
    if issued_ids and (reused_tier or not continues_turn):
        await tracker.record_tool_calls(session_id, issued_ids, tier)

    message: dict[str, Any] = {"role": "assistant", "content": content}
    if response.tool_calls:
        message["content"] = content or None
        message["tool_calls"] = response.tool_calls

    logger.info(
        "request ok session=%s tier=%s model=%s classifier_failed=%s confidence=%s "
        "cost_cents=%.4f latency_ms=%.1f",
        session_id, tier, response.model_id, classifier_failed, confidence,
        response.cost_cents, latency_ms,
    )

    body = {
        "id": str(routing_id),
        "object": "chat.completion",
        "model": response.model_id,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": response.finish_reason or "stop",
            }
        ],
        "usage": {
            "prompt_tokens": response.input_tokens,
            "completion_tokens": response.output_tokens,
            "total_tokens": response.input_tokens + response.output_tokens,
        },
        "gatoway": {
            "session_id": str(session_id),
            "team_id": str(team_id),
            "tier": tier,
            "model_id": response.model_id,
            "classifier_failed": classifier_failed,
            "continued_turn": reused_tier,
            "confidence": confidence,
            "calculated_difficulty": calculated_difficulty,
            "cost_cents": response.cost_cents,
            "turn_count": turn.turn_count,
            "current_threshold": turn.current_threshold,
            "latency_ms": round(latency_ms, 1),
        },
    }
    return JSONResponse(status_code=200, content=body)
