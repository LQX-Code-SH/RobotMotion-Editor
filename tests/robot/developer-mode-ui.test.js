import test from 'node:test';
import assert from 'node:assert/strict';
import { developerModeDisplayState } from '../../src/features/robot/RobotConnectionUI.js';

test('unknown mode with no enable falls back to normal so enter buttons stay visible', () => {
    assert.equal(developerModeDisplayState({
        supported: true, mode: 'unknown', enabled: false
    }), 'normal');
    assert.equal(developerModeDisplayState({
        supported: true, mode: null, enabled: false
    }), 'normal');
});

test('explicit full/upper modes take precedence', () => {
    assert.equal(developerModeDisplayState({ mode: 'full', enabled: true }), 'full');
    assert.equal(developerModeDisplayState({ mode: 'upper', enabled: true }), 'upper');
});

test('enabled with unknown mode is treated as full so exit button is visible', () => {
    assert.equal(developerModeDisplayState({ mode: 'unknown', enabled: true }), 'full');
});
