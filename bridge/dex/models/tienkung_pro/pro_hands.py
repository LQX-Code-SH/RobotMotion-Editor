#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TienKung Pro 6 通道 Inspire 手（JointState 归一化 0..1）。

真机核对（2026-11-26）：
- 通道 1..6 = 小指 / 无名指 / 中指 / 食指 / 拇指弯曲 / 拇指旋转，左右手同序。
  依据厂商文档 8.11.1（MOTOR_FINGER_* 常量），并与
  /home/nvidia/vla/TienKung-IL-LAB/ubt_IL/tienkung/lerobot_robot_tienkung/
  lerobot_robot_tienkung/constants.py:34-51 的 HAND_L_MAP / HAND_R_MAP 一致。
- 文档 8.11.3：/inspire_hand/ctrl/{side}_hand 的 JointState.position 是手指
  **张开百分比**（1=全开、0=全握），因此这里只做 0..1 限幅，直接透传。
  TienKung-IL-LAB 中的 `<0.9 减 0.2` 属于策略动作归一化，不是驱动接口要求，
  不能套到编辑器控制链路。
- 文档 8.11.2：/inspire_hand/state/{side}_hand 返回 name="1".."6" 与
  position/velocity/effort 百分比，本模块订阅 position 并上报前端。
- 文档 8.11.7：/inspire_hand/set_clear_error/{side}_hand 提供错误清除服务。
- 口径转换：网页/URDF 把归一化 0 当作张开（HOME_HAND_VALUE=0，URDF 关节下限 0），
  而厂商文档把百分比 1 当作张开。因此桥接在收发两侧都做 1-x 反转，并只以
  state 话题作为状态源；命令回显不再冒充真实反馈（否则执行器异常时会显示假张开）。
"""

from __future__ import annotations

import threading
import time

from .joint_map import hands_joint_map

CHANNELS = 6
CTRL_TOPIC = '/inspire_hand/ctrl/{side}_hand'
STATE_TOPIC = '/inspire_hand/state/{side}_hand'


def normalize_percentages(values):
    """文档 8.11.3：position 是张开百分比，只需限幅到 0..1。"""
    out = [max(0.0, min(1.0, float(v))) for v in (values or [])[:CHANNELS]]
    out += [0.0] * (CHANNELS - len(out))
    return out


class BaseHands:
    """无灵巧手时的空实现，保证协议层接口一致。"""

    vendor = 'none'
    hand_type = 'none'

    def __init__(self, node, logger=print):
        self.node = node
        self.log = logger
        self._lock = threading.Lock()
        self._state = {'left': [0.0] * CHANNELS, 'right': [0.0] * CHANNELS}
        self._last_at = {'left': 0.0, 'right': 0.0}
        self._errors = {'left': [0] * CHANNELS, 'right': [0] * CHANNELS}
        self._command = {'left': [0.0] * CHANNELS, 'right': [0.0] * CHANNELS}
        self._pubs = {}
        self._subs = []
        self._clients = {}

    def describe(self):
        return {
            'vendor': self.vendor,
            'type': self.hand_type,
            'unit': 'norm-0to1',
            'hasFeedback': False,
            'sides': {
                side: {
                    'count': CHANNELS,
                    'names': hands_joint_map(self.vendor, side),
                    'jointMap': hands_joint_map(self.vendor, side),
                }
                for side in ('left', 'right')
            },
        }

    def get_state(self):
        now = time.monotonic()
        with self._lock:
            return {
                side: {
                    'vendor': self.vendor,
                    'values': list(vals),
                    'names': [],
                    'errors': list(self._errors.get(side, [])),
                    'ageMs': None if not self._last_at[side]
                    else int((now - self._last_at[side]) * 1000),
                }
                for side, vals in self._state.items()
            }

    def shutdown(self):
        for sub in self._subs:
            try:
                self.node.destroy_subscription(sub)
            except Exception:
                pass
        self._subs.clear()
        self._pubs.clear()
        for client in self._clients.values():
            try:
                self.node.destroy_client(client)
            except Exception:
                pass
        self._clients.clear()

    def set_normalized(self, side, values):
        return False

    def clear_error(self, side):
        return False


class ProHands(BaseHands):
    vendor = 'inspire'
    hand_type = 'pro-6-norm'

    def __init__(self, node, logger=print):
        super().__init__(node, logger)
        self._setup_io()

    def _setup_io(self):
        from bodyctrl_msgs.srv import SetClearError
        from sensor_msgs.msg import JointState
        from std_msgs.msg import UInt32MultiArray
        for side in ('left', 'right'):
            self._pubs[side] = self.node.create_publisher(
                JointState, CTRL_TOPIC.format(side=side), 10)
            self._subs.append(self.node.create_subscription(
                JointState, STATE_TOPIC.format(side=side),
                lambda msg, s=side: self._on_state(s, msg), 10))
            self._subs.append(self.node.create_subscription(
                UInt32MultiArray, f'/inspire_hand/error/{side}_hand',
                lambda msg, s=side: self._on_error(s, msg), 10))
            self._clients[side] = self.node.create_client(
                SetClearError, f'/inspire_hand/set_clear_error/{side}_hand')
        self.log(f'[pro-hands] {CHANNELS} 通道 JointState 命令/状态/错误已就绪')

    def _on_error(self, side, msg):
        codes = [int(v) for v in (getattr(msg, 'data', []) or [])[:CHANNELS]]
        codes += [0] * (CHANNELS - len(codes))
        with self._lock:
            self._errors[side] = codes

    def _on_state(self, side, msg):
        positions = list(getattr(msg, 'position', []) or [])
        names = [str(n) for n in (getattr(msg, 'name', []) or [])]
        if names:
            values = []
            for channel in range(1, CHANNELS + 1):
                key = str(channel)
                index = names.index(key) if key in names else channel - 1
                values.append(float(positions[index]) if index < len(positions) else 0.0)
        else:
            values = [float(v) for v in positions[:CHANNELS]]
            values += [0.0] * (CHANNELS - len(values))
        # 硬件 1=张开 → 网页 0=张开
        ui_values = [max(0.0, min(1.0, 1.0 - v)) for v in values[:CHANNELS]]
        with self._lock:
            self._state[side] = ui_values
            self._last_at[side] = time.monotonic()

    def describe(self):
        info = super().describe()
        info['hasFeedback'] = True
        return info

    def set_normalized(self, side, values):
        if side not in self._pubs:
            return False
        from sensor_msgs.msg import JointState
        # 网页 0=张开 → 硬件百分比 1=张开
        ui_values = normalize_percentages(values)
        hw_values = [1.0 - v for v in ui_values]
        msg = JointState()
        msg.name = [str(i) for i in range(1, CHANNELS + 1)]
        msg.position = [float(v) for v in hw_values]
        self._pubs[side].publish(msg)
        with self._lock:
            self._command[side] = hw_values
        return True

    def clear_error(self, side):
        """调用文档 8.11.7 的 set_clear_error 服务异步清错。"""
        client = self._clients.get(side)
        if client is None:
            return False
        from bodyctrl_msgs.srv import SetClearError
        try:
            client.call_async(SetClearError.Request())
            return True
        except Exception as exc:
            self.log(f'[pro-hands] {side} 清错服务调用失败：{exc}')
            return False


def _hand_driver_present(node, wait_s=3.0):
    """auto：等一小段时间看手部驱动是否订阅了控制话题。"""
    deadline = time.monotonic() + wait_s
    while True:
        try:
            if (node.count_subscribers(CTRL_TOPIC.format(side='left')) > 0 or
                    node.count_subscribers(CTRL_TOPIC.format(side='right')) > 0):
                return True
        except Exception:
            return False
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.2)


def create_hands(node, vendor='auto', logger=print):
    if vendor == 'none':
        return BaseHands(node, logger)
    if vendor not in ('auto', 'inspire'):
        logger(f'[pro-hands] Pro 机型不支持手型 {vendor!r}，按无手模式启动')
        return BaseHands(node, logger)
    # 显式 inspire 也要看驱动是否真的在：未装末端/固定夹具时不能上报 pro-6-norm。
    if not _hand_driver_present(node):
        logger('[pro-hands] 未发现 Inspire 手驱动订阅，按无手模式启动')
        return BaseHands(node, logger)
    try:
        return ProHands(node, logger)
    except Exception as exc:
        logger(f'[pro-hands] Inspire 初始化失败，手部控制禁用：{exc}')
        return BaseHands(node, logger)
