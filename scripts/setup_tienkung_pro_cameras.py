#!/usr/bin/env python3
"""TienKung Pro 腰/背相机自动化配置。

从 bridge/deploy/hosts.local.json 读取导航 Orin 凭据，完成：
1. 主控机 -> Orin 的 SSH 免密（缺公钥时用 sshpass 自动分发）；
2. Orin 上仅授权腰/背相机服务启停的免密 sudo；
3. Orin 上 enable --now 两个相机服务；
4. 本机写入 SSH 转发单元并 enable --now，使前端启动按钮与开机自启都生效。

所有操作幂等，可重复执行。
"""
import json
import os
import pathlib
import shlex
import subprocess

ROOT = pathlib.Path(__file__).resolve().parents[1]
CRED = ROOT / 'bridge' / 'deploy' / 'hosts.local.json'
ORIN_IP = '192.168.41.3'
SERVICES = ('orbbec_waist.service', 'orbbec_back.service')


def run(cmd, *, input_text=None, check=True, env=None):
    print('+', ' '.join(shlex.quote(str(x)) for x in cmd), flush=True)
    return subprocess.run(cmd, input=input_text, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          check=check, env=env)


def main():
    cfg = json.loads(CRED.read_text())['tienkung_pro']['hosts'][ORIN_IP]
    user, password = cfg['username'], cfg['password']
    remote = f'{user}@{ORIN_IP}'

    probe = subprocess.run(
        ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=6', remote, 'true'],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if probe.returncode != 0:
        env = os.environ.copy()
        env['SSHPASS'] = password
        run(['sshpass', '-e', 'ssh-copy-id', '-o', 'StrictHostKeyChecking=no', remote], env=env)

    sudoers = (
        f'{user} ALL=(root) NOPASSWD: '
        + ', '.join(
            f'/usr/bin/systemctl {action} {service}'
            for service in SERVICES for action in ('start', 'restart'))
    )
    remote_setup = (
        'sudo -S bash -c '
        + shlex.quote(
            f"printf '%s\\n' {shlex.quote(sudoers)} > /etc/sudoers.d/orbbec-cameras "
            "&& chmod 440 /etc/sudoers.d/orbbec-cameras "
            "&& visudo -c >/dev/null && systemctl enable --now "
            + ' '.join(SERVICES)
        )
    )
    result = run(['ssh', remote, remote_setup], input_text=password + '\n', check=False)
    print(result.stdout.strip(), flush=True)
    if result.returncode != 0:
        # 若已配好免密 sudo，上面的 sudo -S 可能因无 tty 失败；直接重试免密路径。
        run(['ssh', remote, 'sudo', '-n', 'systemctl', 'enable', '--now', *SERVICES])

    for service in SERVICES:
        unit = f"""[Unit]
Description=Orbbec {service.replace('orbbec_', '').replace('.service', '')} camera (remote {ORIN_IP})
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User=nvidia
ExecStart=/usr/bin/ssh -o BatchMode=yes -o ConnectTimeout=10 {remote} /usr/bin/sudo -n /usr/bin/systemctl start {service}

[Install]
WantedBy=multi-user.target
"""
        run(['sudo', '-n', 'tee', f'/etc/systemd/system/{service}'], input_text=unit)
    run(['sudo', '-n', 'systemctl', 'daemon-reload'])
    run(['sudo', '-n', 'systemctl', 'enable', '--now', *SERVICES])

    print('腰/背相机自动化配置完成。', flush=True)


if __name__ == '__main__':
    main()
