from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_TEXT_CHARS = 5000


class TextRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    text: str

    @field_validator("text")
    @classmethod
    def _validate_text(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("text must not be empty or whitespace-only")
        if len(v) > MAX_TEXT_CHARS:
            raise ValueError(f"text must be at most {MAX_TEXT_CHARS} characters")
        return v


class AnalysisResult(BaseModel):
    real_percent: int = Field(ge=0, le=100)
    fake_percent: int = Field(ge=0, le=100)
    description: str

    @model_validator(mode="after")
    def _sum_is_100(self) -> "AnalysisResult":
        if self.real_percent + self.fake_percent != 100:
            raise ValueError("real_percent and fake_percent must sum to 100")
        return self


class LLMRawResult(BaseModel):
    """Lenient shape of the model's JSON; normalized into AnalysisResult server-side."""

    model_config = ConfigDict(extra="ignore")

    real_percent: float | None = None
    fake_percent: float | None = None
    description: str = ""


class ErrorResponse(BaseModel):
    error: str
    message: str
