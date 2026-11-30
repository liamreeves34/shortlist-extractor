# shortlist-extractor

Internship postings bury the facts that decide whether you can apply (deadline, citizenship, security clearance, degree level, pay) inside long descriptions. This service reads a posting and returns 12 facts as structured fields. Each answer comes with the sentence it was read from and a flag saying whether a person should check it.

It is also an experiment: **can a small open model, fine-tuned on a large model's labels and run on a CPU, read postings as well as the large model?** Three interchangeable backends answer the same API:

| Backend | What it is | Runs on |
| --- | --- | --- |
| `rules` | Regular expressions and keyword lists | Anywhere, instantly |
| `teacher` | A large hosted model (Claude Sonnet 4.6) with structured outputs, used once to label 2,627 training postings | Paid API |
| `student` | Qwen3-1.7B with a LoRA adapter trained on the teacher's labels | A CPU (or a GPU for bulk runs); free after training |

It is the extraction service behind [Shortlist](https://github.com/mxndo-man/Shortlist), a Django app where students track internships together. The app talks to it only over HTTP, through the small client in [`client/`](client/). The live app runs the `student` backend.

## Results

Scores on the held-out **test split**: 93 hand-labeled postings from 51 organizations that appear nowhere in training (at most 3 per organization). Brackets are 95% bootstrap intervals (1,000 resamples of postings).

| Metric | Rules | Teacher | Student |
| --- | --- | --- | --- |
| Citizenship macro-F1 | 0.711 [0.530, 0.922] | 1.000 [1.000, 1.000] | 0.915 [0.733, 1.000] |
| Citizenship accuracy | 0.957 [0.914, 0.989] | 1.000 [1.000, 1.000] | 0.989 [0.968, 1.000] |
| Clearance macro-F1 | 1.000 [1.000, 1.000] | 1.000 [1.000, 1.000] | 1.000 [1.000, 1.000] |
| Work mode macro-F1 | 0.590 [0.486, 0.682] | 0.885 [0.813, 0.943] | 0.850 [0.773, 0.911] |
| Deadline type macro-F1 | 0.952 [0.825, 1.000] | 1.000 [1.000, 1.000] | 0.891 [0.708, 1.000] |
| Deadline exact match | 1.000 [1.000, 1.000] | 1.000 [1.000, 1.000] | 1.000 [1.000, 1.000] |
| Degree levels F1 | 0.923 [0.882, 0.960] | 0.909 [0.847, 0.962] | 0.960 [0.935, 0.982] |
| Location exact match | 0.247 [0.161, 0.333] | 0.871 [0.806, 0.935] | 0.839 [0.763, 0.903] |
| Start term exact match | 0.849 [0.774, 0.914] | 0.935 [0.882, 0.978] | 0.935 [0.882, 0.978] |
| Pay period accuracy | 0.667 [0.581, 0.763] | 1.000 [1.000, 1.000] | 1.000 [1.000, 1.000] |
| Skills F1 | 0.570 [0.494, 0.646] | 0.875 [0.829, 0.916] | 0.857 [0.805, 0.902] |
| Cost per 1,000 postings | $0 | ≈ $11 (measured) | $0 after training |
| Latency per posting | not timed (regular expressions) | not timed | CPU: p50 40 s, p95 47 s; GPU: ~6 s |
| Auto-accept rate | not measured | 66.0% of 2,627 postings | 32.6% of 175 postings (a different set) |

Every per-field score, including title and organization, is in [`eval/results.md`](eval/results.md).

**How to read it honestly:**
- **The student matches the teacher; it doesn't beat it.** Its interval overlaps the teacher's on every metric. With 93 test postings, only large differences can be shown, and the clearest ones are against the rules backend (work mode, location, skills, pay period).
- **Several perfect scores mostly mean "correctly found nothing."** Few test postings state a deadline, a clearance requirement or pay, and a correct "not stated" counts. Those 1.000s say little about hard cases.
- **The confidence score is not calibrated** (the calibration stage was cut for time). The student's score is the probability of the least likely token in its answer; the teacher's and the rules' are fixed placeholders. So a posting goes to a person because of checks (is the quote really in the posting? is the value allowed? is the date real?) plus, for the student, a score below 0.85. That threshold is also uncalibrated. The Shortlist app never shows the score as a percentage.
- **Cost** is computed from the token counts logged for 3,199 teacher calls (`data/teacher_runs/`, ~1,090 input, ~8,470 cached input and ~350 output tokens per call) at list prices ($3 / $15 per million input / output tokens, cached reads at 10%); prompt caching cut it from about $34 to $11 per 1,000. The whole labeling run cost about $35.
- **Latency** for the student was measured on 6 CPU threads over 5 test postings ([`training/README.md`](training/README.md)). That's slow for a live request but fine for background jobs, which is how the app uses it. The teacher's latency wasn't timed.
- **Auto-accept** = the share of postings with no field flagged for review, as stored in the Shortlist app. The student's 175 postings are the ones the teacher never labeled, not the same postings, so the two rates aren't directly comparable.

## Running it

You need [uv](https://docs.astral.sh/uv/) or Docker.

### With Docker (what the team app uses)

Two images are published for each release on `ghcr.io/liamreeves34/shortlist-extractor`:

| Tag | Contains | Size |
| --- | --- | --- |
| `<version>` (e.g. `0.5.1`) | The service with the `stub`, `rules` and `teacher` backends | small |
| `<version>-ml` (e.g. `0.5.1-ml`) | The same plus CPU PyTorch and the `student` backend | ~1.2 GB, plus ~3.5 GB of model downloaded on first start |

```bash
docker run -p 8001:8001 ghcr.io/liamreeves34/shortlist-extractor:0.5.1
```

Then open http://localhost:8001/docs to try every endpoint in the browser. By default it returns canned answers and never touches the network. The student, reading real job boards:

```bash
docker run -p 8001:8001 -v hf-cache:/hf-cache \
  -e EXTRACTOR_BACKEND=student -e CONNECTOR_MODE=live -e HF_HOME=/hf-cache \
  -e STUDENT_ADAPTER=liamreeves34/shortlist-student-lora \
  -e STUDENT_ADAPTER_REVISION=16c61ded393b21b99e0ebb8ac4efac88160b7fa7 \
  -e STUDENT_DEVICE=cpu \
  ghcr.io/liamreeves34/shortlist-extractor:0.5.1-ml
```

The first start downloads the base model and the adapter (pinned to the commit that was evaluated) and takes a few minutes; `GET /healthz` answers once the model is loaded.

### From source

```bash
uv sync
uv run uvicorn service.main:app --reload --port 8001
```

Settings come from environment variables, then a `.env` file in the project root, then the defaults. Copy [`.env.example`](.env.example) to `.env` to start. Never commit `.env`: it holds the teacher's API key.

| Variable | Values | Default | Controls |
| --- | --- | --- | --- |
| `EXTRACTOR_BACKEND` | `stub`, `rules`, `teacher`, `student` | `stub` | Who answers `/v1/extract` |
| `CONNECTOR_MODE` | `stub`, `live` | `stub` | Whether `/v1/sources/fetch` calls the real job boards |
| `CONNECTOR_USER_AGENT` | any string | `Shortlist Extractor Service` | The User-Agent sent to the job boards |
| `TEACHER_API_KEY`, `TEACHER_BASE_URL`, `TEACHER_MODEL` | | | The teacher backend's endpoint and model |
| `STUDENT_ADAPTER`, `STUDENT_ADAPTER_REVISION` | a local folder or Hub repo id; a commit | `models/student-lora`, none | Which LoRA adapter the student loads |
| `STUDENT_DEVICE` | `auto`, `cpu`, `cuda` | `auto` | Where the student runs |

The student needs the `ml` dependency group (`uv sync --group ml`, CPU PyTorch). Training needs the `train` group (CUDA PyTorch); see [`training/README.md`](training/README.md).

### Tests and checks

```bash
uv run ruff format . ; uv run ruff check . ; uv run pytest
```

The tests never touch the network: the job boards are replaced with fake ones that answer from fixture files. CI runs the same three commands on every pull request.

## The API

| Endpoint | Does |
| --- | --- |
| `GET /healthz` | Reports which backend and connector mode are active |
| `POST /v1/extract` | Takes `{"text": ...}` or `{"url": ...}` (exactly one), plus an optional `fields` list, and returns the fields |
| `POST /v1/sources/fetch` | Takes `{"provider": "greenhouse" \| "lever" \| "ashby", "token": ...}` and returns that employer's current internship postings |

Every extracted field comes back in the same shape:

```json
"citizenship": {
  "value": "US_CITIZEN",
  "confidence": 0.9,
  "needs_review": false,
  "evidence": "Must be a U.S. citizen.",
  "source": "rules"
}
```

The 12 fields are `title`, `organization`, `location`, `start_term`, `deadline`, `deadline_type`, `degree_levels`, `citizenship`, `clearance`, `work_mode`, `pay`, and `skills`. Their allowed values and definitions are in the [labeling guide](docs/labeling_guide.md).

The contract is published as JSON Schema in [`contract/`](contract/). The files are generated from [`service/schemas.py`](service/schemas.py) by `uv run python -m scripts.export_schema`, and a test fails if they drift from the code.

`url` only accepts Greenhouse, Lever, and Ashby job pages, so the service can't be pointed at arbitrary addresses.

## Method

### 1. Collecting postings

[`sources.yaml`](sources.yaml) lists 1,008 employer job boards (472 Greenhouse, 392 Ashby, 144 Lever). They were seeded from the links in a public community internship list ([`scripts/seed_sources.py`](scripts/seed_sources.py)), and only boards that answered were kept.

[`pipeline/collect.py`](pipeline/collect.py) fetches every board through the same connectors the service uses and saves each posting **once**, under its content hash. Duplicates collapse automatically, and a posting whose text changes gets a new file instead of overwriting the old one. Collection pauses one second between boards.

Raw posting text is employer content, so it is **not committed**. Only the manifests are committed, and they hold hashes and IDs only.

### 2. Splitting by organization

[`pipeline/build_dataset.py`](pipeline/build_dataset.py) splits the 2,802 collected postings **by organization**, not by posting: every company lands entirely in one split. Companies reuse posting templates, so a random split would put near-copies of the same posting in both training and test and inflate every score.

| Split | Postings | Organizations | Used for |
| --- | --- | --- | --- |
| `train_pool` | 2,627 | 534 | Teacher labels, then student training |
| `calibration` | 50 | 17 | Fitting confidence calibration (Stage 7); 34 hand-labeled |
| `test` | 125 | 51 | Final scores only; never trained or tuned on; 93 hand-labeled |

Details:
- **Fixed seed (42)**, recorded with the counts in [`data/manifests/split.json`](data/manifests/split.json), so the split is reproducible.
- **Only organizations with at most 10 postings go into calibration or test.** Otherwise a single big employer could fill half the test set.
- **Aliases merge name variants** of the same company (for example two spellings on two job boards) before splitting, so one company can't land on both sides.

The split manifests are in [`data/manifests/`](data/manifests/).

### 3. Gold labels

Calibration and test postings are labeled by hand with [`pipeline/label_gold.py`](pipeline/label_gold.py), following the rules in [`docs/labeling_guide.md`](docs/labeling_guide.md).

**At most 3 postings per organization are labeled** in each split: 93 of the 125 test postings and 34 of the 50 calibration postings, covering every organization. One test posting is skipped because the job board returned no description text. An employer's postings share most of their text, so a 4th posting from the same employer adds little information and would make the intervals look tighter than they are. Within an organization, the postings labeled are the first ones in manifest order; one test organization has 4, because they were labeled before the cap. Labels are written to `data/labels/gold.jsonl` along with the guide version they followed. The labeling script resumes where it left off.

### 4. Backends

- **Rules** ([`service/backends/rules.py`](service/backends/rules.py)): one small function per field. Category fields check patterns from most to least restrictive (for example, U.S. citizen before U.S. person before work-authorized). A match gets confidence 0.9 and the sentence it matched as evidence. No match falls back to a default with confidence 0.3 and `needs_review: true`.
- **Teacher** ([`service/backends/teacher.py`](service/backends/teacher.py)): Claude Sonnet 4.6 with structured outputs and the prompt in [`teacher_prompt.md`](service/backends/teacher_prompt.md), which follows the labeling guide. Each field comes back with a verbatim evidence quote, plus a list of fields the model is unsure of. The code then checks the answer (is the quote really in the posting? is the deadline a real date?) and flags those fields for review. It labeled the 2,627-posting training pool once ([`pipeline/label_teacher.py`](pipeline/label_teacher.py)); every call is logged in `data/teacher_runs/`.
- **Student** ([`service/backends/student.py`](service/backends/student.py)): Qwen3-1.7B with a LoRA adapter (rank 16 on all linear layers, 2 epochs, 17.4 M trainable parameters) trained on the teacher's answers *with* their evidence quotes ([`pipeline/build_sft.py`](pipeline/build_sft.py), [`training/train_lora.py`](training/train_lora.py)). Decoding is greedy, so the same posting always gets the same answer. Its confidence is the probability of the least likely token in each value; a field goes to review if the teacher's checks fail or that probability is below 0.85. The adapter is on the Hugging Face Hub ([`liamreeves34/shortlist-student-lora`](https://huggingface.co/liamreeves34/shortlist-student-lora)), and deployments pin the evaluated commit. Training details and the loss history: [`training/README.md`](training/README.md).

Every backend sees the posting the same way: the job board's title, organization and location as a short header, then the description ([`service/normalize.py`](service/normalize.py)). All backends implement the same interface ([`service/backends/base.py`](service/backends/base.py)), so the endpoint and the evaluation don't change when the backend does.

### 5. Evaluation

[`eval/run.py`](eval/run.py) scores any backend against the gold labels:

```bash
uv run python -m eval.run --backend rules --split test
```

| Field type | Fields | Metric |
| --- | --- | --- |
| Category | citizenship, clearance, work mode, deadline type | Accuracy and macro-F1 |
| Date | deadline | Exact match (a correct "no deadline" counts) |
| Set | degree levels, skills | Precision, recall, F1 |
| Pay | pay | Min, max, and period each exact |
| Short text | title, organization, location, start term | Exact after lowercasing and trimming |

Macro-F1 is reported alongside accuracy because most postings say nothing about citizenship or clearance. A backend that always answers "none mentioned" gets high accuracy and a poor macro-F1.

The 95% intervals come from 1,000 bootstrap resamples of the test postings with a fixed seed. With 93 postings they are wide, so two backends whose intervals overlap aren't shown to differ.

## Repository layout

```
service/      the FastAPI service (runs in the container)
  backends/   who answers /v1/extract: stub, rules, teacher, student
  connectors/ who answers /v1/sources/fetch: Greenhouse, Lever, Ashby
client/       the HTTP client the team app copies in
contract/     JSON Schemas generated from service/schemas.py
pipeline/     offline data work: collect, split, label (gold and teacher), build the
              training set, export for the app
training/     LoRA fine-tuning of the student, and its README
eval/         metrics, harness, and results
scripts/      schema export and source seeding
docs/         the labeling guide
data/         manifests, labels and teacher logs committed; raw postings local only
```

## Limitations

- **Small test set.** 93 labeled postings from 51 organizations (at most 3 per organization) gives wide confidence intervals. The results support large differences, not small ones.
- **One labeler.** The gold labels are a single person's judgment, guided by a written rubric. There is no inter-annotator agreement score.
- **Uncalibrated confidence.** The calibration stage was cut, so no confidence score here means "probability of being right". Review flags rest on checks and an untested threshold.
- **The student learns from the teacher.** Its ceiling is the teacher's accuracy, and teacher mistakes on the training pool are learned as if they were correct.
- **Snapshot in time.** Postings were collected in fall 2026, mostly for summer 2027 roles. Wording conventions drift.
- **Few positive examples for some fields.** Most postings give no deadline, clearance requirement or pay, so those scores rest on very few postings that state them.
- **Slow on a CPU.** About 40 seconds per posting: fine for background jobs, not for answering while someone waits.
- **Only three job boards.** Postings from Workday, iCIMS and company career sites aren't collected. Pasted text still works through `/v1/extract`.
- **U.S.-centric fields.** Citizenship and clearance categories follow U.S. rules.

## License

MIT. See [LICENSE](LICENSE).
