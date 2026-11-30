import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import {
    isGripperJoint,
    isPassiveHandJoint,
    mirrorGripperJoint
} from '../../src/models/UnifiedRobotModel.js';

test('手部的 URDF mimic 关节一律视为被动关节', () => {
    const mimicJoints = [
        'left_thumb_3_joint', 'right_thumb_4_joint',
        'left_index_2_joint', 'right_middle_2_joint',
        'left_ring_2_joint', 'right_little_2_joint',
    ];
    for (const name of mimicJoints) {
        assert.equal(
            isPassiveHandJoint({ name, mimicJoint: 'left_index_1_joint', multiplier: 1.1169 }),
            true, `${name} 应为被动关节`);
    }
});

test('旧机型被动关节命名仍由正则兜底识别', () => {
    assert.equal(isPassiveHandJoint('left_index_dip_joint'), true);
    assert.equal(isPassiveHandJoint('right_thumb_distal_joint'), true);
    assert.equal(isPassiveHandJoint({ name: 'left_index_dip_joint' }), true);
});

test('S2 夹爪四指全部可见且按对侧镜像', () => {
    for (const name of [
        'left_L_gripper_joint', 'left_R_gripper_joint',
        'right_L_gripper_joint', 'right_R_gripper_joint'
    ]) {
        assert.equal(isGripperJoint(name), true);
        assert.equal(isPassiveHandJoint(name), false);
        assert.equal(isPassiveHandJoint({
            name, mimicJoint: mirrorGripperJoint(name), multiplier: 1
        }), false, '夹爪 mimic 关节也要在关节列表显示');
    }
    assert.equal(mirrorGripperJoint('left_L_gripper_joint'), 'left_R_gripper_joint');
    assert.equal(mirrorGripperJoint('left_R_gripper_joint'), 'left_L_gripper_joint');
    assert.equal(mirrorGripperJoint('right_L_gripper_joint'), 'right_R_gripper_joint');
    assert.equal(mirrorGripperJoint('right_R_gripper_joint'), 'right_L_gripper_joint');
    assert.equal(mirrorGripperJoint('L_shoulder_pitch_joint'), null);
});

test('S2 夹爪 R 指轴翻转、四指统一 0~0.025 行程', () => {
    const urdf = readFileSync(
        new URL('../../robot/walker-s2/model/urdf/s2_v1_simple_gripper.urdf', import.meta.url),
        'utf8');
    assert.match(urdf, /<joint name="left_R_gripper_joint"[\s\S]*?<axis xyz="0 -1 0" \/>[\s\S]*?<limit lower="0" upper="0\.025"[\s\S]*?<mimic joint="left_L_gripper_joint" multiplier="1" \/>/);
    assert.match(urdf, /<joint name="right_R_gripper_joint"[\s\S]*?<axis xyz="0 -1 0" \/>[\s\S]*?<limit lower="0" upper="0\.025"[\s\S]*?<mimic joint="right_L_gripper_joint" multiplier="1" \/>/);
    assert.match(urdf, /<joint name="left_L_gripper_joint"[\s\S]*?<axis xyz="0 1 0" \/>[\s\S]*?<limit lower="0" upper="0\.025"/);
});

test('主动自由度（无 mimic 元数据）不被误过滤', () => {
    const active = [
        'left_little_1_joint', 'left_ring_1_joint', 'left_middle_1_joint',
        'left_index_1_joint', 'left_thumb_2_joint', 'left_thumb_1_joint',
        'right_little_1_joint', 'right_thumb_1_joint',
    ];
    for (const name of active) {
        assert.equal(isPassiveHandJoint({ name }), false, `${name} 不应被过滤`);
        assert.equal(isPassiveHandJoint(name), false, `${name} 不应被过滤（字符串形式）`);
    }
    assert.equal(isPassiveHandJoint(null), false);
    assert.equal(isPassiveHandJoint(''), false);
});
