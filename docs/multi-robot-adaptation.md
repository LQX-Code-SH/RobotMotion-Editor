# 多机型适配与安装方案

> 目标：在现有 TienKung Dex 已打通的基础上，以最小代码改动接入 TienKung Pro / Walker S2 / Walker C1，并保证现有功能零回归。
>
> 状态：阶段 0/1 已实施并回归通过；机型适配已按 `bridge/dex/models/<机型>/` 分目录整理。
> TienKung Pro 已在本机（Ubuntu 22.04 / Humble / `ROS_DOMAIN_ID=0`）完成真机核对，
> 控制/状态、灵巧手、头部相机（RGB/深度）、关节面板（每手仅 6 个主动自由度）与 `.deb`
> 安装包均已打通；腰/背相机因跨机 DDS 大帧分片重组失败，已从前端下架（链路修复后再恢复）。
> **S2 桥接适配已完成（离线单测通过），待真机微动验证**；C1 仍为离线骨架，后续适配。
> S2 部署目标是 ARM 容器 `ubt-11-3`（vision 板）；半身开发者模式按固件能力自动显示/隐藏。

## 1. 背景与现状

### 1.1 当前架构

```
浏览器 (:3000)
 ├─ 机型预览：robot/index.json → robot/<model>/model/urdf/*.urdf
 └─ 真机控制：RobotBridgeClient.js（协议 v1，WS 三通道）
        ├─ 直连 ws://<ip>:8081/8082/8083
        └─ 经 station :8090 代理
              │
机器人端桥接（两套实现）
 ├─ Python：bridge/dex/         ← .deb 实际安装，Dex 真机路径
 │    DexBridge（协议层）+ DexRobot / create_hands / CameraManager（后端）
 └─ Node：bridge/robot-server.js ← 不进 .deb，开发/调试/SDK 接缝
      BaseAdapter + MockAdapter / UbtechAdapter
```

关键事实：

- `scripts/build-deb.sh:36-39` 只把 `bridge/dex/*.py` 打进包，Node 栈不参与生产
- 所有机型共用**一个** `robot-editor_<版本>_<架构>.deb`，靠 `/etc/robot-editor/bridge.conf` 的 `BRIDGE_MODEL` / `BRIDGE_HAND` / `ROS_SETUP` 区分
- `bridge/deploy/manifest.json` 里四个型号的 `package` 字段都指向同一个通配包

**机型适配目录（已实施）**：协议层入口 `bridge/dex/dex_bridge.py` 保持原位（打包/管理脚本引用不变），
机型专属实现按目录分类：

```
bridge/dex/
  dex_bridge.py              # 协议层：WS / UDP / 消息路由，机型无关
  models/
    __init__.py              # 机型注册表 model → 目录；bootstrap() 注入 sys.path
    tienkung_dex/            # Dex（已打通）：joint_map / dex_robot / dex_hands / dex_camera / backend.py
    tienkung_pro/            # Pro（已适配）：joint_map / pro_robot / pro_hands / pro_camera / backend.py
    walker_s2/               # S2（适配完成）：joint_map / backend.py / s2_camera.py（PGC 夹爪 + shm_msgs 相机）
    walker_c1/               # C1（骨架，后续适配）：joint_map / backend.py
    _walker_common/          # Walker 家族共享 walker_robot / walker_hands / developer_mode
```

每个机型目录的 `backend.create_backends(node, args, log)` 返回 `(robot, hands, cameras)`，
协议层只调这个统一入口。`build-deb.sh` 递归打包 `models/`，入口路径不变。

### 1.2 代码混乱的根源

不是"缺少统一 Backend 接口"，而是**机型元数据散落且硬编码在协议层**：

| 位置 | 问题 |
|---|---|
| `bridge/dex/dex_bridge.py:577-616` | `displayName`/`vendor`/`adapter`/`controllableGroups`/`legLocked` 写死 |
| `bridge/dex/dex_bridge.py:879-889` | `beacon_payload()` 同样写死 `displayName` |
| `scripts/generate-robot-index.mjs:17-45` | `endEffectorOf()` 按机型名 `if` 分支 |
| `robot/<机型>/profile.json` | 已有 `vendor`/`displayName`/`joints`，但 Python 栈不读 |

Node 栈会从 profile 读（`bridge/robot-server.js:132-147`），Python 栈写死，两套行为不一致。

## 2. 机型调研结论

参考仓库：`/home/liu/work/UBTECH-IL-LAB/`（Thinker-IL-LAB，Isaac Sim + LeRobot）。

### 2.1 两大控制家族

| 维度 | TienKung Dex（现状） | TienKung Pro | Walker S2 | Walker C1 |
|---|---|---|---|---|
| 消息族 | `ros2_bridge_msgs` `ArmCtrl` | `bodyctrl_msgs` `CmdSetMotorPosition` | `mc_task_msgs` `RobotCommand` | 同 S2（独立工作空间） |
| 寻址 | 电机 ID `uint16` | 电机 ID `uint16` | **关节名字符串** | 关节名字符串 |
| 控制字段 | `pos/spd/cur/kp/kd/tor` | 仅 `pos/spd/cur`（spd 单位 rpm） | `control_mode=2` + `position/velocity/effort` | 同 S2 |
| 话题 | `/arm/cmd` `/head/cmd` `/waist/cmd` | `/arm/cmd_pos` 等 | `/mc/sdk/robot_command` | 同 S2 |
| 状态 | `/robot_state` 聚合 | `/arm/status` 等分路 | `/mc/sdk/robot_state` | 同 S2 |
| 频率 | 调用方持续 20~50Hz | 同左 | bridge 内部 300Hz 轨迹，末帧保持 | 末帧只发一次 |
| 手 | Inspire 13 码值 / BrainCo 6 电机 | 6 通道 `JointState` | V4 7DOF 手、PGC 1DOF 夹爪、clamp、none | 6 通道压缩手 |
| 相机 | 4 路普通图像 | head RGB+depth | 多路 `shm_msgs/Image*` | 单目 `Image6m` |
| 安全 | 监听急停话题 | 话题控制模式 | SDK 控制器切换 | **必须 `half_sdk`** |
| 环境 | Ubuntu 24.04 + Jazzy + Py3.12 | Ubuntu 22.04 + Humble + Py3.10 | 同 Pro | 同 Pro |

**结论**：没有跨机型统一 SDK。UBTECH-IL-LAB 各插件明确"独立维护、不同 Python 环境、ZMQ + JSON 通信"，关节表在多个 `constants.py` 重复。

### 2.2 模型资源已就位

`robot/` 下四个机型目录齐全，`profile.json` 含完整关节定义。URDF 与 UBTECH 侧同名同大小。关节命名分两派：

- TienKung 系列：`shoulder_pitch_l_joint`（部位 + `_l`/`_r` 后缀）
- Walker 系列：`L_shoulder_pitch_joint`（`L_`/`R_` 前缀）

SDK 常量层手部差异更大：`L_thumb_cmp_joint` ↔ SDK `left_thumb_swing`，且通道数 10 vs 6。控制层必须建立显式映射，不能假设名称一致。

### 2.3 依赖环境不兼容

- Dex 是 Jazzy/Py3.12（Thor 免容器），其余是 Humble/Py3.10，**产物不兼容**
- Walker 消息包需源码 colcon 编译，只有 `bodyctrl_msgs` 有 x86 预编译 deb
- S2 与 C1 消息包名相同（`mc_task_msgs`），C1 必须用独立工作空间 + `WALKER_C1_ROS_WS`
- `ROS_DOMAIN_ID` 真机 0、仿真 146，多机型同网段须隔离

### 2.4 末端执行器现状：两条未关联的链路

| 链路 | 来源 | 决定什么 | 证据 |
|---|---|---|---|
| 预览维度 | 机型下拉 `型号-末端`（如 `walker-tienkung-dex-inspire`） | 只加载哪个 URDF | `scripts/generate-robot-index.mjs:17-45` 从文件名派生；`RobotCatalogUI.js:79-83` |
| 控制维度 | welcome 的 `hands.vendor` | 真机末端类型与通道换算 | `dex_bridge.py:578` 探测；`RobotConnectionUI.js:474-488` `planHandMove` |

两者**没有一致性校验**：选了 `inspire` 预览但真机接 `brainco`，只在 `validateJointMatch()` 打一条 warning，不阻断（`RobotConnectionUI.js:791-803`）。后果是把 Inspire 的 13 通道归一化值套到 BrainCo 的 6 电机上，手指动作错乱。

各机型末端对照（类型命名见 4.2.1）：

| 机型 | 预览变体 | 真机末端类型 | 控制通道 | 语义 |
|---|---|---|---|---|
| Dex | `base` / `brainco` / `brainco-6dfts` / `inspire` / `inspire-6dfts` | `inspire-13-code`、`brainco-6-raw`、`none` | `/{side}_hand/angle_set`、`/{side}_hand/set_motor_multi` | 多指归一化数组 0..1；6dfts 变体沿用相同末端协议 |
| S2 | `clamp` / `gripper` / `hand_v3` / `hand_v4` / `noactuator` | `walker-6-mcp`、`pgc-gripper`、`none` | 手 `/mc/{side}_hand/command` `JointCommand`；夹爪 `/ecat/{side}_grip/cmd` `GripCmd` | **夹爪是 1 DOF 标量**，不是多通道归一化 |
| C1 | `walker_c1` / `walker_c1_with_hands` | `walker-6-mcp`、`none` | `/mc/{side}_hand/command` | 6 通道，短名 `left_thumb_swing` 等 |
| Pro | `tienkung_pro_with_hands` | `pro-6-norm` | `/inspire_hand/ctrl/{side}_hand` `JointState` | 6 通道归一化 0..1 |

**关键**：同为"6 通道"的 Pro 与 Walker 是不同协议与不同 `jointMap` 顺序，不能用同一个类型名，否则前端换算错位。

## 3. 设计原则

| 原则 | 落地方式 |
|---|---|
| 单一真相源 | 机型元数据只在 profile.json 定义，welcome/beacon/前端由它派生 |
| 开闭原则 | 新机型 = 加目录 + 加配置，不改 `endEffectorOf()`、不改 welcome 代码 |
| 接口隔离 | 用 `capabilities` 声明能力，按能力路由，而非统一胖接口 |
| 依赖倒置 | 协议层只依赖能力接口，不依赖具体 SDK 类 |
| 末端与机型解耦 | 末端执行器是**独立维度**，机型 × 末端自由组合；末端类型由协议+单位命名，不由机型名或通道数推断 |
| 先收敛后抽象 | 目前只有一个真机栈跑生产，不做跨栈大重构；夹爪方案等阶段 3 真正遇到时再定 |

**明确不做的三件事**：

1. 不统一 Node / Python 两套协议栈——定位不同（开发接缝 vs 生产），统一成本高收益低
2. 不抽 `bridge/core/` 目录——目前只有一个真机实现，抽象无消费者
3. 不做 12 方法统一 Backend 接口——S2/C1 没有 trajectory 状态机，C1 没有夹爪，Pro 手通道不同，会得到大量空实现

## 4. 修订方案

### 4.1 阶段 0 — 元数据收敛（零回归前提）

**profile.json 扩展**：

```json
{
  "model": "walker-tienkung-dex",
  "vendor": "UBTech",
  "displayName": "Walker TienKung Dex",
  "bridge": {
    "backend": "dex",
    "displayName": "TienKung Dex",
    "capabilities": {
      "jointGroups": ["arm", "head", "waist"],
      "trajectory": true,
      "hands": true,
      "cameras": 4,
      "estop": true,
      "legLocked": true,
      "releaseAfterS": 5
    }
  },
  "assets": {
    "urdf": "model/urdf/tienkung_dex_inspire.urdf",
    "variants": [
      "model/urdf/tienkung_dex_base.urdf",
      "model/urdf/tienkung_dex_brainco.urdf",
      "model/urdf/tienkung_dex_inspire.urdf"
    ],
    "endEffectors": {
      "inspire-13-code": {
        "label": "因时 RH56（13 通道）",
        "channels": 13,
        "unit": "code-0.1deg",
        "urdf": "model/urdf/tienkung_dex_inspire.urdf",
        "jointMap": "hands/inspire_channels.json"
      },
      "brainco-6-raw": {
        "label": "BrainCo（6 电机）",
        "channels": 6,
        "unit": "norm-1to1000",
        "urdf": "model/urdf/tienkung_dex_brainco.urdf",
        "jointMap": "hands/brainco_channels.json"
      }
    }
  }
}
```

**两个字段的职责必须分清**（上一版在此处自相矛盾）：

- `capabilities.hands`：**布尔**，仅表示"该机型是否有手部控制通道"，供协议层决定 `hand_targets` 是 ack 还是 error
- `assets.endEffectors`：**机型支持的可选末端清单**（协议类型、通道数、单位、URDF、jointMap），供前端做类型匹配与换算
- 当前真机**实装**末端由 welcome 的 `hands.type` 报告，不从机型名或 channel 数推断

**两个末端标识必须分清**（否则会破坏机型索引）：

- `variants[].endEffector`（或旧格式文件名派生）：**预览短名**，如 `inspire` / `brainco`，只用于 `index.json` 的机型变体 id（`walker-tienkung-dex-inspire`），不可改成协议类型名
- `assets.endEffectors` 的 key + welcome 的 `hands.type`：**协议类型名**，如 `inspire-13-code`，用于换算策略与错配校验
- 生成器把 `Object.keys(endEffectors)` 作为 additive 字段 `endEffectorTypes` 写进每个 index 条目，供前端比对 welcome 的 `hands.type`

**代码改动**：

- `scripts/generate-robot-index.mjs` 的 `endEffectorOf()`：同时接受字符串数组（旧格式，回退到原启发式）和对象数组（新格式，读 `endEffector`）——保证现有四份 profile 不改也能工作
- `dex_bridge.py` welcome/beacon 的 `displayName`/`adapter` 从 `profile.bridge` 读；读不到时用内置默认值，**不让桥接启动失败**
- welcome 增加 `capabilities`（机型级）与 `hands.type`（实装末端类型）；前端忽略未知字段

**关键约束**：welcome 的 `joints` **保持** `joint_descriptors()` 来源，不要用 profile.json 替换。原因见第 5 节。

### 4.2 阶段 1 — 能力协商

协议层按 `capabilities` 决定 ack 还是 error：

- `capabilities.trajectory` 为 false 时，`play_trajectory` 返回不支持
- `capabilities.hands` 为 **false** 时，`hand_targets` 返回不可用（此处读 4.1 的布尔字段，不读 `assets.endEffectors`）
- `capabilities.cameras` 为 0 时，不注册相机通道

前端按 `capabilities` 显示/隐藏控制面板，按 `hands.type` 选择末端换算策略，不再靠机型字符串判断。

### 4.2.1 末端执行器适配（横切关注点）

末端不是机型的附属字符串，而是**独立的正交维度**。设计分三层。

**第一层：声明（profile.json）**

- `assets.endEffectors`：机型**支持**的末端类型清单（协议类型 / 通道数 / 单位 / URDF / jointMap）
- `assets.variants[].endEffector`：每个预览变体绑定一个末端类型
- 末端类型名**必须包含协议与单位**，不能只写通道数。命名表：

| 类型名 | 机型 | 通道 | 单位 / 协议 | jointMap 来源 |
|---|---|---|---|---|
| `inspire-13-code` | Dex | 13 | 0.1° 角码，逐通道上下限（`INSPIRE_CHANNELS`） | `hands_joint_map('inspire')` |
| `brainco-6-raw` | Dex | 6 | 1~1000 电机码（0 为合法反馈=全伸） | `hands_joint_map('brainco')` |
| `pro-6-norm` | Pro | 6 | `JointState` 归一化 0..1 | Pro 侧 6 关节名 |
| `walker-6-mcp` | S2 / C1 | 6 | `JointCommand`，短名 | `left_thumb_swing` 等压缩通道 |
| `pgc-gripper` | S2 | 1 | `GripCmd` 行程标量 | 单元素（复用现有数组路径） |
| `none` | 各 | 0 | 不可控 | — |

**第二层：协商（welcome）—— `hands.type` 的来源必须定死**

`hands.type` 由**桥接后端的 `describe()` 直接返回**，后端知道自己实现的协议类型。核实当前代码：

`bridge/dex/models/tienkung_dex/dex_hands.py`：

```python
    def describe(self):
        return {
            'vendor': self.vendor,
```

`describe()` 目前只返回 `vendor`/`sides`，**没有 `type`**。因此需要在 `BaseHands.describe()` 抽象出 `type` 字段，各后端自行声明：

- `InspireHands.describe()` → `type: 'inspire-13-code'`
- `BrainCoHands.describe()` → `type: 'brainco-6-raw'`
- `NoHands.describe()` → `type: 'none'`
- `FakeHands.describe()`（`dex_bridge.py:330` 的 `vendor='mock'`）→ `type: 'mock-6'`，前端校验时视为通配并提示"dry-run 模式，跳过末端匹配"

**不由前端从 `vendor` 映射**——因为 `vendor='mock'` 无法映射，且同一 vendor 可能有多种单位口径。

前端握手后比对：

- `welcome.hands.type` ∈ `profile.assets.endEffectors` 的键，或为 `mock-*` → 合法
- 不在清单内或为 `none` → 禁用手部 UI，提示"当前真机末端与所选预览末端不匹配"
- 预览变体切换时重新校验，不阻断上肢关节控制

**第三层：换算（桥接后端 + 前端）**

- 桥接：`BaseHands` + `create_hands(node, vendor, log)` 工厂已是抽象点（`dex_hands.py:125-130,329-337`）。新末端实现同一接口（`describe` / `get_state` / `set_normalized` / `clear_error`），在工厂注册即可，协议层不动
- 前端：`handPoseFromState()` / `planHandMove()`（`robotMotion.js:325-403`）按 `jointMap` 数组逐通道换算，`normalizeJointValue()` / `denormalizeJointValue()` 做 0..1 ↔ 关节限位映射
- **夹爪 `pgc-gripper` 无需专门的标量分支**（实施中修正了原判断）：`jointMap` 为单元素，映射到 URDF 主动指 `*_L_gripper_joint`。四个夹爪关节行程统一为 `0~0.025`，`0`=完全张开、`0.025`=闭合；`*_R_gripper_joint` 的 `axis` 取 `(0,-1,0)`，数值与 L 指相同、`mimic multiplier=1`，两指物理方向相反。前端沿用"归一化 0=张开、1=闭合"口径；桥接侧 `_GripperHands` 反向映射到设备 `GripCmd.pos`：`0.05`=张开、`0`=闭合。已加单测固化此约定

**校验时机**：握手（防错配）→ 预览变体切换（重校验）→ 下发前（通道数一致性，见 `RobotConnectionUI.js:474-488`）。

### 4.2.2 强脑手（BrainCo Revo2）真机适配口径（2026-11-25）

真机已从因时 RH56 换成强脑 Revo2，实测接口与口径：

| 项 | 值 |
|---|---|
| 驱动节点 | `/brinco_hand/{left,right}_hand`（注意厂商拼写是 brinco） |
| 指令 | `/left_hand/set_motor_multi`、`/right_hand/set_motor_multi`（`brainco_hand_msgs/msg/SetMotorMulti`，mode=1 位置） |
| 反馈 | `/left_hand/motor_status`、`/right_hand/motor_status`（`MotorStatus.positions`，约 30Hz，QoS RELIABLE/VOLATILE） |
| 通道顺序 | `thumb_flex / thumb_rotate / index / middle / ring / pinky` |
| 指令域 | 1~1000（1=完全伸直，1000=完全弯曲） |
| 反馈域 | 0~1000；**0 是合法全伸**，**65535 是空闲/忙无效帧** |
| 服务 | 同名 `set_motor_multi` srv 与 `get_device_info` srv；桥接走 msg 话题 |

桥接侧适配要点（`bridge/dex/models/tienkung_dex/dex_hands.py`）：

1. **auto 探测按 ROS 图判断**：真机同时安装 `inspire_hand_msgs` 与 `brainco_hand_msgs`，"包能 import"不能区分手型。`detect_hand_vendor()` 以指令话题的**订阅者数量**为准（订阅者就是驱动进程），探测不到才回退到包探测。
2. **反馈解析必须走 `_to_list`**：驱动用 numpy 构造消息时 `positions` 是 ndarray，`value or []` 会抛 "truth value of an array is ambiguous"，回调被静默吞掉、状态永远停在初值（真机实测复现）。0 保留、>1000 视为无效并保留上一有效值。
3. **未收到反馈时也返回完整通道数**（6 / 13），避免前端按 1 个通道换算。
4. **显式 `--hand brainco` 初始化失败只降级手部**，不阻断上肢与相机。

默认配置（真机现状，换手后必须同步）：

- `robot/walker-tienkung-dex/profile.json`：`assets.urdf` 与 `assets.variants[brainco].default` 指向 brainco（预览默认），`bridge.deploy.hand = "auto"`（按话题探测真机手型，未装末端 → NoHands）。
- `packaging/robot-editor.conf`：不写死手型；机型默认 `BRIDGE_HAND=auto` 由 `bridge.default` 提供，现场真装手型才需要覆盖。
- `bridge/deploy/manifest.json` 由 profile 生成，`tienkung_dex.config.BRIDGE_HAND` 自动跟随。

前端只告警不自动切换：`validateEndEffector()` 发现真机 `hands.type` 不在预览变体清单时，禁用手部控制并打印警告，提示用户在左上角机型下拉中手动选择匹配变体；预览机型完全由用户决定。手部关节（含 URDF mimic 的 distal/dip 与 S2 夹爪随动指）不再参与 `validateJointMatch()`，避免假告警。

**启动期自动识别（无感换手）**

换手必须关机，因此手型只在启动阶段判定一次，不做运行期巡检/热切换：

1. `BRIDGE_HAND=auto`（出厂默认）：`detect_hand_vendor()` 立即探测一次，未命中则每 0.5s 重试，
   总窗口 `--hand-probe-timeout`（默认 45s）。真机实测手部驱动比桥接晚约 21s 起来
   （`hand_dispatch.launch.py` 11:44:10 → `brainco_hand` 11:44:26，桥接 11:44:05），窗口有 2 倍余量。
2. 命中即建；超时则 `NoHands`（手部禁用、上肢与相机照常），**不再回退到"消息包可导入"探测**
   ——两套包常同时安装，那种回退必然偏向 BrainCo，换手后会静默用错协议。
3. 两套消息包都没装（无手机型）时直接跳过探测，不白等窗口。
4. 等待用 `threading.Event` 实现，SIGTERM 立即打断，避免 `robot-editor stop/restart` 卡到
   systemd `TimeoutStopSec`。
5. 显式 `--hand brainco|inspire` 为锁定值，不探测不等待（自动识别异常时保底）。

代价：开机后等待窗口内控制端口尚未监听，此时网页点"连接"会被拒；前端会提示"桥接可能仍在启动"。
正常 `restart`（驱动已在）约 2s 命中，无感。`robot-editor.service` 增加
`After/Wants=humanoid-launch.service`，只减少等待、不替代探测窗口。

### 4.3 阶段 2 — 接 TienKung Pro 验证

**依赖**：阶段 0/1 已完成（profile 扩展与能力协商已落地）。以下条件满足后，本阶段**只新增文件，不改已有代码文件**：

- `bridge/backends/tienkung_pro/joint_map.py`（关节 ID ↔ URDF 名 ↔ 限位，复用现有结构）
- `bridge/backends/tienkung_pro/pro_robot.py`（`CmdSetMotorPosition` 发布 + `MotorStatusMsg` 订阅，注意 spd 单位 rpm）
- `bridge/backends/tienkung_pro/pro_hands.py`（6 通道 Inspire `JointState`，实现 `BaseHands` 接口，`describe()` 返回 `type: 'pro-6-norm'`）
- `robot/walker-tienkung-pro/profile.json` 增加 `assets.endEffectors.pro-6-norm` 与变体绑定

不改已有代码文件——这是检验开闭原则是否做到的标准。

真机 welcome 报 `hands.type: pro-6-norm`、预览变体 `tienkung_pro_with_hands` 绑定 `pro-6-norm`，即通过校验。

关节 ID 参考 `ubt_sim/teleoperation/control/tienkung_pro/constants.py:7-35`：头 1/2/3、左臂 11-17、右臂 21-27、腰 31、腿 51-56/61-66。

### 4.4 阶段 3 — Walker 系列

Walker 家族可直接借鉴 UBTECH 侧 `ros2_walker_c1_bridge.py` + `chunk_processor.py` + `constants.py`（真机闭环已完成）。重点：

- S2/C1 按关节名控制，需建立 URDF 名 ↔ `JointCmd.name` 映射
- C1 必须 `half_sdk` 模式，否则收不到 ROS 指令
- 手部通道数 6 vs URDF 10，需压缩映射
- 相机用 `shm_msgs/Image*`，走现有 relay 转 JPEG

末端执行器是本阶段的重点差异（S2 有 5 种变体）：

| 末端类型 | 类型名 | 通道 | 控制话题 | 桥接实现 | 前端换算 |
|---|---|---|---|---|---|
| V4 7DOF 手 | `walker-7-mcp` | 7 | `/mc/{side}_hand/command` `JointCommand` | `WalkerHands`（按名寻址 + `names[]`，rad 限位换算） | 多指数组（现有路径） |
| V3 手 | `walker-6-mcp` | 6 | 同上 | 同上（跳过 `thumb_pip`） | 同上 |
| PGC 夹爪 | `pgc-gripper` | 1 | `/ecat/{side}_grip/cmd` `GripCmd` | `_GripperHands`（`pos/vel/force/init/mode`，真机待核开合方向） | 复用现有数组路径（4.2.1） |
| clamp | `none`（不可控） | 0 | — | 不实现 | 禁用手部 UI |
| 无末端 | `none` | 0 | — | 不实现 | 禁用手部 UI |

- `assets.variants` 的 5 个 S2 URDF 各自绑定上表末端类型；`noactuator` 与 `clamp` 归为 `none`
- C1 的 `walker_c1.urdf` 预览变体绑定 `none`，`walker_c1_with_hands.urdf` 绑定 `walker-6-mcp`
- 夹爪桥接骨架 `_GripperHands` 已备在 `models/walker_s2/backend.py`，前端复用现有数组路径（无需标量分支）；真机只需核对 `GripCmd` 话题与行程口径

真机实装末端由桥接启动时探测（S2 需切 SDK 控制器 / C1 需 `half_sdk`），握手时与用户所选预览变体的绑定类型比对，不一致则禁用手部控制并提示，不阻断上肢。S2 的 `BRIDGE_HAND=auto` 先探 `/ecat/{left,right}_grip/state`（DH/PGC 夹爪），无夹爪再按 `/mc/left_hand/joint_states` 的通道数判 V3/V4，都没有按无末端/固定夹具处理（`type=none`，不创建任何手部命令通道）；当前真机有夹爪状态话题时自动报 `pgc-gripper`，未装末端或固定夹具不会误报 V4 手。显式覆盖仍可用 `gripper`/`v3`/`v4`/`none`。

其他机型同口径：Dex `auto` 在启动窗口内探不到驱动 → `NoHands`；Pro `auto` 以及显式 `inspire` 未发现 Inspire 驱动订阅时也降级为 `BaseHands(type=none)`；C1 默认 `none` 或 `auto` 下没有 `/mc/left_hand/joint_states` 发布端时创建 `_NoHands`，不会再无条件装配 6 通道手。四款机型默认均为 `BRIDGE_HAND=auto`，未装末端不会误报成任意手型。

### 4.5 阶段 4 — 安装方案

采用分层打包，但**等第二个机型落地后再拆**（现在拆是过早优化）：

```
robot-editor-core_<ver>_<arch>.deb       共用：前端 dist + nginx + 协议层 + 管理命令
robot-editor-<model>_<ver>_<arch>.deb    每机型：ROS2 消息包 + SDK + backend + joint_map + 配置
```

- core 包不依赖具体 backend，单独装可跑 web 界面（dry-run）
- 机型包精确依赖 `robot-editor-core (= 版本)`，避免版本漂移
- ROS2 消息包由构建机 colcon 编译后打进机型包（Jazzy/Humble 分别构建）
- `manifest.json` 的 `firmwares[].package` 改为 `core` + `backend` 两条；`supported: false` 的理由从"尚未打包"改为实际原因
- manager 的型号→包匹配改为两步：先装 core，再装 backend

## 5. 兼容性风险与规避

按上一版字面方案直接改会破坏现有行为，必须规避：

| # | 风险 | 证据 | 规避方式 |
|---|---|---|---|
| 1 | welcome 的 joints 不可用 profile 替换 | `dex_bridge.py:418-432` 的 joints 带 `sdkId`/`sdkName`/`controllable`，限位是真机实测值（head_pitch 0.8727）；profile.json 是 URDF 值（1.0123）且无这些字段 | 保持 `joint_descriptors()` 来源不变 |
| 2 | `displayName` 不一致 | welcome 是 `TienKung Dex`，profile 是 `Walker TienKung Dex`（`profile.json:5`） | 新增 `bridge.displayName`，值保持 `TienKung Dex` |
| 3 | `adapter` 语义冲突 | welcome 是 `dex`，`profile.json:478` 是 `mock`（Node 栈语义） | 新增 `bridge.backend`，不读 `profile.bridge.adapter` |
| 4 | profile 格式破坏 | `profile.json:486-490` 的 `variants` 是字符串数组 | 双格式兼容读取；旧格式回退到原启发式 |
| 5 | 新增运行时文件依赖 | 桥接以前不读 profile.json，`WITH_DIST=0` 打包时可能缺失 | 读不到时回退内置默认值；或放 `/opt/robot-editor/models/` |
| 6 | `releaseAfterS` 前端在用 | `RobotConnectionUI.js:1499` | 放进 capabilities 保证继续下发 |
| 7 | 预览末端与真机末端错配 | 两条链路独立，当前仅打 warning 不阻断（`RobotConnectionUI.js:791-803`） | welcome 报 `hands.type`，握手/切换时比对 `assets.endEffectors`，不匹配禁用手部 UI |
| 8 | 夹爪误用灵巧手语义 | S2 `GripCmd` 是 1 DOF，不是多通道归一化（`dex_hands.py:31-53`） | `pgc-gripper` 类型 + 桥接 `_GripperHands` 转 `GripCmd`；前端单元素 jointMap 复用现有换算（已加单测） |
| 9 | 末端通道数不一致导致换算错位 | URDF 手关节 10 个 vs SDK 6 通道；`hands_joint_map` 顺序敏感（`joint_map.py:114-140`） | 末端类型自带 `channels`/`unit`/`jointMap`，真机微动逐通道核对顺序 |
| 10 | `hands.type` 来源不明导致前端无法分派 | `describe()` 当前无 `type`（`dex_hands.py:139-141`），前端从 `vendor` 映射又无法处理 `vendor='mock'` | 由后端 `describe()` 直接返回 `type`；dry-run 用 `mock-6` 并走通配逻辑 |

## 6. 验证清单

改动前抓取三份 golden 样本：welcome 消息、beacon 消息、`robot/index.json`。

**阶段 0/1 已执行的验证（2026-11-18，全部通过）**：

**离线已执行的验证（无需真机）**：

- [x] welcome / beacon 逐字段 diff：除新增 `capabilities` / `hands.type` 外完全一致（`id` 因进程 PID 变化属预期）
- [x] `index.json` 现有字段不变，新增 additive 字段 `endEffectorTypes`（Dex 两类型 / Pro `pro-6-norm` / C1 `walker-6-mcp` / S2 `walker-6-mcp`+`pgc-gripper`）
- [x] `node --test`：137+1/138 通过（含新增夹爪单通道用例）
- [x] `vite build`：成功，dist 中 profile/index 含新字段
- [x] Python `py_compile`：`dex_bridge.py` + `models/` 全部机型文件通过
- [x] 四种机型 `--dry-run` 启动正常；`--model` 切换加载对应后端；`hands.type: mock-6` 前端按通配放行
- [x] 夹爪单通道换算单测通过（`pgc-gripper single channel uses the existing array path`）

**待真机阶段执行的验证**：

- [ ] 桥接在缺少 profile.json 时仍能启动（回退生效）
- [x] 末端错配只告警：预览选 inspire / 真机报 `brainco-6-raw` 时保留用户预览，禁用手部并提示手动切换（`pickEndEffectorEntry` 单测仍覆盖类型映射）
- [x] 强脑手反馈解析（2026-11-25 真机只读）：`/right_hand/motor_status` 30Hz、`positions=[400,400,50,49,50,50]` → 归一化 `[0.399,0.399,0.049,...]`、`ageMs` 正常；离线单测覆盖 0 / 65535 / numpy ndarray
- [x] `--hand auto` 图探测：真机同时装两套消息包时命中 `brainco-6-raw`
- [x] auto 启动窗口：驱动已在时约 2s 命中（真机实测 `订阅者 [1, 1] → BrainCo`）；超时返回 `NoHands`；SIGTERM 可立即打断等待（单测覆盖）
- [ ] 整机重启实测：确认 45s 窗口覆盖手部驱动真实就绪时间（当前实测差值约 21s）
- [ ] 换手后历史 clip 播放：应出现“手部轨道与当前手型不匹配，手部将被跳过”的确认告警
- [x] 类型区分：`pro-6-norm` 与 `walker-6-mcp` 走不同 jointMap（代码路径隔离，welcome/hands.type 分发）
- [ ] 夹爪实测：S2 `--hand gripper` → welcome `pgc-gripper` → `GripCmd` 话题与开合行程正确
- [ ] 通道顺序测试：逐通道微动，确认 `jointMap` 顺序与真机手指一一对应（强脑手建议先小步 0.05 归一化逐指验证）
- [x] Pro 关节面板（2026-11-26）：每手仅显示 6 个主动关节，URDF `<mimic>` 随动关节
  （`*_thumb_3/4_joint`、`*_index_2_joint` 等）由 `isPassiveHandJoint` 按 mimic 元数据过滤
- [x] Pro spd 单位口径（2026-11-26 真机核对）：`pos`=rad、`spd`=rad/s、`cur`=A，
  与 Dex 一致；`joint_map.py` 旧注释中的 rpm 已更正
- [ ] 真机联调收尾：微动核对 `elbow_yaw_l/r_joint` 与关节限位（来自 ubt_sim）→ 腰部控制（需停用运控）
  → 相机 → 手；急停与自动失能已实测
- [ ] 腰/背相机恢复：跨机 DDS 大帧（约 2.7 MB）分片重组失败，当前从前端下架；
  恢复方向为在 Orin 侧压缩后再发，避免大帧跨机分片

真机微动不可跳过：`models/tienkung_dex/joint_map.py:11-12` 与
`models/tienkung_pro/joint_map.py` 的 `elbow_yaw_l/r_joint` ↔ SDK id 15 映射仍标注"属推断，需真机微动核对"；
关节限位来自 ubt_sim，需与真机实测行程比对。其余 topic/消息字段已完成真机核对（见 pro_robot.py 头部）。

### 6.1 Pro 机型部署待办（2026-11-26，dex 真机已验证）

当前 dex 已落地“机型指针 + 包内机型默认 + 现场 conffile 覆盖”，以下事项留到 Pro 真机核对：

- [ ] 核对 `ROS_SETUP`：当前 `robot/walker-tienkung-pro/profile.json` 的 `bridge.deploy.defaults` 只写 `/opt/ros/humble/setup.bash`；确认是否还需追加 `~/xos/setup.bash` 或其它工作空间。确认后更新 profile 并重新生成 manifest/deb。
- [ ] 用新包在 Pro 上验证安装迁移：`/etc/robot-editor/model` 应为 `tienkung_pro`，`robot-editor effective` 应显示 `walker-tienkung-pro` / `BRIDGE_HAND=inspire` / `BRIDGE_SPD=0.5` / `BRIDGE_CUR=5.0`。
- [ ] 验证 `sudo robot-editor set-model tienkung_dex|tienkung_pro` 双向切换：重启后机型、手型与默认参数正确，现场 override 不丢失。
- [ ] 验证 `sudo robot-editor config unpin <KEY>` 与 `config reset`：备份文件正常生成，指定项恢复跟随机型默认，不误伤其它现场调参。
- [ ] 管理器 GUI 端口路径：确认重装不会把 GUI 默认端口写回并覆盖 Pro 现场端口；若需要，改为先从远端读取当前生效端口。

## 7. 参考路径

| 用途 | 路径 |
|---|---|
| **机型目录注册表** | `/data/work/robot_viewer/bridge/dex/models/__init__.py` |
| 协议层入口（机型无关） | `/data/work/robot_viewer/bridge/dex/dex_bridge.py` |
| Dex 关节映射模板 | `/data/work/robot_viewer/bridge/dex/models/tienkung_dex/joint_map.py:16-64` |
| Dex 周期发布/急停模板 | `/data/work/robot_viewer/bridge/dex/models/tienkung_dex/dex_robot.py:43-56,129-180` |
| Dex 手型工厂 + 单位换算 | `/data/work/robot_viewer/bridge/dex/models/tienkung_dex/dex_hands.py:31-53,125-141,329-337` |
| Dex 手型 → URDF 映射 | `/data/work/robot_viewer/bridge/dex/models/tienkung_dex/joint_map.py:114-140`（顺序敏感） |
| Pro 后端（已适配） | `bridge/dex/models/tienkung_pro/` |
| Walker 共享后端 | `/data/work/robot_viewer/bridge/dex/models/_walker_common/` |
| S2 夹爪实现 | `/data/work/robot_viewer/bridge/dex/models/walker_s2/backend.py` |
| Pro 关节 ID（离线源） | `/home/liu/work/UBTECH-IL-LAB/ubt_sim/teleoperation/control/tienkung_pro/constants.py:7-35` |
| Pro 话题配置（离线源） | `/home/liu/work/UBTECH-IL-LAB/ubt_sim/teleoperation/bridges/tienkung_pro/bridge_config.yaml:14-41` |
| Walker C1 桥接（离线源） | `/home/liu/work/UBTECH-IL-LAB/ubt_IL/walker_c1/ros2_walker_c1_bridge.py` |
| Walker 轨迹处理（离线源） | `/home/liu/work/UBTECH-IL-LAB/ubt_IL/walker_c1/chunk_processor.py` |
| 前端手部换算入口 | `/data/work/robot_viewer/src/features/robot/robotMotion.js:325-403` |
| 夹爪单通道单测 | `/data/work/robot_viewer/tests/robot/robot-motion.test.js`（`pgc-gripper single channel`） |
| S2 夹爪话题（离线源） | `/home/liu/work/UBTECH-IL-LAB/ubt_IL/walker_s2/.../ecat_task_msgs/msg/GripCmd.msg` |
| 相机 relay | `/data/work/robot_viewer/bridge/dex/models/tienkung_dex/dex_camera.py:31-42` |
| URDF/USD 模型 | `/home/liu/work/UBTECH-IL-LAB/ubt_sim/assets/robots/` |
| S2 真机控制（离线源） | `/Users/liu/work/Thinker-IL-LAB/ubt_IL/walker_s2/`（robot_control/constants.py、robot_control.py、sdk-guide.md） |

## 6. Walker S2 真机部署（ARM 容器 ubt-11-3）

### 6.1 部署环境事实

- `ubt-11-2` = motion 板（x86_64，运控容器），`ubt-11-3` = vision 板（aarch64，Orin GPU）。
- 两者都是 Docker 容器（overlay 根、PID 1 = bash、**无 systemd**、host 网络 + host IPC）。
- 两容器均装 ROS Humble + CycloneDDS，`ROS_DOMAIN_ID=0` 下看到同一张话题图。
- 部署选 **ARM 容器 `ubt-11-3`**：包架构匹配（arm64）、相机资源集中（`shm_msgs` 预编译、MJPEG 服务）、大内存/磁盘、规避跨板 DDS 大帧问题。
- 相机话题 `shm_msgs/Image1m|2m|6m`（双目 1920×1536，约 6MB/帧）。

### 6.2 一次性前置准备

1. **容器持久化**：给 `ubt-11-3` 增加 bind mount（宿主目录 `/home/walker/robot-editor/{opt,www,etc,logs}` → 容器内 `/opt/robot-editor`、`/var/www/robot-editor`、`/etc/robot-editor`、`/var/log/robot-editor`），否则 `.deb` 安装内容随容器重建丢失。
2. **装消息包**：`ros-humble-walker-s2-msgs_0.1.8_arm64.deb`（含 `mc_task_msgs`/`mc_state_msgs`/`shm_msgs`）；`ecat_task_msgs` 从 `/opt/demo/Walker_S2/depend_msgs/ecat_task_msgs` 源码 colcon 编译。
3. **只读预检**：`bash scripts/preflight-walker-s2.sh`（默认 SSH `ubt-11-3`），确认 ROS/消息包/话题服务/端口/sudo 全部就绪，全程不下发任何控制指令。

容器重建后无需手工逐步安装：deb 的 `Depends` 已改为 `python3-pip`（不再依赖不兼容的 apt `python3-websockets 9.1`），`postinst` 会自动 pip 安装 `websockets>=11,<15`；deb 自带 `/usr/share/robot-editor/container-start.sh` 与 `/usr/share/robot-editor/recover-container.sh`。恢复流程：
```
sudo apt install ./robot-editor_<ver>_arm64.deb
sudo robot-editor set-model walker_s2
bash /usr/share/robot-editor/recover-container.sh /path/to/robot-editor_<ver>_arm64.deb
```

### 6.3 启动（无 systemd）

- .deb 按标准路径安装（`ROS_SETUP` 在 `/etc/robot-editor/bridge.conf` 设为 `/opt/ros/humble/setup.bash`），但 `robot-editor.service` 不生效。
- 用 `scripts/container-start-walker-s2.sh`：加载 `/etc/container_env` + ROS setup + 源码编译的工作空间 setup，通过 `robot-editor _exec` 合并机型默认与现场覆盖后拉起 bridge（PID 写 `/tmp/robot-editor-bridge*.pid`）和 nginx。`--check` 参数只做检查不启动。直接调用 `dex_bridge.py` 会绕过 `bridge.conf`，手型会回落到 `auto`。
- 末端默认：S2 安装包内 `walker_s2/bridge.default` 为 `BRIDGE_HAND=auto`，由后端话题探测决定：探到 `/ecat/*_grip/state` → `pgc-gripper`；探到手状态通道 → `walker-6-mcp`/`walker-7-mcp`；都没有 → `none`。前端不改用户预览，只在不匹配时告警；当前真机有夹爪时应手动选 `walker-s2-gripper`。现场换 V3/V4 压缩手或固定夹具时，在 `/etc/robot-editor/bridge.conf` 显式覆盖 `BRIDGE_HAND=v3|v4|none`。

### 6.4 开发者模式（前端按钮）

- 真机服务：`/sys/task/developer_mode`（全身）、`/sys/task/upper_body_sdk_mode`（半身）；状态话题对应 `/sys/state/walker_mode`、`/sys/state/upper_body_sdk_mode`（`std_msgs/Bool`）。
- **半身模式按固件能力自动适配**：服务存在才显示按钮；旧固件无半身服务时自动隐藏。
- **互锁**：全身/半身禁止直接互切，必须先退出回普通模式（按 sdk-guide.md 第 4 节）。
- 前端双重确认（弹窗 + 输入确认短语），桥接侧校验空闲态（未使能、非执行、非急停）并写审计日志。
- 切换前置条件（必须现场确认）：急停松开、伺服上电、机器人已回零、专人守护。

### 6.5 上真机动作前的验证顺序

1. 只读预检脚本通过（消息包全部可导入、SDK 话题或服务状态符合预期）。
2. 桥接 `--dry-run` 及 6 个 S2 单测 + 6 个开发者模式单测通过（离线已完成）。
3. 真机只读握手：只订阅不 enable，确认 17 关节状态可解析、`state_age < 1s`。
4. 在 motion 板切 SDK 控制器（`start_mc_client` + `switch_controller config_mc_walker_s2_v1_sps`），确认 `/mc/sdk/robot_state` 出现 publisher。
5. 单关节 0.05 rad 微动核对 `elbow_roll` 映射；V4 手逐指核对 URDF 映射；夹爪开合方向确认。
6. 开发者模式按钮验证（空闲态拒绝、双重确认、全身切换、互锁）。
7. 相机逐路订阅确认消息类型与 JPEG 推流帧率 ≥10fps。

### 6.6 S2 真机适配收尾（2026-12-01，2.2.10-s2）

本轮在 `ubt-11-3` + `walker@192.168.11.2`（motion 板）上完成 S2 部分适配并部署 2.2.10-s2。相对 6.1~6.5 的早期记录，新增/修正如下：

**开发者模式与可控组**
- `normal` 模式不发布 SDK 关节遥测；`full` 模式可控组 `arm/head/waist`；下肢需要显式开关后才加入 `leg`。
- `upper` 半身模式按固件能力适配；急停激活或 robot enabled 时禁止切换开发者模式/下肢开关。

**下肢安全**
- 下肢控制默认关闭（`legControl=False`、`legLocked=True`），仅 full 模式下显式开启。
- 开启下肢控制时执行 B 方案：等待可控组广播与腿关节遥测就绪，再 `syncPoseFromRobot({auto:true})` 把真机姿态对齐到视口，避免全量 `getPose()` 中未对齐关节为 0 导致整组腿关节下发 0；对齐失败则回滚关闭。
- 单关节微动（0.05 rad）真机验证正常；A 方案（只下发变化关节）暂不实施。

**相机**
- 新增 3 路深度相机（`stereo_depth`、`waist_depth`、`body_back_depth`），共 8 路；前端标签与深度图 16UC1/mono16 解码兼容。
- 容器启动脚本前置 ROS 原生 Python/AMENT/LD 路径，避免旧版 `shm_msgs` 遮蔽导致 `Image6m` 导入失败。

**home 与零点**
- `walker-s2` 内置 30 关节默认零点（`HOME_JOINT_VALUES_BY_MODEL['walker-s2']`），随包下发，解决换浏览器/打包后回零全 0 的问题。
- 面板「重置零点」写入机器人本体 `/etc/robot-editor/home-pose.json`（按机型保存，deb conffile 保护，升级不覆盖，不上传云端）；welcome 下发 `homePose`，前端优先于内置值使用。

**膝关节限位**
- `L/R_knee_pitch_joint` 限位按 URDF 修正为 `[-2.2689, 0.0872]`；此前符号写反导致 home 值越界被钳制，表现为回 home 不动。

**踝关节连杆换算（核心）**
- 真机 SDK 踝关节是 inside/outside 两个独立 driver 电机，URDF 是串联 pitch/roll；两者不能直接一对一映射。
- 换算（含真机方向符号，见 `bridge/dex/models/walker_s2/joint_map.py` 的 `ANKLE_LINKAGE`）：
  - `pitch = sp·(inside - outside)/2`，`roll = sr·(inside + outside)/2`
  - `inside = sp·pitch + sr·roll`，`outside = sr·roll - sp·pitch`
  - 方向符号：pitch 的 L/R 均为 -1；roll 的 L=-1、R=+1（左右腿内长外短连杆镜像安装导致）。
- 桥接 `_on_state()` 回读时换算 driver→pitch/roll，`_publish()` 下发时换算 pitch/roll→driver；前端、幽灵层、home 全程只看 URDF 语义角度。
- 注意：pitch/roll 必须成对下发；前端全量同步控制天然满足。
- 真机验证：换算回读与 SDK 原始 driver 精确对应；下发 pitch=0.1→实际 0.0989，roll 目标误差 <0.001 rad，两轴互不串扰。

**部署与状态**
- 当前版本 2.2.10-s2 arm64，安装在 `ubt-11-3`；前端 hash 与源码一致；桥接以 `walker-s2` 机型运行。
- 机器人当前处于 full 开发者模式、`legControl=False`、未使能。
- 已适配机型：S2（部分适配，真机验证）、C1/TienKung 系列（资源/代码层支持，待真机联调）；下一步计划 walker-c1 适配。
