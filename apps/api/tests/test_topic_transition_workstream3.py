from __future__ import annotations

import statistics
import time
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from app.conversation.state import (
    ConversationState,
    PendingAction,
    PendingConfirmation,
    TopicState,
    TopicStatus,
)
from app.conversation.topic_transition import (
    PendingActionRoutingDecision,
    TopicTransitionClassification,
    TopicTransitionService,
    get_topic_classifier,
)
from fixtures.topic_transition_corpus import build_topic_transition_corpus


class _SimilarityClassifier:
    provider = "semantic-test-calibration"
    fallback_active = False

    def __init__(self, active: float, paused: float = 0.0):
        self.active = active
        self.paused = paused

    def similarities(self, utterance: str, candidates: list[str]) -> list[float]:
        paused_count = max(0, len(candidates) - 1)
        return [self.active, *([self.paused] * paused_count), 0.5, 0.5]


def _state(scenario, *, confirmation: bool = False) -> ConversationState:
    user_id = uuid.uuid4()
    conversation_id = uuid.uuid4()
    active = TopicState(
        topic_id="active-topic",
        title="Schedule a meeting with Stephen tomorrow",
        active_goal="schedule_meeting",
        entities=dict(scenario.active_entities),
    )
    pending = None
    pending_confirmation = None
    if scenario.pending:
        pending = PendingAction(
            action_id="action-1",
            topic_id=active.topic_id,
            originating_turn_id="turn-previous",
            state="awaiting_confirmation" if confirmation else "awaiting_information",
            kind="meeting",
            intent="create_meeting",
            missing=scenario.missing,
            fields={"person": "Stephen"},
            requires_confirmation=confirmation,
        )
        if confirmation:
            pending_confirmation = PendingConfirmation(
                action_id=pending.action_id,
                topic_id=active.topic_id,
                conversation_id=conversation_id,
                user_id=user_id,
                requested_turn_id="turn-previous",
                prompt="Should I schedule it?",
            )
    history = []
    if scenario.paused_topic:
        history.append(
            TopicState(
                topic_id="qring-topic",
                title="Qring pilot planning and sales rollout",
                active_goal="plan_qring_pilot",
                status=TopicStatus.PAUSED,
            )
        )
    return ConversationState(
        conversation_id=conversation_id,
        user_id=user_id,
        active_topic=active,
        current_topic=active.title,
        topic_history=history,
        pending_action=pending,
        pending_confirmation=pending_confirmation,
    )


def _pending_meeting_state(*, confirmation: bool = True, expired: bool = False) -> ConversationState:
    scenario = SimpleNamespace(
        active_entities={"person": "Jordan"},
        pending=True,
        missing=None,
        paused_topic=False,
    )
    state = _state(scenario, confirmation=confirmation)
    if expired and state.pending_action:
        expired_at = datetime.now(UTC) - timedelta(minutes=1)
        state = state.model_copy(
            update={
                "pending_action": state.pending_action.model_copy(update={"expires_at": expired_at}),
                "pending_confirmation": state.pending_confirmation.model_copy(update={"expires_at": expired_at})
                if state.pending_confirmation
                else None,
            }
        )
    return state


def test_pending_action_routing_contract_rejects_unknown_fields():
    try:
        PendingActionRoutingDecision.model_validate(
            {
                "current_intent": "plan_day",
                "is_complete_new_request": True,
                "follow_up_type": "none",
                "explicit_reference": None,
                "candidate_pending_actions": [],
                "selected_pending_action_id": None,
                "resume_pending_action": False,
                "ambiguity_requires_clarification": False,
                "confidence": 0.98,
                "chain_of_thought": "nope",
            }
        )
    except Exception as exc:
        assert "chain_of_thought" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("contract accepted unknown fields")


def test_new_request_override_bypasses_pending_meeting_for_plan_day():
    state = _pending_meeting_state()
    service = TopicTransitionService(_SimilarityClassifier(0.5))
    decision = service.classify(
        state=state,
        utterance="Plan my day.",
        turn_id="plan-turn",
        language="en",
    )
    policy = service.apply_policy(state, decision, "Plan my day.", "en")

    assert decision.classification == TopicTransitionClassification.NEW_UNRELATED_TOPIC
    assert decision.reason_code == "new_request_override"
    assert decision.should_preserve_pending_action is True
    assert policy.pending_action is not None


def test_greeting_with_pending_action_is_not_ambiguous_or_hijacked():
    state = _pending_meeting_state()
    service = TopicTransitionService(_SimilarityClassifier(0.5))
    decision = service.classify(
        state=state,
        utterance="Hello.",
        turn_id="hello-turn",
        language="en",
    )

    assert decision.classification != TopicTransitionClassification.AMBIGUOUS_TRANSITION
    assert "active_request" not in decision.reason_code


def test_new_reminder_with_pending_meeting_is_new_request():
    state = _pending_meeting_state()
    service = TopicTransitionService(_SimilarityClassifier(0.5))
    decision = service.classify(
        state=state,
        utterance="Remind me tomorrow to call Kelvin.",
        turn_id="reminder-turn",
        language="en",
    )

    assert decision.classification == TopicTransitionClassification.NEW_UNRELATED_TOPIC
    assert decision.reason_code == "new_request_override"


def test_confirm_single_pending_action_after_unrelated_turn_still_resumes():
    state = _pending_meeting_state()
    service = TopicTransitionService(_SimilarityClassifier(0.5))
    first = service.classify(
        state=state,
        utterance="What is AiPal?",
        turn_id="new-turn",
        language="en",
    )
    updated = service.apply_policy(state, first, "What is AiPal?", "en")
    next_state = state.model_copy(
        update={
            "active_topic": updated.active_topic,
            "topic_history": list(updated.topic_history),
            "pending_action": updated.pending_action,
            "pending_confirmation": state.pending_confirmation,
        }
    )
    confirm = service.classify(
        state=next_state,
        utterance="Yes, go ahead.",
        turn_id="yes-turn",
        language="en",
    )

    assert confirm.classification == TopicTransitionClassification.CONFIRM_PENDING_ACTION
    assert confirm.reason_code == "bound_confirmation"


def test_modify_single_pending_action_requires_followup_reference():
    state = _pending_meeting_state(confirmation=False)
    service = TopicTransitionService(_SimilarityClassifier(0.5))
    decision = service.classify(
        state=state,
        utterance="Move it to 4 PM.",
        turn_id="modify-turn",
        language="en",
    )

    assert decision.classification in {
        TopicTransitionClassification.MODIFY_ACTIVE_REQUEST,
        TopicTransitionClassification.CONTINUE_SAME_TOPIC,
        TopicTransitionClassification.NEW_RELATED_SUBTOPIC,
    }


def test_expired_pending_action_is_ignored_for_new_message():
    state = _pending_meeting_state(expired=True)
    service = TopicTransitionService(_SimilarityClassifier(0.5))
    routing = service.route_pending_action(state=state, utterance="Yes, go ahead.")

    assert routing.candidate_pending_actions == []
    assert routing.resume_pending_action is False


def test_topic_transition_corpus_has_required_distribution_and_languages():
    corpus = build_topic_transition_corpus()
    assert len(corpus) == 250
    assert Counter(row.classification for row in corpus) == {
        "continue_same_topic": 40,
        "refine_current_request": 35,
        "modify_active_request": 35,
        "correct_previous_detail": 30,
        "add_related_request": 25,
        "new_related_subtopic": 20,
        "new_unrelated_topic": 25,
        "resume_previous_topic": 20,
        "cancel_active_request": 10,
        "ambiguous_transition": 10,
    }
    assert {row.language for row in corpus} == {"en", "en-NG", "pcm", "en-pcm", "fr"}


def test_topic_transition_corpus_meets_class_specific_thresholds():
    truth = Counter()
    predicted = Counter()
    correct = Counter()
    latencies = []
    preserved_unrelated_pending = 0
    incorrect_cancellation = 0
    for row in build_topic_transition_corpus():
        service = TopicTransitionService(
            _SimilarityClassifier(row.active_similarity, row.paused_similarity)
        )
        state = _state(row)
        decision = service.classify(
            state=state,
            utterance=row.utterance,
            turn_id=row.id,
            language=row.language,
        )
        expected = row.classification
        actual = decision.classification.value
        truth[expected] += 1
        predicted[actual] += 1
        correct[expected] += int(actual == expected)
        latencies.append(decision.classifier_latency_ms)
        policy = service.apply_policy(state, decision, row.utterance, row.language)
        if expected == "new_unrelated_topic" and policy.pending_action is not None:
            preserved_unrelated_pending += 1
        if expected not in {"new_unrelated_topic", "cancel_active_request"} and decision.should_cancel_pending_action:
            incorrect_cancellation += 1

    total = sum(truth.values())
    assert sum(correct.values()) / total >= 0.92
    for label, count in truth.items():
        recall = correct[label] / count
        precision = correct[label] / max(1, predicted[label])
        assert recall >= 0.9, (label, recall)
        if label in {"new_unrelated_topic", "cancel_active_request", "resume_previous_topic"}:
            assert precision >= 0.95, (label, precision)
    assert preserved_unrelated_pending >= 1
    assert incorrect_cancellation == 0
    assert statistics.quantiles(latencies, n=20)[18] < 25


def test_confirmation_is_bound_and_stale_confirmation_is_rejected():
    row = next(item for item in build_topic_transition_corpus() if item.pending)
    state = _state(row, confirmation=True)
    service = TopicTransitionService(_SimilarityClassifier(0.9))
    accepted = service.classify(state=state, utterance="Yes", turn_id="confirm", language="en")
    assert accepted.classification == TopicTransitionClassification.CONFIRM_PENDING_ACTION
    rejected_action = service.classify(
        state=state, utterance="No, discard it", turn_id="reject", language="en"
    )
    assert (
        rejected_action.classification
        == TopicTransitionClassification.REJECT_PENDING_ACTION
    )
    stale = state.model_copy(
        update={
            "pending_confirmation": state.pending_confirmation.model_copy(
                update={"topic_id": "other-topic"}
            )
        }
    )
    rejected = service.classify(state=stale, utterance="Yes", turn_id="stale", language="en")
    assert rejected.classification == TopicTransitionClassification.AMBIGUOUS_TRANSITION
    assert rejected.reason_code == "stale_confirmation_rejected"


def test_expired_confirmation_is_not_bound():
    row = next(item for item in build_topic_transition_corpus() if item.pending)
    state = _state(row, confirmation=True)
    state = state.model_copy(
        update={
            "pending_confirmation": state.pending_confirmation.model_copy(
                update={"expires_at": datetime.now(UTC) - timedelta(seconds=1)}
            )
        }
    )
    service = TopicTransitionService(_SimilarityClassifier(0.9))
    assert not service._confirmation_is_bound(state)


def test_stale_topic_sequence_cannot_overwrite_newer_state():
    row = build_topic_transition_corpus()[0]
    state = _state(row).model_copy(update={"topic_transition_sequence": 8, "version": 4})
    decision = TopicTransitionService(_SimilarityClassifier(0.9)).classify(
        state=state, utterance="10:00", turn_id="turn-9", language="en"
    )
    assert decision.transition_sequence == 9
    assert decision.state_version == 4


def test_real_multilingual_classifier_distinguishes_semantics_with_bounded_latency():
    classifier = get_topic_classifier()
    assert classifier.fallback_active is False
    for _ in range(20):
        scores = classifier.similarities(
            "Make it Friday instead",
            ["Schedule a meeting with Stephen tomorrow"],
        )
        assert len(scores) == 3
    summary = classifier.latency_summary()
    assert summary["p95_ms"] is not None
    assert summary["p95_ms"] < 25

    row = build_topic_transition_corpus()[0]
    state = _state(row).model_copy(
        update={
            "active_topic": TopicState(
                topic_id="meeting-query",
                title="What meetings do I have today?",
                active_goal="query_meetings",
            )
        }
    )
    decision = TopicTransitionService(classifier).classify(
        state=state,
        utterance="Create a meeting for today",
        turn_id="new-intent",
        language="en",
    )
    assert decision.classification == TopicTransitionClassification.NEW_RELATED_SUBTOPIC
    assert decision.reason_code == "same_entities_new_intent"


class _SlowSimilarityClassifier(_SimilarityClassifier):
    def similarities(self, utterance: str, candidates: list[str]) -> list[float]:
        time.sleep(0.03)
        return super().similarities(utterance, candidates)


class _TimeoutSimilarityClassifier(_SimilarityClassifier):
    def similarities(self, utterance: str, candidates: list[str]) -> list[float]:
        raise TimeoutError("configured classifier timeout expired")


def test_topic_classifier_timeout_fails_safe_without_cancelling_pending_action():
    row = next(item for item in build_topic_transition_corpus() if item.pending)
    state = _state(row)
    service = TopicTransitionService(_TimeoutSimilarityClassifier(0.9))
    decision = service.classify(
        state=state,
        utterance="Change it",
        turn_id="timeout-turn",
        language="en",
    )
    policy = service.apply_policy(state, decision, "Change it", "en")
    assert decision.classification == TopicTransitionClassification.AMBIGUOUS_TRANSITION
    assert decision.reason_code == "classifier_timeout"
    assert decision.requires_clarification is True
    assert policy.pending_action is not None


def test_slow_completed_topic_classifier_keeps_semantic_decision():
    row = build_topic_transition_corpus()[0]
    state = _state(row)
    service = TopicTransitionService(_SlowSimilarityClassifier(0.9))
    decision = service.classify(
        state=state,
        utterance="Change it to Friday",
        turn_id="slow-complete-turn",
        language="en",
    )
    assert decision.classification != TopicTransitionClassification.AMBIGUOUS_TRANSITION
    assert decision.reason_code != "classifier_timeout"
