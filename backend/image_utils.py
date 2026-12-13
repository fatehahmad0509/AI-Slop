"""In-memory image validation and re-encoding. Nothing here touches the disk."""
import base64
import io
import re
import threading

from fastapi import UploadFile
from PIL import Image, ImageOps, JpegImagePlugin, UnidentifiedImageError

from .errors import BadRequestError, PayloadTooLargeError, UnsupportedMediaTypeError

MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_PIXELS = 24_000_000
# Pillow stores RGBA/LA/PA at 4 bytes/pixel, so those modes get a lower cap (palette+tRNS is 1 byte/pixel).
MAX_ALPHA_PIXELS = 12_000_000
# Progressive (or multi-scan) JPEG decode keeps full-resolution coefficient buffers (measured at 24 MP: CMYK +289 MB,
# RGB 4:4:4 +241 MB, RGB 4:2:0 +169 MB, vs +128 MB baseline), so it gets tighter pixel caps (~120-125 MB).
MAX_PROGRESSIVE_HEAVY_PIXELS = 10_000_000  # CMYK, or RGB/YCbCr without 4:2:0 subsampling
MAX_PROGRESSIVE_PIXELS = 18_000_000  # 4:2:0 RGB, grayscale
_FLATTEN_BAND = 256  # rows composited at a time
MAX_SIDE = 1536
MAX_B64_CHARS = 3_500_000
ALLOWED_CONTENT_TYPES = {"image/png", "image/jpeg"}
ALLOWED_FORMATS = ["PNG", "JPEG"]
_CHUNK = 1024 * 1024

# We enforce MAX_PIXELS ourselves in _open_checked (before decoding). Disable Pillow's own bomb
# check so it neither warns (warning filters are not thread-safe) nor masks our message.
Image.MAX_IMAGE_PIXELS = None

# Decoding is CPU/RAM heavy (up to ~130 MB per image); decode one image at a time so the
# worst case does not scale with concurrency on a 512 MB instance.
_DECODE_SLOTS = threading.BoundedSemaphore(1)

_UNSUPPORTED = "Only PNG and JPG images are supported."
_CORRUPT = "The image file is corrupted or could not be read."


def check_content_type(content_type: str | None) -> None:
    base = (content_type or "").split(";")[0].strip().lower()
    if base not in ALLOWED_CONTENT_TYPES:
        raise UnsupportedMediaTypeError(_UNSUPPORTED)


async def read_limited(upload: UploadFile, max_bytes: int = MAX_IMAGE_BYTES) -> bytes:
    """Read the upload in chunks, aborting as soon as it exceeds max_bytes."""
    buf = bytearray()
    while True:
        chunk = await upload.read(_CHUNK)
        if not chunk:
            break
        buf += chunk
        if len(buf) > max_bytes:
            raise PayloadTooLargeError(f"Image is larger than {max_bytes // (1024 * 1024)} MB.")
    if not buf:
        raise BadRequestError("The uploaded file is empty.")
    return bytes(buf)  # one copy; the bytearray is released on return


def _has_alpha(img: Image.Image) -> bool:
    return img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info)


# Next real marker after entropy-coded data: FF xx with xx not 00 (stuffing), D0-D7 (RSTn) or FF (fill).
# Runs at C speed; a Python loop over hostile 10 MB of FF 00 padding held the decode slot for seconds.
_NEXT_MARKER = re.compile(rb"\xff[\x01-\xcf\xd8-\xfe]")  # NO "+": the class excludes FF, so the match starts at the last FF of a run anyway; "\xff+" backtracks quadratically on FF...FF 00
_FF_RUN = re.compile(rb"\xff+")  # match() from one position only: linear


_SOF_MARKERS = frozenset((0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF))
_MAX_MARKER_STEPS = 4096  # a real JPEG has a few dozen marker segments before/between scans


def _jpeg_scan_count(data: bytes, stop_after: int | None = None) -> int:
    """Number of SOS (scan) segments in the first image of a JPEG, found by walking marker
    segments by length (a raw search for FF DA would match inside an EXIF thumbnail).
    More than one scan means progressive OR non-interleaved baseline: both make the decoder keep
    full-size coefficient buffers. A single scan that covers fewer components than the frame (SOF Nf >
    SOS Ns) is the same thing for libjpeg (comps_in_scan < num_components -> has_multiple_scans),
    so it is reported as 2. An absurd number of marker steps (hostile padding) also reports 2.
    With `stop_after`, returns as soon as that many scans were seen."""
    i, n, scans, steps, frame_components = 2, len(data), 0, 0, 0
    while i + 4 <= n:
        if data[i] != 0xFF:
            j = data.find(b"\xff", i + 1)  # C-speed skip over garbage between segments
            if j < 0:
                break
            i = j
            continue
        if data[i + 1] == 0xFF:
            i = _FF_RUN.match(data, i).end() - 1  # skip fill bytes in one C-speed step; stay on the last FF
            continue
        steps += 1
        if steps > _MAX_MARKER_STEPS:
            return 2
        m = data[i + 1]
        if m == 0xD9:
            break
        if 0xD0 <= m <= 0xD7 or m == 0x01 or m == 0x00:
            i += 2
            continue
        if m in _SOF_MARKERS and frame_components == 0 and i + 10 <= n:
            frame_components = data[i + 9]  # FF Cx Lh Ll P Yh Yl Xh Xl Nf
        scan_components = data[i + 4] if m == 0xDA and i + 5 <= n else 0  # FF DA Lh Ll Ns
        i += 2 + int.from_bytes(data[i + 2 : i + 4], "big")
        if m == 0xDA:
            scans += 1
            if scans == 1 and frame_components and scan_components < frame_components:
                return 2
            if stop_after is not None and scans >= stop_after:
                return scans
            found = _NEXT_MARKER.search(data, i)  # skip entropy-coded data
            if not found:
                return scans
            i = found.start()
    return scans


def _progressive_pixel_cap(probe: Image.Image, data: bytes) -> int | None:
    # isinstance (not format == "JPEG"): MPO files decode through the JPEG plugin but report "MPO".
    if not isinstance(probe, JpegImagePlugin.JpegImageFile):
        return None
    if not probe.info.get("progressive") and _jpeg_scan_count(data, stop_after=2) <= 1:
        return None
    heavy = probe.mode == "CMYK" or (probe.mode in ("RGB", "YCbCr") and JpegImagePlugin.get_sampling(probe) != 2)
    return MAX_PROGRESSIVE_HEAVY_PIXELS if heavy else MAX_PROGRESSIVE_PIXELS


def _open_checked(data: bytes) -> Image.Image:
    try:
        probe = Image.open(io.BytesIO(data), formats=ALLOWED_FORMATS)
        w, h = probe.size
        if w * h > MAX_PIXELS:
            raise BadRequestError(f"Image dimensions are too large (max {MAX_PIXELS // 1_000_000} megapixels).")
        if probe.mode in ("RGBA", "LA", "PA") and w * h > MAX_ALPHA_PIXELS:
            raise BadRequestError(
                f"Images with transparency are limited to {MAX_ALPHA_PIXELS // 1_000_000} megapixels."
            )
        prog_cap = _progressive_pixel_cap(probe, data)
        if prog_cap is not None and w * h > prog_cap:
            raise BadRequestError(
                f"Progressive JPEG images of this type are limited to {prog_cap // 1_000_000} megapixels. "
                "Please save it as a standard (baseline) JPEG or resize it."
            )
        probe.verify()  # integrity check; invalidates this handle
        return Image.open(io.BytesIO(data), formats=ALLOWED_FORMATS)
    except UnidentifiedImageError:
        raise UnsupportedMediaTypeError(_UNSUPPORTED) from None
    except Image.DecompressionBombError:
        raise BadRequestError("Image dimensions are too large.") from None
    except BadRequestError:
        raise
    except Exception:  # noqa: BLE001 - any decoder failure means a bad file
        raise BadRequestError(_CORRUPT) from None


def _to_rgb(img: Image.Image) -> Image.Image:
    if img.mode in ("I;16", "I;16L", "I;16B", "I", "F"):
        img = img.point(lambda v: v * (1 / 256)).convert("L") if img.mode != "F" else img.convert("L")
    return img.convert("RGB")


def _flatten_alpha(img: Image.Image) -> Image.Image:
    """Composite onto white band by band. Pillow's resize/convert would otherwise make full-size
    RGBa/RGBA copies; here only one thin band is ever expanded (peak ~ source + 3 bytes/pixel)."""
    out = Image.new("RGB", img.size, (255, 255, 255))
    for top in range(0, img.height, _FLATTEN_BAND):
        band = img.crop((0, top, img.width, min(img.height, top + _FLATTEN_BAND))).convert("RGBA")
        out.paste(band, (0, top), band.getchannel("A"))
    return out


def _encode(img: Image.Image, quality: int) -> str:
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=quality, optimize=True)
    return base64.b64encode(out.getvalue()).decode("ascii")


def prepare_for_vision(data: bytes) -> str:
    """Validate real content, downscale and re-encode as JPEG; return base64 text."""
    with _DECODE_SLOTS:
        return _prepare(data)


def _prepare(data: bytes) -> str:
    img = _open_checked(data)
    try:
        if isinstance(img, JpegImagePlugin.JpegImageFile):
            img.draft("RGB", (MAX_SIDE * 2, MAX_SIDE * 2))  # cheap DCT-level shrink
        img.load()
        if _has_alpha(img):
            exif = img.getexif().tobytes() if img.getexif() else None
            img = _flatten_alpha(img)  # before any resize: see _flatten_alpha
            if exif:
                img.info["exif"] = exif
        elif img.mode == "P":  # palette images resample badly (nearest); expand first (1 -> 3 bytes/pixel)
            img = img.convert("RGB")
        # Downscale BEFORE any further convert so only the small image is ever duplicated.
        img.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
        ImageOps.exif_transpose(img, in_place=True)
        img = _to_rgb(img)
    except BadRequestError:
        raise
    except Exception:  # noqa: BLE001 - truncated/corrupt pixel data
        raise BadRequestError(_CORRUPT) from None

    for _ in range(6):
        for quality in (85, 75, 65, 50):
            encoded = _encode(img, quality)
            if len(encoded) <= MAX_B64_CHARS:
                return encoded
        img = img.resize((max(1, int(img.width * 0.75)), max(1, int(img.height * 0.75))), Image.Resampling.LANCZOS)
    raise BadRequestError("Image could not be compressed to an acceptable size.")
