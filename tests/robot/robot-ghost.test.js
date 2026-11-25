import test from 'node:test';
import assert from 'node:assert/strict';
import * as THREE from 'three';
import { applyJointGhost, computeJointGhostBase, RobotGhost } from '../../src/features/robot/RobotGhost.js';
import { URDFAdapter } from '../../src/features/model-formats/adapters/URDFAdapter.js';

/**
 * 构造最小 URDF 模型桩：主动关节 + mimic 远端关节（模拟 BrainCo/Inspire 手指）。
 * urdf-loader 的 URDFMimicJoint 字段：mimicJoint / multiplier / offset。
 */
function makeJoint(name, { mimic = null, multiplier = 1, offset = 0 } = {}) {
    const node = new THREE.Object3D();
    node.name = name;
    const joint = {
        name,
        type: 'revolute',
        threeObject: node,
        axis: { xyz: [0, 0, 1] },
        ref: 0,
        currentValue: 0
    };
    if (mimic) {
        joint.mimicJoint = mimic;
        joint.multiplier = multiplier;
        joint.offset = offset;
    }
    return joint;
}

function makeModel({ multiplier = 1.131 } = {}) {
    const root = new THREE.Object3D();
    root.name = 'base_link';
    const proximal = makeJoint('left_index_proximal_joint');
    const distal = makeJoint('left_index_distal_joint', {
        mimic: 'left_index_proximal_joint',
        multiplier
    });
    root.add(proximal.threeObject);
    proximal.threeObject.add(distal.threeObject);
    return {
        threeObject: root,
        joints: new Map([
            [proximal.name, proximal],
            [distal.name, distal]
        ])
    };
}

function makeGhost(model) {
    const sceneManager = { scene: new THREE.Scene(), redraw() {} };
    const ghost = new RobotGhost({ sceneManager });
    ghost.setModel(model);
    return ghost;
}

test('URDFAdapter keeps <mimic> metadata on converted joints', () => {
    const converted = URDFAdapter.convertJoint({
        name: 'left_index_distal_joint',
        jointType: 'revolute',
        parent: { name: 'left_index_proximal_link' },
        child: { name: 'left_index_tip_link' },
        axis: { xyz: [0, 0, 1] },
        limit: { lower: 0, upper: 1.69297 },
        mimicJoint: 'left_index_proximal_joint',
        multiplier: 1.131,
        offset: 0
    });

    // 幽灵层依赖这些字段；URDFAdapter 若丢弃，mimic 分支永远不会命中
    assert.equal(converted.mimicJoint, 'left_index_proximal_joint');
    assert.equal(converted.multiplier, 1.131);
    assert.equal(converted.offset, 0);
});

test('RobotGhost drives mimic joints from their source joint', () => {
    const model = makeModel({ multiplier: 1.131 });
    const ghost = makeGhost(model);

    assert.equal(ghost.joints.has('left_index_proximal_joint'), true);
    assert.equal(ghost.joints.has('left_index_distal_joint'), false, 'mimic 不应作为独立通道');
    assert.equal(ghost.mimics.length, 1);

    ghost.setPose({ left_index_proximal_joint: { position: 0.5 } });

    const proximalNode = ghost.nodeByName.get('left_index_proximal_joint');
    const distalNode = ghost.nodeByName.get('left_index_distal_joint');
    assert.ok(proximalNode && distalNode);

    assert.ok(Math.abs(proximalNode.quaternion.angleTo(new THREE.Quaternion()) - 0.5) < 1e-6,
        '主动关节按 0.5 rad 旋转');
    assert.ok(Math.abs(distalNode.quaternion.angleTo(new THREE.Quaternion()) - 0.5 * 1.131) < 1e-6,
        '远端指节应按 mimic multiplier 跟随弯曲');
});

test('RobotGhost mimic honours offset and does nothing without source reading', () => {
    const model = makeModel({ multiplier: 1 });
    // 手工给 distal 一个 offset，模拟 URDF 里的非零偏置
    model.joints.get('left_index_distal_joint').offset = 0.2;
    const ghost = makeGhost(model);

    ghost.setPose({});
    assert.equal(ghost.hasPose, false, '没有任何主动关节读数时不应显示幽灵层');

    ghost.setPose({ left_index_proximal_joint: { position: 0.3 } });
    const distalNode = ghost.nodeByName.get('left_index_distal_joint');
    assert.ok(Math.abs(distalNode.quaternion.angleTo(new THREE.Quaternion()) - 0.5) < 1e-6,
        '位移 = 0.3 * 1 + 0.2');
});
const near = (a, b, eps = 1e-9) => Math.abs(a - b) <= eps;

function roundTrip({ type, axis, displacement, quaternion = new THREE.Quaternion(), position = new THREE.Vector3() }) {
    const base = computeJointGhostBase({ type, quaternion, position, axis, displacement });
    const outQuaternion = new THREE.Quaternion();
    const outPosition = new THREE.Vector3();
    applyJointGhost({
        type,
        baseQuaternion: base.baseQuaternion,
        basePosition: base.basePosition,
        axis,
        displacement,
        outQuaternion,
        outPosition
    });
    return { outQuaternion, outPosition };
}

test('revolute round-trip recovers the original joint pose', () => {
    const axis = new THREE.Vector3(0, 0, 1);
    const quaternion = new THREE.Quaternion().setFromAxisAngle(axis, 0.7);
    const { outQuaternion } = roundTrip({ type: 'revolute', axis, displacement: 0.7, quaternion });

    assert.ok(near(outQuaternion.x, quaternion.x));
    assert.ok(near(outQuaternion.y, quaternion.y));
    assert.ok(near(outQuaternion.z, quaternion.z));
    assert.ok(near(Math.abs(outQuaternion.w), Math.abs(quaternion.w)));
});

test('revolute composes with a non-identity mounting rotation', () => {
    const axis = new THREE.Vector3(0, 1, 0);
    const mount = new THREE.Quaternion().setFromEuler(new THREE.Euler(0.3, -0.4, 0.2));
    const quaternion = mount.clone().multiply(new THREE.Quaternion().setFromAxisAngle(axis, -0.9));
    const { outQuaternion } = roundTrip({ type: 'revolute', axis, displacement: -0.9, quaternion });

    assert.ok(outQuaternion.angleTo(quaternion) < 1e-6);
});

test('continuous joints follow the revolute path', () => {
    const axis = new THREE.Vector3(1, 0, 0);
    const quaternion = new THREE.Quaternion().setFromAxisAngle(axis, Math.PI * 1.5);
    const { outQuaternion } = roundTrip({ type: 'continuous', axis, displacement: Math.PI * 1.5, quaternion });
    assert.ok(outQuaternion.angleTo(quaternion) < 1e-6);
});

test('prismatic joints translate along the axis', () => {
    const axis = new THREE.Vector3(0, 0, 1);
    const position = new THREE.Vector3(0.1, 0.2, 0.45);
    const { outPosition } = roundTrip({ type: 'prismatic', axis, displacement: 0.35, position });
    assert.ok(outPosition.distanceTo(position) < 1e-12);
});

test('ghost pose is independent of the current model angle', () => {
    const axis = new THREE.Vector3(0, 0, 1);
    // 模型当前处于 0.4rad，真机报到 -0.2rad：基准应能消除模型角度
    const modelQuaternion = new THREE.Quaternion().setFromAxisAngle(axis, 0.4);
    const base = computeJointGhostBase({
        type: 'revolute',
        quaternion: modelQuaternion,
        position: new THREE.Vector3(),
        axis,
        displacement: 0.4
    });
    const out = new THREE.Quaternion();
    applyJointGhost({
        type: 'revolute',
        baseQuaternion: base.baseQuaternion,
        basePosition: base.basePosition,
        axis,
        displacement: -0.2,
        outQuaternion: out,
        outPosition: new THREE.Vector3()
    });
    assert.ok(out.angleTo(new THREE.Quaternion().setFromAxisAngle(axis, -0.2)) < 1e-6);
});
