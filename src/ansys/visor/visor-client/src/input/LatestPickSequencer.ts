/** What a superseded run resolves to. */
export const STALE: unique symbol = Symbol('STALE');

/** Hands back a pick's result only if no later run started and no invalidate happened while it ran. */
export class LatestPickSequencer<T> {
    /**
     * Run pick; resolves to its result if it is still the latest run when it
     * settles, else to STALE.  A rejection propagates whether or not the run
     * is stale.
     */
    async runAsync(pick: () => Promise<T>): Promise<T | typeof STALE> {
        const ticket = ++this.#latest;
        const result = await pick();
        return ticket === this.#latest ? result : STALE;
    }

    /** Mark every in-flight run stale. */
    invalidate(): void {
        ++this.#latest;
    }

    #latest = 0;
}
