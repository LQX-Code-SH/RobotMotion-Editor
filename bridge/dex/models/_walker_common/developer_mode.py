#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Walker 系列开发者模式控制（仅 Walker S2 / C1）。

两种模式（Thinker-IL-LAB sdk-guide.md 第 3/4 节）：
- 全身：/sys/task/developer_mode (std_srvs/SetBool)
         状态 /sys/state/walker_mode (std_msgs/Bool)
         进入后内置运控完全退出，用户接管全部关节。
- 半身：/sys/task/upper_body_sdk_mode (std_srvs/SetBool)
         状态 /sys/state/upper_body_sdk_mode (std_msgs/Bool)
         保持下半身平衡站立，仅接管上半身（导航失效）。
         注意：文档明确禁止全身/半身直接互切，必须先退出回普通模式。

真机版本差异：部分固件尚未提供半身模式服务，因此这里运行时探测；
服务不存在时前端自动隐藏对应按钮。

安全策略（桥接侧）：
- 必须在 idle（未使能、无轨迹执行、未急停）才允许切换；
- 二次确认短语由前端传入并严格校验；
- ROS service 同步阻塞，协议层须放到 executor 线程；
- 每次调用写审计日志。
"""

from __future__ import annotations

import threading
import time

SUPPORTED_MODELS = ('walker-s2', 'walker-c1')

MODES = {
    'full': {
        'label': '全身开发者模式',
        'service': '/sys/task/developer_mode',
        'state': '/sys/state/walker_mode',
        'enter_confirm': '确认进入全身开发者模式',
        'exit_confirm': '确认退出全身开发者模式',
    },
    'upper': {
        'label': '半身开发者模式',
        'service': '/sys/task/upper_body_sdk_mode',
        'state': '/sys/state/upper_body_sdk_mode',
        'enter_confirm': '确认进入半身开发者模式',
        'exit_confirm': '确认退出半身开发者模式',
    },
}


def confirm_phrase(mode, enabled):
    cfg = MODES.get(mode) or MODES['full']
    return cfg['enter_confirm'] if enabled else cfg['exit_confirm']


class _UnavailableDeveloperMode:
    """非 Walker 机型 / dry-run 的占位实现，前端据此隐藏按钮。"""

    available = False

    def describe(self):
        return {'supported': False, 'available': False, 'mode': 'normal',
                'enabled': None, 'full': {'available': False, 'enabled': None},
                'upper': {'available': False, 'enabled': None}}

    def set(self, mode, enabled, confirm=None, peer=None):
        return False, '当前机型不支持开发者模式切换'

    def shutdown(self):
        pass


class DeveloperModeController:
    """订阅模式状态并通过 ROS service 切换全身/半身开发者模式。"""

    available = True

    def __init__(self, node, logger=print):
        self.node = node
        self.log = logger
        self._lock = threading.RLock()
        self._enabled = {'full': None, 'upper': None}
        self._last_state_at = {'full': 0.0, 'upper': 0.0}
        self._clients = {}
        self._subs = {}
        self._last_call_at = 0.0
        self._setup()

    def _setup(self):
        for mode, cfg in MODES.items():
            try:
                from std_msgs.msg import Bool
                self._subs[mode] = self.node.create_subscription(
                    Bool, cfg['state'],
                    (lambda msg, m=mode: self._on_state(m, msg)), 10)
            except Exception as exc:
                self.log(f'[dev-mode] {mode} 状态订阅失败：{exc}')
            try:
                # create_client 不校验服务是否真的存在；用 service list 探测，
                # 否则旧固件无半身模式时前端会误显示按钮。
                names = list(self.node.get_service_names_and_types())
                exists = any(name == cfg['service'] for name, _types in names)
                if exists:
                    from std_srvs.srv import SetBool
                    self._clients[mode] = self.node.create_client(
                        SetBool, cfg['service'])
                else:
                    self.log(f'[dev-mode] {cfg["label"]}服务不存在，跳过')
            except Exception as exc:
                self.log(f'[dev-mode] {mode} 服务探测失败：{exc}')

    def _on_state(self, mode, msg):
        with self._lock:
            self._enabled[mode] = bool(getattr(msg, 'data', False))
            self._last_state_at[mode] = time.monotonic()

    def _current_mode(self):
        """返回 normal / full / upper / unknown。

        只要有一个已就绪的状态话题明确报 false，且没有任何模式报 true，就是
        普通模式；半身服务不存在时 upper 为 None，不能因此把全身 false 误判为
        unknown（否则前端会隐藏所有进入按钮）。
        """
        full, upper = self._enabled.get('full'), self._enabled.get('upper')
        if upper is True:
            return 'upper'
        if full is True:
            return 'full'
        if full is False or upper is False:
            return 'normal'
        return 'unknown'

    def describe(self):
        with self._lock:
            current = self._current_mode()
            details = {}
            for mode, cfg in MODES.items():
                last = self._last_state_at.get(mode, 0.0)
                details[mode] = {
                    'available': self._clients.get(mode) is not None,
                    'enabled': self._enabled.get(mode),
                    'label': cfg['label'],
                    'service': cfg['service'],
                    'stateTopic': cfg['state'],
                    'statusAgeMs': (int((time.monotonic() - last) * 1000)
                                    if last else None),
                }
            return {
                'supported': True,
                'available': any(c is not None for c in self._clients.values()),
                'mode': current,
                'enabled': self._enabled.get('full'),  # 兼容旧前端字段
                'modes': details,
            }

    def set(self, mode, enabled, confirm=None, peer=None):
        """同步调用 ROS service；返回 (ok, reason)。由调用方放到后台线程。"""
        cfg = MODES.get(mode)
        if cfg is None:
            return False, f'未知模式 {mode}'
        target = bool(enabled)
        expected = confirm_phrase(mode, target)
        if confirm != expected:
            return False, f'二次确认不匹配（需传 {expected!r}）'
        client = self._clients.get(mode)
        if client is None:
            return False, f'{cfg["label"]}服务不可用（当前固件可能不支持）'

        with self._lock:
            current = self._current_mode()
            if target and current in ('full', 'upper') and current != mode:
                return False, (f'当前处于{self._current_label(current)}，'
                               '请先退出回到普通模式，再进入另一种模式')
            if time.monotonic() - self._last_call_at < 1.0:
                return False, '操作过于频繁，请稍后再试'
            self._last_call_at = time.monotonic()

        try:
            from std_srvs.srv import SetBool
            request = SetBool.Request()
            request.data = target
            if not client.wait_for_service(timeout_sec=3.0):
                return False, f'{cfg["label"]}服务无响应'
            future = client.call_async(request)
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline and not future.done():
                time.sleep(0.02)
            if not future.done():
                future.cancel()
                return False, f'{cfg["label"]}服务调用超时'
            result = future.result()
            ok = bool(getattr(result, 'success', False))
            message = getattr(result, 'message', '') or ''
            self.log(f'[dev-mode] {cfg["label"]} {"进入" if target else "退出"}：'
                     f'{"ok" if ok else message}（来源 {peer or "unknown"}）')
            return ok, (None if ok else (message or '服务返回失败'))
        except Exception as exc:
            self.log(f'[dev-mode] 调用异常：{exc}')
            return False, f'调用失败：{exc}'

    def _current_label(self, current):
        return (MODES.get(current) or {}).get('label', current)

    def shutdown(self):
        for mode, sub in list(self._subs.items()):
            try:
                self.node.destroy_subscription(sub)
            except Exception:
                pass
        self._subs = {}
        self._clients = {}

    @staticmethod
    def is_supported(model):
        return model in SUPPORTED_MODELS
