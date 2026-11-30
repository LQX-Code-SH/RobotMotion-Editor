#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TienKung Pro 六路相机（头/腰/背 × RGB/深度）接入。

复用 Dex 的 CameraManager（按需订阅、compressed 优先、JPEG 推流），仅替换
话题表与类型表。深度流只订阅 raw，按 4000mm 裁剪后转灰度 JPEG 供网页预览。

真机实测话题（2026-11-26）：
  头部（本体）：/ob_camera_head/color/image_raw[ /compressed ]、/ob_camera_head/depth/image_raw
  腰部/背部（导航 Orin 192.168.41.3，orbbec_waist / orbbec_back 服务）：
    /ob_camera_waist/{color,depth}/image_raw、/ob_camera_back/{color,depth}/image_raw
  后四路无 compressed 发布端，自动回退 raw。
"""

from __future__ import annotations

from models.tienkung_dex.dex_camera import CameraManager

CAMERAS = {
    'head': '/ob_camera_head/color/image_raw',
    'head_depth': '/ob_camera_head/depth/image_raw',
    # 导航 Orin（192.168.41.3）上的 orbbec_waist / orbbec_back 服务，
    # 只有 raw 话题（无 compressed），CameraManager 会自动回退到 raw。
    'waist': '/ob_camera_waist/color/image_raw',
    'waist_depth': '/ob_camera_waist/depth/image_raw',
    'back': '/ob_camera_back/color/image_raw',
    'back_depth': '/ob_camera_back/depth/image_raw',
}

CAMERA_TYPES = {
    'head': 'color',
    'head_depth': 'depth',
    'waist': 'color',
    'waist_depth': 'depth',
    'back': 'color',
    'back_depth': 'depth',
}


class ProCameraManager(CameraManager):
    def __init__(self, node, logger=print):
        super().__init__(node, logger, cameras=CAMERAS, camera_types=CAMERA_TYPES)
