import test from 'node:test';
import assert from 'node:assert/strict';
import { AnimationStore } from '../../src/features/animation/core/AnimationStore.js';

function makeStore() {
    const store = new AnimationStore();
    store.project.robot.jointNames = ['joint_a'];
    store.project.robot.joints = {
        joint_a: { lower: -1, upper: 1, velocity: 1 }
    };
    const track = store.createTrack('joint_a', 0);
    track.valueRange = { lower: -1, upper: 1, velocity: 1 };
    store.activeClip.tracks.push(track);
    store.upsertKeyframe('joint_a', 100, 0.5);
    return store;
}

test('serializeClip exports one self-contained action file', () => {
    const store = makeStore();
    const data = JSON.parse(store.serializeClip());
    assert.equal(data.format, 'robotanim-clip');
    assert.ok(Array.isArray(data.clips) === false);
    assert.equal(data.clip.name, store.activeClip.name);
    assert.equal(data.clip.tracks[0].keyframes[0].value, 0.5);
    assert.deepEqual(data.robot.jointNames, ['joint_a']);
});

test('importClip merges a single action without replacing the project', () => {
    const source = makeStore();
    source.renameAnimation('Wave');
    const file = source.serializeClip();

    const target = makeStore();
    target.renameAnimation('Idle');
    const imported = target.importClip(file);

    assert.equal(target.project.clips.length, 2);
    assert.equal(target.project.clips[0].name, 'Idle');
    assert.equal(imported.name, 'Wave');
    assert.equal(target.activeClip.id, imported.id);
    assert.equal(target.activeClip.tracks[0].keyframes[0].value, 0.5);
});

test('importClip renames IDs when the same file is imported twice', () => {
    const source = makeStore();
    const file = source.serializeClip();
    const target = makeStore();

    const first = target.importClip(file);
    const second = target.importClip(file);

    assert.equal(target.project.clips.length, 3);
    assert.notEqual(first.id, second.id);
    assert.equal(new Set(target.project.clips.map((clip) => clip.id)).size, 3);
});

test('legacy whole-project JSON still loads', () => {
    const store = makeStore();
    const legacy = store.serialize();
    const target = new AnimationStore();
    target.load(legacy);
    assert.equal(target.project.clips.length, 1);
    assert.equal(target.activeClip.tracks[0].keyframes[0].value, 0.5);
});
