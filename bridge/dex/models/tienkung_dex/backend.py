#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TienKung Dex 后端工厂。

协议层 dex_bridge.py 只调用 create_backends()，不关心机型内部实现。
"""

from __future__ import annotations

from models.contracts import BackendBundle


def create_backends(node, args, log=print) -> BackendBundle:
    from .dex_robot import DexRobot
    from .dex_hands import AUTO_DETECT_WINDOW_S, create_hands
    from .dex_camera import CameraManager

    robot = DexRobot(
        node,
        rate_hz=args.rate,
        max_joint_speed=args.max_speed,
        spd=args.spd,
        cur=args.cur,
        release_after_s=args.release_after_s,
        logger=log,
        cur_takeover_s=float(getattr(args, 'cur_takeover_s', 2.0)),
        cur_takeover_min=float(getattr(args, 'cur_takeover_min', 0.2)),
    )
    # auto 手型探测的启动等待窗口与可中断事件（SIGTERM 时立即退出等待）
    hands = create_hands(
        node, args.hand, log,
        probe_timeout=float(getattr(args, 'hand_probe_timeout', AUTO_DETECT_WINDOW_S)),
        stop_event=getattr(args, 'stop_event', None),
    )
    cameras = CameraManager(node, log)
    return BackendBundle(robot, hands, cameras)
