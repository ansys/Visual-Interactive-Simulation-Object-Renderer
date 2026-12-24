/** The trame-rca method every interaction event is sent through. */
const EVENT_METHOD = 'trame.rca.event';

/** One vtk-js interaction event: element pixels, origin bottom-left. */
export type InteractionEvent = {
    type: string;
    x: number;
    y: number;
    w: number;
    h: number;
    ctrlKey: boolean;
    altKey: boolean;
    shiftKey: boolean;
    spinY?: number;
};

/** Sends interaction events to one RCA area, keeping at most one move or wheel step in flight and one held. */
export class InteractionSender {
    /** Send through `call` to `area` as `source`. */
    constructor(
        call: (method: string, args: unknown[]) => Promise<unknown>,
        area: string,
        source: string
    ) {
        this.#call = call;
        this.#area = area;
        this.#source = source;
    }

    /** Send the move now if no move or wheel step is in flight; otherwise hold it in place of any held move. */
    sendMove(event: InteractionEvent): void {
        if (this.#disposed) {
            return;
        }
        if (this.#inFlight === 0) {
            this.#sendPaced(event);
            return;
        }
        if (this.#held != null && this.#held.type !== event.type) {
            this.#sendHeld();
        }
        this.#held = event;
    }

    /** Send the wheel step now if no move or wheel step is in flight; otherwise add its spin to any held wheel step. */
    sendWheel(event: InteractionEvent): void {
        if (this.#disposed) {
            return;
        }
        if (this.#inFlight === 0) {
            this.#sendPaced(event);
            return;
        }
        const held = this.#held;
        if (held != null && held.type === event.type) {
            const spinY = (held.spinY ?? 0) + (event.spinY ?? 0);
            // Opposite steps cancel: each step scales the dolly by the same factor.
            this.#held = spinY === 0 ? null : { ...event, spinY };
            return;
        }
        if (held != null) {
            this.#sendHeld();
        }
        this.#held = event;
    }

    /** Send any held move or wheel step, then this event, now. */
    sendEvent(event: InteractionEvent): void {
        if (this.#disposed) {
            return;
        }
        this.#sendHeld();
        this.#send(event);
    }

    /** Drop any held event and send nothing more. */
    dispose(): void {
        this.#disposed = true;
        this.#held = null;
    }

    readonly #call: (method: string, args: unknown[]) => Promise<unknown>;
    readonly #area: string;
    readonly #source: string;
    /** Paced calls whose replies have not settled. */
    #inFlight = 0;
    #held: InteractionEvent | null = null;
    #disposed = false;

    /** Send the held event, if any, as a paced call. */
    #sendHeld(): void {
        const held = this.#held;
        if (held == null) {
            return;
        }
        this.#held = null;
        this.#sendPaced(held);
    }

    /** Send event as a paced call that occupies the slot until its reply settles. */
    #sendPaced(event: InteractionEvent): void {
        const reply = this.#send(event);
        if (reply == null) {
            return;
        }
        this.#inFlight += 1;
        reply.then(this.#onPacedSettled);
    }

    /** Call the event method with event, logging a rejection or a throw; null when the call threw, since nothing was sent. */
    #send(event: InteractionEvent): Promise<void> | null {
        let reply: Promise<unknown>;
        try {
            reply = this.#call(EVENT_METHOD, [this.#area, this.#source, event]);
        } catch (err) {
            InteractionSender.#logFailure(err);
            return null;
        }
        return reply.then(
            () => undefined,
            (err) => InteractionSender.#logFailure(err)
        );
    }

    /** Free one paced slot, and send the held event once no paced call is in flight. */
    #onPacedSettled = (): void => {
        this.#inFlight -= 1;
        if (!this.#disposed && this.#inFlight === 0) {
            this.#sendHeld();
        }
    };

    static #logFailure(err: unknown): void {
        console.error('[VISOR] trame.rca.event send failed', err);
    }
}
