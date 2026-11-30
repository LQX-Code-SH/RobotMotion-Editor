/**
 * 视口 → 真机同步控制的纯逻辑（不碰 DOM / WebSocket，便于单测）。
 */

/**
 * 同步下发节流间隔：50Hz，与桥接控制 tick 对齐。
 * 拖动末端时 80ms 抽样会把中间 IK 位姿丢掉，导致真机单关节轨迹与模型明显不同。
 */
export const SYNC_SEND_INTERVAL_MS = 20;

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
        if (joint.group === 'leg' || joint.group === 'hand') continue;
        seen.add(joint.name);
        names.push(joint.name);
    }
    return names;
}

/**
 * 从整机位姿中筛出可下发的关节。
 *
 * - 只保留设备档案里存在且 `controllable !== false` 的关节
 * - 腿部由运控独占、手部走独立通道，与「真机回零」保持一致的排除规则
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
        if (!allowedSet.has(name)) continue;
        if (!Number.isFinite(value)) continue;
        targets[name] = value;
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
