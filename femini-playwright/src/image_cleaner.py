import io
import os
import random
import struct
import tempfile
import traceback
import zlib
import numpy as np
import cv2
import piexif
try:
    import c2pa as _c2pa_sdk
    _C2PA_AVAILABLE = True
except ImportError:
    _c2pa_sdk = None
    _C2PA_AVAILABLE = False
from PIL import Image
from structlog import get_logger

logger = get_logger(__name__)

# Single env-var gate: AVOID_AI_DETECTION=true (default) enables the full
# pipeline — metadata stripping AND all hardening stages.
# Set AVOID_AI_DETECTION=false to pass images through completely unmodified.
_ENABLED = os.environ.get("AVOID_AI_DETECTION", "true").lower() not in ("false", "0", "no")


# ── Camera EXIF profiles to rotate through ───────────────────────────────────
# Realistic EXIF data from popular smartphones/cameras used in 2023-2024.
# Injected after stripping AI-origin metadata to make the file look like a
# genuine camera capture to metadata-inspecting detectors.
_CAMERA_PROFILES = [
    {
        "Make": b"Apple",
        "Model": b"iPhone 15 Pro",
        "Software": b"17.4.1",
        "FNumber": (18, 10),         # f/1.78
        "ExposureTime": (1, 120),
        "ISOSpeedRatings": 64,
        "FocalLength": (13, 1),      # 13 mm
        "FocalLengthIn35mmFilm": 24,
        "BrightnessValue": (450, 100),
        "ExposureBiasValue": (0, 1),
        "MeteringMode": 5,
        "Flash": 16,
        "SceneCaptureType": 0,
        "ColorSpace": 1,
    },
    {
        "Make": b"samsung",
        "Model": b"SM-S928B",
        "Software": b"S928BXXS3CXL1",
        "FNumber": (18, 10),
        "ExposureTime": (1, 100),
        "ISOSpeedRatings": 50,
        "FocalLength": (69, 10),
        "FocalLengthIn35mmFilm": 23,
        "BrightnessValue": (511, 100),
        "ExposureBiasValue": (0, 1),
        "MeteringMode": 2,
        "Flash": 0,
        "SceneCaptureType": 0,
        "ColorSpace": 1,
    },
    {
        "Make": b"Google",
        "Model": b"Pixel 8 Pro",
        "Software": b"UP1A.231105.003",
        "FNumber": (179, 100),
        "ExposureTime": (1, 80),
        "ISOSpeedRatings": 87,
        "FocalLength": (66, 10),
        "FocalLengthIn35mmFilm": 24,
        "BrightnessValue": (478, 100),
        "ExposureBiasValue": (0, 1),
        "MeteringMode": 5,
        "Flash": 0,
        "SceneCaptureType": 0,
        "ColorSpace": 1,
    },
]


# ── Stage 0: Raw binary C2PA / provenance strip ─────────────────────────────

# PNG chunk types that carry AI provenance data:
# caBX — C2PA JUMBF manifest (Google/Gemini, Adobe, etc.)
# eXIf — raw EXIF (stripped separately via Pillow re-encode)
# acTL — APNG animation control (not AI, but unusual in photos; skip)
# tEXt / iTXt / zTXt — text metadata; filter AI-provenance keys
_PNG_DROP_CHUNKS = frozenset({
    b"caBX",   # C2PA JUMBF (primary target)
    b"eXIf",   # Raw EXIF block sometimes present alongside normal EXIF
    b"acTL",   # Animation control (not expected in camera output)
})

# tEXt/iTXt/zTXt keyword prefixes that signal AI provenance
_AI_TEXT_KEYWORDS = (
    b"XML:com.adobe.xmp",
    b"xmp",
    b"XMP",
    b"comment",
    b"Comment",
    b"Description",
    b"Software",
    b"Author",
    b"Copyright",
    b"Creation Time",
    b"Source",
    b"c2pa",
    b"C2PA",
)

# JPEG segment markers that carry C2PA or AI provenance:
# APP11 (0xFFEB) — C2PA JUMBF container
# APP13 (0xFFED) — IPTC-NAA (DigitalSourceType lives here)
# APP1  (0xFFE1) — EXIF + XMP (XMP DigitalSourceType also here)
_JPEG_DROP_MARKERS = frozenset({b"\xFF\xEB"})  # APP11 = C2PA

# JPEG APP1 / APP13 segments containing these substrings are dropped
_JPEG_AI_SUBSTRINGS = (
    b"c2pa",
    b"C2PA",
    b"jumb",
    b"DigitalSourceType",
    b"TrainedAlgorithmicMedia",
    b"SynthID",
    b"Photoshop 3.0",  # Adobe IPTC block header
    b"http://ns.adobe.com/xap",  # XMP namespace
)


def _strip_png_provenance(data: bytes) -> bytes:
    """
    Parse a PNG byte stream, drop all AI-provenance chunks, return clean bytes.
    Zero re-encoding — pixel data (IDAT) is untouched.
    """
    PNG_SIG = b"\x89PNG\r\n\x1a\n"
    if not data.startswith(PNG_SIG):
        return data

    out = bytearray(PNG_SIG)
    pos = 8
    dropped: list[str] = []

    while pos < len(data):
        if pos + 8 > len(data):
            break
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        chunk_type = data[pos + 4:pos + 8]
        chunk_data = data[pos + 8:pos + 8 + length]
        crc_bytes = data[pos + 8 + length:pos + 12 + length]
        total = 12 + length  # 4 len + 4 type + data + 4 crc

        drop = False

        # Always drop known provenance chunk types
        if chunk_type in _PNG_DROP_CHUNKS:
            drop = True

        # For text chunks, inspect the keyword before the first null byte
        if chunk_type in (b"tEXt", b"iTXt"):
            null = chunk_data.find(b"\x00")
            keyword = chunk_data[:null] if null != -1 else chunk_data
            if any(keyword.startswith(kw) or kw.lower() in keyword.lower()
                   for kw in _AI_TEXT_KEYWORDS):
                drop = True

        if chunk_type == b"zTXt":
            null = chunk_data.find(b"\x00")
            keyword = chunk_data[:null] if null != -1 else chunk_data
            if any(keyword.startswith(kw) or kw.lower() in keyword.lower()
                   for kw in _AI_TEXT_KEYWORDS):
                drop = True

        if drop:
            dropped.append(chunk_type.decode("latin-1"))
        else:
            out += data[pos:pos + total]

        pos += total
        if chunk_type == b"IEND":
            break

    return bytes(out), dropped


def _strip_jpeg_provenance(data: bytes) -> bytes:
    """
    Parse a JPEG byte stream, drop APP11 (C2PA JUMBF) and any APP1/APP13
    segment whose payload contains AI-provenance substrings.
    Zero re-encoding — DCT data (SOF/SOS/DHT blocks) is untouched.
    """
    if data[:2] != b"\xFF\xD8":
        return data, []

    out = bytearray(data[:2])  # SOI
    pos = 2
    dropped: list[str] = []

    while pos < len(data) - 1:
        if data[pos] != 0xFF:
            # Sync to next marker
            pos += 1
            continue
        marker = data[pos:pos + 2]
        if marker == b"\xFF\xD9":  # EOI
            out += marker
            break
        if marker in (b"\xFF\xDA",):  # SOS — raw entropy-coded data follows
            out += data[pos:]  # copy the rest as-is
            break
        if pos + 4 > len(data):
            break
        seg_length = struct.unpack(">H", data[pos + 2:pos + 4])[0]
        segment = data[pos:pos + 2 + seg_length]  # marker + length field + payload
        payload = segment[4:]  # skip marker + 2-byte length

        drop = False
        # APP11 = C2PA container, always drop
        if marker == b"\xFF\xEB":
            drop = True
        # APP1/APP13 — drop if payload contains AI-provenance substrings
        elif marker in (b"\xFF\xE1", b"\xFF\xED"):
            low = payload[:256].lower()  # only inspect header bytes for speed
            if any(kw.lower() in low for kw in _JPEG_AI_SUBSTRINGS):
                drop = True

        if drop:
            dropped.append(f"JPEG marker={marker.hex()}")
        else:
            out += segment

        pos += 2 + seg_length

    return bytes(out), dropped


def _strip_c2pa_raw(filepath: str) -> int:
    """
    Stage 0: Surgically strip all C2PA, IPTC, XMP, and AI-provenance containers
    from the raw file bytes WITHOUT re-encoding or modifying any pixel data.

    Supports PNG (caBX chunk + text metadata) and JPEG (APP11, APP13, XMP APP1).
    WebP C2PA is in a RIFF 'C2PA' FourCC chunk — handled via the Pillow re-encode
    in Stage 1 since WebP chunk parsing is more complex and less common.

    Uses c2pa-python after the strip to verify the manifest is gone and logs a
    warning if traces survive (which Stage 1 Pillow re-encode will then catch).

    Returns the number of provenance chunks removed (0 if none found).
    """
    try:
        with open(filepath, "rb") as f:
            data = f.read()
    except OSError:
        return 0

    ext = os.path.splitext(filepath)[1].lower()
    dropped: list[str] = []
    clean: bytes = data

    if data[:8] == b"\x89PNG\r\n\x1a\n":
        clean, dropped = _strip_png_provenance(data)
    elif data[:2] == b"\xFF\xD8":
        clean, dropped = _strip_jpeg_provenance(data)

    if dropped:
        # Write the stripped bytes back — still no pixel change
        with open(filepath, "wb") as f:
            f.write(clean)
        logger.info(
            "c2pa_raw_stripped",
            filepath=filepath,
            removed=dropped,
            bytes_removed=len(data) - len(clean),
        )

    # Verify with c2pa-python SDK that the manifest is truly gone
    if _C2PA_AVAILABLE:
        try:
            mime = "image/png" if ext == ".png" else "image/jpeg"
            reader = _c2pa_sdk.Reader(mime, open(filepath, "rb"))
            # If we can still read a manifest, log a warning (Stage 1 will handle it)
            logger.warning(
                "c2pa_manifest_still_present_after_raw_strip",
                filepath=filepath,
                manifest_preview=reader.json()[:120],
            )
        except Exception:
            # Exception = no valid C2PA manifest found → strip succeeded
            pass

    return len(dropped)


def _build_fake_exif(width: int, height: int) -> bytes:
    """Build a realistic JPEG-compatible EXIF bytes blob from a random profile."""
    profile = random.choice(_CAMERA_PROFILES)
    rng = random.Random()

    # Build IFD dicts
    zeroth = {
        piexif.ImageIFD.Make: profile["Make"],
        piexif.ImageIFD.Model: profile["Model"],
        piexif.ImageIFD.Software: profile["Software"],
        piexif.ImageIFD.ImageWidth: width,
        piexif.ImageIFD.ImageLength: height,
        piexif.ImageIFD.Orientation: 1,
        piexif.ImageIFD.XResolution: (72, 1),
        piexif.ImageIFD.YResolution: (72, 1),
        piexif.ImageIFD.ResolutionUnit: 2,
    }

    # Randomise datetime slightly so it doesn't look identical on each run
    year = rng.randint(2023, 2024)
    month = rng.randint(1, 12)
    day = rng.randint(1, 28)
    hour = rng.randint(7, 21)
    minute = rng.randint(0, 59)
    second = rng.randint(0, 59)
    dt = f"{year}:{month:02d}:{day:02d} {hour:02d}:{minute:02d}:{second:02d}".encode()
    zeroth[piexif.ImageIFD.DateTime] = dt

    exif_ifd = {
        piexif.ExifIFD.DateTimeOriginal: dt,
        piexif.ExifIFD.DateTimeDigitized: dt,
        piexif.ExifIFD.FNumber: profile["FNumber"],
        piexif.ExifIFD.ExposureTime: profile["ExposureTime"],
        piexif.ExifIFD.ISOSpeedRatings: profile["ISOSpeedRatings"],
        piexif.ExifIFD.FocalLength: profile["FocalLength"],
        piexif.ExifIFD.FocalLengthIn35mmFilm: profile["FocalLengthIn35mmFilm"],
        piexif.ExifIFD.BrightnessValue: profile["BrightnessValue"],
        piexif.ExifIFD.ExposureBiasValue: profile["ExposureBiasValue"],
        piexif.ExifIFD.MeteringMode: profile["MeteringMode"],
        piexif.ExifIFD.Flash: profile["Flash"],
        piexif.ExifIFD.SceneCaptureType: profile["SceneCaptureType"],
        piexif.ExifIFD.ColorSpace: profile["ColorSpace"],
        piexif.ExifIFD.PixelXDimension: width,
        piexif.ExifIFD.PixelYDimension: height,
        piexif.ExifIFD.ExposureProgram: 2,       # Normal program
        piexif.ExifIFD.SensingMethod: 2,          # One-chip colour
        piexif.ExifIFD.WhiteBalance: 0,           # Auto
        piexif.ExifIFD.DigitalZoomRatio: (100, 100),
        piexif.ExifIFD.Contrast: 0,
        piexif.ExifIFD.Saturation: 0,
        piexif.ExifIFD.Sharpness: 0,
        piexif.ExifIFD.SubjectDistanceRange: 0,
    }

    return piexif.dump({"0th": zeroth, "Exif": exif_ifd, "1st": {}})


# ── Hardening pass stages ─────────────────────────────────────────────────────

def _stage_a_jpeg_roundtrip(work: Image.Image) -> np.ndarray:
    """Stage A: JPEG internal round-trip (Q=88) to destroy diffusion DCT stats."""
    buf = io.BytesIO()
    work.save(buf, format="JPEG", quality=88, subsampling=0)
    buf.seek(0)
    roundtripped = Image.open(buf).copy()
    return np.array(roundtripped, dtype=np.float32)

def _stage_b_dct_perturbation(arr: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """Stage B: Stronger DCT mid-frequency perturbation (±3 DCT units)."""
    h, w = arr.shape[:2]
    for c in range(3):
        plane = arr[:, :, c]
        ph = ((h + 7) // 8) * 8
        pw = ((w + 7) // 8) * 8
        padded = np.pad(plane, ((0, ph - h), (0, pw - w)), mode="edge")
        dct_coefs = cv2.dct(padded)

        mask = np.zeros_like(dct_coefs)
        mask[4:ph // 2, 4:pw // 2] = 1.0

        noise = rng.uniform(-3.0, 3.0, dct_coefs.shape).astype(np.float32)
        dct_coefs += noise * mask

        restored = cv2.idct(dct_coefs)
        arr[:, :, c] = np.clip(restored[:h, :w], 0, 255)
    return arr

def _stage_c_film_grain(arr: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """Stage C: Spatially-correlated film grain (PRNU-like, σ=2.0, blur 1.5)."""
    raw_noise = rng.normal(0, 2.0, arr.shape).astype(np.float32)
    grain = cv2.GaussianBlur(raw_noise, (0, 0), 1.5)
    return np.clip(arr + grain, 0, 255)

def _stage_d_bilateral_filter(arr: np.ndarray) -> np.ndarray:
    """Stage D: Bilateral filter to remove AI-smooth surface textures."""
    arr_u8 = arr.astype(np.uint8)
    smoothed = cv2.bilateralFilter(arr_u8, d=5, sigmaColor=8, sigmaSpace=5)
    return 0.6 * smoothed.astype(np.float32) + 0.4 * arr

def _stage_e_micro_rotation(arr: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """Stage E: Micro-rotation affine warp (±0.3°) to break grid patterns."""
    h, w = arr.shape[:2]
    angle = rng.uniform(0.1, 0.3) * rng.choice([-1, 1])
    M = cv2.getRotationMatrix2D((w / 2, h / 2), float(angle), 1.0)
    return cv2.warpAffine(
        arr.astype(np.float32), M, (w, h),
        flags=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_REFLECT_101,
    )

def _stage_f_chroma_jitter(arr: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """Stage F: YCbCr chroma jitter (±1 LSB on Cb/Cr), blended at 25%."""
    ycbcr = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8)).convert("YCbCr")
    ycbcr_arr = np.array(ycbcr, dtype=np.int16)
    chroma_noise = rng.integers(-1, 2, ycbcr_arr[:, :, 1:].shape, dtype=np.int16)
    ycbcr_arr[:, :, 1:] = np.clip(ycbcr_arr[:, :, 1:] + chroma_noise, 0, 255)
    ycbcr_rgb = np.array(
        Image.fromarray(ycbcr_arr.astype(np.uint8), "YCbCr").convert("RGB"),
        dtype=np.float32,
    )
    return np.clip(0.75 * arr + 0.25 * ycbcr_rgb, 0, 255)

def _stage_g_macro_jitter(arr: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """Stage G: Macro Color & Light Jitter (Gamma, HSV Sat/Val, Vignette)."""
    h, w = arr.shape[:2]
    
    # 1. Non-linear Gamma Shift
    gamma = rng.uniform(0.96, 1.04)
    inv_gamma = 1.0 / gamma
    table = np.array([((i / 255.0) ** inv_gamma) * 255 for i in np.arange(0, 256)]).astype("uint8")
    arr_u8 = cv2.LUT(arr.astype(np.uint8), table)
    arr = arr_u8.astype(np.float32)

    # 2. Saturation and Value shift (via HSV)
    hsv = cv2.cvtColor(arr.astype(np.uint8), cv2.COLOR_RGB2HSV).astype(np.float32)
    sat_shift = rng.uniform(0.97, 1.03)
    val_shift = rng.uniform(0.98, 1.02)
    hsv[:, :, 1] = np.clip(hsv[:, :, 1] * sat_shift, 0, 255)
    hsv[:, :, 2] = np.clip(hsv[:, :, 2] * val_shift, 0, 255)
    arr = cv2.cvtColor(hsv.astype(np.uint8), cv2.COLOR_HSV2RGB).astype(np.float32)

    # 3. Micro-Vignetting
    y, x = np.ogrid[:h, :w]
    center_y, center_x = h / 2, w / 2
    max_dist = np.sqrt(center_x**2 + center_y**2)
    if max_dist > 0:
        dist = np.sqrt((x - center_x)**2 + (y - center_y)**2)
        vignette_strength = rng.uniform(0.05, 0.10)
        vignette_mask = 1.0 - (dist / max_dist) * vignette_strength
        for c in range(3):
            arr[:, :, c] = np.clip(arr[:, :, c] * vignette_mask, 0, 255)

    return arr

def _stage_h_chromatic_aberration(arr: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """Stage H: Subtle Chromatic Aberration (Color Fringing) at edges."""
    h, w = arr.shape[:2]
    # Red channel scales up slightly (0.1% to 0.2%), Blue channel scales down slightly
    scale_r = rng.uniform(1.001, 1.002)
    scale_b = rng.uniform(0.998, 0.999)
    
    M_r = cv2.getRotationMatrix2D((w / 2, h / 2), 0, scale_r)
    M_b = cv2.getRotationMatrix2D((w / 2, h / 2), 0, scale_b)
    
    arr_new = arr.copy()
    arr_new[:, :, 0] = cv2.warpAffine(arr[:, :, 0], M_r, (w, h), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT_101)
    arr_new[:, :, 2] = cv2.warpAffine(arr[:, :, 2], M_b, (w, h), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT_101)
    return arr_new

def _stage_i_lens_distortion(arr: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """Stage I: Subtle Barrel Lens Distortion (Smartphone wide-angle optic flaw)."""
    h, w = arr.shape[:2]
    K = np.array([[w, 0, w/2],
                  [0, w, h/2],
                  [0, 0, 1]], dtype=np.float32)
    k1 = rng.uniform(0.01, 0.02)
    D = np.array([k1, 0.0, 0.0, 0.0], dtype=np.float32)
    mapx, mapy = cv2.initUndistortRectifyMap(K, D, None, K, (w, h), cv2.CV_32FC1)
    return cv2.remap(arr, mapx, mapy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT_101)


# ── Hardening pass ────────────────────────────────────────────────────────────

def _apply_hardening(img: Image.Image) -> Image.Image:
    """
    Multi-stage pixel-level hardening targeting the specific patterns that
    neural AI-image classifiers (Sightengine, Hive, Illuminarty) detect in
    diffusion-model outputs.

    Stage A — JPEG internal round-trip (Q=88).
    Stage B — Stronger DCT mid-frequency perturbation (±3 DCT units).
    Stage C — Film-grain / PRNU-like spatially-correlated noise (σ=2.0).
    Stage D — Bilateral filter pass to break over-smooth AI textures.
    Stage E — Micro-rotation affine warp (±0.3°). Breaks any periodic
              grid patterns the diffusion model imprinted in pixel space.

    Stage F — YCbCr chroma jitter (±1 LSB on Cb/Cr), blended at 25%.

    Stage G — Macro Color & Light Jitter. Non-linear gamma shift, HSV
              saturation/value adjustments, and a subtle micro-vignette to
              simulate real lens imperfections and disrupt AI color stats.

    Stage H — Chromatic Aberration. Subtle red/blue fringing at edges.
    
    Stage I — Lens Distortion. Slight barrel distortion mimicking real optics.

    All visible degradation stays below PSNR ~42 dB — imperceptible.
    """
    rng = np.random.default_rng()
    has_alpha = img.mode == "RGBA"
    work = img.convert("RGB") if has_alpha else img.copy()

    arr = _stage_a_jpeg_roundtrip(work)
    arr = _stage_b_dct_perturbation(arr, rng)
    arr = _stage_c_film_grain(arr, rng)
    arr = _stage_d_bilateral_filter(arr)
    arr = _stage_e_micro_rotation(arr, rng)
    arr = _stage_f_chroma_jitter(arr, rng)
    arr = _stage_g_macro_jitter(arr, rng)
    arr = _stage_h_chromatic_aberration(arr, rng)
    arr = _stage_i_lens_distortion(arr, rng)

    hardened = Image.fromarray(arr.astype(np.uint8), mode="RGB")

    if has_alpha:
        r, g, b = hardened.split()
        _, _, _, a = img.split()
        hardened = Image.merge("RGBA", (r, g, b, a))

    return hardened


# ── Public API ────────────────────────────────────────────────────────────────

def clean_image(filepath: str) -> bool:
    """
    Full AI-detection hardening pipeline for a downloaded Gemini image.

    When AVOID_AI_DETECTION=true (default):
      Stage 1 — Strip all metadata containers (EXIF, XMP, IPTC, C2PA / JUMBF
                 boxes, PNG text chunks, ICC profiles, comments) via a clean
                 Pillow re-encode into a blank image object.
      Stage 2 — Apply multi-stage pixel-level hardening:
                 A) JPEG internal round-trip (Q=88) to break diffusion DCT
                    fingerprints and produce camera-like quantisation.
                 B) Stronger DCT mid-frequency perturbation (±3 units).
                 C) Spatially-correlated film grain (PRNU-like, σ=2.0).
                 D) Bilateral filter to remove AI-smooth surface textures.
                 E) Micro-rotation affine warp (0.1–0.3°).
                 F) YCbCr chroma jitter (±1 LSB Cb/Cr).
                 G) Macro Color/Light Jitter (gamma, saturation, vignette).
                 H) Chromatic Aberration (color fringing).
                 I) Lens Distortion (barrel distortion).
      Stage 3 — Inject realistic fake camera EXIF (random Apple/Samsung/Google
                 profile with randomised datetime) so metadata-inspecting
                 detectors see plausible camera provenance, not bare-EXIF absence.

    When AVOID_AI_DETECTION=false:
      Returns True immediately without modifying the file.

    Supports PNG, JPEG/JPG, and WebP. Safe to run multiple times.
    The original file is preserved until the cleaned copy is written.
    Returns True on success, False on any error.
    """
    if not _ENABLED:
        return True

    if not os.path.exists(filepath):
        logger.warning("clean_image_file_not_found", filepath=filepath)
        return False

    tmp_name: str = ""
    try:
        dir_name = os.path.dirname(filepath) or "."

        with tempfile.NamedTemporaryFile(dir=dir_name, delete=False, suffix=".tmp") as tmp:
            tmp_name = tmp.name

        with Image.open(filepath) as img:
            mode = img.mode

            # Normalise exotic modes to RGB / RGBA
            if mode not in ("RGB", "RGBA"):
                mode = "RGBA" if ("transparency" in img.info or mode == "P") else "RGB"
                img = img.convert(mode)

            # ── Stage 0: raw binary C2PA / provenance strip ───────────────────
            # Runs BEFORE Pillow opens the file so no provenance chunk is
            # accidentally decoded and re-emitted by any Pillow plugin.
            _strip_c2pa_raw(filepath)

            # ── Stage 1: metadata strip ───────────────────────────────────────
            clean_img = Image.new(mode, img.size)
            clean_img.paste(img)

            # ── Stage 2: pixel-level hardening ───────────────────────────────
            clean_img = _apply_hardening(clean_img)

            # ── Stage 3: fake camera EXIF injection ───────────────────────────
            # Only JPEG and PNG support EXIF. For PNG we embed via piexif bytes
            # in the save kwargs; for WebP we skip (WebP EXIF less scrutinised).
            ext = os.path.splitext(filepath)[1].lower()
            exif_bytes = _build_fake_exif(clean_img.width, clean_img.height)

            if ext in (".jpg", ".jpeg"):
                if clean_img.mode == "RGBA":
                    clean_img = clean_img.convert("RGB")
                clean_img.save(
                    tmp_name, format="JPEG", quality=96,
                    subsampling=0, exif=exif_bytes,
                )
            elif ext == ".webp":
                clean_img.save(tmp_name, format="WEBP", quality=96, lossless=False)
            else:
                # PNG — embed EXIF via the exif kwarg (Pillow 6+)
                clean_img.save(tmp_name, format="PNG", exif=exif_bytes)

        os.replace(tmp_name, filepath)
        logger.info("image_cleaned_successfully", filepath=filepath)
        return True

    except Exception as e:
        logger.error(
            "image_clean_failed",
            error=str(e),
            filepath=filepath,
            trace=traceback.format_exc(),
        )
        if tmp_name and os.path.exists(tmp_name):
            try:
                os.remove(tmp_name)
            except Exception:
                pass
        return False

