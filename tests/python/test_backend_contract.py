"""机型后端行为契约测试。

用 fake ROS 消息/节点在离线环境验证四款机型的 create_backends() 与
关节控制/轨迹推进语义。已知缺口用 expectedFailure 显式标注，修复后移除装饰器即可。
"""

from __future__ import annotations

import importlib
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
DEX_DIR = ROOT / 'bridge' / 'dex'


class FakeMsg:
    def __init__(self):
        self.header = SimpleNamespace(stamp=None, frame_id=None)
        self.ctrl = []
        self.cmds = []
        self.joint_cmd = []


class FakePublisher:
    def __init__(self, msg_cls, topic, qos):
        self.msg_cls = msg_cls
        self.topic = topic
        self.qos = qos
        self.messages = []

    def publish(self, msg):
        self.messages.append(msg)


class FakeTimer:
    def __init__(self, period, callback):
        self.period = period
        self.callback = callback
        self.cancelled = False

    def fire(self):
        if not self.cancelled:
            self.callback()

    def cancel(self):
        self.cancelled = True


class FakeClock:
    def now(self):
        return self

    def to_msg(self):
        return object()


class FakeNode:
    def __init__(self):
        self.publishers = []
        self.subscriptions = []
        self.timers = []

    def create_publisher(self, msg_cls, topic, qos):
        pub = FakePublisher(msg_cls, topic, qos)
        self.publishers.append(pub)
        return pub

    def create_subscription(self, msg_cls, topic, callback, qos, **_kwargs):
        sub = SimpleNamespace(msg_cls=msg_cls, topic=topic, callback=callback, qos=qos)
        self.subscriptions.append(sub)
        return sub

    def create_timer(self, period, callback):
        timer = FakeTimer(period, callback)
        self.timers.append(timer)
        return timer

    def get_clock(self):
        return FakeClock()

    def destroy_timer(self, timer):
        timer.cancel()
        if timer in self.timers:
            self.timers.remove(timer)

    def destroy_subscription(self, sub):
        if sub in self.subscriptions:
            self.subscriptions.remove(sub)

    def destroy_publisher(self, pub):
        if pub in self.publishers:
            self.publishers.remove(pub)


def install_fake_modules():
    def make_module(name, **attrs):
        module = types.ModuleType(name)
        for key, value in attrs.items():
            setattr(module, key, value)
        sys.modules[name] = module
        return module

    qos_cls = lambda **kwargs: SimpleNamespace(**kwargs)  # noqa: E731
    policy = lambda: SimpleNamespace(BEST_EFFORT=object(), VOLATILE=object(), KEEP_LAST=object())  # noqa: E731
    rclpy = make_module('rclpy')
    rclpy.__path__ = []
    rclpy.callback_groups = make_module(
        'rclpy.callback_groups', ReentrantCallbackGroup=type('ReentrantCallbackGroup', (), {}))
    rclpy.qos = make_module(
        'rclpy.qos',
        DurabilityPolicy=policy(),
        HistoryPolicy=policy(),
        ReliabilityPolicy=policy(),
        QoSProfile=qos_cls,
    )

    make_module('bodyctrl_msgs')
    make_module(
        'bodyctrl_msgs.msg',
        CmdSetMotorPosition=FakeMsg,
        SetMotorPosition=FakeMsg,
        MotorStatusMsg=FakeMsg,
        PowerBoardKeyStatus=FakeMsg,
    )
    make_module('ros2_bridge_msgs')
    make_module(
        'ros2_bridge_msgs.msg',
        ArmCtrl=FakeMsg,
        HeadCtrl=FakeMsg,
        WaistCtrl=FakeMsg,
        RobotState=FakeMsg,
        MotorCtrl=FakeMsg,
    )
    make_module('sensor_msgs')
    make_module('sensor_msgs.msg', Image=FakeMsg, CompressedImage=FakeMsg)
    make_module('mc_task_msgs')
    make_module(
        'mc_task_msgs.msg',
        RobotCommand=FakeMsg,
        JointCmd=FakeMsg,
        JointCommand=FakeMsg,
    )
    make_module('mc_state_msgs')
    make_module('mc_state_msgs.msg', RobotState=FakeMsg)


class BackendContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        install_fake_modules()
        if str(DEX_DIR) not in sys.path:
            sys.path.insert(0, str(DEX_DIR))
        cls.models = importlib.import_module('models')
        cls.contracts = importlib.import_module('models.contracts')
        cls.backends = {}
        for model_id, dirname in cls.models.MODEL_DIRS.items():
            cls.models.bootstrap(model_id)
            cls.backends[model_id] = importlib.import_module(f'models.{dirname}.backend')

    def make_backends(self, model_id, hand='none'):
        # 显式包导入，不依赖 sys.path，也不存在跨机型扁平模块缓存。
        dirname = self.models.model_dir(model_id)
        jm = importlib.import_module(f'models.{dirname}.joint_map')

        node = FakeNode()
        args = SimpleNamespace(
            rate=50.0,
            max_speed=1.2,
            spd=0.3,
            cur=10.0,
            release_after_s=5.0,
            hand=hand,
            dry_run=False,
        )
        bundle = self.backends[model_id].create_backends(
            node, args, lambda *_args, **_kwargs: None)
        self.assertIsInstance(bundle, self.contracts.BackendBundle)
        return node, bundle.robot, bundle.hands, bundle.cameras, jm

    @staticmethod
    def fire_timers(node):
        for timer in node.timers:
            timer.fire()

    @staticmethod
    def last_command(node, group):
        for pub in reversed(node.publishers):
            if pub.topic == f'/{group}/cmd' and pub.messages:
                return pub.messages[-1]
        return None

    @staticmethod
    def controllable_joint(jm):
        for name, entry in jm.BY_URDF.items():
            if entry.get('group') in jm.CONTROLLABLE_GROUPS:
                return name
        raise AssertionError('joint_map 中没有可控关节')

    @staticmethod
    def seed_controllable_state(robot, jm, stale=False):
        readings = {}
        for index, (name, entry) in enumerate(jm.BY_URDF.items()):
            if entry.get('group') not in jm.CONTROLLABLE_GROUPS:
                continue
            readings[name] = {
                'position': 0.01 + index * 0.001,
                'velocity': 0.0,
                'effort': 0.0,
                'temperature': 25.0,
                'error': 0,
            }
        with robot._lock:
            robot._state = readings
            robot._last_state_at = time.monotonic() - (10.0 if stale else 0.0)
        return readings

    @staticmethod
    def robot_state_msg(jm, readings):
        msg = SimpleNamespace(
            arm=SimpleNamespace(status=[]), head=SimpleNamespace(status=[]),
            waist=SimpleNamespace(status=[]), leg=SimpleNamespace(status=[]))
        for name, info in readings.items():
            entry = jm.BY_URDF[name]
            item = SimpleNamespace(
                name=entry['sdk_id'], pos=info['position'],
                vel=info.get('velocity', 0.0), tor=info.get('effort', 0.0))
            getattr(msg, entry['group']).status.append(item)
        return msg

    def test_all_backends_create_expected_triple(self):
        expected_robot_methods = (
            'enable', 'disable', 'set_mode', 'set_joint_targets', 'start_trajectory',
            'stop', 'emergency_stop', 'get_joint_states', 'snapshot_targets',
            'drain_events', 'take_trajectory_done', 'trajectory_progress',
        )
        expected_hands_methods = ('describe', 'get_state', 'set_normalized', 'clear_error', 'shutdown')
        expected_camera_methods = ('describe', 'info', 'subscribe', 'unsubscribe', 'shutdown')

        for model_id in self.backends:
            with self.subTest(model=model_id):
                _node, robot, hands, cameras, _jm = self.make_backends(model_id)
                self.assertIsInstance(robot, self.contracts.RobotBackend)
                self.assertIsInstance(hands, self.contracts.HandsBackend)
                self.assertIsInstance(cameras, self.contracts.CameraBackend)
                for name in expected_robot_methods:
                    self.assertTrue(callable(getattr(robot, name, None)), f'{model_id} robot 缺少 {name}')
                for name in expected_hands_methods:
                    self.assertTrue(callable(getattr(hands, name, None)), f'{model_id} hands 缺少 {name}')
                for name in expected_camera_methods:
                    self.assertTrue(callable(getattr(cameras, name, None)), f'{model_id} cameras 缺少 {name}')

    def test_dex_camera_list_includes_depth_and_compressed_hints(self):
        _node, _robot, _hands, cameras, _jm = self.make_backends('walker-tienkung-dex')
        described = {camera['id']: camera for camera in cameras.describe()}

        self.assertIn('head_depth', described)
        self.assertIn('waist_depth', described)
        self.assertEqual(described['head_depth']['type'], 'depth')
        self.assertIsNone(described['head_depth']['compressedTopic'])
        self.assertTrue(described['head']['compressedTopic'].endswith('/compressed'))
        self.assertTrue(described['waist']['compressedTopic'].endswith('/compressed'))

    def test_dex_camera_worker_delivers_off_ros_callback(self):
        node, _robot, _hands, cameras, _jm = self.make_backends('walker-tienkung-dex')
        frames = []
        ok, reason = cameras.subscribe(
            'head', 4242, 30,
            lambda data, width, height, stamp, size: frames.append(
                (width, height, size, threading.current_thread().name)))
        self.assertTrue(ok, reason)

        sub = node.subscriptions[-1]
        msg = SimpleNamespace(
            encoding='rgb8', width=2, height=1,
            data=bytes([255, 0, 0, 0, 255, 0]),
            header=SimpleNamespace(stamp=SimpleNamespace(sec=1, nanosec=0)),
        )
        sub.callback(msg)

        deadline = time.monotonic() + 2.0
        while not frames and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0][:2], (2, 1))
        self.assertTrue(frames[0][3].startswith('camera-worker-'))
        cameras.shutdown()

    def test_dex_robot_shutdown_releases_resources(self):
        node, robot, _hands, _cameras, _jm = self.make_backends('walker-tienkung-dex')
        robot.enable()
        self.assertTrue(node.timers)
        self.assertTrue(node.publishers)
        self.assertTrue(node.subscriptions)

        robot.shutdown()

        self.assertFalse(robot.enabled)
        self.assertEqual(node.timers, [])
        self.assertEqual(node.publishers, [])
        self.assertEqual(node.subscriptions, [])

    def test_dex_set_joint_targets_publishes_on_tick(self):
        node, robot, _hands, _cameras, jm = self.make_backends('walker-tienkung-dex')
        robot.enable()
        robot.set_joint_targets({self.controllable_joint(jm): 0.1})

        self.fire_timers(node)

        self.assertTrue(any(pub.messages for pub in node.publishers), 'Dex 周期 tick 未发布关节命令')

    def test_dex_enable_ignores_stale_zero_state(self):
        node, robot, _hands, _cameras, jm = self.make_backends('walker-tienkung-dex')
        joint = self.controllable_joint(jm)
        with robot._lock:
            robot._state = {joint: {'position': 0.0, 'velocity': 0.0, 'effort': 0.0}}
            robot._last_state_at = time.monotonic() - 10.0

        robot.enable()
        self.assertEqual(robot._command, {}, '陈旧状态不能播种命令起点')

        robot.set_joint_targets({joint: 0.2})
        self.fire_timers(node)
        self.assertTrue(any(pub.messages for pub in node.publishers))

    def test_dex_enable_uses_fresh_state(self):
        _node, robot, _hands, _cameras, jm = self.make_backends('walker-tienkung-dex')
        joint = self.controllable_joint(jm)
        with robot._lock:
            robot._state = {joint: {'position': -0.15, 'velocity': 0.0, 'effort': 0.0}}
            robot._last_state_at = time.monotonic()

        robot.enable()
        self.assertIn(joint, robot._command)
        self.assertAlmostEqual(robot._command[joint], -0.15)

    def test_dex_first_enable_ramps_arm_cur_once(self):
        node, robot, _hands, _cameras, jm = self.make_backends('walker-tienkung-dex')
        self.seed_controllable_state(robot, jm)
        with robot._lock:
            for name, entry in jm.BY_URDF.items():
                if entry.get('group') == 'arm':
                    robot._state[name]['effort'] = 0.5

        robot.enable()
        self.fire_timers(node)
        msg = self.last_command(node, 'arm')
        self.assertIsNotNone(msg)
        self.assertTrue(robot._cur_takeover_done)
        self.assertGreater(msg.ctrl[0].cur, 0.4)
        self.assertLess(msg.ctrl[0].cur, 10.0)

        robot.disable()
        robot.enable()
        self.fire_timers(node)
        msg2 = self.last_command(node, 'arm')
        self.assertIsNotNone(msg2)
        self.assertEqual(msg2.ctrl[0].cur, 10.0)

    def test_pro_enable_ignores_stale_zero_state(self):
        _node, robot, _hands, _cameras, jm = self.make_backends('walker-tienkung-pro')
        joint = self.controllable_joint(jm)
        with robot._lock:
            robot._state = {joint: {'position': 0.0, 'velocity': 0.0, 'effort': 0.0}}
            robot._last_state_at = time.monotonic() - 10.0

        robot.enable()
        self.assertEqual(robot._command, {}, '陈旧状态不能播种命令起点')

    def test_dex_follow_warmup_seeds_full_current_state(self):
        node, robot, _hands, _cameras, jm = self.make_backends('walker-tienkung-dex')
        readings = self.seed_controllable_state(robot, jm)
        expected = {name: info['position'] for name, info in readings.items()}

        robot.enable()
        robot.set_mode('follow')

        with robot._lock:
            self.assertTrue(robot._warmup_done)
            self.assertFalse(robot._warmup_pending)
            self.assertEqual(robot._targets, expected)
        self.fire_timers(node)
        self.assertTrue(any(pub.messages for pub in node.publishers))

    def test_dex_follow_warmup_skips_existing_targets(self):
        _node, robot, _hands, _cameras, jm = self.make_backends('walker-tienkung-dex')
        self.seed_controllable_state(robot, jm)
        joint = self.controllable_joint(jm)

        robot.enable()
        robot.set_joint_targets({joint: 0.2})
        robot.set_mode('idle')
        robot.set_mode('follow')

        with robot._lock:
            self.assertEqual(robot._targets[joint], 0.2)
            self.assertTrue(robot._warmup_done)

    def test_dex_enable_warmup_ends_when_trajectory_starts(self):
        node, robot, _hands, _cameras, jm = self.make_backends('walker-tienkung-dex')
        readings = self.seed_controllable_state(robot, jm)
        expected = {name: info['position'] for name, info in readings.items()}
        joint = self.controllable_joint(jm)

        robot.enable()
        with robot._lock:
            self.assertTrue(robot._warmup_done)
            self.assertGreater(robot._warmup_until, time.monotonic())
            self.assertEqual(robot._targets, expected)

        robot.start_trajectory('traj-warmup', [
            {'t': 0.0, 'targets': {joint: expected[joint]}},
            {'t': 0.1, 'targets': {joint: expected[joint] + 0.01}},
        ])
        with robot._lock:
            self.assertEqual(robot._warmup_until, 0.0)
            self.assertEqual(robot._warmup_targets, {})
            self.assertEqual(robot.mode, 'execute')
        self.fire_timers(node)
        self.assertTrue(any(pub.messages for pub in node.publishers))

    def test_dex_follow_warmup_pending_until_state_arrives(self):
        _node, robot, _hands, _cameras, jm = self.make_backends('walker-tienkung-dex')
        readings = self.seed_controllable_state(robot, jm, stale=True)
        joint = self.controllable_joint(jm)

        robot.enable()
        robot.set_mode('follow')
        with robot._lock:
            self.assertTrue(robot._warmup_pending)
            self.assertEqual(robot._targets, {})

        robot._on_robot_state(self.robot_state_msg(jm, readings))
        with robot._lock:
            self.assertFalse(robot._warmup_pending)
            self.assertTrue(robot._warmup_done)
            self.assertEqual(robot._targets[joint], readings[joint]['position'])

    def test_pro_follow_warmup_seeds_full_current_state(self):
        _node, robot, _hands, _cameras, jm = self.make_backends('walker-tienkung-pro')
        readings = self.seed_controllable_state(robot, jm)
        expected = {name: info['position'] for name, info in readings.items()}

        robot.enable()
        robot.set_mode('follow')

        with robot._lock:
            self.assertTrue(robot._warmup_done)
            self.assertEqual(robot._targets, expected)

    def test_dex_trajectory_completes(self):
        node, robot, _hands, _cameras, jm = self.make_backends('walker-tienkung-dex')
        joint = self.controllable_joint(jm)
        robot.enable()
        robot.start_trajectory('dex-traj', [
            {'t': 0, 'targets': {joint: 0.0}},
            {'t': 1, 'targets': {joint: 0.1}},
        ])

        time.sleep(0.01)
        self.fire_timers(node)

        self.assertIsNone(robot.trajectory_progress())
        self.assertEqual(robot.take_trajectory_done(), 'dex-traj')

    def test_walker_set_joint_targets_publishes_immediately(self):
        node, robot, _hands, _cameras, jm = self.make_backends('walker-s2')
        robot.enable()
        robot.set_joint_targets({self.controllable_joint(jm): 0.1})

        self.assertTrue(any(pub.messages for pub in node.publishers), 'Walker 未立即发布关节命令')

    def test_pro_set_joint_targets_publishes(self):
        node, robot, _hands, _cameras, jm = self.make_backends('walker-tienkung-pro')
        robot.enable()
        robot.set_joint_targets({self.controllable_joint(jm): 0.1})

        self.fire_timers(node)

        self.assertTrue(any(pub.messages for pub in node.publishers), 'Pro 未发布关节命令')

    def test_pro_trajectory_completes(self):
        node, robot, _hands, _cameras, jm = self.make_backends('walker-tienkung-pro')
        joint = self.controllable_joint(jm)
        robot.enable()
        robot.start_trajectory('pro-traj', [
            {'t': 0, 'targets': {joint: 0.0}},
            {'t': 1, 'targets': {joint: 0.1}},
        ])

        time.sleep(0.01)
        self.fire_timers(node)

        self.assertIsNone(robot.trajectory_progress())
        self.assertEqual(robot.take_trajectory_done(), 'pro-traj')

    def test_walker_trajectory_completes(self):
        for model_id in ('walker-c1', 'walker-s2'):
            with self.subTest(model=model_id):
                node, robot, _hands, _cameras, jm = self.make_backends(model_id)
                joint = self.controllable_joint(jm)
                traj_id = f'{model_id}-traj'
                robot.enable()
                robot.start_trajectory(traj_id, [
                    {'t': 0, 'targets': {joint: 0.0}},
                    {'t': 1, 'targets': {joint: 0.1}},
                ])

                time.sleep(0.01)
                self.fire_timers(node)

                self.assertIsNone(robot.trajectory_progress())
                self.assertEqual(robot.take_trajectory_done(), traj_id)


if __name__ == '__main__':
    unittest.main()
