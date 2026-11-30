#!/usr/bin/env python3
"""从 bridge/deploy/manifest.json 生成按机型分目录的桥接默认配置。

用法：
    python3 scripts/generate-bridge-defaults.py <manifest.json> <输出目录>

产物：
    <输出目录>/<firmware.id>/bridge.default   包内默认配置（非 conffile，可随升级更新）
    <输出目录>/index.tsv                       firmware.id -> BRIDGE_MODEL 映射（迁移用）

只使用 Python 标准库，构建 .deb 时无需 Node.js。
"""
import json
import re
import shlex
import sys
from pathlib import Path

REQUIRED = [
    'ROS_SETUP', 'BRIDGE_HAND', 'BRIDGE_SPD', 'BRIDGE_CUR',
    'BRIDGE_MAX_SPEED', 'BRIDGE_HAND_PROBE_TIMEOUT',
    'BRIDGE_RELEASE_AFTER', 'BRIDGE_EXTRA',
]
OPTIONAL = ['BRIDGE_RATE']  # 仅 S2 声明（300Hz）；其他机型留空按桥接默认 50Hz
SAFE_KEY = re.compile(r'^[A-Z][A-Z0-9_]*$')
SAFE_ID = re.compile(r'^[a-z0-9_]+$')


def shell_value(value):
    if isinstance(value, bool):
        return '1' if value else '0'
    return shlex.quote(str(value))


def main():
    if len(sys.argv) != 3:
        print(__doc__.strip(), file=sys.stderr)
        return 2

    manifest = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
    out = Path(sys.argv[2])
    out.mkdir(parents=True, exist_ok=True)

    index_lines = []
    for firmware in manifest.get('firmwares', []):
        firmware_id = firmware['id']
        model = firmware['model']
        if not SAFE_ID.fullmatch(firmware_id):
            raise SystemExit(f'非法 firmware id: {firmware_id}')
        defaults = firmware.get('defaults') or {}
        missing = [key for key in REQUIRED if key not in defaults]
        if missing:
            raise SystemExit(f'{firmware_id} 的 defaults 缺少: {", ".join(missing)}')

        target_dir = out / firmware_id
        target_dir.mkdir(parents=True, exist_ok=True)
        lines = [
            f'# {firmware.get("label", firmware_id)} 的桥接默认配置（包内文件，勿手工修改）',
            '# 现场覆盖请写 /etc/robot-editor/bridge.conf；机型由 /etc/robot-editor/model 选择。',
            f'BRIDGE_MODEL={shell_value(model)}',
        ]
        for key in REQUIRED:
            value = defaults[key]
            if not SAFE_KEY.fullmatch(key):
                raise SystemExit(f'非法配置键: {key}')
            lines.append(f'{key}={shell_value(value)}')
        for key in OPTIONAL:
            if key in defaults:
                lines.append(f'{key}={shell_value(defaults[key])}')

        ports = firmware.get('ports') or {}
        for key, port_key in (
            ('WS_PORT', 'control'), ('STATUS_PORT', 'status'),
            ('CAMERA_PORT', 'camera'), ('BEACON_PORT', 'beacon'),
        ):
            if port_key in ports:
                lines.append(f'{key}={shell_value(ports[port_key])}')

        (target_dir / 'bridge.default').write_text('\n'.join(lines) + '\n', encoding='utf-8')
        index_lines.append(f'{firmware_id}\t{model}')

    (out / 'index.tsv').write_text('\n'.join(index_lines) + '\n', encoding='utf-8')
    return 0


if __name__ == '__main__':
    sys.exit(main())
