#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""机器人本体零点快照：按机型保存到本机文件，升级不丢、不上传云端。

面板「重置零点」把当前真机姿态通过 WS set_home 写到本模块；welcome 时
随档案下发，前端优先于机型内置值使用。文件放在 /etc/robot-editor/，
deb 包把它声明为 conffile，升级不会被覆盖；仅清除机器人本体文件才会丢失。
"""

from __future__ import annotations

import json
import os
import tempfile

DEFAULT_PATH = '/etc/robot-editor/home-pose.json'


def load(path=DEFAULT_PATH):
    """读取全部机型零点；文件缺失/损坏时返回空字典。"""
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save(model, pose, path=DEFAULT_PATH):
    """写入单个机型的零点快照，原子替换，保留其他机型。返回 (ok, reason)。"""
    if not model or not isinstance(pose, dict):
        return False, 'invalid_payload'
    joints = pose.get('joints')
    if not isinstance(joints, dict) or not joints:
        return False, 'no_joints'
    cleaned = {}
    for name, value in joints.items():
        if not isinstance(name, str) or not name:
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if number == number and abs(number) != float('inf'):
            cleaned[name] = number
    if not cleaned:
        return False, 'no_valid_joints'

    all_models = load(path)
    all_models[model] = {
        'joints': cleaned,
        'hands': pose.get('hands') if isinstance(pose.get('hands'), dict) else None,
        'vendor': str(pose.get('vendor') or 'none'),
        'savedAt': pose.get('savedAt'),
    }
    try:
        directory = os.path.dirname(path) or '.'
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix='.home-pose-', dir=directory)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                json.dump(all_models, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o644)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    except OSError as exc:
        return False, str(exc)
    return True, None
