#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TienKung Dex 关节控制（ROS 2 话题 + ros2_bridge_msgs）。

控制通道（xhumanoid_sdk 实测）：
- 命令：/arm/cmd、/head/cmd、/waist/cmd，消息 ArmCtrl/HeadCtrl/WaistCtrl
  字段：header/mode/label/ctrl[]，ctrl[] 内 name=关节 ID，pos(rad)/spd/cur/kp/kd/tor。
  SDK 无内部定时器，必须由调用方以 20~50Hz 周期持续发布。
- 状态：/robot_state，RobotState.arm|head|waist|leg.status[]，status[].name 存关节 ID。
- 急停：/power/board/key_status（bodyctrl_msgs/PowerBoardKeyStatus，is_estop /
  is_remote_estop）。急停激活时拒绝任何下发。
- 腿部不可直控（行走运控独占），仅回读状态。

安全策略：
- 所有目标按 joint_map 限位裁剪；未映射关节直接拒绝。
- 目标值按最大角速度斜坡逼近（默认 1.2 rad/s，可配置），避免阶跃。
- 轨迹按控制周期插值；急停时冻结在当前读数。
"""

from __future__ import annotations

import math
import threading
import time

from .joint_map import (
    ALL_GROUPS,
    CONTROLLABLE_GROUPS,
    BY_GROUP_ID,
    BY_URDF,
    clamp,
)

CONTROLLABLE_ID_TO_URDF = {
    entry['sdk_id']: entry['urdf']
    for entry in BY_GROUP_ID.values()
    if entry['group'] in CONTROLLABLE_GROUPS
}

# 位置控制默认参数（沿用 SDK single_joint_control 示例）
DEFAULT_SPD = 0.3      # rad/s（驱动侧速度参数）
DEFAULT_CUR = 10.0     # A
WAIST_YAW_MIN_CUR = 40.0  # 腰部 yaw 负载大，SDK 实测 cur<40 到不了位
STATE_FRESH_S = 0.5    # 状态缓存超过该时长视为未就绪，不用于初始化命令起点
WARMUP_S = 0.8         # 使能后全量当前位姿预热时长，消耗驱动冷启动缓存
# 首次网页连接接管：cur 从真机当前保持电流递增到配置上限，避免原生 PVT → 位置模式突变。
CUR_TAKEOVER_S = 2.0
CUR_TAKEOVER_MIN = 0.2

MODE_POSITION = 0


def _status_qos(depth=10):
    """状态订阅统一 BEST_EFFORT：兼容 RELIABLE / BEST_EFFORT 两种发布端。

    真机各节点 QoS 不由桥接决定；RELIABLE 订阅遇到 BEST_EFFORT 发布端会
    表现为"话题可见、echo 有数、桥接收不到"。状态是缓存语义，丢帧无影响。
    """
    from rclpy.qos import (DurabilityPolicy, HistoryPolicy, QoSProfile,
                           ReliabilityPolicy)
    return QoSProfile(
        reliability=ReliabilityPolicy.BEST_EFFORT,
        durability=DurabilityPolicy.VOLATILE,
        history=HistoryPolicy.KEEP_LAST,
        depth=depth,
    )


class DexRobot:
    """关节组控制与状态缓存。"""

    def __init__(self, node, rate_hz=50.0, max_joint_speed=1.2,
                 spd=DEFAULT_SPD, cur=DEFAULT_CUR, release_after_s=5.0, logger=print,
                 cur_takeover_s=CUR_TAKEOVER_S, cur_takeover_min=CUR_TAKEOVER_MIN):
        self.node = node
        self.rate_hz = float(rate_hz)
        self.max_joint_speed = float(max_joint_speed)
        # 驱动侧参数：实测 spd 在位置模式下**生效**（0.3 rad/s 阶跃 0.3rad 用时 0.96s）
        self.spd = float(spd)
        self.cur = float(cur)
        # 轨迹结束/停止后静置多久自动失能（0 = 不自动释放，会一直保持）
        self.release_after_s = max(0.0, float(release_after_s or 0.0))
        self.log = logger
        self.cur_takeover_s = max(0.0, float(cur_takeover_s or 0.0))
        self.cur_takeover_min = float(cur_takeover_min)

        self.enabled = False
        self.mode = 'idle'          # idle | follow | execute
        self.estop = False
        self.estop_reason = None

        self._lock = threading.RLock()
        self._targets = {}          # urdf name -> rad (期望值)
        self._command = {}          # urdf name -> rad (斜坡输出)
        self._state = {}            # urdf name -> {position, velocity, effort}
        self._last_state_at = 0.0
        self._suppressed = set()    # 不控制的关节

        self._trajectory = None     # {frames, fps, loop, start, id, idx}
        self._traj_done = None
        self._events = []
        self._release_at = None     # 自动失能时刻（monotonic）；None = 不释放
        self._warmup_done = False   # 预热是否已执行
        self._warmup_pending = False  # 状态未就绪，等状态到齐再补预热
        self._warmup_until = 0.0    # 使能预热 burst 截止时间；0 表示非 burst
        self._warmup_targets = {}   # 使能预热期间发布的目标快照，用于判断是否仍未被用户覆盖
        # 首次网页连接的一次性 cur 接管（进程生命周期内只做一次）
        self._cur_takeover_done = False
        self._cur_takeover_pending = False
        self._cur_takeover_until = 0.0
        self._cur_takeover_start = {}  # sdk_id -> 起始电流 A

        self._pubs = {}
        self._msg_cls = {}
        self._state_sub = None
        self._estop_sub = None
        self._timer = None

        self._setup_messages()
        self._setup_io()

    # ---------- 初始化 ----------

    def _setup_messages(self):
        import importlib
        try:
            module = importlib.import_module('ros2_bridge_msgs.msg')
        except Exception as exc:  # pragma: no cover - 依赖真机环境
            raise RuntimeError(
                'ros2_bridge_msgs 不可导入，请在机器人端 source /opt/humanoid/install/setup.bash'
                f' 与 ~/xos/setup.bash（{exc}）')

        for group in CONTROLLABLE_GROUPS:
            cls = None
            for name in (f'{group.capitalize()}Ctrl', 'ArmCtrl'):
                if hasattr(module, name):
                    cls = getattr(module, name)
                    break
            if cls is None:
                raise RuntimeError(f'ros2_bridge_msgs.msg 缺少 {group} 控制消息类')
            self._msg_cls[group] = cls

        if not hasattr(module, 'RobotState'):
            raise RuntimeError('ros2_bridge_msgs.msg 缺少 RobotState')
        self._robot_state_cls = getattr(module, 'RobotState')

        if not hasattr(module, 'MotorCtrl'):
            raise RuntimeError('ros2_bridge_msgs.msg 缺少 MotorCtrl')
        self._motor_ctrl_cls = getattr(module, 'MotorCtrl')

    def _setup_io(self):
        for group in CONTROLLABLE_GROUPS:
            self._pubs[group] = self.node.create_publisher(
                self._msg_cls[group], f'/{group}/cmd', 10)
        self._state_sub = self.node.create_subscription(
            self._robot_state_cls, '/robot_state', self._on_robot_state, _status_qos())
        self._setup_estop_sub()
        period = 1.0 / self.rate_hz
        self._timer = self.node.create_timer(period, self._tick)
        self.log(f'[dex] 关节控制已就绪：{self.rate_hz:.0f}Hz，可控制组 {CONTROLLABLE_GROUPS}，'
                 f'spd={self.spd:g} rad/s，cur={self.cur:g} A')

    # ---------- 首次连接 cur 接管 ----------

    def _arm_current_snapshot_locked(self):
        """双臂 SDK ID -> 起始电流；要求全部臂关节有新鲜电流读数。"""
        if self.cur_takeover_s <= 0:
            return None
        snapshot = {}
        for (group, sdk_id), entry in BY_GROUP_ID.items():
            if group != 'arm':
                continue
            state = self._state.get(entry['urdf'])
            if not state or not math.isfinite(state.get('effort', float('nan'))):
                return None
            current = abs(float(state['effort']))
            snapshot[sdk_id] = min(self.cur, max(self.cur_takeover_min, current))
        return snapshot if len(snapshot) == 14 else None

    def _start_cur_takeover_locked(self):
        """进程生命周期内只做一次：首次网页连接时从实测电流递增到配置上限。"""
        if (self._cur_takeover_done or not self._cur_takeover_pending
                or not self.enabled or self.estop):
            return False
        snapshot = self._arm_current_snapshot_locked()
        if snapshot is None:
            return False
        self._cur_takeover_start = snapshot
        self._cur_takeover_until = time.monotonic() + self.cur_takeover_s
        self._cur_takeover_pending = False
        self._cur_takeover_done = True
        if self._warmup_until:
            self._warmup_until = max(self._warmup_until, self._cur_takeover_until)
        self.log(f'[dex] 首次连接 cur 接管 {self.cur_takeover_s:g}s：'
                 f'{len(snapshot)} 个臂关节从实测电流递增到 {self.cur:g}A')
        return True

    def _setup_estop_sub(self):
        """急停状态订阅；消息类缺失时降级为无急停守卫并告警。"""
        import importlib
        try:
            module = importlib.import_module('bodyctrl_msgs.msg')
            cls = getattr(module, 'PowerBoardKeyStatus', None)
        except Exception:
            cls = None
        if cls is None:
            self.log('[dex] 警告：未找到 bodyctrl_msgs/PowerBoardKeyStatus，急停状态无法监测')
            return
        try:
            self._estop_sub = self.node.create_subscription(
                cls, '/power/board/key_status', self._on_key_status, _status_qos())
        except Exception as exc:
            self.log(f'[dex] 警告：急停话题订阅失败：{exc}')

    # ---------- 回调 ----------

    def _on_key_status(self, msg):
        try:
            is_estop = bool(getattr(msg, 'is_estop').data)
            is_remote = bool(getattr(msg, 'is_remote_estop').data)
        except Exception:
            return
        active = is_estop or is_remote
        if active and not self.estop:
            self.log('[dex] 急停激活，停止下发')
            self._events.append({'level': 'warning', 'message': '真机急停激活'})
        self.estop = active
        self.estop_reason = 'remote' if is_remote else ('onboard' if is_estop else None)

    def _on_robot_state(self, msg):
        readings = {}
        for group in ALL_GROUPS:
            container = getattr(msg, group, None)
            statuses = getattr(container, 'status', None) if container else None
            if not statuses:
                continue
            for item in statuses:
                try:
                    sdk_id = int(getattr(item, 'name'))
                except (TypeError, ValueError):
                    continue
                entry = BY_GROUP_ID.get((group, sdk_id))
                if entry is None:
                    continue
                try:
                    position = float(getattr(item, 'pos', None))
                    # MotorStatus 实际字段是 speed/current；兼容旧 mock 的 vel/tor。
                    velocity = float(getattr(item, 'speed', getattr(item, 'vel', 0.0)) or 0.0)
                    effort = float(getattr(item, 'current', getattr(item, 'tor', 0.0)) or 0.0)
                except (TypeError, ValueError):
                    continue
                if not (math.isfinite(position) and math.isfinite(velocity)
                        and math.isfinite(effort)):
                    continue
                readings[entry['urdf']] = {
                    'position': position,
                    'velocity': velocity,
                    'effort': effort,
                }
        with self._lock:
            self._state = readings
            self._last_state_at = time.monotonic()
            if self._warmup_pending:
                self._warmup_pending = not self._start_warmup_locked(
                    hold=self.mode == 'follow')
            if self._cur_takeover_pending:
                self._start_cur_takeover_locked()

    # ---------- 自动失能（释放双臂保持） ----------

    def _schedule_release(self):
        """轨迹结束/停止后延时失能。

        使能状态下只要 ``_targets`` 非空，_tick 就会以 50Hz 无限重发同一组目标；
        轨迹播完后目标保留在末帧，表现为双臂被一直顶住（现场无法手动摆位，
        其它程序也抢不到控制权）。因此这里给一个静置超时，到点自动置为未使能。
        """
        self._release_at = (time.monotonic() + self.release_after_s
                            if self.release_after_s > 0 else None)

    def _release_if_due(self):
        """静置超时则失能；返回是否刚刚失能（调用方负责记事件/日志）。"""
        if self._release_at is None or time.monotonic() < self._release_at:
            return False
        self._release_at = None
        self.enabled = False
        self._trajectory = None
        self._targets = {}
        self.mode = 'idle'
        self._warmup_done = False
        self._warmup_pending = False
        self._warmup_until = 0.0
        self._warmup_targets = {}
        self._cur_takeover_pending = False
        self._cur_takeover_until = 0.0
        self._cur_takeover_start = {}
        return True

    # ---------- 周期控制 ----------

    def _tick(self):
        if self.estop:
            return
        with self._lock:
            self._advance_trajectory()
            if not self.enabled:
                return
            if self._release_if_due():
                self._events.append({
                    'level': 'system',
                    'message': f'轨迹结束静置 {self.release_after_s:g}s，已自动失能（释放双臂保持）',
                })
                self.log('[dex] 静置超时，自动失能：停止关节保持流')
                return

            if self._warmup_until and time.monotonic() >= self._warmup_until:
                if self.mode == 'idle' and self._targets == self._warmup_targets:
                    self._targets = {}
                self._warmup_until = 0.0
                self._warmup_targets = {}

            groups = {}
            dt = 1.0 / self.rate_hz
            max_delta = self.max_joint_speed * dt

            for name, target in self._targets.items():
                if name in self._suppressed:
                    continue
                entry = BY_URDF.get(name)
                if entry is None:
                    continue
                current = self._command.get(name)
                if current is None:
                    state = self._state.get(name)
                    current = state['position'] if state else target
                delta = target - current
                if abs(delta) <= max_delta:
                    current = target
                else:
                    current += math.copysign(max_delta, delta)
                self._command[name] = current
                groups.setdefault(entry['group'], []).append((entry['sdk_id'], current))

            for group, items in groups.items():
                self._publish_group(group, items)

    def _publish_group(self, group, items):
        pub = self._pubs.get(group)
        cls = self._msg_cls.get(group)
        if pub is None or cls is None:
            return
        msg = cls()
        msg.header.stamp = self.node.get_clock().now().to_msg()
        msg.header.frame_id = group
        msg.mode = MODE_POSITION
        msg.label = 0
        now = time.monotonic()
        takeover_alpha = 0.0
        if (self._cur_takeover_until and self.cur_takeover_s > 0
                and now < self._cur_takeover_until):
            takeover_alpha = min(1.0, (self._cur_takeover_until - now) / self.cur_takeover_s)
        ctrls = []
        for sdk_id, pos in items:
            ctrl = self._motor_ctrl_cls()
            ctrl.name = sdk_id
            ctrl.pos = float(pos)
            ctrl.spd = self.spd
            base_cur = (max(self.cur, WAIST_YAW_MIN_CUR)
                        if (group == 'waist' and sdk_id == 33) else self.cur)
            if group == 'arm' and takeover_alpha > 0:
                cur0 = self._cur_takeover_start.get(sdk_id, base_cur)
                ctrl.cur = cur0 + (base_cur - cur0) * (1.0 - takeover_alpha)
            else:
                ctrl.cur = base_cur
            ctrl.kp = 0.0
            ctrl.kd = 0.0
            ctrl.tor = 0.0
            ctrls.append(ctrl)
        msg.ctrl = ctrls
        pub.publish(msg)

    # ---------- 轨迹 ----------

    def _advance_trajectory(self):
        traj = self._trajectory
        if traj is None:
            return
        elapsed = (time.monotonic() - traj['start']) * 1000.0
        frames = traj['frames']
        if elapsed >= frames[-1]['t']:
            if traj['loop']:
                # 回到首帧重新播放：必须同时重置 idx，否则会卡在末帧永远不动
                traj['start'] = time.monotonic()
                traj['idx'] = 0
                self._targets.update(frames[0]['targets'])
                return
            self._targets.update(frames[-1]['targets'])
            traj['idx'] = len(frames)
            self._traj_done = traj['id']
            self._trajectory = None
            self.mode = 'idle'
            self._schedule_release()
            return

        # 线性插值
        idx = traj['idx']
        while idx + 1 < len(frames) and frames[idx + 1]['t'] <= elapsed:
            idx += 1
        traj['idx'] = idx
        left = frames[min(idx, len(frames) - 1)]
        right = frames[min(idx + 1, len(frames) - 1)]
        span = right['t'] - left['t']
        ratio = 0.0 if span <= 0 else (elapsed - left['t']) / span
        pose = {}
        for name, value in left['targets'].items():
            target = right['targets'].get(name, value)
            pose[name] = value + (target - value) * ratio
        self._targets.update(pose)

    # ---------- 对外 API ----------

    def enable(self):
        if self.estop:
            return False, '急停激活中，无法使能'
        with self._lock:
            if not self.enabled:
                # 失能→使能时清掉旧目标，否则会朝上次的末帧目标再走一遍（臂自己动起来）。
                self.enabled = True
                self._targets = {}
                if not self._start_warmup_locked(hold=False):
                    age = self.state_age()
                    fresh = age is not None and age <= STATE_FRESH_S
                    if not fresh:
                        self.log('[dex] 警告：真机状态未就绪，命令起点留空（首帧以目标值起步，避免零位播种）')
                    self._command = ({name: state['position'] for name, state in self._state.items()}
                                     if fresh else {})
                    self._warmup_pending = True
                # 首次网页连接触发一次 cur 接管；后续 enable 不再重复。
                if (self.cur_takeover_s > 0 and not self._cur_takeover_done
                        and not self._cur_takeover_pending):
                    self._cur_takeover_pending = True
                    self._start_cur_takeover_locked()
            self.enabled = True
            self._release_at = None
        return True, ''

    def disable(self):
        with self._lock:
            self.enabled = False
            self._trajectory = None
            self._targets = {}
            self.mode = 'idle'
            self._release_at = None
            self._warmup_done = False
            self._warmup_pending = False
            self._warmup_until = 0.0
            self._warmup_targets = {}
            self._cur_takeover_pending = False
            self._cur_takeover_until = 0.0
            self._cur_takeover_start = {}
        return True, ''

    def set_mode(self, mode):
        if mode not in ('idle', 'follow', 'execute'):
            return False, f'不支持的模式 {mode}'
        with self._lock:
            was_follow = self.mode == 'follow'
            if mode != 'execute':
                self._trajectory = None
            self.mode = mode
            # 显式切模式视为有新意图，取消待执行的静置失能
            self._release_at = None
            if (mode == 'follow' and not was_follow and not self._warmup_done
                    and not self._targets and self.enabled and not self.estop):
                self._warmup_pending = not self._start_follow_warmup_locked()
        return True, ''

    def set_joint_targets(self, targets):
        """targets: {urdf_name: rad}；leg 与未映射关节拒绝。"""
        if self.estop:
            return {'accepted': False, 'reason': '急停激活中'}
        if not self.enabled:
            return {'accepted': False, 'reason': '未使能'}

        applied = {}
        rejected = {}
        for name, value in (targets or {}).items():
            entry = BY_URDF.get(name)
            if entry is None:
                rejected[name] = '未知关节'
                continue
            if entry['group'] not in CONTROLLABLE_GROUPS:
                rejected[name] = '腿部由运控独占'
                continue
            clamped = clamp(name, value)
            if clamped is None:
                rejected[name] = '无效数值'
                continue
            applied[name] = clamped

        if not applied:
            reason = '没有可下发的关节' if not rejected else \
                f'全部关节被拒绝（示例：{next(iter(rejected.items()))}）'
            return {'accepted': False, 'reason': reason, 'rejected': rejected}

        with self._lock:
            self._targets.update(applied)
            self._warmup_done = True
            self._warmup_pending = False
            self._warmup_until = 0.0
            self._warmup_targets = {}
            self._release_at = None
        result = {'accepted': True, 'applied': applied}
        if rejected:
            result['rejected'] = rejected
        return result

    def start_trajectory(self, trajectory_id, frames, fps=30, loop=False):
        if self.estop:
            return {'accepted': False, 'reason': '急停激活中'}
        if not self.enabled:
            return {'accepted': False, 'reason': '未使能'}
        if not frames:
            return {'accepted': False, 'reason': '轨迹为空'}

        normalized = []
        for frame in frames:
            targets = {}
            for name, value in (frame.get('targets') or {}).items():
                entry = BY_URDF.get(name)
                if entry is None or entry['group'] not in CONTROLLABLE_GROUPS:
                    continue
                clamped = clamp(name, value)
                if clamped is not None:
                    targets[name] = clamped
            if targets:
                normalized.append({'t': float(frame.get('t', 0.0)), 'targets': targets})

        if not normalized:
            return {'accepted': False, 'reason': '轨迹中没有可下发关节'}

        normalized.sort(key=lambda item: item['t'])
        with self._lock:
            self._trajectory = {
                'id': trajectory_id,
                'frames': normalized,
                'loop': bool(loop),
                'start': time.monotonic(),
                'idx': 0,
            }
            self.mode = 'execute'
            self._warmup_done = True
            self._warmup_pending = False
            self._warmup_until = 0.0
            self._warmup_targets = {}
            self._release_at = None
        return {
            'accepted': True,
            'frameCount': len(normalized),
            'durationMs': normalized[-1]['t'],
        }

    def stop(self):
        with self._lock:
            self._trajectory = None
            # 冻结在最后命令值（相当于僵停保持），静置后仍会自动失能
            self._targets = dict(self._command)
            self.mode = 'idle'
            self._schedule_release()
        return True

    def emergency_stop(self):
        with self._lock:
            self.enabled = False
            self._trajectory = None
            self._targets = {name: state['position'] for name, state in self._state.items()}
            self._command = dict(self._targets)
            self.mode = 'idle'
            self._release_at = None
            self._warmup_done = False
            self._warmup_pending = False
            self._warmup_until = 0.0
            self._warmup_targets = {}
            self._cur_takeover_pending = False
            self._cur_takeover_until = 0.0
            self._cur_takeover_start = {}
            self.estop = True
            self.estop_reason = 'software'
        self._events.append({'level': 'warning', 'message': '软件急停：已停止下发'})
        return True

    def _fresh_state_snapshot(self):
        """全部可控关节都有新鲜读数时返回 {urdf: rad}，否则返回 None。"""
        age = self.state_age()
        if age is None or not math.isfinite(age) or age > STATE_FRESH_S:
            return None
        snapshot = {}
        for urdf in CONTROLLABLE_ID_TO_URDF.values():
            state = self._state.get(urdf)
            if not state or not math.isfinite(state.get('position', float('nan'))):
                return None
            snapshot[urdf] = state['position']
        return snapshot

    def _start_warmup_locked(self, hold=False):
        """用当前实测位姿播种全量目标，在用户操作前消耗驱动冷启动缓存。

        hold=True（follow）：一直保持到用户目标到达；
        hold=False（enable）：只发 WARMUP_S 秒后释放，避免连接就被长期接管。
        """
        if (self._warmup_done or self._targets or self._trajectory
                or not self.enabled or self.estop):
            return False
        snapshot = self._fresh_state_snapshot()
        if snapshot is None:
            return False
        self._targets = dict(snapshot)
        self._command = dict(snapshot)
        self._warmup_done = True
        self._warmup_pending = False
        if hold:
            self._warmup_until = 0.0
            self._warmup_targets = {}
            self.log(f'[dex] 已按当前实测位姿预热 {len(snapshot)} 个关节（follow）')
        else:
            self._warmup_until = time.monotonic() + WARMUP_S
            self._warmup_targets = dict(snapshot)
            self.log(f'[dex] 已按当前实测位姿预热 {len(snapshot)} 个关节（{WARMUP_S:g}s）')
        return True

    def _start_follow_warmup_locked(self):
        return self._start_warmup_locked(hold=True)

    def get_joint_states(self):
        with self._lock:
            return dict(self._state)

    def snapshot_targets(self):
        """当前原始目标（rad，未经过斜坡），调试跟踪误差用。"""
        with self._lock:
            return dict(self._targets)

    def state_age(self):
        with self._lock:
            return None if self._last_state_at == 0 else time.monotonic() - self._last_state_at

    def take_trajectory_done(self):
        with self._lock:
            done = self._traj_done
            self._traj_done = None
            return done

    def drain_events(self):
        with self._lock:
            events = self._events
            self._events = []
            return events

    def trajectory_progress(self):
        with self._lock:
            traj = self._trajectory
            if traj is None:
                return None
            return {
                'id': traj['id'],
                'frameIndex': traj['idx'],
                'frameCount': len(traj['frames']),
            }

    def shutdown(self):
        """停止保持并释放 ROS timer/订阅/发布器，供协议层退出时调用。"""
        self.disable()
        with self._lock:
            self._command = {}
            self._state = {}

            timer = self._timer
            self._timer = None
            if timer is not None:
                destroy_timer = getattr(self.node, 'destroy_timer', None)
                if callable(destroy_timer):
                    try:
                        destroy_timer(timer)
                    except Exception as exc:
                        self.log(f'[dex] 警告：销毁定时器失败（{exc}）')
                elif hasattr(timer, 'cancel'):
                    timer.cancel()

            for attr in ('_state_sub', '_estop_sub'):
                sub = getattr(self, attr, None)
                setattr(self, attr, None)
                if sub is None:
                    continue
                destroy_sub = getattr(self.node, 'destroy_subscription', None)
                if callable(destroy_sub):
                    try:
                        destroy_sub(sub)
                    except Exception as exc:
                        self.log(f'[dex] 警告：销毁订阅失败（{exc}）')

            publishers = list(self._pubs.values())
            self._pubs.clear()
            self._msg_cls.clear()
            destroy_pub = getattr(self.node, 'destroy_publisher', None)
            if callable(destroy_pub):
                for pub in publishers:
                    try:
                        destroy_pub(pub)
                    except Exception as exc:
                        self.log(f'[dex] 警告：销毁发布器失败（{exc}）')
