from fastapi import APIRouter, File, Request, UploadFile
from starlette.concurrency import run_in_threadpool

from .. import groq_service, image_utils
from ..errors import AppError
from ..rate_limit import analysis_limit
from ..schemas import AnalysisResult

# The image plus multipart overhead. Also enforced for chunked bodies, which have no Content-Length.
MAX_BODY_BYTES = image_utils.MAX_IMAGE_BYTES + 1024 * 1024

router = APIRouter()


@router.post("/image", response_model=AnalysisResult, max_body_size=MAX_BODY_BYTES)
@analysis_limit
async def analyze_image(request: Request, file: UploadFile = File(...)) -> AnalysisResult:
    image_utils.check_content_type(file.content_type)
    data = await file.read(image_utils.MAX_IMAGE_BYTES + 1)
    if len(data) > image_utils.MAX_IMAGE_BYTES:
        raise AppError(413, "Image is larger than 10 MB.")
    if not data:
        raise AppError(400, "The uploaded file is empty.")
    b64 = await run_in_threadpool(image_utils.prepare_image, data)
    return await groq_service.analyze_image(b64)
