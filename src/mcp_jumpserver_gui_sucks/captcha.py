from __future__ import annotations

import logging
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
import re

import httpx

LOGGER = logging.getLogger(__name__)
CAPTCHA_IMAGE_RE = re.compile(r"(?P<path>/core/auth/captcha/image/(?P<key>[0-9a-f]+)/)")


@dataclass(slots=True)
class CaptchaChallenge:
    key: str
    image_path: str
    image_bytes: bytes


def has_no_captcha_challenge(html: str) -> bool:
    return "no-captcha-challenge" in html


def fetch_captcha_challenge(client: httpx.Client, html: str) -> CaptchaChallenge | None:
    match = CAPTCHA_IMAGE_RE.search(html)
    if not match:
        return None

    image_path = match.group("path")
    captcha_key = match.group("key")
    response = client.get(image_path)
    response.raise_for_status()
    return CaptchaChallenge(
        key=captcha_key,
        image_path=image_path,
        image_bytes=response.content,
    )


def default_captcha_path(captcha_key: str) -> Path:
    base = os.environ.get("MCP_JUMPSERVER_GUI_SUCKS_CAPTCHA_DIR", "").strip()
    if base:
        root = Path(base).expanduser()
    elif sys.platform == "darwin":
        root = Path("/private/tmp")
    else:
        root = Path(tempfile.gettempdir())
    return root / f"jumpserver-captcha-{captcha_key}.png"


def save_captcha_challenge(
    challenge: CaptchaChallenge,
    *,
    path: Path | None = None,
) -> Path:
    target_path = path or default_captcha_path(challenge.key)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_bytes(challenge.image_bytes)
    LOGGER.debug("Saved login captcha image to %s.", target_path)
    return target_path


def open_captcha_path(path: Path) -> str | None:
    command = ["open", str(path)] if sys.platform == "darwin" else ["xdg-open", str(path)]
    try:
        subprocess.run(command, check=True)
    except FileNotFoundError:
        return f"The image opener command is unavailable for this platform: {command[0]}"
    except subprocess.CalledProcessError as exc:
        return f"The image opener command failed with exit status {exc.returncode}."
    return None


def resolve_captcha_answer(
    challenge: CaptchaChallenge,
    *,
    interactive: bool = True,
    force_manual: bool = False,
) -> str:
    """Solve arithmetic captcha or prompt on a TTY."""
    from .cli_login import LoginFlowError
    from .math_captcha_solver import CaptchaSolveError, auto_captcha_enabled, solve_arithmetic_captcha_image

    if auto_captcha_enabled() and not force_manual:
        try:
            answer = solve_arithmetic_captcha_image(challenge.image_bytes)
            LOGGER.info("Arithmetic captcha solved automatically.")
            return answer
        except CaptchaSolveError as exc:
            LOGGER.warning("Auto captcha solve failed: %s", exc)

    if not interactive:
        raise LoginFlowError(
            "Arithmetic captcha is required but automatic solving failed. "
            "Install tesseract-ocr or set MCP_JUMPSERVER_GUI_SUCKS_AUTO_CAPTCHA=false "
            "and complete login interactively."
        )

    saved_path, open_error = save_and_open_captcha_challenge(challenge)
    print(f"Captcha challenge image saved to {saved_path}")
    if open_error:
        print(f"Could not open the captcha image automatically: {open_error}")
    else:
        print("Opened the captcha image in the system viewer.")
    print("If the captcha image shows a math expression, enter the computed result.")
    answer = input("Enter captcha answer: ").strip()
    if not answer:
        raise LoginFlowError("Missing captcha value.")
    return answer


def build_captcha_form_fields(challenge: CaptchaChallenge, answer: str) -> dict[str, str]:
    return {
        "captcha_0": challenge.key,
        "captcha_1": answer.strip(),
    }


def save_and_open_captcha_challenge(
    challenge: CaptchaChallenge,
    *,
    path: Path | None = None,
) -> tuple[Path, str | None]:
    saved_path = save_captcha_challenge(challenge, path=path)
    open_error = open_captcha_path(saved_path)
    if open_error:
        LOGGER.warning("Could not open the captcha image automatically: %s", open_error)
    else:
        LOGGER.debug("Opened the captcha image in the system viewer.")
    return saved_path, open_error
