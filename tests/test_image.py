import base64
import io
import json
import tempfile

import pytest
from PIL import Image

from backend.errors import BadRequestError

OK = json.dumps({"real_percent": 30, "fake_percent": 70, "description": "Smooth textures."})


def make_image(fmt="PNG", size=(64, 48), mode="RGB", color=(200, 30, 30)):
    buf = io.BytesIO()
    Image.new(mode, size, color).save(buf, format=fmt)
    return buf.getvalue()


def noise_image(size, fmt="PNG"):
    import os

    img = Image.frombytes("RGB", size, os.urandom(size[0] * size[1] * 3))
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


def post(client, data, name="a.png", ctype="image/png", field="file"):
    return client.post("/image", files={field: (name, data, ctype)})


def sent_image(fake):
    url = fake.calls[-1]["messages"][-1]["content"][1]["image_url"]["url"]
    assert url.startswith("data:image/jpeg;base64,")
    b64 = url.split(",", 1)[1]
    return b64, Image.open(io.BytesIO(base64.b64decode(b64)))


@pytest.mark.parametrize(
    "fmt,name,ctype", [("PNG", "a.png", "image/png"), ("JPEG", "a.jpg", "image/jpeg")]
)
def test_valid_images(client, fake_groq, fmt, name, ctype):
    fake = fake_groq([OK])
    r = post(client, make_image(fmt), name, ctype)
    assert r.status_code == 200
    body = r.json()
    assert body["real_percent"] + body["fake_percent"] == 100
    b64, img = sent_image(fake)
    assert len(b64) <= 3_500_000 and img.format == "JPEG"


def test_png_with_alpha_and_palette(client, fake_groq):
    fake_groq([OK, OK])
    assert post(client, make_image("PNG", mode="RGBA", color=(1, 2, 3, 0))).status_code == 200
    assert post(client, make_image("PNG", mode="P", color=5)).status_code == 200


def test_large_valid_image_is_downscaled(client, fake_groq):
    fake = fake_groq([OK])
    data = noise_image((2000, 1400))
    assert 4 * 1024 * 1024 < len(data) < 10 * 1024 * 1024  # valid upload, but unscaled it would exceed the base64 target
    r = post(client, data)
    assert r.status_code == 200
    b64, img = sent_image(fake)
    assert max(img.size) <= 1536
    assert len(b64) <= 3_500_000


def test_mismatched_extension_but_allowed_format_is_accepted(client, fake_groq):
    fake_groq([OK])
    assert post(client, make_image("JPEG"), "photo.png", "image/png").status_code == 200


def test_over_10mb_is_413(client, fake_groq):
    fake = fake_groq([OK])
    r = post(client, b"\x89PNG" + b"0" * (10 * 1024 * 1024 + 1 - 4))
    assert r.status_code == 413
    assert r.json()["error"] == "payload_too_large"
    assert fake.calls == []


def test_exactly_10mb_not_rejected_for_size(client, fake_groq):
    fake_groq([OK])
    r = post(client, b"x" * (10 * 1024 * 1024))
    assert r.status_code in (400, 415)  # passes the size gate, fails content check


def test_huge_content_length_rejected_early(client):
    r = client.post(
        "/image",
        content=b"x",
        headers={"Content-Type": "multipart/form-data; boundary=b", "Content-Length": str(50 * 1024 * 1024)},
    )
    assert r.status_code == 413


def test_chunked_oversize_stream_is_413(client):
    def gen():
        yield b"--b\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.png\"\r\nContent-Type: image/png\r\n\r\n"
        for _ in range(12):
            yield b"0" * (1024 * 1024)
        yield b"\r\n--b--\r\n"

    r = client.post("/image", content=gen(), headers={"Content-Type": "multipart/form-data; boundary=b"})
    assert r.status_code == 413
    assert r.json()["error"] == "payload_too_large"


@pytest.mark.parametrize(
    "data,name,ctype",
    [
        (make_image("GIF"), "a.gif", "image/gif"),
        (make_image("WEBP"), "a.webp", "image/webp"),
        (b"hello", "a.txt", "text/plain"),
        (make_image("PNG"), "a.png", "application/octet-stream"),
    ],
)
def test_wrong_declared_type_415(client, fake_groq, data, name, ctype):
    fake = fake_groq([OK])
    r = post(client, data, name, ctype)
    assert r.status_code == 415
    assert r.json()["error"] == "unsupported_media_type"
    assert fake.calls == []


def test_text_disguised_as_png_rejected(client, fake_groq):
    fake = fake_groq([OK])
    r = post(client, b"this is not an image at all", "evil.png", "image/png")
    assert r.status_code in (400, 415)
    assert set(r.json()) == {"error", "message"}
    assert fake.calls == []


def test_gif_bytes_declared_as_png_rejected(client, fake_groq):
    fake = fake_groq([OK])
    r = post(client, make_image("GIF"), "a.png", "image/png")
    assert r.status_code == 415
    assert fake.calls == []


def test_corrupted_png_400(client, fake_groq):
    fake = fake_groq([OK])
    data = make_image("PNG", size=(200, 200))
    r = post(client, data[: len(data) // 2])
    assert r.status_code == 400
    assert r.json()["error"] == "bad_request"
    assert fake.calls == []


def test_corrupted_jpeg_400(client, fake_groq):
    fake_groq([OK])
    data = noise_image((300, 300), "JPEG")
    assert post(client, data[: len(data) // 2], "a.jpg", "image/jpeg").status_code == 400


def test_decompression_bomb_400(client, fake_groq):
    fake = fake_groq([OK])
    # A tiny PNG file that declares ~100 megapixels (compresses to a few hundred KB).
    data = make_image("PNG", size=(10000, 10000), mode="1", color=0)
    assert len(data) < 1024 * 1024
    r = post(client, data)
    assert r.status_code == 400
    assert "too large" in r.json()["message"].lower()
    assert fake.calls == []


def test_empty_file_400(client):
    r = post(client, b"")
    assert r.status_code == 400
    assert r.json()["error"] == "bad_request"


def test_missing_file_field_422(client):
    r = client.post("/image", files={"other": ("a.png", make_image(), "image/png")})
    assert r.status_code == 422
    assert r.json()["error"] == "validation_error"


def test_groq_failure_502(client, fake_groq):
    fake_groq([RuntimeError("boom"), RuntimeError("boom")])
    r = post(client, make_image())
    assert r.status_code == 502


def test_upload_never_spools_to_disk(client, fake_groq, monkeypatch):
    fake_groq([OK])

    def boom(self, *a, **k):
        raise AssertionError("upload rolled over to a temp file")

    monkeypatch.setattr(tempfile.SpooledTemporaryFile, "rollover", boom)
    data = noise_image((1800, 1800))  # several MB, well above the 1 MB Starlette default
    assert len(data) > 2 * 1024 * 1024
    assert post(client, data).status_code == 200


def test_49mp_image_gets_too_large_message_not_corrupt(client, fake_groq):
    fake = fake_groq([OK])
    data = make_image("PNG", size=(7000, 7000), mode="1", color=0)  # 49 MP > MAX_PIXELS
    r = post(client, data)
    assert r.status_code == 400
    assert "too large" in r.json()["message"].lower()
    assert fake.calls == []


def test_no_global_warning_filter_changes():
    import warnings

    from backend import image_utils

    before = list(warnings.filters)
    image_utils.prepare_for_vision(make_image())
    assert warnings.filters == before


def test_exif_orientation_still_applied_after_downscale():
    import base64

    from backend import image_utils

    img = Image.new("RGB", (4000, 1000), (10, 200, 10))
    exif = Image.Exif()
    exif[0x0112] = 6  # rotate 90 CW -> portrait
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif)
    out = Image.open(io.BytesIO(base64.b64decode(image_utils.prepare_for_vision(buf.getvalue()))))
    assert out.height > out.width and max(out.size) <= image_utils.MAX_SIDE


_PEAK_SCRIPT = """
import sys, ctypes, threading
from backend import image_utils
data = sys.stdin.buffer.read()  # image generated in the PARENT process; baseline taken after reading
threads = int(sys.argv[1])
def peak():
    if sys.platform == "win32":
        from ctypes import wintypes
        class C(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("pf", wintypes.DWORD), ("peak", ctypes.c_size_t)] + [(n, ctypes.c_size_t) for n in ("wss","qpp","pp","qnpp","np","pfu","ppfu")]
        c = C(); c.cb = ctypes.sizeof(C)
        h = ctypes.windll.kernel32.GetCurrentProcess()
        ctypes.windll.psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(C), wintypes.DWORD]
        ctypes.windll.psapi.GetProcessMemoryInfo(h, ctypes.byref(c), c.cb)
        return c.peak
    import resource
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
base = peak()
ts = [threading.Thread(target=image_utils.prepare_for_vision, args=(data,)) for _ in range(threads)]
[t.start() for t in ts]; [t.join() for t in ts]
print((peak() - base) / 1e6)
"""


def _big_image(kind: str) -> bytes:
    buf = io.BytesIO()
    if kind == "rgba":  # 11.6 MP, at the alpha cap
        Image.new("RGBA", (3400, 3400), (10, 20, 30, 128)).save(buf, format="PNG")
    elif kind == "la":
        Image.new("LA", (3400, 3400), (10, 128)).save(buf, format="PNG")
    elif kind == "p_trns":  # 23 MP palette image with transparency
        im = Image.new("P", (4800, 4800), 0)
        im.putpalette([0, 0, 0, 255, 0, 0] * 128)
        im.save(buf, format="PNG", transparency=0)
    elif kind == "jpeg":
        Image.new("RGB", (6000, 4000), (10, 20, 30)).save(buf, format="JPEG")
    elif kind == "cmyk_jpeg":
        Image.new("CMYK", (6000, 4000), (10, 20, 30, 0)).save(buf, format="JPEG")
    elif kind == "cmyk_prog":  # 10 MP, at the heavy-progressive cap
        Image.new("CMYK", (3160, 3160), (10, 20, 30, 0)).save(buf, format="JPEG", progressive=True, subsampling=0)
    elif kind == "rgb444_prog":
        Image.new("RGB", (3160, 3160), (10, 20, 30)).save(buf, format="JPEG", progressive=True, subsampling=0)
    elif kind == "mpo_prog":  # 10 MP progressive 4:4:4 wrapped as MPO (second frame makes Pillow keep "MPO")
        Image.new("RGB", (3160, 3160), (10, 20, 30)).save(
            buf, format="MPO", save_all=True, append_images=[Image.new("RGB", (64, 64))], progressive=True, subsampling=0
        )
    elif kind == "rgb420_prog":  # 18 MP, at the light-progressive cap
        Image.new("RGB", (5000, 3600), (10, 20, 30)).save(buf, format="JPEG", progressive=True, subsampling=2)
    assert len(buf.getvalue()) < 2_000_000
    return buf.getvalue()


@pytest.mark.parametrize("kind", ["rgba", "la", "p_trns", "jpeg", "cmyk_jpeg", "cmyk_prog", "rgb444_prog", "mpo_prog", "rgb420_prog"])
@pytest.mark.parametrize("threads", [1, 2])
def test_large_image_peak_memory_is_bounded(kind, threads):
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    r = subprocess.run(
        [sys.executable, "-c", _PEAK_SCRIPT, str(threads)], cwd=root, input=_big_image(kind),
        capture_output=True, timeout=180,
    )
    assert r.returncode == 0, r.stderr.decode(errors="replace")
    # Measured ~105-135 MB (was 225 MB single / 449 MB with 4 threads before the fix); decoding is serialized.
    assert float(r.stdout.decode().strip().splitlines()[-1]) < 170


@pytest.mark.parametrize(
    "mode,subsampling,size",
    [("CMYK", 0, (3200, 3200)), ("RGB", 0, (3200, 3200)), ("RGB", 2, (5000, 3700))],
)
def test_oversized_progressive_jpeg_rejected(mode, subsampling, size):
    from backend import image_utils

    buf = io.BytesIO()
    Image.new(mode, size, (1, 2, 3, 0) if mode == "CMYK" else (1, 2, 3)).save(
        buf, format="JPEG", progressive=True, subsampling=subsampling
    )
    with pytest.raises(BadRequestError, match="Progressive JPEG"):
        image_utils.prepare_for_vision(buf.getvalue())


def test_progressive_jpeg_under_cap_and_baseline_large_accepted():
    from backend import image_utils

    buf = io.BytesIO()
    Image.new("RGB", (1000, 800), (1, 2, 3)).save(buf, format="JPEG", progressive=True, subsampling=0)
    assert image_utils.prepare_for_vision(buf.getvalue())
    buf = io.BytesIO()  # baseline is unaffected by the progressive cap
    Image.new("RGB", (6000, 4000), (1, 2, 3)).save(buf, format="JPEG")
    assert image_utils.prepare_for_vision(buf.getvalue())


def test_alpha_image_over_alpha_pixel_cap_rejected():
    from backend import image_utils

    with pytest.raises(BadRequestError, match="transparency"):
        image_utils.prepare_for_vision(make_image(size=(4000, 3100), mode="RGBA", color=(1, 2, 3, 4)))


def test_alpha_is_composited_on_white_and_exif_kept():
    import base64

    from backend import image_utils

    img = Image.new("RGBA", (800, 200), (0, 0, 0, 0))  # fully transparent -> white
    exif = Image.Exif()
    exif[0x0112] = 6
    buf = io.BytesIO()
    img.save(buf, format="PNG", exif=exif)
    out = Image.open(io.BytesIO(base64.b64decode(image_utils.prepare_for_vision(buf.getvalue()))))
    assert out.height > out.width  # rotated
    assert min(out.getpixel((out.width // 2, out.height // 2))) > 240


def test_decode_is_serialized():
    from backend import image_utils

    assert image_utils._DECODE_SLOTS._value == 1



def _mpo(size, progressive=True, subsampling=0):
    buf = io.BytesIO()
    Image.new("RGB", size, (1, 2, 3)).save(
        buf, format="MPO", save_all=True, append_images=[Image.new("RGB", (64, 64))],
        progressive=progressive, subsampling=subsampling,
    )
    return buf.getvalue()


def test_oversized_progressive_mpo_rejected():
    from backend import image_utils

    data = _mpo((3200, 3200))
    assert Image.open(io.BytesIO(data)).format == "MPO"
    with pytest.raises(BadRequestError, match="Progressive JPEG"):
        image_utils.prepare_for_vision(data)


def test_small_progressive_mpo_and_large_baseline_mpo_accepted():
    from backend import image_utils

    assert image_utils.prepare_for_vision(_mpo((800, 600)))
    assert image_utils.prepare_for_vision(_mpo((6000, 4000), progressive=False))  # single scan: no extra cap


def _seg(marker, payload=b""):
    return bytes([0xFF, marker]) + (len(payload) + 2).to_bytes(2, "big") + payload


def _sof(nf):
    return _seg(0xC0, bytes([8, 0, 1, 0, 1, nf]) + bytes([1, 0x11, 0]) * nf)  # P Y X Nf + components


def _sos(ns):
    return _seg(0xDA, bytes([ns]) + bytes([1, 0]) * ns + bytes([0, 0x3F, 0]))


def test_jpeg_scan_count_walks_segments():
    from backend.image_utils import _jpeg_scan_count

    soi, eoi = bytes([0xFF, 0xD8]), bytes([0xFF, 0xD9])
    # stuffed FF00 and an RSTn marker inside entropy-coded data are not scan boundaries
    entropy = bytes([0x12, 0xFF, 0x00, 0x34, 0xFF, 0xD0, 0x56])
    fake_thumbnail = bytes([0xFF, 0xDA, 0xFF, 0xD9]) + b"junk"
    one = soi + _seg(0xE1, fake_thumbnail) + _sof(1) + _sos(1) + entropy + eoi
    assert _jpeg_scan_count(one) == 1  # FFDA inside an APP1 payload (EXIF thumbnail) is not a scan
    three = soi + _sof(1) + b"".join(_sos(1) + entropy for _ in range(3)) + eoi
    assert _jpeg_scan_count(three) == 3  # non-interleaved baseline: one scan per component
    assert _jpeg_scan_count(three + three) == 3  # stops at the first EOI (MPO: later frames ignored)
    assert _jpeg_scan_count(soi) == 0


def test_multi_scan_jpeg_without_progressive_flag_gets_the_cap(monkeypatch):
    from backend import image_utils

    buf = io.BytesIO()
    Image.new("RGB", (16, 16)).save(buf, format="JPEG")
    probe = Image.open(io.BytesIO(buf.getvalue()))
    assert not probe.info.get("progressive")

    monkeypatch.setattr(image_utils.JpegImagePlugin, "get_sampling", lambda _p: 0)
    soi, eoi = bytes([0xFF, 0xD8]), bytes([0xFF, 0xD9])
    multi = soi + _seg(0xDA) + b"x" + _seg(0xDA) + b"y" + eoi
    single = soi + _seg(0xDA) + b"x" + eoi
    assert image_utils._progressive_pixel_cap(probe, multi) == image_utils.MAX_PROGRESSIVE_HEAVY_PIXELS
    assert image_utils._progressive_pixel_cap(probe, single) is None


def test_jpeg_scan_count_handles_rst_markers_fill_and_is_fast_on_hostile_padding():
    import time

    from backend.image_utils import _jpeg_scan_count

    soi, eoi = bytes([0xFF, 0xD8]), bytes([0xFF, 0xD9])
    rst = b"".join(bytes([0x11, 0xFF, 0xD0 + k, 0x22]) for k in range(8))  # RST0-7 inside entropy data
    two = soi + _sof(1) + _sos(1) + rst + b"\xff\xff" + _sos(1) + rst + eoi
    assert _jpeg_scan_count(two) == 2  # fill bytes (FF FF) before a marker are skipped correctly
    assert _jpeg_scan_count(two, stop_after=1) == 1
    hostile = soi + _sof(1) + _sos(1) + b"\xff\x00" * (5 * 1024 * 1024) + eoi
    start = time.perf_counter()
    assert _jpeg_scan_count(hostile) == 1
    assert time.perf_counter() - start < 2.0  # the old pure-Python loop needed ~1.5 s for 10 MB
    many = soi + _sof(1) + (_sos(1) + b"\x00") * 200_000 + eoi
    start = time.perf_counter()
    assert _jpeg_scan_count(many, stop_after=2) == 2
    assert time.perf_counter() - start < 2.0


def test_single_partial_scan_counts_as_multi_scan():
    # SEC-303: SOF Nf=3 + one SOS with Ns=1 (non-interleaved baseline) makes libjpeg keep full-size
    # coefficient buffers, exactly like progressive; the scan walk must report it.
    from backend.image_utils import _jpeg_scan_count

    soi, eoi = bytes([0xFF, 0xD8]), bytes([0xFF, 0xD9])
    entropy = bytes([0x12, 0x34])
    for nf in (3, 4):
        assert _jpeg_scan_count(soi + _sof(nf) + _sos(1) + entropy + eoi) == 2
        assert _jpeg_scan_count(soi + _sof(nf) + _sos(1) + entropy + eoi, stop_after=2) == 2
        assert _jpeg_scan_count(soi + _sof(nf) + _sos(nf) + entropy + eoi) == 1  # interleaved: normal
    assert _jpeg_scan_count(soi + _sof(1) + _sos(1) + entropy + eoi) == 1  # grayscale: normal


def test_single_partial_scan_jpeg_gets_the_pixel_cap(monkeypatch):
    from backend import image_utils

    buf = io.BytesIO()
    Image.new("RGB", (16, 16)).save(buf, format="JPEG")
    probe = Image.open(io.BytesIO(buf.getvalue()))
    monkeypatch.setattr(image_utils.JpegImagePlugin, "get_sampling", lambda _p: 0)
    soi, eoi = bytes([0xFF, 0xD8]), bytes([0xFF, 0xD9])
    hostile = soi + _sof(3) + _sos(1) + b"x" + eoi
    normal = soi + _sof(3) + _sos(3) + b"x" + eoi
    assert image_utils._progressive_pixel_cap(probe, hostile) == image_utils.MAX_PROGRESSIVE_HEAVY_PIXELS
    assert image_utils._progressive_pixel_cap(probe, normal) is None


def test_jpeg_scan_count_is_fast_with_junk_between_segments():
    # SEC-304: garbage / empty segments between SOS and the entropy data must not reach the Python loop.
    import time

    from backend.image_utils import _jpeg_scan_count

    soi, eoi = bytes([0xFF, 0xD8]), bytes([0xFF, 0xD9])
    head = soi + _sof(1) + _sos(1) + bytes([0x12, 0x34])
    fillers = (bytes([0xFF, 0xE1, 0x00, 0x02]), bytes([0xFF, 0x01]))
    for filler in fillers:
        data = head + filler + bytes(10 * 1024 * 1024)
        start = time.perf_counter()
        _jpeg_scan_count(data)
        assert time.perf_counter() - start < 2.0  # was ~0.67 s for 10 MB
    # many tiny segments: bounded by the marker-step cap, reported as "heavy"
    for filler in fillers:
        data = head + filler * 3_000_000 + eoi
        start = time.perf_counter()
        assert _jpeg_scan_count(data) == 2
        assert time.perf_counter() - start < 2.0


def test_jpeg_scan_count_is_linear_on_long_ff_run_before_non_marker():
    # FR-001: `\xff+[...]` backtracked quadratically on FF...FF 00 (40 KB took ~7 s, holding the GIL).
    import time

    from backend.image_utils import _jpeg_scan_count

    soi, eoi = bytes([0xFF, 0xD8]), bytes([0xFF, 0xD9])
    data = soi + _sof(1) + _sos(1) + b"\xff" * (5 * 1024 * 1024) + b"\x00" + eoi
    start = time.perf_counter()
    assert _jpeg_scan_count(data) == 1
    assert time.perf_counter() - start < 2.0  # quadratic would take hours
    # fill bytes between segments are skipped in one step as well
    fill = soi + _sof(1) + _sos(1) + bytes([0x12]) + b"\xff" * (5 * 1024 * 1024) + _sos(1) + bytes([0x34]) + eoi
    start = time.perf_counter()
    assert _jpeg_scan_count(fill) == 2
    assert time.perf_counter() - start < 2.0


def test_next_marker_start_is_last_ff_of_run():
    from backend.image_utils import _NEXT_MARKER

    assert _NEXT_MARKER.search(bytes([0x12, 0xFF, 0xFF, 0xFF, 0xDA])).start() == 3
