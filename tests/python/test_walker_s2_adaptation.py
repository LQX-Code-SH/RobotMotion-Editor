"""Walker S2 真机适配离线验证。

覆盖：状态按名重排、肘关节名、手按名寻址/V3-V4 通道、PGC GripCmd 字段、
相机清单。用 fake ROS 消息在离线环境跑，不依赖真机。
"""

from __future__ import annotations

import importlib
import sys
import types
import unittest
from pathlib import Path
from unittest import mock
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
DEX_DIR = ROOT / 'bridge' / 'dex'
if str(DEX_DIR) not in sys.path:
    sys.path.insert(0, str(DEX_DIR))


class FakeMsg:
    def __init__(self):
        self.header = SimpleNamespace(stamp=None, frame_id=None)
        self.joint_cmd = []
        self.names = []
        self.position = []
        self.mode = []
        self.init = 0
        self.stop = 0
        self.reset = 0
        self.homing = 0
        self.pos = 0.0
        self.vel = 0.0
        self.force = 0.0
        self.cur = 0.0


class FakePub:
    def __init__(self):
        self.messages = []

    def publish(self, msg):
        self.messages.append(msg)


class FakeNode:
    def __init__(self):
        self.publishers = []
        self.subscriptions = []
        self.timers = []
        self.publisher_counts = {}

    def count_publishers(self, topic):
        return self.publisher_counts.get(topic, 0)

    def create_publisher(self, msg_cls, topic, qos):
        pub = FakePub()
        self.publishers.append((topic, pub))
        return pub

    def create_subscription(self, msg_cls, topic, callback, qos, **_kwargs):
        sub = SimpleNamespace(topic=topic, callback=callback)
        self.subscriptions.append(sub)
        return sub

    def create_timer(self, period, callback):
        timer = SimpleNamespace(callback=callback, cancel=lambda: None)
        self.timers.append(timer)
        return timer

    def destroy_subscription(self, sub):
        if sub in self.subscriptions:
            self.subscriptions.remove(sub)

    def get_topic_names_and_types(self):
        return []

    def get_clock(self):
        return SimpleNamespace(now=lambda: SimpleNamespace(
            to_msg=lambda: SimpleNamespace(sec=1, nanosec=0)))


def install_fakes():
    def make(name, **attrs):
        mod = types.ModuleType(name)
        for key, value in attrs.items():
            setattr(mod, key, value)
        sys.modules[name] = mod
        return mod

    qos_cls = lambda **kwargs: SimpleNamespace(**kwargs)  # noqa: E731
    policy = lambda: SimpleNamespace(BEST_EFFORT=object(), RELIABLE=object(), VOLATILE=object(), KEEP_LAST=object())  # noqa: E731
    rclpy = make('rclpy', spin_once=lambda *_a, **_k: None)
    rclpy.__path__ = []
    make('rclpy.qos', DurabilityPolicy=policy(), HistoryPolicy=policy(),
         ReliabilityPolicy=policy(), QoSProfile=qos_cls)
    make('rclpy.callback_groups', ReentrantCallbackGroup=type('CBG', (), {}))
    make('rclpy.node')
    make('mc_task_msgs')
    make('mc_task_msgs.msg', RobotCommand=FakeMsg, JointCmd=FakeMsg, JointCommand=FakeMsg)
    make('mc_state_msgs')
    make('mc_state_msgs.msg', RobotState=FakeMsg)
    make('sensor_msgs')
    make('sensor_msgs.msg', JointState=FakeMsg, Image=FakeMsg)
    make('ecat_task_msgs')
    make('ecat_task_msgs.msg', GripCmd=FakeMsg, GripStatus=FakeMsg)


class WalkerS2AdaptationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        install_fakes()
        models = importlib.import_module('models')
        models.bootstrap('walker-s2')
        cls.jm = importlib.import_module('models.walker_s2.joint_map')
        cls.backend = importlib.import_module('models.walker_s2.backend')
        cls.walker_robot = importlib.import_module('models._walker_common.walker_robot')
        cls.walker_hands = importlib.import_module('models._walker_common.walker_hands')

    def _robot(self):
        return self.walker_robot.WalkerRobot(
            FakeNode(), self.jm, rate_hz=50.0, max_joint_speed=1.2,
            release_after_s=5.0, logger=lambda *_a, **_k: None)

    def test_joint_map_uses_elbow_roll_not_pitch(self):
        self.assertIn('L_elbow_roll_joint', self.jm.BY_URDF)
        self.assertNotIn('L_elbow_pitch_joint', self.jm.BY_URDF)
        self.assertIn('R_elbow_roll_joint', self.jm.BY_URDF)
        self.assertEqual(len(self.jm.BODY_JOINT_NAMES), 17)

    def test_state_parsed_by_name_from_parallel_arrays(self):
        robot = self._robot()
        names = ['waist_yaw_joint', 'L_elbow_roll_joint', 'unknown_joint']
        positions = [0.11, -0.22, 9.9]
        msg = SimpleNamespace(joint_states=SimpleNamespace(
            name=names, position=positions, velocity=[0.0] * 3, effort=[0.0] * 3))
        robot._on_state(msg)
        states = robot.get_joint_states()
        self.assertAlmostEqual(states['waist_yaw_joint']['position'], 0.11)
        self.assertAlmostEqual(states['L_elbow_roll_joint']['position'], -0.22)
        self.assertNotIn('unknown_joint', states)
        self.assertLess(robot.state_age(), 1.0)

    def test_command_carries_header_stamp_for_sdk(self):
        node = FakeNode()
        robot = self.walker_robot.WalkerRobot(
            node, self.jm, rate_hz=50.0, max_joint_speed=1.2,
            release_after_s=5.0, logger=lambda *_a, **_k: None)
        robot._publish({'L_shoulder_pitch_joint': 0.05})
        msg = node.publishers[0][1].messages[-1]
        self.assertEqual(msg.header.frame_id, '')
        self.assertEqual(msg.header.stamp.sec, 1)
        self.assertEqual(len(msg.joint_cmd), 1)
        self.assertEqual(msg.joint_cmd[0].name, 'L_shoulder_pitch_joint')

    def test_hand_uses_sdk_names_and_rad_positions(self):
        node = FakeNode()
        hands = self.walker_hands.WalkerHands(
            node, self.jm, lambda *_a, **_k: None, hand_type='walker-7-mcp')
        described = hands.describe()
        left = described['sides']['left']
        self.assertEqual(left['count'], 7)
        self.assertEqual(left['names'][0], 'left_thumb_swing')
        self.assertIn('left_thumb_pip', left['names'])
        self.assertTrue(hands.set_normalized('left', [1.0] * 7))
        pub = [p for topic, p in node.publishers if topic == '/mc/left_hand/command'][0]
        sent = pub.messages[-1]
        self.assertEqual(sent.names, left['names'])
        self.assertEqual(sent.mode, [5] * 7)
        self.assertGreater(sent.position[0], 1.0)  # rad，不是 0..1

    def test_hand_v3_channels(self):
        hands = self.walker_hands.WalkerHands(
            FakeNode(), self.jm, lambda *_a, **_k: None, hand_type='walker-6-mcp')
        left = hands.describe()['sides']['left']
        self.assertEqual(left['count'], 6)
        self.assertNotIn('left_thumb_pip', left['names'])

    def test_gripper_gripcmd_fields(self):
        node = FakeNode()
        grip = self.backend._GripperHands(node, lambda *_a, **_k: None)
        self.assertTrue(grip.set_normalized('left', [0.5]))
        pub = [p for topic, p in node.publishers if topic == '/ecat/left_grip/cmd'][0]
        cmd = pub.messages[-1]
        self.assertEqual(cmd.init, 1)
        self.assertEqual(cmd.mode, 0)
        self.assertEqual(cmd.stop, 0)
        self.assertAlmostEqual(cmd.pos, 0.025)
        self.assertAlmostEqual(cmd.force, 41.0)
        self.assertAlmostEqual(cmd.vel, 0.005)

        # 前端 0=张开 / 1=闭合；设备 pos=0.05 张开 / 0 闭合。
        grip.set_normalized('left', [1.0])
        self.assertAlmostEqual(pub.messages[-1].pos, 0.0)
        grip.set_normalized('left', [0.0])
        self.assertAlmostEqual(pub.messages[-1].pos, 0.05)
        self.assertEqual(grip.describe()['sides']['left']['jointMap'], ['left_L_gripper_joint'])

    def test_gripper_state_feedback_is_inverted_to_front_end_convention(self):
        grip = self.backend._GripperHands(FakeNode(), lambda *_a, **_k: None)
        grip._on_state('left', SimpleNamespace(pos=0.0))
        self.assertAlmostEqual(grip.get_state()['left']['values'][0], 1.0)
        grip._on_state('left', SimpleNamespace(pos=0.05))
        self.assertAlmostEqual(grip.get_state()['left']['values'][0], 0.0)

    def test_auto_detects_gripper_before_hand(self):
        node = FakeNode()
        node.publisher_counts[self.backend.HAND_STATE_TOPIC] = 1
        node.publisher_counts['/ecat/left_grip/state'] = 1
        detected = self.backend._probe_end_effector(
            node, lambda *_a, **_k: None, 0)
        self.assertEqual(detected, 'gripper')

    def test_auto_falls_back_to_none_without_end_effector_state(self):
        detected = self.backend._probe_end_effector(
            FakeNode(), lambda *_a, **_k: None, 0)
        self.assertEqual(detected, 'none')

    def test_no_hands_does_not_open_hand_command_channels(self):
        node = FakeNode()
        no_hands = self.backend._NoHands(lambda *_a, **_k: None)
        self.assertEqual(no_hands.describe()['type'], 'none')
        self.assertEqual(no_hands.describe()['sides'], {})
        self.assertFalse(no_hands.set_normalized('left', [1.0]))
        self.assertEqual(node.publishers, [])

    def test_gripper_init_failure_degrades_to_no_hands(self):
        with mock.patch.object(self.backend, '_GripperHands',
                               side_effect=RuntimeError('missing ecat_task_msgs')):
            hands = self.backend._make_gripper_hands(
                FakeNode(), lambda *_a, **_k: None)
        self.assertEqual(hands.vendor, 'none')
        self.assertEqual(hands.describe()['type'], 'none')

    def test_auto_detects_v4_hand_channels(self):
        import rclpy
        node = FakeNode()
        node.publisher_counts[self.backend.HAND_STATE_TOPIC] = 1
        original = rclpy.spin_once

        def _deliver(spin_node, timeout_sec=0):
            for sub in spin_node.subscriptions:
                if sub.topic == self.backend.HAND_STATE_TOPIC:
                    sub.callback(SimpleNamespace(
                        name=['left_thumb_swing', 'left_thumb_mcp', 'left_thumb_pip',
                              'left_index_mcp', 'left_middle_mcp', 'left_ring_mcp',
                              'left_little_mcp'],
                        position=[0.0] * 7))
                    return

        rclpy.spin_once = _deliver
        try:
            detected = self.backend._probe_end_effector(
                node, lambda *_a, **_k: None, 1.0)
        finally:
            rclpy.spin_once = original
        self.assertEqual(detected, 'v4')

    def test_camera_describe_lists_five_cameras(self):
        cameras = self.backend.S2Camera(FakeNode(), lambda *_a, **_k: None)
        described = {c['id'] for c in cameras.describe()}
        self.assertEqual(described, {'head', 'stereo_left', 'stereo_right',
                                     'wrist_left', 'wrist_right',
                                     'stereo_depth', 'waist_depth', 'body_back_depth'})

    def test_ankle_joints_linkage_conversion(self):
        """踝关节并联 driver 与串联 URDF pitch/roll 双向换算。"""
        jm = importlib.import_module('models.walker_s2.joint_map')
        for side in ('L', 'R'):
            pair = jm.ANKLE_LINKAGE[side]
            pair = jm.ANKLE_LINKAGE[side]
            sp, sr = pair['pitch_sign'], pair['roll_sign']
            # 回读：pitch=sp*(in-out)/2, roll=sr*(in+out)/2
            pitch, roll = jm.ankle_from_drivers(0.3, -0.2, side)
            self.assertAlmostEqual(pitch, sp * 0.25)
            self.assertAlmostEqual(roll, sr * 0.05)
            # 下发逆换算应还原
            inside, outside = jm.ankle_to_drivers(pitch, roll, side)
            self.assertAlmostEqual(inside, 0.3)
            self.assertAlmostEqual(outside, -0.2)
            # driver 限位钳制
            inside, outside = jm.ankle_to_drivers(2.0, -2.0, side)
            self.assertLessEqual(inside, 0.6632)
            self.assertGreaterEqual(outside, -0.6632)
            self.assertEqual(jm.ankle_side_for_urdf(pair['pitch']), side)
            self.assertEqual(jm.ankle_driver_role(pair['inside']), (side, 'inside'))
        self.assertIsNone(jm.ankle_side_for_urdf('L_hip_pitch_joint'))

    def test_waist_pitch_is_controllable(self):
        """真机 ROS 微动已验证 waist_pitch_joint 可控，必须在可控腰关节表内。"""
        jm = importlib.import_module('models.walker_s2.joint_map')
        entry = jm.BY_URDF.get('waist_pitch_joint')
        self.assertIsNotNone(entry, 'waist_pitch_joint 应在 BY_URDF 可下发表中')
        self.assertEqual(entry['group'], 'waist')
        self.assertIn('waist_pitch_joint',
                      [e['urdf'] for e in jm.BY_URDF.values()
                       if e['group'] in jm.CONTROLLABLE_GROUPS])
        self.assertNotIn('waist_pitch_joint',
                         [row[0] for row in jm.PASSIVE_JOINTS])
        self.assertAlmostEqual(entry['lower'], -1.5533)
        self.assertAlmostEqual(entry['upper'], 0.6109)

    def test_knee_limits_follow_urdf(self):
        """膝关节限位必须与 URDF 一致；之前符号写反导致 home 值越界被钳制。"""
        jm = importlib.import_module('models.walker_s2.joint_map')
        urdf = ROOT / ('robot/walker-s2/model/urdf/s2_v1_simple_gripper.urdf')
        text = urdf.read_text(encoding='utf-8')
        for name in ('L_knee_pitch_joint', 'R_knee_pitch_joint'):
            entry = jm.BY_URDF.get(name)
            self.assertIsNotNone(entry)
            import re
            m = re.search(r'<joint name="%s".*?<limit lower="([^"]+)" upper="([^"]+)"' % name,
                          text, re.S)
            self.assertIsNotNone(m, f'{name} limit in URDF')
            self.assertAlmostEqual(entry['lower'], float(m.group(1)))
            self.assertAlmostEqual(entry['upper'], float(m.group(2)))

    def test_controllable_groups_follow_developer_mode(self):
        """full 默认仅上肢(腿需显式开启)、upper 仅上肢、normal 全关。"""
        # dex_bridge 顶层按 --model 选择机型模块；用 walker-s2 加载以拿到真实函数。
        old_argv = sys.argv
        try:
            sys.argv = [old_argv[0], '--model', 'walker-s2'] if old_argv else ['dex_bridge', '--model', 'walker-s2']
            dex = importlib.import_module('dex_bridge')
        finally:
            sys.argv = old_argv
        self.assertEqual(dex.controllable_groups_for_mode('normal'), ())
        # 无开发者模式的机型（Dex / dry-run）仍开放上肢组，否则 welcome 无可控关节。
        self.assertEqual(
            dex.controllable_groups_for_mode('normal', developer_available=False),
            ('arm', 'head', 'waist'))
        self.assertEqual(dex.controllable_groups_for_mode('upper'), ('arm', 'head', 'waist'))
        # full 默认仍不开放腿；仅显式开启才包含 leg
        full = dex.controllable_groups_for_mode('full')
        self.assertNotIn('leg', full)
        self.assertNotIn('other', full)
        self.assertIn('arm', full)
        full_with_leg = dex.controllable_groups_for_mode('full', leg_enabled=True)
        self.assertIn('leg', full_with_leg)
        self.assertNotIn('other', full_with_leg)

    def test_walker_robot_instance_groups_gate_targets(self):
        """WalkerRobot 按实例可控组过滤关节目标，切换组后清理残留。"""
        jm = importlib.import_module('models.walker_s2.joint_map')
        wr_mod = importlib.import_module('models._walker_common.walker_robot')
        node = FakeNode()
        robot = wr_mod.WalkerRobot(node, jm, logger=lambda *_a, **_k: None)
        robot.enable()
        # 默认：腿不可下发
        self.assertEqual(robot.set_joint_targets({'waist_yaw_joint': 0.1,
                                                  'L_hip_pitch_joint': 0.2})['accepted'], 1)
        # full：腿可下发
        robot.set_controllable_groups(tuple(g for g in jm.ALL_GROUPS if g != 'other'))
        self.assertEqual(robot.set_joint_targets({'waist_yaw_joint': 0.1,
                                                  'L_hip_pitch_joint': 0.2})['accepted'], 2)
        # 切回 upper：腿目标被清理，不再下发
        robot.set_controllable_groups(tuple(jm.CONTROLLABLE_GROUPS))
        self.assertNotIn('L_hip_pitch_joint', robot._targets)


if __name__ == '__main__':
    unittest.main()
