import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { pickEndEffectorEntry } from '../../src/features/robot/RobotCatalogUI.js';

const ENTRIES = [
    {
        id: 'walker-tienkung-dex-brainco',
        model: 'walker-tienkung-dex',
        endEffectorTypes: ['brainco-6-raw']
    },
    {
        id: 'walker-tienkung-dex-inspire',
        model: 'walker-tienkung-dex',
        endEffectorTypes: ['inspire-13-code']
    },
    {
        id: 'walker-c1-hands',
        model: 'walker-c1',
        endEffectorTypes: ['walker-6-mcp']
    }
];

test('pickEndEffectorEntry prefers the same model as the connected device', () => {
    const entry = pickEndEffectorEntry(ENTRIES, 'brainco-6-raw', 'walker-tienkung-dex');
    assert.equal(entry?.id, 'walker-tienkung-dex-brainco');
});

test('pickEndEffectorEntry falls back to any variant that supports the type', () => {
    const entries = [
        { id: 'other', model: 'walker-s2-hand_v4', endEffectorTypes: ['walker-6-mcp'] },
        { id: 'target', model: 'walker-c1-hands', endEffectorTypes: ['walker-6-mcp'] }
    ];
    const entry = pickEndEffectorEntry(entries, 'walker-6-mcp', 'walker-tienkung-dex');
    assert.equal(entry?.id, 'other', '同机型无匹配时取清单里第一个支持的变体');
});

test('pickEndEffectorEntry returns null when no variant supports the type', () => {
    assert.equal(pickEndEffectorEntry(ENTRIES, 'pro-6-norm', 'walker-tienkung-dex'), null);
    assert.equal(pickEndEffectorEntry(ENTRIES, '', 'walker-tienkung-dex'), null);
    assert.equal(pickEndEffectorEntry(null, 'brainco-6-raw', 'walker-tienkung-dex'), null);
});

test('pickEndEffectorEntry crosses models when the preferred model has no match', () => {
    const entry = pickEndEffectorEntry(ENTRIES, 'inspire-13-code', 'walker-c1');
    assert.equal(entry?.id, 'walker-tienkung-dex-inspire');
});

test('pickEndEffectorEntry tolerates entries without endEffectorTypes', () => {
    const entries = [
        { id: 'legacy', model: 'walker-tienkung-dex' },
        { id: 'brainco', model: 'walker-tienkung-dex', endEffectorTypes: ['brainco-6-raw'] }
    ];
    assert.equal(pickEndEffectorEntry(entries, 'brainco-6-raw')?.id, 'brainco');
});

test('Walker S2 V4 hand variant remains selectable when walker-7-mcp is reported', () => {
    const index = JSON.parse(readFileSync(new URL('../../robot/index.json', import.meta.url), 'utf8'));
    const entry = pickEndEffectorEntry(index.robots, 'walker-7-mcp', 'walker-s2');
    assert.equal(entry?.id, 'walker-s2-hand_v4');
});

test('Walker S2 DH/PGC gripper maps to the gripper preview and is default', () => {
    const index = JSON.parse(readFileSync(new URL('../../robot/index.json', import.meta.url), 'utf8'));
    const entry = pickEndEffectorEntry(index.robots, 'pgc-gripper', 'walker-s2');
    assert.equal(entry?.id, 'walker-s2-gripper');
    assert.equal(entry?.default, true);
});
