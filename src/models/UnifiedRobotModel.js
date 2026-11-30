/**
 * Unified robot model data interface
 * All formats (URDF, MJCF, USD) are converted to this unified format
 */
export class UnifiedRobotModel {
    constructor() {
        this.name = '';
        this.links = new Map(); // Map<name, Link>
        this.joints = new Map(); // Map<name, Joint>
        this.materials = new Map(); // Map<name, Material>
        this.constraints = new Map(); // Map<name, Constraint> - for parallel mechanism constraints
        this.sites = new Map(); // Named MJCF frames used by equality constraints
        this.rootLink = null; // Root link name
        this.threeObject = null; // Three.js object (if available)
    }

    addLink(link) {
        this.links.set(link.name, link);
    }

    addJoint(joint) {
        this.joints.set(joint.name, joint);
    }

    addConstraint(constraint) {
        this.constraints.set(constraint.name, constraint);
    }

    getLink(name) {
        return this.links.get(name);
    }

    getJoint(name) {
        return this.joints.get(name);
    }

    getConstraint(name) {
        return this.constraints.get(name);
    }
}

/**
 * Link interface
 */
export class Link {
    constructor(name) {
        this.name = name;
        this.visuals = []; // VisualGeometry[]
        this.collisions = []; // CollisionGeometry[]
        this.inertial = null; // InertialProperties
        this.threeObject = null; // Three.js object
        this.userData = {}; // User-defined data (for adapters to store additional information)
    }
}

/**
 * VisualGeometry interface
 */
export class VisualGeometry {
    constructor() {
        this.name = '';
        this.origin = { xyz: [0, 0, 0], rpy: [0, 0, 0] };
        this.geometry = null; // GeometryType
        this.material = null; // Material
        this.threeObject = null; // Three.js Mesh
    }
}

/**
 * CollisionGeometry interface
 */
export class CollisionGeometry {
    constructor() {
        this.name = '';
        this.origin = { xyz: [0, 0, 0], rpy: [0, 0, 0] };
        this.geometry = null; // GeometryType
        this.threeObject = null; // Three.js Mesh
    }
}

/**
 * GeometryType interface
 */
export class GeometryType {
    constructor(type) {
        this.type = type; // 'plane' | 'box' | 'sphere' | 'cylinder' | 'capsule' | 'mesh'
        this.size = null; // Size parameters (varies by type)
        this.filename = null; // Mesh file path (if mesh type)
        this.infinite = false; // Infinite primitives should not define camera framing bounds
    }

    clone() {
        const cloned = new GeometryType(this.type);
        cloned.size = this.size ? { ...this.size } : null;
        cloned.filename = this.filename;
        cloned.infinite = this.infinite;
        return cloned;
    }
}

/**
 * InertialProperties interface
 */
export class InertialProperties {
    constructor() {
        this.mass = 0;
        this.origin = { xyz: [0, 0, 0], rpy: [0, 0, 0] };
        this.ixx = 0;
        this.iyy = 0;
        this.izz = 0;
        this.ixy = 0;
        this.ixz = 0;
        this.iyz = 0;
    }
}

/**
 * Joint interface
 */
export class Joint {
    constructor(name, type) {
        this.name = name;
        this.type = type; // 'revolute' | 'prismatic' | 'fixed' | 'continuous'
        this.parent = null; // Parent link name
        this.child = null; // Child link name
        this.origin = { xyz: [0, 0, 0], rpy: [0, 0, 0] };
        this.axis = { xyz: [0, 0, 1] }; // Default z-axis
        this.limits = null; // JointLimits
        this.currentValue = 0; // Current joint value
        this.ref = 0; // MJCF qpos0; spatial displacement is currentValue - ref
        this.stiffness = 0; // Passive MJCF joint spring, if present
        this.threeObject = null; // Three.js object (if available)
    }
}

/** Scalar pose controls cannot represent floating or quaternion joints. */
export function isScalarJoint(joint) {
    return ['revolute', 'continuous', 'prismatic'].includes(joint?.type);
}

// 关节分组：先按部位（头/腰/手/臂/腿），再按左右细分，供关节面板分类展示。
// 匹配按词边界进行，避免 overhead 之类的词误命中 head。
const JOINT_REGION_PATTERNS = [
    ['head', /(?:^|[^a-z])(?:head|neck|skull|jaw)(?:[^a-z]|$)/i],
    // TienKung Pro 的腰关节叫 body_yaw_joint（无 waist/spine 字样），需显式纳入腰部。
    ['waist', /(?:^|[^a-z])(?:(?:waist|torso|spine|trunk|abdomen|pelvis)|body_(?:yaw|pitch|roll))(?:[^a-z]|$)/i],
    ['hand', /(?:^|[^a-z])(?:hand|finger|thumb|index|middle|ring|little|pinky|palm|gripper|claw|manipulator)(?:[^a-z]|$)/i],
    ['arm', /(?:^|[^a-z])(?:shoulder|clavicle|elbow|wrist|forearm|arm|sixforce)(?:[^a-z]|$)/i],
    ['leg', /(?:^|[^a-z])(?:hip|thigh|knee|shin|calf|ankle|foot|feet|toe|leg)(?:[^a-z]|$)/i]
];

const JOINT_LEFT_PATTERN = /(?:^|[^a-z])(?:l|left)(?:[^a-z]|$)/i;
const JOINT_RIGHT_PATTERN = /(?:^|[^a-z])(?:r|right)(?:[^a-z]|$)/i;

// 面板展示顺序：头 → 左右臂 → 左右手 → 腰 → 左右腿 → 其他
export const JOINT_PARTS = [
    'head',
    'leftArm', 'rightArm', 'arm',
    'leftHand', 'rightHand', 'hand',
    'waist',
    'leftLeg', 'rightLeg', 'leg',
    'other'
];

/**
 * 依据关节名推断部位（含左右），供关节面板分类展示。
 * @param {string} jointName
 * @returns {'head'|'waist'|'leftArm'|'rightArm'|'arm'|'leftHand'|'rightHand'|'hand'|'leftLeg'|'rightLeg'|'leg'|'other'}
 */
const PASSIVE_HAND_JOINT_PATTERN = /_(?:dip|distal)_joint$/i;
// S2 DH/PGC 夹爪四指虽然 URDF 声明了 mimic 耦合，但前端列表四指全部可见：
// 任意一指都能驱动同一个夹爪电机；R 指 axis 已翻转，数值同向（同值）即物理反向。
const GRIPPER_JOINT_PATTERN = /^(left|right)_([LR])_gripper_joint$/i;

export function isGripperJoint(name) {
    return GRIPPER_JOINT_PATTERN.test(String(name || ''));
}

/** 夹爪对侧指关节名；非夹爪关节返回 null。 */
export function mirrorGripperJoint(name) {
    const match = GRIPPER_JOINT_PATTERN.exec(String(name || ''));
    if (!match) return null;
    const side = match[1].toLowerCase();
    const finger = match[2].toUpperCase() === 'L' ? 'R' : 'L';
    return `${side}_${finger}_gripper_joint`;
}

/**
 * 是否为手部被动（无独立驱动）关节。
 * @param {{name: string, mimicJoint?: string}|string} joint 关节对象或关节名
 */
export function isPassiveHandJoint(joint) {
    if (!joint) return false;
    const name = typeof joint === 'string' ? joint : String(joint.name || '');
    if (isGripperJoint(name)) return false;
    if (typeof joint === 'string') return PASSIVE_HAND_JOINT_PATTERN.test(name);
    // URDF <mimic>：存在 mimicJoint 即表明该关节随动、不可独立驱动。
    if (joint.mimicJoint) return true;
    return PASSIVE_HAND_JOINT_PATTERN.test(name);
}

export function classifyJointPart(jointName) {
    const name = String(jointName || '');
    const region = JOINT_REGION_PATTERNS.find(([, pattern]) => pattern.test(name))?.[0];
    if (!region) return 'other';
    if (region === 'head' || region === 'waist') return region;

    // S2 夹爪命名 left_L / right_L：前缀 left/right 才是左右手，
    // 中间的 L/R 是指别。优先用前缀，避免 right_L 被误判为左手。
    const gripperMatch = GRIPPER_JOINT_PATTERN.exec(name);
    const side = gripperMatch ? gripperMatch[1].toLowerCase()
        : JOINT_LEFT_PATTERN.test(name) ? 'left'
        : JOINT_RIGHT_PATTERN.test(name) ? 'right' : null;

    if (region === 'arm') return side ? `${side}Arm` : 'arm';
    if (region === 'hand') return side ? `${side}Hand` : 'hand';
    return side ? `${side}Leg` : 'leg';
}

/**
 * JointLimits interface
 */
export class JointLimits {
    constructor() {
        this.lower = -Math.PI;
        this.upper = Math.PI;
        this.effort = null;
        this.velocity = null;
    }
}

/**
 * Material interface
 */
export class Material {
    constructor(name) {
        this.name = name;
        this.color = { r: 0.8, g: 0.8, b: 0.8 };
        this.texture = null;
    }
}

/**
 * Constraint interface - for describing closed-chain constraints of parallel mechanisms
 * Supports MuJoCo equality constraint types
 */
export class Constraint {
    constructor(name, type) {
        this.name = name;
        this.type = type; // 'connect' | 'weld' | 'joint' | 'tendon' | 'distance'

        // Constraint objects (may be body, geom, joint, etc. depending on type)
        this.body1 = null;
        this.body2 = null;
        this.anchor = null; // Connection point coordinates
        this.torquescale = null; // Torque scale
        this.site1 = null;
        this.site2 = null;
        this.relpose = null;
        this.active = true;

        // Joint constraint specific properties
        this.joint1 = null;
        this.joint2 = null;
        this.polycoef = null; // Polynomial coefficients [a0, a1, a2, a3, a4]

        // Visualization object
        this.threeObject = null; // Three.js object for displaying constraint

        // Original data (for debugging)
        this.userData = {};
    }
}
