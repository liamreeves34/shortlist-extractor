"""Tests for the student's prompt and answer handling. No PyTorch needed."""

import json

from service.backends.student_format import (
    EVIDENCE_NOTE,
    NOT_STATED,
    REVIEW_BELOW,
    field_confidence,
    messages,
    needs_review,
    parse_answer,
    prompt_hash,
    read_fields,
    system_prompt,
    value_spans,
)
from service.schemas import ALL_FIELDS, Pay

# The hash of the prompt models/student-lora was trained with (data/sft/meta.json).
# If this test fails, student_prompt.md or EVIDENCE_NOTE changed and the adapter no longer
# matches: retrain, or undo the edit.
TRAINED_PROMPT_HASH = "b82d0c98b0b89743e328a5428431ff1bfa6097967421cbaff8f6fd445061a94c"

TEXT = (
    "Data Intern\nOrganization: Acme\nLocation: Austin, TX\n\n"
    "Must be a U.S. person. Pay: $25-$30 per hour. Python and SQL. Summer 2027."
)


def answer(**overrides):
    fields = {
        "title": {"value": "Data Intern", "evidence": "Data Intern"},
        "organization": {"value": "Acme", "evidence": "Organization: Acme"},
        "location": {"value": "Austin, TX", "evidence": "Location: Austin, TX"},
        "start_term": {"value": "Summer 2027", "evidence": "Summer 2027."},
        "deadline": {"value": None, "evidence": None},
        "deadline_type": {"value": "NONE_MENTIONED", "evidence": None},
        "degree_levels": {"value": [], "evidence": None},
        "citizenship": {"value": "US_PERSON", "evidence": "Must be a U.S. person."},
        "clearance": {"value": "NONE_MENTIONED", "evidence": None},
        "work_mode": {"value": "NONE_MENTIONED", "evidence": None},
        "pay": {
            "value": {"min": 25, "max": 30, "period": "HOUR", "currency": "USD"},
            "evidence": "Pay: $25-$30 per hour.",
        },
        "skills": {"value": ["Python", "SQL"], "evidence": "Python and SQL."},
    }
    fields.update(overrides)
    return json.dumps(fields)


def test_system_prompt_matches_the_trained_adapter():
    assert prompt_hash(system_prompt()) == TRAINED_PROMPT_HASH


def test_system_prompt_ends_with_the_evidence_note():
    assert system_prompt().endswith(EVIDENCE_NOTE)
    assert EVIDENCE_NOTE not in system_prompt(with_evidence=False)


def test_messages_wrap_the_posting_like_training():
    chat = messages("Body.", "PROMPT")
    assert chat == [
        {"role": "system", "content": "PROMPT"},
        {"role": "user", "content": "<posting>\nBody.\n</posting>"},
    ]


def test_value_spans_cover_only_what_the_model_chose():
    raw = answer(title={"value": "", "evidence": None})
    spans = value_spans(raw)
    assert set(spans) == set(ALL_FIELDS)

    def text(field):
        return [raw[start:end] for start, end in spans[field]]

    assert text("citizenship") == ["US_PERSON"]  # quotes trimmed
    assert text("pay") == ["25", "30", "HOUR", "USD"]  # keys skipped
    assert text("skills") == ['"Python", "SQL"']  # brackets trimmed
    assert text("deadline") == ["null"]
    assert text("title") == ['""']  # an empty string keeps its quotes
    assert text("degree_levels") == ["[]"]


def test_value_spans_skip_a_field_cut_off_mid_value():
    raw = answer()[: answer().index('"skills"') + 30]  # generation stopped early
    spans = value_spans(raw)
    assert "skills" not in spans
    assert "title" in spans


def test_field_confidence_is_the_least_likely_token_inside_each_value():
    spans = {"a": [(0, 4)], "b": [(4, 8)], "c": [(8, 10), (12, 14)]}
    offsets = [(0, 2), (2, 4), (4, 8), (8, 10), (10, 12), (12, 14)]
    probs = [1.0, 0.5, 0.2, 0.9, 0.1, 0.8]  # 0.1 sits between c's parts: not counted
    assert field_confidence(spans, offsets, probs) == {"a": 0.5, "b": 0.2, "c": 0.8}


def test_field_confidence_counts_a_token_that_straddles_two_values():
    spans = {"a": [(0, 3)], "b": [(3, 6)]}
    assert field_confidence(spans, [(0, 6)], [0.9]) == {"a": 0.9, "b": 0.9}


def test_read_fields_converts_and_tidies_values():
    raw = answer(
        degree_levels={"value": ["PHD", "BACHELOR"], "evidence": "x"},
        skills={"value": ["Python", "Python", "SQL"], "evidence": "Python and SQL."},
    )
    values, evidence, problems = read_fields(parse_answer(raw))
    assert isinstance(values["pay"], Pay)
    assert values["pay"].period == "HOUR"
    assert values["degree_levels"] == ["BACHELOR", "PHD"]  # guide order
    assert values["skills"] == ["Python", "SQL"]  # repeats dropped
    assert evidence["citizenship"] == "Must be a U.S. person."
    assert not any(problems.values())


def test_a_made_up_category_becomes_not_stated_and_is_flagged():
    raw = answer(citizenship={"value": "GREEN_CARD", "evidence": "x"})
    values, evidence, problems = read_fields(parse_answer(raw))
    assert values["citizenship"] == "NONE_MENTIONED"
    assert evidence["citizenship"] is None
    assert problems["citizenship"] == ["value isn't allowed for this field"]


def test_unreadable_answer_flags_every_field():
    assert parse_answer("not json {") is None
    values, _, problems = read_fields(None)
    assert values == NOT_STATED
    assert all(problems[field] for field in ALL_FIELDS)


def test_needs_review_flags_missing_quotes_and_low_confidence():
    raw = answer(skills={"value": ["Rust"], "evidence": "Rust experience."})  # not in TEXT
    values, evidence, problems = read_fields(parse_answer(raw))
    confidence = {field: 0.99 for field in ALL_FIELDS}
    confidence["location"] = REVIEW_BELOW - 0.1
    reasons = needs_review(values, evidence, problems, confidence, TEXT)
    assert reasons["skills"] == ["evidence not found in posting"]
    assert reasons["location"][0].startswith("low confidence")
    assert reasons["citizenship"] == []
    assert reasons["deadline"] == []  # not stated: no quote needed


def test_a_field_without_a_confidence_is_flagged():
    values, evidence, problems = read_fields(parse_answer(answer()))
    confidence = {field: 0.99 for field in ALL_FIELDS if field != "clearance"}
    reasons = needs_review(values, evidence, problems, confidence, TEXT)
    assert reasons["clearance"] == ["confidence unknown"]
