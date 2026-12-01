#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Walker 家族关节控制（mc_task_msgs / RobotCommand + JointCmd）。

按关节名寻址（control_mode=2 位置模式），非 ID 数值控制。
周期任务与 DexRobot/ProRobot 同构：按 --rate 持续发布目标、轨迹按控制周期
插值推进，结束/停止后按 release_after_s 自动失能。

⚠️ 真机待核对项：
- control_mode 数值（SDK 文档 MODE_POSITION=2）
- 末帧保持语义：C1 末帧只发一次由运控保持，S2 bridge 内部 300Hz 轨迹推进
- C1 必须 half_sdk 模式才接收 ROS 指令
"""

from __future__ import annotations

import math
import threading
import time

MODE_POSITION = 2


class WalkerRobot:
    """通用 Walker 关节控制与状态缓存，接口与 DexRobot 对齐。"""

    def __init__(self, node, joint_map, rate_hz=50.0, max_joint_speed=1.2,
                 release_after_s=5.0, logger=print, topic_cmd='/mc/sdk/robot_command',
                 topic_state='/mc/sdk/robot_state'):
        self.node = node
        self.jm = joint_map
        self.rate_hz = float(rate_hz)
        self.max_joint_speed = float(max_joint_speed)
        self.release_after_s = max(0.0, float(release_after_s or 0.0))
        self.log = logger
        self.topic_cmd = topic_cmd
        self.topic_state = topic_state

        self.enabled = False
        self.mode = 'idle'
        self.estop = False
        # 实例级可控组：随开发者模式切换。默认只开放模块声明的上肢组；
        # full 模式下会由 DexBridge 扩展为含 leg 的全身组，normal 模式下清空。
        self.controllable_groups = tuple(getattr(joint_map, 'CONTROLLABLE_GROUPS', ()))

        self._lock = threading.RLock()
        self._targets = {}
        self._command = {}
        self._state = {}
        self._last_state_at = 0.0
        self._trajectory = None
        self._traj_done = None
        self._events = []
        self._release_at = None
        self._pub = None
        self._sub = None
        self._timer = None

        self._setup_io()

    def _setup_io(self):
        try:
            from mc_task_msgs.msg import RobotCommand
            from mc_state_msgs.msg import RobotState
        except Exception as exc:
            raise RuntimeError(f'Walker 消息包不可导入（{exc}）')
        self._cmd_cls = RobotCommand
        # 真机 RobotState 发布端为 BEST_EFFORT/VOLATILE；BEST_EFFORT 订阅兼容
        # RELIABLE 与 BEST_EFFORT 发布端，反向不成立（Thinker-IL-LAB 实测坑）。
        try:
            from rclpy.qos import (DurabilityPolicy, HistoryPolicy,
                                   QoSProfile, ReliabilityPolicy)
            best_effort = getattr(ReliabilityPolicy, 'BEST_EFFORT', None)
            reliable = getattr(ReliabilityPolicy, 'RELIABLE', None)
            keep_last = getattr(HistoryPolicy, 'KEEP_LAST', None)
            volatile = getattr(DurabilityPolicy, 'VOLATILE', None)
            if None in (best_effort, reliable, keep_last, volatile):
                qos_sub, qos_pub = 10, 10
            else:
                qos_sub = QoSProfile(
                    reliability=best_effort, history=keep_last,
                    depth=10, durability=volatile,
                )
                qos_pub = QoSProfile(
                    reliability=reliable, history=keep_last,
                    depth=5, durability=volatile,
                )
        except ImportError:
            qos_sub, qos_pub = 10, 10
        self._pub = self.node.create_publisher(RobotCommand, self.topic_cmd, qos_pub)
        self._sub = self.node.create_subscription(
            RobotState, self.topic_state, self._on_state, qos_sub)
        period = 1.0 / self.rate_hz
        self._timer = self.node.create_timer(period, self._tick)
        self.log(f'[walker] 命令 {self.topic_cmd} / 状态 {self.topic_state}'
                 f'（{self.rate_hz:g}Hz）')

    def _on_state(self, msg):
        # RobotState.joint_states 是单个 sensor_msgs/JointState（并行数组），
        # 不是 JointState 列表。按 name → index 重排到本机型 URDF 关节名。
        js = getattr(msg, 'joint_states', None)
        names = list(getattr(js, 'name', []) or [])
        positions = list(getattr(js, 'position', []) or [])
        velocities = list(getattr(js, 'velocity', []) or [])
        efforts = list(getattr(js, 'effort', []) or [])
        name_to_idx = {n: i for i, n in enumerate(names)}

        def _at(seq, idx):
            return float(seq[idx]) if idx < len(seq) else 0.0

        # 踝关节并联换算：SDK 报 inside/outside driver，URDF 用 pitch/roll。
        # 先算出 (side, pitch, roll)，再按 URDF 名回填 readings。
        ankle_urdf = {}
        ankle_from = getattr(self.jm, 'ankle_from_drivers', None)
        if ankle_from is not None:
            for side, pair in self.jm.ANKLE_LINKAGE.items():
                i_idx = name_to_idx.get(pair['inside'])
                o_idx = name_to_idx.get(pair['outside'])
                if i_idx is None or o_idx is None:
                    continue
                pitch, roll = ankle_from(_at(positions, i_idx), _at(positions, o_idx), side)
                ankle_urdf[pair['pitch']] = pitch
                ankle_urdf[pair['roll']] = roll

        readings = {}
        missing = []
        for urdf_name in self.jm.BY_URDF:
            if urdf_name in ankle_urdf:
                # 踝关节用并联换算后的 pitch/roll；driver 原始角不作为位置上报。
                readings[urdf_name] = {
                    'position': ankle_urdf[urdf_name],
                    'velocity': 0.0,
                    'effort': 0.0,
                }
                continue
            idx = name_to_idx.get(urdf_name)
            if idx is None:
                # 容忍 SDK 名与 URDF 名不同（如 C1 elbow_pitch/elbow_roll）
                sdk_name = self.jm.BY_URDF[urdf_name].get('sdk_name')
                idx = name_to_idx.get(sdk_name) if sdk_name else None
            if idx is None:
                missing.append(urdf_name)
                continue
            readings[urdf_name] = {
                'position': _at(positions, idx),
                'velocity': _at(velocities, idx),
                'effort': _at(efforts, idx),
            }
        with self._lock:
            if readings:
                self._state.update(readings)
                self._last_state_at = time.monotonic()
                if missing and not getattr(self, '_warned_missing_joints', False):
                    self._warned_missing_joints = True
                    self._events.append({
                        'level': 'warning',
                        'message': f'RobotState 缺少 {len(missing)} 个关节，已忽略：{missing[:5]}',
                    })

    def _publish(self, targets):
        """下发一帧关节目标（JointCmd.name = URDF 关节名）。"""
        if self._pub is None or not targets:
            return
        from mc_task_msgs.msg import JointCmd
        msg = self._cmd_cls()
        # SDK 侧校验指令时间戳：stamp 为空时命令会被静默丢弃（真机微动实测）。
        try:
            msg.header.stamp = self.node.get_clock().now().to_msg()
        except Exception:
            pass
        msg.header.frame_id = ''
        # 踝关节需成对换算：pitch/roll → inside/outside driver。
        # 先收集本帧的踝关节目标，普通关节直接生成命令。
        ankle_targets = {}
        ankle_to = getattr(self.jm, 'ankle_to_drivers', None)
        for name, value in targets.items():
            entry = self.jm.BY_URDF.get(name)
            if not entry or entry['group'] not in self.controllable_groups:
                continue
            side = self.jm.ankle_side_for_urdf(name) if ankle_to is not None else None
            if side is not None:
                ankle_targets.setdefault(side, {})[name] = float(value)
                continue
            cmd = JointCmd()
            cmd.name = entry.get('sdk_name') or name
            cmd.control_mode = MODE_POSITION
            cmd.position = self.jm.clamp(name, float(value))
            msg.joint_cmd.append(cmd)
        for side, pair in getattr(self.jm, 'ANKLE_LINKAGE', {}).items():
            vals = ankle_targets.get(side)
            if not vals or pair['pitch'] not in vals or pair['roll'] not in vals:
                continue
            pitch = self.jm.clamp(pair['pitch'], vals[pair['pitch']])
            roll = self.jm.clamp(pair['roll'], vals[pair['roll']])
            inside, outside = ankle_to(pitch, roll, side)
            for sdk_name, value in ((pair['inside'], inside), (pair['outside'], outside)):
                cmd = JointCmd()
                cmd.name = sdk_name
                cmd.control_mode = MODE_POSITION
                cmd.position = value
                msg.joint_cmd.append(cmd)
        self._pub.publish(msg)

    # ---------- 自动失能与轨迹 ----------
    def _schedule_release(self):
        self._release_at = (time.monotonic() + self.release_after_s
                            if self.release_after_s > 0 else None)

    def _release_if_due(self):
        if self._release_at is None or time.monotonic() < self._release_at:
            return False
        self._release_at = None
        self.enabled = False
        self._trajectory = None
        self._targets = {}
        self._command = {}
        self.mode = 'idle'
        return True

    def _advance_trajectory(self):
        traj = self._trajectory
        if traj is None:
            return
        frames = traj['frames']
        if not frames:
            self._trajectory = None
            return

        elapsed = (time.monotonic() - traj['start']) * 1000.0
        if elapsed >= frames[-1]['t']:
            if traj['loop']:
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
                    'message': f'轨迹结束静置 {self.release_after_s:g}s，已自动失能',
                })
                self.log('[walker] 静置超时，自动失能：停止关节保持流')
                return

            dt = 1.0 / self.rate_hz
            max_delta = self.max_joint_speed * dt
            ramped = {}
            for name, target in self._targets.items():
                entry = self.jm.BY_URDF.get(name)
                if entry is None or entry['group'] not in self.controllable_groups:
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
                ramped[name] = current
            self._publish(ramped)

    # ---------- 对外接口 ----------
    def set_controllable_groups(self, groups):
        """设置当前开发者模式允许的关节组；切换时清空未完成的 targets。"""
        normalized = tuple(groups or ())
        with self._lock:
            if normalized != self.controllable_groups:
                self.controllable_groups = normalized
                # 移除不再可控的目标，避免退出 full 后残留腿目标继续下发
                for name in list(self._targets):
                    entry = self.jm.BY_URDF.get(name)
                    if entry is None or entry['group'] not in normalized:
                        self._targets.pop(name, None)
                        self._command.pop(name, None)
        return normalized

    def enable(self):
        with self._lock:
            if self.estop:
                return False, '急停激活中'
            if not self.enabled:
                self._targets = {}
                self._command = {}
            self.enabled = True
            self._release_at = None
        return True, None

    def disable(self):
        with self._lock:
            self.enabled = False
            self._targets.clear()
            self._command.clear()
            self._trajectory = None
            self.mode = 'idle'
            self._release_at = None
        return True

    def set_mode(self, mode):
        if mode not in ('idle', 'follow', 'execute'):
            return False, f'不支持的模式 {mode}'
        with self._lock:
            if mode != 'execute':
                self._trajectory = None
            self.mode = mode
            self._release_at = None
        return True, None

    def set_joint_targets(self, targets):
        if not self.enabled:
            return {'accepted': 0, 'reason': '未使能'}
        accepted = 0
        with self._lock:
            for name, value in (targets or {}).items():
                entry = self.jm.BY_URDF.get(name)
                if not entry or entry['group'] not in self.controllable_groups:
                    continue
                self._targets[name] = self.jm.clamp(name, float(value))
                accepted += 1
            self._release_at = None
            self._tick()
        return {'accepted': accepted}

    def start_trajectory(self, trajectory_id, frames, fps=30, loop=False):
        if not self.enabled:
            return {'accepted': False, 'reason': '未使能'}
        if not frames:
            return {'accepted': False, 'reason': '轨迹为空'}

        normalized = []
        for frame in frames:
            targets = {}
            for name, value in (frame.get('targets') or {}).items():
                entry = self.jm.BY_URDF.get(name)
                if entry is None or entry['group'] not in self.controllable_groups:
                    continue
                targets[name] = self.jm.clamp(name, float(value))
            if targets:
                normalized.append({'t': float(frame.get('t', 0.0)), 'targets': targets})
        if not normalized:
            return {'accepted': False, 'reason': '轨迹中没有可下发关节'}
        normalized.sort(key=lambda item: item['t'])

        with self._lock:
            self._trajectory = {
                'id': trajectory_id, 'frames': normalized, 'fps': fps,
                'loop': bool(loop), 'idx': 0, 'start': time.monotonic(),
            }
            self._traj_done = None
            self.mode = 'execute'
            self._release_at = None
            self._tick()
        return {'accepted': True}

    def stop(self):
        with self._lock:
            self._trajectory = None
            self.mode = 'idle'
            self._schedule_release()
        return True

    def emergency_stop(self):
        with self._lock:
            self.estop = True
            self.enabled = False
            self._trajectory = None
            self._release_at = None
        self.log('[walker] 急停已触发')

    def get_joint_states(self):
        with self._lock:
            return dict(self._state)

    def snapshot_targets(self):
        with self._lock:
            return dict(self._command)

    def state_age(self):
        with self._lock:
            return time.monotonic() - self._last_state_at if self._last_state_at else float('inf')

    def take_trajectory_done(self):
        with self._lock:
            done = self._traj_done
            self._traj_done = None
            return done

    def drain_events(self):
        with self._lock:
            events = list(self._events)
            self._events.clear()
            return events

    def trajectory_progress(self):
        traj = self._trajectory
        if not traj:
            return None
        return {'id': traj['id'], 'frameIndex': traj['idx'],
                'frameCount': len(traj['frames'])}

    def shutdown(self):
        self.disable()
        if self._timer is not None and hasattr(self._timer, 'cancel'):
            self._timer.cancel()
        self._timer = None
        self._pub = None
        self._sub = None
