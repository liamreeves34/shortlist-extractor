"""Step 6.2: fine-tune the student (Qwen3-1.7B) with LoRA on the teacher's labels.

Input: data/sft/train.jsonl and val.jsonl from pipeline/build_sft.py. Each line is a chat:
system (the student prompt), user (the posting), assistant (the teacher's JSON answer).

What happens, in order:
1. Load the base model in bf16 and freeze all of its 1.7B weights.
2. Add LoRA adapters: small extra matrices next to every linear layer. Only these train,
   about 1% as many numbers as the full model, which is why it fits on a 16 GB card and
   why the result (the adapter) is tens of MB instead of gigabytes.
3. Turn each example into token IDs, and mark the prompt tokens (system + posting) with
   -100 in the labels. -100 means "don't grade this token", so the loss, the number the
   training pushes down, only measures how well the model writes the teacher's answer.
   This is "loss masking".
4. Train for 2 epochs (2 passes over the data). Every 50 steps, measure the loss on the
   176 validation examples, which come from organizations the model never trains on.
   Keep the checkpoint with the lowest validation loss.
5. Save only the adapter, plus run_info.json with every setting and the final losses.

Why a plain script and not a notebook: the run takes about an hour, writes its progress to
a log, and keeps going if VS Code closes. Everything worth reading is in this file.

Run from the project root (training packages: uv sync --group train):
    uv run --group train python training/train_lora.py --smoke    # 10 steps, ~2 minutes
    uv run --group train python training/train_lora.py            # the real run
Output: models/student-lora/ (gitignored; upload the adapter to the HF Hub in step 6.3).
"""

import argparse
import json
import random
import time
from pathlib import Path

import torch
from peft import LoraConfig, get_peft_model
from transformers import (
    AutoModelForCausalLM,
    AutoTokenizer,
    DataCollatorForSeq2Seq,
    Trainer,
    TrainingArguments,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SFT = PROJECT_ROOT / "data" / "sft"

BASE_MODEL = "Qwen/Qwen3-1.7B"

# ---------- the settings you'll be asked to defend ----------
SETTINGS = {
    # LoRA
    "lora_r": 16,  # rank: the size of each adapter matrix. 16 is plenty for one fixed-format task
    "lora_alpha": 32,  # how strongly the adapter's changes count; 2 x r is the usual default
    "lora_dropout": 0.05,  # randomly drops 5% of adapter inputs while training, against overfitting
    # Every linear layer in attention (q, k, v, o) and the MLP (gate, up, down). Adapting all of
    # them works better than attention alone, for little extra memory.
    "target_modules": ["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"],
    # Optimization
    "learning_rate": 2e-4,  # typical for LoRA; full fine-tuning uses ~10x smaller
    "epochs": 2,  # enough to learn the format without memorizing the training postings
    "batch_size": 1,  # one example per forward pass: postings are long and vary in length
    "grad_accum": 16,  # add up 16 examples' gradients before each update = effective batch 16
    "warmup_ratio": 0.03,  # ramp the learning rate up over the first 3% of steps
    "scheduler": "cosine",  # then lower it smoothly toward 0 by the end
    # Longest example is ~18k characters, about 5k tokens. Anything over this is skipped
    # (and counted), never cut off: a cut-off answer would teach the model to stop mid-JSON.
    "max_length": 6144,
    "eval_every": 50,  # steps between validation checks
    "seed": 3340,
}


def load_jsonl(path, limit=None):
    with open(path, encoding="utf-8") as file:
        rows = [json.loads(line) for line in file if line.strip()]
    return rows[:limit] if limit else rows


def prompt_text(tokenizer, messages):
    """The system + user turns, ending where the assistant's answer starts.

    enable_thinking=False: Qwen3 can "think" in <think> tags before answering. The student
    answers in JSON directly, so the template adds an empty think block and the model learns
    to skip it. student.py must build its prompt with this exact same call.
    """
    return tokenizer.apply_chat_template(
        messages[:2], tokenize=False, add_generation_prompt=True, enable_thinking=False
    )


def encode(example, tokenizer, max_length):
    """Token IDs for prompt + answer, with the prompt masked out of the loss."""
    prompt_ids = tokenizer(prompt_text(tokenizer, example["messages"]), add_special_tokens=False)[
        "input_ids"
    ]
    # The answer ends with the end-of-turn token, so the model learns when to stop
    answer = example["messages"][2]["content"] + "<|im_end|>"
    answer_ids = tokenizer(answer, add_special_tokens=False)["input_ids"]
    input_ids = prompt_ids + answer_ids
    if len(input_ids) > max_length:
        return None
    return {
        "input_ids": input_ids,
        "attention_mask": [1] * len(input_ids),
        "labels": [-100] * len(prompt_ids) + answer_ids,  # -100 = not graded
    }


class ListDataset(torch.utils.data.Dataset):
    def __init__(self, items):
        self.items = items

    def __len__(self):
        return len(self.items)

    def __getitem__(self, index):
        return self.items[index]


def encode_all(rows, tokenizer, max_length):
    encoded = [encode(row, tokenizer, max_length) for row in rows]
    kept = [item for item in encoded if item is not None]
    lengths = sorted(len(item["input_ids"]) for item in kept)
    stats = {
        "examples": len(kept),
        "skipped_too_long": len(encoded) - len(kept),
        "tokens_total": sum(lengths),
        "tokens_median": lengths[len(lengths) // 2] if lengths else 0,
        "tokens_max": lengths[-1] if lengths else 0,
    }
    return ListDataset(kept), stats


def main():
    parser = argparse.ArgumentParser(description="LoRA fine-tune the student.")
    parser.add_argument("--smoke", action="store_true", help="tiny run to check everything works")
    parser.add_argument("--model", default=BASE_MODEL)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()

    settings = dict(SETTINGS)
    out = args.out or PROJECT_ROOT / "models" / ("student-smoke" if args.smoke else "student-lora")
    random.seed(settings["seed"])
    torch.manual_seed(settings["seed"])

    if not torch.cuda.is_available():
        raise SystemExit("No GPU visible. Run: uv sync --group train, then check nvidia-smi.")

    tokenizer = AutoTokenizer.from_pretrained(args.model)
    tokenizer.padding_side = "right"

    train_rows = load_jsonl(SFT / "train.jsonl", limit=48 if args.smoke else None)
    val_rows = load_jsonl(SFT / "val.jsonl", limit=16 if args.smoke else None)
    meta = json.loads((SFT / "meta.json").read_text(encoding="utf-8"))
    train_set, train_stats = encode_all(train_rows, tokenizer, settings["max_length"])
    val_set, val_stats = encode_all(val_rows, tokenizer, settings["max_length"])
    print("train:", train_stats)
    print("val:  ", val_stats)

    # 1. The base model, frozen. bf16 = 16-bit numbers with float32's range: half the memory
    #    of float32, and the 5070 Ti does math in it natively.
    model = AutoModelForCausalLM.from_pretrained(
        args.model, dtype=torch.bfloat16, attn_implementation="sdpa"
    )
    model.config.use_cache = False  # the generation cache is useless during training

    # 2. The adapters. get_peft_model freezes every original weight and adds the new ones.
    lora = LoraConfig(
        r=settings["lora_r"],
        lora_alpha=settings["lora_alpha"],
        lora_dropout=settings["lora_dropout"],
        target_modules=settings["target_modules"],
        task_type="CAUSAL_LM",
    )
    model = get_peft_model(model, lora)
    trainable, total = model.get_nb_trainable_parameters()
    print(f"trainable parameters: {trainable:,} of {total:,} ({100 * trainable / total:.2f}%)")

    training_args = TrainingArguments(
        output_dir=str(out / "checkpoints"),
        num_train_epochs=settings["epochs"],
        max_steps=10 if args.smoke else -1,
        per_device_train_batch_size=settings["batch_size"],
        per_device_eval_batch_size=1,
        gradient_accumulation_steps=2 if args.smoke else settings["grad_accum"],
        learning_rate=settings["learning_rate"],
        lr_scheduler_type=settings["scheduler"],
        warmup_steps=settings["warmup_ratio"],  # a float under 1 means "this share of all steps"
        bf16=True,
        # Recompute activations during the backward pass instead of storing them all:
        # slower (~30%) but it's what lets 6k-token examples fit in 16 GB.
        activation_checkpointing=True,
        activation_checkpointing_kwargs={"use_reentrant": False},
        logging_steps=1 if args.smoke else 10,
        eval_strategy="steps",
        eval_steps=5 if args.smoke else settings["eval_every"],
        save_strategy="steps",
        save_steps=5 if args.smoke else settings["eval_every"],
        save_total_limit=2,
        load_best_model_at_end=True,  # keep the checkpoint with the lowest validation loss
        metric_for_best_model="eval_loss",
        greater_is_better=False,
        report_to="none",
        seed=settings["seed"],
        dataloader_num_workers=2,
    )

    trainer = Trainer(
        model=model,
        args=training_args,
        train_dataset=train_set,
        eval_dataset=val_set,
        # Pads each batch to its longest example; padded label positions get -100 too
        data_collator=DataCollatorForSeq2Seq(tokenizer, label_pad_token_id=-100),
        processing_class=tokenizer,
    )

    started = time.time()
    trainer.train()
    final = trainer.evaluate()
    minutes = (time.time() - started) / 60

    # 5. Save only the adapter (adapter_model.safetensors + adapter_config.json)
    out.mkdir(parents=True, exist_ok=True)
    model.save_pretrained(out)
    tokenizer.save_pretrained(out)
    history = [
        {k: v for k, v in entry.items() if k in ("step", "epoch", "loss", "eval_loss")}
        for entry in trainer.state.log_history
    ]
    run_info = {
        "base_model": args.model,
        "smoke": args.smoke,
        "settings": settings,
        "trainable_parameters": trainable,
        "total_parameters": total,
        "train": train_stats,
        "val": val_stats,
        "best_eval_loss": trainer.state.best_metric,
        "final_eval_loss": final.get("eval_loss"),
        "minutes": round(minutes, 1),
        "gpu": torch.cuda.get_device_name(0),
        "peak_gpu_memory_gb": round(torch.cuda.max_memory_allocated() / 2**30, 2),
        "student_prompt_hash": meta.get("student_prompt_hash"),
        "with_evidence": meta.get("with_evidence"),
        "history": history,
    }
    (out / "run_info.json").write_text(json.dumps(run_info, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in run_info.items() if k != "history"}, indent=2))
    print(f"Adapter saved to {out}")


if __name__ == "__main__":
    main()
