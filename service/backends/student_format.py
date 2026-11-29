"""The student's input and output format, with no PyTorch import (so tests run anywhere).

Training (pipeline/build_sft.py + training/train_lora.py) and serving (student.py) must
agree exactly on three things, and all three live here:

1. The system prompt: student_prompt.md, plus EVIDENCE_NOTE because the student was trained
   to answer with evidence. Its SHA-256 must equal `student_prompt_hash` in the adapter's
   run_info.json; student.py checks that when it loads.
2. The user turn: the posting (header + body, render_posting) inside <posting> tags.
3. The answer: one JSON object, every field as {"value": ..., "evidence": ...}, in
   ALL_FIELDS order.

The rest turns the model's raw answer into per-field values, evidence, a confidence and a
review flag.
"""

import hashlib
import json
import re
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from service.backends.teacher import FIELD_TYPES, review_reasons, tidy
from service.schemas import ALL_FIELDS, Pay

STUDENT_PROMPT = Path(__file__).resolve().parent / "student_prompt.md"

EVIDENCE_NOTE = (
    'Write each key as {"value": <the value>, "evidence": <the shortest passage from the '
    "posting that supports it, copied exactly, or null when the value is not stated>}."
)

# Each field's "not stated" value (labeling guide), used when the answer can't be read
NOT_STATED = {
    "title": "",
    "organization": "",
    "location": None,
    "start_term": None,
    "deadline": None,
    "deadline_type": "NONE_MENTIONED",
    "degree_levels": [],
    "citizenship": "NONE_MENTIONED",
    "clearance": "NONE_MENTIONED",
    "work_mode": "NONE_MENTIONED",
    "pay": None,
    "skills": [],
}

# A field goes to review when the least likely token in its value (field_confidence) is below
# this. Uncalibrated (Stage 7 was cut): a starting point chosen so a field is flagged when the
# model was close to writing something else.
REVIEW_BELOW = 0.85

_VALIDATORS = {field: TypeAdapter(kind) for field, kind in FIELD_TYPES.items()}


def system_prompt(with_evidence: bool = True) -> str:
    """The exact system prompt the student was trained with."""
    prompt = STUDENT_PROMPT.read_text(encoding="utf-8").strip()
    return prompt + "\n\n" + EVIDENCE_NOTE if with_evidence else prompt


def prompt_hash(prompt: str) -> str:
    return hashlib.sha256(prompt.encode()).hexdigest()


def messages(text: str, prompt: str) -> list[dict]:
    """System + user turns, the same shape as every training example."""
    return [
        {"role": "system", "content": prompt},
        {"role": "user", "content": f"<posting>\n{text}\n</posting>"},
    ]


_DECODER = json.JSONDecoder()
_KEY = re.compile(r'\s*,?\s*"\w+"\s*:\s*')  # one `"key": ` inside an object


def _content(answer: str, start: int, end: int) -> list[tuple[int, int]]:
    """The parts of one JSON value the model actually chose, as (start, end) offsets.

    Quotes and brackets are forced by the format (always ~1.0), so they're trimmed off a
    non-empty string or list. An object (pay) is split into its values, skipping its keys.
    """
    first = answer[start]
    if first == "{":
        parts, pos = [], start + 1
        while match := _KEY.match(answer, pos, end):
            _, pos = _DECODER.raw_decode(answer, match.end())
            parts += _content(answer, match.end(), pos)
        return parts
    if first in '"[' and end - start > 2:  # not "" or []: writing those IS the choice
        return [(start + 1, end - 1)]
    return [(start, end)]


def value_spans(answer: str) -> dict[str, list[tuple[int, int]]]:
    """Where each field's value sits in the raw answer, as (start, end) character offsets.

    The answer looks like {"title": {"value": "Data Intern", "evidence": ...}, ...}. For each
    field, find `"<field>": {"value": ` and let the JSON decoder read exactly one value from
    there; its end position closes the span. _content then trims it to the parts that matter.
    Fields that can't be found are left out.
    """
    spans = {}
    for field in ALL_FIELDS:
        match = re.search(rf'"{field}"\s*:\s*\{{\s*"value"\s*:\s*', answer)
        if not match:
            continue
        try:
            _, end = _DECODER.raw_decode(answer, match.end())
        except json.JSONDecodeError:
            continue
        spans[field] = _content(answer, match.end(), end)
    return spans


def field_confidence(
    spans: dict[str, list[tuple[int, int]]],
    token_offsets: list[tuple[int, int]],
    token_probs: list[float],
) -> dict[str, float]:
    """Probability of the least likely token that wrote each field's value.

    token_offsets[i] is the (start, end) characters token i produced in the answer, and
    token_probs[i] the probability the model gave that token when it chose it. A token
    counts for a field if it overlaps one of the field's spans. The minimum, not the average:
    one uncertain token (US_CITIZEN or NONE_MENTIONED?) decides a category, and an average
    would let the sure tokens around it outvote it.
    """
    confidence = {}
    for field, parts in spans.items():
        probs = [
            prob
            for (tok_start, tok_end), prob in zip(token_offsets, token_probs, strict=True)
            if any(tok_start < end and tok_end > start for start, end in parts)
        ]
        if probs:
            confidence[field] = min(probs)
    return confidence


def parse_answer(answer: str) -> dict | None:
    """The answer as a dict, or None if it isn't one JSON object."""
    try:
        parsed = json.loads(answer)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def read_fields(parsed: dict | None) -> tuple[dict, dict, dict]:
    """(values, evidence, problems) for every field, with bad or missing values replaced.

    A value that doesn't fit its field's type (a made-up category, a list where text belongs)
    becomes the field's "not stated" value and gets a problem, so it goes to review instead
    of reaching the app.
    """
    values, evidence, problems = {}, {}, {}
    for field in ALL_FIELDS:
        entry = (parsed or {}).get(field)
        problems[field] = []
        if not isinstance(entry, dict) or "value" not in entry:
            values[field], evidence[field] = NOT_STATED[field], None
            problems[field].append("missing from the model's answer")
            continue
        try:
            value = _VALIDATORS[field].validate_python(entry["value"])
        except ValidationError:
            values[field], evidence[field] = NOT_STATED[field], None
            problems[field].append("value isn't allowed for this field")
            continue
        values[field] = tidy(field, value)
        quote = entry.get("evidence")
        evidence[field] = quote if isinstance(quote, str) and quote.strip() else None
    return values, evidence, problems


def needs_review(values, evidence, problems, confidence, text) -> dict[str, list[str]]:
    """Why each field needs a person: the teacher's checks, plus parsing and low confidence."""
    reasons = review_reasons(values, evidence, [], text)  # quote found? real date? etc.
    for field in ALL_FIELDS:
        reasons[field] = problems[field] + reasons[field]
        if field not in confidence:
            if not problems[field]:  # unreadable fields already say why
                reasons[field].append("confidence unknown")
        elif confidence[field] < REVIEW_BELOW:
            reasons[field].append(f"low confidence ({confidence[field]:.2f})")
    return reasons


def as_plain(value):
    """Pay model -> dict, for logs."""
    return value.model_dump() if isinstance(value, Pay) else value
