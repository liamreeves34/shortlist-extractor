"""Package the postings and the teacher's labels for the Shortlist app, in one file.

The app's database is a local, rebuildable copy on each machine. This file is the thing to
keep: any teammate (or the demo laptop) loads it with
    python manage.py import_extractions extractions.jsonl.gz
and gets every posting we collected, with the labels we already paid the teacher for.

One JSON line per collected posting (data/manifests/collected.jsonl, 2,802 postings):
    provider, token, external_id, url, title, organization, location_raw, updated_at,
    text, content_hash, structured   the posting exactly as /v1/sources/fetch returns it
    fetched_at                       when we collected it
    source_organization              a readable employer name (see below)
    labels                           the teacher's answer, or null if it never labeled this
                                     posting (the test and calibration splits)

labels = {
    "model_version": "teacher-2",
    "fields":       {12 field values, the teacher.jsonl format},
    "evidence":     {field: the teacher's quote, or null},
    "needs_review": [fields the teacher's checks flagged],
}

source_organization: the job board's own name for an employer is often its URL slug
("geocomply-2"). The teacher wrote real names ("GeoComply") into `organization`, so the most
common one across an employer's postings becomes its display name.

The file holds the full text of public job postings. Keep it out of git (data/ is ignored);
share it with the team directly.

Run from the project root:
    uv run python -m pipeline.export_for_app
Writes data/export/extractions.jsonl.gz.
"""

import gzip
import json
from collections import Counter, defaultdict
from pathlib import Path

from pipeline.build_sft import evidence_by_hash, newest_by_hash

PROJECT_ROOT = Path(__file__).resolve().parent.parent
RAW = PROJECT_ROOT / "data" / "raw"
COLLECTED = PROJECT_ROOT / "data" / "manifests" / "collected.jsonl"
TEACHER_LABELS = PROJECT_ROOT / "data" / "labels" / "teacher.jsonl"
OUT = PROJECT_ROOT / "data" / "export" / "extractions.jsonl.gz"

# The posting as /v1/sources/fetch returns it (service.schemas.SourcePosting), plus provenance
POSTING_KEYS = (
    "provider",
    "token",
    "external_id",
    "url",
    "title",
    "organization",
    "location_raw",
    "updated_at",
    "text",
    "content_hash",
    "structured",
    "fetched_at",
)


def display_names(postings, labels):
    """(provider, token) -> the teacher's most common organization name for that employer."""
    names = defaultdict(Counter)
    for posting in postings:
        label = labels.get(posting["content_hash"])
        name = (label or {}).get("fields", {}).get("organization")
        if name:
            names[(posting["provider"], posting["token"])][name] += 1
    return {key: counter.most_common(1)[0][0] for key, counter in names.items()}


def main() -> None:
    with open(COLLECTED, encoding="utf-8") as file:
        hashes = [json.loads(line)["hash"] for line in file if line.strip()]

    postings = []
    for posting_hash in hashes:
        raw = json.loads((RAW / f"{posting_hash.removeprefix('sha256:')}.json").read_text("utf-8"))
        posting = {key: raw.get(key) for key in POSTING_KEYS}
        posting["structured"] = posting["structured"] or {}
        postings.append(posting)

    teacher = newest_by_hash(TEACHER_LABELS)
    evidence = evidence_by_hash()
    names = display_names(postings, teacher)

    OUT.parent.mkdir(parents=True, exist_ok=True)
    labeled = 0
    with gzip.open(OUT, "wt", encoding="utf-8") as file:
        for posting in postings:
            label = teacher.get(posting["content_hash"])
            if label:
                labeled += 1
                posting["labels"] = {
                    "model_version": label["model_version"],
                    "fields": label["fields"],
                    "evidence": evidence.get(posting["content_hash"], {}),
                    "needs_review": label.get("needs_review", []),
                }
            else:
                posting["labels"] = None
            key = (posting["provider"], posting["token"])
            posting["source_organization"] = names.get(key) or posting["organization"]
            file.write(json.dumps(posting, ensure_ascii=False) + "\n")

    size_mb = OUT.stat().st_size / 2**20
    print(f"{len(postings)} postings, {labeled} with teacher labels, {len(names)} employer names")
    print(f"Wrote {OUT} ({size_mb:.1f} MB)")


if __name__ == "__main__":
    main()
