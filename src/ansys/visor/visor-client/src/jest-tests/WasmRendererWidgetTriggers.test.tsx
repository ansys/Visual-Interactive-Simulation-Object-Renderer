import { WasmRenderer } from '../renderer/WasmRenderer';
import type { WasmRendererAnnotation } from '../renderer/RendererAnnotation';
import type VtkScene from '../wasm/VtkScene';
import type { TrameTriggerSender } from '../renderer/IRenderer';

/**
 * WasmRenderer's view-level widget *send* surface: the four methods that
 * carry a scene-wide toggle to the matching server trigger, and the
 * orthographic flag seed that `createAsync` performs.
 *
 * Two things are pinned here, and they are separate on purpose.
 *
 *   1. Each of the four methods, **called with no argument**, sends its
 *      trigger once carrying the value the widget settled on -- not the
 *      argument it was passed. The toolbar calls all four with no argument,
 *      so the argument is `undefined` and only the widget knows the value.
 *      Forwarding the argument instead of reading the widget back would put
 *      `undefined` on the wire and fail nowhere a gate can see it. Every
 *      expected payload below is a hand-written literal.
 *
 *   2. `createAsync` leaves `isOrthographicEnabled()` agreeing with the wasm
 *      camera before any setter has run. Without the seed the flag is the
 *      literal `false` its field initialiser gives it, whatever the camera
 *      says, and the fault appears only in the running application -- on a
 *      rebuild, where `getAppStateAsync` reads that flag and saves it.
 *
 * Also pinned: with no sender injected the four sends are no-ops that do not
 * throw, and a failed widget send is logged under its own prefix, naming the
 * trigger and carrying no node id.
 *
 * Also pinned: `resizeAsync` fits the orientation widget to the window as it
 * stands after the scene resize.
 *
 * Also pinned: `resizeAsync` reports the window's device pixel ratio to
 * `set_pixel_scale`, so the server draws the geometry highlight at the size
 * the wasm canvas shows it.
 *
 * Also pinned: a geometry highlight and a clear each send
 * `set_geometry_highlight` with the pick, so the server draws and drops it;
 * the scene no longer draws one of its own.
 *
 * Also pinned: a geometry pick sends `pick_geometry_in_view` once, with the
 * clicked pixel of the window in render-window pixels, the window's size and
 * the camera record, so the server picks through the view the user sees.
 * A part pick does the same through `pick_part_in_view` and returns the
 * server's node id.
 *
 * Modelled on `WasmRendererPartTriggers.test.tsx`, which does the same for
 * the six per-part sends.
 */

const NODE_ID = 7;
const ACTOR_ID = 101;
const PROPERTY_ID = 102;
const MAPPER_ID = 103;
const ORIENTATION_WIDGET_ID = 201;
const PLANE_ID = 202;
const PLANE_WIDGET_ID = 203;
const PLANE_REPRESENTATION_ID = 204;
const BOUNDING_BOX_ALGORITHM_ID = 205;
const BOUNDING_BOX_OUTLINE_ID = 206;
const BOUNDING_BOX_AXES_ID = 207;

/** Three actor node ids for the edge fan-out. Hand-written literals. */
const FAN_OUT_ACTOR_IDS = [11, 12, 13];

/** What the wasm camera reports for `GetParallelProjection()`. */
const PARALLEL = 1;
const PERSPECTIVE = 0;

/**
 * The annotation the renderer is built from.
 *
 * `EdgesWidget` fans the global toggle out to every node id the annotation
 * carries, calling the renderer's own per-node `setEdgeVisibilityAsync`. Every
 * node shares one set of handles: the fan-out is addressed by node id, and
 * nothing here resolves a pick back to a node.
 */
function makeAnnotation(nodeIds: number[] = [NODE_ID]): WasmRendererAnnotation {
    const handles = { actorId: ACTOR_ID, propertyId: PROPERTY_ID, mapperId: MAPPER_ID };
    return {
        rendererKind: 'wasm',
        nodes: Object.fromEntries(nodeIds.map((id) => [String(id), handles])),
        widgets: {
            orientationWidgetId: ORIENTATION_WIDGET_ID,
            crossSectionPlaneId: PLANE_ID,
            crossSectionPlaneWidgetId: PLANE_WIDGET_ID,
            crossSectionPlaneRepresentationId: PLANE_REPRESENTATION_ID,
            boundingBoxAlgorithmId: BOUNDING_BOX_ALGORITHM_ID,
            boundingBoxOutlineActorId: BOUNDING_BOX_OUTLINE_ID,
            boundingBoxAxesActorId: BOUNDING_BOX_AXES_ID,
        },
    };
}

function makeFakeWasmObjects() {
    const actor = {
        SetVisibility: jest.fn(async () => undefined),
    };
    const property = {
        SetEdgeColor: jest.fn(async () => undefined),
        EdgeVisibilityOn: jest.fn(async () => undefined),
        EdgeVisibilityOff: jest.fn(async () => undefined),
    };
    // Stands in for the plane, the plane representation, the plane widget,
    // and the bounding-box outline and axes actors. The
    // bounding-box widget queries `GetVisibility` when toggling with no
    // argument, which is the path every test here takes.
    const widget = {
        observe: jest.fn(),
        On: jest.fn(async () => undefined),
        Off: jest.fn(async () => undefined),
        GetVisibility: jest.fn(async () => 0),
        SetVisibility: jest.fn(async () => undefined),
        // Distinctive hand-written literals. They stand in for the
        // *representation's* origin and normal, and they are deliberately
        // nothing any default would produce, so a payload carrying them can
        // only have come from reading the representation back.
        GetOrigin: jest.fn(async () => [1.5, -2.5, 3.5]),
        GetNormal: jest.fn(async () => [0, 1, 0]),
        SetOrigin: jest.fn(async () => undefined),
        SetNormal: jest.fn(async () => undefined),
    };
    // The orientation widget is its own double, not the shared `widget`
    // above. Both are observed on `EndInteractionEvent`, and one double for
    // both cannot tell those two registrations apart: the plane's own test
    // asserts exactly one such registration, and would see two.
    const orientationRepresentation = {
        SetSize: jest.fn(async () => undefined),
    };
    const orientationWidget = {
        observe: jest.fn(),
        GetRepresentation: jest.fn(async () => orientationRepresentation),
    };
    return { actor, property, widget, orientationWidget, orientationRepresentation };
}

async function makeRenderer(
    sender: TrameTriggerSender | null,
    parallelProjection: number = PERSPECTIVE,
    nodeIds: number[] = [NODE_ID]
) {
    const objects = makeFakeWasmObjects();
    // The six camera reads besides the projection return distinctive
    // hand-written literals, none a vtkCamera default, so a record carrying
    // them can only have come from reading this camera.
    const camera = {
        GetParallelProjection: jest.fn(async () => parallelProjection),
        GetParallelScale: jest.fn(async () => 7),
        GetDistance: jest.fn(async () => 9),
        GetPosition: jest.fn(async () => [1, 2, 3]),
        GetFocalPoint: jest.fn(async () => [4, 5, 6]),
        GetViewUp: jest.fn(async () => [0, 0, 1]),
        GetClippingRange: jest.fn(async () => [0.5, 50]),
        GetViewAngle: jest.fn(async () => 25),
        ParallelProjectionOn: jest.fn(async () => undefined),
        ParallelProjectionOff: jest.fn(async () => undefined),
    };
    let windowSize = [300, 300];
    const scene = {
        canvasDiv: document.createElement('div'),
        render: jest.fn(),
        resizeAsync: jest.fn(async () => {
            windowSize = [1200, 700];
        }),
        renderWindow: {
            GetSize: jest.fn(async () => windowSize),
        },
        getViewPortHeightAsync: jest.fn(async () => windowSize[1]),
        clearObserversAndEventListeners: jest.fn(),
        // The tracker itself is `#private` to VtkScene, so what the renderer
        // can reach is this one passthrough, and this is what the orientation
        // registration is pinned against.
        noteWidgetGesture: jest.fn(),
        camera,
        getVtkObject: (wasmId: number) => {
            switch (wasmId) {
                case ACTOR_ID:
                    return objects.actor;
                case PROPERTY_ID:
                    return objects.property;
                case ORIENTATION_WIDGET_ID:
                    return objects.orientationWidget;
                default:
                    return objects.widget;
            }
        },
    };
    const renderer = await WasmRenderer.createAsync(
        scene as unknown as VtkScene,
        makeAnnotation(nodeIds),
        sender
    );
    return { renderer, camera, scene, ...objects };
}

/** A sender that records its calls and resolves. */
function makeSender() {
    return jest.fn(async () => undefined) as unknown as jest.Mock & TrameTriggerSender;
}

describe('WasmRenderer widget sends: trigger name and settled value', () => {
    // Every widget starts at its constructor default of `false`, so a call
    // with no argument settles on `true`. `true` is the hand-written literal
    // expected below; nothing here asks a widget what it settled on.
    test('setCrossSectionVisibilityAsync with no argument sends set_cross_section_visibility with the settled value', async () => {
        const sender = makeSender();
        const { renderer } = await makeRenderer(sender);

        await renderer.setCrossSectionVisibilityAsync();

        expect(sender).toHaveBeenCalledTimes(1);
        expect(sender).toHaveBeenCalledWith('set_cross_section_visibility', {
            visible: true,
        });
    });

    test('setEdgeVisibilityGlobalAsync with no argument sends set_edges_visible with the settled value', async () => {
        const sender = makeSender();
        const { renderer } = await makeRenderer(sender);

        await renderer.setEdgeVisibilityGlobalAsync();

        expect(sender).toHaveBeenCalledTimes(1);
        expect(sender).toHaveBeenCalledWith('set_edges_visible', {
            visible: true,
        });
    });

    test('setBoundingBoxVisibilityAsync with no argument sends set_bounding_box_visibility with the settled value', async () => {
        const sender = makeSender();
        const { renderer } = await makeRenderer(sender);

        await renderer.setBoundingBoxVisibilityAsync();

        expect(sender).toHaveBeenCalledTimes(1);
        expect(sender).toHaveBeenCalledWith('set_bounding_box_visibility', {
            visible: true,
        });
    });

    test('setOrthographicModeAsync with no argument sends set_projection with the settled value', async () => {
        const sender = makeSender();
        const { renderer } = await makeRenderer(sender);

        await renderer.setOrthographicModeAsync();

        expect(sender).toHaveBeenCalledTimes(1);
        expect(sender).toHaveBeenCalledWith('set_projection', {
            parallel: true,
        });
    });

    test('setTimeStepAsync sends set_time_step with the dataset id and step', async () => {
        const sender = makeSender();
        const { renderer } = await makeRenderer(sender);

        await expect(renderer.setTimeStepAsync(42, 2)).resolves.toBe(true);

        expect(sender).toHaveBeenCalledTimes(1);
        expect(sender).toHaveBeenCalledWith('set_time_step', {
            datasetId: 42,
            step: 2,
        });
    });
});

describe('WasmRenderer widget sends: no sender, and a failing sender', () => {
    test('the four widget sends are no-ops that do not throw with no sender injected', async () => {
        const { renderer } = await makeRenderer(null);

        await expect(renderer.setCrossSectionVisibilityAsync(true)).resolves.toBeUndefined();
        await expect(renderer.setEdgeVisibilityGlobalAsync(true)).resolves.toBeUndefined();
        await expect(renderer.setBoundingBoxVisibilityAsync(true)).resolves.toBeUndefined();
        await expect(renderer.setOrthographicModeAsync(true)).resolves.toBeUndefined();
    });

    test('a failed widget send is logged with the trigger name and carries no node id', async () => {
        // This log line is the only signal a failed widget send produces. It
        // is deliberately a different prefix from the per-part helper's, and
        // it names no node, because a widget trigger has none -- a sentinel
        // id here would be fiction in the one message that has to be true.
        const consoleError = jest.spyOn(console, 'error').mockImplementation(() => {});
        const sender = jest.fn(async () => {
            throw new Error('socket closed');
        }) as unknown as TrameTriggerSender;
        const { renderer } = await makeRenderer(sender);

        await expect(renderer.setOrthographicModeAsync(true)).resolves.toBeUndefined();

        expect(consoleError).toHaveBeenCalledTimes(1);
        const message = String(consoleError.mock.calls[0][0]);
        expect(message).toContain('[VISOR] widget trigger send failed:');
        expect(message).toContain("trigger='set_projection'");
        expect(message).not.toContain('nodeId');

        consoleError.mockRestore();
    });
});

describe('WasmRenderer widget apply methods write the widget and send nothing', () => {
    test('the four apply methods send nothing', async () => {
        const sender = makeSender();
        const { renderer } = await makeRenderer(sender);

        await renderer.applyCrossSectionVisibilityAsync(true);
        await renderer.applyEdgeVisibilityGlobalAsync(true);
        await renderer.applyBoundingBoxVisibilityAsync(true);
        await renderer.applyOrthographicModeAsync(true);

        expect(sender).not.toHaveBeenCalled();
    });

    test('the four apply methods leave each widget reading the applied value', async () => {
        // Every widget starts at `false`, so `true` is a change on each.
        const { renderer } = await makeRenderer(makeSender());

        await renderer.applyCrossSectionVisibilityAsync(true);
        await renderer.applyEdgeVisibilityGlobalAsync(true);
        await renderer.applyBoundingBoxVisibilityAsync(true);
        await renderer.applyOrthographicModeAsync(true);

        expect({
            crossSection: renderer.isCrossSectionVisible(),
            edges: renderer.areEdgesVisibleGlobally(),
            boundingBox: renderer.isBoundingBoxVisible(),
            orthographic: renderer.isOrthographicEnabled(),
        }).toEqual({ crossSection: true, edges: true, boundingBox: true, orthographic: true });
    });
});

describe('WasmRenderer edge fan-out reaches every actor on every call', () => {
    test('setEdgeVisibilityGlobalAsync issues one per-actor call per actor on every call, not only when the value changes', async () => {
        // The per-node cache that D1 deleted lived on the scene-graph node
        // and had no invalidation, so a second toggle to the same value was
        // a no-op and three of the six pairs below were absent. This is an
        // id set with its value, not a call count: a count would not say
        // which actors were reached.
        const { renderer } = await makeRenderer(makeSender(), PERSPECTIVE, FAN_OUT_ACTOR_IDS);
        const perActor = jest.spyOn(renderer, 'setEdgeVisibilityAsync');

        await renderer.setEdgeVisibilityGlobalAsync(true);
        await renderer.setEdgeVisibilityGlobalAsync(true);

        expect(perActor.mock.calls).toEqual([
            [11, true],
            [12, true],
            [13, true],
            [11, true],
            [12, true],
            [13, true],
        ]);

        perActor.mockRestore();
    });
});

describe('WasmRenderer.createAsync seeds the orthographic flag from the wasm camera', () => {
    test('isOrthographicEnabled is true when the wasm camera reports parallel, before any setter runs', async () => {
        const { renderer } = await makeRenderer(makeSender(), PARALLEL);

        expect(renderer.isOrthographicEnabled()).toBe(true);
    });

    test('isOrthographicEnabled is false when the wasm camera reports perspective', async () => {
        // The negative half. Without it, a seed hard-written to `true` would
        // pass the test above and be wrong on every perspective camera.
        const { renderer } = await makeRenderer(makeSender(), PERSPECTIVE);

        expect(renderer.isOrthographicEnabled()).toBe(false);
    });
});

describe('WasmRenderer reports the cross-section plane on the end-of-drag event', () => {
    // The event itself does not exist under jsdom, so what is pinned here is
    // the *registration*: which event the report is bound to, and what the
    // callback bound to it sends. Whether that event ever fires is MC-5's
    // subject and no gate reaches it.
    test('the plane report is registered on EndInteractionEvent and sends the representation plane once', async () => {
        const sender = makeSender();
        const { renderer, widget } = await makeRenderer(sender);

        const endCalls = widget.observe.mock.calls.filter(
            (call) => call[0] === 'EndInteractionEvent'
        );
        expect(endCalls).toHaveLength(1);

        await endCalls[0][1]();

        expect(sender).toHaveBeenCalledTimes(1);
        expect(sender).toHaveBeenCalledWith('sync_cross_section_plane', {
            origin: [1.5, -2.5, 3.5],
            normal: [0, 1, 0],
        });
        // `renderer` is held so the construction that registered the observer
        // is not mistaken for dead code by a future reader.
        expect(renderer.isCrossSectionVisible()).toBe(false);
    });

    test('no callback registered on InteractionEvent sends anything', async () => {
        // InteractionEvent fires many times across one drag. A report bound
        // to it would satisfy every other assertion in this module and flood
        // the trigger channel, which is a fault no other gate can see.
        const sender = makeSender();
        const { widget } = await makeRenderer(sender);

        const interactionCalls = widget.observe.mock.calls.filter(
            (call) => call[0] === 'InteractionEvent'
        );
        expect(interactionCalls.length).toBeGreaterThan(0);
        for (const call of interactionCalls) {
            await call[1]();
        }

        expect(sender).not.toHaveBeenCalled();
    });
});

describe('WasmRenderer marks an orientation-widget move as a gesture', () => {
    // As above, the event does not exist under jsdom, so what is pinned is
    // the *registration*: which event the mark is bound to, that there is
    // exactly one of it on the orientation widget, and that the callback
    // marks and sends nothing. Whether the wasm widget invokes that event at
    // all is MC-I6's subject and no gate reaches it.
    test('the orientation widget is observed once on EndInteractionEvent and the callback marks a widget gesture', async () => {
        const sender = makeSender();
        const { scene, orientationWidget } = await makeRenderer(sender);

        const endCalls = orientationWidget.observe.mock.calls.filter(
            (call) => call[0] === 'EndInteractionEvent'
        );
        expect(endCalls).toHaveLength(1);
        expect(scene.noteWidgetGesture).not.toHaveBeenCalled();

        await endCalls[0][1]();

        expect(scene.noteWidgetGesture).toHaveBeenCalledTimes(1);
        // The mark carries no payload and triggers no send: the report stays
        // the settle's, through the unchanged sync_camera path.
        expect(sender).not.toHaveBeenCalled();
    });
});

describe('WasmRenderer fits the orientation widget on resize', () => {
    // The scene double's resize moves the window from 300x300 to 1200x700, so
    // a fit that read the window before the resize would carry [45, 45].
    test('resizeAsync sizes the orientation widget from the resized window', async () => {
        const { renderer, scene, orientationRepresentation } = await makeRenderer(null);

        await renderer.resizeAsync();

        expect(scene.resizeAsync).toHaveBeenCalledTimes(1);
        expect(orientationRepresentation.SetSize).toHaveBeenCalledTimes(1);
        expect(orientationRepresentation.SetSize).toHaveBeenCalledWith([105, 105]);
    });
});

/** Let the sends that are not awaited run to completion. */
async function settle() {
    await new Promise((resolve) => setTimeout(resolve, 0));
}

describe('WasmRenderer reports its device pixel ratio on resize', () => {
    let originalDevicePixelRatio: number;

    beforeEach(() => {
        originalDevicePixelRatio = window.devicePixelRatio;
        Object.defineProperty(window, 'devicePixelRatio', { configurable: true, value: 2 });
    });

    afterEach(() => {
        Object.defineProperty(window, 'devicePixelRatio', {
            configurable: true,
            value: originalDevicePixelRatio,
        });
    });

    test("resizeAsync sends set_pixel_scale with the window's device pixel ratio", async () => {
        const sender = makeSender();
        const { renderer } = await makeRenderer(sender);

        await renderer.resizeAsync();
        await settle();

        expect(sender.mock.calls).toStrictEqual([['set_pixel_scale', { scale: 2 }]]);
    });
});

describe('WasmRenderer geometry highlight sends', () => {
    test('a highlight then a clear each send set_geometry_highlight with the pick', async () => {
        const sender = makeSender();
        const { renderer } = await makeRenderer(sender);

        await renderer.setGeometryHighlightAsync({
            found: true,
            mode: 'vertex',
            position: [1, 2, 3],
        });
        renderer.clearGeometryHighlight();
        await settle();

        expect(sender.mock.calls).toStrictEqual([
            [
                'set_geometry_highlight',
                { pick: { found: true, mode: 'vertex', position: [1, 2, 3] } },
            ],
            ['set_geometry_highlight', { pick: { found: false } }],
        ]);
    });
});

describe('WasmRenderer geometry pick', () => {
    // (0.25, 0.25) on 600x400 is pixel (150, 100). A y flip would give 300,
    // an x flip 450, and swapped axes (100, 150).
    test('pickGeometryAsync sends one pick_geometry_in_view with the window pixel, its size and the camera record', async () => {
        const sender = jest.fn(async () => ({ found: false })) as unknown as jest.Mock &
            TrameTriggerSender;
        const { renderer, scene } = await makeRenderer(sender);
        scene.renderWindow.GetSize.mockResolvedValue([600, 400]);

        const result = await renderer.pickGeometryAsync(0.25, 0.25, 'vertex');

        expect(result).toStrictEqual({ found: false });
        expect(sender.mock.calls).toStrictEqual([
            [
                'pick_geometry_in_view',
                {
                    x: 150,
                    y: 100,
                    width: 600,
                    height: 400,
                    mode: 'vertex',
                    camera: {
                        position: [1, 2, 3],
                        focalPoint: [4, 5, 6],
                        viewUp: [0, 0, 1],
                        clippingRange: [0.5, 50],
                        parallelProjection: false,
                        viewAngle: 25,
                        parallelScale: 7,
                    },
                },
            ],
        ]);
    });

    test('pickGeometryAsync with no trigger sender rejects', async () => {
        const { renderer } = await makeRenderer(null);

        await expect(renderer.pickGeometryAsync(0.25, 0.25, 'vertex')).rejects.toThrow(
            'no trigger sender'
        );
    });
});

describe('WasmRenderer part pick', () => {
    // (0.25, 0.25) on 600x400 is pixel (150, 100), as for the geometry pick.
    test('pickPartAsync sends one pick_part_in_view with the window pixel, its size and the camera record and returns the node', async () => {
        const sender = jest.fn(async () => 7) as unknown as jest.Mock & TrameTriggerSender;
        const { renderer, scene } = await makeRenderer(sender);
        scene.renderWindow.GetSize.mockResolvedValue([600, 400]);

        const nodeId = await renderer.pickPartAsync(0.25, 0.25);

        expect(nodeId).toBe(7);
        expect(sender.mock.calls).toStrictEqual([
            [
                'pick_part_in_view',
                {
                    x: 150,
                    y: 100,
                    width: 600,
                    height: 400,
                    camera: {
                        position: [1, 2, 3],
                        focalPoint: [4, 5, 6],
                        viewUp: [0, 0, 1],
                        clippingRange: [0.5, 50],
                        parallelProjection: false,
                        viewAngle: 25,
                        parallelScale: 7,
                    },
                },
            ],
        ]);
    });

    test('pickPartAsync with no trigger sender rejects', async () => {
        const { renderer } = await makeRenderer(null);

        await expect(renderer.pickPartAsync(0.25, 0.25)).rejects.toThrow('no trigger sender');
    });
});
