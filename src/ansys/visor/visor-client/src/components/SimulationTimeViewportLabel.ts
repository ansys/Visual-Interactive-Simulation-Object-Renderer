import { formatSimulationTime } from '../utils/timeSeriesUi';

function findViewportRoot(start: HTMLElement): HTMLElement | null {
    let el: HTMLElement | null = start;
    while (el) {
        const canvas = el.querySelector('canvas');
        if (canvas?.parentElement) {
            return canvas.parentElement as HTMLElement;
        }
        el = el.parentElement;
    }
    return null;
}

/** Bottom-left HTML label for simulation time (CLIENT mode viewport). */
export class SimulationTimeViewportLabel {
    readonly #root: HTMLElement;
    readonly #text: HTMLElement;

    constructor(anchor: HTMLElement) {
        const container = findViewportRoot(anchor) ?? anchor;
        this.#root = document.createElement('div');
        this.#root.style.cssText =
            'position:absolute;left:12px;bottom:12px;z-index:998;display:none;' +
            'padding:6px 10px;background:rgba(0,0,0,0.65);color:#fff;font-size:14px;' +
            'border-radius:4px;pointer-events:none;';
        this.#text = document.createElement('span');
        this.#root.appendChild(this.#text);
        if (getComputedStyle(container).position === 'static') {
            container.style.position = 'relative';
        }
        container.appendChild(this.#root);
    }

    sync(visible: boolean, timeValue: number | undefined): void {
        if (!visible || timeValue === undefined || !Number.isFinite(timeValue)) {
            this.#root.style.display = 'none';
            return;
        }
        this.#text.textContent = formatSimulationTime(timeValue);
        this.#root.style.removeProperty('display');
    }

    dispose(): void {
        this.#root.remove();
    }
}