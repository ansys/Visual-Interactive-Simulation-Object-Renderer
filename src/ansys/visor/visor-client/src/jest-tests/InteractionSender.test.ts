import { InteractionSender, type InteractionEvent } from '../rca/InteractionSender';

/**
 * The sender keeps at most one move or wheel step in flight and one held:
 * a held move is replaced by the next, held wheel steps are summed, a held
 * event is sent when the in-flight replies settle, and any other event sends
 * the held one first, in the same turn.
 *
 * Each call returns a promise the test settles by hand.  Expected values are
 * hand-written literals.
 */

/** A call double whose replies are settled by the test, in call order. */
function makeCall() {
    const replies: { resolve: () => void; reject: (err: unknown) => void }[] = [];
    const call = jest.fn(
        (_method: string, _args: unknown[]) =>
            new Promise<unknown>((resolve, reject) => {
                replies.push({ resolve: () => resolve(undefined), reject });
            })
    );
    return { call, replies };
}

/** A sender to area 'view' as 'ServerCanvas' over a call double. */
function makeSender() {
    const { call, replies } = makeCall();
    const sender = new InteractionSender(call, 'view', 'ServerCanvas');
    return { call, replies, sender };
}

/** The events passed to call so far, in order. */
function sentEvents(call: ReturnType<typeof makeCall>['call']): unknown[] {
    return call.mock.calls.map(([, args]) => args[2]);
}

/** Let every settled reply's handlers run. */
function settle(): Promise<void> {
    return new Promise((resolve) => setTimeout(resolve, 0));
}

function move(x: number): InteractionEvent {
    return {
        type: 'MouseMove',
        x,
        y: 5,
        w: 200,
        h: 100,
        ctrlKey: false,
        altKey: false,
        shiftKey: false,
    };
}

function wheel(x: number, spinY: number, ctrlKey = false): InteractionEvent {
    return {
        type: 'MouseWheel',
        x,
        y: 5,
        w: 200,
        h: 100,
        ctrlKey,
        altKey: false,
        shiftKey: false,
        spinY,
    };
}

const RELEASE: InteractionEvent = {
    type: 'LeftButtonRelease',
    x: 40,
    y: 5,
    w: 200,
    h: 100,
    ctrlKey: false,
    altKey: false,
    shiftKey: false,
};

describe('InteractionSender', () => {
    let consoleError: jest.SpyInstance;

    beforeEach(() => {
        consoleError = jest.spyOn(console, 'error').mockImplementation(() => undefined);
    });

    afterEach(() => {
        consoleError.mockRestore();
    });

    test('moves held while one is in flight send only the latest when the reply settles', async () => {
        const { call, replies, sender } = makeSender();
        const move1 = move(10);
        const move3 = move(30);

        sender.sendMove(move1);
        sender.sendMove(move(20));
        sender.sendMove(move3);

        expect(call.mock.calls).toEqual([
            [
                'trame.rca.event',
                [
                    'view',
                    'ServerCanvas',
                    {
                        type: 'MouseMove',
                        x: 10,
                        y: 5,
                        w: 200,
                        h: 100,
                        ctrlKey: false,
                        altKey: false,
                        shiftKey: false,
                    },
                ],
            ],
        ]);

        replies[0].resolve();
        await settle();

        expect(sentEvents(call)).toEqual([move1, move3]);
    });

    test('a release sends the held move first, in the same turn', () => {
        const { call, sender } = makeSender();
        const move1 = move(10);
        const move2 = move(20);

        sender.sendMove(move1);
        sender.sendMove(move2);
        sender.sendEvent(RELEASE);

        expect(sentEvents(call)).toEqual([move1, move2, RELEASE]);
    });

    test('held wheel steps are summed and take the latest position', async () => {
        const { call, replies, sender } = makeSender();
        const wheel1 = wheel(10, 1);

        sender.sendWheel(wheel1);
        sender.sendWheel(wheel(20, 1));
        sender.sendWheel(wheel(30, 1, true));
        replies[0].resolve();
        await settle();

        expect(sentEvents(call)).toEqual([
            wheel1,
            {
                type: 'MouseWheel',
                x: 30,
                y: 5,
                w: 200,
                h: 100,
                ctrlKey: true,
                altKey: false,
                shiftKey: false,
                spinY: 2,
            },
        ]);
    });

    test('held wheel steps that sum to zero are dropped', async () => {
        const { call, replies, sender } = makeSender();
        const wheel1 = wheel(10, 1);

        sender.sendWheel(wheel1);
        sender.sendWheel(wheel(20, 1));
        sender.sendWheel(wheel(30, -1));
        replies[0].resolve();
        await settle();

        expect(sentEvents(call)).toEqual([wheel1]);
    });

    test('a wheel after a held move sends the move now and waits for both replies', async () => {
        const { call, replies, sender } = makeSender();
        const move1 = move(10);
        const move2 = move(20);
        const wheel1 = wheel(30, 1);

        sender.sendMove(move1);
        sender.sendMove(move2);
        sender.sendWheel(wheel1);
        expect(sentEvents(call)).toEqual([move1, move2]);

        replies[0].resolve();
        await settle();
        expect(sentEvents(call)).toEqual([move1, move2]);

        replies[1].resolve();
        await settle();
        expect(sentEvents(call)).toEqual([move1, move2, wheel1]);
    });

    test('a rejected reply logs the failure and sends the held move', async () => {
        const { call, replies, sender } = makeSender();
        const move1 = move(10);
        const move2 = move(20);
        const err = new Error('socket closed');

        sender.sendMove(move1);
        sender.sendMove(move2);
        replies[0].reject(err);
        await settle();

        expect(sentEvents(call)).toEqual([move1, move2]);
        expect(consoleError.mock.calls).toEqual([['[VISOR] trame.rca.event send failed', err]]);
    });

    test('a call that throws logs the failure and takes no slot', () => {
        const { call, sender } = makeSender();
        const move1 = move(10);
        const move2 = move(20);
        const err = new Error('not connected');
        call.mockImplementationOnce(() => {
            throw err;
        });

        sender.sendMove(move1);
        sender.sendMove(move2);

        expect(sentEvents(call)).toEqual([move1, move2]);
        expect(consoleError.mock.calls).toEqual([['[VISOR] trame.rca.event send failed', err]]);
    });

    test('dispose drops the held move and sends nothing more', async () => {
        const { call, replies, sender } = makeSender();
        const move1 = move(10);

        sender.sendMove(move1);
        sender.sendMove(move(20));
        sender.dispose();
        replies[0].resolve();
        await settle();
        sender.sendMove(move(30));
        sender.sendWheel(wheel(30, 1));
        sender.sendEvent(RELEASE);

        expect(sentEvents(call)).toEqual([move1]);
    });
});
