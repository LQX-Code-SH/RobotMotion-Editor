/**
 * 视口 → 真机同步控制的纯逻辑（不碰 DOM / WebSocket，便于单测）。
 */

/**
 * 同步下发节流间隔：50Hz，与桥接控制 tick 对齐。
 * 拖动末端时 80ms 抽样会把中间 IK 位姿丢掉，导致真机单关节轨迹与模型明显不同。
 */
export const SYNC_SEND_INTERVAL_MS = 20;

/**
 * 同步控制关节插值时长边界（ms）。固定 180ms 太软、60ms 以下又跳，
 * 因此按本帧最大位移自适应：小步短插值保跟随，大步稍长抑抖。
 */
export const SYNC_INTERP_MIN_MS = 60;
export const SYNC_INTERP_MAX_MS = 120;
const SYNC_INTERP_MS_PER_RAD = 600;

/** 按两帧目标的最大关节位移计算插值时长（60~120ms）。 */
export function syncInterpolationDuration(from, to) {
    let maxDelta = 0;
    for (const [key, target] of Object.entries(to || {})) {
        const before = from?.[key];
        if (!Number.isFinite(before) || !Number.isFinite(target)) continue;
        maxDelta = Math.max(maxDelta, Math.abs(target - before));
    }
    const duration = SYNC_INTERP_MIN_MS + maxDelta * SYNC_INTERP_MS_PER_RAD;
    return Math.min(SYNC_INTERP_MAX_MS, Math.max(SYNC_INTERP_MIN_MS, duration));
}

/** 手部独立通道的流式下发间隔：20Hz（手驱动串口带宽有限，无需 50Hz）。 */
export const HAND_STREAM_INTERVAL_MS = 50;

/** 关节变化阈值（rad / m），小于该值不重复下发。 */
export const SYNC_EPSILON = 1e-4;

/** 手部归一化目标的变化阈值（0..1），小于该值不重复下发。 */
export const HAND_SYNC_EPSILON = 0.004;

/**
 * 设备档案里允许同步下发的关节名。
 *
 * 返回 null 表示设备档案尚未提供关节定义（调用方需自行按模型推导）。
 *
 * @param {{joints?: Array<{name: string, group?: string, controllable?: boolean}>}} device
 * @returns {string[] | null}
 */
export function syncJointNames(device) {
    const deviceJoints = Array.isArray(device?.joints) ? device.joints : null;
    if (!deviceJoints) return null;

    const names = [];
    const seen = new Set();
    for (const joint of deviceJoints) {
        if (!joint?.name || seen.has(joint.name)) continue;
        if (joint.controllable === false) continue;
        // hand 走独立通道；leg 是否可控由后端按开发者模式动态声明
        // （full 开放、upper/normal 锁定），这里不再硬编码排除。
        if (joint.group === 'hand') continue;
        seen.add(joint.name);
        names.push(joint.name);
    }
    return names;
}

/** 设备档案里的腿部关节名（下肢控制开启前做姿态对齐把关用）。 */
export function legJointNames(device) {
    const joints = Array.isArray(device?.joints) ? device.joints : [];
    const names = [];
    const seen = new Set();
    for (const joint of joints) {
        if (joint?.group !== 'leg' || !joint.name || seen.has(joint.name)) continue;
        seen.add(joint.name);
        names.push(joint.name);
    }
    return names;
}

/**
 * URDF/模型关节名 → RME SDK 关节名。
 * Dex 仿真模型使用 *_joint 命名，而设备档案使用 left/right_* SDK 名。
 */
export const MODEL_TO_SDK_JOINTS = {
    shoulder_pitch_l_joint: 'left_shoulder_pitch',
    shoulder_roll_l_joint: 'left_shoulder_roll',
    shoulder_yaw_l_joint: 'left_shoulder_yaw',
    elbow_pitch_l_joint: 'left_elbow_pitch',
    elbow_yaw_l_joint: 'left_wrist_yaw',
    wrist_pitch_l_joint: 'left_wrist_pitch',
    wrist_roll_l_joint: 'left_wrist_roll',
    shoulder_pitch_r_joint: 'right_shoulder_pitch',
    shoulder_roll_r_joint: 'right_shoulder_roll',
    shoulder_yaw_r_joint: 'right_shoulder_yaw',
    elbow_pitch_r_joint: 'right_elbow_pitch',
    elbow_yaw_r_joint: 'right_wrist_yaw',
    wrist_pitch_r_joint: 'right_wrist_pitch',
    wrist_roll_r_joint: 'right_wrist_roll',
    head_pitch_joint: 'head_pitch',
    head_yaw_joint: 'head_yaw',
    waist_pitch_joint: 'waist_pitch',
    waist_roll_joint: 'waist_roll',
    waist_yaw_joint: 'waist_yaw',
    left_thumb_metacarpal_joint: 'left_thumb_metacarpal',
    left_thumb_proximal_joint: 'left_thumb_proximal',
    left_index_proximal_joint: 'left_index_proximal',
    left_middle_proximal_joint: 'left_middle_proximal',
    left_ring_proximal_joint: 'left_ring_proximal',
    left_pinky_proximal_joint: 'left_pinky_proximal',
    right_thumb_metacarpal_joint: 'right_thumb_metacarpal',
    right_thumb_proximal_joint: 'right_thumb_proximal',
    right_index_proximal_joint: 'right_index_proximal',
    right_middle_proximal_joint: 'right_middle_proximal',
    right_ring_proximal_joint: 'right_ring_proximal',
    right_pinky_proximal_joint: 'right_pinky_proximal'
};

const SDK_TO_MODEL_JOINTS = Object.fromEntries(
    Object.entries(MODEL_TO_SDK_JOINTS).map(([model, sdk]) => [sdk, model])
);

export function sdkJointToModelName(name) {
    return SDK_TO_MODEL_JOINTS[name] || name;
}

/**
 * 从整机位姿中筛出可下发的关节。
 *
 * - 只保留设备档案里存在且 `controllable !== false` 的关节
 * - 手部走独立通道；腿部仅在 full 模式由后端声明为 controllable时才下发
 * - 无设备档案（尚未拿到 welcome）时退回全量有限值
 *
 * @param {Record<string, number>} pose
 * @param {{joints?: Array<{name: string, group?: string, controllable?: boolean}>}} device
 * @returns {Record<string, number>}
 */
export function filterSyncPose(pose, device) {
    const targets = {};
    if (!pose || typeof pose !== 'object') return targets;

    const allowed = syncJointNames(device);
    if (!allowed) {
        for (const [name, value] of Object.entries(pose)) {
            if (Number.isFinite(value)) targets[name] = value;
        }
        return targets;
    }

    const allowedSet = new Set(allowed);
    for (const [name, value] of Object.entries(pose)) {
        const sdkName = MODEL_TO_SDK_JOINTS[name] || name;
        if (!allowedSet.has(sdkName)) continue;
        if (!Number.isFinite(value)) continue;
        targets[sdkName] = value;
    }
    return targets;
}

/**
 * 列出没有有效真机读数的同步关节。
 *
 * 同步控制开启前必须为空：否则 getPose() 的 0 兜底会在首帧全量下发时
 * 把未同步关节当成 0 目标送到真机，表现为启动后首次关节运动上肢颤动。
 *
 * @param {Record<string, {position?: number}>} states
 * @param {string[]} names
 * @returns {string[]}
 */
export function missingSyncJointStates(states, names) {
    const missing = [];
    for (const name of names || []) {
        const position = states?.[name]?.position;
        if (!Number.isFinite(position)) missing.push(name);
    }
    return missing;
}

/**
 * 两次目标位姿之间的 smoothstep 插值（首尾速度为 0）。
 * from 缺失或非法的关节直接取 to，避免首次同步阶跃。
 */
export function interpolatePose(from, to, alpha) {
    const t = Math.min(1, Math.max(0, Number.isFinite(alpha) ? alpha : 0));
    const eased = t * t * (3 - 2 * t);
    const out = {};
    for (const [key, target] of Object.entries(to || {})) {
        const start = from?.[key];
        out[key] = Number.isFinite(start)
            ? start + (target - start) * eased
            : target;
    }
    return out;
}

/** 判断两次目标位姿是否存在超过 eps 的变化。 */
export function hasPoseChanged(previous, next, epsilon = SYNC_EPSILON) {
    const keys = new Set([...Object.keys(previous || {}), ...Object.keys(next || {})]);
    for (const key of keys) {
        const before = previous?.[key];
        const after = next?.[key];
        if (!Number.isFinite(before) || !Number.isFinite(after)) return true;
        if (Math.abs(before - after) > epsilon) return true;
    }
    return false;
}
