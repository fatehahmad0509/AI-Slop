import base64
import io

from PIL import Image, UnidentifiedImageError

from .errors import AppError

MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_SIDE = 1536  # longest side sent to Groq
ALLOWED_TYPES = {"image/png", "image/jpeg"}

MAX_PIXELS = 16_000_000  # a 16 MP RGBA PNG needs ~115 MB to decode; far more would risk running out of memory


def check_content_type(content_type: str | None) -> None:
    if (content_type or "").split(";")[0].strip().lower() not in ALLOWED_TYPES:
        raise AppError(415, "Only PNG and JPG images are supported.")


def prepare_image(data: bytes) -> str:
    """Check the bytes really are a PNG/JPEG, shrink it, return it as base64 JPEG. Memory only."""
    try:
        Image.open(io.BytesIO(data), formats=["PNG", "JPEG"]).verify()
        img = Image.open(io.BytesIO(data), formats=["PNG", "JPEG"])  # verify() uses the handle up
        # JPEG: decode at reduced scale (img.size follows); the target keeps the aspect ratio so panoramas shrink too. No-op for PNG.
        scale = MAX_SIDE / max(img.size)
        img.draft("RGB", (max(1, round(img.width * scale)), max(1, round(img.height * scale))))
        if img.width * img.height > MAX_PIXELS:
            raise AppError(400, "The image is too large (in pixels).")
        img.load()
        if img.mode == "P":  # palette images resize badly
            img = img.convert("RGBA")
        img.thumbnail((MAX_SIDE, MAX_SIDE))
        if "A" in img.getbands():  # put transparent images on a white background
            flat = Image.new("RGB", img.size, "white")
            flat.paste(img, mask=img.getchannel("A"))
            img = flat
        out = io.BytesIO()
        img.convert("RGB").save(out, format="JPEG", quality=85)
    except AppError:
        raise
    except Image.DecompressionBombError:  # beyond Pillow's own limit (~179 MP)
        raise AppError(400, "The image is too large (in pixels).") from None
    except UnidentifiedImageError:
        raise AppError(400, "The file is not a valid PNG or JPG image.") from None
    except Exception:  # truncated or corrupt file
        raise AppError(400, "The image file is corrupted or could not be read.") from None
    return base64.b64encode(out.getvalue()).decode("ascii")
