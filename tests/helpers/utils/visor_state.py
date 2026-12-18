# ©2026, ANSYS Inc part of Synopsys. Unauthorized use, distribution or duplication is prohibited.

"""
Helpers that read the Visor viewer state from Python tests.

save_state is async (it runs on the Trame event loop), so tests call it through
the server manager's AsyncRunner and block until the state is written.
"""

from __future__ import annotations

from pathlib import Path


def save_state_sync(visor, state_dir: str | Path, force_snapshot: bool = False) -> None:
    """Call the async save_state on the Trame event loop, blocking until done.

    Parameters
    ----------
    visor : Visor
        Running Visor instance.
    state_dir : str | Path
        Existing directory where visor.json and the snapshots are written.
    force_snapshot : bool
        If True, mark all datasets as dirty so snapshots are always written
        to state_dir regardless of prior save history.
    """
    if force_snapshot:
        for dataset in visor._scene.datasets.values():
            dataset.is_dirty = True
    runner = visor._server_manager._async_runner
    runner.run_coroutine_block(visor.save_state(str(state_dir)), False)
