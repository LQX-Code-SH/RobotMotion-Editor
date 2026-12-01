#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Walker S2 关节映射表：URDF 关节名 <-> 限位。

数据来源（离线整理，真机需微动核对）：
- /home/liu/work/UBTECH-IL-LAB/ubt_IL/walker_s2/walker_sdk_ros2/robot_control/constants.py:104-144
- 控制话题 /mc/sdk/robot_command（JointCmd，按关节名寻址）

⚠️ 真机待核对项：
- S2 手部有两变体：V4 7DOF 手 / PGC 1DOF 夹爪（GripCmd）
- 需切换 SDK 控制器才能接收 ROS 指令
"""

# 可控关节：(urdf_name, sdk_name, lower, upper)
ARM_JOINTS = [
    ('L_shoulder_pitch_joint', 'L_shoulder_pitch_joint', -2.8274, 2.8274),
    ('L_shoulder_roll_joint', 'L_shoulder_roll_joint', -1.85, 0.0873),
    ('L_shoulder_yaw_joint', 'L_shoulder_yaw_joint', -2.8972, 2.8972),
    ('L_elbow_roll_joint', 'L_elbow_roll_joint', -2.6180, 0.0),
    ('L_elbow_yaw_joint', 'L_elbow_yaw_joint', -2.9147, 2.9147),
    ('L_wrist_pitch_joint', 'L_wrist_pitch_joint', -1.5882, 1.5882),
    ('L_wrist_roll_joint', 'L_wrist_roll_joint', -1.9897, 1.9897),
    ('R_shoulder_pitch_joint', 'R_shoulder_pitch_joint', -2.8274, 2.8274),
    ('R_shoulder_roll_joint', 'R_shoulder_roll_joint', -1.85, 0.0873),
    ('R_shoulder_yaw_joint', 'R_shoulder_yaw_joint', -2.8972, 2.8972),
    ('R_elbow_roll_joint', 'R_elbow_roll_joint', -2.6180, 0.0),
    ('R_elbow_yaw_joint', 'R_elbow_yaw_joint', -2.9147, 2.9147),
    ('R_wrist_pitch_joint', 'R_wrist_pitch_joint', -1.5882, 1.5882),
    ('R_wrist_roll_joint', 'R_wrist_roll_joint', -1.9897, 1.9897),
]

WAIST_JOINTS = [
    ('waist_yaw_joint', 'waist_yaw_joint', -2.7925, 2.7925),
    # 真机 ROS 微动已验证可控（+0.03rad 目标实际 +0.0298rad），
    # 之前误放在 PASSIVE_JOINTS 导致前端无法下发。
    ('waist_pitch_joint', 'waist_pitch_joint', -1.5533, 0.6109),
]

HEAD_JOINTS = [
    ('head_yaw_joint', 'head_yaw_joint', -1.6406, 1.6406),
    ('head_pitch_joint', 'head_pitch_joint', -0.6807, 0.5061),
]

LEG_JOINTS = [  # 运控独占，仅回读
    ('L_hip_pitch_joint', 'L_hip_pitch_joint', -3.0543, 2.7925),
    ('L_hip_roll_joint', 'L_hip_roll_joint', -0.4189, 2.6180),
    ('L_hip_yaw_joint', 'L_hip_yaw_joint', -1.3963, 4.4506),
    ('L_knee_pitch_joint', 'L_knee_pitch_joint', -2.2689, 0.0872),
    # 真机 SDK 踝关节用 inside/outside driver 命名，与 URDF 的 pitch/roll 不同，
    # 由 ankle_from_drivers / ankle_to_drivers 做双向换算（见下方 ANKLE_LINKAGE）。
    ('L_ankle_pitch_joint', 'L_ankle_driver_outside_joint', -0.5235, 1.0471),
    ('L_ankle_roll_joint', 'L_ankle_driver_inside_joint', -0.5236, 0.5236),
    ('R_hip_pitch_joint', 'R_hip_pitch_joint', -3.0543, 2.7925),
    ('R_hip_roll_joint', 'R_hip_roll_joint', -0.4189, 2.6180),
    ('R_hip_yaw_joint', 'R_hip_yaw_joint', -1.3963, 4.4506),
    ('R_knee_pitch_joint', 'R_knee_pitch_joint', -2.2689, 0.0872),
    ('R_ankle_pitch_joint', 'R_ankle_driver_outside_joint', -0.5235, 1.0471),
    ('R_ankle_roll_joint', 'R_ankle_driver_inside_joint', -0.5236, 0.5236),
]

CONTROLLABLE_GROUPS = ('arm', 'head', 'waist')

# 踝关节是并联机构：SDK 用两个独立 driver 电机，URDF 用串联 pitch/roll。
# 基础换算（demo3 旧公式的 pitch/roll 标签写反，已互换）：
#   pitch = (inside - outside) / 2
#   roll  = (inside + outside) / 2
# 真机方向标定（front 视角）：
#   pitch：L/R 均与真机相反 → 取反
#   roll ：L 与真机相反，R 正常 → 只 L 取反
# 最终：pitch = sp*(in-out)/2, roll = sr*(in+out)/2
#       inside  = sp*pitch + sr*roll, outside = sr*roll - sp*pitch
ANKLE_LINKAGE = {
    'L': {
        'inside': 'L_ankle_driver_inside_joint',
        'outside': 'L_ankle_driver_outside_joint',
        'pitch': 'L_ankle_pitch_joint',
        'roll': 'L_ankle_roll_joint',
        'pitch_sign': -1.0,
        'roll_sign': -1.0,
    },
    'R': {
        'inside': 'R_ankle_driver_inside_joint',
        'outside': 'R_ankle_driver_outside_joint',
        'pitch': 'R_ankle_pitch_joint',
        'roll': 'R_ankle_roll_joint',
        'pitch_sign': -1.0,
        'roll_sign': 1.0,
    },
}
# driver 电机限位（motion 板 transmissions.yaml），换算后需钳制在此范围内。
ANKLE_DRIVER_LIMITS = {
    'inside': (-1.1868, 0.6632),
    'outside': (-0.6632, 1.1868),
}
_ANKLE_URDF_TO_SIDE = {}
for _side, _pair in ANKLE_LINKAGE.items():
    _ANKLE_URDF_TO_SIDE[_pair['pitch']] = _side
    _ANKLE_URDF_TO_SIDE[_pair['roll']] = _side
_ANKLE_DRIVER_INDEX = {}
for _side, _pair in ANKLE_LINKAGE.items():
    _ANKLE_DRIVER_INDEX[_pair['inside']] = (_side, 'inside')
    _ANKLE_DRIVER_INDEX[_pair['outside']] = (_side, 'outside')


def ankle_side_for_urdf(name):
    """URDF 踝关节名 → 'L'/'R'，非踝关节返回 None。"""
    return _ANKLE_URDF_TO_SIDE.get(name)


def ankle_driver_role(sdk_name):
    """SDK driver 名 → (side, role)，非 driver 返回 None。"""
    return _ANKLE_DRIVER_INDEX.get(sdk_name)


def ankle_from_drivers(inside, outside, side):
    """(inside, outside) 电机角 → (pitch, roll) URDF 角（含方向符号）。"""
    pair = ANKLE_LINKAGE[side]
    sp, sr = pair['pitch_sign'], pair['roll_sign']
    return sp * (inside - outside) / 2.0, sr * (inside + outside) / 2.0


def ankle_to_drivers(pitch, roll, side):
    """(pitch, roll) URDF 角 → (inside, outside) 电机角（含方向与限位）。"""
    pair = ANKLE_LINKAGE[side]
    sp, sr = pair['pitch_sign'], pair['roll_sign']
    inside = sp * pitch + sr * roll
    outside = sr * roll - sp * pitch
    ilo, ihi = ANKLE_DRIVER_LIMITS['inside']
    olo, ohi = ANKLE_DRIVER_LIMITS['outside']
    return max(ilo, min(ihi, inside)), max(olo, min(ohi, outside))


def _to_joint_table(rows, sdk_id_start=1):
    """把 (urdf, sdk_name, lower, upper) 转成协议层期望的五元组格式。
    Walker 按关节名寻址无数字 ID，这里用递增占位 ID（仅用于 welcome 元数据）。
    """
    return [(sdk_id_start + i, sdk, urdf, lo, hi)
            for i, (urdf, sdk, lo, hi) in enumerate(rows)]


# 预览 URDF 里有、但 SDK 不暴露可控通道的关节。
# 只在 welcome 中声明为 controllable=False，避免前端把预览关节误判为
# “真机上不存在”；它们不会进入 BY_URDF，因此不会下发，也不参与状态解析。
PASSIVE_JOINTS = [
    ('left_R_gripper_joint', 'left_R_gripper_joint', 0.0, 0.025),
    ('left_L_gripper_joint', 'left_L_gripper_joint', 0.0, 0.025),
    ('right_R_gripper_joint', 'right_R_gripper_joint', 0.0, 0.025),
    ('right_L_gripper_joint', 'right_L_gripper_joint', 0.0, 0.025),
]

JOINT_TABLE = {
    'arm': _to_joint_table(ARM_JOINTS, 1),
    'head': _to_joint_table(HEAD_JOINTS, 50),
    'waist': _to_joint_table(WAIST_JOINTS, 60),
    'leg': _to_joint_table(LEG_JOINTS, 70),
    'other': _to_joint_table(PASSIVE_JOINTS, 90),
}
ALL_GROUPS = tuple(JOINT_TABLE)

BY_URDF = {}
BY_NAME = {}
for _group, _rows in (('arm', ARM_JOINTS), ('head', HEAD_JOINTS),
                      ('waist', WAIST_JOINTS), ('leg', LEG_JOINTS)):
    for _urdf, _sdk, _lo, _hi in _rows:
        _entry = {'group': _group, 'urdf': _urdf, 'sdk_name': _sdk,
                  'lower': _lo, 'upper': _hi}
        BY_URDF[_urdf] = _entry
        BY_NAME[_sdk] = _entry


def clamp(name, value):
    entry = BY_URDF.get(name)
    if not entry:
        return value
    return max(entry['lower'], min(entry['upper'], value))


def urdf_joint_names():
    return list(BY_URDF.keys())


def joint_descriptors():
    descriptors = []
    for name, entry in BY_URDF.items():
        descriptors.append({
            'name': name, 'type': 'revolute',
            'lower': entry['lower'], 'upper': entry['upper'],
            'group': entry['group'], 'sdkName': entry['sdk_name'],
            'controllable': entry['group'] in CONTROLLABLE_GROUPS,
        })
    return descriptors


# 真机 SDK 的 17 维 BODY_JOINT_NAMES 顺序（elbow 在前）。
# 来源：Thinker-IL-LAB/.../robot_control/constants.py:104-122
BODY_JOINT_NAMES = [
    'L_elbow_roll_joint', 'L_elbow_yaw_joint',
    'L_shoulder_pitch_joint', 'L_shoulder_roll_joint', 'L_shoulder_yaw_joint',
    'L_wrist_pitch_joint', 'L_wrist_roll_joint',
    'R_elbow_roll_joint', 'R_elbow_yaw_joint',
    'R_shoulder_pitch_joint', 'R_shoulder_roll_joint', 'R_shoulder_yaw_joint',
    'R_wrist_pitch_joint', 'R_wrist_roll_joint',
    'head_pitch_joint', 'head_yaw_joint', 'waist_yaw_joint',
]

# SDK 手部关节名（short，带 left_/right_ 前缀）。真机按名寻址必须用这一组。
# 来源：Thinker-IL-LAB/.../robot_control/constants.py:188-206
SDK_HAND_JOINTS = {
    'left': [
        'left_thumb_swing', 'left_thumb_mcp', 'left_thumb_pip',
        'left_index_mcp', 'left_middle_mcp', 'left_ring_mcp', 'left_little_mcp',
    ],
    'right': [
        'right_thumb_swing', 'right_thumb_mcp', 'right_thumb_pip',
        'right_index_mcp', 'right_middle_mcp', 'right_ring_mcp', 'right_little_mcp',
    ],
}
V3_HAND_CHANNELS = 6
V4_HAND_CHANNELS = 7

# 手限位 (rad)，键为 SDK 短名（去 left_/right_ 前缀）。
# 来源：Thinker-IL-LAB/.../robot_control/constants.py:148-156
HAND_LIMITS = {
    'thumb_swing': (0.0, 2.11),
    'thumb_mcp': (0.0, 1.85),
    'thumb_pip': (0.0, 1.09),
    'index_mcp': (0.0, 1.71),
    'middle_mcp': (0.0, 1.71),
    'ring_mcp': (0.0, 1.71),
    'little_mcp': (0.0, 1.71),
}

# 归一化 0..1 → SDK 关节角（rad）。HAND_LIMITS 的顺序即通道顺序。
def sdk_hand_names(side, channels=V4_HAND_CHANNELS):
    names = SDK_HAND_JOINTS.get(side) or SDK_HAND_JOINTS['left']
    if channels == V3_HAND_CHANNELS:
        # V3 没有 thumb_pip，不能简单取前 6 个（那样会漏掉 little_mcp）
        return [n for n in names if not n.endswith('_thumb_pip')]
    return names[:channels]


def sdk_hand_positions(side, values, channels=V4_HAND_CHANNELS):
    names = sdk_hand_names(side, channels)
    out = []
    for i, name in enumerate(names):
        lo, hi = HAND_LIMITS.get(name.split('_', 1)[1], (0.0, 1.71))
        raw = float((values or [0.0])[i] if i < len(values or []) else 0.0)
        raw = max(0.0, min(1.0, raw))
        out.append(lo + (hi - lo) * raw)
    return out


def hands_joint_map(vendor, side, channels=V4_HAND_CHANNELS):
    """手通道 → URDF 关节名（前端 jointMap 用）。

    URDF 手部关节是 Cmp/Mpp/Ip 命名，与 SDK 的 swing/mcp/pip 不同；
    这里按 6/7 通道给出与 SDK 顺序对齐的 URDF 名（微动验证后如顺序不同需调整）。
    """
    prefix = 'L' if side == 'left' else 'R'
    all_names = [
        f'{prefix}_thumb_cmp_joint',
        f'{prefix}_thumb_mpp_joint',
        f'{prefix}_thumb_ip_joint',
        f'{prefix}_index_mpp_joint',
        f'{prefix}_middle_mpp_joint',
        f'{prefix}_ring_mpp_joint',
        f'{prefix}_little_mpp_joint',
    ]
    if channels == V3_HAND_CHANNELS:
        return [all_names[0], all_names[1], all_names[3], all_names[4],
                all_names[5], all_names[6]]
    return all_names
