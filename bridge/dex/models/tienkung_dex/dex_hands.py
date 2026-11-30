#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""天工 DEX 灵巧手控制：BrainCo（6 电机）与 Inspire（13 关节）。

BrainCo:
  命令 /{side}_hand/set_motor_multi（brainco_hand_msgs/SetMotorMulti）
        mode=1，positions[6] 1..1000（1=完全伸直，1000=完全弯曲），speeds/currents/pwms/durations
  反馈 /{side}_hand/motor_status（MotorStatus.positions）
  电机索引：0 拇指弯曲 / 1 拇指旋转 / 2 食指 / 3 中指 / 4 无名指 / 5 小指
  真机实测（2026-11-25，TienKungDex + 强脑 Revo2）：
    - 驱动节点 /brinco_hand/{left,right}_hand，订阅 msg 话题（不是 srv），约 30Hz 反馈
    - 反馈 positions 允许 0（硬件全伸），空闲/忙时无效帧实测 65535
    - 通道顺序与 Thinker-IL-LAB 一致（thumb_flex/thumb_rot/index/middle/ring/pinky）

Inspire:
  命令 /{side}_hand/angle_set（inspire_hand_msgs/SetAngle）
        hand_id（1=左 2=右），joint_values[13] 为 0.1° 角码（不是 0..1000）
  反馈 /{side}_hand/angle_actual（GetAngleAct.joint_values + joint_names[13]）
  清错 /inspire_hand/set_clear_error/{side}_hand（bodyctrl_msgs/SetClearError）

因时 13 通道每个通道有独立的码上下限/零位/方向（见 INSPIRE_CHANNELS），
不能按统一 0..1000 线性换算；本文件按 Thinker-IL-LAB 的通道表逐通道映射。

对外统一使用归一化 0..1（屈曲通道 0=伸直、1=闭合；侧摆通道 0=下限、1=上限），
桥接层负责单位换算；手型由 --hand 或自动探测决定。auto 优先按 ROS 图里
「真的有驱动在收指令」来选，而不是只看消息包能否 import（两套包常同时安装）。
"""

from __future__ import annotations

import importlib
import threading
import time

from .joint_map import hands_joint_map

BRAINCO_MOTORS = 6
INSPIRE_JOINTS = 13
BRAINCO_INDEX = ['thumb_flex', 'thumb_rotate', 'index', 'middle', 'ring', 'pinky']

# 指令域 1..1000（1=伸直）；反馈域额外允许 0（真机全伸实测值）。
BRAINCO_CODE_MIN = 1
BRAINCO_CODE_MAX = 1000
# 实测无效帧：positions=65535（空闲/总线忙）。超出该上限的通道保留上一有效值，
# 否则 (65535-1)/999 夹取后是 1.0，会把"没有数据"显示成"完全闭合"。
BRAINCO_FEEDBACK_MAX = 1000

# 因时 RH56 系列 13 通道：(通道名, 码下限, 码上限, 0 rad 对应码, 方向)。
# 码值单位 0.1°，与 inspire_hand_msgs/SetAngle、GetAngleAct 一致。
# 屈曲通道码值越大越伸直（方向 -1）；侧摆通道零位 0、方向 +1。
# 口径来源：Thinker-IL-LAB ubt_IL/tienkung_dex（真机实采）。
INSPIRE_CHANNELS = (
    ('pinky_mcp', 900, 1650, 1650, -1),    # 0  小拇指指根
    ('ring_mcp', 900, 1650, 1650, -1),     # 1  无名指指根
    ('middle_mcp', 900, 1650, 1650, -1),   # 2  中指指根
    ('middle_yaw', -150, 150, 0, +1),      # 3  中指侧摆
    ('index_mcp', 900, 1650, 1650, -1),    # 4  食指指根
    ('index_yaw', -150, 150, 0, +1),       # 5  食指侧摆
    ('pinky_pip', 1150, 1900, 1900, -1),   # 6  小拇指指中
    ('ring_pip', 1150, 1900, 1900, -1),    # 7  无名指指中
    ('middle_pip', 1150, 1900, 1900, -1),  # 8  中指指中
    ('index_pip', 1150, 1900, 1900, -1),   # 9  食指指中
    ('thumb_yaw', 650, 1750, 1750, -1),    # 10 大拇指侧摆
    ('thumb_mcp', 1250, 1600, 1600, -1),   # 11 大拇指一关节弯曲
    ('thumb_pip', 1500, 2040, 2040, -1),   # 12 大拇指二关节弯曲
)


def _to_list(value):
    """安全地把 ROS 序列字段转成 list。

    驱动进程若用 numpy 构造消息，rclpy 交付的 sequence 字段可能是
    numpy.ndarray；此时 `value or []` 会抛 "truth value of an array is
    ambiguous" 的 ValueError，回调被 except 吞掉后状态就永远停在初值。
    """
    if value is None:
        return []
    try:
        return list(value)
    except TypeError:
        return []


def _try_import(package):
    try:
        return importlib.import_module(f'{package}.msg')
    except Exception:
        return None


def _status_qos(depth=10):
    """手部状态订阅统一用 BEST_EFFORT。

    QoS 兼容性是单向的：BEST_EFFORT 订阅能收 RELIABLE 与 BEST_EFFORT 两种
    发布端，反之收不到。手部反馈是缓存语义，丢一帧无影响。
    """
    from rclpy.qos import (DurabilityPolicy, HistoryPolicy, QoSProfile,
                           ReliabilityPolicy)
    return QoSProfile(
        reliability=ReliabilityPolicy.BEST_EFFORT,
        durability=DurabilityPolicy.VOLATILE,
        history=HistoryPolicy.KEEP_LAST,
        depth=depth,
    )


def inspire_code_to_norm(channel, code):
    """因时通道码（0.1°）-> 归一化 0..1。

    屈曲通道 0=伸直（码上限）、1=闭合（码下限）；侧摆通道按行程线性映射。
    码值低于通道下限（驱动读失败时常见 -1）返回 None，由调用方保留上次值。
    """
    _, low, high, _zero, direction = INSPIRE_CHANNELS[int(channel)]
    try:
        value = float(code)
    except (TypeError, ValueError):
        return None
    if value < low:
        return None
    value = min(value, high)
    if direction < 0:
        return (high - value) / float(high - low)
    return (value - low) / float(high - low)


def inspire_norm_to_code(channel, value):
    """归一化 0..1 -> 因时通道码（0.1°），超出通道行程时夹到上下限。"""
    _, low, high, _zero, direction = INSPIRE_CHANNELS[int(channel)]
    try:
        ratio = max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        ratio = 0.0
    if direction < 0:
        return int(round(high - ratio * (high - low)))
    return int(round(low + ratio * (high - low)))


class BaseHands:
    vendor = 'none'
    # 末端协议类型：含单位口径，供前端按类型选择换算策略。
    # 子类必须覆盖；命名见 docs/multi-robot-adaptation.md 4.2.1。
    hand_type = 'none'
    # 硬件线缆上的量纲（仅供展示/排查，前端换算仍走 0..1 归一化）。
    unit = 'norm-0to1'
    # 该手型是否存在可查询的硬件反馈（无反馈时前端应提示"手部无状态"）。
    has_feedback = True

    def __init__(self, node, logger=print):
        self.node = node
        self.log = logger
        self._lock = threading.Lock()
        self._state = {'left': [0.0], 'right': [0.0]}
        self._names = {'left': [], 'right': []}
        self._matrix = {'left': [], 'right': []}
        # 最近一次有效反馈的单调时钟；0 = 尚未收到
        self._status_at = {'left': 0.0, 'right': 0.0}
        self._pubs = {}
        self._subs = []

    # ---- 通用 ----
    def describe(self):
        return {
            'vendor': self.vendor,
            'type': self.hand_type,
            'unit': self.unit,
            'hasFeedback': bool(self.has_feedback),
            'sides': {
                side: {
                    'count': len(self._names.get(side) or []),
                    'names': self._names.get(side) or [],
                    'jointMap': self._matrix.get(side) or [],
                }
                for side in ('left', 'right')
            },
        }

    def get_state(self):
        now = time.monotonic()
        with self._lock:
            states = {}
            for side in ('left', 'right'):
                last = self._status_at.get(side) or 0.0
                # ageMs: None = 从未收到反馈；数值 = 距最近一次有效反馈的毫秒数。
                age_ms = None if last <= 0.0 else int(max(0.0, now - last) * 1000)
                states[side] = {
                    'vendor': self.vendor,
                    'values': list(self._state.get(side) or []),
                    'names': list(self._names.get(side) or []),
                    'ageMs': age_ms,
                }
        return states

    def set_normalized(self, side, values):
        """values: 0..1 归一化电机/关节值，长度按手型补齐/截断。"""
        raise NotImplementedError

    def clear_error(self, side):
        return False

    def shutdown(self):
        self._pubs = {}
        self._subs = []


class BrainCoHands(BaseHands):
    vendor = 'brainco'
    hand_type = 'brainco-6-raw'
    unit = 'code-1to1000'

    def __init__(self, node, logger=print):
        super().__init__(node, logger)
        module = _try_import('brainco_hand_msgs')
        if module is None or not hasattr(module, 'SetMotorMulti'):
            raise RuntimeError(
                'brainco_hand_msgs 不可导入：请确认已 source 真机 ROS 环境'
                '（ROS_SETUP 含 /home/nvidia/xos/setup.bash）')
        self._cmd_cls = getattr(module, 'SetMotorMulti')
        self._status_cls = getattr(module, 'MotorStatus', None)

        for side in ('left', 'right'):
            self._pubs[side] = node.create_publisher(
                self._cmd_cls, f'/{side}_hand/set_motor_multi', 10)
            self._names[side] = list(BRAINCO_INDEX)
            self._matrix[side] = hands_joint_map('brainco', side)
            # 未收到反馈前也返回 6 通道，避免前端拿到长度 1 的伪状态
            self._state[side] = [0.0] * BRAINCO_MOTORS
            if self._status_cls is not None:
                self._subs.append(node.create_subscription(
                    self._status_cls, f'/{side}_hand/motor_status',
                    (lambda msg, s=side: self._on_status(s, msg)), _status_qos()))
        self.log('[hands] BrainCo 6 电机双手已就绪（话题 set_motor_multi / motor_status）')
        self._wait_publishers()
        self._warn_missing_feedback()

    def _wait_publishers(self, timeout=5.0):
        """等待驱动侧订阅者（真机实测 DDS 匹配可能要 3s+），避免首帧丢失。

        超时不阻断：DDS 匹配晚到后订阅关系仍会自动建立，只是首帧指令可能丢。
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if all(pub.get_subscription_count() > 0 for pub in self._pubs.values()):
                    return
            except Exception:
                pass
            time.sleep(0.1)
        self.log('[hands] 提示：BrainCo 驱动订阅者尚未全部匹配，DDS 稍后会自动建立；'
                 '若长时间无响应请检查手部驱动是否已启动')

    def _warn_missing_feedback(self):
        """反馈话题无发布者时明确告警，避免网页端"手不动也没提示"。

        驱动可能比桥接晚启动，这里只做一次发现结果提示，不阻断控制；
        后续即使晚到，订阅关系仍会由 DDS 自动建立。
        """
        if self._status_cls is None:
            self.has_feedback = False
            self.log('[hands] 警告：brainco_hand_msgs 缺少 MotorStatus，手部状态不可回读')
            return
        try:
            counts = [self.node.count_publishers(f'/{side}_hand/motor_status')
                      for side in ('left', 'right')]
        except Exception:
            return
        if any(count > 0 for count in counts):
            return
        self.log('[hands] 警告：未发现 /{left,right}_hand/motor_status 发布者，'
                 '手部状态可能一直停在初值（驱动未启动或 DDS 未连通）')

    def _on_status(self, side, msg):
        # 必须走 _to_list：驱动用 numpy 构造消息时 positions 是 ndarray，
        # `value or []` 会抛 "truth value of an array is ambiguous"，
        # 回调被 except 吞掉后状态永远停在初值（真机实测）。
        positions = _to_list(getattr(msg, 'positions', None))[:BRAINCO_MOTORS]
        if not positions:
            return
        with self._lock:
            previous = self._state.get(side) or []
            normalized = []
            for index, code in enumerate(positions):
                try:
                    value = float(code)
                except (TypeError, ValueError):
                    normalized.append(None)
                    continue
                # 0 是硬件全伸的合法反馈；超过 1000（实测 65535）是空闲/忙无效帧，
                # 不能换算成"全闭合"，保留上一有效值。
                if value < 0 or value > BRAINCO_FEEDBACK_MAX:
                    normalized.append(None)
                    continue
                normalized.append(max(0.0, min(1.0,
                    (value - BRAINCO_CODE_MIN) / float(BRAINCO_CODE_MAX - BRAINCO_CODE_MIN))))
            if all(value is None for value in normalized):
                return
            state = []
            for index, value in enumerate(normalized):
                if value is None:
                    value = previous[index] if index < len(previous) else 0.0
                state.append(value)
            self._state[side] = state
            self._status_at[side] = time.monotonic()

    def set_normalized(self, side, values):
        if side not in self._pubs:
            return False
        padded = list(values or [])[:BRAINCO_MOTORS]
        padded += [0.0] * (BRAINCO_MOTORS - len(padded))
        msg = self._cmd_cls()
        msg.mode = 1
        span = float(BRAINCO_CODE_MAX - BRAINCO_CODE_MIN)
        for i in range(BRAINCO_MOTORS):
            ratio = max(0.0, min(1.0, float(padded[i])))
            msg.positions[i] = int(round(BRAINCO_CODE_MIN + ratio * span))
            msg.speeds[i] = 0
            msg.currents[i] = 0
            msg.pwms[i] = 0
            msg.durations[i] = 0
        self._pubs[side].publish(msg)
        with self._lock:
            self._state[side] = [max(0.0, min(1.0, float(v))) for v in padded]
        return True


class InspireHands(BaseHands):
    vendor = 'inspire'
    hand_type = 'inspire-13-code'
    unit = 'code-0.1deg'

    def __init__(self, node, logger=print):
        super().__init__(node, logger)
        module = _try_import('inspire_hand_msgs')
        if module is None or not hasattr(module, 'SetAngle'):
            raise RuntimeError('inspire_hand_msgs 不可导入，请启动 inspire hand 驱动并 source 环境')
        self._cmd_cls = getattr(module, 'SetAngle')
        self._status_cls = getattr(module, 'GetAngleAct', None)

        for side in ('left', 'right'):
            self._pubs[side] = node.create_publisher(
                self._cmd_cls, f'/{side}_hand/angle_set', 10)
            self._names[side] = [f'joint_{i}' for i in range(INSPIRE_JOINTS)]
            self._matrix[side] = hands_joint_map('inspire', side)
            # 未收到反馈前也返回 13 通道，避免前端拿到长度 1 的伪状态
            self._state[side] = [0.0] * INSPIRE_JOINTS
            if self._status_cls is not None:
                self._subs.append(node.create_subscription(
                    self._status_cls, f'/{side}_hand/angle_actual',
                    (lambda msg, s=side: self._on_status(s, msg)), _status_qos()))
        self._clear_cli = {}
        self._setup_clear_error()
        self.log('[hands] Inspire 13 关节双手已就绪')

    def _setup_clear_error(self):
        try:
            srv_mod = importlib.import_module('bodyctrl_msgs.srv')
            srv_cls = getattr(srv_mod, 'SetClearError', None)
            if srv_cls is None:
                return
            for side in ('left', 'right'):
                self._clear_cli[side] = self.node.create_client(
                    srv_cls, f'/inspire_hand/set_clear_error/{side}_hand')
        except Exception:
            self._clear_cli = {}

    def _on_status(self, side, msg):
        values = _to_list(getattr(msg, 'joint_values', None))[:INSPIRE_JOINTS]
        names = _to_list(getattr(msg, 'joint_names', None))[:INSPIRE_JOINTS]
        if not values:
            return
        with self._lock:
            previous = self._state.get(side) or []
            normalized = []
            for index, code in enumerate(values):
                value = inspire_code_to_norm(index, code)
                if value is None:
                    # 驱动读失败时常见 -1，保留上次值，避免手指显示成完全闭合
                    value = previous[index] if index < len(previous) else 0.0
                normalized.append(max(0.0, min(1.0, value)))
            self._state[side] = normalized
            self._status_at[side] = time.monotonic()
            if names:
                self._names[side] = [str(n) for n in names]

    def set_normalized(self, side, values):
        if side not in self._pubs:
            return False
        padded = list(values or [])[:INSPIRE_JOINTS]
        padded += [0.0] * (INSPIRE_JOINTS - len(padded))
        msg = self._cmd_cls()
        msg.hand_id = 1 if side == 'left' else 2
        # 0..1 -> 每通道 0.1° 角码；0 = 伸直（码上限）、1 = 闭合（码下限）
        msg.joint_values = [inspire_norm_to_code(i, v) for i, v in enumerate(padded)]
        self._pubs[side].publish(msg)
        with self._lock:
            self._state[side] = [max(0.0, min(1.0, float(v))) for v in padded]
        return True

    def clear_error(self, side):
        client = self._clear_cli.get(side)
        if client is None:
            return False
        try:
            if not client.wait_for_service(timeout_sec=1.0):
                return False
            client.call_async(client.srv_type.Request())
            return True
        except Exception:
            return False


class NoHands(BaseHands):
    """未安装灵巧手或未启用时使用。"""

    vendor = 'none'
    hand_type = 'none'

    def set_normalized(self, side, values):
        return False


# auto 探测：换手必须关机，所以只在启动阶段判定一次。
# 真机实测（2026-11-25）手部驱动比桥接晚约 21s 起来（hand_dispatch → brainco_hand），
# 因此默认给 45s 等待窗口，命中即返回（正常重启时驱动已在，约 2s 命中）。
AUTO_DETECT_WINDOW_S = 45.0
# 等待期间日志心跳间隔
AUTO_DETECT_LOG_S = 5.0

_BRAINCO_CMD_TOPICS = [f'/{side}_hand/set_motor_multi' for side in ('left', 'right')]
_INSPIRE_CMD_TOPICS = [f'/{side}_hand/angle_set' for side in ('left', 'right')]


def _topic_subscribers(node, topics):
    """返回每个话题的订阅者数；非 rclpy Node（离线 fake）返回 None。"""
    try:
        return [int(node.count_subscribers(topic)) for topic in topics]
    except Exception:
        return None


def _hand_msgs_installed():
    """是否安装了任一手部消息包（无手机型可据此跳过等待）。"""
    return (_try_import('brainco_hand_msgs') is not None
            or _try_import('inspire_hand_msgs') is not None)


def detect_hand_vendor(node, timeout=AUTO_DETECT_WINDOW_S, stop_event=None, logger=print):
    """按 ROS 图里"真的有驱动在收指令"选择手型，返回 'brainco'/'inspire'/None。

    仅凭消息包能否 import 无法区分手型：真机同时安装了 inspire_hand_msgs 与
    brainco_hand_msgs（历史兼容），两套都会 import 成功。判据用指令话题上的
    **订阅者数量**——订阅者就是手部驱动进程本身。

    双手只装一只时也算命中（`/left_hand` 或 `/right_hand` 任一有订阅者）。
    timeout 是启动等待上限；stop_event（threading.Event）用于让 SIGTERM 立即打断，
    避免 `robot-editor stop` 卡到 systemd 的 TimeoutStopSec。
    """
    total = max(0.0, float(timeout))
    started = time.monotonic()
    deadline = started + total
    last_log = started
    while True:
        brainco = _topic_subscribers(node, _BRAINCO_CMD_TOPICS)
        if brainco is None:
            return None
        inspire = _topic_subscribers(node, _INSPIRE_CMD_TOPICS) or [0, 0]
        if any(brainco) and any(inspire):
            logger('[hands] 提示：因时与强脑两套指令话题同时有订阅者，按 BrainCo 处理'
                   f'（brainco={brainco} inspire={inspire}）')
            return 'brainco'
        if any(brainco):
            logger(f'[hands] 自动探测：set_motor_multi 订阅者 {brainco} → BrainCo')
            return 'brainco'
        if any(inspire):
            logger(f'[hands] 自动探测：angle_set 订阅者 {inspire} → Inspire')
            return 'inspire'

        now = time.monotonic()
        if now >= deadline:
            logger(f'[hands] 自动探测超时（{total:.0f}s 内未发现手部指令订阅者），手部功能禁用')
            return None
        if now - last_log >= AUTO_DETECT_LOG_S:
            logger(f'[hands] 等待手部驱动 {now - started:.0f}s/{total:.0f}s'
                   '（brainco subs=0 inspire subs=0）')
            last_log = now
        wait = min(0.5, max(0.0, deadline - now))
        if stop_event is not None:
            if stop_event.wait(wait):
                logger('[hands] 收到停止信号，中止手部探测')
                return None
        else:
            time.sleep(wait)


def create_hands(node, vendor='auto', logger=print,
                 probe_timeout=AUTO_DETECT_WINDOW_S, stop_event=None):
    """按 vendor 创建手部控制器；auto 时按 ROS 图探测（启动窗口内等驱动）。

    - `vendor == 'auto'`：等待窗口内探测到驱动即按该手型创建；超时则 NoHands。
      不再回退到"消息包可导入"——两套包常同时安装，那种回退必然偏向 BrainCo，
      换手后会静默用错协议。
    - 显式 `brainco`/`inspire` 视为锁定，不探测也不等待。
    """
    # gripper 是 Walker S2 的夹爪协议，Dex 机型没有；误传时按无手处理，
    # 不能落进 auto 分支去等待/创建强脑手。
    if vendor in ('none', 'gripper'):
        return NoHands(node, logger)
    if vendor == 'brainco':
        # 显式指定也降级而不是抛错：手部驱动没起时上肢控制必须仍可用。
        try:
            return BrainCoHands(node, logger)
        except Exception as exc:
            logger(f'[hands] 严重：BrainCo 初始化失败，手部控制禁用：{exc}')
            return NoHands(node, logger)
    if vendor == 'inspire':
        try:
            return InspireHands(node, logger)
        except Exception as exc:
            logger(f'[hands] 严重：Inspire 初始化失败，手部控制禁用：{exc}')
            return NoHands(node, logger)

    # auto：无手机型（两套消息包都没装）直接跳过，避免无谓等待
    if not _hand_msgs_installed():
        logger('[hands] 未安装手部消息包，跳过自动探测（手部功能禁用）')
        return NoHands(node, logger)

    detected = detect_hand_vendor(node, timeout=probe_timeout,
                                  stop_event=stop_event, logger=logger)
    if detected == 'brainco':
        return BrainCoHands(node, logger)
    if detected == 'inspire':
        return InspireHands(node, logger)
    return NoHands(node, logger)
