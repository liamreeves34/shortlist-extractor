from datetime import datetime
from typing import Literal, get_args

from pydantic import BaseModel, Field, model_validator

CONTRACT_VERSION = "1.0"
FieldName = Literal[
    "title",
    "organization",
    "location",
    "start_term",
    "deadline",
    "deadline_type",
    "degree_levels",
    "citizenship",
    "clearance",
    "work_mode",
    "pay",
    "skills",
]
ALL_FIELDS: tuple[str, ...] = get_args(FieldName)


# ---------- /v1/extract ----------


class ExtractRequest(BaseModel):
    text: str | None = Field(default=None, max_length=100_000)
    url: str | None = None
    fields: list[FieldName] | None = None  # None means "every field"
    # The job board's header for `text`. When `title` is set, the service puts the header
    # above the text (render_posting), the same input shape the backends were trained and
    # evaluated on. A URL request builds the header itself, so these go with `text` only.
    title: str | None = Field(default=None, max_length=500)
    organization: str | None = Field(default=None, max_length=300)
    location: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def exactly_one_input(self) -> "ExtractRequest":
        if (self.text is None) == (self.url is None):
            raise ValueError("Send exactly one of 'text' or 'url'.")
        header = (self.title, self.organization, self.location)
        if self.url is not None and any(part is not None for part in header):
            raise ValueError("'title', 'organization' and 'location' go with 'text', not 'url'.")
        if any(part is not None for part in header) and not (self.title and self.organization):
            raise ValueError("Send both 'title' and 'organization' to add the header.")
        return self


class Pay(BaseModel):
    min: float | None = None
    max: float | None = None
    period: Literal["HOUR", "YEAR", "UNKNOWN"] = "UNKNOWN"
    currency: str | None = None


class FieldResult(BaseModel):
    value: str | list[str] | Pay | None
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: str | None = None
    needs_review: bool
    source: Literal["model", "rules"]


class ExtractResponse(BaseModel):
    contract_version: str = CONTRACT_VERSION
    backend: str
    model_version: str
    fields: dict[FieldName, FieldResult]
    warnings: list[str] = []


# ---------- /v1/sources/fetch ----------
class FetchRequest(BaseModel):
    provider: Literal["greenhouse", "lever", "ashby"]
    token: str = Field(min_length=1, max_length=100)


class Structured(BaseModel):
    work_mode: str | None = None
    pay: Pay | None = None
    commitment: str | None = None
    deadline: str | None = None


class SourcePosting(BaseModel):
    external_id: str
    title: str
    organization: str
    location_raw: str | None = None
    url: str
    updated_at: datetime | None = None
    text: str
    content_hash: str
    structured: Structured = Structured()


class FetchResponse(BaseModel):
    provider: str
    token: str
    fetched_at: datetime
    postings: list[SourcePosting]


# ---------- /healthz ----------
class Health(BaseModel):
    status: Literal["ok"] = "ok"
    backend: str
    connector_mode: str
