"""强脑（BrainCo Revo2）灵巧手适配测试。

覆盖真机换手后的三个关键点：
1. 归一化 0..1 ↔ 1~1000 电机码（0=伸直、1=完全弯曲）；
2. 反馈无效帧（实测 65535）不能换算成"全闭合"，必须保留上一有效值，0 是合法全伸；
3. --hand auto 必须按 ROS 图里指令话题的驱动订阅者选手型，不能只看消息包能否 import
   （真机同时安装 inspire_hand_msgs 与 brainco_hand_msgs）。

运行：python3 -m unittest tests/python/test_brainco_hands.py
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
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
DEX_DIR = ROOT / 'bridge' / 'dex'


class FakePublisher:
    def __init__(self, msg_cls, topic, qos):
        self.msg_cls = msg_cls
        self.topic = topic
        self.qos = qos
        self.messages = []

    def publish(self, msg):
        self.messages.append(msg)

    def get_subscription_count(self):
        # 驱动已就绪：让 BrainCoHands._wait_publishers 立即返回
        return 1


class FakeNode:
    def __init__(self, subscribers=None, publishers=None):
        self._subscribers = subscribers or {}
        self._publishers = publishers or {}
        self.publishers = []
        self.subscriptions = []

    def create_publisher(self, msg_cls, topic, qos):
        pub = FakePublisher(msg_cls, topic, qos)
        self.publishers.append(pub)
        return pub

    def create_subscription(self, msg_cls, topic, callback, qos):
        sub = SimpleNamespace(msg_cls=msg_cls, topic=topic, callback=callback, qos=qos)
        self.subscriptions.append(sub)
        return sub

    def count_subscribers(self, topic):
        return int(self._subscribers.get(topic, 0))

    def count_publishers(self, topic):
        return int(self._publishers.get(topic, 1))


class AmbiguousArray(list):
    """模拟 numpy.ndarray：可迭代，但 `value or []` 会抛 ValueError。"""

    def __bool__(self):
        raise ValueError('The truth value of an array with more than one element '
                         'is ambiguous. Use a.any() or a.all()')


class LateDriverNode(FakeNode):
    """模拟开机时手部驱动晚于桥接启动：前 N 次查询无订阅者，之后才出现。"""

    def __init__(self, topic, ready_after_calls):
        super().__init__()
        self.topic = topic
        self.ready_after_calls = ready_after_calls
        self.calls = 0

    def count_subscribers(self, topic):
        if topic != self.topic:
            return 0
        self.calls += 1
        return 1 if self.calls > self.ready_after_calls else 0


class FakeMotorStatus:
    def __init__(self, positions):
        self.positions = positions if isinstance(positions, AmbiguousArray) else list(positions)


class FakeSetMotorMulti:
    def __init__(self):
        self.mode = 0
        self.positions = [0] * 6
        self.speeds = [0] * 6
        self.currents = [0] * 6
        self.pwms = [0] * 6
        self.durations = [0] * 6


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
    rclpy.qos = make_module(
        'rclpy.qos',
        DurabilityPolicy=policy(),
        HistoryPolicy=policy(),
        ReliabilityPolicy=policy(),
        QoSProfile=qos_cls,
    )
    make_module('brainco_hand_msgs')
    make_module('brainco_hand_msgs.msg',
                SetMotorMulti=FakeSetMotorMulti, MotorStatus=FakeMotorStatus)
    make_module('inspire_hand_msgs')
    make_module('inspire_hand_msgs.msg', SetAngle=object, GetAngleAct=object)


class BrainCoHandsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        install_fake_modules()
        if str(DEX_DIR) not in sys.path:
            sys.path.insert(0, str(DEX_DIR))
        cls.dex_hands = importlib.import_module('models.tienkung_dex.dex_hands')

    def make_hands(self, subscribers=None, publishers=None):
        node = FakeNode(subscribers=subscribers, publishers=publishers)
        hands = self.dex_hands.BrainCoHands(node, lambda *_a, **_k: None)
        return node, hands

    def test_describe_declares_brainco_protocol(self):
        _node, hands = self.make_hands()
        desc = hands.describe()
        self.assertEqual(desc['vendor'], 'brainco')
        self.assertEqual(desc['type'], 'brainco-6-raw')
        self.assertEqual(desc['unit'], 'code-1to1000')
        for side in ('left', 'right'):
            self.assertEqual(desc['sides'][side]['count'], 6)
            self.assertEqual(len(desc['sides'][side]['jointMap']), 6)

    def test_normalized_maps_to_motor_codes(self):
        node, hands = self.make_hands()
        self.assertTrue(hands.set_normalized('right', [0, 1, 0.5]))
        pub = next(p for p in node.publishers if p.topic == '/right_hand/set_motor_multi')
        msg = pub.messages[-1]
        self.assertEqual(msg.mode, 1)
        self.assertEqual(msg.positions[0], 1, '0 = 完全伸直 -> 码 1')
        self.assertEqual(msg.positions[1], 1000, '1 = 完全弯曲 -> 码 1000')
        self.assertTrue(499 <= msg.positions[2] <= 501)
        # 未给定的通道补 0（伸直）
        self.assertEqual(msg.positions[3:], [1, 1, 1])

    def test_status_ignores_invalid_frames_and_keeps_previous(self):
        _node, hands = self.make_hands()
        hands._on_status('right', FakeMotorStatus([0, 500, 1000, 0, 0, 0]))
        state = hands.get_state()['right']
        values = state['values']
        self.assertEqual([round(v, 3) for v in values[:3]], [0.0, 0.499, 1.0])
        self.assertEqual([round(v, 3) for v in values[3:]], [0.0, 0.0, 0.0])
        self.assertIsNotNone(state['ageMs'])

        # 空闲/忙时无效帧：全部 65535 -> 不能变成"全闭合"，保持上一帧
        hands._on_status('right', FakeMotorStatus([65535] * 6))
        self.assertEqual(hands.get_state()['right']['values'], values)

        # 单通道无效时，仅该通道保留上一值
        hands._on_status('right', FakeMotorStatus([65535, 1000, 0, 0, 0, 0]))
        self.assertEqual(hands.get_state()['right']['values'],
                         [values[0], 1.0, 0.0, 0.0, 0.0, 0.0])

    def test_status_without_feedback_reports_none_age(self):
        _node, hands = self.make_hands()
        state = hands.get_state()['left']
        self.assertIsNone(state['ageMs'])
        # 未收到反馈时也必须是完整通道数，避免前端按 1 个通道换算
        self.assertEqual(len(state['values']), 6)

    def test_status_accepts_numpy_like_positions(self):
        """驱动用 numpy 构造消息时，positions 上没有 `or []` 的余地。"""
        _node, hands = self.make_hands()
        hands._on_status('right', FakeMotorStatus(AmbiguousArray([400, 400, 50, 50, 50, 50])))
        state = hands.get_state()['right']
        self.assertIsNotNone(state['ageMs'], '回调不应被 numpy 的布尔判断异常吞掉')
        self.assertAlmostEqual(state['values'][0], 399 / 999, places=6)
        self.assertAlmostEqual(state['values'][2], 49 / 999, places=6)

    def test_auto_detects_brainco_by_topic_subscribers(self):
        node = FakeNode(subscribers={
            '/right_hand/set_motor_multi': 1,
            '/right_hand/angle_set': 1,     # 两套包都在：以指令话题订阅者为准
        })
        hands = self.dex_hands.create_hands(node, 'auto', lambda *_a, **_k: None,
                                            probe_timeout=0)
        self.assertIsInstance(hands, self.dex_hands.BrainCoHands)

    def test_auto_detects_inspire_when_only_angle_set_driver(self):
        node = FakeNode(subscribers={'/left_hand/angle_set': 1})
        hands = self.dex_hands.create_hands(node, 'auto', lambda *_a, **_k: None,
                                            probe_timeout=0)
        self.assertIsInstance(hands, self.dex_hands.InspireHands)

    def test_auto_returns_no_hands_when_graph_is_empty(self):
        """图里没有任何手部驱动时不做"包探测"回退：两套包常同时安装，回退必然偏向 BrainCo。"""
        node = FakeNode(subscribers={})
        hands = self.dex_hands.create_hands(node, 'auto', lambda *_a, **_k: None,
                                            probe_timeout=0)
        self.assertIsInstance(hands, self.dex_hands.NoHands)

    def test_explicit_brainco_degrades_when_package_missing(self):
        node = FakeNode()
        with mock.patch.object(self.dex_hands, '_try_import', return_value=None):
            hands = self.dex_hands.create_hands(node, 'brainco', lambda *_a, **_k: None)
        self.assertIsInstance(hands, self.dex_hands.NoHands,
                              '手部驱动缺失时不应拖垮整个桥接')

    def test_auto_waits_for_late_driver(self):
        """开机时驱动比桥接晚 ~21s：启动窗口内应等待并识别。"""
        node = LateDriverNode('/right_hand/set_motor_multi', ready_after_calls=2)
        started = time.monotonic()
        hands = self.dex_hands.create_hands(node, 'auto', lambda *_a, **_k: None,
                                            probe_timeout=3.0)
        elapsed = time.monotonic() - started
        self.assertIsInstance(hands, self.dex_hands.BrainCoHands)
        self.assertGreater(elapsed, 0.3, '应在窗口内轮询等待而不是立即判定无手')
        self.assertLess(elapsed, 3.0)

    def test_auto_stop_event_interrupts_wait(self):
        """SIGTERM 必须能立即打断等待，避免 stop/restart 卡到 TimeoutStopSec。"""
        node = FakeNode(subscribers={})
        stop = threading.Event()
        stop.set()
        started = time.monotonic()
        hands = self.dex_hands.create_hands(node, 'auto', lambda *_a, **_k: None,
                                            probe_timeout=30.0, stop_event=stop)
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertIsInstance(hands, self.dex_hands.NoHands)

    def test_auto_skips_wait_when_hand_packages_absent(self):
        """无手机型（两套消息包都没装）不应白等启动窗口。"""
        node = FakeNode(subscribers={})
        with mock.patch.object(self.dex_hands, '_hand_msgs_installed', return_value=False):
            started = time.monotonic()
            hands = self.dex_hands.create_hands(node, 'auto', lambda *_a, **_k: None,
                                                probe_timeout=30.0)
            elapsed = time.monotonic() - started
        self.assertIsInstance(hands, self.dex_hands.NoHands)
        self.assertLess(elapsed, 1.0)


if __name__ == '__main__':
    unittest.main()
