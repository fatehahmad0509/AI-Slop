from fastapi import APIRouter, File, Request, UploadFile
from starlette.concurrency import run_in_threadpool

from ..cancel import run_until_disconnect
from .. import groq_service, image_utils
from ..rate_limit import analysis_limit, analysis_slots, spend_shared_budgets
from ..schemas import AnalysisResult

router = APIRouter()


@router.post("/image", response_model=AnalysisResult)
@analysis_limit
async def analyze_image(request: Request, file: UploadFile = File(...)) -> AnalysisResult:
    image_utils.check_content_type(file.content_type)
    data = await image_utils.read_limited(file)
    # The body is complete: only now take one of the few decode + Groq slots (503 `busy` when all taken).
    with analysis_slots:
        b64 = await run_in_threadpool(image_utils.prepare_for_vision, data)
        spend_shared_budgets(request)  # network unit: only for a valid image, right before Groq
        return await run_until_disconnect(request, groq_service.analyze_image(b64))
