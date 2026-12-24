import { formatNumber } from './JsHelpers';

/** Min/max simulation time across steps (not assuming sorted values). */
export function simulationTimeExtents(timeValues: readonly number[]): { min: number; max: number } {
    if (timeValues.length === 0) {
        return { min: 0, max: 0 };
    }
    let min = timeValues[0];
    let max = timeValues[0];
    for (const t of timeValues) {
        if (t < min) {
            min = t;
        }
        if (t > max) {
            max = t;
        }
    }
    return { min, max };
}

export function formatSimulationTime(value: number): string {
    if (!Number.isFinite(value)) {
        return '';
    }
    if (Math.abs(value) >= 100000 || (Math.abs(value) > 0 && Math.abs(value) < 1e-4)) {
        return value.toExponential(4);
    }
    return formatNumber(value, 6, true);
}
