"""Model-driven reasoning and final-response stages for Phase 7."""

from __future__ import annotations

import json
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, Mapping

from ..conversation.reasoning import (
    ReasoningComplexity,
    ReasoningDecision,
    ReasoningMetrics,
    ReasoningOutcome,
    SUPPORTED_ASSISTANT_INTENTS,
)
from ..config import get_settings
from .prompt_builder import PromptBuildRequest, prompt_builder
from .tool_registry import tool_registry

LLMCallable = Callable[..., Awaitable[str]]
LLMStreamCallable = Callable[..., AsyncIterator[str]]


class ReasoningContractError(RuntimeError):
    pass


def _parse_decision(raw: str) -> ReasoningDecision:
    text = (raw or "").strip()
    if len(text) > 64_000:
        raise ReasoningContractError("Reasoning response exceeded 64 KB")
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    extracted = text
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        extracted = text[start : end + 1]
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        if extracted == text:
            raise ReasoningContractError("Reasoning response was not strict JSON") from exc
        try:
            payload = json.loads(extracted)
        except json.JSONDecodeError:
            raise ReasoningContractError("Reasoning response was not strict JSON") from exc
    if not isinstance(payload, dict):
        raise ReasoningContractError("Reasoning response must be a JSON object")
    try:
        return ReasoningDecision.model_validate(payload)
    except ValueError as exc:
        raise ReasoningContractError("Reasoning response failed schema validation") from exc


def deterministic_intent_hint(message: str) -> dict[str, Any]:
    text = (message or "").lower()
    if any(phrase in text for phrase in ("plan my day", "plan the rest of my day", "today plan")):
        return {
            "primary_intent": "plan_day",
            "complexity": ReasoningComplexity.HIGH,
            "requires_tools": True,
            "requires_memory": True,
            "requires_live_data": True,
            "context_required": ["calendar", "tasks", "projects", "preferences", "active_goal"],
        }
    if any(phrase in text for phrase in ("schedule", "reschedule", "cancel")) and "meeting" in text:
        return {
            "primary_intent": "schedule_meeting" if "schedule" in text else "reschedule_meeting",
            "complexity": ReasoningComplexity.HIGH,
            "requires_tools": True,
            "requires_memory": True,
            "requires_live_data": True,
            "context_required": ["calendar", "contacts", "preferences"],
        }
    if "remind me" in text or "reminder" in text:
        return {
            "primary_intent": "create_reminder",
            "complexity": ReasoningComplexity.STANDARD,
            "requires_tools": True,
            "requires_memory": True,
            "requires_live_data": False,
            "context_required": ["reminders", "timezone", "referenced_entities"],
        }
    if "meeting" in text and any(word in text for word in ("summarize", "summary", "notes", "actions")):
        return {
            "primary_intent": "meeting_summary",
            "complexity": ReasoningComplexity.HIGH,
            "requires_tools": True,
            "requires_memory": True,
            "requires_live_data": True,
            "context_required": ["meeting_transcript", "meeting_notes", "projects"],
        }
    if any(phrase in text for phrase in ("project scope", "project status", "summarize the aipal project", "scope and status")):
        return {
            "primary_intent": "project_scope_summary",
            "complexity": ReasoningComplexity.HIGH,
            "requires_tools": True,
            "requires_memory": True,
            "requires_live_data": True,
            "context_required": ["projects", "tasks", "meeting_notes", "decisions", "open_issues"],
        }
    if text.strip() in {"hi", "hello", "hey", "hello, aipal.", "hello aipal"}:
        return {
            "primary_intent": "general_conversation",
            "complexity": ReasoningComplexity.FAST,
            "requires_tools": False,
            "requires_memory": False,
            "requires_live_data": False,
            "context_required": [],
        }
    return {}


def apply_intent_policy(decision: ReasoningDecision, message: str) -> ReasoningDecision:
    hint = deterministic_intent_hint(message)
    updates: dict[str, Any] = {}
    if hint:
        if (
            decision.primary_intent not in SUPPORTED_ASSISTANT_INTENTS
            or decision.primary_intent == "general_conversation"
        ):
            updates["primary_intent"] = hint["primary_intent"]
        for key in (
            "complexity",
            "requires_tools",
            "requires_memory",
            "requires_live_data",
            "context_required",
        ):
            current = getattr(decision, key)
            if key == "context_required":
                updates[key] = list(dict.fromkeys([*current, *hint[key]]))
            elif key == "complexity":
                if current == ReasoningComplexity.STANDARD:
                    updates[key] = hint[key]
            elif not current:
                updates[key] = hint[key]
    if decision.tool_calls:
        updates.setdefault("requires_tools", True)
    if decision.primary_intent in {
        "plan_day",
        "schedule_meeting",
        "reschedule_meeting",
        "meeting_summary",
        "project_scope_summary",
        "multi_step_request",
    }:
        updates.setdefault("complexity", ReasoningComplexity.HIGH)
    return decision.model_copy(update=updates) if updates else decision


async def reason_about_turn(
    *,
    user_message: str,
    output_channel: str,
    context_items: list[dict[str, Any]],
    conversation_history: list[dict[str, Any]],
    user_preferences: dict[str, Any],
    conversation_state: Mapping[str, Any] | None,
    llm: LLMCallable,
) -> ReasoningOutcome:
    started = time.perf_counter()
    messages = prompt_builder.build(
        PromptBuildRequest(
            user_message=user_message,
            output_channel=output_channel,
            purpose="reasoning",
            mode=str((conversation_state or {}).get("conversation_mode") or "companion"),
            emotion=dict((conversation_state or {}).get("current_emotion") or {}),
            context_items=context_items,
            conversation_history=conversation_history,
            user_preferences=user_preferences,
            available_tools=tool_registry.names,
            tool_instructions=tool_registry.instructions,
            response_schema=ReasoningDecision.model_json_schema(),
            runtime_context=dict(conversation_state or {}),
        )
    )
    decision = apply_intent_policy(
        _parse_decision(
        await llm(
            messages,
            max_tokens=get_settings().ai_reasoning_max_tokens,
            timeout_seconds=get_settings().ai_reasoning_timeout_seconds,
            response_schema=ReasoningDecision.model_json_schema(),
        )
        ),
        user_message,
    )
    return ReasoningOutcome(
        decision=decision,
        metrics=ReasoningMetrics(
            reasoning_ms=int((time.perf_counter() - started) * 1_000)
        ),
    )


async def generate_reasoned_final_response(
    *,
    user_message: str,
    output_channel: str,
    decision: ReasoningDecision,
    tool_results: list[dict[str, Any]],
    context_items: list[dict[str, Any]],
    conversation_history: list[dict[str, Any]],
    user_preferences: dict[str, Any],
    confirmation_required: bool,
    confirmation_message: str | None,
    validation_errors: list[str],
    llm: LLMCallable,
) -> tuple[str, int]:
    started = time.perf_counter()
    messages = _reasoned_final_messages(
        user_message=user_message,
        output_channel=output_channel,
        decision=decision,
        tool_results=tool_results,
        context_items=context_items,
        conversation_history=conversation_history,
        user_preferences=user_preferences,
        confirmation_required=confirmation_required,
        confirmation_message=confirmation_message,
        validation_errors=validation_errors,
    )
    reply = (await llm(messages)).strip()
    if not reply:
        raise ReasoningContractError("Final response was empty")
    return reply, int((time.perf_counter() - started) * 1_000)


async def stream_reasoned_final_response(
    *,
    user_message: str,
    output_channel: str,
    decision: ReasoningDecision,
    tool_results: list[dict[str, Any]],
    context_items: list[dict[str, Any]],
    conversation_history: list[dict[str, Any]],
    user_preferences: dict[str, Any],
    confirmation_required: bool,
    confirmation_message: str | None,
    validation_errors: list[str],
    llm_stream: LLMStreamCallable,
) -> AsyncIterator[str]:
    messages = _reasoned_final_messages(
        user_message=user_message,
        output_channel=output_channel,
        decision=decision,
        tool_results=tool_results,
        context_items=context_items,
        conversation_history=conversation_history,
        user_preferences=user_preferences,
        confirmation_required=confirmation_required,
        confirmation_message=confirmation_message,
        validation_errors=validation_errors,
    )
    emitted = False
    async for chunk in llm_stream(messages):
        if chunk:
            emitted = True
            yield chunk
    if not emitted:
        raise ReasoningContractError("Final response stream was empty")


def _reasoned_final_messages(
    *,
    user_message: str,
    output_channel: str,
    decision: ReasoningDecision,
    tool_results: list[dict[str, Any]],
    context_items: list[dict[str, Any]],
    conversation_history: list[dict[str, Any]],
    user_preferences: dict[str, Any],
    confirmation_required: bool,
    confirmation_message: str | None,
    validation_errors: list[str],
) -> list[dict[str, str]]:
    decision_evidence = {
        "primary_intent": decision.primary_intent,
        "intents": [item.model_dump() for item in decision.intents],
        "mode": decision.mode.value,
        "emotion": decision.emotion.model_dump(),
        "missing_information": decision.missing_information,
        "conversation_strategy": decision.conversation_strategy,
        "response_strategy": decision.response_strategy,
        "planning_notes": decision.planning_notes,
        "confirmation_required": confirmation_required,
        "confirmation_message": confirmation_message,
        "validation_errors": validation_errors,
    }
    evidence = [
        f"Validated decision: {json.dumps(decision_evidence, default=str, sort_keys=True)[:4_000]}"
    ]
    evidence.extend(
        f"Tool result: {json.dumps(result, default=str, sort_keys=True)[:2_000]}"
        for result in tool_results[:4]
    )
    return prompt_builder.build(
        PromptBuildRequest(
            user_message=user_message,
            output_channel=output_channel,
            purpose="final_response",
            mode=decision.mode.value,
            emotion=decision.emotion.model_dump(),
            context_items=context_items,
            conversation_history=conversation_history,
            user_preferences=user_preferences,
            tool_evidence=evidence,
            available_tools=tool_registry.names,
        )
    )
