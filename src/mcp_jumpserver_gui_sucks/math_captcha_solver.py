"""Best-effort solver for JumpServer arithmetic captcha PNGs (ops automation)."""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import tempfile
from collections import Counter
from itertools import product
from pathlib import Path

LOGGER = logging.getLogger(__name__)

_EXPR_RE = re.compile(r"(\d+)\s*([+\-*×xX])\s*(\d+)")


class CaptchaSolveError(RuntimeError):
    pass


def auto_captcha_enabled() -> bool:
    raw = os.environ.get("MCP_JUMPSERVER_GUI_SUCKS_AUTO_CAPTCHA", "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def solve_arithmetic_captcha_image(image_bytes: bytes) -> str:
    """Return the numeric answer (e.g. ``10`` for ``5*2``)."""
    errors: list[str] = []

    tess = _try_tesseract(image_bytes)
    if tess is not None:
        return tess

    try:
        return _solve_opencv(image_bytes)
    except CaptchaSolveError as exc:
        errors.append(str(exc))

    if errors:
        raise CaptchaSolveError("; ".join(errors))
    raise CaptchaSolveError("captcha solver failed")


def _parse_expression(text: str) -> str:
    cleaned = (
        text.replace("×", "*")
        .replace("x", "*")
        .replace("X", "*")
        .replace(" ", "")
        .replace("=", "")
    )
    match = _EXPR_RE.search(cleaned)
    if not match:
        raise CaptchaSolveError(f"unrecognized captcha text: {text!r}")
    left, op, right = int(match.group(1)), match.group(2), int(match.group(3))
    if op == "+":
        value = left + right
    elif op == "-":
        value = left - right
    else:
        value = left * right
    if value < 0 or value > 9999:
        raise CaptchaSolveError(f"implausible captcha result: {value}")
    return str(value)


def _try_tesseract(image_bytes: bytes) -> str | None:
    cmd = os.environ.get("MCP_JUMPSERVER_GUI_SUCKS_TESSERACT_CMD", "").strip() or shutil.which(
        "tesseract"
    )
    if not cmd:
        return None
    try:
        import cv2  # noqa: PLC0415
        import numpy as np  # noqa: PLC0415
    except ImportError:
        return None

    arr = np.frombuffer(image_bytes, dtype=np.uint8)
    gray = cv2.imdecode(arr, cv2.IMREAD_GRAYSCALE)
    if gray is None:
        return None
    gray = cv2.resize(gray, None, fx=5, fy=5, interpolation=cv2.INTER_CUBIC)
    gray = cv2.GaussianBlur(gray, (3, 3), 0)
    _, bw = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
        path = Path(tmp.name)
    try:
        cv2.imwrite(str(path), bw)
        proc = subprocess.run(
            [
                cmd,
                str(path),
                "stdout",
                "--psm",
                "7",
                "-c",
                "tessedit_char_whitelist=0123456789+-*=×xX",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        text = (proc.stdout or "").strip()
        if not text:
            return None
        return _parse_expression(text)
    except (OSError, subprocess.SubprocessError, CaptchaSolveError) as exc:
        LOGGER.debug("Tesseract captcha OCR skipped: %s", exc)
        return None
    finally:
        path.unlink(missing_ok=True)


def _solve_opencv(image_bytes: bytes) -> str:
    try:
        import cv2  # noqa: PLC0415
        import numpy as np  # noqa: PLC0415
    except ImportError as exc:
        raise CaptchaSolveError(
            "opencv-python-headless is required for auto captcha "
            "(pip install 'mcp-jumpserver-gui-sucks[captcha]')."
        ) from exc

    try:
        from PIL import Image, ImageDraw, ImageFont  # noqa: PLC0415
    except ImportError as exc:
        raise CaptchaSolveError(
            "Pillow is required for auto captcha (pip install 'mcp-jumpserver-gui-sucks[captcha]')."
        ) from exc

    templates = _build_char_templates(Image, ImageDraw, ImageFont)
    answers: list[str] = []
    arr = np.frombuffer(image_bytes, dtype=np.uint8)
    gray = cv2.imdecode(arr, cv2.IMREAD_GRAYSCALE)
    if gray is None:
        raise CaptchaSolveError("invalid captcha image bytes")

    for mode in ("otsu_inv", "otsu", "adaptive"):
        try:
            answers.append(_solve_variant(gray, templates, mode, cv2, np))
        except CaptchaSolveError:
            continue

    if not answers:
        raise CaptchaSolveError("opencv could not read any arithmetic expression")

    return Counter(answers).most_common(1)[0][0]


def _build_char_templates(Image, ImageDraw, ImageFont):
    from pathlib import Path as _Path  # noqa: PLC0415

    font_dir = _Path("/usr/share/fonts/truetype/dejavu")
    font_files = sorted(font_dir.glob("DejaVuSans*.ttf"))[:5]
    if not font_files:
        raise CaptchaSolveError("DejaVu fonts not found for captcha templates")

    templates: dict[str, list] = {ch: [] for ch in "0123456789+-*"}
    for ch in templates:
        for font_path in font_files:
            for size in (40, 48, 56, 64):
                for angle in (-14, -8, -4, 0, 4, 8, 14):
                    templates[ch].append(_render_glyph(Image, ImageDraw, ImageFont, font_path, ch, size, angle))
    return templates


def _render_glyph(Image, ImageDraw, ImageFont, font_path, ch, size, angle):
    import cv2  # noqa: PLC0415
    import numpy as np  # noqa: PLC0415

    font = ImageFont.truetype(str(font_path), size)
    probe = Image.new("L", (1, 1))
    bbox = ImageDraw.Draw(probe).textbbox((0, 0), ch, font=font)
    layer = Image.new("L", (bbox[2] - bbox[0] + 10, bbox[3] - bbox[1] + 10), 255)
    ImageDraw.Draw(layer).text((-bbox[0] + 5, -bbox[1] + 5), ch, font=font, fill=0)
    if angle:
        layer = layer.rotate(angle, expand=True, fillcolor=255)
    arr = np.array(layer)
    ink = np.where(arr < 128)
    if len(ink[0]) == 0:
        return np.zeros((32, 32), dtype=np.float32)
    crop = arr[ink[0].min() : ink[0].max() + 1, ink[1].min() : ink[1].max() + 1]
    resized = cv2.resize(crop, (32, 32), interpolation=cv2.INTER_AREA)
    return (resized < 128).astype(np.float32).flatten()


def _binarize(gray, mode: str, cv2, np):
    scaled = cv2.resize(gray, None, fx=4, fy=4, interpolation=cv2.INTER_CUBIC)
    blurred = cv2.GaussianBlur(scaled, (3, 3), 0)
    if mode == "otsu_inv":
        _, bw = cv2.threshold(blurred, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    elif mode == "otsu":
        _, bw = cv2.threshold(blurred, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        bw = cv2.bitwise_not(bw)
    else:
        bw = cv2.adaptiveThreshold(
            blurred, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, 31, 8
        )
    return bw


def _glyph_rois(bw, cv2, np):
    cut = max(160, int(bw.shape[1] * 0.4))
    left = bw[:, :cut]
    nb, _labels, stats, _ = cv2.connectedComponentsWithStats(left, connectivity=8)
    items: list[tuple[int, int, int, int, np.ndarray]] = []
    for i in range(1, nb):
        x, y, w, h, area = stats[i]
        if area < 130 or area > 400:
            continue
        if h < 12 or h > 52 or w < 6 or w > 55:
            continue
        if y > 62:
            continue
        items.append((int(x), int(y), int(w), int(h), left[y : y + h, x : x + w]))
    items.sort(key=lambda row: row[0])
    if len(items) > 3:
        items = items[:3]
    return items


def _rank_glyph(roi, allowed: str, templates: dict, cv2, np) -> list[tuple[float, str]]:
    flat = cv2.resize(roi, (32, 32), interpolation=cv2.INTER_AREA)
    vec = (flat > 127).astype(np.float32).flatten()
    scored: list[tuple[float, str]] = []
    for ch in allowed:
        scores = [1.0 - float(np.mean(np.abs(vec - tpl))) for tpl in templates[ch]]
        scored.append((max(scores), ch))
    scored.sort(reverse=True, key=lambda row: row[0])
    return scored


def _solve_variant(gray, templates, mode: str, cv2, np) -> str:
    bw = _binarize(gray, mode, cv2, np)
    items = _glyph_rois(bw, cv2, np)
    if len(items) < 3:
        raise CaptchaSolveError(f"too few glyphs ({len(items)})")

    rois = [row[4] for row in items]
    best: tuple[float, str, str] | None = None
    for start in range(0, len(rois) - 2):
        roi_triple = rois[start : start + 3]
        tops = [
            _rank_glyph(roi_triple[0], "0123456789", templates, cv2, np),
            _rank_glyph(roi_triple[1], "+-*", templates, cv2, np),
            _rank_glyph(roi_triple[2], "0123456789", templates, cv2, np),
        ]
        w1 = roi_triple[1].shape[1] / max(roi_triple[1].shape[0], 1)
        for (s1, c1), (s2, c2), (s3, c3) in product(*[t[:10] for t in tops]):
            if c2 == "-" and s2 < 0.66 and tops[1][0][1] in {"+", "*"}:
                continue
            if c2 == "-" and w1 < 1.2:
                continue
            a_digit, b_digit = int(c1), int(c3)
            if c2 == "+":
                value = a_digit + b_digit
            elif c2 == "-":
                value = a_digit - b_digit
            else:
                value = a_digit * b_digit
            if not isinstance(value, int) or value < 0 or value > 200:
                continue
            if int(c1) > 20 or int(c3) > 20:
                continue
            expr = f"{c1}{c2}{c3}"
            score = s1 + s2 + s3
            if start == 0:
                score += 0.05
            if c2 == "*":
                score += 0.22
            if c2 == "+" and tops[1][0][1] == "+":
                score += 0.06
            if best is None or score > best[0]:
                best = (score, str(value), expr)
    if best is None:
        raise CaptchaSolveError("no plausible expression")
    LOGGER.debug("Captcha OCR chose %s -> %s (score=%.3f)", best[2], best[1], best[0])
    return best[1]