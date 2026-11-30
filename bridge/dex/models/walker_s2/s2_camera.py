#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Walker S2 相机订阅与 JPEG 推流（shm_msgs -> JPEG -> 8083）。

真机相机是 shm_msgs/msg/Image1m|Image2m|Image6m 定长数组消息（非 sensor_msgs/Image），
1920x1536 双目单帧约 6MB。必须在 vision 板本地解码/压缩后再推给浏览器，
避免跨机 DDS 大帧分片重组失败（已知问题）。

参考：Thinker-IL-LAB/ubt_IL/walker_s2/walker_camera_relay.py
"""

from __future__ import annotations

import base64
import importlib
import threading
import time
from collections import deque

DEFAULT_FPS = 10
MAX_WIDTH = 640
JPEG_QUALITY = 70

# 候选话题（按优先级）。不同 S2 型号/主版本话题名与消息类型可能不同，
# subscribe 时用 ROS 图发现实际话题与类型，未发现则回退第一个候选。
# 当前 ubt-11-3 未部署 RealSense D405 腕部相机，wrist_* 实际回退到头部鱼眼；
# 前端标签按实际画面显示为“左/右鱼眼”。
CAMERAS = {
    'head': [
        ('/sensor/camera/stereo/color/raw', 'Image2m', 'color'),
        ('/sensor/camera/waist_front_rgbd/color/raw', 'Image2m', 'color'),
    ],
    'stereo_left': [
        ('/sensor/camera/stereo_left/image/raw', 'Image6m', 'color'),
    ],
    'stereo_right': [
        ('/sensor/camera/stereo_right/image/raw', 'Image6m', 'color'),
    ],
    'wrist_left': [
        ('/sensor/camera/wrist_left/color/raw', 'Image1m', 'color'),
        ('/sensor/camera/fisheye_left/image/raw', 'Image6m', 'color'),
    ],
    'wrist_right': [
        ('/sensor/camera/wrist_right/color/raw', 'Image1m', 'color'),
        ('/sensor/camera/fisheye_right/image/raw', 'Image6m', 'color'),
    ],
    'stereo_depth': [
        ('/sensor/camera/stereo/depth/raw', 'Image2m', 'depth'),
    ],
    'waist_depth': [
        ('/sensor/camera/waist_front_rgbd/depth/raw', 'Image1m', 'depth'),
    ],
    'body_back_depth': [
        ('/sensor/camera/body_back_rgbd/depth/raw', 'Image1m', 'depth'),
    ],
}


class S2Camera:

    def __init__(self, node, logger=print):
        self.node = node
        self.log = logger
        self._lock = threading.Lock()
        self._create_lock = threading.Lock()
        self._entries = {}
        self._stopping = threading.Event()
        self._cv2 = None
        self._np = None
        self._group = None
        try:
            import cv2
            import numpy as np
            self._cv2, self._np = cv2, np
        except Exception as exc:
            self.log(f'[s2-camera] cv2/numpy 不可用，相机推流禁用：{exc}')

    @property
    def available(self):
        return self._cv2 is not None and self._np is not None

    def describe(self):
        now = time.monotonic()
        out = []
        for key, candidates in CAMERAS.items():
            entry = self._entries.get(key)
            last = entry.get('lastFrameAt') if entry else None
            out.append({
                'id': key,
                'topic': entry.get('topic') if entry else candidates[0][0],
                'type': entry.get('kind') if entry else candidates[0][2],
                'subscribed': entry is not None,
                'transport': entry.get('msgType') if entry else None,
                'lastFrameAgeMs': None if not last else int((now - last) * 1000),
                'workerDropped': entry.get('dropped', 0) if entry else 0,
            })
        return out

    def info(self, camera_id):
        entry = self._entries.get(camera_id)
        if entry:
            return {'topic': entry.get('topic'), 'transport': entry.get('msgType')}
        candidates = CAMERAS.get(camera_id)
        return {'topic': candidates[0][0] if candidates else None, 'transport': None}

    def _qos(self):
        from rclpy.qos import (DurabilityPolicy, HistoryPolicy,
                               QoSProfile, ReliabilityPolicy)
        return QoSProfile(
            reliability=ReliabilityPolicy.BEST_EFFORT,
            history=HistoryPolicy.KEEP_LAST,
            depth=10,
            durability=DurabilityPolicy.VOLATILE,
        )

    def _group_or_none(self):
        if self._group is None:
            try:
                from rclpy.callback_groups import ReentrantCallbackGroup
                self._group = ReentrantCallbackGroup()
            except Exception:
                self._group = False
        return self._group or None

    def _resolve(self, camera_id):
        candidates = CAMERAS.get(camera_id) or []
        if not candidates:
            return None
        try:
            types = dict(self.node.get_topic_names_and_types())
        except Exception:
            types = {}
        for topic, default_msg, kind in candidates:
            if topic not in types:
                continue
            msg_name = default_msg
            for full in types[topic]:
                if full.startswith('shm_msgs/msg/Image'):
                    msg_name = full.split('/')[-1]
                    break
            return topic, msg_name, kind
        return candidates[0]

    def subscribe(self, camera_id, token, fps, callback):
        if not self.available:
            return False, 'cv2/numpy 未安装'
        if camera_id not in CAMERAS:
            return False, f'未知相机 {camera_id}'
        with self._create_lock:
            with self._lock:
                entry = self._entries.get(camera_id)
            if entry is None:
                resolved = self._resolve(camera_id)
                topic, msg_name, kind = resolved
                try:
                    mod = importlib.import_module('shm_msgs.msg')
                    msg_cls = getattr(mod, msg_name)
                    callback_group = self._group_or_none()
                    kwargs = {'callback_group': callback_group} if callback_group else {}
                    sub = self.node.create_subscription(
                        msg_cls, topic,
                        (lambda msg, cid=camera_id: self._on_image(cid, msg)),
                        self._qos(), **kwargs)
                except Exception as exc:
                    return False, f'订阅失败：{exc}'
                with self._lock:
                    entry = {
                        'sub': sub, 'topic': topic, 'msgType': msg_name,
                        'kind': kind, 'viewers': {}, 'lastFrameAt': 0.0,
                        'queue': deque(maxlen=1), 'cond': threading.Condition(),
                        'stop': threading.Event(), 'thread': None, 'dropped': 0,
                    }
                    self._entries[camera_id] = entry
                thread = threading.Thread(
                    target=self._worker, args=(camera_id, entry),
                    name=f's2-camera-{camera_id}', daemon=True)
                entry['thread'] = thread
                thread.start()
                self.log(f'[s2-camera] 订阅 {topic}（{msg_name}）')
            with self._lock:
                entry['viewers'][token] = {
                    'cb': callback,
                    'fps': max(1, min(30, int(fps or DEFAULT_FPS))),
                    'last': 0.0,
                }
        return True, ''

    def unsubscribe(self, camera_id, token):
        with self._lock:
            entry = self._entries.get(camera_id)
            if not entry:
                return
            entry['viewers'].pop(token, None)

    def unsubscribe_token(self, token):
        for camera_id in list(self._entries):
            self.unsubscribe(camera_id, token)

    def shutdown(self):
        self._stopping.set()
        entries = list(self._entries.values())
        for entry in entries:
            entry['stop'].set()
            with entry['cond']:
                entry['cond'].notify_all()
        for entry in entries:
            thread = entry.get('thread')
            if thread and thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=2.0)
            try:
                self.node.destroy_subscription(entry['sub'])
            except Exception:
                pass
        self._entries = {}

    @staticmethod
    def _encoding_of(value):
        """兼容 sensor_msgs 的 str 与 shm_msgs 的自定义 String。"""
        if isinstance(value, str):
            return value
        data = getattr(value, 'data', None)
        if data is not None:
            try:
                size = int(getattr(value, 'size', 0) or 0)
                raw = bytes(data[:size] if size else data)
                return raw.split(b'\x00', 1)[0].decode('ascii', 'ignore')
            except Exception:
                pass
        return str(value)

    def _on_image(self, camera_id, msg):
        entry = self._entries.get(camera_id)
        if not entry or entry['stop'].is_set():
            return
        try:
            frame = {
                'data': bytes(msg.data),
                'height': int(msg.height),
                'width': int(msg.width),
                'encoding': self._encoding_of(getattr(msg, 'encoding', 'bgr8')),
                'step': int(getattr(msg, 'step', 0)),
                'stamp': time.time(),
            }
        except Exception:
            return
        with entry['cond']:
            if entry['queue'].maxlen == 1:
                entry['queue'].clear()
                entry['queue'].append(frame)
            else:
                while len(entry['queue']) >= entry['queue'].maxlen:
                    entry['queue'].popleft()
                    entry['dropped'] += 1
                entry['queue'].append(frame)
            entry['cond'].notify_all()

    def _decode(self, frame):
        cv2, np = self._cv2, self._np
        h, w = frame['height'], frame['width']
        data = frame['data']
        enc = frame['encoding'].lower()
        if h <= 0 or w <= 0 or not data:
            return None
        if enc in ('yuv422', 'uyvy', 'yuv422_yuy2'):
            arr = np.frombuffer(data, dtype=np.uint8)
            if arr.size < h * w * 2:
                return None
            img = arr[:h * w * 2].reshape(h, w, 2)
            code = cv2.COLOR_YUV2BGR_UYVY if enc != 'yuv422_yuy2' else cv2.COLOR_YUV2BGR_YUY2
            return cv2.cvtColor(img, code)
        if enc in ('16uc1', 'mono16', '16sc1'):
            arr = np.frombuffer(data, dtype=np.uint16)
            if arr.size < h * w:
                return None
            depth = arr[:h * w].reshape(h, w)
            gray = cv2.normalize(depth, None, 0, 255, cv2.NORM_MINMAX).astype(np.uint8)
            return cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
        channels = 1 if enc in ('mono8', '8uc1') else 3
        arr = np.frombuffer(data, dtype=np.uint8)
        need = h * w * channels
        if arr.size < need:
            return None
        img = arr[:need].reshape(h, w, channels)
        if channels == 1:
            return cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
        if enc.startswith('rgb'):
            return cv2.cvtColor(img, cv2.COLOR_RGB2BGR)
        return img

    def _worker(self, camera_id, entry):
        cv2 = self._cv2
        while not entry['stop'].is_set():
            with entry['cond']:
                while not entry['queue'] and not entry['stop'].is_set():
                    entry['cond'].wait(timeout=1.0)
                if entry['stop'].is_set():
                    break
                frame = entry['queue'].popleft()
            entry['lastFrameAt'] = time.monotonic()
            img = self._decode(frame)
            if img is None:
                continue
            if img.shape[1] > MAX_WIDTH:
                scale = MAX_WIDTH / float(img.shape[1])
                img = cv2.resize(img, (MAX_WIDTH, max(1, int(img.shape[0] * scale))))
            ok, jpeg = cv2.imencode('.jpg', img, [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])
            if not ok:
                continue
            payload = jpeg.tobytes()
            now = time.monotonic()
            with self._lock:
                targets = [(token, viewer['cb']) for token, viewer in entry['viewers'].items()
                           if now - viewer['last'] >= 1.0 / viewer['fps']]
                for _token, viewer in entry['viewers'].items():
                    if now - viewer['last'] >= 1.0 / viewer['fps']:
                        viewer['last'] = now
            if not targets:
                continue
            try:
                data = base64.b64encode(payload).decode('ascii')
            except Exception:
                continue
            for _token, cb in targets:
                try:
                    cb(data, img.shape[1], img.shape[0], frame['stamp'], len(payload))
                except Exception as exc:
                    self.log(f'[s2-camera] 推流回调异常：{exc}')
