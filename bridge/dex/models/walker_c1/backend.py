#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Walker C1 后端工厂。

⚠️ 真机待核对：启动前必须切 half_sdk 模式（scripts/deploy/walker_c1/sdk_mode.sh）。
"""

from __future__ import annotations

from models.contracts import BackendBundle


class _NoCamera:
    available = False

    def describe(self):
        return []

    def info(self, camera_id):
        return {'topic': None, 'transport': None}

    def subscribe(self, camera_id, token, fps, callback):
        return False, 'C1 相机 relay 尚未适配（阶段 3）'

    def unsubscribe(self, camera_id, token):
        pass

    def unsubscribe_token(self, token):
        pass

    def shutdown(self):
        pass


class _NoHands:
    """未装末端 / 固定夹具：不创建手部命令通道，welcome 报 type=none。"""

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


def create_backends(node, args, log=print) -> BackendBundle:
    from . import joint_map
    from models._walker_common.walker_robot import WalkerRobot
    from models._walker_common.walker_hands import WalkerHands

    robot = WalkerRobot(
        node, joint_map,
        rate_hz=args.rate,
        max_joint_speed=args.max_speed,
        release_after_s=args.release_after_s,
        logger=log,
    )
    hand = getattr(args, 'hand', 'none') or 'none'
    if hand == 'none':
        hands = _NoHands(log)
    elif hand in ('v3', 'v4'):
        hand_type = 'walker-6-mcp' if hand == 'v3' else 'walker-7-mcp'
        hands = WalkerHands(node, joint_map, log, hand_type=hand_type)
    else:
        # auto：按手状态话题是否有发布端判定，未装末端/固定夹具不创建手部通道。
        topics = []
        try:
            topics = [name for name, _types in node.get_topic_names_and_types()]
        except Exception as exc:
            log(f'[walker-c1] 手型探测跳过：{exc}')
        if '/mc/left_hand/joint_states' in topics:
            hands = WalkerHands(node, joint_map, log)
        else:
            log('[walker-c1] 未发现手状态话题，按无末端/固定夹具处理')
            hands = _NoHands(log)
    return BackendBundle(robot, hands, _NoCamera())
