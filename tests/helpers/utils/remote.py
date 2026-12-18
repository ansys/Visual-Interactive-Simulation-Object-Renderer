# ©2026, ANSYS Inc part of Synopsys. Unauthorized use, distribution or duplication is prohibited.

"""
Playwright helpers for the remote rendering (SERVER mode) regression tests.

In SERVER mode the Visor server renders the scene and streams it to the browser
as JPEG frames. The client shows each frame in one <img> inside the viewer
container (ServerCanvas.ts) by setting its ``src`` to a new ``blob:`` URL.
In CLIENT mode the browser downloads the VTK wasm bundle and renders the scene
into a WebGL canvas.

Provides reusable functions for:
  - Detecting the VTK wasm download
  - Counting the decoded stream frames
  - Opening the viewer and reloading it with one startup time budget
  - Reading the saved viewer state (visor.json) and polling it

Frame readiness contract: one decoded frame on load and one on reload. To prove
streaming continues, a test triggers one more frame on purpose (resize,
interaction or API call) and counts it from ``frame_count`` taken just before.
No helper waits for a spontaneous frame.
"""

from __future__ import annotations

import json
import math
import time
from pathlib import Path
from typing import Callable

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Locator, Page

from tests.helpers.utils.canvas import wait_for_canvas, wait_for_webgl
from tests.helpers.utils.ui_selectors import canvas_container
from tests.helpers.utils.visor_state import save_state_sync

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Time allowed from before navigation (or reload) until the first frame is shown
STARTUP_BUDGET_MS = 15_000
# Time allowed for a new frame after a deliberate resize, interaction or API call
FRAME_AFTER_ACTION_MS = 10_000
# Time allowed for the saved state to reach an expected value, and poll interval
STATE_TIMEOUT_S = 10.0
STATE_POLL_INTERVAL_S = 0.25
# Browser viewport used by every remote rendering test
VIEWPORT = {"width": 1400, "height": 900}

SERVER_MODE = "server"
CLIENT_MODE = "client"

# Name of the state file written by Visor.save_state
STATE_FILE_NAME = "visor.json"
# Prefix of the numbered sub-directories created by saved_state
STATE_DIR_PREFIX = "state_"

# Installed with page.add_init_script so it runs before any page script, on every
# navigation and reload. The image 'load' event does not bubble, so the listener is
# registered on document in the capture phase. Each frame has its own blob: URL, so
# the Set holds one entry per decoded frame. The guard keeps the script idempotent
# when it is installed more than once on the same page.
_FRAME_COUNTER_JS = """
(() => {
  if (window.__visorFrames) return;
  window.__visorFrames = new Set();
  document.addEventListener('load', (event) => {
    const target = event.target;
    if (target && target.tagName === 'IMG' && target.src.startsWith('blob:')) {
      window.__visorFrames.add(target.src);
    }
  }, true);
})();
"""

_FRAME_COUNT_JS = "() => (window.__visorFrames ? window.__visorFrames.size : 0)"

# CSS selector of the stream <img>, the same element as stream_img()
_STREAM_IMG_CSS = ".visor-viewer-background img"

# True once the stream <img> shows a decoded blob: frame and the counter saw it
_FIRST_FRAME_JS = """
(selector) => {
  const img = document.querySelector(selector);
  if (!img || !img.complete || img.naturalWidth === 0) return false;
  if (!img.src.startsWith('blob:')) return false;
  return !!window.__visorFrames && window.__visorFrames.size >= 1;
}
"""

_NEW_FRAMES_JS = "(target) => !!window.__visorFrames && window.__visorFrames.size >= target"


# ---------------------------------------------------------------------------
# Stream image and wasm detection
# ---------------------------------------------------------------------------

def stream_img(page: Page) -> Locator:
    """The <img> that shows the SERVER stream frames.

    It has no stable selector yet, so it is found as the image inside the viewer
    container. Only this function changes when a data-testid is added.
    """
    return canvas_container(page).locator("img")


def capture_wasm_requests(page: Page) -> list[str]:
    """Record the URL of every ``.wasm`` request the page makes.

    Call it before navigation. The returned list keeps filling while the page is
    open, including after a reload, so a test can check it at any time.
    """
    wasm_urls: list[str] = []

    def _on_request(request) -> None:
        # Ignore the query string, only the path decides whether it is a wasm file
        path = request.url.split("?", 1)[0]
        if path.endswith(".wasm"):
            wasm_urls.append(request.url)

    page.on("request", _on_request)
    return wasm_urls


# ---------------------------------------------------------------------------
# Frame counter
# ---------------------------------------------------------------------------

def install_frame_counter(page: Page) -> None:
    """Count the decoded stream frames from the start of every navigation.

    The counter restarts at 0 on each navigation or reload (new window).
    """
    page.add_init_script(_FRAME_COUNTER_JS)


def frame_count(page: Page) -> int:
    """Number of distinct decoded frames since the last navigation (0 if no counter)."""
    return int(page.evaluate(_FRAME_COUNT_JS))


def wait_for_new_frames(page: Page, since: int, n: int = 1, timeout_ms: int = FRAME_AFTER_ACTION_MS) -> None:
    """Wait until at least *n* new frames were decoded after the count *since*.

    Only call it after a deliberate resize, interaction or API call; take *since*
    with ``frame_count(page)`` just before that action.

    Raises
    ------
    AssertionError
        If the new frames do not arrive within *timeout_ms*.
    """
    target = since + n
    try:
        page.wait_for_function(_NEW_FRAMES_JS, arg=target, timeout=timeout_ms)
    except PlaywrightError as exc:
        raise AssertionError(
            f"Expected {n} new frame(s) after {since} within {timeout_ms} ms, "
            f"got {frame_count(page) - since}"
        ) from exc


# ---------------------------------------------------------------------------
# Open and reload the viewer
# ---------------------------------------------------------------------------

def _remaining_ms(deadline: float) -> int:
    """Milliseconds left until *deadline* (a time.monotonic() value).

    Raises AssertionError when nothing is left. Playwright treats timeout=0 as
    "no timeout", so 0 must never be passed on.
    """
    remaining = int((deadline - time.monotonic()) * 1000)
    if remaining <= 0:
        raise AssertionError("startup budget exhausted")
    return remaining


def _wait_first_frame(page: Page, mode: str, deadline: float) -> None:
    """Wait until the viewer shows its first rendered image before *deadline*.

    SERVER: the stream <img> shows a decoded blob: frame.
    CLIENT: the wasm canvas is visible and its WebGL context is alive.
    Each wait gets only the budget that is left.

    Raises
    ------
    AssertionError
        If the viewer is not ready in time.
    """
    try:
        if mode == SERVER_MODE:
            page.wait_for_function(_FIRST_FRAME_JS, arg=_STREAM_IMG_CSS, timeout=_remaining_ms(deadline))
        else:
            remaining = _remaining_ms(deadline)
            wait_for_canvas(page, attached_timeout=remaining, visible_timeout=remaining)
            wait_for_webgl(page, timeout_ms=_remaining_ms(deadline))
    except PlaywrightError as exc:
        raise AssertionError(f"{mode.upper()} viewer showed no frame within the startup budget") from exc


def open_viewer(page: Page, url: str, mode: str, budget_ms: int = STARTUP_BUDGET_MS) -> list[str]:
    """Open the viewer at *url* and wait for its first frame within *budget_ms*.

    The budget is measured from just before navigation. ``domcontentloaded`` is used
    instead of ``networkidle`` so the budget is spent only on rendering.

    Returns
    -------
    list[str]
        The live list of ``.wasm`` request URLs (see ``capture_wasm_requests``).
    """
    wasm_urls = capture_wasm_requests(page)
    install_frame_counter(page)
    page.set_viewport_size(VIEWPORT)

    deadline = time.monotonic() + budget_ms / 1000
    page.goto(url, wait_until="domcontentloaded")
    _wait_first_frame(page, mode, deadline)
    return wasm_urls


def reload_and_wait_for_frame(page: Page, mode: str, budget_ms: int = STARTUP_BUDGET_MS) -> None:
    """Reload the page and wait for its first frame within a fresh *budget_ms*.

    The page must have been opened with ``open_viewer`` (frame counter installed).
    """
    deadline = time.monotonic() + budget_ms / 1000
    page.reload(wait_until="domcontentloaded")
    _wait_first_frame(page, mode, deadline)


# ---------------------------------------------------------------------------
# Saved viewer state
# ---------------------------------------------------------------------------

def saved_state(visor, tmp_path: Path, force_snapshot: bool = False) -> dict:
    """Save the viewer state into a new numbered folder of *tmp_path* and return visor.json.

    A new folder per call keeps every saved state for the failure report.
    """
    index = len(list(tmp_path.glob(f"{STATE_DIR_PREFIX}*")))
    state_dir = tmp_path / f"{STATE_DIR_PREFIX}{index:03d}"
    state_dir.mkdir(parents=True)

    save_state_sync(visor, state_dir, force_snapshot=force_snapshot)
    state_file = state_dir / STATE_FILE_NAME
    return json.loads(state_file.read_text())


def wait_for_state(
    visor,
    tmp_path: Path,
    predicate: Callable[[dict], bool],
    timeout_s: float = STATE_TIMEOUT_S,
    interval_s: float = STATE_POLL_INTERVAL_S,
) -> dict:
    """Poll the saved state until ``predicate(state)`` is true and return that state.

    A KeyError or IndexError raised by the predicate counts as "not yet", because the
    expected entry may not exist until the change reaches the server.

    Raises
    ------
    AssertionError
        With the last state and the last predicate error if the timeout expires.
    """
    deadline = time.monotonic() + timeout_s
    last_state = None
    last_error = None
    while True:
        last_state = saved_state(visor, tmp_path)
        try:
            if predicate(last_state):
                return last_state
            last_error = None
        except (KeyError, IndexError) as exc:
            last_error = exc

        if time.monotonic() >= deadline:
            break
        time.sleep(interval_s)

    raise AssertionError(
        f"Saved state did not match within {timeout_s} s. "
        f"Last predicate error: {last_error!r}. Last state: {json.dumps(last_state)}"
    )


# ---------------------------------------------------------------------------
# Camera interaction
# ---------------------------------------------------------------------------

DRAG_DX = 150
DRAG_DY = 60
DRAG_STEPS = 10


def camera_from_state(state: dict) -> dict:
    """Return the persisted camera from a saved viewer state."""
    return state["scene"]["camera"]


def cameras_close(a: dict, b: dict, rel: float = 1e-3) -> bool:
    """Compare user-controlled camera fields with a relative tolerance."""
    if a["parallelProjection"] != b["parallelProjection"]:
        return False

    scale = max(math.dist(a["position"], a["focalPoint"]), 1e-9)
    for field in ("position", "focalPoint"):
        if any(abs(x - y) > rel * scale for x, y in zip(a[field], b[field])):
            return False
    if any(abs(x - y) > rel for x, y in zip(a["viewUp"], b["viewUp"])):
        return False
    return all(math.isclose(a[field], b[field], rel_tol=rel) for field in ("viewAngle", "parallelScale"))


def drag_in_viewer(page: Page, dx: int = DRAG_DX, dy: int = DRAG_DY, steps: int = DRAG_STEPS) -> None:
    """Drag within the viewer, keeping the complete gesture inside its container."""
    box = canvas_container(page).bounding_box()
    assert box is not None, "viewer container has no bounding box"
    assert abs(dx) < box["width"] / 2, f"drag dx={dx} exceeds half the viewer width"
    assert abs(dy) < box["height"] / 2, f"drag dy={dy} exceeds half the viewer height"

    x = box["x"] + box["width"] / 2
    y = box["y"] + box["height"] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    try:
        page.mouse.move(x + dx, y + dy, steps=steps)
    finally:
        page.mouse.up()
