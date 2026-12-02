import { FC, useEffect } from 'react';
import { AwcIcons } from '../AwcIcons';
import { VisorFrontend } from '../../VisorFrontend.tsx';
import { makeTooltip } from '../../utils/Tooltip';
import { appendToPortal, removeFromPortal } from '../../utils/portal';

export type Panel_BottomMiddle_Util = {};

export const Panel_BottomMiddle: FC<{
    visorState: VisorFrontend;
    onLoad: (util: Panel_BottomMiddle_Util) => void;
}> = ({ visorState, onLoad }) => {
    const tableElemId = `tableElem-${crypto.randomUUID()}`;
    const selectionModeContainerId = `selMode-${crypto.randomUUID()}`;
    const temporalContainerId = `temporal-${crypto.randomUUID()}`;
    useEffect(() => {
        const perspectiveOrthographicButton = AwcIcons.getWatchIcon(null, 5, true, [
            'theme-hover-background-3',
        ]);
        const crossSectionButton = AwcIcons.getSinglePlaneIcon(null, 5, true, [
            'theme-hover-background-3',
        ]);
        const wireFrameButton = AwcIcons.getMeshIcon(null, 5, true, ['theme-hover-background-3']);
        const getFullScreenButton = AwcIcons.getExpandIcon(null, 5, true, [
            'theme-hover-background-3',
        ]);
        const boundingBoxButton = AwcIcons.getModelerIcon(null, 5, true, [
            'theme-hover-background-3',
        ]);
        const tableElem = document.getElementById(tableElemId) as HTMLTableElement;
        const cells = tableElem.rows[0].cells;
        //////////////////////////
        // get references to <td> elements
        const perspectiveOrthographicCell = cells[0];
        const crossSectionCell = cells[1];
        const wireFrameCell = cells[2];
        const getFullScreenCell = cells[3];
        const boundingBoxCell = cells[4];
        //////////////////////////
        // append buttons to <td> elements
        perspectiveOrthographicCell.appendChild(perspectiveOrthographicButton);
        crossSectionCell.appendChild(crossSectionButton);
        wireFrameCell.appendChild(wireFrameButton);
        getFullScreenCell.appendChild(getFullScreenButton);
        boundingBoxCell.appendChild(boundingBoxButton);
        //////////////////////////
        // set tooltips
        const cleanupFuncs = [
            makeTooltip(perspectiveOrthographicButton, 'Perspective / Orthographic'),
            makeTooltip(crossSectionButton, 'Cross-section'),
            makeTooltip(wireFrameButton, 'Edges / Wireframe'),
            makeTooltip(getFullScreenButton, 'Fullscreen'),
            makeTooltip(boundingBoxButton, 'Bounding Box'),
        ];
        //////////////////////////
        // set onclick events on buttons
        perspectiveOrthographicCell.onclick = async () => {
            await visorState.setOrthographicModeAsync();
            await visorState.render();
        };
        crossSectionCell.onclick = async () => {
            await visorState.setCrossSectionVisibilityAsync();
            await visorState.render();
        };
        wireFrameCell.onclick = async () => {
            await visorState.setEdgeVisibilityGlobalAsync();
            await visorState.render();
        };
        getFullScreenCell.onclick = async () => {
            await visorState.toggleFullScreenAsync();
        };
        boundingBoxCell.onclick = async () => {
            await visorState.setBoundingBoxVisibilityAsync();
            await visorState.render();
        };

        //////////////////////////
        // Selection mode widget
        const selModeContainer = document.getElementById(
            selectionModeContainerId
        ) as HTMLDivElement;
        type SelectionMode = 'part' | 'vertex' | 'edge' | 'face';

        const modeIconFactories: Record<SelectionMode, () => HTMLElement> = {
            part: () => AwcIcons.getGeometryPartIcon(null, 5, true, ['theme-hover-background-3']),
            edge: () => AwcIcons.getGeometryEdgeIcon(null, 5, true, ['theme-hover-background-3']),
            face: () => AwcIcons.getGeometryFaceIcon(null, 5, true, ['theme-hover-background-3']),
            vertex: () =>
                AwcIcons.getGeometryVertexIcon(null, 5, true, ['theme-hover-background-3']),
        };
        const modeLabels: Record<SelectionMode, string> = {
            part: 'Select Part',
            edge: 'Select Edge',
            face: 'Select Face',
            vertex: 'Select Vertex',
        };

        // The currently displayed icon button
        let currentModeButton: HTMLElement = modeIconFactories.part();
        makeTooltip(currentModeButton, modeLabels.part);
        selModeContainer.appendChild(currentModeButton);

        // Floating popup – appended to <body> so it escapes overflow:auto containers
        const popup = document.createElement('div');
        popup.className = 'theme-panel-1';
        popup.style.cssText = `
            position: fixed;
            display: none;
            flex-direction: row;
            gap: 2px;
            padding: 6px;
            border-radius: 4px;
            z-index: 1000;
            white-space: nowrap;
        `;
        appendToPortal(popup);

        const subModes: SelectionMode[] = ['edge', 'face', 'vertex'];
        const popupCleanupFuncs: Array<() => void> = [];
        for (const mode of subModes) {
            const btn = modeIconFactories[mode]();
            popupCleanupFuncs.push(makeTooltip(btn, modeLabels[mode]));
            btn.onclick = (e) => {
                e.stopPropagation();
                popup.style.display = 'none';
                selectMode(mode);
            };
            popup.appendChild(btn);
        }

        let popupOpen = false;

        function selectMode(mode: SelectionMode) {
            // Reset current-mode button
            currentModeButton.remove();
            currentModeButton = modeIconFactories[mode]();
            makeTooltip(currentModeButton, modeLabels[mode]);
            selModeContainer.appendChild(currentModeButton);
            popupOpen = false;
            popup.style.display = 'none';

            currentModeButton.onclick = (e) => {
                e.stopPropagation();
                if (mode === 'part') {
                    togglePopup();
                } else {
                    // clicking again resets to part
                    selectMode('part');
                }
            };

            visorState.setSelectionMode(mode);
        }

        function togglePopup() {
            popupOpen = !popupOpen;
            if (popupOpen) {
                popup.style.display = 'flex';
                // Position above the current mode button
                const rect = currentModeButton.getBoundingClientRect();
                popup.style.left = `${rect.left + rect.width / 2}px`;
                popup.style.top = `${rect.top}px`;
                popup.style.transform = 'translateX(-50%) translateY(-100%) translateY(-4px)';
            } else {
                popup.style.display = 'none';
            }
        }

        currentModeButton.onclick = (e) => {
            e.stopPropagation();
            togglePopup();
        };

        const closePopupOnOutsideClick = (e: MouseEvent) => {
            if (!selModeContainer.contains(e.target as Node)) {
                popup.style.display = 'none';
                popupOpen = false;
            }
        };
        document.addEventListener('click', closePopupOnOutsideClick);

        cleanupFuncs.push(...popupCleanupFuncs);
        cleanupFuncs.push(() => document.removeEventListener('click', closePopupOnOutsideClick));
        cleanupFuncs.push(() => removeFromPortal(popup));
        //////////////////////////
        // VTKHDF time-step scrubber (hover popup with prev / next)
        const temporalContainer = document.getElementById(
            temporalContainerId
        ) as HTMLDivElement;
        const temporalInfo = visorState.getTemporalTimeSeriesInfo();

        if (temporalInfo != null) {
            temporalContainer.style.display = 'inline-block';

            const timeButton = AwcIcons.getEventHistoryIcon(null, 5, true, [
                'theme-hover-background-3',
            ]);
            const temporalPopup = document.createElement('div');
            temporalPopup.className = 'theme-panel-1';
            temporalPopup.style.cssText = `
                position: fixed;
                display: none;
                flex-direction: row;
                align-items: center;
                gap: 6px;
                padding: 6px 8px;
                border-radius: 4px;
                z-index: 1000;
                white-space: nowrap;
            `;
            appendToPortal(temporalPopup);

            const prevButton = AwcIcons.getArrowHeadLeftIcon(null, 5, true, [
                'theme-hover-background-3',
            ]);
            const nextButton = AwcIcons.getArrowHeadRightIcon(null, 5, true, [
                'theme-hover-background-3',
            ]);
            prevButton.style.cursor = 'pointer';
            nextButton.style.cursor = 'pointer';
            const stepLabel = document.createElement('span');
            stepLabel.style.cssText = 'min-width: 3.5em; text-align: center; font-size: 12px;';

            const PLAY_INTERVAL_MS = 400;

            let datasetId = temporalInfo.datasetId;
            let stepCount = Number(temporalInfo.timeStepCount);
            let stepIndex = Number(temporalInfo.timeStepIndex);
            let scrubbing = false;
            let playing = false;
            let playTimer: ReturnType<typeof setTimeout> | null = null;

            const syncLabel = () => {
                stepLabel.textContent = `${stepIndex + 1} / ${stepCount}`;
            };
            const syncDisabled = () => {
                const atFirst = stepIndex <= 0;
                const atLast = stepIndex >= stepCount - 1;
                prevButton.style.opacity = atFirst || scrubbing ? '0.35' : '1';
                prevButton.style.cursor = atFirst || scrubbing ? 'default' : 'pointer';
                nextButton.style.opacity = atLast || scrubbing ? '0.35' : '1';
                nextButton.style.cursor = atLast || scrubbing ? 'default' : 'pointer';
            };

            const showTemporalPopup = () => {
                temporalPopup.style.display = 'flex';
                const rect = timeButton.getBoundingClientRect();
                temporalPopup.style.left = `${rect.left + rect.width / 2}px`;
                temporalPopup.style.top = `${rect.top}px`;
                temporalPopup.style.transform =
                    'translateX(-50%) translateY(-100%) translateY(-4px)';
                syncLabel();
                syncDisabled();
            };

            const hideTemporalPopup = () => {
                temporalPopup.style.display = 'none';
            };

            const goToStep = async (targetStep: number) => {
                if (scrubbing || targetStep === stepIndex) {
                    return;
                }
                if (targetStep < 0 || targetStep >= stepCount) {
                    return;
                }
                scrubbing = true;
                syncDisabled();
                try {
                    await visorState.setTimeStepAsync(datasetId, targetStep);
                    stepIndex = targetStep;
                    syncLabel();
                } finally {
                    scrubbing = false;
                    syncDisabled();
                }
            };

            const applyStep = async (delta: number) => {
                if (delta === 0) {
                    return;
                }
                await goToStep(stepIndex + delta);
            };

            let playPauseButton: HTMLElement = AwcIcons.getPlayIcon(null, 5, true, [
                'theme-hover-background-3',
            ]);
            playPauseButton.style.cursor = 'pointer';

            const wirePlayPauseButton = () => {
                playPauseButton.onclick = (e) => {
                    e.stopPropagation();
                    if (playing) {
                        stopPlaying();
                    } else {
                        startPlaying();
                    }
                };
            };

            let playPauseTooltipCleanup: (() => void) | null = null;
            const refreshPlayPauseTooltip = () => {
                playPauseTooltipCleanup?.();
                playPauseTooltipCleanup = makeTooltip(
                    playPauseButton,
                    playing ? 'Pause' : 'Play time series'
                );
            };

            const mountPlayPauseButton = () => {
                playPauseButton.remove();
                playPauseButton = playing
                    ? AwcIcons.getPauseIcon(null, 5, true, ['theme-hover-background-3'])
                    : AwcIcons.getPlayIcon(null, 5, true, ['theme-hover-background-3']);
                playPauseButton.style.cursor = 'pointer';
                wirePlayPauseButton();
                temporalPopup.insertBefore(playPauseButton, stepLabel);
                refreshPlayPauseTooltip();
            };

            const scheduleNextPlaybackFrame = () => {
                if (!playing) {
                    return;
                }
                playTimer = window.setTimeout(() => {
                    if (!playing) {
                        return;
                    }
                    void (async () => {
                        const nextStep = stepIndex >= stepCount - 1 ? 0 : stepIndex + 1;
                        await goToStep(nextStep);
                        scheduleNextPlaybackFrame();
                    })();
                }, PLAY_INTERVAL_MS);
            };

            const stopPlaying = () => {
                playing = false;
                if (playTimer !== null) {
                    clearTimeout(playTimer);
                    playTimer = null;
                }
                mountPlayPauseButton();
                syncDisabled();
            };

            const startPlaying = () => {
                if (stepCount <= 1) {
                    return;
                }
                playing = true;
                mountPlayPauseButton();
                syncDisabled();
                scheduleNextPlaybackFrame();
            };

            temporalPopup.appendChild(prevButton);
            wirePlayPauseButton();
            temporalPopup.appendChild(playPauseButton);
            temporalPopup.appendChild(stepLabel);
            temporalPopup.appendChild(nextButton);
            refreshPlayPauseTooltip();

            cleanupFuncs.push(makeTooltip(timeButton, 'Time steps'));
            cleanupFuncs.push(makeTooltip(prevButton, 'Previous time step'));
            cleanupFuncs.push(makeTooltip(nextButton, 'Next time step'));
            cleanupFuncs.push(() => playPauseTooltipCleanup?.());
            cleanupFuncs.push(() => stopPlaying());

            prevButton.onclick = (e) => {
                e.stopPropagation();
                if (playing) {
                    stopPlaying();
                }
                if (stepIndex > 0 && !scrubbing) {
                    void applyStep(-1);
                }
            };
            nextButton.onclick = (e) => {
                e.stopPropagation();
                if (playing) {
                    stopPlaying();
                }
                if (stepIndex < stepCount - 1 && !scrubbing) {
                    void applyStep(1);
                }
            };

            let popupOpen = false;
            let popupHover = false;

            timeButton.onclick = (e) => {
                e.stopPropagation();
                popupOpen = !popupOpen;
                if (popupOpen) {
                    showTemporalPopup();
                } else {
                    hideTemporalPopup();
                }
            };

            timeButton.onmouseenter = () => {
                popupHover = true;
                showTemporalPopup();
            };
            timeButton.onmouseleave = () => {
                popupHover = false;
                window.setTimeout(() => {
                    if (!popupOpen && !popupHover && !temporalPopup.matches(':hover')) {
                        hideTemporalPopup();
                    }
                }, 200);
            };
            temporalPopup.onmouseenter = () => {
                popupHover = true;
            };
            temporalPopup.onmouseleave = () => {
                popupHover = false;
                if (!popupOpen) {
                    window.setTimeout(hideTemporalPopup, 200);
                }
            };

            const closeTemporalOnOutsideClick = (e: MouseEvent) => {
                const target = e.target as Node;
                if (
                    temporalContainer.contains(target) ||
                    temporalPopup.contains(target)
                ) {
                    return;
                }
                popupOpen = false;
                hideTemporalPopup();
            };
            document.addEventListener('click', closeTemporalOnOutsideClick);

            temporalContainer.appendChild(timeButton);
            cleanupFuncs.push(() => removeFromPortal(temporalPopup));
            cleanupFuncs.push(() =>
                document.removeEventListener('click', closeTemporalOnOutsideClick)
            );
        } else {
            temporalContainer.style.display = 'none';
        }
        //////////////////////////
        onLoad({});
        //////////////////////////
        return () => {
            for (const func of cleanupFuncs) {
                func();
            }
        };
    }, []);

    return (
        <div style={{ whiteSpace: 'nowrap', display: 'flex', alignItems: 'center', gap: '4px' }}>
            <table className={''} id={tableElemId} style={{}}>
                <tbody>
                    <tr>
                        <td></td>
                        <td></td>
                        <td></td>
                        <td></td>
                        <td></td>
                    </tr>
                </tbody>
            </table>
            <div
                id={selectionModeContainerId}
                style={{ display: 'inline-block', verticalAlign: 'top' }}
            ></div>
            <div
                id={temporalContainerId}
                style={{ display: 'none', verticalAlign: 'top' }}
            ></div>
        </div>
    );
};
