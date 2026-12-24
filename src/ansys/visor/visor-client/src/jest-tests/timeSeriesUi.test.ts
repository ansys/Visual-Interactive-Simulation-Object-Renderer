import { simulationTimeExtents } from '../utils/timeSeriesUi';

describe('timeSeriesUi', () => {
    test('simulationTimeExtents spans all step values', () => {
        expect(simulationTimeExtents([0, 8, 8.5, 10])).toEqual({ min: 0, max: 10 });
    });
});
