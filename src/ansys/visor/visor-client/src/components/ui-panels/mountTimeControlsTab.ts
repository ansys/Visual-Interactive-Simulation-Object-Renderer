import { AwcIcons } from '../AwcIcons';
import { VisorFrontend, TemporalTimeSeriesInfo } from '../../VisorFrontend.tsx';
import { makeTooltip } from '../../utils/Tooltip';
import { SimulationTimeViewportLabel } from '../SimulationTimeViewportLabel.ts';
import { formatSimulationTime, simulationTimeExtents } from '../../utils/timeSeriesUi';

const PLAY_INTERVAL_MS = 400;
const buttonClasses = ['theme-hover-background-3'];

export type TimeControlsTabHandle = {
    refreshForPartIds: (partIds: readonly number[]) => void;
    dispose: () => void;
};

function mirrorIconHorizontally(icon: HTMLElement): HTMLElement {
    icon.style.transform = 'scaleX(-1)';
    return icon;
}

export function mountTimeControlsTab(
    visorState: VisorFrontend,
    tabElem: HTMLElement,
    panelElem: HTMLElement,
    iconContainer: HTMLElement
): TimeControlsTabHandle {
    const icon = AwcIcons.getEventHistoryIcon(24, 10, true);
    iconContainer.appendChild(icon);

    const staticMessage = document.createElement('div');
    staticMessage.className = 'text-center margin-top';
    staticMessage.textContent =
        'Time controls apply to transient datasets. Select a part to begin.';
    staticMessage.style.display = 'none';

    const body = document.createElement('div');
    body.className = 'margin-top';
    body.style.display = 'none';

    const transportRow = document.createElement('div');
    transportRow.style.cssText =
        'display: flex; flex-direction: row; align-items: center; justify-content: center; gap: 4px;';

    const skipStartBtn = mirrorIconHorizontally(
        AwcIcons.getFastForwardIcon(null, 5, true, buttonClasses)
    );
    const prevBtn = AwcIcons.getArrowHeadLeftIcon(null, 5, true, buttonClasses);
    const nextBtn = AwcIcons.getArrowHeadRightIcon(null, 5, true, buttonClasses);
    const skipEndBtn = AwcIcons.getFastForwardIcon(null, 5, true, buttonClasses);
    let playPauseBtn: HTMLElement = AwcIcons.getPlayIcon(null, 5, true, buttonClasses);

    for (const btn of [skipStartBtn, prevBtn, playPauseBtn, nextBtn, skipEndBtn]) {
        btn.style.cursor = 'pointer';
        transportRow.appendChild(btn);
    }

    const stepRow = document.createElement('div');
    stepRow.className = 'margin-top';
    stepRow.style.cssText =
        'display: flex; flex-direction: row; align-items: center; flex-wrap: nowrap; gap: 6px;';
    const stepLabelSpan = document.createElement('span');
    stepLabelSpan.className = 'theme-border-color';
    stepLabelSpan.style.fontSize = '10px';
    stepLabelSpan.textContent = 'Time step';
    const stepValueGroup = document.createElement('span');
    stepValueGroup.style.cssText =
        'display: inline-flex; flex-direction: row; align-items: center; flex-wrap: nowrap; gap: 4px;';
    const stepInput = document.createElement('input');
    stepInput.type = 'number';
    stepInput.min = '1';
    stepInput.style.cssText = 'width: 4em; margin: 0; display: inline-block;';
    const stepMaxSpan = document.createElement('span');
    stepValueGroup.append(stepInput, stepMaxSpan);
    stepRow.append(stepLabelSpan, stepValueGroup);

    const timeValueRow = document.createElement('label');
    timeValueRow.className = 'margin-top';
    timeValueRow.style.display = 'block';
    const timeValueLabel = document.createElement('span');
    timeValueLabel.textContent = 'Simulation time';
    const timeValueSelect = document.createElement('select');
    timeValueSelect.style.cssText = 'min-width: 100%; margin-top: 4px; display: block;';
    timeValueRow.append(timeValueLabel, timeValueSelect);

    const sliderRow = document.createElement('div');
    sliderRow.className = 'margin-top';
    const sliderExtents = document.createElement('div');
    sliderExtents.style.cssText =
        'display: flex; justify-content: space-between; font-size: 11px; margin-bottom: 4px;';
    const sliderMinLabel = document.createElement('span');
    const sliderMaxLabel = document.createElement('span');
    sliderExtents.append(sliderMinLabel, sliderMaxLabel);
    const timeSlider = document.createElement('input');
    timeSlider.type = 'range';
    timeSlider.min = '0';
    timeSlider.max = '0';
    timeSlider.step = '1';
    timeSlider.value = '0';
    timeSlider.style.width = '100%';
    sliderRow.append(sliderExtents, timeSlider);

    const showInViewRow = document.createElement('label');
    showInViewRow.className = 'margin-top';
    showInViewRow.style.display = 'flex';
    showInViewRow.style.alignItems = 'center';
    showInViewRow.style.gap = '6px';
    const showInViewCheckbox = document.createElement('input');
    showInViewCheckbox.type = 'checkbox';
    const showInViewText = document.createElement('span');
    showInViewText.textContent = 'Show simulation time in view';
    showInViewRow.append(showInViewCheckbox, showInViewText);

    const exportSection = document.createElement('div');
    exportSection.className = 'margin-top';
    exportSection.style.cssText = 'border-top: 1px solid rgba(128,128,128,0.35); padding-top: 8px;';
    const exportHeading = document.createElement('div');
    exportHeading.style.cssText = 'font-size: 11px; margin-bottom: 6px;';
    exportHeading.textContent = 'Export animation';
    const exportPathLabel = document.createElement('label');
    exportPathLabel.style.display = 'block';
    exportPathLabel.style.fontSize = '10px';
    exportPathLabel.textContent = 'Folder on Visor server';
    const exportPathInput = document.createElement('input');
    exportPathInput.type = 'text';
    exportPathInput.placeholder = '/tmp/visor_exports';
    exportPathInput.style.cssText = 'width: 100%; margin: 4px 0 8px; box-sizing: border-box;';
    const filenameLabel = document.createElement('label');
    filenameLabel.style.display = 'block';
    filenameLabel.style.fontSize = '10px';
    filenameLabel.textContent = 'File name';
    const filenameInput = document.createElement('input');
    filenameInput.type = 'text';
    filenameInput.placeholder = 'animation.gif';
    filenameInput.value = 'animation.gif';
    filenameInput.style.cssText = 'width: 100%; margin: 4px 0 8px; box-sizing: border-box;';
    const exportHint = document.createElement('div');
    exportHint.style.cssText = 'font-size: 10px; opacity: 0.85; margin-bottom: 8px;';
    exportHint.textContent =
        'Uses the current view. Resolution 1280×720, 10 fps, GIF. Paths are on the machine running Visor.';
    const exportBtn = document.createElement('button');
    exportBtn.type = 'button';
    exportBtn.className = 'button small expanded theme-hover-background-3';
    exportBtn.textContent = 'Export';
    const exportStatus = document.createElement('div');
    exportStatus.style.cssText = 'font-size: 10px; margin-top: 6px; min-height: 1.2em;';
    const transportStatus = document.createElement('div');
    transportStatus.style.cssText = 'font-size: 10px; margin-top: 6px; min-height: 1.2em; color: #e07070;';
    exportSection.append(
        exportHeading,
        exportPathLabel,
        exportPathInput,
        filenameLabel,
        filenameInput,
        exportHint,
        exportBtn,
        exportStatus
    );

    body.append(
        transportRow,
        transportStatus,
        stepRow,
        timeValueRow,
        sliderRow,
        showInViewRow,
        exportSection
    );
    panelElem.append(staticMessage, body);

    const cleanupTooltips: Array<() => void> = [
        makeTooltip(skipStartBtn, 'First time step'),
        makeTooltip(prevBtn, 'Previous time step'),
        makeTooltip(nextBtn, 'Next time step'),
        makeTooltip(skipEndBtn, 'Last time step'),
    ];

    let temporal: TemporalTimeSeriesInfo | null = null;
    let stepIndex = 0;
    let scrubbing = false;
    let playing = false;
    let playTimer: ReturnType<typeof setTimeout> | null = null;
    let playPauseTooltipCleanup: (() => void) | null = null;
    let showTimeInView = visorState.isSimulationTimeInViewEnabled();
    showInViewCheckbox.checked = showTimeInView;
    let exporting = false;
    const viewportTimeLabel = new SimulationTimeViewportLabel(panelElem);

    const syncExportControlsDisabled = () => {
        const locked = exporting || playing || scrubbing || temporal == null;
        exportBtn.disabled = locked;
        exportPathInput.disabled = locked;
        filenameInput.disabled = locked;
        exportBtn.style.opacity = locked ? '0.5' : '1';
        exportBtn.style.cursor = locked ? 'default' : 'pointer';
    };

    const syncViewportTimeLabel = () => {
        const value =
            temporal != null ? temporal.timeStepValues[temporal.timeStepIndex] : undefined;
        viewportTimeLabel.sync(showTimeInView, value);
    };

    const setTabEnabled = (enabled: boolean) => {
        tabElem.style.opacity = enabled ? '1' : '0.45';
        tabElem.style.pointerEvents = enabled ? '' : 'none';
        tabElem.style.cursor = enabled ? 'pointer' : 'default';
        if (!enabled) {
            stopPlaying();
            body.style.display = 'none';
            staticMessage.style.removeProperty('display');
        }
    };

    const refreshPlayPauseTooltip = () => {
        playPauseTooltipCleanup?.();
        playPauseTooltipCleanup = makeTooltip(playPauseBtn, playing ? 'Pause' : 'Play');
    };

    const mountPlayPauseButton = () => {
        const parent = playPauseBtn.parentElement;
        playPauseBtn.remove();
        playPauseBtn = playing
            ? AwcIcons.getPauseIcon(null, 5, true, buttonClasses)
            : AwcIcons.getPlayIcon(null, 5, true, buttonClasses);
        playPauseBtn.style.cursor = 'pointer';
        parent?.insertBefore(playPauseBtn, nextBtn);
        playPauseBtn.onclick = onPlayPauseClick;
        refreshPlayPauseTooltip();
    };

    const syncTransportDisabled = () => {
        if (temporal == null) {
            return;
        }
        const atFirst = stepIndex <= 0;
        const atLast = stepIndex >= temporal.timeStepCount - 1;
        const locked = scrubbing || playing;
        skipStartBtn.style.opacity = atFirst || locked ? '0.35' : '1';
        skipStartBtn.style.cursor = atFirst || locked ? 'default' : 'pointer';
        prevBtn.style.opacity = atFirst || locked ? '0.35' : '1';
        prevBtn.style.cursor = atFirst || locked ? 'default' : 'pointer';
        nextBtn.style.opacity = atLast || locked ? '0.35' : '1';
        nextBtn.style.cursor = atLast || locked ? 'default' : 'pointer';
        skipEndBtn.style.opacity = atLast || locked ? '0.35' : '1';
        skipEndBtn.style.cursor = atLast || locked ? 'default' : 'pointer';
    };

    const syncControlsFromState = () => {
        if (temporal == null) {
            return;
        }
        stepInput.max = String(temporal.timeStepCount);
        stepInput.value = String(stepIndex + 1);
        stepMaxSpan.textContent = `/ ${temporal.timeStepCount}`;

        const { min, max } = simulationTimeExtents(temporal.timeStepValues);
        sliderMinLabel.textContent = formatSimulationTime(min);
        sliderMaxLabel.textContent = formatSimulationTime(max);
        const lastStep = Math.max(0, temporal.timeStepCount - 1);
        timeSlider.max = String(lastStep);
        timeSlider.value = String(stepIndex);

        const currentValue = temporal.timeStepValues[stepIndex];
        timeValueSelect.innerHTML = '';
        for (let i = 0; i < temporal.timeStepValues.length; i++) {
            const opt = document.createElement('option');
            opt.value = String(i);
            const t = temporal.timeStepValues[i];
            opt.textContent = `Step ${i + 1}: ${formatSimulationTime(t)}`;
            if (i === stepIndex) {
                opt.selected = true;
            }
            timeValueSelect.appendChild(opt);
        }
        if (currentValue !== undefined) {
            timeValueSelect.value = String(stepIndex);
        }
        syncTransportDisabled();
        syncViewportTimeLabel();
        syncExportControlsDisabled();
    };

    exportBtn.onclick = (e) => {
        e.stopPropagation();
        if (temporal == null || exporting) {
            return;
        }
        const exportPath = exportPathInput.value.trim();
        const filename = filenameInput.value.trim();
        if (!exportPath || !filename) {
            exportStatus.textContent = 'Enter a server folder and file name.';
            exportStatus.style.color = '#f0a030';
            return;
        }
        stopPlaying();
        exporting = true;
        exportStatus.textContent = 'Exporting…';
        exportStatus.style.color = '';
        syncExportControlsDisabled();
        syncTransportDisabled();
        void (async () => {
            try {
                const result = await visorState.exportAnimationAsync(
                    temporal!.datasetId,
                    exportPath,
                    filename
                );
                exportStatus.style.color = '#6ec96e';
                exportStatus.textContent = `Saved ${result.frame_count ?? '?'} frames to ${result.path ?? filename}`;
                const refreshed = visorState.getTemporalTimeSeriesInfo();
                if (refreshed != null) {
                    temporal = refreshed;
                    stepIndex = refreshed.timeStepIndex;
                }
                syncControlsFromState();
                await visorState.render();
            } catch (err) {
                exportStatus.style.color = '#e07070';
                exportStatus.textContent =
                    err instanceof Error ? err.message : 'Export failed.';
            } finally {
                exporting = false;
                syncExportControlsDisabled();
                syncTransportDisabled();
            }
        })();
    };

    showInViewCheckbox.onchange = () => {
        showTimeInView = showInViewCheckbox.checked;
        void visorState.setSimulationTimeInViewAsync(showTimeInView).then(() => {
            syncViewportTimeLabel();
        });
    };

    const goToStep = async (targetStep: number) => {
        if (temporal == null || scrubbing || targetStep === stepIndex) {
            return;
        }
        if (targetStep < 0 || targetStep >= temporal.timeStepCount) {
            return;
        }
        scrubbing = true;
        syncTransportDisabled();
        syncExportControlsDisabled();
        try {
            const sent = await visorState.setTimeStepAsync(temporal.datasetId, targetStep);
            if (!sent) {
                transportStatus.textContent =
                    'Lost connection to Visor. Restart the server and reload this page.';
                stopPlaying();
                return;
            }
            transportStatus.textContent = '';
            stepIndex = targetStep;
            temporal = { ...temporal, timeStepIndex: targetStep };
            syncControlsFromState();
            await visorState.render();
        } finally {
            scrubbing = false;
            syncTransportDisabled();
            syncExportControlsDisabled();
        }
    };

    const stopPlaying = () => {
        playing = false;
        if (playTimer !== null) {
            clearTimeout(playTimer);
            playTimer = null;
        }
        mountPlayPauseButton();
        syncTransportDisabled();
        syncExportControlsDisabled();
    };

    const scheduleNextPlaybackFrame = () => {
        if (!playing || temporal == null) {
            return;
        }
        playTimer = window.setTimeout(() => {
            if (!playing || temporal == null) {
                return;
            }
            void (async () => {
                const nextStep = stepIndex >= temporal.timeStepCount - 1 ? 0 : stepIndex + 1;
                await goToStep(nextStep);
                scheduleNextPlaybackFrame();
            })();
        }, PLAY_INTERVAL_MS);
    };

    const startPlaying = () => {
        if (temporal == null || temporal.timeStepCount <= 1) {
            return;
        }
        playing = true;
        mountPlayPauseButton();
        syncTransportDisabled();
        syncExportControlsDisabled();
        scheduleNextPlaybackFrame();
    };

    function onPlayPauseClick(e: MouseEvent) {
        e.stopPropagation();
        if (playing) {
            stopPlaying();
        } else {
            startPlaying();
        }
    }

    playPauseBtn.onclick = onPlayPauseClick;
    refreshPlayPauseTooltip();

    skipStartBtn.onclick = (e) => {
        e.stopPropagation();
        stopPlaying();
        void goToStep(0);
    };
    skipEndBtn.onclick = (e) => {
        e.stopPropagation();
        stopPlaying();
        if (temporal != null) {
            void goToStep(temporal.timeStepCount - 1);
        }
    };
    prevBtn.onclick = (e) => {
        e.stopPropagation();
        stopPlaying();
        if (stepIndex > 0) {
            void goToStep(stepIndex - 1);
        }
    };
    nextBtn.onclick = (e) => {
        e.stopPropagation();
        stopPlaying();
        if (temporal != null && stepIndex < temporal.timeStepCount - 1) {
            void goToStep(stepIndex + 1);
        }
    };

    stepInput.onchange = () => {
        stopPlaying();
        const parsed = Number(stepInput.value);
        if (!Number.isFinite(parsed)) {
            syncControlsFromState();
            return;
        }
        void goToStep(Math.round(parsed) - 1);
    };

    timeValueSelect.onchange = () => {
        stopPlaying();
        const idx = Number(timeValueSelect.value);
        if (Number.isFinite(idx)) {
            void goToStep(idx);
        }
    };

    let sliderDragging = false;
    timeSlider.oninput = () => {
        sliderDragging = true;
        if (temporal == null) {
            return;
        }
        const previewIndex = Math.round(Number(timeSlider.value));
        if (!Number.isFinite(previewIndex)) {
            return;
        }
        stepInput.value = String(previewIndex + 1);
        timeValueSelect.value = String(previewIndex);
    };
    timeSlider.onchange = () => {
        sliderDragging = false;
        stopPlaying();
        if (temporal == null) {
            return;
        }
        const target = Math.round(Number(timeSlider.value));
        if (Number.isFinite(target)) {
            void goToStep(target);
        }
    };
    timeSlider.onpointerup = () => {
        if (sliderDragging) {
            sliderDragging = false;
        }
    };

    const refreshForPartIds = (partIds: readonly number[]) => {
        const info = visorState.getTemporalTimeSeriesInfoForPartIds(partIds);
        if (info == null) {
            temporal = null;
            setTabEnabled(false);
            return;
        }
        const sameDataset = temporal?.datasetId === info.datasetId;
        temporal = info;
        // Selection refreshes (e.g. after a data-only wasm push) re-read scene
        // state; keep the active step when the dataset did not change.
        if (!sameDataset) {
            stepIndex = info.timeStepIndex;
        }
        setTabEnabled(true);
        staticMessage.style.display = 'none';
        body.style.removeProperty('display');
        syncControlsFromState();
    };

    setTabEnabled(false);
    syncExportControlsDisabled();

    return {
        refreshForPartIds,
        dispose: () => {
            stopPlaying();
            playPauseTooltipCleanup?.();
            viewportTimeLabel.dispose();
            for (const fn of cleanupTooltips) {
                fn();
            }
        },
    };
}
