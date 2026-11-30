import { RobotBridgeClient } from './RobotBridgeClient.js';

/**
 * 真机相机预览：工具栏「相机」按钮 + 倒三角多选菜单 + 每路相机一个可移动/缩放悬浮窗。
 *
 * 每路预览使用独立的 RobotBridgeClient（独立 WebSocket），因此背压、断线、
 * 订阅状态互不牵连；菜单查看/服务启停仍走主控制连接。
 */

const CAMERA_FPS = 10;
// 桥接实测：compressed（尤其 <=640 的 JPEG 透传）可稳定 20fps；raw 保持 10fps。
const CAMERA_FPS_COMPRESSED = 20;
const FIRST_FRAME_TIMEOUT_MS = 2500;
const PROBE_TIMEOUT_MS = 1500;
const PROBE_INTERVAL_MS = 5000;

const CAMERA_LABELS = {
    head: '头部相机',
    head_depth: '头部深度',
    waist: '腰部相机',
    waist_depth: '腰部深度',
    back: '背部相机',
    back_depth: '背部深度',
    wrist_left: '左腕相机',
    wrist_right: '右腕相机',
    stereo_depth: '双目深度',
    body_back_depth: '背部深度',
};

// Dex 的腰部相机服务在本体板内，不需要隐藏；仅隐藏 Pro 上经导航 Orin 跨机发布、
// 分片重组失败的 back / back_depth 两路大帧（约 2.7 MB）。待链路修复后恢复。
const HIDDEN_CAMERAS = new Set(['back', 'back_depth']);

// 与 dex_bridge.CAMERA_SERVICES 保持一致：RGB 与深度共用同一个 systemd 服务。
const CAMERA_SERVICES = {
    head: 'orbbec_head.service',
    head_depth: 'orbbec_head.service',
    waist: 'orbbec_waist.service',
    waist_depth: 'orbbec_waist.service',
    back: 'orbbec_back.service',
    back_depth: 'orbbec_back.service',
    wrist_left: 'realsense_wrist_left.service',
    wrist_right: 'realsense_wrist_right.service',
};

const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

export class RobotCameraUI {
    constructor({ client, log = () => {} }) {
        this.client = client;
        this.log = log;

        this.cameras = [];
        this.enabled = new Set();
        this.connected = false;
        this.visible = false;

        /** cameraId -> true/false/undefined */
        this.availability = new Map();
        /** serviceId（RGB 与深度共用） */
        this._serviceBusy = new Set();
        this._serviceAttempted = new Set();
        this._serviceRetryTimer = null;

        /** cameraId -> { id, win, img, overlay, client, watchdog, ... } */
        this.views = new Map();
        this._zIndex = 1300;

        this._probing = false;
        this._lastProbeAt = 0;
        this._probePromise = null;

        this._button = null;
        this._caret = null;
        this._menu = null;

        this._init();
    }

    _init() {
        this.client.onCameras = (msg) => this.setCameras(msg.cameras || []);
        this.client.onCameraFrame = (msg) => this._onFrame(msg);

        this._button = document.getElementById('toggle-camera-preview-btn');
        this._caret = document.getElementById('camera-menu-btn');
        if (!this._button || !this._caret) return;

        this._button.addEventListener('click', () => this.toggle());
        this._caret.addEventListener('click', (event) => {
            event.stopPropagation();
            if (this._menu && !this._menu.hidden) this._closeMenu();
            else this._openMenu();
        });

        document.addEventListener('click', (event) => {
            if (!this._menu || this._menu.hidden) return;
            if (this._menu.contains(event.target) || event.target === this._caret) return;
            this._closeMenu();
        });
        document.addEventListener('keydown', (event) => {
            if (event.key === 'Escape') this._closeMenu();
        });
    }

    // ---------- 连接 / 清单 ----------

    setConnected(connected, cameras = null) {
        this.connected = Boolean(connected);
        if (!this.connected) {
            this._closeAllViews();
            this.enabled.clear();
            this.cameras = [];
            this.availability.clear();
            this._serviceBusy.clear();
            this._serviceAttempted.clear();
            clearTimeout(this._serviceRetryTimer);
            this._serviceRetryTimer = null;
            this._closeMenu();
            this._updateButton();
            return;
        }
        this.setCameras(Array.isArray(cameras) ? cameras : []);
    }

    setCameras(cameras) {
        this.cameras = (cameras || []).filter(
            (camera) => camera && camera.id && !HIDDEN_CAMERAS.has(camera.id));
        const known = new Set(this.cameras.map((camera) => camera.id));

        for (const id of [...this.availability.keys()]) {
            if (!known.has(id)) this.availability.delete(id);
        }
        for (const id of [...this.enabled]) {
            if (!known.has(id)) this.enabled.delete(id);
        }

        if (this.visible) this._syncViews();
        if (this._menu && !this._menu.hidden) this._renderMenu();
    }

    // ---------- 预览开关 ----------

    toggle() {
        this.visible = !this.visible;
        if (this.visible) {
            if (!this.connected) {
                this.log('error', '请先连接机器人，再预览相机。');
                this.visible = false;
            } else if (!this.cameras.length) {
                this.log('warning', '当前设备没有可用相机。');
                this.visible = false;
            } else {
                this._syncViews();
            }
        } else {
            this._closeAllViews();
        }
        this._updateButton();
    }

    show() {
        if (!this.visible) this.toggle();
    }

    hide() {
        if (this.visible) this.toggle();
    }

    /** 菜单勾选变化：每选一个就多一个独立悬浮窗。 */
    toggleCamera(cameraId) {
        if (!cameraId) return;
        if (this.enabled.has(cameraId)) {
            this.enabled.delete(cameraId);
            this._closeView(cameraId);
        } else {
            this.enabled.add(cameraId);
            this.visible = true;
            this._openView(cameraId);
        }
        this._renderMenu();
        this._updateButton();
    }

    // ---------- 每路独立 WS + 独立悬浮窗 ----------

    _syncViews() {
        for (const id of [...this.views.keys()]) {
            if (!this.enabled.has(id)) this._closeView(id);
        }
        for (const id of this.enabled) {
            if (!this.views.has(id)) this._openView(id);
        }
    }

    _cameraUrl() {
        return this.client?.url || null;
    }

    async _openView(cameraId) {
        if (this.views.has(cameraId) || !this.connected) return;
        const url = this._cameraUrl();
        if (!url) {
            this.log('error', '机器人尚未连接，无法订阅相机。');
            return;
        }

        const view = this._createWindow(cameraId);
        this.views.set(cameraId, view);

        const client = new RobotBridgeClient();
        view.client = client;
        client.onCameraFrame = (msg) => this._onViewFrame(cameraId, msg);
        client.onClose = () => {
            if (!this.views.has(cameraId)) return;
            this._showViewOverlay(cameraId, '连接断开', '相机通道已断开');
        };

        try {
            await client.connect(url, { timeoutMs: 8000 });
            const ack = await client.subscribeCamera(cameraId, CAMERA_FPS);
            if (!ack?.accepted) {
                this.availability.set(cameraId, false);
                this._showViewOverlay(cameraId, '相机无信号', ack?.reason || '订阅失败');
                this._updateOverlayActions();
                this._renderMenu();
                return;
            }

            let fps = CAMERA_FPS;
            if (ack.transport === 'compressed' && CAMERA_FPS_COMPRESSED !== CAMERA_FPS) {
                const upgraded = await client.subscribeCamera(cameraId, CAMERA_FPS_COMPRESSED);
                if (upgraded?.accepted) fps = CAMERA_FPS_COMPRESSED;
                else this.log('warning', `${this._label(cameraId)} 压缩流提速失败，保持 ${CAMERA_FPS} fps`);
            }

            this._armViewWatchdog(cameraId);
            this.log('system', `相机预览：${this._label(cameraId)}（${ack.transport || 'raw'}，${fps} fps）`);
        } catch (err) {
            this.availability.set(cameraId, false);
            this._showViewOverlay(cameraId, '相机连接失败', err?.message || String(err));
            this._updateOverlayActions();
            this._renderMenu();
        }
    }

    _closeView(cameraId) {
        const view = this.views.get(cameraId);
        if (!view) return;
        clearTimeout(view.watchdog);
        try { view.client?.close(); } catch { /* ignore */ }
        view.win.remove();
        this.views.delete(cameraId);
    }

    _closeAllViews() {
        for (const id of [...this.views.keys()]) this._closeView(id);
    }

    _armViewWatchdog(cameraId) {
        const view = this.views.get(cameraId);
        if (!view) return;
        clearTimeout(view.watchdog);
        view.watchdog = setTimeout(() => {
            const current = this.views.get(cameraId);
            if (!current || current !== view) return;
            if (this.availability.get(cameraId) === true) return;
            this.availability.set(cameraId, false);
            this._showViewOverlay(cameraId, '相机无信号', `${this._label(cameraId)} 未启动或暂无图像`);
            this._updateOverlayActions();
            this._renderMenu();
        }, FIRST_FRAME_TIMEOUT_MS);
    }

    _onViewFrame(cameraId, msg) {
        const view = this.views.get(cameraId);
        if (!view) return;
        this.availability.set(cameraId, true);
        clearTimeout(view.watchdog);
        view.watchdog = null;
        view.overlay.hidden = true;
        if (msg?.data) view.img.src = `data:image/jpeg;base64,${msg.data}`;

        view.frames += 1;
        const now = performance.now();
        if (!view.fpsAt) view.fpsAt = now;
        if (now - view.fpsAt >= 1000) {
            view.fpsEl.textContent = `${(view.frames * 1000 / (now - view.fpsAt)).toFixed(1)} fps · ${msg.width}×${msg.height}`;
            view.frames = 0;
            view.fpsAt = now;
        }
    }

    /** 主连接上的相机帧（兼容旧桥接/探测帧）。 */
    _onFrame(msg) {
        const cameraId = msg?.camera;
        if (!cameraId) return;
        if (this.views.has(cameraId)) {
            this._onViewFrame(cameraId, msg);
            return;
        }
        this.availability.set(cameraId, true);
        this._renderMenu();
    }

    // ---------- 可用性探测（只探测未开窗口的相机） ----------

    async _probeAll() {
        try {
            await this._probeAllInner();
        } catch (err) {
            this.log('warning', `相机可用性探测失败：${err?.message || err}`);
        } finally {
            this._probing = false;
            this._probePromise = null;
        }
    }

    async _probeAllInner() {
        if (this._probing) return;
        if (Date.now() - this._lastProbeAt < PROBE_INTERVAL_MS) return;

        const targets = this.cameras
            .map((camera) => camera.id)
            .filter((id) => !this.views.has(id));
        if (!targets.length) return;

        this._probing = true;
        this._lastProbeAt = Date.now();
        for (const id of targets) this.availability.delete(id);
        this._renderMenu();

        try {
            for (const id of targets) {
                const ack = await this.client.subscribeCamera(id, 1);
                if (!ack?.accepted) this.availability.set(id, false);
            }
            await delay(PROBE_TIMEOUT_MS);
        } finally {
            for (const id of targets) {
                try { await this.client.unsubscribeCamera(id); } catch { /* ignore */ }
            }
        }
        for (const id of targets) {
            if (this.availability.get(id) !== true) this.availability.set(id, false);
        }
        this._renderMenu();
    }

    // ---------- 菜单 ----------

    _ensureMenu() {
        if (this._menu) return this._menu;
        const menu = document.createElement('div');
        menu.className = 'joint-axes-menu camera-menu';
        menu.hidden = true;
        const head = document.createElement('div');
        head.className = 'joint-axes-menu-head';
        const title = document.createElement('span');
        title.textContent = '相机预览（多选）';
        head.appendChild(title);
        const list = document.createElement('div');
        list.className = 'joint-axes-menu-list camera-menu-list';
        menu.append(head, list);
        menu.addEventListener('click', (event) => event.stopPropagation());
        document.body.appendChild(menu);
        this._menu = menu;
        return menu;
    }

    _openMenu() {
        if (!this.connected) {
            this.log('error', '请先连接机器人，再选择相机。');
            return;
        }
        const menu = this._ensureMenu();
        this._renderMenu();
        menu.hidden = false;
        this._caret.setAttribute('aria-expanded', 'true');
        const rect = this._caret.getBoundingClientRect();
        const width = menu.offsetWidth || 240;
        const height = menu.offsetHeight || 180;
        const left = Math.min(Math.max(8, rect.right - width), Math.max(8, window.innerWidth - width - 8));
        const below = rect.bottom + 8;
        menu.style.left = `${left}px`;
        menu.style.top = `${below + height <= window.innerHeight - 8 ? below : Math.max(8, rect.top - height - 8)}px`;
        this._probePromise = this._probeAll();
    }

    _closeMenu() {
        if (this._menu) this._menu.hidden = true;
        this._caret?.setAttribute('aria-expanded', 'false');
    }

    _renderMenu() {
        if (!this._menu) return;
        const list = this._menu.querySelector('.camera-menu-list');
        list.innerHTML = '';

        if (!this.cameras.length) {
            const empty = document.createElement('div');
            empty.className = 'camera-menu-empty';
            empty.textContent = '当前设备没有可用相机';
            list.appendChild(empty);
            return;
        }

        // 同组（RGB + 深度）共享一个服务：任一路无画面即视为该服务未就绪，
        // 且只在组内第一路显示一个启动/重启按钮，避免重复启停同一服务。
        const serviceShown = new Set();
        for (const camera of this.cameras) {
            const state = this.availability.get(camera.id);
            const unavailable = state === false;
            const pending = this._probing && state === undefined;
            const service = this._serviceOf(camera.id);
            const busy = this._serviceBusy.has(service);
            const group = this.cameras.filter((item) => this._serviceOf(item.id) === service);
            const groupDown = group.some((item) => this.availability.get(item.id) === false);
            const showService = groupDown && !serviceShown.has(service);
            if (showService) serviceShown.add(service);

            const row = document.createElement('div');
            row.className = 'camera-menu-row';

            const label = document.createElement('button');
            label.type = 'button';
            label.className = [
                'camera-menu-item',
                this.enabled.has(camera.id) ? 'active' : '',
                unavailable ? 'unavailable' : '',
            ].filter(Boolean).join(' ');
            label.disabled = unavailable && !this.enabled.has(camera.id);
            label.title = unavailable ? '相机未启动或暂无图像' : '勾选后弹出独立预览窗';

            const check = document.createElement('span');
            check.className = 'camera-menu-check';
            check.textContent = this.enabled.has(camera.id) ? '✓' : '';
            const name = document.createElement('span');
            name.textContent = this._label(camera.id);
            const tag = document.createElement('span');
            tag.className = 'camera-menu-tag';
            tag.textContent = groupDown
                ? (busy ? '启动中…' : '未启动')
                : pending ? '检测中…' : (camera.transport || camera.id);
            label.append(check, name, tag);
            label.addEventListener('click', () => {
                this.toggleCamera(camera.id);
                this._closeMenu();
            });
            row.appendChild(label);

            if (showService) {
                const start = document.createElement('button');
                start.type = 'button';
                start.className = 'camera-menu-service';
                start.textContent = busy ? '启动中…' : (this._serviceAttempted.has(service) ? '重启' : '启动');
                start.disabled = busy;
                start.title = `启动或重启 ${service}（同时影响 RGB 与深度）`;
                start.addEventListener('click', (event) => {
                    event.stopPropagation();
                    this._startCameraService(camera.id);
                });
                row.appendChild(start);
            }
            list.appendChild(row);
        }
    }

    /** 该相机对应的 systemd 服务（RGB 与深度共用）。 */
    _serviceOf(cameraId) {
        return CAMERA_SERVICES[cameraId] || cameraId;
    }

    /** 与服务同组的所有相机 id。 */
    _serviceGroup(service) {
        return this.cameras.filter((item) => this._serviceOf(item.id) === service).map((item) => item.id);
    }

    /** 通过桥接重启该相机所属 systemd 服务，成功后重新探测整组。 */
    async _startCameraService(cameraId) {
        const service = this._serviceOf(cameraId);
        if (this._serviceBusy.has(service)) return;
        this._serviceBusy.add(service);
        this._renderMenu();
        this._updateOverlayActions();
        try {
            const ack = await this.client.cameraService(cameraId, 'restart');
            const group = this._serviceGroup(service);
            const label = group.map((id) => this._label(id)).join(' / ') || this._label(cameraId);
            if (ack?.accepted) {
                this._serviceAttempted.add(service);
                for (const id of group) this.availability.delete(id);
                this.log('system', `已重启 ${service}（${label}），正在等待画面…`);
                clearTimeout(this._serviceRetryTimer);
                let attempts = 0;
                const retry = () => {
                    this._serviceRetryTimer = null;
                    if (!this.connected) return;
                    if (group.every((id) => this.availability.get(id) === true)) return;
                    if (attempts++ >= 3) return;
                    this._lastProbeAt = 0;
                    this._probePromise = this._probeAll();
                    this._serviceRetryTimer = setTimeout(retry, 3500);
                };
                this._serviceRetryTimer = setTimeout(retry, 4000);
            } else {
                this.log('warning', `启动 ${service} 失败：${ack?.reason || '未知原因'}`);
            }
        } catch (err) {
            this.log('error', `启动 ${service} 异常：${err?.message || err}`);
        } finally {
            this._serviceBusy.delete(service);
            this._renderMenu();
            this._updateOverlayActions();
        }
    }

    // ---------- 悬浮窗（可拖动 / 可缩放） ----------

    _createWindow(cameraId) {
        const win = document.createElement('div');
        win.className = 'robot-camera-window';
        const offset = this.views.size % 6;
        win.style.left = `${Math.max(8, window.innerWidth - 380 - offset * 24)}px`;
        win.style.top = `${80 + offset * 28}px`;
        win.style.zIndex = String(++this._zIndex);

        const head = document.createElement('div');
        head.className = 'robot-camera-window-head';
        const title = document.createElement('span');
        title.className = 'robot-camera-window-title';
        title.textContent = this._label(cameraId);
        const fps = document.createElement('span');
        fps.className = 'robot-camera-window-fps';
        fps.textContent = '--';
        const close = document.createElement('button');
        close.type = 'button';
        close.className = 'robot-camera-window-close';
        close.textContent = '×';
        close.title = '关闭该相机窗口';
        close.addEventListener('click', (event) => {
            event.stopPropagation();
            this.enabled.delete(cameraId);
            this._closeView(cameraId);
            this._renderMenu();
            this._updateButton();
        });
        head.append(title, fps, close);

        const body = document.createElement('div');
        body.className = 'robot-camera-window-body';
        const img = document.createElement('img');
        img.alt = this._label(cameraId);
        const overlay = document.createElement('div');
        overlay.className = 'robot-camera-overlay';
        overlay.hidden = true;
        const overlayTitle = document.createElement('strong');
        const overlayDetail = document.createElement('span');
        const action = document.createElement('button');
        action.type = 'button';
        action.className = 'robot-camera-overlay-action';
        action.hidden = true;
        action.addEventListener('click', (event) => {
            event.stopPropagation();
            this._startCameraService(cameraId);
        });
        overlay.append(overlayTitle, overlayDetail, action);
        body.append(img, overlay);
        win.append(head, body);
        document.body.appendChild(win);

        this._bindWindowDrag(win, head);
        return {
            id: cameraId, win, head, img, overlay, overlayTitle, overlayDetail, action, fpsEl: fps,
            client: null, watchdog: null, frames: 0, fpsAt: 0
        };
    }

    _bindWindowDrag(win, head) {
        let startX = 0;
        let startY = 0;
        let originLeft = 0;
        let originTop = 0;
        const onMove = (event) => {
            win.style.left = `${Math.max(0, originLeft + event.clientX - startX)}px`;
            win.style.top = `${Math.max(0, originTop + event.clientY - startY)}px`;
        };
        const onUp = () => {
            document.removeEventListener('pointermove', onMove);
            document.removeEventListener('pointerup', onUp);
        };
        head.addEventListener('pointerdown', (event) => {
            if (event.target.closest('button')) return;
            win.style.zIndex = String(++this._zIndex);
            startX = event.clientX;
            startY = event.clientY;
            originLeft = win.offsetLeft;
            originTop = win.offsetTop;
            document.addEventListener('pointermove', onMove);
            document.addEventListener('pointerup', onUp);
            event.preventDefault();
        });
        win.addEventListener('pointerdown', () => {
            win.style.zIndex = String(++this._zIndex);
        });
    }

    _showViewOverlay(cameraId, title, detail = '') {
        const view = this.views.get(cameraId);
        if (!view) return;
        view.overlayTitle.textContent = title;
        view.overlayDetail.textContent = detail;
        view.overlay.hidden = false;
        this._updateOverlayActions();
    }

    _updateOverlayActions() {
        for (const view of this.views.values()) {
            const service = this._serviceOf(view.id);
            const busy = this._serviceBusy.has(service);
            view.action.hidden = this.availability.get(view.id) !== false;
            view.action.disabled = busy;
            view.action.textContent = busy
                ? '启动中…'
                : (this._serviceAttempted.has(service) ? '重启相机服务' : '启动相机服务');
        }
    }

    _updateButton() {
        if (!this._button) return;
        const active = this.visible && this.enabled.size > 0;
        this._button.classList.toggle('active', active);
        this._button.setAttribute('data-checked', String(active));
        this._button.title = active ? '关闭全部相机预览' : '预览真机相机画面';
    }

    _label(cameraId) {
        return CAMERA_LABELS[cameraId] || cameraId;
    }
}
