#!/usr/bin/env bash
#
# Walker S2 真机只读预检：从操作站 SSH 到 ARM 容器，检查部署前置条件。
# 全程只读（ros2 topic info / service list / ss / ros2 interface），不切控制器、
# 不发布任何关节指令。用于上真机动作前把环境问题一次暴露完。
#
#   bash scripts/preflight-walker-s2.sh                  # 默认 ssh ubt-11-3
#   HOST=ubt-11-2 bash scripts/preflight-walker-s2.sh    # 指定主机
set -uo pipefail

HOST=${HOST:-ubt-11-3}
SSH_OPTS="-o BatchMode=yes -o ConnectTimeout=10"
PASS=0; FAIL=0; WARN=0

ok()   { echo "  [OK]   $*"; PASS=$((PASS+1)); }
bad()  { echo "  [FAIL] $*"; FAIL=$((FAIL+1)); }
warn() { echo "  [WARN] $*"; WARN=$((WARN+1)); }
section() { echo; echo "=== $* ==="; }

section "主机 ${HOST}：架构 / 容器"
ARCH=$(ssh $SSH_OPTS "$HOST" 'uname -m' 2>/dev/null || echo UNKNOWN)
[ "$ARCH" = "aarch64" ] && ok "架构 aarch64（vision 板）" || warn "架构 $ARCH（预期 aarch64）"
ssh $SSH_OPTS "$HOST" 'grep -q " /overlay " /proc/self/mountinfo 2>/dev/null || grep -q "overlay" /proc/self/mountinfo' \
    && ok "运行在容器内" || warn "未识别为容器"

section "ROS 环境"
ssh $SSH_OPTS "$HOST" 'test -f /opt/ros/humble/setup.bash' \
    && ok "ROS Humble 已安装" || bad "缺少 /opt/ros/humble/setup.bash"
ssh $SSH_OPTS "$HOST" 'test -f /etc/container_env' \
    && ok "container_env 存在" || warn "缺少 /etc/container_env（DDS 配置需手动设置）"
DOMAIN=$(ssh $SSH_OPTS "$HOST" 'grep -o "ROS_DOMAIN_ID=[0-9]*" /etc/container_env 2>/dev/null | head -1' || true)
[ -n "$DOMAIN" ] && ok "$DOMAIN" || warn "container_env 中未找到 ROS_DOMAIN_ID"

section "S2 消息包"
for PKG in mc_task_msgs mc_state_msgs shm_msgs ecat_task_msgs; do
    if ssh $SSH_OPTS "$HOST" "bash -c '. /opt/ros/humble/setup.bash 2>/dev/null; [ -f /home/ubt/s2_msg_ws/install/setup.bash ] && . /home/ubt/s2_msg_ws/install/setup.bash; python3 -c \"import $PKG.msg\" 2>/dev/null'" ; then
        ok "$PKG 可导入"
    else
        bad "$PKG 缺失（需装 ros-humble-walker-s2-msgs 或源码编译）"
    fi
done

section "真机话题 / 服务（只读）"
if ssh $SSH_OPTS "$HOST" "bash -c '. /opt/ros/humble/setup.bash 2>/dev/null; timeout 8 ros2 topic list 2>/dev/null | grep -q \"/mc/sdk/robot_state\"'" ; then
    ok "/mc/sdk/robot_state 存在（SDK 控制器已启动）"
else
    warn "/mc/sdk/robot_state 不存在（需在 motion 板切 start_mc_client + switch_controller）"
fi
if ssh $SSH_OPTS "$HOST" "bash -c '. /opt/ros/humble/setup.bash 2>/dev/null; timeout 8 ros2 service list 2>/dev/null | grep -q \"/sys/task/developer_mode\"'" ; then
    ok "全身开发者模式服务存在"
else
    warn "全身开发者模式服务不存在（固件可能未部署）"
fi
if ssh $SSH_OPTS "$HOST" "bash -c '. /opt/ros/humble/setup.bash 2>/dev/null; timeout 8 ros2 service list 2>/dev/null | grep -q \"/sys/task/upper_body_sdk_mode\"'" ; then
    ok "半身开发者模式服务存在（前端按钮会自动显示）"
else
    warn "半身开发者模式服务不存在（旧固件正常，按钮自动隐藏）"
fi
if ssh $SSH_OPTS "$HOST" "bash -c '. /opt/ros/humble/setup.bash 2>/dev/null; timeout 8 ros2 topic list 2>/dev/null | grep -q \"/sensor/camera/stereo_left/image/raw\"'" ; then
    ok "相机话题存在"
else
    warn "相机话题不存在"
fi

section "桥接端口占用"
PORTS=$(ssh $SSH_OPTS "$HOST" 'echo "TCP:$(ss -ltn 2>/dev/null | grep -cE ":(3000|8081|8082|8083) " || true) UDP:$(ss -lun 2>/dev/null | grep -cE ":45678 " || true)"')
echo "  $PORTS"
OWNER=$(ssh $SSH_OPTS "$HOST" 'ss -ltnp 2>/dev/null | grep -E ":(8081|8082|8083) " | grep -o "dex_bridge" | head -1')
case "$PORTS" in
    *"TCP:0 UDP:0"*) ok "3000/8081/8082/8083/45678 全部空闲" ;;
    *)
        if [ "$OWNER" = "dex_bridge" ]; then
            ok "端口已被本项目的 dex_bridge 占用（服务在运行）"
        else
            warn "部分桥接端口被未知进程占用，部署前需核对"
        fi
        ;;
esac

section "sudo 与部署父目录（安装时会自动创建目标目录）"
if ssh $SSH_OPTS "$HOST" 'sudo -n true' 2>/dev/null; then
    ok "sudo -n 免密可用"
else
    warn "sudo 需要密码（.deb 安装需交互输入密码）"
fi
for D in /opt /var/www /etc /var/log; do
    RESULT=$(ssh $SSH_OPTS "$HOST" "if sudo -n test -e $D 2>/dev/null; then sudo -n test -w $D && echo WRITABLE || echo READONLY; elif sudo -n test -w \$(dirname $D) 2>/dev/null; then echo CREATABLE; else echo READONLY; fi")
    case "$RESULT" in
        WRITABLE|CREATABLE) ok "$D 可写/可创建" ;;
        *) bad "$D 不可写（.deb 安装会失败）" ;;
    esac
done

section "总结"
echo "  通过 $PASS / 失败 $FAIL / 警告 $WARN"
if [ "$FAIL" -gt 0 ]; then
    echo "  存在失败项，请先解决后再部署"
    exit 1
fi
echo "  只读预检完成，未对机器人发送任何控制指令"
