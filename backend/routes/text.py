from fastapi import APIRouter, Request

from .. import groq_service
from ..rate_limit import analysis_limit
from ..schemas import AnalysisResult, TextRequest

MAX_TEXT_BODY_BYTES = 64 * 1024

router = APIRouter()


@router.post("/text", response_model=AnalysisResult, max_body_size=MAX_TEXT_BODY_BYTES)
@analysis_limit
async def analyze_text(request: Request, body: TextRequest) -> AnalysisResult:
    return await groq_service.analyze_text(body.text)
