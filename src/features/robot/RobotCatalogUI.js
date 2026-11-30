/**
 * 机型预览选择器：网页左上角的下拉列表。
 *
 * 读取 robot/index.json（由 scripts/generate-robot-index.mjs 生成），
 * 按"机器人型号-末端执行器"标识各机型变体（如 walker-tienkung-dex-inspire），
 * 选中后从服务端加载对应 URDF 并交给现有模型加载流程渲染。
 */
const CUSTOM_VALUE = '__custom_model__';

/**
 * 按真机末端协议类型挑选预览变体。
 *
 * 用于"真机换了末端（如因时 → 强脑）但页面仍加载旧变体"的自动对齐：
 * 先在同机型里找，避免把 walker-tienkung-dex 的真机切到别的机型模型。
 *
 * @param {Array<{id: string, model: string, endEffectorTypes?: string[]}>} entries
 * @param {string} type 真机 hands.type（如 brainco-6-raw）
 * @param {string|null} [preferredModel] 优先匹配的机型 id
 * @returns {object|null}
 */
export function pickEndEffectorEntry(entries, type, preferredModel = null) {
    if (!Array.isArray(entries) || !type) return null;
    const supported = entries.filter(entry =>
        Array.isArray(entry?.endEffectorTypes) && entry.endEffectorTypes.includes(type));
    if (!supported.length) return null;
    const sameModel = preferredModel
        ? supported.filter(entry => entry.model === preferredModel)
        : [];
    return (sameModel.length ? sameModel : supported)[0];
}

export class RobotCatalogUI {
    constructor({ fileHandler, onSelect = null }) {
        this.fileHandler = fileHandler;
        this.onSelect = onSelect;   // (entry|null) 机型变体切换时通知外部（末端类型校验）
        this.entries = [];
        this.currentId = null;
        this.loading = false;
        this._loadPromise = null;
        this.ready = null;
        this.folderInput = null;
    }

    async init() {
        const select = document.getElementById('robot-catalog-select');
        if (!select) return;

        select.addEventListener('change', () => {
            const id = select.value;
            if (id === CUSTOM_VALUE) {
                this.openCustomModelPicker();
                select.value = this.currentId || '';
                return;
            }
            if (id) this.select(id);
        });

        this.ready = (async () => {
            try {
                const indexUrl = new URL('robot/index.json', document.baseURI);
                indexUrl.searchParams.set('t', String(Date.now()));
                const response = await fetch(indexUrl.href, { cache: 'no-store' });
                if (!response.ok) throw new Error(`HTTP ${response.status}`);
                const index = await response.json();
                this.entries = index.robots || [];
                this.render(select);
            } catch (error) {
                console.warn('[robot-catalog] 机型索引加载失败:', error);
                select.innerHTML = '<option value="">机型索引不可用</option>';
                select.disabled = true;
            }
        })();
        return this.ready;
    }

    render(select) {
        const groups = new Map();
        for (const entry of this.entries) {
            if (!groups.has(entry.model)) groups.set(entry.model, []);
            groups.get(entry.model).push(entry);
        }

        let html = '<option value="">选择机型…</option>';
        html += `<option value="${CUSTOM_VALUE}">${escapeHtml(
            window.i18n?.t('catalogCustom') || '＋ 新建机型 / 自定义机型…'
        )}</option>`;
        for (const [model, list] of groups) {
            const displayName = list[0].displayName || model;
            html += `<optgroup label="${escapeHtml(displayName)}">`;
            for (const entry of list) {
                html += `<option value="${escapeHtml(entry.id)}">${escapeHtml(entry.label)}</option>`;
            }
            html += '</optgroup>';
        }
        select.innerHTML = html;
        select.disabled = false;
    }

    async select(id) {
        // 连接握手可能与上一次模型加载重叠；等待前一次完成后再切，
        // 否则自动对齐会被 loading 守卫直接丢弃并误报“未找到匹配变体”。
        if (this.loading && this._loadPromise) await this._loadPromise;

        const entry = this.entries.find(item => item.id === id);
        if (!entry) return false;
        if (entry.id === this.currentId) return true;

        this.loading = true;
        this.setStatus('加载中…', true);
        const select = document.getElementById('robot-catalog-select');
        if (select) select.disabled = true;

        try {
            this._loadPromise = this.fileHandler.loadModelFromUrl({
                url: entry.urdf,
                name: entry.urdf.split('/').pop()
            });
            await this._loadPromise;
            this.currentId = entry.id;
            this.setStatus(entry.label, false);
            this.onSelect?.(entry);
            return true;
        } catch (error) {
            console.error('[robot-catalog] 机型加载失败:', error);
            this.currentId = null;
            this.setStatus(`加载失败: ${error.message}`, false, true);
            if (select) select.value = '';
            return false;
        } finally {
            this.loading = false;
            this._loadPromise = null;
            if (select) select.disabled = false;
        }
    }

    /**
     * “新建机型 / 自定义机型”：打开文件面板并弹出文件夹选择框。
     * 选中的文件会以 drop 事件交给现有文件加载流程（与文件面板的“Load Folder”一致）。
     */
    openCustomModelPicker() {
        this.openFilesPanel();
        this.pickFolder();
    }

    openFilesPanel() {
        const panel = document.getElementById('floating-files-panel');
        const button = document.getElementById('toggle-files-panel');
        if (!panel) return;
        const visible = panel.style.display !== 'none'
            && getComputedStyle(panel).display !== 'none'
            && panel.style.opacity !== '0';
        if (!visible) button?.click();
    }

    pickFolder() {
        if (!this.folderInput) {
            const input = document.createElement('input');
            input.type = 'file';
            input.multiple = true;
            input.webkitdirectory = true;
            input.hidden = true;
            input.addEventListener('change', (event) => {
                const files = Array.from(event.target.files || []);
                if (files.length) {
                    const dataTransfer = new DataTransfer();
                    files.forEach((file) => dataTransfer.items.add(file));
                    document.body.dispatchEvent(new DragEvent('drop', {
                        bubbles: true,
                        cancelable: true,
                        dataTransfer
                    }));
                }
                input.value = '';
            });
            document.body.appendChild(input);
            this.folderInput = input;
        }
        this.folderInput.click();
    }

    /** 当前预览变体所属机型（未选择时 null）。 */
    currentModel() {
        return this.entries.find(entry => entry.id === this.currentId)?.model || null;
    }

    /**
     * 按真机末端协议类型切换预览变体（仅供显式调用）。
     * 连接握手不会自动调用它：预览机型始终由用户在下拉框中选择，错配只告警。
     *
     * @returns {Promise<boolean>} 是否完成切换（已是目标变体也返回 true）
     */
    async selectByEndEffectorType(type, { model = null } = {}) {
        // 连接可能早于 index.json 拉取完成，先等目录就绪再匹配。
        if (this.ready) await this.ready;
        const preferred = model || this.currentModel();
        const entry = pickEndEffectorEntry(this.entries, type, preferred);
        if (!entry) return false;
        if (entry.id === this.currentId) return true;
        const select = document.getElementById('robot-catalog-select');
        if (select) select.value = entry.id;
        const switched = await this.select(entry.id);
        return switched && this.currentId === entry.id;
    }

    setStatus(text, loading = false, isError = false) {
        const el = document.getElementById('robot-catalog-status');
        if (!el) return;
        el.textContent = text;
        el.classList.toggle('loading', loading);
        el.classList.toggle('error', isError);
    }
}

function escapeHtml(value) {
    return String(value ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
}
