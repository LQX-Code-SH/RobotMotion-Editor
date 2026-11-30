#!/usr/bin/env bash
#
# Walker S2 容器（ubt-11-3）内启动 robot-editor：不依赖 systemd（容器内 PID 1 是 bash）。
# 在容器内执行：
#   sudo bash /home/walker/robot-editor/start.sh        # 推荐（从操作站 scp 过去）
#   bash scripts/container-start-walker-s2.sh --check   # 仅做前置检查，不启动
#
# 前置条件（一次性）：
#   - .deb 已安装到 /opt/robot-editor、/var/www/robot-editor、/etc/robot-editor
#   - ROS 消息包已装：ros-humble-walker-s2-msgs（含 mc_task/mc_state/shm_msgs）
#   - ecat_task_msgs 已从 /opt/demo/Walker_S2/depend_msgs/ecat_task_msgs 源码编译并 source
set -eo pipefail  # ROS setup.bash 内部使用未定义变量，不能开启 -u

CONF=/etc/robot-editor/bridge.conf
MODEL_FILE=/etc/robot-editor/model
ROS_SETUP=/opt/ros/humble/setup.bash
CONTAINER_ENV=/etc/container_env
BRIDGE=/opt/robot-editor/dex/dex_bridge.py
NGINX_CONF=/etc/nginx/sites-available/robot-editor.conf
LOG_DIR=/var/log/robot-editor
LOG_FILE=/tmp/robot-editor-bridge.log
PID_FILE=/tmp/robot-editor-bridge.pid
CHECK_ONLY=0

[ "${1:-}" = "--check" ] && CHECK_ONLY=1

log() { echo "[s2-start] $*"; }
die() { echo "[s2-start] 错误：$*" >&2; exit 1; }

# ---- 前置检查 ----
[ -f "$BRIDGE" ] || die "桥接脚本不存在：$BRIDGE（.deb 是否已安装？）"
[ -f "$ROS_SETUP" ] || die "ROS setup 不存在：$ROS_SETUP"
[ -f "$CONTAINER_ENV" ] || die "容器环境文件不存在：$CONTAINER_ENV"

# ROS 环境：容器 env + ROS + 消息包 workspace
# shellcheck disable=SC1090
. "$CONTAINER_ENV"
# shellcheck disable=SC1090
. "$ROS_SETUP"
# apt 安装的 ROS 消息包由 /opt/ros/humble/setup.bash 自动加载；
# 若 ecat_task_msgs 是 colcon 源码编译，source 其 install/setup.bash
# ecat_task_msgs 源码编译在 s2_msg_ws；相机/描述包在 demo3。必须全部 source，
# 不能在第一个命中处 break，否则夹爪消息不可导入。
for ws in /home/ubt/s2_msg_ws/install /home/ubt/demo3/install /opt/demo/Walker_S2/install; do
    if [ -f "$ws/setup.bash" ]; then
        # shellcheck disable=SC1090
        . "$ws/setup.bash"
    fi
done

# demo3 的旧版 shm_msgs 只有 Image2m，会遮蔽 /opt/ros/humble 的完整版本，
# 导致 Image6m（双目/鱼眼/腕相机）无法导入。前置 ROS 原生的 Python / ament /
# 动态库路径，同时保留工作区里的 ecat_task_msgs 等机型专属包。
export PYTHONPATH="/opt/ros/humble/lib/python3.10/site-packages:/opt/ros/humble/local/lib/python3.10/dist-packages:$PYTHONPATH"
export AMENT_PREFIX_PATH="/opt/ros/humble:$AMENT_PREFIX_PATH"
export LD_LIBRARY_PATH="/opt/ros/humble/lib:$LD_LIBRARY_PATH"

export ROS_DOMAIN_ID="${ROS_DOMAIN_ID:-0}"

if [ "$CHECK_ONLY" = 1 ]; then
    log "ROS_DOMAIN_ID=$ROS_DOMAIN_ID"
    log "检查 SDK 控制器："
    timeout 5 ros2 topic info /mc/sdk/robot_state 2>&1 | head -4 || true
    log "检查开发者模式服务："
    timeout 5 ros2 service list 2>/dev/null | grep -E 'developer_mode|upper_body_sdk_mode' || true
    log "检查端口："
    ss -ltn 2>/dev/null | grep -E ':(3000|8081|8082|8083) ' || log '  3000/8081/8082/8083 均空闲'
    ss -lun 2>/dev/null | grep -E ':45678 ' && log '  UDP 45678 已占用' || true
    log "仅检查模式，未启动服务"
    exit 0
fi

sudo -n mkdir -p "$LOG_DIR" 2>/dev/null || true
# root 调用时 /tmp 下旧文件可能属于普通用户：touch 能更新时间戳但重定向仍会失败，
# 必须用追加重定向做可写性探测，按 UID 分流避免踩权限。
if ! (: >> "$LOG_FILE") 2>/dev/null || ! (: >> "$PID_FILE") 2>/dev/null; then
    LOG_FILE="/tmp/robot-editor-bridge-$(id -u).log"
    PID_FILE="/tmp/robot-editor-bridge-$(id -u).pid"
fi
: > "$LOG_FILE" 2>/dev/null || true

# ---- 前端 nginx（手动启动，不用 systemctl）----
if command -v nginx >/dev/null 2>&1; then
    if [ -f "$NGINX_CONF" ]; then
        sudo -n ln -sfn "$NGINX_CONF" /etc/nginx/sites-enabled/robot-editor.conf \
            || log "警告：无法创建 nginx 站点软链（需 sudo）"
    fi
    if sudo -n nginx -t >/dev/null 2>&1; then
        if ! pgrep -x nginx >/dev/null 2>&1; then
            sudo -n nginx && log "nginx 已启动（前端 3000）"
        else
            sudo -n nginx -s reload && log "nginx 已 reload"
        fi
    else
        log "警告：nginx 配置校验失败，跳过前端启动（排查：sudo nginx -t）"
    fi
else
    log "警告：nginx 未安装，跳过前端启动"
fi

# ---- 桥接（后台运行，PID 写入文件）----
if [ -f "$PID_FILE" ] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
    log "桥接已在运行（PID $(cat "$PID_FILE")），跳过"
else
    # 必须走 robot-editor _exec：它会合并机型默认 bridge.default 与现场 bridge.conf，
    # 把 --hand/--rate/--spd 等参数传给桥接。直接调 dex_bridge.py 会绕过配置，
    # 导致 S2 手型回落到 auto（夹爪被误判为 V4 手）。ROS/工作区环境已由本脚本注入。
    nohup /usr/bin/robot-editor _exec >> "$LOG_FILE" 2>&1 &
    echo $! > "$PID_FILE"
    log "桥接已启动（PID $(cat "$PID_FILE")，日志 $LOG_FILE）"
fi

# 停止脚本（同目录 stop.sh）可用 kill $(cat $PID_FILE)
log "完成。停止桥接：kill \$(cat $PID_FILE)；停止前端：nginx -s stop"
