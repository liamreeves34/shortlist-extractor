# Training the student (Stage 6)

The student is Qwen3-1.7B with a LoRA adapter, trained to copy the teacher's labels.

## Steps

```bash
uv sync --group train                                          # CUDA PyTorch + training libraries
uv run python -m pipeline.build_sft                            # data/sft/{train,val}.jsonl, meta.json
uv run --group train python training/train_lora.py --smoke     # 10 steps, checks the setup
uv run --group train python training/train_lora.py             # the real run -> models/student-lora/
uv run --group train hf upload <user>/shortlist-student-lora models/student-lora . --exclude "checkpoints/*"
```

Never run a bare `uv sync` afterwards: it removes the `train` group. Use `uv sync --group train`.

## The run behind v0.5.0

| | |
| --- | --- |
| Base model | `Qwen/Qwen3-1.7B` |
| Adapter | [`liamreeves34/shortlist-student-lora`](https://huggingface.co/liamreeves34/shortlist-student-lora), commit `16c61de` |
| Data | 2,451 training / 176 validation examples (validation = 31 held-out employers), answers with evidence quotes |
| LoRA | r=16, alpha=32, dropout 0.05, all 7 linear layers per block; 17.4 M trainable (1.00%) |
| Training | 2 epochs, LR 2e-4 cosine, 3% warmup, effective batch 16, bf16, activation checkpointing |
| Hardware / time | RTX 5070 Ti (16 GB), 42.5 min, peak 10.2 GB |
| Validation loss | 0.0389 (step 50) → 0.0283 (epoch 1.3) → **0.0275** (end); flat in epoch 2, so no third epoch |

Every setting and the full loss history are in the adapter's `run_info.json`.

## Serving on CPU (the ML image, Stage 6.5)

Measured with the image's exact dependencies (`uv sync --no-dev --group ml`: CPU-only PyTorch
2.15, no CUDA libraries), 6 CPU threads, 5 test postings:

| | |
| --- | --- |
| Dependencies | 1.0 GB (PyTorch 744 MB) |
| Model load | 13 s from cache (first start also downloads ~3.5 GB) |
| Latency per posting | p50 40 s, p95 47 s (~7.7 generated tokens/s) |
| Peak RAM | 4.2 GB |

That's fine for background jobs (a few new postings a day) and why the app's client waits up to
300 s (`EXTRACTOR_TIMEOUT`). Bulk extraction of many postings runs on the GPU instead (~6 s each).

## Accuracy

On the 93 hand-labeled test postings the student matches the teacher within the 95% intervals on
every field; see `eval/results.md`.
