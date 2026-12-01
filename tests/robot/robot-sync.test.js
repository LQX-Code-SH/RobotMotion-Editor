import test from 'node:test';
import assert from 'node:assert/strict';
import {
    filterSyncPose,
    hasPoseChanged,
    legJointNames,
    missingSyncJointStates,
    interpolatePose,
    syncInterpolationDuration,
    syncJointNames,
    SYNC_EPSILON
} from '../../src/features/robot/robotSync.js';

const device = {
    joints: [
        { name: 'waist_yaw_joint', group: 'waist', controllable: true },
        { name: 'head_yaw_joint', group: 'head', controllable: true },
        { name: 'hip_pitch_l_joint', group: 'leg', controllable: true },
        { name: 'L_index_joint', group: 'hand', controllable: true },
        { name: 'locked_joint', group: 'arm', controllable: false }
    ]
};

test('filterSyncPose keeps controllable joints (including leg in full mode) but excludes hand/locked', () => {
    const pose = {
        waist_yaw_joint: 0.2,
        head_yaw_joint: -0.1,
        hip_pitch_l_joint: 0.5,
        L_index_joint: 0.3,
        locked_joint: 0.1,
        unknown_joint: 1
    };

    assert.deepEqual(filterSyncPose(pose, device), {
        waist_yaw_joint: 0.2,
        head_yaw_joint: -0.1,
        hip_pitch_l_joint: 0.5
    });
});

test('filterSyncPose excludes leg when backend marks it not controllable (upper/normal)', () => {
    const upperDevice = {
        joints: device.joints.map(j => j.group === 'leg' ? { ...j, controllable: false } : j)
    };
    assert.deepEqual(filterSyncPose({ hip_pitch_l_joint: 0.5, waist_yaw_joint: 0.2 }, upperDevice), {
        waist_yaw_joint: 0.2
    });
});

test('filterSyncPose falls back to the full pose without a device profile', () => {
    const pose = { waist_yaw_joint: 0.2, other_joint: 1, broken: Number.NaN };
    assert.deepEqual(filterSyncPose(pose, null), {
        waist_yaw_joint: 0.2,
        other_joint: 1
    });
});

test('filterSyncPose tolerates empty input', () => {
    assert.deepEqual(filterSyncPose(null, device), {});
    assert.deepEqual(filterSyncPose({}, { joints: [] }), {});
});

test('syncJointNames lists controllable joints including leg when allowed', () => {
    assert.deepEqual(syncJointNames(device),
        ['waist_yaw_joint', 'head_yaw_joint', 'hip_pitch_l_joint']);
    assert.equal(syncJointNames(null), null);
    assert.deepEqual(syncJointNames({ joints: [] }), []);
});

test('missingSyncJointStates detects absent and non-finite readings', () => {
    const states = {
        waist_yaw_joint: { position: 0.12 },
        head_yaw_joint: { position: Number.NaN }
    };
    assert.deepEqual(
        missingSyncJointStates(states, ['waist_yaw_joint', 'head_yaw_joint']),
        ['head_yaw_joint']
    );
    assert.deepEqual(
        missingSyncJointStates(states, ['waist_yaw_joint', 'shoulder_pitch_l_joint']),
        ['shoulder_pitch_l_joint']
    );
    assert.deepEqual(missingSyncJointStates(null, ['waist_yaw_joint']), ['waist_yaw_joint']);
});

test('hasPoseChanged ignores sub-epsilon jitter and detects real changes', () => {
    const base = { a: 0.1, b: -0.2 };
    assert.equal(hasPoseChanged(base, { a: 0.1 + SYNC_EPSILON / 2, b: -0.2 }), false);
    assert.equal(hasPoseChanged(base, { a: 0.1 + SYNC_EPSILON * 10, b: -0.2 }), true);
    assert.equal(hasPoseChanged(base, { a: 0.1 }), true, 'missing key counts as change');
    assert.equal(hasPoseChanged({}, {}), false);
});

test('hasPoseChanged treats non-numeric values as changed', () => {
    assert.equal(hasPoseChanged({ a: 0 }, { a: Number.NaN }), true);
    assert.equal(hasPoseChanged({ a: 0 }, { a: undefined }), true);
});

test('interpolatePose uses smoothstep and handles first-frame joints', () => {
    assert.deepEqual(interpolatePose({ a: 0 }, { a: 1 }, 0), { a: 0 });
    assert.deepEqual(interpolatePose({ a: 0 }, { a: 1 }, 1), { a: 1 });
    const mid = interpolatePose({ a: 0 }, { a: 1 }, 0.5).a;
    assert.ok(Math.abs(mid - 0.5) < 1e-9);
    const slowStart = interpolatePose({ a: 0 }, { a: 1 }, 0.25).a;
    assert.ok(slowStart < 0.25, 'smoothstep should ease into the move');
    assert.deepEqual(interpolatePose({ a: 0 }, { a: 1, b: 2 }, 0.5), { a: 0.5, b: 2 });
});

test('syncInterpolationDuration adapts to step size within 60-120ms', () => {
    assert.equal(syncInterpolationDuration({ a: 0 }, { a: 0.01 }), 66);
    assert.equal(syncInterpolationDuration({ a: 0 }, { a: 0.05 }), 90);
    assert.equal(syncInterpolationDuration({ a: 0 }, { a: 0.3 }), 120);
});

test('legJointNames lists only leg joints regardless of controllable flag', () => {
    assert.deepEqual(legJointNames(device), ['hip_pitch_l_joint']);
    assert.deepEqual(legJointNames({
        joints: [
            { name: 'hip_pitch_l_joint', group: 'leg', controllable: false },
            { name: 'hip_pitch_l_joint', group: 'leg' },
            { name: 'waist_yaw_joint', group: 'waist' },
            { name: 'L_index_joint', group: 'hand' }
        ]
    }), ['hip_pitch_l_joint']);
    assert.deepEqual(legJointNames(null), []);
});

test('leg joints need telemetry before alignment is allowed', () => {
    const legNames = legJointNames(device);
    assert.deepEqual(
        missingSyncJointStates({ hip_pitch_l_joint: { position: 0.12 } }, legNames),
        []
    );
    assert.deepEqual(
        missingSyncJointStates({ hip_pitch_l_joint: { position: null } }, legNames),
        legNames,
        '0 兜底之外，缺失/非法读数同样必须阻止对齐'
    );
});
