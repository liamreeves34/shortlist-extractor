#builder img that get's tossed after it's built
FROM python:3.12-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:0.13.4 /uv /uvx /bin/

WORKDIR /app

#tunrs all py files into bytecode as soon as the packages are installed then copies them to site-packages
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy

COPY pyproject.toml uv.lock ./

# Two images from one Dockerfile (Stage 6.5):
#   docker build -t shortlist-extractor .                              light: stub, rules, teacher
#   docker build --build-arg INSTALL_ML=true -t shortlist-extractor:ml .   + the student
# INSTALL_ML=true adds the `ml` group (pyproject.toml): PyTorch from the CPU-only index (no
# CUDA libraries, which would add gigabytes this container never uses), transformers, peft.
# No dev tools (pytest, ruff) either way, and never the `train` group.
ARG INSTALL_ML=false
RUN if [ "$INSTALL_ML" = "true" ]; then \
        uv sync --locked --no-dev --group ml; \
    else \
        uv sync --locked --no-dev; \
    fi

#-----------------------------------------------------------

#the img that gets shipped
FROM python:3.12-slim
WORKDIR /app

#only the finished env gets copied
COPY --from=builder /app/.venv /app/.venv

COPY service/ service/
COPY client/ client/

# The student's weights are NOT in the image: the base model (~3.5 GB) and the adapter are
# downloaded from the Hugging Face Hub on first start, into HF_HOME. Mount a volume there
# (compose.yaml: hf-cache) so it happens once. Pick the adapter with STUDENT_ADAPTER and pin
# it with STUDENT_ADAPTER_REVISION.
ENV PATH="/app/.venv/bin:$PATH" \
    EXTRACTOR_BACKEND=stub \
    CONNECTOR_MODE=stub \
    HF_HOME=/hf-cache \
    STUDENT_ADAPTER=liamreeves34/shortlist-student-lora

EXPOSE 8001

CMD ["uvicorn", "service.main:app", "--host", "0.0.0.0", "--port", "8001"]