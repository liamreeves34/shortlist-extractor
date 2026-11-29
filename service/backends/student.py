"""Step 6.4: the student backend. Qwen3-1.7B plus our LoRA adapter, generating JSON.

Loading (once, at startup):
1. The base model (Qwen/Qwen3-1.7B, about 3.4 GB) from the Hugging Face Hub, or the local
   cache if it was downloaded before.
2. The LoRA adapter (67 MB): STUDENT_ADAPTER is either a local folder (models/student-lora)
   or a Hub repo ("<your-username>/shortlist-student-lora"), pinned with
   STUDENT_ADAPTER_REVISION so the service always runs the exact adapter that was evaluated.
   Unpinned, it loads the latest commit (with a warning). Either way model_version names the
   commit that was loaded.
3. merge_and_unload(): adds the adapter's small matrices into the base weights once, so
   inference runs at plain-model speed with no adapter overhead.

Each extract(text, fields):
1. Builds the same chat as training (student_format: system prompt, <posting> turn, chat
   template with thinking off).
2. Generates greedily (always the most likely next token): same input, same answer.
3. Reads the probability of every token it wrote. A field's confidence is the probability
   of the least likely token that wrote its value (uncalibrated; Stage 7 was cut).
4. Parses the JSON. A bad or missing value becomes the field's "not stated" value, with
   confidence 0, and is flagged for review, so a malformed answer never reaches the app.
5. Flags a field for review if its quote isn't in the posting, its date or term is malformed,
   or its confidence is under REVIEW_BELOW (the teacher's checks plus confidence).

The model always writes all 12 fields (that's how it was trained); extract() returns only the
requested ones.
"""

import json
import logging
import threading
from pathlib import Path

from fastapi import HTTPException

from service.backends.student_format import (
    as_plain,
    field_confidence,
    messages,
    needs_review,
    parse_answer,
    prompt_hash,
    read_fields,
    system_prompt,
    value_spans,
)
from service.schemas import ALL_FIELDS, FieldResult
from service.settings import settings

logger = logging.getLogger(__name__)
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


class StudentBackend:
    name = "student"

    def __init__(self):
        # Imported here, not at the top: only the ML image has PyTorch installed
        import torch
        from peft import PeftModel
        from transformers import AutoModelForCausalLM, AutoTokenizer

        self.torch = torch
        adapter = settings.STUDENT_ADAPTER
        local = PROJECT_ROOT / adapter
        if local.is_dir():
            source, revision, version = str(local), None, "local"
        elif adapter.startswith(("models/", "./", "/")):
            raise RuntimeError(
                f"No adapter folder at {local}. Set STUDENT_ADAPTER to a Hub repo id "
                "(<username>/shortlist-student-lora), or copy the adapter there."
            )
        else:
            from huggingface_hub import model_info

            source = adapter
            if not settings.STUDENT_ADAPTER_REVISION:
                logger.warning("STUDENT_ADAPTER_REVISION not set: loading the latest %s", adapter)
            # Turn the revision (or "latest") into one commit hash, and load everything from
            # that commit, so model_version says exactly which adapter is running
            revision = model_info(adapter, revision=settings.STUDENT_ADAPTER_REVISION or None).sha
            version = revision[:7]

        self.device = settings.STUDENT_DEVICE
        if self.device == "auto":
            self.device = "cuda" if torch.cuda.is_available() else "cpu"
        dtype = {"bfloat16": torch.bfloat16, "float32": torch.float32}[settings.STUDENT_DTYPE]
        if self.device == "cpu" and settings.STUDENT_CPU_THREADS:
            torch.set_num_threads(settings.STUDENT_CPU_THREADS)

        self.tokenizer = AutoTokenizer.from_pretrained(source, revision=revision)
        base = AutoModelForCausalLM.from_pretrained(settings.STUDENT_BASE_MODEL, dtype=dtype)
        model = PeftModel.from_pretrained(base, source, revision=revision)
        self.model = model.merge_and_unload().to(self.device).eval()

        self.prompt = system_prompt(with_evidence=True)
        self._check_prompt(source, revision)
        self.model_version = f"student-1@{version}"
        # One generation at a time: the API serves requests on several threads
        self._lock = threading.Lock()
        logger.info("Student loaded from %s on %s (%s)", source, self.device, dtype)

    def _check_prompt(self, source, revision):
        """Refuse to serve unless the prompt matches the one the adapter was trained with."""
        from huggingface_hub import hf_hub_download
        from huggingface_hub.errors import EntryNotFoundError, LocalEntryNotFoundError

        try:
            if Path(source).is_dir():
                info_path = Path(source) / "run_info.json"
            else:
                info_path = Path(hf_hub_download(source, "run_info.json", revision=revision))
            trained = json.loads(info_path.read_text(encoding="utf-8")).get("student_prompt_hash")
        except LocalEntryNotFoundError as error:  # offline and not cached (a subclass, so first)
            raise RuntimeError(
                f"Can't reach the Hub to read {source}/run_info.json, and it isn't cached. "
                "Connect once so it downloads, or use a local adapter folder."
            ) from error
        except (FileNotFoundError, EntryNotFoundError):  # other errors show as they are
            trained = None
        if not trained:
            raise RuntimeError(
                f"{source} has no run_info.json with a student_prompt_hash, so the prompt "
                "can't be checked. Upload run_info.json with the adapter."
            )
        if trained != prompt_hash(self.prompt):
            raise RuntimeError(
                "student_prompt.md differs from the prompt this adapter was trained with "
                f"({trained[:12]}...). Retrain, or restore the file."
            )

    def generate(self, text: str) -> tuple[str, list[tuple[int, int]], list[float]]:
        """The raw answer, each generated token's (start, end) in it, and its probability."""
        torch = self.torch
        chat = self.tokenizer.apply_chat_template(
            messages(text, self.prompt),
            tokenize=False,
            add_generation_prompt=True,
            enable_thinking=False,  # same as training: no <think> block
        )
        inputs = self.tokenizer(chat, return_tensors="pt", add_special_tokens=False)
        # Training never saw inputs this long, and a huge one would hold the lock for minutes.
        # FastAPI turns an HTTPException raised anywhere in a request into that status code.
        length = inputs["input_ids"].shape[1]
        if length > settings.STUDENT_MAX_INPUT_TOKENS:
            raise HTTPException(
                413,
                f"Posting too long for the student model ({length} tokens, "
                f"limit {settings.STUDENT_MAX_INPUT_TOKENS}).",
            )
        inputs = inputs.to(self.device)
        with self._lock, torch.inference_mode():
            try:
                out = self.model.generate(
                    **inputs,
                    max_new_tokens=settings.STUDENT_MAX_NEW_TOKENS,
                    do_sample=False,  # greedy: deterministic
                    temperature=None,  # unset the base model's sampling defaults
                    top_p=None,
                    top_k=None,
                    output_logits=True,
                    return_dict_in_generate=True,
                )
            except torch.cuda.OutOfMemoryError as error:
                torch.cuda.empty_cache()
                raise HTTPException(503, "The student model ran out of GPU memory.") from error
        new_ids = out.sequences[0, inputs["input_ids"].shape[1] :].tolist()
        # Probability of each chosen token: softmax over that step's logits
        probs = [
            torch.softmax(step[0].float(), dim=-1)[token].item()
            for step, token in zip(out.logits, new_ids, strict=True)
        ]
        # Drop the end-of-turn token and anything after it
        stop_ids = {self.tokenizer.convert_tokens_to_ids("<|im_end|>"), self.tokenizer.eos_token_id}
        keep = next((i for i, tok in enumerate(new_ids) if tok in stop_ids), len(new_ids))
        new_ids, probs = new_ids[:keep], probs[:keep]

        # Character offsets: decode growing prefixes, so multi-byte characters line up
        offsets, previous = [], ""
        for i in range(len(new_ids)):
            current = self.tokenizer.decode(new_ids[: i + 1], skip_special_tokens=True)
            offsets.append((len(previous), len(current)))
            previous = current
        return previous, offsets, probs

    def _read(self, text: str):
        """Generate, then (answer, values, evidence, problems, confidence, reasons, tokens)."""
        answer, offsets, probs = self.generate(text)
        values, evidence, problems = read_fields(parse_answer(answer))
        confidence = field_confidence(value_spans(answer), offsets, probs)
        # A replaced value isn't what the model wrote, so the model's confidence doesn't apply
        confidence = {field: c for field, c in confidence.items() if not problems[field]}
        reasons = needs_review(values, evidence, problems, confidence, text)
        return answer, values, evidence, problems, confidence, reasons, len(probs)

    def extract(self, text: str, fields: list[str]) -> dict[str, FieldResult]:
        answer, values, evidence, problems, confidence, reasons, _ = self._read(text)
        if any(problems[field] for field in ALL_FIELDS):
            logger.warning("Student answer had problems: %s", answer[:500])
        requested = fields or list(ALL_FIELDS)
        return {
            field: FieldResult(
                value=values[field],
                confidence=round(confidence.get(field, 0.0), 4),
                evidence=evidence[field],
                needs_review=bool(reasons[field]),
                source="model",
            )
            for field in ALL_FIELDS
            if field in requested
        }

    def explain(self, text: str) -> dict:
        """Everything about one extraction, for debugging and the bulk run's log."""
        answer, values, _, _, confidence, reasons, tokens = self._read(text)
        return {
            "answer": answer,
            "values": {field: as_plain(value) for field, value in values.items()},
            "confidence": confidence,
            "review_reasons": {field: why for field, why in reasons.items() if why},
            "tokens": tokens,
        }
