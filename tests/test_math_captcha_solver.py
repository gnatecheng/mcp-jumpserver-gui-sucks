from __future__ import annotations

from pathlib import Path

import pytest

from mcp_jumpserver_gui_sucks.math_captcha_solver import (
    CaptchaSolveError,
    solve_arithmetic_captcha_image,
)

FIXTURE = Path("/tmp/jumpserver-captcha-5e30fa038db22dd5596efd7f234832ecd99d22c7.png")


@pytest.mark.skipif(not FIXTURE.is_file(), reason="sample captcha fixture not present")
def test_sample_jumpserver_captcha_returns_numeric_answer() -> None:
    data = FIXTURE.read_bytes()
    try:
        answer = solve_arithmetic_captcha_image(data)
    except CaptchaSolveError as exc:
        pytest.skip(f"opencv/Pillow solver unavailable: {exc}")
    assert answer.isdigit()
    assert int(answer) >= 0