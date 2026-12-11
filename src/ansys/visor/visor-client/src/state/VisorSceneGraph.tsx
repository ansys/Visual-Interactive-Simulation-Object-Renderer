import VisorColor from '../utils/VisorColor.tsx';
import {
    getVariableManager,
    normalizeVariableComponent,
    VisorVariableCollection,
    VisorVariableManager,
} from './VisorVariableManager.tsx';
import VisorVtkDataArray from './appstate/vtkInfo/VisorVtkDataArray.tsx';
import VisorSceneState from './appstate/VisorSceneState.tsx';
import type { ColorVariableReference } from './appstate/VisorPartState.tsx';
import type {
    ColorVariableDescriptor,
    IRenderer,
    PartSelection,
    PartVisibility,
} from '../renderer/IRenderer';

export type VisorSceneNodeSimple = Readonly<{
    id: number;
    dataArrays: VisorVtkDataArray[];
    name: string;
    isActorNode: boolean;
    isGroupNode: boolean;
    nodeType: string;
    bounds: number[];
    diffuseColor: number[];
    children: VisorSceneNodeSimple[];
}>;

export type VisorSceneNodeExtended = Readonly<{
    id: number;
    rootNode: VisorSceneNodeExtended;
    name: string;
    isActorNode: boolean;
    isGroupNode: boolean;
    nodeType: string;
    bounds: number[];
    children: VisorSceneNodeExtended[];
    diffuseRgb: Readonly<number[]>;
    visible: boolean;
    selected: boolean;
    opacity: number;
    descendantsOrSelfArray: VisorSceneNodeExtended[];
    descendantsOrSelfDictionary: Record<string, VisorSceneNodeExtended>;
    descendantsOrSelfDictionaryByPartName: Record<string, VisorSceneNodeExtended>;
    descendantActorNodesOrSelfArray: VisorSceneNodeExtended[];
    descendantActorNodesOrSelfDictionary: Record<string, VisorSceneNodeExtended>;
    descendantActorNodesOrSelfDictionaryByPartName: Record<string, VisorSceneNodeExtended>;
    resetDiffuseColorAsync: () => Promise<void>;
    setDiffuseColorHexAsync: (hex: string) => Promise<void>;
    setDiffuseColorRgbAsync: (r: number, g: number, b: number) => Promise<void>;
    setVisibilityAsync: (visible: boolean) => Promise<void>;
    setSelectedAsync: (selected: boolean) => Promise<void>;
    setOpacityAsync: (opacity: number) => Promise<void>;
    /** Write to node and renderer; send nothing.
     * False when the node already held the value. */
    applyVisibilityAsync: (visible: boolean) => Promise<boolean>;
    /** Write to node and renderer; send nothing.
     * False when the node already held the value. */
    applyOpacityAsync: (opacity: number) => Promise<boolean>;
    /** Write to node and renderer; send nothing.
     * False when the node already held the value. */
    applySelectedAsync: (selected: boolean) => Promise<boolean>;
    /**
     * Set every part at or below this node visible when it is in `visible`
     * and hidden otherwise; the parts whose value changed are sent in one
     * batch, and nothing is sent when none changed.
     */
    setVisiblePartsAsync: (visible: ReadonlySet<VisorSceneNodeExtended>) => Promise<void>;
    /** As setVisiblePartsAsync, for selection. */
    setSelectedPartsAsync: (selected: ReadonlySet<VisorSceneNodeExtended>) => Promise<void>;
    /** Write to node and renderer; send nothing.
     * False when the node already held the value. */
    applyDiffuseColorRgbAsync: (r: number, g: number, b: number) => Promise<boolean>;
    /** Color by the reference, or clear on null; send nothing.
     * True when the renderer was given a new reference or had one cleared. */
    applyColorVariableAsync: (reference: ColorVariableReference | null) => Promise<boolean>;
    /**
     * Removes the part's colour variable.  A part is always coloured by its
     * diffuse colour, and a colour variable overrides it while set; clearing
     * the variable only removes the override, so the part shows the diffuse
     * colour its property already holds.  Does nothing on a part with no
     * colour variable.
     */
    clearColorVariableAsync: () => Promise<void>;
    /** Colours the part by a variable slot at its held range; on the slot already applied, re-applies only a changed range and sends nothing. */
    setColorVariableAsync: (id: string, component?: number | null) => Promise<void>;
    /** Applies a scalar range to the part and records it as the part's applied range; sends nothing. */
    setScalarRangeAsync: (min: number, max: number) => Promise<void>;
    variableCollection: VisorVariableCollection;
    variableId: string | null;
    variableComponent: number;
    variableMin: number;
    variableMax: number;
    defaultDiffuseColorRgb: Readonly<number[]>;
    defaultDiffuseColorHex: string;
    customDiffuseColorRgb: Readonly<number[]>;
    customDiffuseColorHex: string;
}>;

/**
 * @desc If json is provided, this parses the json into an extended Visor scene node object.
 * @desc If an existing simple Visor scene node object is provided, this transforms
 * the simple scene node object into an extended scene node object.
 */
export const CreateVisorSceneGraph = (() => {
    return (
        string_or_object: string | VisorSceneNodeSimple,
        deliveredScene: VisorSceneState,
        variableManager?: VisorVariableManager,
        renderer?: IRenderer
    ) => {
        let simpleState: VisorSceneNodeSimple;
        if (typeof string_or_object === 'string') {
            simpleState = JSON.parse(string_or_object);
        } else {
            simpleState = string_or_object;
        }
        const localVariableManager = variableManager == null;
        variableManager ??= getVariableManager();
        const rootNode = extendSimpleNode(
            simpleState,
            variableManager,
            deliveredScene,
            null,
            null,
            renderer
        );
        localVariableManager && variableManager.finishAddingDataArrayMetadata();
        return rootNode;
    };

    /** A delivered field of a part's record; throws naming the part and field when the delivery omits it. */
    function requireDelivered<T>(value: T | undefined, partId: number, field: string): T {
        if (value === undefined) {
            throw new Error(`Part ${partId} was delivered without '${field}'`);
        }
        return value;
    }

    function extendSimpleNode(
        simpleNode: VisorSceneNodeSimple,
        variableManager: VisorVariableManager,
        deliveredScene: VisorSceneState,
        rootNodeSimple?: VisorSceneNodeSimple | null,
        rootNodeExtended?: VisorSceneNodeExtended | null,
        renderer?: IRenderer
    ): VisorSceneNodeExtended {
        rootNodeSimple ??= simpleNode;
        if (variableManager == null) {
            throw new Error(`variableManager cannot be null`);
        } else if (rootNodeSimple.nodeType !== 'root') {
            throw new Error(`rootNodeSimple.nodeType must be 'root'`);
        }
        const nodeId = simpleNode.id;
        // A group node's values are fan-out caches for its own guards; an
        // actor node's are overwritten below from its delivered record.
        let _visible: boolean = true;
        let _selected: boolean = false;
        let _opacity: number = 1;
        let _variableId: string | null = null;
        let _variableComponent: number = -1;
        let _variableMin: number = -1;
        let _variableMax: number = -1;
        const defaultDiffuseColor = new VisorColor();
        const customDiffuseColor = new VisorColor();
        if (simpleNode.isActorNode) {
            defaultDiffuseColor.setRgb(
                simpleNode.diffuseColor[0],
                simpleNode.diffuseColor[1],
                simpleNode.diffuseColor[2],
                true
            );
            // An actor node is built from its delivered record, so a delivery
            // that matches it changes nothing and sends nothing.
            const record = deliveredScene.findPartState(nodeId, simpleNode.name);
            if (record == null) {
                throw new Error(`Part ${nodeId} '${simpleNode.name}' has no delivered record`);
            }
            _visible = requireDelivered(record.visible, nodeId, 'visible');
            _selected = requireDelivered(record.selected, nodeId, 'selected');
            _opacity = requireDelivered(record.opacity, nodeId, 'opacity');
            const [r, g, b] = requireDelivered(record.diffuseRgb, nodeId, 'diffuseRgb');
            customDiffuseColor.setRgb(r, g, b, true);
            _variableId = requireDelivered(record.variableId, nodeId, 'colorVariable');
            if (_variableId !== null) {
                _variableComponent = requireDelivered(
                    record.variableComponent,
                    nodeId,
                    'colorVariable.variableComponent'
                );
            }
        }
        const warnVariableNotHeld = (id: string) => {
            console.warn(
                `Part ${nodeId} references variable '${id}', which is not held; the part is not coloured by it`
            );
        };

        // A live view: the node is frozen, and the records it reads are
        // replaced on every delivery.
        const variableCollection = variableManager.getPartVariableCollection(nodeId);

        /** The descriptor of the variable slot applied to the part, or null when none is. */
        const appliedDescriptor = (): ColorVariableDescriptor | null => {
            if (_variableId === null) {
                return null;
            }
            const variable = variableCollection.getVariable(_variableId);
            if (variable == null) {
                return null;
            }
            return {
                variableId: _variableId,
                variableType: variable.type,
                variableName: variable.name,
                component: _variableComponent,
                min: _variableMin,
                max: _variableMax,
            };
        };

        const node: VisorSceneNodeExtended = {
            id: simpleNode.id,
            get rootNode() {
                return rootNodeExtended!; // this is set later
            },
            name: simpleNode.name,
            isActorNode: simpleNode.isActorNode,
            isGroupNode: simpleNode.isGroupNode,
            nodeType: simpleNode.nodeType,
            bounds: simpleNode.bounds,
            children: [], // this collection is populated later
            descendantsOrSelfArray: [], // this collection is populated later
            descendantsOrSelfDictionary: {}, // this collection is populated later
            descendantsOrSelfDictionaryByPartName: {}, // this collection is populated later
            descendantActorNodesOrSelfArray: [], // this collection is populated later
            descendantActorNodesOrSelfDictionary: {}, // this collection is populated later
            descendantActorNodesOrSelfDictionaryByPartName: {}, // this collection is populated later
            get diffuseRgb() {
                return customDiffuseColor.rgbNormalized;
            },
            get visible() {
                return _visible;
            },
            get selected() {
                return _selected;
            },
            get opacity() {
                return _opacity;
            },
            variableCollection,
            async resetDiffuseColorAsync() {
                customDiffuseColor.setHex(defaultDiffuseColor.hex);
                await renderer!.resetDiffuseColorAsync(
                    nodeId,
                    customDiffuseColor.rgbNormalized,
                    _selected
                );
                // A reset is "no custom colour", sent as an explicit null --
                // not as the default colour's value, and not by omitting the
                // key. Absence is absence.
                await renderer!.sendPartDiffuseColorAsync(nodeId, null);
            },
            async setDiffuseColorHexAsync(hex) {
                customDiffuseColor.setHex(hex);
                const rgbNormalized = customDiffuseColor.rgbNormalized;
                await renderer!.setDiffuseColorRgbAsync(
                    nodeId,
                    rgbNormalized[0],
                    rgbNormalized[1],
                    rgbNormalized[2],
                    _selected
                );
                await renderer!.sendPartDiffuseColorAsync(nodeId, rgbNormalized);
            },
            async setDiffuseColorRgbAsync(r, g, b) {
                if (await node.applyDiffuseColorRgbAsync(r, g, b)) {
                    await renderer!.sendPartDiffuseColorAsync(nodeId, [r, g, b]);
                }
            },
            async applyDiffuseColorRgbAsync(r, g, b) {
                const current = customDiffuseColor.rgbNormalized;
                if (current[0] === r && current[1] === g && current[2] === b) {
                    return false;
                }
                customDiffuseColor.setRgb(r, g, b);
                const rgbNormalized = customDiffuseColor.rgbNormalized;
                await renderer!.setDiffuseColorRgbAsync(
                    nodeId,
                    rgbNormalized[0],
                    rgbNormalized[1],
                    rgbNormalized[2],
                    _selected
                );
                return true;
            },
            async clearColorVariableAsync() {
                if (await node.applyColorVariableAsync(null)) {
                    await renderer!.sendClearPartColorVariableAsync(nodeId);
                }
            },
            async setColorVariableAsync(id, component) {
                if (component == null) {
                    return;
                }
                const reference = { variableId: id, variableComponent: component };
                if (await node.applyColorVariableAsync(reference)) {
                    await renderer!.sendPartColorVariableAsync(nodeId, appliedDescriptor()!);
                }
            },
            async applyColorVariableAsync(reference) {
                if (reference === null) {
                    if (_variableId === null) {
                        return false;
                    }
                    _variableId = null;
                    _variableComponent = -1;
                    _variableMin = -1;
                    _variableMax = -1;
                    await renderer!.clearColorVariableAsync(nodeId);
                    return true;
                }
                const id = reference.variableId;
                const variable = variableCollection.getVariable(id);
                const component =
                    variable == null
                        ? reference.variableComponent
                        : normalizeVariableComponent(
                              variable.numComponents,
                              reference.variableComponent
                          );
                if (_variableId === id && _variableComponent === component) {
                    // Already coloured by this slot: only a held range that
                    // differs from the one last applied reaches the actor.
                    const held = variable?.getRangeInfo(component);
                    if (held == null) {
                        if (variableCollection.getVariable(id) == null) {
                            warnVariableNotHeld(id);
                        }
                        return false;
                    }
                    const [heldMin, heldMax] = held.customRange;
                    if (heldMin !== _variableMin || heldMax !== _variableMax) {
                        await node.setScalarRangeAsync(heldMin, heldMax);
                    }
                    return false;
                }
                if (variable == null) {
                    // The reference is held so the node reports what was
                    // delivered; the part keeps whatever the scene shows.
                    _variableId = id;
                    _variableComponent = reference.variableComponent;
                    warnVariableNotHeld(id);
                    return false;
                }
                const rangeInfo = variable.getRangeInfo(component);
                if (rangeInfo == null) {
                    return false;
                }
                _variableId = id;
                _variableComponent = component;
                _variableMin = rangeInfo.customRange[0];
                _variableMax = rangeInfo.customRange[1];
                await renderer!.setColorVariableAsync(nodeId, appliedDescriptor()!);
                return true;
            },
            async setScalarRangeAsync(min, max) {
                _variableMin = min;
                _variableMax = max;
                await renderer!.setScalarRangeAsync(nodeId, min, max);
            },
            async setVisibilityAsync(visible) {
                if (node.isGroupNode) {
                    if (_visible === visible) {
                        return;
                    }
                    _visible = visible;
                    const promises = [];
                    for (const n of node.descendantActorNodesOrSelfArray) {
                        promises.push(n.setVisibilityAsync(visible));
                    }
                    await Promise.all(promises);
                    return;
                }
                if (await node.applyVisibilityAsync(visible)) {
                    await renderer!.sendPartVisibilityAsync(nodeId, visible);
                }
            },
            async applyVisibilityAsync(visible) {
                if (_visible === visible) {
                    return false;
                }
                _visible = visible;
                if (node.isGroupNode) {
                    const promises = [];
                    for (const n of node.descendantActorNodesOrSelfArray) {
                        promises.push(n.applyVisibilityAsync(visible));
                    }
                    await Promise.all(promises);
                    return true;
                }
                await renderer!.setVisibilityAsync(nodeId, visible);
                return true;
            },
            async setSelectedAsync(selected) {
                if (node.isGroupNode) {
                    if (_selected === selected) {
                        return;
                    }
                    _selected = selected;
                    const promises = [];
                    for (const n of node.descendantActorNodesOrSelfArray) {
                        promises.push(n.setSelectedAsync(selected));
                    }
                    await Promise.all(promises);
                    return;
                }
                if (await node.applySelectedAsync(selected)) {
                    // The trigger carries no colour: the server reads the part's
                    // stored colour from its own record.
                    await renderer!.sendPartSelectedAsync(nodeId, selected);
                }
            },
            async applySelectedAsync(selected) {
                if (_selected === selected) {
                    return false;
                }
                _selected = selected;
                if (node.isGroupNode) {
                    const promises = [];
                    for (const n of node.descendantActorNodesOrSelfArray) {
                        promises.push(n.applySelectedAsync(selected));
                    }
                    await Promise.all(promises);
                    return true;
                }
                await renderer!.setSelectedAsync(
                    nodeId,
                    _selected,
                    customDiffuseColor.rgbNormalized
                );
                return true;
            },
            async setVisiblePartsAsync(visible) {
                const changed: PartVisibility[] = [];
                for (const n of node.descendantActorNodesOrSelfArray) {
                    const target = visible.has(n);
                    if (await n.applyVisibilityAsync(target)) {
                        changed.push({ nodeId: n.id, visible: target });
                    }
                }
                if (changed.length > 0) {
                    await renderer!.sendPartsVisibilityAsync(changed);
                }
            },
            async setSelectedPartsAsync(selected) {
                const changed: PartSelection[] = [];
                for (const n of node.descendantActorNodesOrSelfArray) {
                    const target = selected.has(n);
                    if (await n.applySelectedAsync(target)) {
                        changed.push({ nodeId: n.id, selected: target });
                    }
                }
                if (changed.length > 0) {
                    await renderer!.sendPartsSelectedAsync(changed);
                }
            },
            async setOpacityAsync(opacity: number) {
                if (node.isGroupNode) {
                    if (_opacity === opacity) {
                        return;
                    } else if (opacity < 0 || opacity > 1) {
                        throw new Error(`opacity must be a number between 0 and 1 (${opacity})`);
                    }
                    _opacity = opacity;
                    const promises = [];
                    for (const n of node.descendantActorNodesOrSelfArray) {
                        promises.push(n.setOpacityAsync(opacity));
                    }
                    await Promise.all(promises);
                    return;
                }
                if (await node.applyOpacityAsync(opacity)) {
                    await renderer!.sendPartOpacityAsync(nodeId, opacity);
                }
            },
            async applyOpacityAsync(opacity: number) {
                if (_opacity === opacity) {
                    return false;
                } else if (opacity < 0 || opacity > 1) {
                    throw new Error(`opacity must be a number between 0 and 1 (${opacity})`);
                }
                _opacity = opacity;
                if (node.isGroupNode) {
                    const promises = [];
                    for (const n of node.descendantActorNodesOrSelfArray) {
                        promises.push(n.applyOpacityAsync(opacity));
                    }
                    await Promise.all(promises);
                    return true;
                }
                await renderer!.setOpacityAsync(nodeId, opacity);
                return true;
            },
            get variableId() {
                return _variableId;
            },
            get variableComponent(): number {
                return _variableComponent;
            },
            get variableMin(): number {
                return _variableMin;
            },
            get variableMax(): number {
                return _variableMax;
            },
            get customDiffuseColorRgb() {
                return customDiffuseColor.rgb;
            },
            get customDiffuseColorHex() {
                return customDiffuseColor.hex;
            },
            get defaultDiffuseColorRgb() {
                return defaultDiffuseColor.rgb;
            },
            get defaultDiffuseColorHex() {
                return defaultDiffuseColor.hex;
            },
        };
        rootNodeExtended ??= node;
        if (rootNodeSimple.nodeType !== 'root') {
            throw new Error(`rootNodeSimple.nodeType must be 'root'`);
        }
        node.descendantsOrSelfArray.push(node);
        node.descendantsOrSelfDictionary[node.id] = node;
        node.descendantsOrSelfDictionaryByPartName[node.name] = node;
        if (node.isActorNode) {
            node.descendantActorNodesOrSelfArray.push(node);
            node.descendantActorNodesOrSelfDictionary[node.id] = node;
            node.descendantActorNodesOrSelfDictionaryByPartName[node.name] = node;
        }
        simpleNode.children.forEach((simpleChild) => {
            const extendedChild = extendSimpleNode(
                simpleChild,
                variableManager,
                deliveredScene,
                rootNodeSimple,
                rootNodeExtended,
                renderer
            );
            node.children.push(extendedChild);
            node.descendantsOrSelfArray.push(...extendedChild.descendantsOrSelfArray);
            Object.assign(
                node.descendantsOrSelfDictionary,
                extendedChild.descendantsOrSelfDictionary
            );
            Object.assign(
                node.descendantsOrSelfDictionaryByPartName,
                extendedChild.descendantsOrSelfDictionaryByPartName
            );
            node.descendantActorNodesOrSelfArray.push(
                ...extendedChild.descendantActorNodesOrSelfArray
            );
            Object.assign(
                node.descendantActorNodesOrSelfDictionary,
                extendedChild.descendantActorNodesOrSelfDictionary
            );
            Object.assign(
                node.descendantActorNodesOrSelfDictionaryByPartName,
                extendedChild.descendantActorNodesOrSelfDictionaryByPartName
            );
        });
        Object.freeze(node.children);
        Object.freeze(node.descendantsOrSelfArray);
        Object.freeze(node.descendantsOrSelfDictionary);
        Object.freeze(node.descendantsOrSelfDictionaryByPartName);
        Object.freeze(node.descendantActorNodesOrSelfArray);
        Object.freeze(node.descendantActorNodesOrSelfDictionary);
        Object.freeze(node.descendantActorNodesOrSelfDictionaryByPartName);
        return Object.freeze(node);
    }
})();
