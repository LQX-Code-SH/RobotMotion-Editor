#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Walker S2 后端工厂。

末端由 --hand 选择：
- v3           → 6 通道压缩手（walker-6-mcp）
- v4           → 7 通道压缩手（walker-7-mcp，含 thumb_pip）
- auto         → 先探 /ecat/{left,right}_grip/state（DH/PGC 夹爪）；无夹爪再按
                 /mc/left_hand/joint_states 的通道数探 V3/V4；都没有按无末端处理
- gripper      → DH/PGC 1 DOF 夹爪（pgc-gripper，GripCmd）
- none         → 无末端

真机前置：必须在 motion 板切 SDK 控制器（start_mc_client +
switch_controller config_mc_walker_s2_v1_sps），否则 /mc/sdk/* 无订阅者。
参照 Thinker-IL-LAB/ubt_IL/walker_s2/ 真机实现。
"""

from __future__ import annotations

import time

from models.contracts import BackendBundle

try:
    from .s2_camera import S2Camera
except ImportError:
    S2Camera = None


class _NoCamera:
    available = False

    def describe(self):
        return []

    def info(self, camera_id):
        return {'topic': None, 'transport': None}

    def subscribe(self, camera_id, token, fps, callback):
        return False, 'S2 相机 relay 尚未适配'

    def unsubscribe(self, camera_id, token):
        pass

    def unsubscribe_token(self, token):
        pass

    def shutdown(self):
        pass


class _NoHands:
    """无末端 / 固定夹具：不创建任何手部命令通道，welcome 报 type=none。"""

    vendor = 'none'
    hand_type = 'none'

    def __init__(self, logger=print):
        self.log = logger

    def describe(self):
        return {
            'vendor': self.vendor,
            'type': self.hand_type,
            'unit': 'norm-0to1',
            'hasFeedback': False,
            'sides': {},
        }

    def get_state(self):
        return {}

    def set_normalized(self, side, values):
        return False

    def clear_error(self, side):
        return False

    def shutdown(self):
        pass


class _GripperHands:
    """PGC 1 DOF 夹爪：归一化 0..1 → GripCmd.pos [0, 0.05] m。

    真机字段（Thinker-IL-LAB ecat_task_msgs/msg/GripCmd.msg）：
    init/mode/stop/reset/homing + pos/vel/force/cur。
    没有 position 字段——旧实现 GripCmd(position=...) 会直接抛错。
    """

    vendor = 'gripper'
    hand_type = 'pgc-gripper'

    POS_MAX = 0.05       # m
    VEL = 0.005          # m/s（demo 值）
    FORCE = 41.0         # N（最小有效夹持力）
    TIMEOUT_S = 2.0

    def __init__(self, node, logger=print):
        self.log = logger
        self._pubs = {}
        self._state = {'left': [0.0], 'right': [0.0]}
        try:
            from ecat_task_msgs.msg import GripCmd
        except Exception as exc:
            raise RuntimeError(f'夹爪消息不可导入（{exc}）')
        self._cmd_cls = GripCmd
        for side in ('left', 'right'):
            self._pubs[side] = node.create_publisher(
                GripCmd, f'/ecat/{side}_grip/cmd', 10)
        try:
            from ecat_task_msgs.msg import GripStatus
            # 真机 GripStatus 发布端为 BEST_EFFORT：RELIABLE 订阅会"话题可见但收不到"。
            from rclpy.qos import (DurabilityPolicy, HistoryPolicy,
                                   QoSProfile, ReliabilityPolicy)
            qos = QoSProfile(
                reliability=ReliabilityPolicy.BEST_EFFORT,
                history=HistoryPolicy.KEEP_LAST,
                depth=10,
                durability=DurabilityPolicy.VOLATILE,
            )
            for side in ('left', 'right'):
                node.create_subscription(
                    GripStatus, f'/ecat/{side}_grip/state',
                    lambda msg, s=side: self._on_state(s, msg), qos)
        except Exception as exc:
            self.log(f'[walker-s2-grip] 状态订阅不可用：{exc}')

    def _on_state(self, side, msg):
        pos = getattr(msg, 'pos', None)
        if pos is None:
            return
        try:
            open_ratio = max(0.0, min(1.0, float(pos) / self.POS_MAX))
        except (TypeError, ValueError):
            return
        # 前端归一化 0=张开、1=闭合；设备 pos 0=闭合、0.05=张开，方向相反。
        self._state[side] = [1.0 - open_ratio]

    def describe(self):
        return {
            'vendor': self.vendor,
            'type': self.hand_type,
            'unit': 'm',
            'hasFeedback': True,
            'sides': {
                side: {'count': 1, 'names': [f'{side}_grip'],
                       'jointMap': [f'{side}_L_gripper_joint']}
                for side in ('left', 'right')
            },
        }

    def get_state(self):
        return {side: {'vendor': self.vendor, 'values': list(vals),
                       'names': [f'{side}_grip']}
                for side, vals in self._state.items()}

    def set_normalized(self, side, values):
        if side not in self._pubs:
            return False
        value = max(0.0, min(1.0, float((values or [0.0])[0])))
        cmd = self._cmd_cls()
        cmd.init = 1
        cmd.mode = 0        # 位置/速度/力模式
        cmd.stop = 0
        cmd.reset = 0
        cmd.homing = 0
        # 前端 0=张开、1=闭合；设备 pos=0.05 张开、0 闭合。
        cmd.pos = self.POS_MAX * (1.0 - value)
        cmd.vel = self.VEL
        cmd.force = self.FORCE
        cmd.cur = 0.0
        self._pubs[side].publish(cmd)
        self._state[side] = [value]
        return True

    def clear_error(self, side):
        if side not in self._pubs:
            return False
        cmd = self._cmd_cls()
        cmd.reset = 1
        self._pubs[side].publish(cmd)
        return True

    def shutdown(self):
        self._pubs.clear()


GRIP_STATE_TOPICS = ('/ecat/left_grip/state', '/ecat/right_grip/state')
HAND_STATE_TOPIC = '/mc/left_hand/joint_states'


def _has_publisher(node, topic):
    try:
        return node.count_publishers(topic) > 0
    except Exception:
        try:
            return any(name == topic for name, _types in node.get_topic_names_and_types())
        except Exception:
            return False


def _probe_hand_channels(node, log, timeout_s=2.0):
    """按手状态话题的 name 数组长度探测 V3(6)/V4(7)；没有消息返回 0。"""
    try:
        from sensor_msgs.msg import JointState
        import rclpy
        spin_once = getattr(rclpy, 'spin_once', None)
        if spin_once is None:
            return 0
        seen = {}

        def _cb(msg):
            seen['names'] = list(getattr(msg, 'name', []) or [])

        sub = node.create_subscription(JointState, HAND_STATE_TOPIC, _cb, 10)
        deadline = time.monotonic() + max(0.0, timeout_s)
        while time.monotonic() < deadline and not seen.get('names'):
            spin_once(node, timeout_sec=0.1)
        try:
            node.destroy_subscription(sub)
        except Exception:
            pass
        if seen.get('names'):
            n = len(seen['names'])
            log(f'[walker-s2] 探测到手部通道数 {n}')
            return n
    except Exception as exc:
        log(f'[walker-s2] 手型探测跳过：{exc}')
    return 0


def _probe_end_effector(node, log, timeout_s=45.0):
    """探测 S2 末端：夹爪优先；手状态次之；都没有按无末端/固定夹具处理。"""
    deadline = time.monotonic() + max(0.0, timeout_s)
    warned = False
    while True:
        if any(_has_publisher(node, topic) for topic in GRIP_STATE_TOPICS):
            log('[walker-s2] 探测到夹爪状态话题，使用 pgc-gripper')
            return 'gripper'
        if _has_publisher(node, HAND_STATE_TOPIC):
            channels = _probe_hand_channels(node, log, 2.0)
            if channels:
                return 'v4' if channels > 6 else 'v3'
        if time.monotonic() >= deadline:
            break
        if not warned:
            log('[walker-s2] 等待夹爪/手状态驱动…')
            warned = True
        time.sleep(0.1)
    log('[walker-s2] 未探测到夹爪/手状态，按无末端/固定夹具处理'
        '（如需夹爪或压缩手请设 BRIDGE_HAND=gripper/v3/v4）')
    return 'none'


def _check_sdk_mode(node, log):
    """只读检查 SDK 控制器是否就绪；不在桥接内自动切控制器（安全）。"""
    try:
        subscribers = node.count_subscribers('/mc/sdk/robot_command')
        publishers = node.count_publishers('/mc/sdk/robot_state')
        if subscribers == 0:
            log('[walker-s2] 警告：/mc/sdk/robot_command 无订阅者 —— '
                '未切 SDK 控制器，关节指令不会生效。'
                '需在 motion 板(192.168.11.2)执行 start_mc_client + '
                'switch_controller config_mc_walker_s2_v1_sps')
        if publishers == 0:
            log('[walker-s2] 警告：/mc/sdk/robot_state 无发布端，关节状态不可用')
        log('[walker-s2] 急停为机身物理按钮（无 ROS 接口）；软件急停只停止发布，SDK 保持末帧')
    except Exception as exc:
        log(f'[walker-s2] SDK 模式检查跳过：{exc}')


def _make_gripper_hands(node, log):
    """夹爪消息缺失/驱动异常时降级为无末端，不拖垮上肢控制。"""
    try:
        return _GripperHands(node, log)
    except Exception as exc:
        log(f'[walker-s2] 夹爪初始化失败，按无末端处理：{exc}')
        return _NoHands(log)


def create_backends(node, args, log=print) -> BackendBundle:
    from . import joint_map
    from models._walker_common.walker_robot import WalkerRobot
    from models._walker_common.walker_hands import WalkerHands

    _check_sdk_mode(node, log)
    robot = WalkerRobot(
        node, joint_map,
        rate_hz=args.rate,
        max_joint_speed=args.max_speed,
        release_after_s=args.release_after_s,
        logger=log,
    )

    hand = getattr(args, 'hand', 'auto')
    if hand == 'gripper':
        hands = _make_gripper_hands(node, log)
    elif hand == 'none':
        hands = _NoHands(log)
    elif hand == 'v3':
        hands = WalkerHands(node, joint_map, log, hand_type='walker-6-mcp')
    elif hand == 'v4':
        hands = WalkerHands(node, joint_map, log, hand_type='walker-7-mcp')
    else:
        # auto / 历史值 inspire、brainco → 夹爪优先，再按手状态通道数判 V3/V4
        detected = _probe_end_effector(
            node, log, getattr(args, 'hand_probe_timeout', 45.0))
        if detected == 'gripper':
            hands = _make_gripper_hands(node, log)
        elif detected == 'v3':
            hands = WalkerHands(node, joint_map, log, hand_type='walker-6-mcp')
        elif detected == 'v4':
            hands = WalkerHands(node, joint_map, log, hand_type='walker-7-mcp')
        else:
            hands = _NoHands(log)

    cameras = S2Camera(node, log) if S2Camera else _NoCamera()
    return BackendBundle(robot, hands, cameras)
