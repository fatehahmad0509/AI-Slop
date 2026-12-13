from fastapi import APIRouter, Request

from .. import groq_service
from ..cancel import run_until_disconnect
from ..rate_limit import analysis_limit, spend_shared_budgets
from ..schemas import AnalysisResult, TextRequest

router = APIRouter()


@router.post("/text", response_model=AnalysisResult)
@analysis_limit
async def analyze_text(request: Request, body: TextRequest) -> AnalysisResult:
    spend_shared_budgets(request)  # network unit: only for a valid body, right before Groq
    return await run_until_disconnect(request, groq_service.analyze_text(body.text))
