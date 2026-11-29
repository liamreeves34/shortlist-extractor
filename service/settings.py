from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    EXTRACTOR_BACKEND: Literal["stub", "teacher", "student", "rules"] = "stub"
    EXTRACTOR_MODE: str = "stub"
    EXTRACTOR_URL: str = "http://localhost:8001"
    CONNECTOR_MODE: Literal["live", "stub"] = "stub"
    CONNECTOR_USER_AGENT: str = "Shortlist Extractor Service"
    # Teacher (Stage 5): a Claude deployment on Microsoft Foundry. Empty by default so the
    # other backends run without them; the teacher backend checks they're set.
    TEACHER_API_KEY: str = ""
    TEACHER_BASE_URL: str = ""
    TEACHER_MODEL: str = "claude-sonnet-4-6"
    # Student (Stage 6). STUDENT_ADAPTER is a local folder (relative to the project root) or a
    # Hugging Face Hub repo id; pin a Hub repo with STUDENT_ADAPTER_REVISION (a commit hash).
    STUDENT_BASE_MODEL: str = "Qwen/Qwen3-1.7B"
    STUDENT_ADAPTER: str = "models/student-lora"
    STUDENT_ADAPTER_REVISION: str = ""
    STUDENT_DEVICE: Literal["auto", "cpu", "cuda"] = "auto"
    STUDENT_DTYPE: Literal["bfloat16", "float32"] = "bfloat16"
    STUDENT_MAX_NEW_TOKENS: int = 1024  # answers with evidence run ~400 tokens, ~600 at most
    # Training dropped examples over 6144 tokens (prompt + answer): leave room for the answer
    STUDENT_MAX_INPUT_TOKENS: int = 5120
    STUDENT_CPU_THREADS: int = 0  # 0 = PyTorch's default (all cores)
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")


settings = Settings()
