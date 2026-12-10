import { LatestPickSequencer, STALE } from '../input/LatestPickSequencer';

/**
 * A sequencer hands back a run's result only while that run is the latest:
 * invalidate makes the run in flight stale without blocking later runs, and a
 * rejection propagates even from a stale run.
 */

/** A promise and its resolve and reject. */
function deferred<T>() {
    let resolve: (value: T) => void = () => {};
    let reject: (error: unknown) => void = () => {};
    const promise = new Promise<T>((res, rej) => {
        resolve = res;
        reject = rej;
    });
    return { promise, resolve, reject };
}

describe('LatestPickSequencer', () => {
    test('invalidate makes the run in flight stale and a later run resolves to its result', async () => {
        const sequencer = new LatestPickSequencer<string>();
        const first = deferred<string>();
        const firstRun = sequencer.runAsync(() => first.promise);

        sequencer.invalidate();
        first.resolve('a');

        await expect(firstRun).resolves.toBe(STALE);
        await expect(sequencer.runAsync(async () => 'b')).resolves.toBe('b');
    });

    test('a run superseded before it rejects still rejects with its error', async () => {
        const sequencer = new LatestPickSequencer<string>();
        const first = deferred<string>();
        const error = new Error('x');
        const firstRun = sequencer.runAsync(() => first.promise);

        const secondRun = sequencer.runAsync(async () => 'b');
        first.reject(error);

        await expect(firstRun).rejects.toBe(error);
        await expect(secondRun).resolves.toBe('b');
    });
});
