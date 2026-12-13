from pydantic import BaseModel, Field, field_validator

MAX_TEXT_CHARS = 5000


class TextRequest(BaseModel):
    text: str = Field(max_length=MAX_TEXT_CHARS)

    @field_validator("text")
    @classmethod
    def not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("text must not be empty")
        return v


class AnalysisResult(BaseModel):
    """What the API returns. real_percent + fake_percent is always 100."""

    real_percent: int
    fake_percent: int
    description: str


class ModelOutput(BaseModel):
    """What we accept from the model (loose); turned into AnalysisResult afterwards."""

    real_percent: float | None = Field(default=None, allow_inf_nan=False)
    fake_percent: float | None = Field(default=None, allow_inf_nan=False)
    description: str = ""
