#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Walker 家族压缩手（/mc/{side}_hand/command，mc_task_msgs/JointCommand）。

真机要点（Thinker-IL-LAB robot_control.py:2124-2135）：
- 按名寻址：JointCommand.names 必须填 SDK 短名（如 left_thumb_swing），
  不能只发 position 数组；
- mode=5 是手部控制器自定义值，不是 JointCommand.POSITION_MODE(1)，
  也不是身体 JointCmd.MODE_POSITION(2)；
- position 单位是 rad，不是 0..1 归一化值，需按关节限位换算；
- 订阅 /mc/{side}_hand/joint_states (sensor_msgs/JointState) 回读真实手位置。

V3 为 6 通道、V4 为 7 通道（thumb_pip）。joint_map 提供 SDK 名/限位/换算；
老的 C1 joint_map 没有这些函数，保留旧行为以免回归。
"""

from __future__ import annotations

import threading

CHANNELS = 6
MODE_POSITION = 5


class WalkerHands:
    vendor = 'walker'
    hand_type = 'walker-6-mcp'

    def __init__(self, node, joint_map, logger=print, hand_type=None):
        self.node = node
        self.jm = joint_map
        self.log = logger
        if hand_type:
            self.hand_type = hand_type
        self.channels = 7 if self.hand_type == 'walker-7-mcp' else 6
        self._sdk_names_fn = getattr(joint_map, 'sdk_hand_names', None)
        self._sdk_pos_fn = getattr(joint_map, 'sdk_hand_positions', None)
        self._limits = getattr(joint_map, 'HAND_LIMITS', {}) or {}
        self._lock = threading.Lock()
        self._names = {}
        self._state = {}
        self._pubs = {}
        self._subs = {}
        for side in ('left', 'right'):
            self._names[side] = self._resolve_names(side)
            self._state[side] = [0.0] * len(self._names[side])
        self._setup_io()

    def _resolve_names(self, side):
        if self._sdk_names_fn:
            try:
                return list(self._sdk_names_fn(side, self.channels))
            except TypeError:
                return list(self._sdk_names_fn(side))
        return list(self.jm.hands_joint_map(self.vendor, side))[:self.channels]

    def _joint_map_for(self, side):
        try:
            return list(self.jm.hands_joint_map(self.vendor, side, self.channels))
        except TypeError:
            return list(self.jm.hands_joint_map(self.vendor, side))[:self.channels]

    def _positions(self, side, values):
        if self._sdk_pos_fn:
            try:
                return list(self._sdk_pos_fn(side, values, self.channels))
            except TypeError:
                return list(self._sdk_pos_fn(side, values))
        return [max(0.0, min(1.0, float(v))) for v in (values or [])]

    def _state_from_msg(self, side, msg):
        names = list(getattr(msg, 'name', []) or [])
        positions = list(getattr(msg, 'position', []) or [])
        idx = {n: i for i, n in enumerate(names)}
        sdk = self._names[side]
        result = []
        for name in sdk:
            pos = idx.get(name)
            if pos is None:
                result.append(0.0)
                continue
            raw = float(positions[pos]) if pos < len(positions) else 0.0
            short = name.split('_', 1)[-1]
            lo, hi = self._limits.get(short, (0.0, 1.71))
            result.append(max(0.0, min(1.0, (raw - lo) / (hi - lo))) if hi > lo else 0.0)
        return result

    def _setup_io(self):
        try:
            from mc_task_msgs.msg import JointCommand
        except Exception as exc:
            raise RuntimeError(f'Walker 手部消息不可导入（{exc}）')
        for side in ('left', 'right'):
            topic = f'/mc/{side}_hand/command'
            self._pubs[side] = self.node.create_publisher(JointCommand, topic, 10)
        # 手状态回读是增强项：传感器话题不可用时不影响命令下发。
        try:
            from sensor_msgs.msg import JointState
            for side in ('left', 'right'):
                topic = f'/mc/{side}_hand/joint_states'
                self._subs[side] = self.node.create_subscription(
                    JointState, topic,
                    lambda msg, s=side: self._on_state(s, msg), 10)
        except Exception as exc:
            self.log(f'[walker-hands] 手状态订阅不可用：{exc}')
        self.log(f'[walker-hands] {self.channels} 通道手已就绪（{self.hand_type}）')

    def _on_state(self, side, msg):
        try:
            values = self._state_from_msg(side, msg)
        except Exception:
            return
        with self._lock:
            self._state[side] = values

    def describe(self):
        return {
            'vendor': self.vendor,
            'type': self.hand_type,
            'unit': 'rad',
            'hasFeedback': bool(self._subs),
            'sides': {
                side: {
                    'count': len(self._names[side]),
                    'names': list(self._names[side]),
                    'jointMap': self._joint_map_for(side),
                }
                for side in ('left', 'right')
            },
        }

    def get_state(self):
        with self._lock:
            return {
                side: {'vendor': self.vendor, 'values': list(vals),
                       'names': list(self._names.get(side, []))}
                for side, vals in self._state.items()
            }

    def set_normalized(self, side, values):
        if side not in self._pubs:
            return False
        from mc_task_msgs.msg import JointCommand
        vals = self._positions(side, values)
        names = self._names[side]
        msg = JointCommand()
        msg.names = list(names)
        msg.position = vals
        msg.mode = [MODE_POSITION] * len(names)
        self._pubs[side].publish(msg)
        with self._lock:
            self._state[side] = [max(0.0, min(1.0, float(v)))
                                 for v in (values or [])][:len(names)]
            self._state[side] += [0.0] * (len(names) - len(self._state[side]))
        return True

    def clear_error(self, side):
        return False

    def shutdown(self):
        self._pubs.clear()
        self._subs.clear()
