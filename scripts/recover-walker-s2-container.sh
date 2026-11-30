#!/usr/bin/env bash
#
# Walker S2 容器重建后的一键恢复（在容器内的 ubt 用户下执行）。
# 前提：容器基础镜像与之前相同（ROS Humble + /opt/demo/Walker_S2 SDK + sudo 免密）。
#
# 用法：
#   bash scripts/recover-walker-s2-container.sh /path/to/robot-editor_<ver>_arm64.deb
#
# 做四件事：
#   1. apt-get update；安装 ros-humble-walker-s2-msgs（若本地 deb 存在）
#   2. 源码编译 ecat_task_msgs
#   3. 安装 robot-editor deb（nginx / python3 / python3-pip 由 Depends 安装；
#      websockets>=11 由 postinst 用 pip 安装）
#   4. 设机型 walker_s2、启动 bridge + nginx
set -eo pipefail

DEB=${1:-}
if [ -z "$DEB" ] || [ ! -f "$DEB" ]; then
    echo "用法：$0 <robot-editor_*_arm64.deb>" >&2
    exit 1
fi
# apt 把无 ./ 前缀的相对路径当包名；统一转成绝对路径
case "$DEB" in
    /*) ;;
    *) DEB="$(pwd)/$DEB" ;;
esac

ROS_SETUP=/opt/ros/humble/setup.bash
MSG_DEB=/home/ubt/walker_camera_preview/depends/ros-humble-walker-s2-msgs_0.1.8_arm64.deb
ECAT_SRC=/opt/demo/Walker_S2/depend_msgs/ecat_task_msgs
MSG_WS=/home/ubt/s2_msg_ws
START=/usr/share/robot-editor/container-start.sh

log() { echo "[recover] $*"; }

[ -f "$ROS_SETUP" ] || { echo "[recover] 缺少 ROS：$ROS_SETUP" >&2; exit 1; }

log "刷新 apt 索引"
sudo -n apt-get update

if [ -f "$MSG_DEB" ]; then
    log "安装 Walker S2 消息包"
    sudo -n apt-get install -y "$MSG_DEB"
else
    log "警告：未找到 $MSG_DEB，跳过（mc_task_msgs 等需另行安装）"
fi

if [ -d "$ECAT_SRC" ]; then
    log "源码编译 ecat_task_msgs"
    mkdir -p "$MSG_WS/src"
    cp -a "$ECAT_SRC" "$MSG_WS/src/"
    . "$ROS_SETUP"
    (cd "$MSG_WS" && colcon build --packages-select ecat_task_msgs --symlink-install)
else
    log "警告：未找到 $ECAT_SRC，跳过 ecat_task_msgs 编译"
fi

log "安装 robot-editor：$(basename "$DEB")"
sudo -n apt-get install -y "$DEB"
sudo -n robot-editor set-model walker_s2

# 新 deb 自带启动脚本；老 deb 没有时用仓库脚本兜底
if [ ! -f "$START" ]; then
    START=/home/ubt/robot-editor-src/scripts/container-start-walker-s2.sh
fi
if [ -f "$START" ]; then
    log "启动服务：$START"
    bash "$START"
else
    log "警告：未找到容器启动脚本，请手动拉起 bridge + nginx"
fi

log "完成。验证：python3 -c 'import websockets;print(websockets.__version__)' && robot-editor effective"
