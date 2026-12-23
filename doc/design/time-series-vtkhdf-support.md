# VTKHDF time-series support in Visor

This document explains **how** Visor loads and scrubs multi-step **`.vtkhdf`** data, and **where** that behavior plugs into patterns Visor already uses: server as single source of truth (SSOT), scene-coordinator mutations, trame/widget triggers, and mode-specific client notification.

## Problem and behavior

**Transient VTKHDF** files store several simulation time steps in one file. Visor must:

1. Detect temporal VTKHDF at load and expose `timeStepCount` / `timeStepIndex` in scene state.
2. Let the user change the active step from the bottom bar (or via Python/HTTP) **without** reloading the dataset or rebuilding the whole UI on every click in CLIENT mode.
3. Keep **field colours on the model** in sync with the current step’s arrays, while optionally keeping the **legend range** that was established when the user picked a colour variable.

The browser does **not** read VTKHDF steps locally. It sends an absolute step index; the server updates VTK in place and pushes visualization state to WASM or RCA.

## How it fits the existing architecture

Visor already separates **who owns data** from **how the client is updated**:

| Pattern | Existing examples | Time series reuses it |
|---------|-------------------|------------------------|
| Registry owns VTK + runtime state | `VisorDatasetRegistry`, part properties | `set_time_step` on the same registry |
| Scene coordinator is the mutation hub | `add_dataset`, `update_variables_for_dataset`, visibility | `set_time_step_for_dataset` — same lock, same layering |
| UI → trame trigger → coordinator | Widget triggers on `SceneTriggerApp` | `@trigger("set_time_step")` + `SetTimeStepPayload` |
| Optional programmatic API | `VisorVTK`, REST on `server.py` | `VisorVTK.set_time_step`, `POST /{id}/set_time_step` |
| Mode-specific renderer hooks | `render()`, `push_without_rebuild()`, pipeline publish | Republish + `push_without_rebuild` on CLIENT |

Time-series support is intentionally **not** a parallel stack: one coordinator method, one registry API, the same local-renderer publish hooks used when variables change in place.

```mermaid
sequenceDiagram
    participant UI as Bottom bar UI
    participant Client as visor-client
    participant Trame as SceneTriggerApp
    participant Scene as VisorSceneBase
    participant Reg as VisorDatasetRegistry
    participant VTK as In-place VTK + pipelines
    participant Wasm as CLIENT wasm / SERVER RCA

    UI->>Client: step change (datasetId, step)
    Client->>Trame: trigger set_time_step
    Trame->>Scene: set_time_step_for_dataset
    Scene->>Reg: set_time_step → VisorDataset.set_time_step
    Reg->>VTK: read step + inplace_copy into existing dataset
    Scene->>Scene: metadata, variable records, republish pipelines
    Scene->>Wasm: push (CLIENT) or render (SERVER)
```

## Entry points (same coordinator)

| Source | Path |
|--------|------|
| **UI** | `set_time_step` trigger → `SceneMutationApi.set_time_step` → `set_time_step_for_dataset` |
| **Python / HTTP** | `VisorVTK.set_time_step` (with scene-change notification where applicable) → same method |

PARAVIEW mode keeps the API surface but raises `UnsupportedInModeError` until a Paraview coordinator exists — same approach as other coordinator-only features.

## Server SSOT

| Concern | Owner |
|---------|--------|
| Active step | `VisorDatasetTemporal.current_step` on `VisorDataset` |
| VTK geometry + fields | Dataset `data` — **same VTK object identity**; step changes overwrite arrays in place |
| Which variable colours each part | `RuntimePartProperties.color_variable` (unchanged when scrubbing) |
| Indices on the wire | `RuntimeDatasetState.time_step_index` / `timeStepCount` in scene JSON |

## Backend: data path

### I/O (`vtk/io/`)

| Module | Role |
|--------|------|
| `vtkhdf_temporal.py` | Step count, read step `N`, temporal detection |
| `file_to_dataset.py` | Optional `step` for `.vtkhdf` |
| `dataset_inplace_copy.py` | Copy points and point/cell arrays into the **existing** `vtkDataSet` so WASM serialization keeps stable VTK ids |

Initial open uses step `0`, or a restored `time_step_index` from persisted state when valid.

### Dataset and registry

- Temporal files get `VisorDatasetTemporal`; `VisorDataset.set_time_step(step)` validates range, reads the step, `inplace_copy_vtk_data_object`, refreshes per-part `VisorVariables`, updates `info.time_step_index`.
- `VisorDatasetRegistry.set_time_step(dataset_id, step)` delegates to the dataset; `runtime_state_dict` exposes `timeStepCount` / `timeStepIndex` for the client.

## Backend: scene coordinator vs variable updates

`set_time_step_for_dataset` is deliberately parallel to **`update_variables_for_dataset`**: registry write → `refresh_descendant_variable_metadata` → sync variable records → republish in-place pipelines → notify the client.

The differences match **what** changed:

| Phase | Variable update (`update_variables_for_dataset`) | Time step (`set_time_step_for_dataset`) |
|-------|---------------------------------------------------|----------------------------------------|
| Registry | `update_variables` | `set_time_step` |
| Variable records | Rebuild + colour reconcile (mapper ranges may follow data) | `_sync_variable_records_from_registry_without_reconcile` — **legend/mapper range unchanged** |
| WASM arrays | `_republish_in_place_dataset_pipelines` (shared helper) | same |
| CLIENT notify | `render_without_rebuild()` where the local renderer supports it | `_push_client_after_in_place_data_change()` → **`push_without_rebuild()` only** |

**Why a lighter CLIENT push on step scrub?** Step changes are driven from the **trame trigger thread**. Calling full `RenderWindow.Render` there has caused GLX/context issues (e.g. WSL). Visor already avoids GL on that thread for similar in-place updates (e.g. geometry highlight). Variable updates that go through paths safe for a minimal render use `render_without_rebuild()`; time-step scrubbing stays on **data-only push** after republishing pipelines. SERVER mode still uses normal `render()` for a new frame.

`VisorLocalRenderer.republish_part_pipeline_data` reuses **`_publish_object` / `_publish_part_mapper`** — the same hooks as other in-place data changes — so WASM sees new field values without replacing pipelines.

### Triggers and wire models

- `SetTimeStepPayload`: `datasetId`, `step` (absolute index, like other widget payloads).
- `RuntimeDatasetState`: `timeStepCount`, `timeStepIndex`.
- `app/trame/scene_trigger_app.py`, `api/server.py`, `app/visor_vtk.py` — thin wrappers into the coordinator.

## Frontend (`visor-client`)

| Piece | Role |
|-------|------|
| `VisorDatasetState` | `timeStepCount`, `timeStepIndex` from scene JSON |
| `resolveTemporalTimeSeriesInfo()` | Show scrubber when `count > 1` |
| `Panel_BottomMiddle.tsx` | Prev/next, play/pause, `n / N` |
| `SceneTriggerSends.sendSetTimeStepAsync` | Same async trigger pattern as visibility, ranges, etc. |
| Renderer `setTimeStepAsync` | CLIENT / SERVER implementations |

After a successful trigger the panel can update its step label locally; full scene JSON catches up on the next scene delivery. With `dataOnly` pushes, legend range is not forced to track per-step auto-ranges — consistent with the server’s no-reconcile policy on step change.

## Rendering modes

| Mode | After step change |
|------|-------------------|
| **CLIENT** | In-place VTK → republish pipelines → `push_without_rebuild` (`dataOnly`) |
| **SERVER** | Same VTK path → `render()` → streamed frame |
| **PARAVIEW** | Unsupported (`UnsupportedInModeError`) |

`set_time_step_for_dataset` is shared; only renderer capabilities differ (`republish_part_pipeline_data`, `push_without_rebuild`, etc. via `getattr` on the local renderer).
