#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TienKung Pro 关节控制（bodyctrl_msgs / CmdSetMotorPosition）。

接口与 DexRobot 对齐（供 dex_bridge.py 协议层直接调用）：
  enable / disable / set_mode / set_joint_targets / start_trajectory /
  stop / emergency_stop / get_joint_states / snapshot_targets /
  drain_events / take_trajectory_done / trajectory_progress

周期任务与 DexRobot 同构：SDK 要求 20~50Hz 持续发布位置目标；
轨迹按控制周期插值推进，结束/停止后按 release_after_s 自动失能。

真机核对（2026-11-26：Ubuntu 22.04 / Humble / ROS_DOMAIN_ID=0）：
- 命令 /{group}/cmd_pos（CmdSetMotorPosition，cmds[] 内 name/pos/spd/cur，
  pos=rad、spd=rad/s、cur=A）；状态 /{group}/status（MotorStatusMsg）。
- MotorStatusMsg.status[] 实际字段是 name/pos/speed/current/temperature/error：
  不是 spd/cur，旧代码读 spd/cur 导致速度与力矩恒为 0；温度/错误码也要上报。
- 厂商文档 8.6 明确：运控服务（proc_manager/rl_control）运行时腰部关节优先受
  运控控制，位置话题不生效；需停用运控并只启 body_control 才能测腰部控制。
- 急停 /power/board/key_status（PowerBoardKeyStatus）的 is_estop /
  is_remote_estop 均为 std_msgs/Bool，需订阅并在激活时拒绝下发。
- 实测电机 ID：头 1/2/3、臂 11~17/21~27、腰 31，与 joint_map 一致。
"""

from __future__ import annotations

import math
import threading
import time

from .joint_map import (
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

DEFAULT_SPD = 0.2   # rad/s（厂商文档 8.6.2），真机需标定
DEFAULT_CUR = 5.0   # A
STATE_FRESH_S = 0.5  # 状态缓存超过该时长视为未就绪，不用于初始化命令起点
WARMUP_S = 0.8       # 使能后全量当前位姿预热时长，消耗驱动冷启动缓存


class ProRobot:
    """Pro 关节控制与状态缓存。轨迹/斜坡/发布逻辑与 DexRobot 同构。"""

    def __init__(self, node, rate_hz=50.0, max_joint_speed=1.2,
                 spd=DEFAULT_SPD, cur=DEFAULT_CUR, release_after_s=5.0, logger=print):
        self.node = node
        self.rate_hz = float(rate_hz)
        self.max_joint_speed = float(max_joint_speed)
        self.spd = float(spd)
        self.cur = float(cur)
        self.release_after_s = max(0.0, float(release_after_s or 0.0))
        self.log = logger

        self.enabled = False
        self.mode = 'idle'      # idle | follow | execute
        self.estop = False
        self.estop_reason = None

        self._lock = threading.RLock()
        self._targets = {}
        self._command = {}
        self._state = {}
        self._last_state_at = 0.0
        self._trajectory = None
        self._traj_done = None
        self._events = []
        self._release_at = None
        self._warmup_done = False
        self._warmup_pending = False
        self._warmup_until = 0.0
        self._warmup_targets = {}

        self._pubs = {}
        self._state_subs = []
        self._estop_sub = None
        self._timer = None

        self._setup_messages()
        self._setup_io()

    # ---------- 初始化 ----------
    def _setup_messages(self):
        import importlib
        try:
            msgs = importlib.import_module('bodyctrl_msgs.msg')
            self._cmd_cls = msgs.CmdSetMotorPosition
            self._cmd_item_cls = msgs.SetMotorPosition
            self._status_cls = msgs.MotorStatusMsg
        except Exception as exc:
            raise RuntimeError(
                'bodyctrl_msgs 不可导入，请 source Pro 的 ROS2 工作空间'
                f'（{exc}）')

    def _setup_io(self):
        for group in CONTROLLABLE_GROUPS:
            topic = f'/{group}/cmd_pos'
            self._pubs[group] = self.node.create_publisher(
                self._cmd_cls, topic, 10)
            status_topic = f'/{group}/status'
            self._state_subs.append(self.node.create_subscription(
                self._status_cls, status_topic,
                lambda msg, g=group: self._on_status(g, msg), 10))
        self._setup_estop_sub()
        period = 1.0 / self.rate_hz
        self._timer = self.node.create_timer(period, self._tick_safe)
        self.log(f'[pro] 已订阅 {len(self._state_subs)} 路状态，'
                 f'发布 {len(self._pubs)} 路命令（{self.rate_hz:g}Hz，'
                 f'spd={self.spd:g} rad/s，cur={self.cur:g} A）')

    def _setup_estop_sub(self):
        """订阅真机急停；消息类缺失时降级为无硬件急停守卫并告警。"""
        import importlib
        try:
            cls = importlib.import_module(
                'bodyctrl_msgs.msg').PowerBoardKeyStatus
        except Exception as exc:
            self.log(f'[pro] 警告：PowerBoardKeyStatus 不可用，硬件急停未监测（{exc}）')
            return
        try:
            self._estop_sub = self.node.create_subscription(
                cls, '/power/board/key_status', self._on_key_status, 10)
        except Exception as exc:
            self.log(f'[pro] 警告：急停话题订阅失败：{exc}')

    def _on_key_status(self, msg):
        try:
            onboard = bool(msg.is_estop.data)
            remote = bool(msg.is_remote_estop.data)
        except Exception:
            return
        active = onboard or remote
        if active and not self.estop:
            self.log('[pro] 真机急停激活，停止下发')
            self._events.append({'level': 'warning', 'message': '真机急停激活'})
        self.estop = active
        self.estop_reason = 'remote' if remote else ('onboard' if onboard else None)

    def _on_status(self, group, msg):
        readings = {}
        for item in (getattr(msg, 'status', None) or []):
            sid = int(getattr(item, 'name', -1))
            entry = BY_GROUP_ID.get((group, sid))
            if not entry:
                continue
            # 真机 MotorStatusMsg 字段为 speed/current；保留旧字段名兼容仿真包。
            try:
                position = float(getattr(item, 'pos', None))
                velocity = float(getattr(item, 'speed',
                                         getattr(item, 'spd', 0.0)) or 0.0)
                effort = float(getattr(item, 'current',
                                       getattr(item, 'cur', 0.0)) or 0.0)
                temperature = float(getattr(item, 'temperature', 0.0) or 0.0)
                error = int(getattr(item, 'error', 0) or 0)
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(position) and math.isfinite(velocity)
                    and math.isfinite(effort) and math.isfinite(temperature)):
                continue
            readings[entry['urdf']] = {
                'position': position,
                'velocity': velocity,
                'effort': effort,
                'temperature': temperature,
                'error': error,
            }
        with self._lock:
            self._state.update(readings)
            self._last_state_at = time.monotonic()
            if self._warmup_pending:
                self._warmup_pending = not self._start_warmup_locked(
                    hold=self.mode == 'follow')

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
        self._warmup_done = False
        self._warmup_pending = False
        self._warmup_until = 0.0
        self._warmup_targets = {}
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
    def _tick_safe(self):
        """定时器回调必须吞掉异常：一次字段错误就杀掉整个 ROS 执行器。"""
        try:
            self._tick()
        except Exception as exc:
            self.log(f'[pro] 控制回调异常，已软件急停：{type(exc).__name__}: {exc}')
            with self._lock:
                self.estop = True
                self.estop_reason = 'software'
                self.enabled = False
                self._trajectory = None
                self._events.append({
                    'level': 'warning',
                    'message': f'控制回调异常，已软件急停：{exc}',
                })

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
                self.log('[pro] 静置超时，自动失能：停止关节保持流')
                return

            if self._warmup_until and time.monotonic() >= self._warmup_until:
                if self.mode == 'idle' and self._targets == self._warmup_targets:
                    self._targets.clear()
                self._warmup_until = 0.0
                self._warmup_targets = {}

            groups = {}
            dt = 1.0 / self.rate_hz
            max_delta = self.max_joint_speed * dt
            for name, target in self._targets.items():
                entry = BY_URDF.get(name)
                if entry is None or entry['group'] not in CONTROLLABLE_GROUPS:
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
        if pub is None or not items:
            return
        # 真机 CmdSetMotorPosition 是 cmds[] 数组，每项 SetMotorPosition；
        # 不是 name/pos/spd/cur 并行数组（旧实现会抛 AttributeError 并杀掉执行器）。
        msg = self._cmd_cls()
        msg.header.stamp = self.node.get_clock().now().to_msg()
        for sdk_id, pos in items:
            item = self._cmd_item_cls()
            item.name = int(sdk_id)
            item.pos = float(pos)
            item.spd = float(self.spd)
            item.cur = float(self.cur)
            msg.cmds.append(item)
        pub.publish(msg)

    # ---------- 对外接口（与 DexRobot 对齐）----------
    def enable(self):
        with self._lock:
            if self.estop:
                return False, '急停激活中'
            if not self.enabled:
                # 从当前实测位置起步，避免使能瞬间朝上次目标/零位跳变。
                self.enabled = True
                self._targets.clear()
                if not self._start_warmup_locked(hold=False):
                    age = self.state_age()
                    fresh = age is not None and math.isfinite(age) and age <= STATE_FRESH_S
                    if not fresh:
                        self.log('[pro] 警告：真机状态未就绪，命令起点留空（首帧以目标值起步，避免零位播种）')
                    self._command = ({name: state['position']
                                      for name, state in self._state.items()}
                                     if fresh else {})
                    self._warmup_pending = True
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
            self._warmup_done = False
            self._warmup_pending = False
            self._warmup_until = 0.0
            self._warmup_targets = {}
        return True

    def set_mode(self, mode):
        if mode not in ('idle', 'follow', 'execute'):
            return False, f'不支持的模式 {mode}'
        with self._lock:
            was_follow = self.mode == 'follow'
            if mode != 'execute':
                self._trajectory = None
            self.mode = mode
            self._release_at = None
            if (mode == 'follow' and not was_follow and not self._warmup_done
                    and not self._targets and self.enabled and not self.estop):
                self._warmup_pending = not self._start_follow_warmup_locked()
        return True, None

    def set_joint_targets(self, targets):
        if self.estop:
            return {'accepted': 0, 'reason': '急停激活中'}
        if not self.enabled:
            return {'accepted': 0, 'reason': '未使能'}
        accepted = 0
        with self._lock:
            for name, value in (targets or {}).items():
                if name not in BY_URDF:
                    continue
                # 仅可控组可下发；腿由运控独占
                if BY_URDF[name]['group'] not in CONTROLLABLE_GROUPS:
                    continue
                self._targets[name] = clamp(name, float(value))
                accepted += 1
            if accepted:
                self._warmup_done = True
                self._warmup_pending = False
                self._warmup_until = 0.0
                self._warmup_targets = {}
            self._release_at = None
        self._tick()
        return {'accepted': accepted}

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
                targets[name] = clamp(name, float(value))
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
            self._warmup_done = True
            self._warmup_pending = False
            self._warmup_until = 0.0
            self._warmup_targets = {}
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
            self._warmup_done = False
            self._warmup_pending = False
            self._warmup_until = 0.0
            self._warmup_targets = {}
        self.log('[pro] 急停已触发')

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
        """用当前实测位姿播种全量目标，在用户操作前消耗驱动冷启动缓存。"""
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
            self.log(f'[pro] 已按当前实测位姿预热 {len(snapshot)} 个关节（follow）')
        else:
            self._warmup_until = time.monotonic() + WARMUP_S
            self._warmup_targets = dict(snapshot)
            self.log(f'[pro] 已按当前实测位姿预热 {len(snapshot)} 个关节（{WARMUP_S:g}s）')
        return True

    def _start_follow_warmup_locked(self):
        return self._start_warmup_locked(hold=True)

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
        self._pubs.clear()
        for sub in self._state_subs:
            try:
                self.node.destroy_subscription(sub)
            except Exception:
                pass
        self._state_subs.clear()
        if self._estop_sub is not None:
            try:
                self.node.destroy_subscription(self._estop_sub)
            except Exception:
                pass
            self._estop_sub = None
