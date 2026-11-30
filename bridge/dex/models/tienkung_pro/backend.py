#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TienKung Pro 后端工厂。"""

from __future__ import annotations

from models.contracts import BackendBundle


def create_backends(node, args, log=print) -> BackendBundle:
    from .pro_robot import ProRobot
    from .pro_hands import create_hands
    from .pro_camera import ProCameraManager

    robot = ProRobot(
        node,
        rate_hz=args.rate,
        max_joint_speed=args.max_speed,
        # 厂商文档 8.6.2：spd 单位 rad/s；配置里 BRIDGE_SPD 即 rad/s。
        spd=args.spd,
        cur=args.cur,
        release_after_s=args.release_after_s,
        logger=log,
    )
    hands = create_hands(node, args.hand, log)
    cameras = ProCameraManager(node, log)
    return BackendBundle(robot, hands, cameras)
