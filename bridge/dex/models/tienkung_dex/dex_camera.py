#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""天工 DEX 相机话题订阅与 JPEG 推流。

相机话题（xhumanoid_sdk/core/topics.py）：
  /ob_camera_head/color/image_raw[ /compressed ]
  /ob_camera_head/depth/image_raw
  /ob_camera_waist/color/image_raw[ /compressed ]
  /ob_camera_waist/depth/image_raw
  /ob_camera_wrist_left/color/image_raw[ /compressed ]
  /ob_camera_wrist_right/color/image_raw[ /compressed ]

传输选择（真机实测口径，参考 Thinker-IL-LAB 的 ros2_deploy_bridge）：
- 彩色流优先订阅 ``<topic>/compressed``（``sensor_msgs/CompressedImage``）。raw
  1280x720 在 rclpy 里反序列化约 35 ms/帧，桥接只能转出 10~16 fps；
  compressed 解码+缩放+重编码约 11 ms/帧，可稳定 ~20 fps。
- 该路没有 compressed 发布端时回退 raw；深度流没有压缩发布端，保持 raw。
- 已经是 JPEG 且宽度不超过上限时直接透传，不再解码重编码。

QoS：相机流统一 BEST_EFFORT + KEEP_LAST(10)。BEST_EFFORT 订阅能兼容
RELIABLE 与 BEST_EFFORT 两种发布端，反向不成立。

编码：优先使用 OpenCV（cv2.imencode）转 JPEG；未安装 cv2 时相机功能禁用并告警。
按需订阅：有客户端请求某路相机时才创建订阅，底层订阅复用至进程退出。

帧处理：ROS 回调只拷贝数据并入队；每路相机一个独立 worker 做解码/缩放/编码，
队列只保留最新一帧。机型差异由 cameras/camera_types 参数隔离，worker 逻辑通用。
"""

from __future__ import annotations

import base64
import threading
import time
from collections import deque

CAMERAS = {
    'head': '/ob_camera_head/color/image_raw',
    'head_depth': '/ob_camera_head/depth/image_raw',
    'waist': '/ob_camera_waist/color/image_raw',
    'waist_depth': '/ob_camera_waist/depth/image_raw',
    'wrist_left': '/ob_camera_wrist_left/color/image_raw',
    'wrist_right': '/ob_camera_wrist_right/color/image_raw',
}

COMPRESSED_TOPICS = {key: f'{topic}/compressed' for key, topic in CAMERAS.items()}
CAMERA_TYPES = {
    'head': 'color',
    'head_depth': 'depth',
    'waist': 'color',
    'waist_depth': 'depth',
    'wrist_left': 'color',
    'wrist_right': 'color',
}

DEFAULT_FPS = 10
MAX_WIDTH = 640
JPEG_QUALITY = 70


def camera_list(cameras=None, types=None):
    cameras = cameras or CAMERAS
    types = types or CAMERA_TYPES
    return [
        {
            'id': key,
            'topic': topic,
            'compressedTopic': f'{topic}/compressed' if types.get(key, 'color') == 'color' else None,
            'type': types.get(key, 'color'),
        }
        for key, topic in cameras.items()
    ]


def _jpeg_size(data):
    """从 JPEG 数据里读 SOF 段拿 (width, height)；解析失败返回 None。"""
    if len(data) < 4 or data[0] != 0xFF or data[1] != 0xD8:
        return None
    index = 2
    length = len(data)
    while index + 9 < length:
        if data[index] != 0xFF:
            index += 1
            continue
        marker = data[index + 1]
        # SOF0-SOF15，排除 DHT(C4) / JPG(C8) / DAC(CC)
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            height = (data[index + 5] << 8) | data[index + 6]
            width = (data[index + 7] << 8) | data[index + 8]
            return width, height
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            index += 2
            continue
        segment = (data[index + 2] << 8) | data[index + 3]
        if segment <= 0:
            return None
        index += 2 + segment
    return None


class CameraManager:
    """多客户端共享的按需相机订阅；cameras/types 可由机型后端覆盖。"""

    def __init__(self, node, logger=print, cameras=None, camera_types=None):
        self.node = node
        self.log = logger
        self._cameras = dict(cameras or CAMERAS)
        self._types = dict(camera_types or CAMERA_TYPES)
        self._compressed = {
            key: (f'{topic}/compressed' if self._types.get(key, 'color') == 'color' else None)
            for key, topic in self._cameras.items()
        }
        self._lock = threading.Lock()
        self._create_lock = threading.Lock()  # 序列化订阅创建，避免并发重复建 sub
        self._stopping = threading.Event()
        self._entries = {}        # camera_id -> entry（含独立 worker 与最新帧队列）
        self._cv2 = None
        self._qos = None
        # 相机回调放在独立（可重入）回调组；解码/编码已移到每路 worker，
        # ROS 回调只做拷贝+入队，不会推迟 50Hz 的 /arm/cmd。
        self._group = None
        try:
            import cv2  # noqa: F401
            self._cv2 = cv2
        except Exception:
            self.log('[camera] 未安装 cv2，相机推流不可用（可 apt install python3-opencv）')

    @property
    def available(self):
        return self._cv2 is not None

    def describe(self):
        """相机清单 + 运行期状态（供 welcome / camera_list 下发）。"""
        now = time.monotonic()
        cameras = []
        for key, topic in self._cameras.items():
            entry = self._entries.get(key)
            last = entry.get('lastFrameAt') if entry else None
            cameras.append({
                'id': key,
                'topic': topic,
                'compressedTopic': self._compressed.get(key),
                'type': self._types.get(key, 'color'),
                'subscribed': entry is not None,
                'transport': entry.get('transport') if entry else None,
                'lastFrameAgeMs': None if not last else int((now - last) * 1000),
                'workerDropped': entry.get('dropped', 0) if entry else 0,
            })
        return cameras

    def info(self, camera_id):
        entry = self._entries.get(camera_id)
        if entry is None:
            return {'topic': self._cameras.get(camera_id), 'transport': None}
        return {'topic': entry.get('topic'), 'transport': entry.get('transport')}

    def _callback_group(self):
        if self._group is None:
            from rclpy.callback_groups import ReentrantCallbackGroup
            self._group = ReentrantCallbackGroup()
        return self._group

    def _camera_qos(self):
        if self._qos is None:
            from rclpy.qos import (DurabilityPolicy, HistoryPolicy, QoSProfile,
                                   ReliabilityPolicy)
            self._qos = QoSProfile(
                reliability=ReliabilityPolicy.BEST_EFFORT,
                history=HistoryPolicy.KEEP_LAST,
                depth=10,
                durability=DurabilityPolicy.VOLATILE,
            )
        return self._qos

    def _has_publisher(self, topic, wait_s=0.6):
        """短暂等待图发现，判断某话题是否有发布端。"""
        deadline = time.monotonic() + wait_s
        while True:
            try:
                if self.node.count_publishers(topic) > 0:
                    return True
            except Exception:
                return False
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)

    # ---------- 订阅管理 ----------

    def _create_subscription(self, camera_id):
        """彩色流优先 compressed，深度流只用 raw。"""
        compressed_topic = self._compressed.get(camera_id)
        if compressed_topic and self._has_publisher(compressed_topic):
            from sensor_msgs.msg import CompressedImage
            sub = self.node.create_subscription(
                CompressedImage, compressed_topic,
                (lambda msg, cid=camera_id: self._on_compressed(cid, msg)),
                self._camera_qos(), callback_group=self._callback_group())
            return sub, 'compressed', compressed_topic

        from sensor_msgs.msg import Image
        raw_topic = self._cameras[camera_id]
        sub = self.node.create_subscription(
            Image, raw_topic,
            (lambda msg, cid=camera_id: self._on_image(cid, msg)),
            self._camera_qos(), callback_group=self._callback_group())
        return sub, 'raw', raw_topic

    def subscribe(self, camera_id, token, fps, callback):
        """订阅相机；callback(jpeg_bytes, width, height, stamp_sec, jpeg_size)。"""
        if not self.available:
            return False, 'cv2 未安装'
        if camera_id not in self._cameras:
            return False, f'未知相机 {camera_id}'

        # 订阅创建必须串行：并发创建后再从 WebSocket 线程 destroy 掉多余 sub
        # 会触发 "cannot use Destroyable because destruction was requested"，
        # 直接杀死 ROS 执行器（关节/相机回调全停）。
        with self._create_lock:
            with self._lock:
                entry = self._entries.get(camera_id)
            if entry is None:
                try:
                    sub, transport, topic = self._create_subscription(camera_id)
                except Exception as exc:
                    return False, f'订阅失败：{exc}'
                with self._lock:
                    entry = {
                        'sub': sub,
                        'transport': transport,
                        'topic': topic,
                        'viewers': {},
                        'lastFrameAt': 0.0,
                        'queue': deque(maxlen=1),
                        'cond': threading.Condition(),
                        'stop': threading.Event(),
                        'thread': None,
                        'dropped': 0,
                    }
                    self._entries[camera_id] = entry
                    self.log(f'[camera] 订阅 {topic}（{transport}）')

                thread = threading.Thread(
                    target=self._camera_worker, args=(camera_id, entry),
                    name=f'camera-worker-{camera_id}', daemon=True)
                entry['thread'] = thread
                thread.start()

        with self._lock:
            current = self._entries.get(camera_id)
            if current is None:
                return True, ''
            current['viewers'][token] = {
                'cb': callback,
                'fps': max(1, min(30, int(fps or DEFAULT_FPS))),
                'last': 0.0,
            }
        return True, ''

    def unsubscribe(self, camera_id, token):
        # 只摘掉观看者，**不在 WebSocket 线程销毁 rclpy subscription**。
        # 底层订阅保留并复用：相机最多 6 路，常驻成本可接受；销毁统一留到
        # shutdown()（进程退出）执行，避免与执行器中的回调并发触发 use-after-free。
        empty = False
        with self._lock:
            entry = self._entries.get(camera_id)
            if entry is None:
                return
            if token in entry['viewers']:
                entry['viewers'].pop(token, None)
                empty = not entry['viewers']
                self.log(f'[camera] 取消预览 {camera_id}（保留底层订阅）')
        if empty:
            with entry['cond']:
                entry['queue'].clear()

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
            dropped = entry.get('dropped', 0)
            if dropped:
                self.log(f'[camera] {entry["topic"]} worker 退出（队列丢弃 {dropped} 帧）')
        for camera_id, entry in list(self._entries.items()):
            try:
                self.node.destroy_subscription(entry['sub'])
            except Exception:
                pass
        self._entries = {}

    # ---------- 帧处理 ----------

    def _take_viewers(self, camera_id):
        """按各路 fps 节流，返回本轮要推送的 (token, callback) 列表。"""
        entry = self._entries.get(camera_id)
        if entry is None or not entry['viewers']:
            return None, []
        now = time.monotonic()
        targets = []
        with self._lock:
            for token, viewer in list(entry['viewers'].items()):
                interval = 1.0 / viewer['fps']
                if now - viewer['last'] >= interval:
                    viewer['last'] = now
                    targets.append((token, viewer['cb']))
        return entry, targets

    def _live_targets(self, camera_id, targets):
        """投递前再确认观看者仍存在，避免把过期帧推给已断开连接。"""
        with self._lock:
            entry = self._entries.get(camera_id)
            if entry is None or not entry['viewers']:
                return []
            viewers = entry['viewers']
            return [(token, cb) for token, cb in targets
                    if token in viewers and viewers[token]['cb'] is cb]

    def _deliver(self, targets, jpeg, width, height, stamp):
        # 协议里 data 是 base64 字符串（JSON 不接受 bytes）；每帧只编码一次
        try:
            data = base64.b64encode(jpeg).decode('ascii')
        except Exception:
            return
        for _token, cb in targets:
            try:
                cb(data, width, height, stamp, len(jpeg))
            except Exception as exc:
                self.log(f'[camera] 推流回调异常：{exc}')

    def _camera_worker(self, camera_id, entry):
        """每路相机一个 worker：解码/缩放/编码不占用 rclpy 执行器线程。"""
        cv2 = self._cv2
        while not entry['stop'].is_set():
            with entry['cond']:
                while not entry['queue'] and not entry['stop'].is_set():
                    entry['cond'].wait(timeout=1.0)
                if entry['stop'].is_set():
                    break
                job = entry['queue'].popleft()
            try:
                targets = self._live_targets(camera_id, job['targets'])
                if targets:
                    self._process_job(cv2, job, targets)
                    with self._lock:
                        current = self._entries.get(camera_id)
                        if current:
                            current['lastFrameAt'] = time.monotonic()
            except Exception as exc:
                self.log(f'[camera] {camera_id} worker 帧处理异常（已丢弃该帧）：'
                         f'{type(exc).__name__}: {exc}')

    def _enqueue_frame(self, camera_id, job):
        """入队最新帧；队列满时丢弃旧帧，避免追帧。"""
        entry, targets = self._take_viewers(camera_id)
        if entry is None or not targets:
            return
        job['targets'] = targets
        with entry['cond']:
            if entry['stop'].is_set() or self._stopping.is_set():
                return
            if entry['queue']:
                entry['queue'].clear()
                entry['dropped'] += 1
            entry['queue'].append(job)
            entry['cond'].notify()

    def _process_job(self, cv2, job, targets):
        if cv2 is None:
            return
        if job['kind'] == 'compressed':
            self._process_compressed(cv2, job, targets)
        else:
            self._process_image(cv2, job, targets)

    def _process_compressed(self, cv2, job, targets):
        data = job['data']
        size = _jpeg_size(data)
        if size and size[0] <= MAX_WIDTH and ('jpeg' in job['fmt'] or 'jpg' in job['fmt']):
            self._deliver(targets, data, size[0], size[1], job['stamp'])
            return
        frame = self._decode_compressed(cv2, data)
        if frame is None:
            return
        self._encode_and_deliver(cv2, targets, frame, job['stamp'])

    def _process_image(self, cv2, job, targets):
        frame = self._decode(cv2, job['encoding'], job['data'],
                             job['height'], job['width'])
        if frame is None:
            return
        self._encode_and_deliver(cv2, targets, frame, job['stamp'])

    @staticmethod
    def _stamp(msg):
        try:
            return msg.header.stamp.sec + msg.header.stamp.nanosec * 1e-9
        except Exception:
            return 0.0

    def _on_compressed(self, camera_id, msg):
        """rclpy 回调：只拷贝数据并入队，解码/编码留给 worker。

        异常必须就地吞掉：未捕获异常会冲出 rclpy.spin()，整个执行器随之退出，
        表现为 WebSocket 还活着但关节/相机回调全停。
        """
        try:
            self._enqueue_frame(camera_id, {
                'kind': 'compressed',
                'data': bytes(msg.data),
                'fmt': str(getattr(msg, 'format', '') or '').lower(),
                'stamp': self._stamp(msg),
            })
        except Exception as exc:
            self.log(f'[camera] {camera_id} compressed 入队异常（已丢弃该帧）：'
                     f'{type(exc).__name__}: {exc}')

    def _on_image(self, camera_id, msg):
        """raw 回退路径同样只做拷贝+入队。"""
        try:
            self._enqueue_frame(camera_id, {
                'kind': 'image',
                'data': bytes(msg.data),
                'encoding': msg.encoding,
                'height': int(msg.height),
                'width': int(msg.width),
                'stamp': self._stamp(msg),
            })
        except Exception as exc:
            self.log(f'[camera] {camera_id} raw 入队异常（已丢弃该帧）：'
                     f'{type(exc).__name__}: {exc}')

    def _encode_and_deliver(self, cv2, targets, frame, stamp):
        image, width, height = frame
        ok, encoded = cv2.imencode(
            '.jpg', image, [int(cv2.IMWRITE_JPEG_QUALITY), JPEG_QUALITY])
        if not ok:
            return
        self._deliver(targets, encoded.tobytes(), width, height, stamp)

    def _decode_compressed(self, cv2, data):
        try:
            import numpy as np
            image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
            if image is None:
                return None
            return self._resize(cv2, image)
        except Exception:
            return None

    def _resize(self, cv2, image):
        height, width = image.shape[:2]
        if width > MAX_WIDTH:
            scale = MAX_WIDTH / float(width)
            image = cv2.resize(image, (MAX_WIDTH, int(height * scale)),
                               interpolation=cv2.INTER_AREA)
        return image, image.shape[1], image.shape[0]

    def _decode(self, cv2, encoding, data, height, width):
        """已拷贝的图像字节 -> (BGR ndarray, width, height)。

        入参 data 必须是 bytes 拷贝，不能引用 rclpy 回调结束后可能复用的 msg.data。
        """
        try:
            if encoding in ('rgb8', 'RGB8'):
                import numpy as np
                img = np.frombuffer(data, dtype=np.uint8).reshape(height, width, 3)
                img = cv2.cvtColor(img, cv2.COLOR_RGB2BGR)
            elif encoding in ('bgr8', 'BGR8'):
                import numpy as np
                img = np.frombuffer(data, dtype=np.uint8).reshape(height, width, 3).copy()
            elif encoding in ('rgba8', 'RGBA8'):
                import numpy as np
                img = np.frombuffer(data, dtype=np.uint8).reshape(height, width, 4)
                img = cv2.cvtColor(img, cv2.COLOR_RGBA2BGR)
            elif encoding in ('bgra8', 'BGRA8'):
                import numpy as np
                img = np.frombuffer(data, dtype=np.uint8).reshape(height, width, 4)
                img = cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)
            elif encoding in ('16UC1', 'mono16', 'MONO16'):
                # Orbbec 深度（单位 mm）。按参考实现的 depth_clip_mm=4000 映射到 8bit
                # 灰度，仅用于网页预览；不参与任何测量或控制。
                import numpy as np
                depth = np.frombuffer(data, dtype=np.uint16).reshape(height, width)
                depth = np.clip(depth, 0, 4000).astype(np.float32) / 4000.0
                gray = (depth * 255.0).astype(np.uint8)
                img = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
            else:
                return None
            return self._resize(cv2, img)
        except Exception:
            return None
