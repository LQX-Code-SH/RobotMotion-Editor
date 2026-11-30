import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, mkdtempSync } from 'fs';
import { execFileSync } from 'child_process';
import { tmpdir } from 'os';
import { join, dirname } from 'path';
import { fileURLToPath } from 'url';

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..', '..');
const manifest = JSON.parse(readFileSync(join(ROOT, 'bridge', 'deploy', 'manifest.json'), 'utf-8'));

const MODELS = [
    'walker-tienkung-dex',
    'walker-tienkung-pro',
    'walker-c1',
    'walker-s2',
];

function loadProfile(model) {
    return JSON.parse(readFileSync(join(ROOT, 'robot', model, 'profile.json'), 'utf-8'));
}

test('manifest 由生成器产出且覆盖四款机型', () => {
    assert.equal(manifest.generatedBy, 'scripts/generate-deploy-manifest.mjs');
    assert.deepEqual(manifest.firmwares.map(f => f.id).sort(), [
        'tienkung_dex', 'tienkung_pro', 'walker_c1', 'walker_s2',
    ]);
    assert.deepEqual(
        manifest.firmwares.map(f => f.model).sort(),
        MODELS.slice().sort(),
    );
});

test('固件 ID、支持状态与末端配置来自 profile', () => {
    for (const model of MODELS) {
        const profile = loadProfile(model);
        const deploy = profile.bridge.deploy;
        const firmware = manifest.firmwares.find(f => f.model === model);

        assert.ok(firmware, `${model} 缺少 manifest 条目`);
        assert.equal(firmware.id, deploy.id);
        assert.equal(firmware.label, `${deploy.label}（${deploy.id}）`);
        assert.equal(firmware.supported, deploy.supported !== false);
        assert.deepEqual(firmware.config, { BRIDGE_HAND: deploy.hand });
        if (deploy.supported === false) {
            assert.equal(firmware.reason, deploy.reason);
        }
    }
});

test('固件端口来自 profile 且默认端口来自 Dex', () => {
    const dex = loadProfile('walker-tienkung-dex').bridge;
    assert.deepEqual(manifest.defaults.ports, {
        control: dex.wsPort,
        status: dex.statusPort,
        camera: dex.cameraPort,
        beacon: dex.beaconPort,
    });

    for (const model of MODELS) {
        const bridge = loadProfile(model).bridge;
        const firmware = manifest.firmwares.find(f => f.model === model);
        assert.deepEqual(firmware.ports, {
            control: bridge.wsPort,
            status: bridge.statusPort,
            camera: bridge.cameraPort,
            beacon: bridge.beaconPort,
        });
    }
});

test('固件默认配置完整且来自 profile', () => {
    const required = [
        'ROS_SETUP', 'BRIDGE_HAND', 'BRIDGE_SPD', 'BRIDGE_CUR',
        'BRIDGE_MAX_SPEED', 'BRIDGE_HAND_PROBE_TIMEOUT',
        'BRIDGE_RELEASE_AFTER', 'BRIDGE_EXTRA',
    ];
    for (const model of MODELS) {
        const deploy = loadProfile(model).bridge.deploy;
        const firmware = manifest.firmwares.find(f => f.model === model);
        assert.deepEqual(firmware.defaults, {
            ...deploy.defaults,
            BRIDGE_HAND: deploy.hand,
        });
        for (const key of required) {
            assert.ok(firmware.defaults[key] !== undefined, `${model} 缺少 ${key}`);
        }
    }
});

test('生成脚本按机型产出 bridge.default 与 index.tsv', () => {
    const out = mkdtempSync(join(tmpdir(), 'robot-editor-defaults-'));
    execFileSync('python3', [
        join(ROOT, 'scripts', 'generate-bridge-defaults.py'),
        join(ROOT, 'bridge', 'deploy', 'manifest.json'),
        out,
    ]);

    const index = readFileSync(join(out, 'index.tsv'), 'utf-8').trim().split('\n');
    assert.equal(index.length, manifest.firmwares.length);
    for (const firmware of manifest.firmwares) {
        assert.ok(index.includes(`${firmware.id}\t${firmware.model}`));
        const body = readFileSync(join(out, firmware.id, 'bridge.default'), 'utf-8');
        assert.ok(body.includes(`BRIDGE_MODEL=${firmware.model}`));
        assert.ok(body.includes(`BRIDGE_HAND=${firmware.defaults.BRIDGE_HAND}`));
        assert.ok(body.includes(`WS_PORT=${firmware.ports.control}`));
    }
});
