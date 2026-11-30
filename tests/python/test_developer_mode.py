"""Walker 开发者模式控制器离线验证：状态上报、互锁、二次确认。"""

from __future__ import annotations

import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
DEX_DIR = ROOT / 'bridge' / 'dex'
if str(DEX_DIR) not in sys.path:
    sys.path.insert(0, str(DEX_DIR))


class FakeNode:
    def __init__(self):
        self.subs = []
        self.clients = {}

    def create_subscription(self, msg_cls, topic, callback, qos, **_kwargs):
        sub = SimpleNamespace(topic=topic, callback=callback)
        self.subs.append(sub)
        return sub

    def create_client(self, srv_cls, name):
        client = FakeClient(name)
        self.clients[name] = client
        return client

    def get_service_names_and_types(self):
        return [('/sys/task/developer_mode', []),
                ('/sys/task/upper_body_sdk_mode', [])]

    def destroy_subscription(self, sub):
        if sub in self.subs:
            self.subs.remove(sub)


class FakeFuture:
    def __init__(self, success=True, message='developer enable'):
        self._result = SimpleNamespace(success=success, message=message)

    def done(self):
        return True

    def result(self):
        return self._result

    def cancel(self):
        pass


class FakeClient:
    def __init__(self, name):
        self.name = name
        self.calls = []
        self.available = True

    def wait_for_service(self, timeout_sec=3.0):
        return self.available

    def call_async(self, request):
        self.calls.append(request.data)
        return FakeFuture()


def install_fakes():
    def make(name, **attrs):
        mod = types.ModuleType(name)
        for key, value in attrs.items():
            setattr(mod, key, value)
        sys.modules[name] = mod

    make('std_msgs')
    make('std_msgs.msg', Bool=type('Bool', (), {}))
    make('std_srvs')
    set_bool = type('SetBool', (), {})
    set_bool.Request = type('Request', (), {})
    make('std_srvs.srv', SetBool=set_bool)


class DeveloperModeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        install_fakes()
        sys.path.insert(0, str(DEX_DIR / 'models' / '_walker_common'))
        cls.mod = importlib_import('developer_mode')

    def _controller(self):
        node = FakeNode()
        controller = self.mod.DeveloperModeController(node, lambda *_a, **_k: None)
        return node, controller

    def test_describe_reports_both_modes(self):
        _node, controller = self._controller()
        desc = controller.describe()
        self.assertTrue(desc['supported'])
        self.assertEqual(desc['mode'], 'unknown')
        self.assertIn('full', desc['modes'])
        self.assertIn('upper', desc['modes'])
        self.assertEqual(desc['modes']['full']['service'], '/sys/task/developer_mode')
        self.assertEqual(desc['modes']['upper']['service'],
                         '/sys/task/upper_body_sdk_mode')

    def test_state_callback_updates_mode(self):
        _node, controller = self._controller()
        sub = [s for s in _node.subs if s.topic == '/sys/state/walker_mode'][0]
        sub.callback(SimpleNamespace(data=True))
        self.assertEqual(controller.describe()['mode'], 'full')
        upper = [s for s in _node.subs if s.topic == '/sys/state/upper_body_sdk_mode'][0]
        upper.callback(SimpleNamespace(data=False))
        self.assertEqual(controller.describe()['mode'], 'full')

    def test_full_false_with_upper_absent_is_normal(self):
        """半身服务不存在（upper=None）时，全身 false 仍应判定为普通模式。"""
        node, controller = self._controller()
        full_sub = [s for s in node.subs if s.topic == '/sys/state/walker_mode'][0]
        full_sub.callback(SimpleNamespace(data=False))
        desc = controller.describe()
        self.assertEqual(desc['mode'], 'normal')
        self.assertEqual(desc['modes']['upper']['available'], True)  # fake 节点两种服务都在

    def test_confirm_phrase_required(self):
        _node, controller = self._controller()
        ok, reason = controller.set('full', True, confirm='随便', peer=None)
        self.assertFalse(ok)
        self.assertIn('二次确认', reason)

    def test_cross_mode_switch_is_blocked(self):
        _node, controller = self._controller()
        full_sub = [s for s in _node.subs if s.topic == '/sys/state/walker_mode'][0]
        full_sub.callback(SimpleNamespace(data=True))
        ok, reason = controller.set(
            'upper', True, confirm=self.mod.confirm_phrase('upper', True), peer=None)
        self.assertFalse(ok)
        self.assertIn('先退出', reason)

    def test_enter_full_calls_setbool(self):
        node, controller = self._controller()
        controller._last_call_at = -100.0
        ok, reason = controller.set(
            'full', True, confirm=self.mod.confirm_phrase('full', True), peer='tester')
        self.assertTrue(ok, reason)
        self.assertEqual(node.clients['/sys/task/developer_mode'].calls, [True])

    def test_unavailable_controller(self):
        stub = self.mod._UnavailableDeveloperMode()
        self.assertFalse(stub.describe()['supported'])
        ok, _ = stub.set('full', True)
        self.assertFalse(ok)


def importlib_import(name):
    import importlib
    return importlib.import_module(name)


if __name__ == '__main__':
    unittest.main()
