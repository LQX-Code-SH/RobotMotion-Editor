import test from 'node:test';
import assert from 'node:assert/strict';
import { isPassiveHandJoint } from '../../src/models/UnifiedRobotModel.js';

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
