"""Helpers for starting Visor instances in end-to-end tests."""

import time
from collections.abc import Callable

import requests

from ansys.visor.viewer import Visor
from ansys.visor.viewer.core.visor_enums import RenderingMode
from tests.helpers.utils.ports import reserved_port

INSTANCE_READY_TIMEOUT_S = 45.0
INSTANCE_POLL_INTERVAL_S = 1.5
HTTP_REQUEST_TIMEOUT_S = 2
HTTP_OK = 200


def start_visor_instance(
    host: str,
    asset_path: str | None = None,
    metadata_path: str | None = None,
    *,
    rendering_mode: RenderingMode | str | None = None,
    dark_mode: bool | None = None,
    before_start: Callable[[Visor], object] | None = None,
) -> tuple[Visor, str]:
    """Start a Visor instance on a free port, wait until it responds, and return it with its URL."""
    with reserved_port(host=host) as (host_name, port, guard):
        url = f"http://{host_name}:{port}/index.html"
        guard.close()

        if rendering_mode is None:
            visor = Visor(url=url, dark_mode=dark_mode)
        else:
            visor = Visor(url=url, rendering_mode=rendering_mode, dark_mode=dark_mode)

        if before_start is not None:
            before_start(visor)
        visor.start(asset_path, metadata=metadata_path)

    _wait_http_ok(url)
    return visor, url


def _wait_http_ok(url: str) -> None:
    """Poll *url* until it answers HTTP 200, or raise after the readiness timeout."""
    deadline = time.monotonic() + INSTANCE_READY_TIMEOUT_S
    last_error = None
    while time.monotonic() < deadline:
        try:
            response = requests.get(url, timeout=HTTP_REQUEST_TIMEOUT_S)
            if response.status_code == HTTP_OK:
                return
            last_error = f"HTTP {response.status_code}"
        except requests.RequestException as error:
            last_error = error
        time.sleep(INSTANCE_POLL_INTERVAL_S)
    raise RuntimeError(
        f"Visor visualizer not reachable at {url} within {INSTANCE_READY_TIMEOUT_S} s. "
        f"Last error: {last_error!r}"
    )
