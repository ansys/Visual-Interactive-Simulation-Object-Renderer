"""Formatting simulation time for on-screen labels and exported animations."""

import math


def format_simulation_time(value: float) -> str:
    """Match the visor-client ``formatSimulationTime`` rules closely."""
    if not math.isfinite(value):
        return ""
    if abs(value) >= 100_000 or (abs(value) > 0 and abs(value) < 1e-4):
        return f"{value:.4e}"
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return text if text else "0"