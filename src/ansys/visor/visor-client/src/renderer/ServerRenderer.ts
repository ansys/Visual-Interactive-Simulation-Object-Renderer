import type {
    ColorVariableDescriptor,
    ExportAnimationResult,
    GeometryPickMode,
    IRenderer,
    NodeId,
    PartSelection,
    PartVisibility,
    PickGeometryResult,
    TrameTriggerSender,
    VisorCameraState,
} from './IRenderer';
import type { CanvasClick, IServerCanvas } from '../rca/ServerCanvas';
import { ViewportPixel } from '../input/ViewportPixel';
import { GeometryPickReader } from './GeometryPickReader';
import { PartPickReader } from './PartPickReader';
import { SceneTriggerSends } from './SceneTriggerSends';

/** The trame state key the server writes the camera record to. */
export const SERVER_CAMERA_STATE_KEY = 'server_camera_state';

/** The trame state key the server writes the cross-section plane record to. */
export const SERVER_CROSS_SECTION_STATE_KEY = 'server_cross_section_state';

/** The part of trame's state the renderer reads. */
export type ServerStateSource = Readonly<{
    watch(keys: string[], fn: (...values: unknown[]) => void): () => void;
}>;

/** Raised by getCameraStateAsync while any of the seven camera fields has never been delivered. */
export class CameraStateUnavailableError extends Error {
    constructor() {
        super(`The server has not delivered the camera yet`);
        this.name = `CameraStateUnavailableError`;
    }
}

/** Raised by the cross-section plane reads while the plane has never been delivered. */
export class CrossSectionStateUnavailableError extends Error {
    constructor() {
        super(`The server has not delivered the cross-section plane yet`);
        this.name = `CrossSectionStateUnavailableError`;
    }
}

/** The seven camera fields the server publishes. */
type CameraRecord = Readonly<{
    position: readonly number[];
    focalPoint: readonly number[];
    viewUp: readonly number[];
    clippingRange: readonly number[];
    parallelProjection: boolean;
    viewAngle: number;
    parallelScale: number;
}>;

/** The cross-section plane the server publishes. */
type CrossSectionRecord = Readonly<{
    origin: readonly number[];
    normal: readonly number[];
}>;

/** The seven camera fields the server publishes, cached as they arrive. */
class CameraRecordCache {
    /** Read a server_camera_state value: the record, or null for None/absent; throws TypeError if malformed. */
    static parse(value: unknown): CameraRecord | null {
        if (value == null) {
            return null;
        }
        if (typeof value !== 'object') {
            throw new TypeError(`camera record is not an object`);
        }
        const obj = value as Record<string, unknown>;
        return {
            position: CameraRecordCache.#vector(obj.position, 3, 'position'),
            focalPoint: CameraRecordCache.#vector(obj.focalPoint, 3, 'focalPoint'),
            viewUp: CameraRecordCache.#vector(obj.viewUp, 3, 'viewUp'),
            clippingRange: CameraRecordCache.#vector(obj.clippingRange, 2, 'clippingRange'),
            parallelProjection: CameraRecordCache.#boolean(
                obj.parallelProjection,
                'parallelProjection'
            ),
            viewAngle: CameraRecordCache.#number(obj.viewAngle, 'viewAngle'),
            parallelScale: CameraRecordCache.#number(obj.parallelScale, 'parallelScale'),
        };
    }

    static #vector(value: unknown, length: number, name: string): readonly number[] {
        if (
            !Array.isArray(value) ||
            value.length !== length ||
            !value.every((v) => typeof v === 'number')
        ) {
            throw new TypeError(`camera record ${name} is not ${length} numbers`);
        }
        return [...value];
    }

    static #boolean(value: unknown, name: string): boolean {
        if (typeof value !== 'boolean') {
            throw new TypeError(`camera record ${name} is not a boolean`);
        }
        return value;
    }

    static #number(value: unknown, name: string): number {
        if (typeof value !== 'number') {
            throw new TypeError(`camera record ${name} is not a number`);
        }
        return value;
    }

    /** Overwrite all seven fields. */
    setRecord(record: CameraRecord): void {
        this.#fields = { ...record };
    }

    /** Overwrite one field. */
    set<K extends keyof CameraRecord>(field: K, value: CameraRecord[K]): void {
        this.#fields = { ...this.#fields, [field]: value };
    }

    /** One field, or undefined if never written. */
    field<K extends keyof CameraRecord>(field: K): CameraRecord[K] | undefined {
        return this.#fields[field];
    }

    /** All seven fields, or null while any is unknown. */
    record(): CameraRecord | null {
        const f = this.#fields;
        if (
            f.position === undefined ||
            f.focalPoint === undefined ||
            f.viewUp === undefined ||
            f.clippingRange === undefined ||
            f.parallelProjection === undefined ||
            f.viewAngle === undefined ||
            f.parallelScale === undefined
        ) {
            return null;
        }
        return f as CameraRecord;
    }

    #fields: Partial<CameraRecord> = {};
}

/** IRenderer for server rendering: frames come from the canvas, writes go to the server, reads come from a cache. */
export class ServerRenderer implements IRenderer {
    /** Watch the camera and plane keys on state, show canvas, and send every mutation through triggerSender. */
    constructor(
        canvas: IServerCanvas,
        state: ServerStateSource,
        triggerSender: TrameTriggerSender
    ) {
        this.#canvas = canvas;
        this.#triggerSender = triggerSender;
        this.#sends = new SceneTriggerSends(triggerSender);
        this.domElement = canvas.element;
        // `watch` also calls back at once with the key's current value.
        this.#unwatch = state.watch([SERVER_CAMERA_STATE_KEY], this.#onCameraState);
        this.#unwatchCrossSection = state.watch(
            [SERVER_CROSS_SECTION_STATE_KEY],
            this.#onCrossSectionState
        );
        this.#removeClickListener = canvas.addClickListener(this.#onCanvasClick);
        this.#removeResizeListener = canvas.addResizeListener(this.#onCanvasResize);
    }

    readonly #canvas: IServerCanvas;
    readonly #triggerSender: TrameTriggerSender;
    readonly #sends: SceneTriggerSends;
    readonly #unwatch: () => void;
    readonly #unwatchCrossSection: () => void;
    readonly #removeClickListener: () => void;
    readonly #removeResizeListener: () => void;
    readonly #camera = new CameraRecordCache();
    readonly #cameraChangedListeners = new Map<() => void, (state: VisorCameraState) => void>();
    readonly #canvasClickListeners = new Map<() => void, (click: CanvasClick) => void>();
    readonly #frameListenerRemovers = new Set<() => void>();
    #crossSectionVisible = false;
    #boundingBoxVisible = false;
    #edgesVisible = false;
    #crossSectionOrigin: readonly number[] | null = null;
    #crossSectionNormal: readonly number[] | null = null;

    /**
     * Take the server's camera record into the cache. Nothing is sent from
     * here: the record is also the echo of this client's own camera writes,
     * and answering it would loop.
     */
    #onCameraState = (value: unknown): void => {
        let record: CameraRecord | null;
        try {
            record = CameraRecordCache.parse(value);
        } catch (err) {
            console.error('[VISOR] server_camera_state malformed', err);
            return;
        }
        if (record == null) {
            return;
        }
        this.#camera.setRecord(record);
        this.#fireCameraChanged();
    };

    /** Take the server's plane record into the cache; nothing is sent from here. */
    #onCrossSectionState = (value: unknown): void => {
        let record: CrossSectionRecord | null;
        try {
            record = ServerRenderer.#parseCrossSection(value);
        } catch (err) {
            console.error('[VISOR] server_cross_section_state malformed', err);
            return;
        }
        if (record == null) {
            return;
        }
        this.#crossSectionOrigin = record.origin;
        this.#crossSectionNormal = record.normal;
    };

    /** Read a server_cross_section_state value: the record, or null for None/absent; throws TypeError if malformed. */
    static #parseCrossSection(value: unknown): CrossSectionRecord | null {
        if (value == null) {
            return null;
        }
        if (typeof value !== 'object') {
            throw new TypeError(`cross-section record is not an object`);
        }
        const obj = value as Record<string, unknown>;
        return {
            origin: ServerRenderer.#planeVector(obj.origin, 'origin'),
            normal: ServerRenderer.#planeVector(obj.normal, 'normal'),
        };
    }

    static #planeVector(value: unknown, name: string): readonly number[] {
        if (
            !Array.isArray(value) ||
            value.length !== 3 ||
            !value.every((v) => typeof v === 'number')
        ) {
            throw new TypeError(`cross-section record ${name} is not 3 numbers`);
        }
        return [...value];
    }

    /** Tell every canvas-click listener of the click, once. */
    #onCanvasClick = (click: CanvasClick): void => {
        for (const listener of this.#canvasClickListeners.values()) {
            listener(click);
        }
    };

    /** Give every camera listener the snapshot at the canvas's new height. */
    #onCanvasResize = (): void => {
        this.#fireCameraChanged();
    };

    /** Write one camera field and tell the camera listeners. */
    #writeCamera<K extends keyof CameraRecord>(field: K, value: CameraRecord[K]): void {
        this.#camera.set(field, value);
        this.#fireCameraChanged();
    }

    /** Give every camera listener the full snapshot, once all seven fields are known. */
    #fireCameraChanged(): void {
        const record = this.#camera.record();
        if (record == null) {
            return;
        }
        const snapshot = ServerRenderer.#snapshot(record, this.#viewPortHeight());
        for (const callback of this.#cameraChangedListeners.values()) {
            callback(snapshot);
        }
    }

    /** The render window's height in device pixels: CSS height times pixel ratio, truncated as the server sizes it. */
    #viewPortHeight(): number {
        return Math.floor(this.domElement.clientHeight * (window.devicePixelRatio ?? 1));
    }

    /** The full snapshot: record plus distance, orthographic, orthographicScale, unitsPerPixel, viewPortHeight. */
    static #snapshot(record: CameraRecord, viewPortHeight: number): VisorCameraState {
        const [px, py, pz] = record.position;
        const [fx, fy, fz] = record.focalPoint;
        return {
            distance: Math.hypot(px - fx, py - fy, pz - fz),
            orthographic: record.parallelProjection,
            orthographicScale: record.parallelScale,
            // unitsPerPixel is only accurate in orthographic mode
            unitsPerPixel: record.parallelScale / (0.5 * viewPortHeight),
            viewPortHeight,
            position: record.position,
            focalPoint: record.focalPoint,
            viewUp: record.viewUp,
            clippingRange: record.clippingRange,
            parallelProjection: record.parallelProjection,
            viewAngle: record.viewAngle,
            parallelScale: record.parallelScale,
        };
    }

    // ---- Canvas / lifecycle -------------------------------------------------
    readonly domElement: HTMLDivElement;

    /** The server renders after every write it receives. */
    async renderAsync(): Promise<void> {}

    /** The canvas reports its own size to the server and tells this renderer, which refreshes the camera listeners. */
    async resizeAsync(): Promise<void> {}

    dispose(): void {
        this.#unwatch();
        this.#unwatchCrossSection();
        this.#removeClickListener();
        this.#removeResizeListener();
        this.#cameraChangedListeners.clear();
        this.#canvasClickListeners.clear();
        for (const remover of [...this.#frameListenerRemovers]) {
            remover();
        }
    }

    // ---- Camera ---------------------------------------------------------------
    async getCameraStateAsync(): Promise<VisorCameraState> {
        const record = this.#camera.record();
        if (record == null) {
            throw new CameraStateUnavailableError();
        }
        return ServerRenderer.#snapshot(record, this.#viewPortHeight());
    }

    // The camera setters only seed the cache from delivered state; the
    // server already holds the camera they carry, so they send nothing.

    async setCameraPositionAsync(position: readonly number[]): Promise<void> {
        this.#writeCamera('position', [...position]);
    }

    async setCameraFocalPointAsync(focalPoint: readonly number[]): Promise<void> {
        this.#writeCamera('focalPoint', [...focalPoint]);
    }

    async setCameraViewUpAsync(viewUp: readonly number[]): Promise<void> {
        this.#writeCamera('viewUp', [...viewUp]);
    }

    async setCameraClippingRangeAsync(clippingRange: readonly number[]): Promise<void> {
        this.#writeCamera('clippingRange', [...clippingRange]);
    }

    async setCameraParallelProjectionAsync(enabled: boolean): Promise<void> {
        this.#writeCamera('parallelProjection', enabled);
    }

    async setCameraViewAngleAsync(angle: number): Promise<void> {
        this.#writeCamera('viewAngle', angle);
    }

    async setCameraParallelScaleAsync(scale: number): Promise<void> {
        this.#writeCamera('parallelScale', scale);
    }

    // ---- Subscriptions ----------------------------------------------------
    addCameraChangedListener(callback: (state: VisorCameraState) => void): () => void {
        const remover = () => {
            this.#cameraChangedListeners.delete(remover);
        };
        this.#cameraChangedListeners.set(remover, callback);
        return remover;
    }

    /** Add a listener on the canvas's frames; returns its remover, which dispose also calls if it has not run. */
    addFrameRenderedListener(callback: (fps: number) => void): () => void {
        const removeFromCanvas = this.#canvas.addFrameListener(callback);
        const remover = () => {
            if (this.#frameListenerRemovers.delete(remover)) {
                removeFromCanvas();
            }
        };
        this.#frameListenerRemovers.add(remover);
        return remover;
    }

    /** Add a listener called once per click on the canvas; picks nothing; returns its remover. */
    addCanvasClickListener(callback: (click: CanvasClick) => void): () => void {
        const remover = () => {
            this.#canvasClickListeners.delete(remover);
        };
        this.#canvasClickListeners.set(remover, callback);
        return remover;
    }

    // ---- Per-part visual state -----------------------------------------------
    // The server applies each of these through the paired send below; there
    // is no client-side object to write.

    async setDiffuseColorRgbAsync(
        _nodeId: NodeId,
        _r: number,
        _g: number,
        _b: number,
        _selected: boolean
    ): Promise<void> {}

    async resetDiffuseColorAsync(
        _nodeId: NodeId,
        _defaultRgb: readonly number[],
        _selected: boolean
    ): Promise<void> {}

    async setVisibilityAsync(_nodeId: NodeId, _visible: boolean): Promise<void> {}

    async setSelectedAsync(
        _nodeId: NodeId,
        _selected: boolean,
        _currentDiffuseRgb: readonly number[]
    ): Promise<void> {}

    async setOpacityAsync(_nodeId: NodeId, _opacity: number): Promise<void> {}

    async setColorVariableAsync(
        _nodeId: NodeId,
        _descriptor: ColorVariableDescriptor
    ): Promise<void> {}

    async clearColorVariableAsync(_nodeId: NodeId): Promise<void> {}

    async setScalarRangeAsync(_nodeId: NodeId, _min: number, _max: number): Promise<void> {}

    // ---- Per-part mutations routed to the server -----------------------------
    async sendPartVisibilityAsync(nodeId: NodeId, visible: boolean): Promise<void> {
        await this.#sends.sendPartVisibilityAsync(nodeId, visible);
    }

    async sendPartOpacityAsync(nodeId: NodeId, opacity: number): Promise<void> {
        await this.#sends.sendPartOpacityAsync(nodeId, opacity);
    }

    async sendPartDiffuseColorAsync(
        nodeId: NodeId,
        diffuseRgb: readonly number[] | null
    ): Promise<void> {
        await this.#sends.sendPartDiffuseColorAsync(nodeId, diffuseRgb);
    }

    async sendPartSelectedAsync(nodeId: NodeId, selected: boolean): Promise<void> {
        await this.#sends.sendPartSelectedAsync(nodeId, selected);
    }

    async sendPartColorVariableAsync(
        nodeId: NodeId,
        descriptor: ColorVariableDescriptor
    ): Promise<void> {
        await this.#sends.sendPartColorVariableAsync(nodeId, descriptor);
    }

    async sendClearPartColorVariableAsync(nodeId: NodeId): Promise<void> {
        await this.#sends.sendClearPartColorVariableAsync(nodeId);
    }

    async sendPartsVisibilityAsync(parts: readonly PartVisibility[]): Promise<void> {
        await this.#sends.sendPartsVisibilityAsync(parts);
    }

    async sendPartsSelectedAsync(parts: readonly PartSelection[]): Promise<void> {
        await this.#sends.sendPartsSelectedAsync(parts);
    }

    // ---- View-level widgets ---------------------------------------------------
    // A setter called with no argument toggles the cached flag and sends the
    // value it settled on: the payload is always absolute.

    async setTimeStepAsync(datasetId: number, step: number): Promise<boolean> {
        return await this.#sends.sendSetTimeStepAsync(datasetId, step);
    }

    async exportAnimationAsync(
        datasetId: number,
        exportPath: string,
        filename: string
    ): Promise<ExportAnimationResult> {
        const raw = await this.#sends.sendExportAnimationAsync(datasetId, exportPath, filename);
        const result = (typeof raw === 'object' && raw !== null ? raw : {}) as ExportAnimationResult;
        if (result.error) {
            throw new Error(result.error);
        }
        return result;
    }

    async setCrossSectionVisibilityAsync(visible?: boolean): Promise<void> {
        const resolved = visible ?? !this.#crossSectionVisible;
        this.#crossSectionVisible = resolved;
        await this.#sends.sendCrossSectionVisibilityAsync(resolved);
    }

    async applyCrossSectionVisibilityAsync(visible: boolean): Promise<void> {
        this.#crossSectionVisible = visible;
    }

    isCrossSectionVisible(): boolean {
        return this.#crossSectionVisible;
    }

    async getCrossSectionOriginAsync(): Promise<readonly number[]> {
        if (this.#crossSectionOrigin == null) {
            throw new CrossSectionStateUnavailableError();
        }
        return this.#crossSectionOrigin;
    }

    async getCrossSectionNormalAsync(): Promise<readonly number[]> {
        if (this.#crossSectionNormal == null) {
            throw new CrossSectionStateUnavailableError();
        }
        return this.#crossSectionNormal;
    }

    /** Seeds the cache only; the server already holds the plane. */
    async setCrossSectionOriginAsync(origin: readonly number[]): Promise<void> {
        this.#crossSectionOrigin = [...origin];
    }

    /** Seeds the cache only; the server already holds the plane. */
    async setCrossSectionNormalAsync(normal: readonly number[]): Promise<void> {
        this.#crossSectionNormal = [...normal];
    }

    async setBoundingBoxVisibilityAsync(visible?: boolean): Promise<void> {
        const resolved = visible ?? !this.#boundingBoxVisible;
        this.#boundingBoxVisible = resolved;
        await this.#sends.sendBoundingBoxVisibilityAsync(resolved);
    }

    async applyBoundingBoxVisibilityAsync(visible: boolean): Promise<void> {
        this.#boundingBoxVisible = visible;
    }

    isBoundingBoxVisible(): boolean {
        return this.#boundingBoxVisible;
    }

    #simulationTimeInViewEnabled = false;

    async setSimulationTimeInViewAsync(visible?: boolean): Promise<void> {
        const resolved = visible ?? !this.#simulationTimeInViewEnabled;
        this.#simulationTimeInViewEnabled = resolved;
        await this.#sends.sendSimulationTimeInViewAsync(resolved);
    }

    isSimulationTimeInViewEnabled(): boolean {
        return this.#simulationTimeInViewEnabled;
    }

    async applySimulationTimeInViewAsync(visible: boolean): Promise<void> {
        this.#simulationTimeInViewEnabled = visible;
    }

    async setOrthographicModeAsync(enable?: boolean): Promise<void> {
        const resolved = enable ?? !this.isOrthographicEnabled();
        this.#writeCamera('parallelProjection', resolved);
        await this.#sends.sendProjectionAsync(resolved);
    }

    async applyOrthographicModeAsync(enable: boolean): Promise<void> {
        this.#writeCamera('parallelProjection', enable);
    }

    /** The cached camera's parallelProjection; false until delivered. */
    isOrthographicEnabled(): boolean {
        return this.#camera.field('parallelProjection') ?? false;
    }

    async setEdgeVisibilityGlobalAsync(visible?: boolean): Promise<void> {
        const resolved = visible ?? !this.#edgesVisible;
        this.#edgesVisible = resolved;
        await this.#sends.sendEdgesVisibleAsync(resolved);
    }

    async applyEdgeVisibilityGlobalAsync(visible: boolean): Promise<void> {
        this.#edgesVisible = visible;
    }

    areEdgesVisibleGlobally(): boolean {
        return this.#edgesVisible;
    }

    // ---- Picking ------------------------------------------------------------
    /** Ask the server for the part under a point of the last frame, in render-window pixels; rejects before the first frame. */
    async pickPartAsync(normX: number, normY: number): Promise<NodeId | null> {
        const frameSize = this.#canvas.frameSize;
        if (frameSize == null) {
            throw new Error('no frame drawn yet');
        }
        // The frame is the render window as last drawn, in device pixels.
        const x = ViewportPixel.of(normX, frameSize.width);
        const y = ViewportPixel.of(normY, frameSize.height);
        return PartPickReader.parse(
            await this.#triggerSender('pick_part_at', { x, y }),
            'pick_part_at'
        );
    }

    /** Ask the server for the feature under a point of the last frame, in render-window pixels; rejects before the first frame. */
    async pickGeometryAsync(
        normX: number,
        normY: number,
        mode: GeometryPickMode
    ): Promise<PickGeometryResult> {
        const frameSize = this.#canvas.frameSize;
        if (frameSize == null) {
            throw new Error('no frame drawn yet');
        }
        const x = ViewportPixel.of(normX, frameSize.width);
        const y = ViewportPixel.of(normY, frameSize.height);
        return GeometryPickReader.parse(
            await this.#triggerSender('pick_geometry_at', { x, y, mode })
        );
    }

    /** Ask the server to highlight the picked feature. */
    async setGeometryHighlightAsync(result: PickGeometryResult): Promise<void> {
        await this.#sends.sendGeometryHighlightAsync(result);
    }

    /** Ask the server to clear the highlight; the send is not awaited. */
    clearGeometryHighlight(): void {
        void this.#sends.sendGeometryHighlightAsync({ found: false });
    }
}
