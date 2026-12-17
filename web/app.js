/* =============================================================================
 * CollectImage WebUI
 * 无构建步骤原生脚本。所有来自后端 / 用户的动态文本均通过 textContent 或 DOM API 写入，
 * 不拼接 HTML 字符串（XSS 安全红线）。
 * ============================================================================= */
'use strict';

const API_BASE = '';

// ---------------------------------------------------------------------------
// 全局状态
// ---------------------------------------------------------------------------
let currentPage = 0;
let pageSize = 12;
let totalImages = 0;
let currentImageId = null;
let currentDetail = null;
let currentFilter = 'all';
let aiOnly = false;
let currentSort = 'default';
let isSearchMode = false;
let currentSearchKeyword = '';
let currentMatchedEntities = [];
let loginPage, mainPage, loginForm, loginError, imageGrid;
let currentLoadedImages = [];
let listRevision = 0;
let detailRevision = 0;
let detailDirty = false;
let confirmBusy = false;
let isLoadingMore = false;
let hasMoreImages = true;
let listExhausted = false;
let infiniteObserver = null;
let imagesStale = true;
let activeTab = 'images';
let sessionExpiredHandled = false;
let lastStats = null;

let selectedImages = new Set();
let batchMode = false;
let batchBusy = false;

// ---------------------------------------------------------------------------
// 通用工具
// ---------------------------------------------------------------------------
const $ = (id) => document.getElementById(id);

// HTML 转义（保留以供极少数必须拼接字符串的场景；本文件优先使用 DOM API）
function escapeHtml(value) {
    return String(value ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

const EL_PROPS = new Set(['value', 'checked', 'disabled', 'tabIndex', 'src', 'alt', 'href', 'htmlFor', 'type', 'title', 'placeholder', 'rows', 'min', 'max', 'step', 'download', 'loading', 'id', 'name', 'selected']);

// 安全 DOM 构建：字符串子节点一律作为文本节点插入
function el(tag, props, ...children) {
    const node = document.createElement(tag);
    if (props) {
        for (const [k, v] of Object.entries(props)) {
            if (v === undefined || v === null || v === false) continue;
            if (k === 'class') node.className = v;
            else if (k === 'text') node.textContent = String(v);
            else if (k === 'dataset') Object.assign(node.dataset, v);
            else if (k.startsWith('on') && typeof v === 'function') node.addEventListener(k.slice(2).toLowerCase(), v);
            else if (EL_PROPS.has(k)) node[k] = v;
            else node.setAttribute(k, v === true ? '' : String(v));
        }
    }
    appendChildren(node, children);
    return node;
}

function appendChildren(node, children) {
    for (const child of children.flat(Infinity)) {
        if (child === null || child === undefined || child === false) continue;
        node.appendChild(child instanceof Node ? child : document.createTextNode(String(child)));
    }
    return node;
}

const SVG_NS = 'http://www.w3.org/2000/svg';
function svgEl(tag, attrs = {}, ...children) {
    const node = document.createElementNS(SVG_NS, tag);
    for (const [k, v] of Object.entries(attrs)) {
        if (v === undefined || v === null) continue;
        if (k === 'text') node.textContent = String(v);
        else node.setAttribute(k, String(v));
    }
    children.flat().forEach(c => c && node.appendChild(c));
    return node;
}

function setText(id, value) {
    const node = typeof id === 'string' ? $(id) : id;
    if (node) node.textContent = String(value ?? '');
}

function toNum(v, fallback = 0) {
    const n = Number(v);
    return Number.isFinite(n) ? n : fallback;
}

function fmtNum(v) {
    if (v === undefined || v === null || v === '') return '—';
    const n = Number(v);
    return Number.isFinite(n) ? n.toLocaleString() : String(v);
}

function fmtPercent(part, total) {
    const t = toNum(total);
    if (t <= 0) return '—';
    return `${Math.round((toNum(part) / t) * 1000) / 10}%`;
}

function fmtMs(ms) {
    const n = toNum(ms, -1);
    if (n < 0) return '—';
    return n >= 1000 ? `${(n / 1000).toFixed(n >= 10000 ? 0 : 1)}s` : `${Math.round(n)}ms`;
}

function fmtBytes(bytes) {
    const n = toNum(bytes, -1);
    if (n < 0) return '—';
    const units = ['B', 'KB', 'MB', 'GB', 'TB'];
    let v = n, i = 0;
    while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
    return `${v.toFixed(i === 0 ? 0 : 1)} ${units[i]}`;
}

function parseTs(ts) {
    if (ts === undefined || ts === null || ts === '' || ts === 0 || ts === '0') return null;
    if (typeof ts === 'number' || /^\d+(\.\d+)?$/.test(String(ts))) {
        const n = Number(ts);
        const d = new Date(n > 1e12 ? n : n * 1000);
        return Number.isNaN(d.getTime()) ? null : d;
    }
    const d = new Date(ts);
    return Number.isNaN(d.getTime()) ? null : d;
}

function fmtRelative(date) {
    const diff = (Date.now() - date.getTime()) / 1000;
    const abs = Math.abs(diff);
    const suffix = diff >= 0 ? '前' : '后';
    if (abs < 45) return diff >= 0 ? '刚刚' : '即将';
    if (abs < 3600) return `${Math.round(abs / 60)} 分钟${suffix}`;
    if (abs < 86400) return `${Math.round(abs / 3600)} 小时${suffix}`;
    if (abs < 86400 * 30) return `${Math.round(abs / 86400)} 天${suffix}`;
    return '';
}

function fmtTime(ts, { relative = true } = {}) {
    const d = parseTs(ts);
    if (!d) return '—';
    const abs = d.toLocaleString();
    const rel = relative ? fmtRelative(d) : '';
    return rel ? `${abs}（${rel}）` : abs;
}

function fmtInterval(hours) {
    const h = toNum(hours, 0);
    if (h <= 0) return '—';
    if (h % 24 === 0) return `每 ${h / 24} 天`;
    return `每 ${h} 小时`;
}

function debounce(fn, wait) {
    let t = null;
    return (...args) => { clearTimeout(t); t = setTimeout(() => fn(...args), wait); };
}

function parseCharacters(raw) {
    if (!raw) return [];
    try {
        const v = typeof raw === 'string' ? JSON.parse(raw) : raw;
        if (Array.isArray(v)) {
            return v.filter(c => c && typeof c === 'object')
                .map(c => ({ name: String(c.name ?? '').trim(), work: String(c.work ?? '').trim() }))
                .filter(c => c.name || c.work);
        }
    } catch (_) { /* 非 JSON：按纯文本处理 */ }
    const s = String(raw).trim();
    return s && s !== '[]' ? [{ name: s, work: '' }] : [];
}

function formatCharacterText(raw) {
    const chars = parseCharacters(raw);
    if (!chars.length) return '未识别角色';
    return chars.map(c => (c.work ? `${c.name || '?'} [${c.work}]` : c.name)).join(', ');
}

function isAiDetected(v) {
    return v === true || String(v).toLowerCase() === 'true';
}

function imageUrl(fileName, thumb = false) {
    return `${API_BASE}/images/${encodeURIComponent(String(fileName || ''))}${thumb ? '?size=thumb' : ''}`;
}

function setBusy(btn, busy) {
    if (!btn) return;
    btn.disabled = busy;
    btn.classList.toggle('is-busy', busy);
    btn.setAttribute('aria-busy', busy ? 'true' : 'false');
}

// ---------------------------------------------------------------------------
// API 封装：统一 JSON 解析、错误降级与登录过期处理
// ---------------------------------------------------------------------------
async function api(path, { method = 'GET', body, query } = {}) {
    let url = API_BASE + path;
    if (query) {
        const qs = new URLSearchParams();
        for (const [k, v] of Object.entries(query)) {
            if (v !== undefined && v !== null && v !== '') qs.append(k, String(v));
        }
        const s = qs.toString();
        if (s) url += (url.includes('?') ? '&' : '?') + s;
    }
    const init = { method, headers: {} };
    if (body !== undefined) {
        init.headers['Content-Type'] = 'application/json';
        init.body = JSON.stringify(body);
    }
    let res;
    try {
        res = await fetch(url, init);
    } catch (e) {
        return { ok: false, status: 0, data: { success: false, error: `网络错误：${e?.message || e}` } };
    }
    let data = null;
    try { data = await res.json(); } catch (_) { data = null; }
    if (!data || typeof data !== 'object') data = { success: false, error: `HTTP ${res.status}` };
    if (res.status === 401 && mainPage && !mainPage.classList.contains('hidden')) handleSessionExpired();
    return { ok: res.ok && data.success === true, status: res.status, data };
}

function apiMissing(status) {
    return status === 404 || status === 405 || status === 501;
}

function handleSessionExpired() {
    if (sessionExpiredHandled) return;
    sessionExpiredHandled = true;
    showToast('登录已过期或密码已修改，请重新登录', 'warning', { duration: 5000 });
    showLoginPage();
}

// ---------------------------------------------------------------------------
// 气泡反馈
// ---------------------------------------------------------------------------
const TOAST_ICONS = { success: '✓', error: '✕', warning: '!', info: 'i' };
const TOAST_MAX = 5;

function showToast(message, type = 'success', { persistent = false, duration } = {}) {
    const stack = $('toast-stack');
    const kind = TOAST_ICONS[type] ? type : 'success';
    const text = el('span', { class: 'toast-text', text: String(message ?? '') });
    const close = el('button', { type: 'button', class: 'toast-close', 'aria-label': '关闭提示', text: '×' });
    const toast = el('div', { class: `toast-bubble toast-${kind}`, role: kind === 'error' ? 'alert' : 'status' },
        el('span', { class: 'toast-icon', 'aria-hidden': 'true', text: TOAST_ICONS[kind] }), text, close);

    let timer = null;
    const ttl = duration ?? (kind === 'error' ? 5000 : kind === 'warning' ? 4000 : 2800);
    const dismiss = () => {
        clearTimeout(timer);
        if (!toast.isConnected || toast.classList.contains('toast-leaving')) return;
        toast.classList.add('toast-leaving');
        setTimeout(() => toast.remove(), 220);
    };
    const arm = () => { if (!persistent) { clearTimeout(timer); timer = setTimeout(dismiss, ttl); } };
    close.addEventListener('click', dismiss);
    toast.addEventListener('mouseenter', () => clearTimeout(timer));
    toast.addEventListener('mouseleave', arm);

    if (stack) {
        stack.appendChild(toast);
        const live = stack.querySelectorAll('.toast-bubble:not(.toast-leaving)');
        for (let i = 0; i < live.length - TOAST_MAX; i++) live[i].remove();
        arm();
    }
    return {
        update(msg) { text.textContent = String(msg ?? ''); },
        close: dismiss,
    };
}

// ---------------------------------------------------------------------------
// 确认弹窗（Promise）
// ---------------------------------------------------------------------------
function showConfirm(title, message, { okText = '确定', cancelText = '取消', danger = false } = {}) {
    return new Promise((resolve) => {
        const modal = $('confirm-modal');
        const overlay = $('confirm-overlay');
        const cancelBtn = $('confirm-cancel');
        const okBtn = $('confirm-ok');
        if (!modal) { resolve(false); return; }

        setText('confirm-title', title);
        setText('confirm-message', message);
        okBtn.textContent = okText;
        cancelBtn.textContent = cancelText;
        okBtn.classList.toggle('is-danger', danger);
        const priorFocus = document.activeElement;
        modal.classList.remove('hidden');
        (danger ? cancelBtn : okBtn).focus();

        function dialogKey(e) {
            if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); finish(false); }
            else if (e.key === 'Tab') { e.preventDefault(); (document.activeElement === cancelBtn ? okBtn : cancelBtn).focus(); }
        }
        function finish(result) {
            modal.classList.add('hidden');
            modal.removeEventListener('keydown', dialogKey);
            cancelBtn.removeEventListener('click', onCancel);
            okBtn.removeEventListener('click', onOk);
            overlay.removeEventListener('click', onCancel);
            priorFocus?.focus?.();
            resolve(result);
        }
        function onCancel() { finish(false); }
        function onOk() { finish(true); }
        modal.addEventListener('keydown', dialogKey);
        cancelBtn.addEventListener('click', onCancel);
        okBtn.addEventListener('click', onOk);
        overlay.addEventListener('click', onCancel);
    });
}

// ---------------------------------------------------------------------------
// 通用弹窗
// ---------------------------------------------------------------------------
const modalFocusMemory = new Map();

function openModal(id) {
    const modal = $(id);
    if (!modal) return;
    modalFocusMemory.set(id, document.activeElement);
    modal.classList.remove('hidden');
    const focusable = modal.querySelector('input:not([type="hidden"]):not(.hidden),select,textarea,button:not(.modal-close)');
    (focusable || modal.querySelector('.modal-close'))?.focus();
}

function closeModal(target) {
    const modal = typeof target === 'string' ? $(target) : target;
    if (!modal || modal.classList.contains('hidden')) return;
    modal.classList.add('hidden');
    if (modal.id === 'import-modal') resetImportSelection();
    const prior = modalFocusMemory.get(modal.id);
    modalFocusMemory.delete(modal.id);
    prior?.focus?.();
}

function setupModals() {
    document.querySelectorAll('.modal [data-close-modal]').forEach(btn => {
        btn.addEventListener('click', () => closeModal(btn.closest('.modal')));
    });
}

// ---------------------------------------------------------------------------
// 主题
// ---------------------------------------------------------------------------
const THEME_STORAGE_KEY = 'collectimage_webui_theme';

function getPreferredTheme() {
    try {
        const qTheme = new URLSearchParams(window.location.search).get('theme');
        if (qTheme === 'dark' || qTheme === 'light') return qTheme;
        const saved = localStorage.getItem(THEME_STORAGE_KEY);
        if (saved === 'dark' || saved === 'light') return saved;
    } catch (_) { /* ignore */ }
    return window.matchMedia?.('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
}

function applyTheme(theme) {
    const mode = theme === 'dark' ? 'dark' : 'light';
    document.documentElement.setAttribute('data-theme', mode);
    try { localStorage.setItem(THEME_STORAGE_KEY, mode); } catch (_) { /* ignore */ }
    document.querySelectorAll('.theme-toggle-btn').forEach(btn => {
        btn.textContent = mode === 'dark' ? '☀ 亮色' : '◐ 暗色';
        btn.title = mode === 'dark' ? '切换到亮色模式' : '切换到暗色模式';
    });
    if (activeTab === 'stats' && atStats) renderHourlyChart(atStats.hourly);
}

function setupThemeToggle() {
    applyTheme(getPreferredTheme());
    document.querySelectorAll('.theme-toggle-btn').forEach(btn => {
        btn.addEventListener('click', () => {
            const current = document.documentElement.getAttribute('data-theme') || 'light';
            applyTheme(current === 'dark' ? 'light' : 'dark');
        });
    });
}

// ---------------------------------------------------------------------------
// 启动
// ---------------------------------------------------------------------------
document.addEventListener('DOMContentLoaded', async () => {
    setupThemeToggle();
    loginPage = $('login-page');
    mainPage = $('main-page');
    loginForm = $('login-form');
    loginError = $('login-error');
    imageGrid = $('image-grid');

    setInspectorEnabled(false);
    setupModals();
    bindEventListeners();
    setupInfiniteScroll();
    setupStickyToolbar();
    setupLightbox();
    window.addEventListener('keydown', onGlobalKeydown);
    window.addEventListener('beforeunload', (e) => {
        if (detailDirty || configDirtyCount > 0) { e.preventDefault(); e.returnValue = ''; }
    });
    document.addEventListener('visibilitychange', () => {
        if (!document.hidden && isLoggedInView()) refreshAnimeTraceStats();
    });
    await checkAuth();
});

function isLoggedInView() {
    return mainPage && !mainPage.classList.contains('hidden');
}

async function checkAuth() {
    try {
        const response = await fetch(`${API_BASE}/api/auth/info`);
        const data = await response.json();
        if (data.success && data.logged_in) {
            await enterMainView({ cleanup: true });
        } else {
            showLoginPage();
        }
    } catch (e) {
        console.error('Auth check error:', e);
        showLoginPage();
    }
}

async function enterMainView({ cleanup = false } = {}) {
    sessionExpiredHandled = false;
    showMainPage();
    if (cleanup) await cleanupMissingFiles();
    refreshMonitorFacts();
    refreshAnimeTraceStats();
    switchTab('images', { force: true });
}

function showLoginPage() {
    loginPage.classList.remove('hidden');
    mainPage.classList.add('hidden');
    currentImageId = null;
    listRevision++;
    detailRevision++;
    stopLogPolling();
    stopSyncPoll();
    stopAtPolling();
    closeLightbox();
    imagesStale = true;
    setTimeout(() => $('password')?.focus(), 30);
}

function showMainPage() {
    loginPage.classList.add('hidden');
    mainPage.classList.remove('hidden');
    loginError?.classList.add('hidden');
}

// 页面加载时清理无效记录（数据库有记录但文件缺失）
async function cleanupMissingFiles() {
    await api('/api/maintenance/cleanup', { method: 'POST', body: { type: 'db' } });
}

// ---------------------------------------------------------------------------
// 顶层标签页
// ---------------------------------------------------------------------------
function switchTab(tabName, { force = false, skipLoad = false } = {}) {
    const prev = activeTab;
    activeTab = tabName;
    document.querySelectorAll('.nav-tab').forEach(b => {
        const on = b.dataset.tab === tabName;
        b.classList.toggle('active', on);
        b.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    document.querySelectorAll('.tab-content').forEach(c => c.classList.add('hidden'));
    $(`tab-${tabName}`)?.classList.remove('hidden');

    if (tabName === 'logs') startLogPolling(logBuffer.length === 0);
    else stopLogPolling();

    if (tabName !== 'aliases') stopSyncPoll({ keepIfRunning: true });

    if (tabName === 'images') {
        if (!skipLoad && (force || imagesStale || !currentLoadedImages.length)) {
            imagesStale = false;
            loadImages();
        }
    } else if (tabName === 'stats') {
        loadStats();
    } else if (tabName === 'aliases') {
        loadAliases();
        loadSyncStatus();
    } else if (tabName === 'config') {
        if (!configSchema || configDirtyCount === 0) loadConfig();
    }
    if (prev !== tabName) window.scrollTo({ top: 0, behavior: 'instant' });
}

// 从任意页面跳转到图片管理并检索关键词
function jumpToSearch(keyword) {
    const q = String(keyword || '').trim();
    if (!q) return;
    const input = $('search-keyword');
    if (input) input.value = q;
    updateSearchClear();
    switchTab('images', { skipLoad: true });
    searchImagesWithAlias(q);
}

// 从任意页面跳转到图片管理并切换筛选
function jumpToFilter(filter, { ai = null, clearSearch = true } = {}) {
    if (clearSearch) {
        isSearchMode = false;
        currentSearchKeyword = '';
        const input = $('search-keyword');
        if (input) input.value = '';
        updateSearchClear();
    }
    if (filter) setFilterUI(filter);
    if (ai !== null) setAiOnlyUI(ai);
    switchTab('images', { skipLoad: true });
    imagesStale = false;
    loadImages();
}

// ---------------------------------------------------------------------------
// 事件绑定
// ---------------------------------------------------------------------------
function bindEventListeners() {
    // 登录
    loginForm?.addEventListener('submit', async (e) => {
        e.preventDefault();
        const password = $('password').value;
        const submit = loginForm.querySelector('button[type="submit"]');
        setBusy(submit, true);
        try {
            const response = await fetch(`${API_BASE}/api/auth/login`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ password })
            });
            const data = await response.json();
            if (data.success) {
                $('password').value = '';
                await enterMainView();
            } else {
                loginError.textContent = data.error || '登录失败';
                loginError.classList.remove('hidden');
            }
        } catch (err) {
            console.error('Login error:', err);
            loginError.textContent = '网络错误，请检查 WebUI 服务是否可访问';
            loginError.classList.remove('hidden');
        } finally {
            setBusy(submit, false);
        }
    });

    $('logout-btn')?.addEventListener('click', async () => {
        if ((detailDirty || configDirtyCount > 0) && !await showConfirm('退出登录', '有尚未保存的修改，确定要退出吗？', { okText: '退出', danger: true })) return;
        await fetch(`${API_BASE}/api/auth/logout`, { method: 'POST' }).catch(() => {});
        detailDirty = false;
        showLoginPage();
    });

    // 顶层导航
    document.querySelectorAll('.nav-tab').forEach(btn => {
        btn.addEventListener('click', () => switchTab(btn.dataset.tab));
    });

    // 顶栏指标 / KPI 跳转
    document.querySelectorAll('[data-jump-filter]').forEach(btn => {
        btn.addEventListener('click', () => jumpToFilter(btn.dataset.jumpFilter, { ai: false }));
    });
    document.querySelectorAll('[data-jump-ai]').forEach(btn => {
        btn.addEventListener('click', () => jumpToFilter('all', { ai: true }));
    });

    // AnimeTrace 胶囊
    $('at-pill')?.addEventListener('click', () => {
        switchTab('stats');
        setTimeout(() => $('at-panel')?.scrollIntoView({ behavior: 'smooth', block: 'start' }), 60);
    });
    $('at-pill-reset')?.addEventListener('click', () => resetAnimeTraceCooldown(false));
    $('at-reset-cooldown-btn')?.addEventListener('click', () => resetAnimeTraceCooldown(false));
    $('at-reset-counters-btn')?.addEventListener('click', () => resetAnimeTraceCooldown(true));
    $('at-refresh-btn')?.addEventListener('click', async (e) => {
        setBusy(e.currentTarget, true);
        const btn = e.currentTarget;
        await refreshAnimeTraceStats({ announce: true });
        setBusy(btn, false);
    });
    $('at-goto-unrecognized-btn')?.addEventListener('click', () => jumpToFilter('unrecognized', { ai: false }));

    // 快捷键帮助
    ['shortcuts-btn', 'inspector-kbd-btn'].forEach(id => $(id)?.addEventListener('click', () => openModal('shortcuts-modal')));

    // 搜索
    const keywordInput = $('search-keyword');
    $('search-btn')?.addEventListener('click', submitSearch);
    keywordInput?.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') { e.preventDefault(); submitSearch(); }
    });
    keywordInput?.addEventListener('input', updateSearchClear);
    $('search-clear-btn')?.addEventListener('click', () => {
        if (keywordInput) keywordInput.value = '';
        updateSearchClear();
        if (isSearchMode) {
            isSearchMode = false;
            currentSearchKeyword = '';
            loadImages();
        }
        keywordInput?.focus();
    });

    // 状态筛选 / AI 芯片 / 排序
    document.querySelectorAll('.filter-seg .seg-btn').forEach(btn => {
        btn.addEventListener('click', () => {
            if (btn.dataset.filter === currentFilter) return;
            setFilterUI(btn.dataset.filter);
            loadImages();
        });
    });
    $('ai-filter-chip')?.addEventListener('click', () => {
        setAiOnlyUI(!aiOnly);
        loadImages();
    });
    $('sort-select')?.addEventListener('change', (e) => {
        currentSort = e.target.value || 'default';
        loadImages();
    });

    bindBatchControls();
    bindInspectorControls();

    // 统计页
    $('stats-days')?.addEventListener('change', () => loadStats());
    $('stats-refresh-btn')?.addEventListener('click', async (e) => {
        const btn = e.currentTarget;
        setBusy(btn, true);
        await Promise.all([loadStats(), refreshMonitorFacts()]);
        setBusy(btn, false);
    });
    $('dedup-scan-btn')?.addEventListener('click', runDedupPreview);
    document.querySelectorAll('#cleanup-type-seg .seg-btn').forEach(btn => {
        btn.addEventListener('click', () => {
            document.querySelectorAll('#cleanup-type-seg .seg-btn').forEach(b => {
                const on = b === btn;
                b.classList.toggle('active', on);
                b.setAttribute('aria-checked', on ? 'true' : 'false');
            });
        });
    });
    $('cleanup-btn')?.addEventListener('click', runCleanup);

    bindAliasControls();
    bindConfigControls();
    bindLogControls();
    bindImportControls();
}

// ---------------------------------------------------------------------------
// 搜索 / 筛选 状态
// ---------------------------------------------------------------------------
function updateSearchClear() {
    const input = $('search-keyword');
    $('search-clear-btn')?.classList.toggle('hidden', !(input && input.value));
}

function submitSearch() {
    const keyword = $('search-keyword')?.value?.trim() || '';
    if (keyword) {
        searchImagesWithAlias(keyword);
    } else {
        isSearchMode = false;
        currentSearchKeyword = '';
        loadImages();
    }
}

function setFilterUI(filter) {
    currentFilter = ['all', 'unconfirmed', 'confirmed', 'unrecognized'].includes(filter) ? filter : 'all';
    document.querySelectorAll('.filter-seg .seg-btn').forEach(b => b.classList.toggle('active', b.dataset.filter === currentFilter));
}

function setAiOnlyUI(on) {
    aiOnly = Boolean(on);
    $('ai-filter-chip')?.setAttribute('aria-pressed', aiOnly ? 'true' : 'false');
}

function buildListQuery() {
    const q = {};
    if (currentFilter === 'confirmed') q.confirmed = '1';
    else if (currentFilter === 'unconfirmed') q.confirmed = '0';
    else if (currentFilter === 'unrecognized') q.unrecognized = '1';
    if (aiOnly) q.ai_detect = 'true';
    if (currentSort && currentSort !== 'default') q.sort = currentSort;
    if (isSearchMode && currentSearchKeyword) q.keyword = currentSearchKeyword;
    return q;
}

function listEndpoint() {
    return isSearchMode && currentSearchKeyword ? '/api/images/search' : '/api/images';
}

// 搜索图片（支持 Bangumi 别名匹配）
async function searchImagesWithAlias(keyword) {
    currentSearchKeyword = keyword;
    isSearchMode = true;
    currentPage = 0;
    const loaded = await loadImages();
    if (loaded === false) return;
    if (totalImages > 0) showToast(`找到 ${totalImages} 张相关图片`, 'info', { duration: 1800 });
    else showToast('未找到相关图片', 'warning');
}

function updateResultSummary() {
    const parts = [`共 ${totalImages.toLocaleString()} 张`];
    if (isSearchMode && currentSearchKeyword) parts.push(`搜索“${currentSearchKeyword}”`);
    const filterName = { unconfirmed: '待校对', confirmed: '已确认', unrecognized: '待识别角色' }[currentFilter];
    if (filterName) parts.push(filterName);
    if (aiOnly) parts.push('疑似 AI');
    if (currentSort === 'random') parts.push('随机抽样');
    else if (currentSort === 'oldest') parts.push('最早收录优先');
    setText('result-summary', parts.join(' · '));
}

function renderMatchBanner(entities) {
    const banner = $('alias-match-banner');
    if (!banner) return;
    banner.replaceChildren();
    const list = Array.isArray(entities) ? entities.filter(x => x && x.original_name) : [];
    if (!isSearchMode || !list.length) { banner.classList.add('hidden'); return; }
    banner.append(el('span', { class: 'match-banner-icon', 'aria-hidden': 'true', text: '⇄' }),
        el('span', { text: '已通过 Bangumi 别名关联：' }));
    list.slice(0, 6).forEach((ent, i) => {
        const aliases = (Array.isArray(ent.matched_aliases) ? ent.matched_aliases : [])
            .map(a => (typeof a === 'string' ? a : (a?.alias || a?.name || ''))).filter(Boolean);
        const node = el('span', { class: 'match-banner-entity' },
            el('span', { class: `chip ${ent.type === 'work' ? 'chip-violet' : 'chip-accent'}`, text: ent.type === 'work' ? '作品' : '角色' }),
            el('strong', { text: ent.original_name }),
            aliases.length ? el('span', { class: 'match-banner-aliases', text: `（${aliases.slice(0, 5).join(' / ')}${aliases.length > 5 ? ' …' : ''}）` }) : null,
            i < Math.min(list.length, 6) - 1 ? el('span', { class: 'muted', text: '；' }) : null);
        banner.appendChild(node);
    });
    if (list.length > 6) banner.appendChild(el('span', { class: 'muted', text: `等 ${list.length} 个条目` }));
    banner.classList.remove('hidden');
}

// ---------------------------------------------------------------------------
// 无限滚动
// ---------------------------------------------------------------------------
function setupInfiniteScroll() {
    const sentinel = $('scroll-load-sentinel');
    $('load-more-btn')?.addEventListener('click', () => {
        if (!isLoadingMore && hasMoreImages) loadImages(true);
    });
    if (!sentinel || typeof IntersectionObserver === 'undefined') return;
    infiniteObserver?.disconnect();
    infiniteObserver = new IntersectionObserver((entries) => {
        const entry = entries[0];
        if (!entry || !entry.isIntersecting || activeTab !== 'images') return;
        if (!isLoadingMore && hasMoreImages && currentLoadedImages.length > 0 && currentLoadedImages.length < totalImages) {
            loadImages(true);
        }
    }, { root: null, rootMargin: '320px 0px', threshold: 0.01 });
    infiniteObserver.observe(sentinel);
}

function updateScrollSentinelUI() {
    const statusEl = $('scroll-load-status');
    const btnEl = $('load-more-btn');
    const sentinel = $('scroll-load-sentinel');
    if (!sentinel || !statusEl || !btnEl) return;
    const loaded = currentLoadedImages.length;
    hasMoreImages = !listExhausted && loaded < totalImages;
    if (totalImages === 0) { sentinel.classList.add('hidden'); return; }
    sentinel.classList.remove('hidden');
    if (isLoadingMore) {
        statusEl.textContent = `正在加载更多图片（${loaded} / ${totalImages}）…`;
        btnEl.disabled = true;
        btnEl.classList.remove('hidden');
    } else if (hasMoreImages) {
        statusEl.textContent = `已加载 ${loaded} / ${totalImages} 张 · 向下滚动自动加载更多`;
        btnEl.disabled = false;
        btnEl.classList.remove('hidden');
    } else {
        statusEl.textContent = listExhausted && loaded < totalImages
            ? `已加载 ${loaded} 张（${currentSort === 'random' ? '随机抽样已无更多不重复结果' : '服务器已无更多结果'}）`
            : `已全部加载完毕（共 ${totalImages} 张）`;
        btnEl.classList.add('hidden');
    }
}

function setupStickyToolbar() {
    const bar = document.querySelector('.image-toolbar-sticky');
    if (!bar || typeof IntersectionObserver === 'undefined') return;
    const sentinel = document.createElement('div');
    sentinel.setAttribute('aria-hidden', 'true');
    sentinel.style.cssText = 'height:1px;margin-bottom:-1px;';
    bar.before(sentinel);
    new IntersectionObserver(([entry]) => {
        bar.classList.toggle('is-stuck', !entry.isIntersecting && entry.boundingClientRect.top < 80);
    }, { rootMargin: '-60px 0px 0px 0px' }).observe(sentinel);
}

function getGridCols() {
    return imageGrid ? getComputedStyle(imageGrid).gridTemplateColumns.split(' ').length : 2;
}

function calculatePageSize() {
    return Math.max(8, getGridCols() * 4);
}

// ---------------------------------------------------------------------------
// 图片列表加载
// ---------------------------------------------------------------------------
async function loadImages(append = false) {
    if (!append) {
        if (!await allowDiscard()) return false;
        detailDirty = false;
        currentPage = 0;
    } else if (isLoadingMore || !hasMoreImages) {
        return false;
    }

    const requestRevision = append ? listRevision : ++listRevision;
    if (!append) {
        detailRevision++;
        setInspectorEnabled(false);
        if (!currentLoadedImages.length) renderGridSkeleton();
    }

    isLoadingMore = true;
    updateScrollSentinelUI();
    pageSize = calculatePageSize();
    const query = { ...buildListQuery(), limit: pageSize, offset: append ? currentLoadedImages.length : 0 };

    try {
        const { ok, data } = await api(listEndpoint(), { query });
        if (requestRevision !== listRevision) return false;
        if (!ok) throw new Error(data.error || '加载失败');
        totalImages = toNum(data.total);
        const fetched = Array.isArray(data.images) ? data.images : [];
        if (append) {
            const existingIds = new Set(currentLoadedImages.map(x => x.id));
            const uniqueNew = fetched.filter(x => !existingIds.has(x.id));
            currentLoadedImages = currentLoadedImages.concat(uniqueNew);
            renderImages(uniqueNew, true);
            currentPage = Math.floor(currentLoadedImages.length / pageSize);
            if (!fetched.length || !uniqueNew.length) listExhausted = true;
        } else {
            listExhausted = false;
            currentMatchedEntities = Array.isArray(data.matched_entities) ? data.matched_entities : [];
            renderMatchBanner(currentMatchedEntities);
            currentLoadedImages = fetched;
            renderImages(currentLoadedImages, false);
            if (!currentLoadedImages.length) {
                clearInspector();
            } else {
                const stillExists = currentLoadedImages.some(x => x.id === currentImageId);
                await openDetail(stillExists ? currentImageId : currentLoadedImages[0].id, { skipDiscard: true });
            }
        }
        updateResultSummary();
        return true;
    } catch (e) {
        if (!append && requestRevision === listRevision) renderImages([], false, { error: e.message });
        showToast(`加载图片失败，请重试：${e.message}`, 'error');
        return false;
    } finally {
        if (requestRevision === listRevision) isLoadingMore = false;
        updateScrollSentinelUI();
    }
}

// 命令操作后原地刷新：保留已加载数量、滚动位置与当前选中图片
async function refreshImagesInPlace({ preferIndex = -1 } = {}) {
    const scrollY = window.scrollY;
    const want = Math.max(currentLoadedImages.length, calculatePageSize());
    const requestRevision = ++listRevision;
    detailRevision++;
    isLoadingMore = true;
    const baseQuery = buildListQuery();

    try {
        let all = [];
        let total = 0;
        // 服务端单次返回有上限（max_api_images），按块拉取直到恢复原有数量
        for (let guard = 0; all.length < want && guard < 50; guard++) {
            const { ok, data } = await api(listEndpoint(), { query: { ...baseQuery, limit: want - all.length, offset: all.length } });
            if (requestRevision !== listRevision) return;
            if (!ok) throw new Error(data.error || '加载失败');
            total = toNum(data.total);
            const fetched = Array.isArray(data.images) ? data.images : [];
            const seen = new Set(all.map(x => x.id));
            const fresh = fetched.filter(x => !seen.has(x.id));
            all = all.concat(fresh);
            if (!fetched.length || !fresh.length || all.length >= total) break;
        }
        totalImages = total;
        currentLoadedImages = all;
        listExhausted = false;
        renderImages(all, false);
        window.scrollTo({ top: scrollY, behavior: 'instant' });

        if (!all.length) {
            clearInspector();
        } else {
            let target = all.some(x => x.id === currentImageId) ? currentImageId : null;
            if (target !== null && detailDirty) {
                imageGrid.querySelector(`.image-card[data-id="${target}"]`)?.classList.add('active-cel');
                setInspectorEnabled(true);
            } else {
                if (target === null) target = all[Math.min(Math.max(preferIndex, 0), all.length - 1)].id;
                detailDirty = false;
                await openDetail(target, { skipDiscard: true });
            }
        }
        currentPage = Math.floor(all.length / Math.max(1, pageSize));
        updateResultSummary();
    } catch (e) {
        showToast(`刷新图片列表失败：${e.message}`, 'error');
    } finally {
        if (requestRevision === listRevision) isLoadingMore = false;
        updateScrollSentinelUI();
    }
}

// ---------------------------------------------------------------------------
// 卡片渲染
// ---------------------------------------------------------------------------
function renderGridSkeleton() {
    imageGrid.replaceChildren();
    const n = Math.max(4, getGridCols() * 2);
    for (let i = 0; i < n; i++) {
        imageGrid.appendChild(el('div', { class: 'image-card', 'aria-hidden': 'true' },
            el('div', { class: 'card-media is-loading' }),
            el('div', { class: 'card-body' }, el('div', { class: 'card-char card-char-unknown', text: '加载中…' }))));
    }
}

function renderImages(images, append = false, { error = '' } = {}) {
    if (!append) {
        imageGrid.replaceChildren();
        const loadedIds = new Set(images.map(x => x.id));
        selectedImages.forEach(id => { if (!loadedIds.has(id)) selectedImages.delete(id); });
        updateBatchOperationsUI();
    }

    if (!append && images.length === 0) {
        const hasFilter = isSearchMode || currentFilter !== 'all' || aiOnly;
        imageGrid.appendChild(el('div', { class: 'grid-empty' },
            el('strong', { text: error ? '图片加载失败' : (hasFilter ? '当前筛选条件下暂无图片' : '图库暂无图片') }),
            el('span', { text: error ? error : (hasFilter ? '尝试清空搜索或切换筛选条件' : '可点击右上角“导入图片”上传，或等待群聊自动收集') }),
            hasFilter && !error ? el('div', { style: 'margin-top:12px' },
                el('button', { type: 'button', class: 'btn btn-sm', text: '清空筛选与搜索', onclick: () => {
                    setAiOnlyUI(false);
                    jumpToFilter('all');
                } })) : null));
        return;
    }

    const frag = document.createDocumentFragment();
    images.forEach(img => frag.appendChild(buildImageCard(img)));
    imageGrid.appendChild(frag);
    if (batchMode && append) updateBatchOperationsUI();
}

function buildImageCard(img) {
    const thumbUrl = imageUrl(img.file_name, true);
    const charLabel = formatCharacterText(img.character);
    const card = el('div', {
        class: `image-card${img.id === currentImageId ? ' active-cel' : ''}${selectedImages.has(img.id) ? ' batch-selected' : ''}`,
        tabIndex: 0,
        'aria-label': `图片 #${img.id}：${charLabel}`,
        dataset: { id: String(img.id), filename: String(img.file_name || '') },
    });

    const media = el('div', { class: 'card-media is-loading' });
    const ambient = el('img', { class: 'card-ambient', alt: '', 'aria-hidden': 'true', loading: 'lazy' });
    const main = el('img', { class: 'card-img', alt: charLabel, loading: 'lazy' });
    const done = () => media.classList.remove('is-loading');
    main.addEventListener('load', done, { once: true });
    main.addEventListener('error', () => { done(); media.classList.add('is-error'); main.classList.add('hidden'); }, { once: true });
    ambient.src = thumbUrl;
    main.src = thumbUrl;
    media.append(ambient, main,
        el('span', { class: 'card-id', text: `#${img.id}` }),
        isAiDetected(img.ai_detect) ? el('span', { class: 'card-ai', title: '疑似 AI 生成', text: 'AI 疑似' }) : null,
        el('span', { class: 'batch-select-mark', 'aria-hidden': 'true', text: '✓' }));

    card.append(media, buildCardBody(img));

    card.addEventListener('keydown', e => {
        if (e.target !== card || e.key !== 'Enter') return;
        e.preventDefault();
        batchMode ? toggleBatchSelection(img.id) : selectImage(img.id);
    });
    card.addEventListener('dblclick', (e) => {
        if (batchMode || e.target.closest('button')) return;
        openLightbox(img.id);
    });
    card.addEventListener('click', (e) => {
        if (batchMode) { e.preventDefault(); toggleBatchSelection(img.id); return; }
        if (e.target.closest('button,input')) return;
        selectImage(img.id).then(() => {
            if (window.innerWidth <= 820 && currentImageId === img.id) document.querySelector('.inspector')?.scrollIntoView({ block: 'start', behavior: 'smooth' });
        });
    });
    return card;
}

function buildCardBody(img) {
    const chars = parseCharacters(img.character);
    const body = el('div', { class: 'card-body' });

    const charLine = el('div', { class: 'card-char' });
    const named = chars.filter(c => c.name);
    if (!named.length) {
        charLine.classList.add('card-char-unknown');
        charLine.textContent = '未识别角色';
    } else {
        named.forEach((c, i) => {
            if (i > 0) charLine.appendChild(el('span', { class: 'char-sep', text: '、' }));
            charLine.appendChild(el('button', { type: 'button', class: 'char-link', title: `检索角色：${c.name}`, text: c.name,
                onclick: (e) => { if (batchMode) return; e.stopPropagation(); jumpToSearch(c.name); } }));
        });
    }
    body.appendChild(charLine);

    const works = [...new Set(chars.map(c => c.work).filter(Boolean))];
    if (works.length) {
        body.appendChild(el('div', { class: 'card-works' }, works.slice(0, 3).map(w =>
            el('button', { type: 'button', class: 'work-pill', title: `检索作品：${w}`, text: w,
                onclick: (e) => { if (batchMode) return; e.stopPropagation(); jumpToSearch(w); } }))));
    }

    let tagsLine = '';
    if (img.tags && typeof img.tags === 'object') {
        tagsLine = Object.values(img.tags).flat().filter(Boolean).slice(0, 4).join(' · ');
    }
    const badge = el('button', {
        type: 'button',
        class: `confirm-badge ${img.confirmed ? 'confirmed' : 'unconfirmed'}`,
        title: img.confirmed ? '点击切换为待校对' : '点击一键确认归档',
        text: img.confirmed ? '✓ 已确认' : '待校对',
    });
    badge.addEventListener('click', (e) => {
        if (batchMode) return;
        e.stopPropagation();
        const item = currentLoadedImages.find(x => x.id === img.id) || img;
        setConfirmStatus(img.id, !item.confirmed, false);
    });
    body.appendChild(el('div', { class: 'card-foot' },
        el('span', { class: 'card-tags', title: tagsLine, text: tagsLine || '无标签' }), badge));
    return body;
}

function findCard(id) {
    return imageGrid?.querySelector(`.image-card[data-id="${Number(id)}"]`) || null;
}

function updateCardCharacter(id, character, aiDetect) {
    const item = currentLoadedImages.find(x => x.id === id);
    if (!item) return;
    item.character = character;
    if (aiDetect !== undefined) item.ai_detect = aiDetect;
    const card = findCard(id);
    if (!card) return;
    card.querySelector('.card-body')?.replaceWith(buildCardBody(item));
    card.setAttribute('aria-label', `图片 #${id}：${formatCharacterText(character)}`);
    const media = card.querySelector('.card-media');
    const aiChip = media?.querySelector('.card-ai');
    if (isAiDetected(item.ai_detect) && !aiChip) media?.insertBefore(el('span', { class: 'card-ai', title: '疑似 AI 生成', text: 'AI 疑似' }), media.querySelector('.batch-select-mark'));
    else if (!isAiDetected(item.ai_detect) && aiChip) aiChip.remove();
}

function updateCardConfirm(id, confirmed) {
    const item = currentLoadedImages.find(x => x.id === id);
    if (item) item.confirmed = confirmed ? 1 : 0;
    const badge = findCard(id)?.querySelector('.confirm-badge');
    if (badge) {
        badge.className = `confirm-badge ${confirmed ? 'confirmed' : 'unconfirmed'}`;
        badge.textContent = confirmed ? '✓ 已确认' : '待校对';
        badge.title = confirmed ? '点击切换为待校对' : '点击一键确认归档';
    }
}

function removeCardLocally(id) {
    currentLoadedImages = currentLoadedImages.filter(x => x.id !== id);
    findCard(id)?.remove();
    totalImages = Math.max(0, totalImages - 1);
}

function scrollCardIntoView(id) {
    const card = findCard(id);
    if (!card) return;
    const rect = card.getBoundingClientRect();
    const toolbar = document.querySelector('.image-toolbar-sticky');
    const navH = document.querySelector('.main-nav')?.offsetHeight || 0;
    const sticky = toolbar && getComputedStyle(toolbar).position === 'sticky';
    const topLimit = navH + (sticky ? toolbar.offsetHeight : 0) + 8;
    if (rect.top < topLimit) window.scrollBy({ top: rect.top - topLimit, behavior: 'smooth' });
    else if (rect.bottom > window.innerHeight - 12) window.scrollBy({ top: rect.bottom - window.innerHeight + 16, behavior: 'smooth' });
}

async function selectImage(id) {
    document.querySelectorAll('.image-card').forEach(c => c.classList.toggle('active-cel', Number(c.dataset.id) === id));
    await openDetail(id);
}

async function navigateImage(delta) {
    if (!currentLoadedImages.length) return;
    const idx = currentLoadedImages.findIndex(x => x.id === currentImageId);
    let next = idx < 0 ? 0 : idx + delta;
    if (next >= currentLoadedImages.length && hasMoreImages && !isLoadingMore) {
        await loadImages(true);
    }
    if (next >= currentLoadedImages.length) { showToast('已经是最后一张图片', 'info', { duration: 1400 }); return; }
    if (next < 0) { showToast('已经是第一张图片', 'info', { duration: 1400 }); return; }
    const id = currentLoadedImages[next].id;
    await openDetail(id);
    if (currentImageId === id) scrollCardIntoView(id);
}

// ---------------------------------------------------------------------------
// 右侧检片槽
// ---------------------------------------------------------------------------
function clearInspector() {
    currentImageId = null;
    currentDetail = null;
    detailRevision++;
    detailDirty = false;
    document.querySelector('.character-list')?.replaceChildren();
    $('detail-quick-links')?.replaceChildren();
    $('detail-description').value = '';
    $('detail-tags').replaceChildren();
    $('detail-image').removeAttribute('src');
    ['dock-frame-id', 'detail-filename', 'detail-group', 'detail-sender', 'detail-time', 'detail-size', 'detail-ai'].forEach(id => setText(id, '—'));
    const status = $('dock-confirm-status');
    if (status) { status.textContent = '未选择'; status.className = 'status-tag'; }
    setInspectorEnabled(false);
    $('inspector-empty')?.classList.remove('hidden');
}

function setInspectorEnabled(enabled) {
    document.querySelectorAll('#inspector-single button,#inspector-single input,#inspector-single textarea').forEach(node => { node.disabled = !enabled; });
}

async function allowDiscard() {
    return !detailDirty || await showConfirm('尚未保存', '当前角色或描述尚未保存。放弃修改并继续？', { okText: '放弃修改', danger: true });
}

async function openDetail(imageId, { skipDiscard = false } = {}) {
    if (!skipDiscard && imageId !== currentImageId && !await allowDiscard()) return;
    const revision = ++detailRevision;
    setInspectorEnabled(false);

    const { ok, data } = await api(`/api/images/${imageId}`);
    if (revision !== detailRevision) return;
    if (!ok || !data.image) {
        showToast(`加载详情失败：${data.error || '请重新选择图片'}`, 'error');
        return;
    }
    const img = data.image;
    currentImageId = imageId;
    currentDetail = img;
    detailDirty = false;
    setInspectorEnabled(true);
    $('inspector-empty')?.classList.add('hidden');
    document.querySelectorAll('.image-card').forEach(card => card.classList.toggle('active-cel', Number(card.dataset.id) === imageId));

    // 列表缓存同步（详情为最新数据）
    const cached = currentLoadedImages.find(x => x.id === imageId);
    if (cached) {
        if (cached.confirmed !== img.confirmed) updateCardConfirm(imageId, img.confirmed);
        if (cached.character !== img.character) updateCardCharacter(imageId, img.character, img.ai_detect);
    }

    const detailImg = $('detail-image');
    setText('detail-size', '读取中…');
    detailImg.onload = () => { if (currentImageId === imageId) setText('detail-size', `${detailImg.naturalWidth} × ${detailImg.naturalHeight}`); };
    detailImg.onerror = () => { if (currentImageId === imageId) setText('detail-size', '原图缺失'); };
    detailImg.src = imageUrl(img.file_name);

    setText('dock-frame-id', `#${img.id}`);
    setText('detail-filename', img.file_name || '—');
    $('detail-filename').title = String(img.file_name || '');
    setText('detail-group', img.group_id || '—');
    setText('detail-sender', img.sender_id || '—');
    setText('detail-time', img.timestamp ? new Date(img.timestamp * 1000).toLocaleString() : '—');
    $('detail-description').value = img.description || '';

    const aiCell = $('detail-ai');
    aiCell.replaceChildren();
    if (isAiDetected(img.ai_detect)) aiCell.appendChild(el('span', { class: 'chip chip-warn', text: '疑似 AI' }));
    else if (String(img.ai_detect).toLowerCase() === 'false') aiCell.appendChild(el('span', { class: 'chip chip-ok', text: '未检出' }));
    else aiCell.textContent = '—';

    const status = $('dock-confirm-status');
    status.textContent = img.confirmed ? '✓ 已确认' : '待校对';
    status.className = `status-tag ${img.confirmed ? 'is-confirmed' : 'is-pending'}`;
    $('confirm-btn').disabled = Boolean(img.confirmed);
    $('unconfirm-btn').disabled = !img.confirmed;

    renderCharacterEditor(img.character);
    renderQuickLinks(img.character);
    renderDetailTags(img.tags);
    if (lightbox.open) lightboxShowCurrent();
}

function renderQuickLinks(character) {
    const box = $('detail-quick-links');
    if (!box) return;
    box.replaceChildren();
    const chars = parseCharacters(character);
    const seen = new Set();
    chars.forEach(c => {
        if (c.name && !seen.has(`c:${c.name}`)) {
            seen.add(`c:${c.name}`);
            box.appendChild(el('button', { type: 'button', class: 'chip chip-btn chip-accent', title: '检索该角色的全部图片', text: `⌕ ${c.name}`, onclick: () => jumpToSearch(c.name) }));
        }
        if (c.work && !seen.has(`w:${c.work}`)) {
            seen.add(`w:${c.work}`);
            box.appendChild(el('button', { type: 'button', class: 'chip chip-btn chip-violet', title: '检索该作品的全部图片', text: `⌕ ${c.work}`, onclick: () => jumpToSearch(c.work) }));
        }
    });
}

function renderDetailTags(tags) {
    const box = $('detail-tags');
    box.replaceChildren();
    let count = 0;
    if (tags && typeof tags === 'object') {
        Object.entries(tags).forEach(([category, list]) => {
            (Array.isArray(list) ? list : []).forEach(tag => {
                if (!tag) return;
                count++;
                box.appendChild(el('button', { type: 'button', class: 'tag-chip', title: `检索标签：${tag}`, onclick: () => jumpToSearch(String(tag)) },
                    el('span', { class: 'tag-chip-cat', text: String(category).slice(0, 6) }), String(tag)));
            });
        });
    }
    if (!count) box.appendChild(el('span', { class: 'muted', text: '暂无标签，可使用“VLM 重分析”生成' }));
}

function renderCharacterEditor(characterJson) {
    const container = document.querySelector('.character-list');
    if (!container) return;
    container.replaceChildren();
    let chars = parseCharacters(characterJson);
    if (!chars.length) chars = [{ name: '', work: '' }];
    chars.forEach(c => addCharacterRow(c.name, c.work));
}

function addCharacterRow(name = '', work = '') {
    const container = document.querySelector('.character-list');
    if (!container) return null;
    const nameInput = el('input', { type: 'text', class: 'input char-name', placeholder: '角色名（如：辻倉朱比華）', 'aria-label': '角色名' });
    const workInput = el('input', { type: 'text', class: 'input work-input', placeholder: '作品名（如：anemoi）', 'aria-label': '作品名' });
    nameInput.value = String(name || '');
    workInput.value = String(work || '');
    const row = el('div', { class: 'char-edit-row' }, nameInput, workInput,
        el('button', { type: 'button', class: 'char-remove', 'aria-label': '移除角色行', title: '移除', text: '✕', onclick: () => { row.remove(); markDetailDirty(); } }));
    container.appendChild(row);
    return row;
}

function getCharacterJson() {
    const characters = [];
    document.querySelectorAll('.character-list .char-edit-row').forEach(row => {
        const name = row.querySelector('.char-name')?.value?.trim() || '';
        const work = row.querySelector('.work-input')?.value?.trim() || '';
        if (name) characters.push({ name, work });
    });
    return JSON.stringify(characters);
}

function markDetailDirty() {
    detailDirty = true;
    $('save-detail-btn')?.classList.add('btn-primary');
}

function bindInspectorControls() {
    $('character-editor')?.addEventListener('input', markDetailDirty);
    $('detail-description')?.addEventListener('input', markDetailDirty);
    $('add-character-btn')?.addEventListener('click', () => {
        const row = addCharacterRow('', '');
        markDetailDirty();
        row?.querySelector('.char-name')?.focus();
    });
    $('detail-thumb-btn')?.addEventListener('click', () => { if (currentImageId) openLightbox(currentImageId); });
    $('save-detail-btn')?.addEventListener('click', saveDetail);
    $('confirm-btn')?.addEventListener('click', () => currentImageId && setConfirmStatus(currentImageId, true, true));
    $('unconfirm-btn')?.addEventListener('click', () => currentImageId && setConfirmStatus(currentImageId, false, false));
    $('reanalyze-btn')?.addEventListener('click', reanalyzeCurrent);
    $('recognize-btn')?.addEventListener('click', recognizeCurrent);
    $('delete-btn')?.addEventListener('click', deleteCurrent);
}

async function saveDetail() {
    if (!currentImageId) return;
    const id = currentImageId;
    const btn = $('save-detail-btn');
    const character = getCharacterJson();
    const description = $('detail-description')?.value || '';
    setBusy(btn, true);
    const { ok, data } = await api(`/api/images/${id}`, { method: 'PUT', body: { character, description } });
    setBusy(btn, false);
    if (ok) {
        detailDirty = false;
        btn.classList.remove('btn-primary');
        showToast('角色与描述已保存', 'success');
        updateCardCharacter(id, character);
        renderQuickLinks(character);
        refreshMonitorFacts();
    } else {
        showToast(`保存失败：${data.error || '未知错误'}`, 'error');
    }
}

async function setConfirmStatus(imageId, confirmed, advanceNext = false) {
    if (confirmBusy || !imageId) return;
    if (detailDirty && imageId === currentImageId) { showToast('请先保存角色与描述（Ctrl+S），再确认图片', 'warning'); return; }
    confirmBusy = true;
    try {
        const { ok, data } = await api(`/api/images/${imageId}/confirm`, { method: 'PUT', body: { confirmed } });
        if (!ok) { showToast(`操作失败：${data.error || '未知错误'}`, 'error'); return; }
        showToast(confirmed ? `✓ 已确认归档 #${imageId}` : `已标记为待校对 #${imageId}`, confirmed ? 'success' : 'warning', { duration: 1600 });

        const oldIndex = currentLoadedImages.findIndex(x => x.id === imageId);
        const leavesFilter = (currentFilter === 'confirmed' && !confirmed) || (currentFilter === 'unconfirmed' && confirmed);
        if (leavesFilter) removeCardLocally(imageId);
        else updateCardConfirm(imageId, confirmed);

        if (advanceNext && imageId === currentImageId) {
            const after = currentLoadedImages.slice(Math.max(0, leavesFilter ? oldIndex : oldIndex + 1));
            const nextPending = after.find(x => !x.confirmed && x.id !== imageId) || currentLoadedImages.find(x => !x.confirmed && x.id !== imageId);
            if (nextPending) currentImageId = nextPending.id;
            else if (leavesFilter && currentLoadedImages.length) currentImageId = currentLoadedImages[Math.min(oldIndex, currentLoadedImages.length - 1)].id;
        } else if (leavesFilter && imageId === currentImageId && currentLoadedImages.length) {
            currentImageId = currentLoadedImages[Math.min(oldIndex, currentLoadedImages.length - 1)].id;
        }

        if (currentLoadedImages.length === 0) {
            await loadImages(false);
        } else if (currentImageId && currentLoadedImages.some(x => x.id === currentImageId)) {
            await openDetail(currentImageId, { skipDiscard: true });
            scrollCardIntoView(currentImageId);
        }
        updateResultSummary();
        updateScrollSentinelUI();
        refreshMonitorFacts();
    } finally {
        confirmBusy = false;
    }
}

async function reanalyzeCurrent() {
    if (!currentImageId) return;
    if (!await allowDiscard()) return;
    if (!await showConfirm('VLM 重分析', '使用视觉大模型重新生成 7 维标签与画面描述（不会覆盖角色信息）。继续？', { okText: '开始分析' })) return;
    const id = currentImageId;
    const btn = $('reanalyze-btn');
    setBusy(btn, true);
    const { ok, data } = await api(`/api/images/${id}/reanalyze`, { method: 'POST' });
    setBusy(btn, false);
    if (ok) {
        showToast('VLM 重分析完成：标签与描述已更新', 'success');
        detailDirty = false;
        await refreshImagesInPlace();
    } else {
        showToast(`重新分析失败：${data.error || '未知错误'}`, 'error');
    }
}

// 处理识别角色接口返回；返回 'ok' | 'none' | 'limited' | 'cooldown'
function handleRecognizeResult(data, id, { quiet = false } = {}) {
    const src = String(data.source || '');
    const remaining = toNum(data.cooldown_remaining_s);
    if (src === 'cooldown' || src === 'rate_limited' || data.rate_limited) {
        if (!quiet) {
            const msg = src === 'cooldown'
                ? `AnimeTrace 熔断冷却中，请在 ${remaining}s 后重试`
                : `AnimeTrace 触发限流（429），已自动退避重试仍未成功${remaining ? `，冷却剩余 ${remaining}s` : ''}`;
            showToast(data.message ? `${msg}（${data.message}）` : msg, 'warning', { duration: 6000 });
        }
        refreshAnimeTraceStats();
        return src === 'cooldown' ? 'cooldown' : 'limited';
    }
    if (src === 'none' || (!src && !parseCharacters(data.character).length)) {
        if (!quiet) showToast(data.message || 'AnimeTrace 未识别到角色，已保留原有数据', 'warning');
        return 'none';
    }
    if (data.character !== undefined) updateCardCharacter(id, data.character, data.ai_detect);
    if (data.confirmed !== undefined) updateCardConfirm(id, toNum(data.confirmed));
    if (!quiet) showToast(`角色识别完成（AnimeTrace）：${formatCharacterText(data.character)}`, 'success');
    return 'ok';
}

async function recognizeCurrent() {
    if (!currentImageId) return;
    if (!await allowDiscard()) return;
    if (atStatusNow() === 'cooldown') {
        const rem = atCooldownRemaining();
        if (!await showConfirm('AnimeTrace 冷却中', `AnimeTrace 当前处于限流熔断冷却（剩余 ${rem}s），请求将被直接跳过。\n可先在“数据统计与限流”中解除冷却。仍要继续吗？`, { okText: '仍然尝试' })) return;
    } else if (!await showConfirm('识别角色', '使用 AnimeTrace API 识别角色与作品（支持 429 自动退避重试），结果将更新当前角色。继续？', { okText: '开始识别' })) {
        return;
    }
    const id = currentImageId;
    const btn = $('recognize-btn');
    setBusy(btn, true);
    const { ok, data } = await api(`/api/images/${id}/recognize_character`, { method: 'POST' });
    setBusy(btn, false);
    if (!ok) {
        showToast(`角色识别失败：${data.error || '未知错误'}`, 'error');
    } else {
        const result = handleRecognizeResult(data, id);
        if (result === 'ok' && currentImageId === id) await openDetail(id, { skipDiscard: true });
        refreshMonitorFacts();
    }
    refreshAnimeTraceSoon();
}

async function deleteCurrent() {
    if (!currentImageId) return;
    if (!await showConfirm('删除图片', `确定要删除图片 #${currentImageId} 吗？此操作不可恢复！`, { okText: '删除', danger: true })) return;
    const id = currentImageId;
    const { ok, data } = await api(`/api/images/${id}`, { method: 'DELETE' });
    if (ok) {
        showToast('删除成功', 'success');
        closeLightbox();
        const deletedIndex = currentLoadedImages.findIndex(x => x.id === id);
        detailDirty = false;
        currentImageId = null;
        await refreshImagesInPlace({ preferIndex: deletedIndex });
        refreshMonitorFacts();
    } else {
        showToast(`删除失败：${data.error || '未知错误'}`, 'error');
    }
}

// ---------------------------------------------------------------------------
// 批量模式
// ---------------------------------------------------------------------------
async function setBatchMode(on) {
    if (on && !await allowDiscard()) return;
    batchMode = on;
    if (on) detailDirty = false;
    selectedImages.clear();
    imageGrid.querySelectorAll('.image-card.batch-selected').forEach(c => c.classList.remove('batch-selected'));
    $('tab-images')?.classList.toggle('batch-mode', on);
    const btn = $('batch-mode-btn');
    if (btn) {
        btn.textContent = on ? '✕ 退出批量' : '☐ 批量选择';
        btn.setAttribute('aria-pressed', String(on));
    }
    updateBatchOperationsUI();
    if (!on && currentImageId) openDetail(currentImageId, { skipDiscard: true });
}

function toggleBatchSelection(id) {
    if (selectedImages.has(id)) selectedImages.delete(id); else selectedImages.add(id);
    findCard(id)?.classList.toggle('batch-selected', selectedImages.has(id));
    updateBatchOperationsUI();
}

function updateBatchOperationsUI() {
    const n = selectedImages.size;
    $('batch-operations')?.classList.toggle('hidden', !batchMode);
    $('batch-panel')?.classList.toggle('hidden', !batchMode);
    $('inspector-single')?.classList.toggle('hidden', batchMode);
    if (!batchMode) return;

    const loadedCount = imageGrid.querySelectorAll('.image-card[data-id]').length;
    setText('selected-count', `已选择 ${n} 张图片`);
    const selectAllBtn = $('select-all-btn');
    if (selectAllBtn) selectAllBtn.textContent = loadedCount > 0 && n >= loadedCount ? '取消全选' : '全选已加载';
    setText('batch-panel-count', n ? `${n} 张` : '未选择');
    $('batch-panel-empty')?.classList.toggle('hidden', n > 0);
    $('batch-panel-body')?.classList.toggle('hidden', n === 0);

    document.querySelectorAll('[data-batch-action]').forEach(b => {
        const label = b.dataset.label || b.textContent;
        b.dataset.label = label;
        b.textContent = n > 1 ? `${label} ×${n}` : label;
        b.disabled = n === 0 || batchBusy;
    });

    const strip = $('batch-thumb-strip');
    if (strip) {
        strip.replaceChildren();
        const ids = Array.from(selectedImages);
        ids.slice(0, 24).forEach(id => {
            const item = currentLoadedImages.find(x => x.id === id);
            if (!item) return;
            strip.appendChild(el('button', { type: 'button', class: 'batch-thumb', title: `#${id} · 点击移出选择`, onclick: () => toggleBatchSelection(id) },
                el('img', { src: imageUrl(item.file_name, true), alt: `#${id}`, loading: 'lazy' })));
        });
        if (ids.length > 24) strip.appendChild(el('span', { class: 'batch-thumb batch-thumb-more', text: `+${ids.length - 24}` }));
    }

    const items = currentLoadedImages.filter(x => selectedImages.has(x.id));
    const conf = items.filter(x => x.confirmed).length;
    const unrec = items.filter(x => !parseCharacters(x.character).some(c => c.name)).length;
    setText('batch-panel-stats', `已确认 ${conf} · 待校对 ${items.length - conf} · 未识别角色 ${unrec}`);
}

async function runBatchPerImage(ids, label, endpoint, { recognize = false } = {}) {
    const progress = showToast(`${label}中 0 / ${ids.length}`, 'info', { persistent: true });
    let ok = 0, fail = 0, none = 0, limited = 0, aborted = 0;
    for (let i = 0; i < ids.length; i++) {
        const id = ids[i];
        const { ok: success, data } = await api(`/api/images/${id}/${endpoint}`, { method: 'POST' });
        if (!success) {
            fail++;
        } else if (recognize) {
            const r = handleRecognizeResult(data, id, { quiet: true });
            if (r === 'ok') ok++;
            else if (r === 'none') none++;
            else {
                limited++;
                if (r === 'cooldown') { aborted = ids.length - i - 1; break; }
            }
        } else {
            ok++;
        }
        progress.update(`${label}中 ${i + 1} / ${ids.length}`);
    }
    progress.close();
    if (recognize) {
        const parts = [`命中 ${ok}`, `未识别 ${none}`];
        if (limited) parts.push(`限流 ${limited}`);
        if (fail) parts.push(`失败 ${fail}`);
        if (aborted) {
            showToast(`AnimeTrace 进入熔断冷却，已暂停批量识别（剩余 ${aborted} 张未处理）。${parts.join('，')}`, 'warning', { duration: 8000 });
        } else {
            showToast(`${label}完成：${parts.join('，')}`, fail || limited ? 'warning' : 'success', { duration: 5000 });
        }
        refreshAnimeTraceStats();
    } else {
        showToast(fail ? `${label}完成：${ok} 成功，${fail} 失败` : `${label}完成：共 ${ok} 张`, fail ? 'warning' : 'success');
    }
}

async function handleBatchAction(action) {
    const ids = Array.from(selectedImages);
    if (!ids.length || batchBusy) return;
    const n = ids.length;
    const confirmText = {
        confirm: ['批量确认', `确定要确认归档选中的 ${n} 张图片吗？`, { okText: '确认归档' }],
        unconfirm: ['取消确认', `确定要将选中的 ${n} 张图片标记为待校对吗？`, {}],
        recognize: ['批量识别角色', `将逐张使用 AnimeTrace API 识别 ${n} 张图片的角色与作品（支持 429 自动退避重试，进入熔断冷却时自动暂停）。可能需要较长时间，继续？`, { okText: '开始识别' }],
        reanalyze: ['批量 VLM 重分析', `将逐张使用视觉大模型重新生成 ${n} 张图片的 7 维标签与画面描述（不会覆盖角色信息），可能需要较长时间。继续？`, { okText: '开始分析' }],
        delete: ['批量删除', `确定要删除选中的 ${n} 张图片吗？此操作不可恢复！`, { okText: '删除', danger: true }],
    }[action];
    if (!confirmText || !await showConfirm(...confirmText)) return;

    batchBusy = true;
    updateBatchOperationsUI();
    try {
        if (action === 'confirm' || action === 'unconfirm') {
            const { ok, data } = await api('/api/images/batch/confirm', { method: 'PUT', body: { image_ids: ids, confirmed: action === 'confirm' } });
            if (!ok) throw new Error(data.error || '操作失败');
            showToast(data.message || '批量操作完成', 'success');
        } else if (action === 'delete') {
            const { ok, data } = await api('/api/images/batch', { method: 'DELETE', body: { image_ids: ids } });
            if (!ok) throw new Error(data.error || '删除失败');
            showToast(data.message || '批量删除完成', 'success');
            if (ids.includes(currentImageId)) currentImageId = null;
        } else if (action === 'recognize') {
            await runBatchPerImage(ids, '识别角色', 'recognize_character', { recognize: true });
        } else if (action === 'reanalyze') {
            await runBatchPerImage(ids, 'VLM 重分析', 'reanalyze');
        }
        const firstIndex = currentLoadedImages.findIndex(x => ids.includes(x.id));
        selectedImages.clear();
        await refreshImagesInPlace({ preferIndex: firstIndex });
        refreshMonitorFacts();
    } catch (e) {
        showToast(`操作失败：${e.message || e}`, 'error');
    } finally {
        batchBusy = false;
        updateBatchOperationsUI();
    }
}

function bindBatchControls() {
    $('batch-mode-btn')?.addEventListener('click', () => setBatchMode(!batchMode));
    $('select-all-btn')?.addEventListener('click', () => {
        const cards = imageGrid.querySelectorAll('.image-card[data-id]');
        const selectAll = selectedImages.size < cards.length;
        cards.forEach(c => {
            const id = Number(c.dataset.id);
            if (selectAll) selectedImages.add(id); else selectedImages.delete(id);
            c.classList.toggle('batch-selected', selectAll);
        });
        updateBatchOperationsUI();
    });
    $('batch-clear-btn')?.addEventListener('click', () => {
        selectedImages.clear();
        imageGrid.querySelectorAll('.image-card.batch-selected').forEach(c => c.classList.remove('batch-selected'));
        updateBatchOperationsUI();
    });
    document.querySelectorAll('[data-batch-action]').forEach(b => {
        b.addEventListener('click', () => handleBatchAction(b.dataset.batchAction));
    });
}

// ---------------------------------------------------------------------------
// 全局键盘审片流
// ---------------------------------------------------------------------------
function isTypingTarget(t) {
    if (!t) return false;
    const tag = t.tagName;
    return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || t.isContentEditable;
}

async function onGlobalKeydown(e) {
    if (!isLoggedInView()) return;
    if (!$('confirm-modal').classList.contains('hidden')) return; // 确认弹窗自行处理按键

    const key = e.key;
    const lower = typeof key === 'string' ? key.toLowerCase() : '';

    // Ctrl / Cmd + S：保存
    if ((e.ctrlKey || e.metaKey) && !e.altKey && lower === 's') {
        if (activeTab === 'images' && !batchMode && currentImageId) {
            e.preventDefault();
            saveDetail();
        } else if (activeTab === 'config' && configSchema) {
            e.preventDefault();
            $('save-config-btn')?.click();
        }
        return;
    }

    if (lightbox.open) { onLightboxKey(e); return; }

    const openModalEl = document.querySelector('.modal:not(.hidden):not(#confirm-modal)');
    if (openModalEl) {
        if (key === 'Escape') { e.preventDefault(); closeModal(openModalEl); }
        return;
    }

    if (e.ctrlKey || e.metaKey || e.altKey) return;
    if (isTypingTarget(e.target)) {
        if (key === 'Escape' && e.target.id === 'search-keyword') e.target.blur();
        return;
    }
    if (key === '?') { e.preventDefault(); openModal('shortcuts-modal'); return; }
    if (activeTab !== 'images') return;

    if (key === 'Escape' && batchMode) { e.preventDefault(); setBatchMode(false); return; }
    if (key === '/') { e.preventDefault(); $('search-keyword')?.focus(); return; }
    if (batchMode || e.repeat) return;

    if (key === 'ArrowRight' || lower === 'j') { e.preventDefault(); navigateImage(1); return; }
    if (key === 'ArrowLeft' || lower === 'k') { e.preventDefault(); navigateImage(-1); return; }
    if (lower === 'z' && currentImageId) { e.preventDefault(); openLightbox(currentImageId); return; }
    if ((e.code === 'Space' || key === ' ') && currentImageId) {
        if (e.target?.tagName === 'BUTTON' || e.target?.tagName === 'A') return; // 让按钮自身响应空格
        e.preventDefault();
        await setConfirmStatus(currentImageId, true, true);
    }
}

// ---------------------------------------------------------------------------
// 原图灯箱
// ---------------------------------------------------------------------------
const lightbox = { open: false, id: null, item: null, standalone: false, scale: 1, x: 0, y: 0, natW: 0, natH: 0, mode: 'fit', pan: null, priorFocus: null };

function setupLightbox() {
    const stage = $('lb-stage');
    if (!stage) return;
    $('lb-close')?.addEventListener('click', closeLightbox);
    $('lb-prev')?.addEventListener('click', () => lightboxNavigate(-1));
    $('lb-next')?.addEventListener('click', () => lightboxNavigate(1));
    $('lb-fit')?.addEventListener('click', () => lbFit(true));
    $('lb-actual')?.addEventListener('click', () => lbZoomTo(1, undefined, undefined, true));
    $('lb-zoom-in')?.addEventListener('click', () => lbZoomTo(lightbox.scale * 1.25, undefined, undefined, true));
    $('lb-zoom-out')?.addEventListener('click', () => lbZoomTo(lightbox.scale / 1.25, undefined, undefined, true));

    stage.addEventListener('wheel', (e) => {
        if (!lightbox.natW) return;
        e.preventDefault();
        const r = stage.getBoundingClientRect();
        const factor = e.deltaY < 0 ? 1.15 : 1 / 1.15;
        lbZoomTo(lightbox.scale * factor, e.clientX - r.left, e.clientY - r.top, false);
    }, { passive: false });

    stage.addEventListener('pointerdown', (e) => {
        if (e.button !== 0) return;
        lightbox.pan = { px: e.clientX, py: e.clientY, x: lightbox.x, y: lightbox.y, moved: false, onImage: e.target.id === 'lb-image' };
        stage.setPointerCapture(e.pointerId);
    });
    stage.addEventListener('pointermove', (e) => {
        const p = lightbox.pan;
        if (!p) return;
        const dx = e.clientX - p.px, dy = e.clientY - p.py;
        if (!p.moved && Math.hypot(dx, dy) < 4) return;
        p.moved = true;
        stage.classList.add('is-panning');
        lightbox.x = p.x + dx;
        lightbox.y = p.y + dy;
        lightbox.mode = 'custom';
        lbApply(false);
    });
    const endPan = (e) => {
        const p = lightbox.pan;
        lightbox.pan = null;
        stage.classList.remove('is-panning');
        try { stage.releasePointerCapture(e.pointerId); } catch (_) { /* ignore */ }
        if (p && !p.moved && !p.onImage && e.type === 'pointerup') closeLightbox();
    };
    stage.addEventListener('pointerup', endPan);
    stage.addEventListener('pointercancel', endPan);
    stage.addEventListener('dblclick', (e) => {
        if (!lightbox.natW) return;
        const r = stage.getBoundingClientRect();
        if (lightbox.mode === 'fit') lbZoomTo(1, e.clientX - r.left, e.clientY - r.top, true);
        else lbFit(true);
    });
    window.addEventListener('resize', debounce(() => { if (lightbox.open && lightbox.mode === 'fit') lbFit(false); }, 120));
}

async function openLightbox(id) {
    if (!id) return;
    if (id !== currentImageId) {
        await openDetail(id);
        if (currentImageId !== id) return;
    }
    lightbox.standalone = false;
    showLightboxShell();
    lightboxShowCurrent();
}

// 独立模式：用于展示不在当前列表中的图片（如去重扫描样例）
function openLightboxStandalone(item) {
    if (!item?.file_name) return;
    lightbox.standalone = true;
    showLightboxShell();
    lbLoad(item);
}

function showLightboxShell() {
    const box = $('lightbox');
    if (!lightbox.open) lightbox.priorFocus = document.activeElement;
    lightbox.open = true;
    box.classList.remove('hidden');
    document.body.style.overflow = 'hidden';
    $('lightbox')?.focus();
}

function closeLightbox() {
    if (!lightbox.open) return;
    lightbox.open = false;
    lightbox.id = null;
    $('lightbox')?.classList.add('hidden');
    document.body.style.overflow = '';
    lightbox.priorFocus?.focus?.();
}

function lightboxShowCurrent() {
    if (!lightbox.open || lightbox.standalone) return;
    const item = currentLoadedImages.find(x => x.id === currentImageId) || currentDetail;
    if (item) lbLoad(item);
}

async function lightboxNavigate(delta) {
    if (lightbox.standalone) return;
    await navigateImage(delta);
    lightboxShowCurrent();
}

function lbLoad(item) {
    const img = $('lb-image');
    const loading = $('lb-loading');
    const sameImage = lightbox.id === item.id && lightbox.item?.file_name === item.file_name && lightbox.natW;
    lightbox.item = item;
    lightbox.id = item.id;
    if (sameImage) { lbUpdateMeta(); return; }
    const url = imageUrl(item.file_name);
    lightbox.natW = 0;
    lightbox.natH = 0;
    loading.textContent = '加载原图中…';
    loading.classList.remove('hidden');
    img.classList.add('is-loading');
    img.onload = () => {
        if (lightbox.item !== item) return;
        lightbox.natW = img.naturalWidth;
        lightbox.natH = img.naturalHeight;
        img.classList.remove('is-loading');
        loading.classList.add('hidden');
        lbFit(false);
        lbUpdateMeta();
    };
    img.onerror = () => {
        if (lightbox.item !== item) return;
        loading.textContent = '原图加载失败（文件可能已丢失）';
    };
    img.src = url;
    img.alt = formatCharacterText(item.character);
    const dl = $('lb-download');
    dl.href = url;
    dl.setAttribute('download', String(item.file_name || `image-${item.id}`));
    lbUpdateMeta();
    lbPreloadNeighbors();
}

function lbPreloadNeighbors() {
    if (lightbox.standalone) return;
    const idx = currentLoadedImages.findIndex(x => x.id === lightbox.id);
    [idx + 1, idx - 1].forEach(i => {
        const it = currentLoadedImages[i];
        if (it) { const pre = new Image(); pre.src = imageUrl(it.file_name); }
    });
}

function lbUpdateMeta() {
    const item = lightbox.item;
    if (!item) return;
    setText('lb-title', formatCharacterText(item.character));
    const meta = [`#${item.id}`];
    if (lightbox.natW) meta.push(`${lightbox.natW} × ${lightbox.natH}px`);
    if (item.confirmed !== undefined) meta.push(item.confirmed ? '已确认' : '待校对');
    if (isAiDetected(item.ai_detect)) meta.push('AI 疑似');
    if (item.file_name) meta.push(String(item.file_name));
    setText('lb-meta', meta.join(' · '));
    const idx = currentLoadedImages.findIndex(x => x.id === item.id);
    const nav = !lightbox.standalone && idx >= 0;
    $('lb-prev').classList.toggle('hidden', !nav);
    $('lb-next').classList.toggle('hidden', !nav);
    if (nav) {
        $('lb-prev').disabled = idx <= 0;
        $('lb-next').disabled = idx >= currentLoadedImages.length - 1 && !hasMoreImages;
        setText('lb-counter', `${idx + 1} / ${totalImages}`);
    } else {
        setText('lb-counter', '');
    }
    setText('lb-zoom-label', `${Math.round(lightbox.scale * 100)}%`);
}

function lbApply(animate) {
    const stage = $('lb-stage');
    stage.classList.toggle('is-animating', Boolean(animate));
    $('lb-image').style.transform = `translate(${lightbox.x}px, ${lightbox.y}px) scale(${lightbox.scale})`;
    setText('lb-zoom-label', `${Math.round(lightbox.scale * 100)}%`);
    if (animate) setTimeout(() => stage.classList.remove('is-animating'), 200);
}

function lbFit(animate) {
    if (!lightbox.natW) return;
    const stage = $('lb-stage');
    const w = stage.clientWidth, h = stage.clientHeight;
    const pad = window.innerWidth < 600 ? 12 : 48;
    const s = Math.min((w - pad) / lightbox.natW, (h - pad) / lightbox.natH, 1);
    lightbox.scale = Math.max(0.02, s);
    lightbox.x = (w - lightbox.natW * lightbox.scale) / 2;
    lightbox.y = (h - lightbox.natH * lightbox.scale) / 2;
    lightbox.mode = 'fit';
    lbApply(animate);
}

function lbZoomTo(newScale, cx, cy, animate) {
    if (!lightbox.natW) return;
    const stage = $('lb-stage');
    const s = Math.min(16, Math.max(0.02, newScale));
    const px = cx ?? stage.clientWidth / 2;
    const py = cy ?? stage.clientHeight / 2;
    const ratio = s / lightbox.scale;
    lightbox.x = px - (px - lightbox.x) * ratio;
    lightbox.y = py - (py - lightbox.y) * ratio;
    lightbox.scale = s;
    lightbox.mode = 'custom';
    // 1:1 且图片小于舞台时居中显示
    if (Math.abs(s - 1) < 1e-6 && cx === undefined) {
        lightbox.x = (stage.clientWidth - lightbox.natW) / 2;
        lightbox.y = (stage.clientHeight - lightbox.natH) / 2;
    }
    lbApply(animate);
}

function onLightboxKey(e) {
    const key = e.key;
    const lower = typeof key === 'string' ? key.toLowerCase() : '';
    if (key === 'Escape' || lower === 'z') { e.preventDefault(); closeLightbox(); return; }
    if (key === 'ArrowRight' || lower === 'j') { e.preventDefault(); if (!e.repeat) lightboxNavigate(1); return; }
    if (key === 'ArrowLeft' || lower === 'k') { e.preventDefault(); if (!e.repeat) lightboxNavigate(-1); return; }
    if (key === '+' || key === '=') { e.preventDefault(); lbZoomTo(lightbox.scale * 1.25, undefined, undefined, true); return; }
    if (key === '-' || key === '_') { e.preventDefault(); lbZoomTo(lightbox.scale / 1.25, undefined, undefined, true); return; }
    if (key === '0') { e.preventDefault(); lbFit(true); return; }
    if (key === '1') { e.preventDefault(); lbZoomTo(1, undefined, undefined, true); return; }
    if ((e.code === 'Space' || key === ' ') && !lightbox.standalone && currentImageId && e.target?.tagName !== 'BUTTON' && e.target?.tagName !== 'A') {
        e.preventDefault();
        setConfirmStatus(currentImageId, true, true).then(lightboxShowCurrent);
    }
}

// ---------------------------------------------------------------------------
// 顶栏馆藏指标
// ---------------------------------------------------------------------------
async function refreshMonitorFacts() {
    const { ok, data } = await api('/api/stats', { query: { days: 7 } });
    if (!ok) return;
    applyCollectionCounts(data);
    if (data.animetrace && typeof data.animetrace === 'object') applyAtStats(data.animetrace);
}

function applyCollectionCounts(data) {
    const tot = toNum(data.total);
    const conf = toNum(data.confirmed);
    const unconf = data.unconfirmed !== undefined ? toNum(data.unconfirmed) : Math.max(0, tot - conf);
    setText('hdr-total', fmtNum(tot));
    setText('hdr-confirmed', fmtNum(conf));
    setText('hdr-unconfirmed', fmtNum(unconf));
    setText('hdr-unrecognized', data.unrecognized !== undefined ? fmtNum(data.unrecognized) : '—');
    const pc = tot > 0 ? (conf / tot) * 100 : 0;
    const pp = tot > 0 ? (unconf / tot) * 100 : 0;
    $('hdr-progress-confirmed').style.width = `${pc}%`;
    $('hdr-progress-pending').style.width = `${pp}%`;
    setText('hdr-progress-label', tot > 0 ? `归档率 ${Math.round(pc)}% · 待校对 ${fmtNum(unconf)}` : '归档率 —');
    setText('nav-badge-images', fmtNum(tot));

    const counts = { all: tot, confirmed: conf, unconfirmed: unconf, unrecognized: data.unrecognized, ai: data.ai_count };
    document.querySelectorAll('[data-count-for]').forEach(node => {
        const v = counts[node.dataset.countFor];
        node.textContent = v === undefined || v === null ? '' : fmtNum(v);
    });
}

// ---------------------------------------------------------------------------
// AnimeTrace 状态监控
// ---------------------------------------------------------------------------
let atStats = null;
let atFetchedAt = 0;
let atAvailable = null;
let atPollTimer = null;
let atTickTimer = null;
let atRefreshSoonTimer = null;
let atAutoRefreshPending = false;

const AT_STATUS_LABEL = { healthy: '正常', retrying: '退避重试中', cooldown: '限流冷却中', degraded: '服务降级', unknown: '读取中', unavailable: '接口未就绪' };

async function refreshAnimeTraceStats({ announce = false } = {}) {
    if (!isLoggedInView()) return null;
    const { ok, status, data } = await api('/api/animetrace/stats');
    if (!ok) {
        if (apiMissing(status)) {
            atAvailable = false;
            atStats = null;
            renderAtPill();
            if (activeTab === 'stats') renderAtPanel();
        } else if (announce) {
            showToast(`获取 AnimeTrace 指标失败：${data.error || '未知错误'}`, 'error');
        }
        scheduleAtPoll();
        return null;
    }
    applyAtStats(data);
    if (announce) showToast('AnimeTrace 指标已刷新', 'info', { duration: 1400 });
    return data;
}

function refreshAnimeTraceSoon() {
    clearTimeout(atRefreshSoonTimer);
    atRefreshSoonTimer = setTimeout(() => refreshAnimeTraceStats(), 700);
}

function applyAtStats(data) {
    atAvailable = true;
    atStats = data;
    atFetchedAt = Date.now();
    atAutoRefreshPending = false;
    renderAtPill();
    if (activeTab === 'stats') renderAtPanel();
    scheduleAtPoll();
    ensureAtTick();
}

function atCooldownRemaining() {
    if (!atStats) return 0;
    return Math.max(0, Math.ceil(toNum(atStats.cooldown_remaining_s) - (Date.now() - atFetchedAt) / 1000));
}

function atStatusNow() {
    if (!atStats) return atAvailable === false ? 'unavailable' : 'unknown';
    let s = String(atStats.status || '').toLowerCase();
    if (!AT_STATUS_LABEL[s]) s = atStats.cooldown_active ? 'cooldown' : (atStats.retrying ? 'retrying' : 'healthy');
    return s;
}

function scheduleAtPoll() {
    clearTimeout(atPollTimer);
    if (!isLoggedInView()) return;
    const s = atStatusNow();
    const delay = atAvailable === false ? 120000 : (s === 'cooldown' || s === 'retrying') ? 5000 : 20000;
    atPollTimer = setTimeout(() => {
        if (!isLoggedInView()) return;
        if (document.hidden) { scheduleAtPoll(); return; }
        refreshAnimeTraceStats();
    }, delay);
}

function ensureAtTick() {
    const need = atStatusNow() === 'cooldown';
    if (need && !atTickTimer) {
        atTickTimer = setInterval(() => {
            if (atStatusNow() !== 'cooldown') { clearInterval(atTickTimer); atTickTimer = null; return; }
            renderAtPill();
            if (activeTab === 'stats') renderAtBanner();
            if (atCooldownRemaining() <= 0 && !atAutoRefreshPending) {
                atAutoRefreshPending = true;
                refreshAnimeTraceStats();
            }
        }, 1000);
    } else if (!need && atTickTimer) {
        clearInterval(atTickTimer);
        atTickTimer = null;
    }
}

function stopAtPolling() {
    clearTimeout(atPollTimer);
    clearInterval(atTickTimer);
    clearTimeout(atRefreshSoonTimer);
    atPollTimer = null;
    atTickTimer = null;
}

function atSuccessRate(c) {
    return fmtPercent(toNum(c.success_count) + toNum(c.empty_count), c.total_requests);
}

function renderAtPill() {
    const pill = $('at-pill');
    if (!pill) return;
    const status = atStatusNow();
    const c = atStats?.counters || {};
    let label = 'AnimeTrace';
    let detail = '状态读取中…';
    if (status === 'healthy') {
        label = 'AnimeTrace 正常';
        detail = toNum(c.total_requests) > 0 ? `成功率 ${atSuccessRate(c)} · ${fmtMs(c.avg_latency_ms)}` : '暂无识别请求';
    } else if (status === 'retrying') {
        label = 'AnimeTrace 退避重试中';
        detail = `退避 ${toNum(atStats.current_backoff_s)}s${toNum(atStats.active_retry_attempt) ? ` · 第 ${atStats.active_retry_attempt} 次重试` : ''}`;
    } else if (status === 'cooldown') {
        const rem = atCooldownRemaining();
        label = 'AnimeTrace 限流冷却中';
        detail = rem > 0 ? `冷却剩余 ${rem}s` : '冷却结束，刷新中…';
    } else if (status === 'degraded') {
        label = 'AnimeTrace 降级';
        detail = `近期限流 ${fmtNum(c.rate_limit_total ?? 0)} 次 · 错误 ${fmtNum(c.other_error_count ?? 0)}`;
    } else if (status === 'unavailable') {
        detail = '统计接口未就绪';
    }
    pill.dataset.status = status === 'unavailable' ? 'unknown' : status;
    setText('at-pill-label', label);
    setText('at-pill-detail', detail);
    pill.title = `${label}：${detail}（点击查看限流监控）`;
    $('at-pill-reset')?.classList.toggle('hidden', status !== 'cooldown');

    const dot = $('nav-badge-stats');
    if (dot) {
        dot.classList.toggle('hidden', !['cooldown', 'retrying', 'degraded'].includes(status));
        dot.classList.toggle('nav-dot-warn', status !== 'cooldown');
        dot.title = `AnimeTrace ${AT_STATUS_LABEL[status] || ''}`;
    }
}

function renderAtBanner() {
    const banner = $('at-status-banner');
    if (!banner) return;
    const status = atStatusNow();
    const s = atStats || {};
    const c = s.counters || {};
    const cfg = s.config || {};
    let title = '正在读取 AnimeTrace 状态…';
    let sub = '';
    if (status === 'healthy') {
        title = '识别服务运行正常';
        sub = `命中率 ${fmtPercent(c.success_count, c.total_requests)} · 请求成功率 ${atSuccessRate(c)} · 平均延迟 ${fmtMs(c.avg_latency_ms)} · 队列 ${fmtNum(s.queue_depth ?? 0)}`;
    } else if (status === 'retrying') {
        title = '遇到 429 限流，正在指数退避重试';
        sub = `当前退避 ${toNum(s.current_backoff_s)}s · 第 ${toNum(s.active_retry_attempt)} / ${cfg.max_retries ?? '?'} 次重试 · 队列 ${fmtNum(s.queue_depth ?? 0)}`;
    } else if (status === 'cooldown') {
        const rem = atCooldownRemaining();
        title = rem > 0 ? `已触发熔断冷却 · 剩余 ${rem}s` : '熔断冷却即将结束，正在刷新…';
        sub = `冷却期间识别请求会被直接跳过（累计跳过 ${fmtNum(c.cooldown_skipped_count ?? 0)} 次）。可点击“解除熔断冷却”立即恢复。`;
    } else if (status === 'degraded') {
        title = '识别服务降级：近期错误或限流较多';
        sub = s.last_error ? `最近错误：${s.last_error}` : `限流合计 ${fmtNum(c.rate_limit_total ?? 0)} 次，建议适当增大请求间隔`;
    } else if (status === 'unavailable') {
        title = 'AnimeTrace 统计接口暂不可用';
        sub = '升级插件后端后即可查看限流与识别健康指标';
    }
    banner.dataset.status = status;
    setText('at-status-text', title);
    setText('at-status-sub', sub);
    const badge = $('at-status-badge');
    if (badge) {
        badge.dataset.status = status;
        badge.textContent = AT_STATUS_LABEL[status] || '未知';
    }
}

function renderAtPanel() {
    const status = atStatusNow();
    const available = status !== 'unavailable';
    $('at-unavailable')?.classList.toggle('hidden', available);
    renderAtBanner();
    const s = atStats || {};
    const c = s.counters || {};
    const cfg = s.config || {};
    const coolingDown = status === 'cooldown' || Boolean(s.cooldown_active);
    $('at-reset-cooldown-btn').disabled = !available || !coolingDown;
    $('at-reset-cooldown-btn').title = coolingDown ? '立即解除熔断冷却' : '当前未处于熔断冷却';
    $('at-reset-counters-btn').disabled = !available;

    const lastRl = parseTs(s.last_rate_limit_at);
    const metrics = [
        ['总请求', fmtNum(c.total_requests ?? 0), `平均 ${fmtMs(c.avg_latency_ms)}`, ''],
        ['识别命中', fmtNum(c.success_count ?? 0), `命中率 ${fmtPercent(c.success_count, c.total_requests)}`, 'ok'],
        ['空结果', fmtNum(c.empty_count ?? 0), '未识别到角色', ''],
        ['HTTP 429', fmtNum(c.http_429_count ?? 0), '上游限流响应', toNum(c.http_429_count) ? 'bad' : ''],
        ['错误框软限流', fmtNum(c.rate_limit_box_count ?? 0), '响应体内限流提示', toNum(c.rate_limit_box_count) ? 'bad' : ''],
        ['限流合计', fmtNum(c.rate_limit_total ?? 0), lastRl ? `最近 ${fmtRelative(lastRl) || lastRl.toLocaleTimeString()}` : '暂无限流', toNum(c.rate_limit_total) ? 'bad' : ''],
        ['退避重试', fmtNum(c.retry_count ?? 0), `恢复 ${fmtNum(c.retry_recovered_count ?? 0)} · ${fmtPercent(c.retry_recovered_count, c.retry_count)}`, toNum(c.retry_count) ? 'warn' : ''],
        ['重试耗尽', fmtNum(c.exhausted_count ?? 0), '放弃并计入失败', toNum(c.exhausted_count) ? 'bad' : ''],
        ['熔断触发', fmtNum(c.cooldown_trigger_count ?? 0), `跳过请求 ${fmtNum(c.cooldown_skipped_count ?? 0)}`, toNum(c.cooldown_trigger_count) ? 'warn' : ''],
        ['其他错误', fmtNum(c.other_error_count ?? 0), '网络 / 解析等', toNum(c.other_error_count) ? 'warn' : ''],
        ['平均延迟', fmtMs(c.avg_latency_ms), '单次请求耗时', 'accent'],
        ['队列深度', fmtNum(s.queue_depth ?? 0), '待处理识别请求', toNum(s.queue_depth) > 5 ? 'warn' : ''],
    ];
    const grid = $('at-metrics');
    grid.replaceChildren(...metrics.map(([label, value, sub, tone]) => el('div', { class: 'metric', dataset: tone ? { tone } : undefined },
        el('span', { class: 'metric-label', text: label }),
        el('span', { class: 'metric-value', text: available ? value : '—' }),
        el('span', { class: 'metric-sub', text: available ? sub : '' }))));

    const cfgBox = $('at-config-line');
    cfgBox.replaceChildren();
    if (available && Object.keys(cfg).length) {
        cfgBox.append(
            el('span', { class: 'chip', text: `请求间隔 ${cfg.delay ?? '?'}s` }),
            el('span', { class: 'chip', text: `最大重试 ${cfg.max_retries ?? '?'} 次` }),
            el('span', { class: 'chip', text: `熔断冷却 ${cfg.cooldown ?? '?'}s` }),
            el('span', { class: 'chip', text: `超时 ${cfg.timeout ?? '?'}s` }));
    }
    const rlBox = $('at-last-rl');
    rlBox.replaceChildren();
    if (lastRl) rlBox.append('最近限流：', el('strong', { text: lastRl.toLocaleString() }), s.last_rate_limit_reason ? ` · ${s.last_rate_limit_reason}` : '');
    const errBox = $('at-last-error');
    errBox.replaceChildren();
    const lastErrAt = parseTs(s.last_error_at);
    if (s.last_error) errBox.append('最近错误：', el('strong', { text: lastErrAt ? lastErrAt.toLocaleString() : '' }), ` ${s.last_error}`);

    renderHourlyChart(available ? s.hourly : null);
}

async function resetAnimeTraceCooldown(resetCounters) {
    if (resetCounters && !await showConfirm('重置 AnimeTrace 统计', '将清零全部请求 / 限流 / 重试计数与分时统计，并同时解除熔断冷却。继续？', { okText: '重置统计', danger: true })) return;
    const { ok, status, data } = await api('/api/animetrace/reset_cooldown', { method: 'POST', body: { reset_counters: Boolean(resetCounters) } });
    if (!ok) {
        showToast(apiMissing(status) ? '后端暂未提供解除冷却接口' : `操作失败：${data.error || '未知错误'}`, 'error');
        return;
    }
    showToast(data.message || (resetCounters ? 'AnimeTrace 统计已重置' : '熔断冷却已解除，识别请求已恢复'), 'success');
    if (data.counters && data.status) applyAtStats(data);
    else await refreshAnimeTraceStats();
}

// ---------------------------------------------------------------------------
// 24 小时分时柱状图（自绘 SVG，随容器宽度重绘）
// ---------------------------------------------------------------------------
let hourlyResizeObserver = null;

function niceStep(raw) {
    if (raw <= 1) return 1;
    const pow = Math.pow(10, Math.floor(Math.log10(raw)));
    const n = raw / pow;
    return (n <= 1 ? 1 : n <= 2 ? 2 : n <= 5 ? 5 : 10) * pow;
}

function ensureChartObserver() {
    const box = $('at-hourly-chart');
    if (!box || hourlyResizeObserver || typeof ResizeObserver === 'undefined') return;
    let lastW = 0;
    hourlyResizeObserver = new ResizeObserver(debounce(() => {
        const w = box.clientWidth;
        if (w && Math.abs(w - lastW) > 4 && activeTab === 'stats') {
            lastW = w;
            renderHourlyChart(atStatusNow() === 'unavailable' ? null : atStats?.hourly);
        }
    }, 80));
    hourlyResizeObserver.observe(box);
}

function hideChartTooltip() {
    $('at-chart-tooltip')?.classList.add('hidden');
}

function renderHourlyChart(hourly) {
    const box = $('at-hourly-chart');
    if (!box) return;
    box.replaceChildren();
    hideChartTooltip();
    const rows = Array.isArray(hourly) ? hourly.slice(-24) : [];
    if (!rows.length) {
        box.appendChild(el('div', { class: 'chart-empty', text: atStatusNow() === 'unavailable' ? '统计接口不可用' : '近 24 小时暂无 AnimeTrace 请求' }));
        return;
    }
    const W = box.clientWidth;
    const H = box.clientHeight || 220;
    if (!W) return;
    const m = { l: 36, r: 8, t: 12, b: 26 };
    const iw = Math.max(10, W - m.l - m.r);
    const ih = Math.max(10, H - m.t - m.b);
    const data = rows.map(r => {
        const req = toNum(r.requests);
        const ok = Math.min(req, toNum(r.succeeded));
        const bad = toNum(r.rate_limited);
        return { label: String(r.label || String(r.hour || '').slice(-5)), hour: String(r.hour || r.label || ''), req, ok, bad, other: Math.max(0, req - ok - bad), retries: toNum(r.retries), succeeded: toNum(r.succeeded) };
    });
    const maxV = Math.max(1, ...data.map(d => Math.max(d.req, d.ok + d.bad + d.other, d.retries)));
    const step = niceStep(maxV / 4);
    const top = step * 4;
    const y = v => m.t + ih - (v / top) * ih;
    const band = iw / data.length;
    const bw = Math.max(2, Math.min(26, band * 0.62));

    const svg = svgEl('svg', { viewBox: `0 0 ${W} ${H}`, width: W, height: H, 'aria-hidden': 'true' });
    for (let i = 0; i <= 4; i++) {
        const v = step * i;
        const yy = Math.round(y(v)) + 0.5;
        svg.appendChild(svgEl('line', { x1: m.l, x2: W - m.r, y1: yy, y2: yy, class: 'grid-line' }));
        svg.appendChild(svgEl('text', { x: m.l - 6, y: yy + 4, 'text-anchor': 'end', class: 'axis-text', text: fmtNum(v) }));
    }
    const labelEvery = Math.max(1, Math.ceil(data.length / Math.max(1, Math.floor(iw / 46))));
    data.forEach((d, i) => {
        const cx = m.l + band * i + band / 2;
        const x0 = cx - bw / 2;
        let acc = 0;
        [['ok', 'bar-ok'], ['other', 'bar-other'], ['bad', 'bar-bad']].forEach(([k, cls]) => {
            const v = d[k];
            if (v <= 0) return;
            const y1 = y(acc + v);
            const y0 = y(acc);
            svg.appendChild(svgEl('rect', { x: x0, y: y1, width: bw, height: Math.max(1, y0 - y1), rx: Math.min(3, bw / 3), class: cls }));
            acc += v;
        });
        if (i % labelEvery === 0 || i === data.length - 1) {
            svg.appendChild(svgEl('text', { x: cx, y: H - 7, 'text-anchor': 'middle', class: 'axis-text', text: d.label }));
        }
    });
    if (data.some(d => d.retries > 0)) {
        const pts = data.map((d, i) => `${(m.l + band * i + band / 2).toFixed(1)},${y(d.retries).toFixed(1)}`).join(' ');
        svg.appendChild(svgEl('polyline', { points: pts, class: 'retry-line' }));
        data.forEach((d, i) => {
            if (d.retries > 0) svg.appendChild(svgEl('circle', { cx: m.l + band * i + band / 2, cy: y(d.retries), r: 3, class: 'retry-dot' }));
        });
    }
    const tooltip = $('at-chart-tooltip');
    const card = box.closest('.chart-card');
    data.forEach((d, i) => {
        const hit = svgEl('rect', { x: m.l + band * i, y: m.t, width: band, height: ih, class: 'hover-col' });
        const show = (evt) => {
            svg.querySelectorAll('.hover-col.is-active').forEach(n => n.classList.remove('is-active'));
            hit.classList.add('is-active');
            const row = (color, label, value) => el('div', { class: 'tt-row' },
                el('span', {}, el('i', { class: `lg ${color}` }), label), el('b', { text: fmtNum(value) }));
            tooltip.replaceChildren(
                el('strong', { text: d.hour || d.label }),
                row('', '总请求', d.req),
                row('lg-ok', '识别成功', d.succeeded),
                row('lg-other', '空结果 / 其他', d.other),
                row('lg-bad', '429 / 限流', d.bad),
                row('lg-warn lg-line', '退避重试', d.retries));
            tooltip.classList.remove('hidden');
            const cr = card.getBoundingClientRect();
            const tw = tooltip.offsetWidth;
            let left = evt.clientX - cr.left + 14;
            if (left + tw > cr.width - 6) left = evt.clientX - cr.left - tw - 14;
            tooltip.style.left = `${Math.max(6, left)}px`;
            tooltip.style.top = `${Math.max(6, evt.clientY - cr.top - tooltip.offsetHeight / 2)}px`;
        };
        hit.addEventListener('mouseenter', show);
        hit.addEventListener('mousemove', show);
        hit.addEventListener('mouseleave', () => { hit.classList.remove('is-active'); hideChartTooltip(); });
        svg.appendChild(hit);
    });
    box.appendChild(svg);
}

// ---------------------------------------------------------------------------
// 统计页
// ---------------------------------------------------------------------------
async function loadStats() {
    const days = parseInt($('stats-days')?.value || '365', 10);
    const { ok, data } = await api('/api/stats', { query: { days } });
    if (!ok) {
        showToast(`加载统计失败：${data.error || '未知错误'}`, 'error');
        return;
    }
    lastStats = data;
    applyCollectionCounts(data);
    setText('stats-total', fmtNum(data.total ?? 0));
    setText('stats-confirmed', fmtNum(data.confirmed ?? 0));
    setText('stats-unconfirmed', fmtNum(data.unconfirmed ?? 0));
    setText('stats-unrecognized', fmtNum(data.unrecognized));
    setText('stats-ai', fmtNum(data.ai_count));
    setText('stats-today', fmtNum(data.today_new ?? 0));
    setText('stats-aliases', fmtNum(data.alias_count));

    updateStatsChart(Array.isArray(data.daily) ? data.daily : [], days);
    renderRankList('top-characters', data.top_characters, 'character');
    renderRankList('top-works', data.top_works, 'work');

    ensureChartObserver();
    if (data.animetrace && typeof data.animetrace === 'object') applyAtStats(data.animetrace);
    else await refreshAnimeTraceStats();
    renderAtPanel();
}

function renderRankList(containerId, items, kind) {
    const box = $(containerId);
    if (!box) return;
    box.dataset.kind = kind;
    box.replaceChildren();
    if (!Array.isArray(items)) {
        box.appendChild(el('div', { class: 'empty-hint', text: '后端暂未提供排行数据' }));
        return;
    }
    const list = items.filter(x => x && x.name).slice(0, 10);
    if (!list.length) {
        box.appendChild(el('div', { class: 'empty-hint', text: kind === 'work' ? '暂无作品数据' : '暂无角色数据' }));
        return;
    }
    const max = Math.max(1, ...list.map(x => toNum(x.count)));
    list.forEach((item, i) => {
        const bar = el('span');
        bar.style.width = `${Math.max(2, (toNum(item.count) / max) * 100)}%`;
        box.appendChild(el('button', { type: 'button', class: 'rank-item', title: `检索${kind === 'work' ? '作品' : '角色'}：${item.name}`, onclick: () => jumpToSearch(item.name) },
            el('span', { class: 'rank-no', text: String(i + 1) }),
            el('span', { class: 'rank-main' },
                el('span', { class: 'rank-name', text: String(item.name) }),
                el('span', { class: 'rank-bar' }, bar)),
            el('span', { class: 'rank-count', text: `${fmtNum(item.count)} 张` })));
    });
}

function getContributionLevel(count, maxCount) {
    if (!count || count <= 0) return 0;
    const ratio = count / Math.max(4, maxCount);
    if (ratio <= 0.25) return 1;
    if (ratio <= 0.5) return 2;
    if (ratio <= 0.75) return 3;
    return 4;
}

// GitHub 风格收录贡献热力图
function updateStatsChart(dailyData, days = 365) {
    const container = $('gh-contrib-graph');
    if (!container) return;
    container.replaceChildren();

    const now = new Date();
    const mapByDate = new Map();
    dailyData.forEach(item => {
        const key = item.date || item.label;
        if (key) mapByDate.set(key, toNum(item.count));
    });

    const totalDays = Math.max(30, Number(days) || 365);
    const entries = [];
    for (let i = totalDays - 1; i >= 0; i--) {
        const d = new Date(now.getFullYear(), now.getMonth(), now.getDate() - i);
        const mm = String(d.getMonth() + 1).padStart(2, '0');
        const dd = String(d.getDate()).padStart(2, '0');
        const dateStr = `${d.getFullYear()}-${mm}-${dd}`;
        const count = mapByDate.has(dateStr) ? mapByDate.get(dateStr) : (mapByDate.get(`${mm}/${dd}`) ?? mapByDate.get(`${mm}-${dd}`) ?? 0);
        entries.push({ dateObj: d, dateStr, month: d.getMonth(), weekday: d.getDay(), count });
    }

    const totalPeriodCount = entries.reduce((acc, x) => acc + x.count, 0);
    const activeDays = entries.filter(x => x.count > 0).length;
    const maxSingleDay = entries.reduce((mx, x) => Math.max(mx, x.count), 0);
    let streak = 0;
    for (let i = entries.length - 1; i >= 0 && entries[i].count > 0; i--) streak++;

    setText('gh-contrib-summary', `最近 ${totalDays} 天共收录 ${totalPeriodCount.toLocaleString()} 张图片`);
    const streaksEl = $('gh-contrib-streaks');
    if (streaksEl) {
        streaksEl.replaceChildren(
            el('span', {}, '活跃天数 ', el('strong', { text: String(activeDays) }), ' 天'),
            el('span', {}, '单日最高 ', el('strong', { text: String(maxSingleDay) }), ' 张'),
            el('span', {}, '连续收录 ', el('strong', { text: String(streak) }), ' 天'));
    }

    const padded = [];
    for (let p = 0; p < (entries[0]?.weekday || 0); p++) padded.push(null);
    entries.forEach(e => padded.push(e));
    const weeks = [];
    for (let i = 0; i < padded.length; i += 7) weeks.push(padded.slice(i, i + 7));
    container.style.setProperty('--gh-weeks', String(weeks.length));

    const monthsRow = el('div', { class: 'gh-months-row' });
    let lastMonth = -1;
    weeks.forEach((week, wIdx) => {
        const span = el('span');
        const firstReal = week.find(Boolean);
        if (firstReal && firstReal.month !== lastMonth && (wIdx === 0 || firstReal.dateObj.getDate() <= 7)) {
            span.textContent = `${firstReal.month + 1}月`;
            lastMonth = firstReal.month;
        }
        monthsRow.appendChild(span);
    });

    const weekdaysCol = el('div', { class: 'gh-weekdays-col' }, ['', '周一', '', '周三', '', '周五', ''].map(t => el('span', { text: t })));
    const weeksGrid = el('div', { class: 'gh-weeks-grid' });
    const selectedDayEl = $('gh-contrib-selected-day');
    weeks.forEach(week => {
        const col = el('div', { class: 'gh-week-col' });
        for (let dIdx = 0; dIdx < 7; dIdx++) {
            const cellData = week[dIdx];
            if (!cellData) { col.appendChild(el('span', { class: 'gh-cell gh-empty' })); continue; }
            const tip = `${cellData.dateStr}：新增收录 ${cellData.count} 张图片`;
            const cell = el('span', { class: `gh-cell gh-level-${getContributionLevel(cellData.count, maxSingleDay)}`, title: tip, 'aria-label': tip });
            const showDetail = () => { if (selectedDayEl) selectedDayEl.textContent = tip; };
            cell.addEventListener('mouseenter', showDetail);
            cell.addEventListener('click', showDetail);
            col.appendChild(cell);
        }
        weeksGrid.appendChild(col);
    });
    container.append(monthsRow, el('div', { class: 'gh-body-row' }, weekdaysCol, weeksGrid));
}

// ---------------------------------------------------------------------------
// 图库维护：感知哈希去重 / 缺失与孤立文件清理
// ---------------------------------------------------------------------------
const imageMetaCache = new Map();

async function getImageMeta(id) {
    const local = currentLoadedImages.find(x => x.id === id);
    if (local) return local;
    if (imageMetaCache.has(id)) return imageMetaCache.get(id);
    const { ok, data } = await api(`/api/images/${id}`);
    const meta = ok && data.image ? data.image : null;
    imageMetaCache.set(id, meta);
    return meta;
}

let lastDedupPreview = null;

async function runDedupPreview() {
    const btn = $('dedup-scan-btn');
    const threshold = Math.max(0, Math.min(128, parseInt($('dedup-threshold')?.value || '24', 10) || 24));
    const box = $('dedup-result');
    setBusy(btn, true);
    const { ok, status, data } = await api('/api/maintenance/dedup', { method: 'POST', body: { dry_run: true, threshold } });
    setBusy(btn, false);
    box.classList.remove('hidden');
    box.replaceChildren();
    if (!ok) {
        box.appendChild(el('div', { class: 'notice notice-bad', text: apiMissing(status) ? '后端未提供去重接口' : `扫描失败：${data.error || '未知错误'}` }));
        return;
    }
    lastDedupPreview = { threshold, ...data };
    const groups = toNum(data.groups);
    const removable = toNum(data.removable);
    box.appendChild(el('div', { class: 'maint-summary' },
        el('span', {}, '近重复组 ', el('strong', { text: fmtNum(groups) })),
        el('span', {}, '可清理 ', el('strong', { class: removable ? 'tone-bad' : 'tone-ok', text: fmtNum(removable) }), ' 张'),
        el('span', { class: 'muted small', text: `阈值 ${threshold}` })));
    if (!groups) {
        box.appendChild(el('div', { class: 'notice', text: '未发现近重复图片，图库很干净。' }));
        return;
    }
    const sample = Array.isArray(data.sample) ? data.sample : [];
    const list = el('div', { class: 'dedup-groups' });
    box.appendChild(list);
    sample.slice(0, 8).forEach((g, gi) => {
        const ids = Array.isArray(g.ids) ? g.ids : [];
        const thumbs = el('div', { class: 'dedup-thumbs' });
        ids.slice(0, 6).forEach(id => {
            const cell = el('button', { type: 'button', class: 'dedup-thumb is-placeholder', title: `#${id}`, text: `#${id}` });
            thumbs.appendChild(cell);
            if (gi < 6) {
                getImageMeta(id).then(meta => {
                    if (!meta) return;
                    cell.classList.remove('is-placeholder');
                    cell.replaceChildren(el('img', { src: imageUrl(meta.file_name, true), alt: `#${id}`, loading: 'lazy' }), el('span', { text: `#${id}` }));
                    cell.title = `#${id} · ${formatCharacterText(meta.character)}（点击查看原图）`;
                    cell.addEventListener('click', () => openLightboxStandalone(meta));
                });
            }
        });
        list.appendChild(el('div', { class: 'dedup-group' },
            el('span', { class: 'dedup-group-head', text: `第 ${gi + 1} 组 · ${toNum(g.size) || ids.length} 张` }), thumbs));
    });
    if (sample.length > 8 || groups > sample.length) list.appendChild(el('div', { class: 'muted small', text: `仅展示前 ${Math.min(8, sample.length)} 组样例，共 ${fmtNum(groups)} 组` }));
    if (removable > 0) {
        box.appendChild(el('button', { type: 'button', class: 'btn btn-sm btn-danger', text: `确认清理 ${fmtNum(removable)} 张近重复图片`, onclick: (e) => runDedupExecute(e.currentTarget) }));
    }
}

async function runDedupExecute(btn) {
    if (!lastDedupPreview) return;
    const { threshold, removable, groups } = lastDedupPreview;
    if (!await showConfirm('执行近重复清理', `将在 ${fmtNum(groups)} 组近重复图片中每组保留一张（优先已确认、文件存在、最早收录），删除其余约 ${fmtNum(removable)} 张。此操作不可恢复！`, { okText: '确认删除', danger: true })) return;
    setBusy(btn, true);
    const { ok, data } = await api('/api/maintenance/dedup', { method: 'POST', body: { dry_run: false, threshold } });
    setBusy(btn, false);
    const box = $('dedup-result');
    if (!ok) {
        showToast(`清理失败：${data.error || '未知错误'}`, 'error');
        return;
    }
    lastDedupPreview = null;
    showToast(data.message || `已删除 ${fmtNum(data.deleted)} 张近重复图片`, 'success', { duration: 5000 });
    box.replaceChildren(el('div', { class: 'notice notice-warn', text: data.message || `已删除 ${fmtNum(data.deleted)} 张（${fmtNum(data.groups)} 组）` }));
    imagesStale = true;
    imageMetaCache.clear();
    refreshMonitorFacts();
    loadStats();
}

async function runCleanup() {
    const type = document.querySelector('#cleanup-type-seg .seg-btn.active')?.dataset.cleanup || 'all';
    const label = { all: '缺失记录与孤立文件', db: '数据库中文件已丢失的记录', files: '图片目录中无数据库记录的孤立文件' }[type];
    if (!await showConfirm('执行清理', `将清理：${label}。孤立文件会被直接删除，此操作不可恢复。继续？`, { okText: '执行清理', danger: true })) return;
    const btn = $('cleanup-btn');
    setBusy(btn, true);
    const { ok, data } = await api('/api/maintenance/cleanup', { method: 'POST', body: { type } });
    setBusy(btn, false);
    const box = $('cleanup-result');
    box.classList.remove('hidden');
    box.replaceChildren();
    if (!ok) {
        box.appendChild(el('div', { class: 'notice notice-bad', text: `清理失败：${data.error || '未知错误'}` }));
        return;
    }
    const d = data.details || {};
    box.appendChild(el('div', { class: 'maint-summary' },
        el('span', {}, '共清理 ', el('strong', { text: fmtNum(data.cleaned ?? 0) }), ' 项'),
        d.db_cleaned !== undefined ? el('span', { class: 'chip', text: `缺失记录 ${fmtNum(d.db_cleaned)}` }) : null,
        d.files_cleaned !== undefined ? el('span', { class: 'chip', text: `孤立文件 ${fmtNum(d.files_cleaned)}` }) : null));
    showToast(data.message || '清理完成', 'success');
    if (toNum(data.cleaned) > 0) {
        imagesStale = true;
        refreshMonitorFacts();
    }
}

// ---------------------------------------------------------------------------
// Bangumi Archive 同步中心
// ---------------------------------------------------------------------------
let syncStatus = null;
let syncAvailable = null;
let syncPollTimer = null;
let syncWasRunning = false;
let importPollInterval = null;
let importRunning = false;

function stopSyncPoll({ keepIfRunning = false } = {}) {
    if (keepIfRunning && syncStatus?.running) return;
    clearTimeout(syncPollTimer);
    syncPollTimer = null;
}

async function loadSyncStatus({ announce = false } = {}) {
    clearTimeout(syncPollTimer);
    const { ok, status, data } = await api('/api/aliases/sync/status');
    if (!ok) {
        if (apiMissing(status)) {
            syncAvailable = false;
            syncStatus = null;
            renderSyncStatus();
        } else if (announce) {
            showToast(`读取同步状态失败：${data.error || '未知错误'}`, 'error');
        }
        return null;
    }
    syncAvailable = true;
    syncStatus = data;
    renderSyncStatus();
    if (syncWasRunning && !data.running) {
        if (data.last_error) showToast(`Bangumi 归档同步结束：${data.last_error}`, 'warning', { duration: 7000 });
        else showToast(`Bangumi 归档同步完成：导入 ${fmtNum(data.imported_aliases ?? 0)} 条别名`, 'success', { duration: 5000 });
        loadAliases();
        imagesStale = true;
    }
    syncWasRunning = Boolean(data.running);
    if (data.running && isLoggedInView()) {
        syncPollTimer = setTimeout(() => loadSyncStatus(), 1500);
    }
    return data;
}

function renderSyncStatus() {
    const s = syncStatus || {};
    const available = syncAvailable !== false;
    $('sync-unavailable')?.classList.toggle('hidden', available);
    const running = Boolean(s.running);
    const badge = $('sync-status-badge');
    if (badge) {
        if (!available) { badge.dataset.status = 'unknown'; badge.textContent = '接口未就绪'; }
        else if (running) { badge.dataset.status = 'running'; badge.textContent = s.phase_label || '同步中'; }
        else if (s.last_error) { badge.dataset.status = 'error'; badge.textContent = '上次同步失败'; }
        else if (s.local_version) { badge.dataset.status = 'ok'; badge.textContent = '已同步'; }
        else { badge.dataset.status = 'unknown'; badge.textContent = '尚未同步'; }
    }
    $('sync-update-flag')?.classList.toggle('hidden', !(available && s.update_available && !running));

    setText('sync-local-version', s.local_version || '—');
    setText('sync-local-updated', fmtTime(s.local_updated_at, { relative: false }));
    setText('sync-remote-version', s.remote_version || '—');
    setText('sync-remote-updated', fmtTime(s.remote_updated_at, { relative: false }));
    setText('sync-remote-size', s.remote_size ? fmtBytes(s.remote_size) : '—');
    setText('sync-last-sync', fmtTime(s.last_sync_at));
    setText('sync-last-check', fmtTime(s.last_check_at));
    setText('sync-auto', !available ? '—' : (s.auto_sync_enabled ? `已开启 · ${fmtInterval(s.sync_interval_hours)}` : '已关闭'));

    const bgm = toNum(s.bangumi_alias_count, NaN);
    const manual = toNum(s.manual_alias_count, NaN);
    setText('sync-bgm-count', Number.isFinite(bgm) ? fmtNum(bgm) : '—');
    setText('sync-manual-count', Number.isFinite(manual) ? fmtNum(manual) : '—');
    const total = (Number.isFinite(bgm) ? bgm : 0) + (Number.isFinite(manual) ? manual : 0);
    $('sync-ratio-bgm').style.width = total ? `${(bgm / total) * 100}%` : '0';
    $('sync-ratio-manual').style.width = total ? `${(manual / total) * 100}%` : '0';

    const errBox = $('sync-error');
    if (errBox) {
        errBox.classList.toggle('hidden', !(available && s.last_error && !running));
        errBox.textContent = s.last_error ? `上次错误：${s.last_error}` : '';
    }

    const progress = $('sync-progress');
    progress?.classList.toggle('hidden', !running);
    if (running) {
        const pct = Math.max(0, Math.min(100, toNum(s.progress)));
        setText('sync-progress-label', s.phase_label || s.phase || '同步中…');
        setText('sync-progress-pct', `${Math.round(pct * 10) / 10}%`);
        $('sync-progress-fill').style.width = `${pct}%`;
        $('sync-progress-meta').replaceChildren(
            el('span', { text: `已处理角色 ${fmtNum(s.processed_characters ?? 0)}` }),
            el('span', { text: `已处理条目 ${fmtNum(s.processed_subjects ?? 0)}` }),
            el('span', { text: `已导入别名 ${fmtNum(s.imported_aliases ?? 0)}` }));
    }

    $('sync-check-btn').disabled = !available || running;
    $('sync-start-btn').disabled = !available || running || importRunning;
    $('import-alias-btn').disabled = running || importRunning;
    $('sync-stop-btn').disabled = !(running || importRunning);

    const navDot = $('nav-badge-aliases');
    if (navDot) {
        const show = available && (running || s.update_available);
        navDot.classList.toggle('hidden', !show);
        navDot.classList.add('is-info');
        navDot.title = running ? 'Bangumi 归档同步中' : '有新的 Bangumi 归档可同步';
    }
}

async function syncCheck() {
    const btn = $('sync-check-btn');
    setBusy(btn, true);
    const { ok, data } = await api('/api/aliases/sync/check', { method: 'POST' });
    setBusy(btn, false);
    if (!ok) { showToast(`检查失败：${data.error || '未知错误'}`, 'error'); return; }
    const st = await loadSyncStatus();
    const s = st || data;
    if (s.update_available) showToast(`发现新的 Bangumi 归档：${s.remote_version || ''}${s.remote_size ? `（${fmtBytes(s.remote_size)}）` : ''}`, 'info', { duration: 5000 });
    else showToast(data.message || '本地 Bangumi 归档已是最新版本', 'success');
}

async function syncStart() {
    const s = syncStatus || {};
    let force = false;
    if (s.local_version && !s.update_available) {
        if (!await showConfirm('重新同步 Bangumi 归档', `本地归档（${s.local_version}）已是最新版本。\n是否强制重新下载并导入？`, { okText: '强制同步' })) return;
        force = true;
    } else if (!await showConfirm('同步 Bangumi 归档', `将从 Bangumi Archive 在线流式下载${s.remote_size ? `约 ${fmtBytes(s.remote_size)} 的` : ''}最新归档并导入角色 / 作品别名，耗时可能较长，期间可随时停止。继续？`, { okText: '开始同步' })) {
        return;
    }
    const btn = $('sync-start-btn');
    setBusy(btn, true);
    const { ok, data } = await api('/api/aliases/sync/start', { method: 'POST', body: { force } });
    setBusy(btn, false);
    if (!ok) { showToast(`启动同步失败：${data.error || '未知错误'}`, 'error'); return; }
    showToast(data.message || 'Bangumi 归档同步已启动', 'info');
    syncWasRunning = true;
    await loadSyncStatus();
}

async function stopRunningTask() {
    const syncRunning = Boolean(syncStatus?.running);
    if (!syncRunning && !importRunning) return;
    if (!await showConfirm('停止任务', syncRunning ? '确定要停止正在进行的 Bangumi 归档同步吗？已导入的别名会保留。' : '确定要停止 aliases.json 导入吗？', { okText: '停止', danger: true })) return;
    if (syncRunning) {
        const { ok, data } = await api('/api/aliases/sync/stop', { method: 'POST' });
        showToast(ok ? (data.message || '已请求停止同步') : `停止失败：${data.error || '未知错误'}`, ok ? 'info' : 'error');
        await loadSyncStatus();
    }
    if (importRunning) {
        await api('/api/aliases/import/stop', { method: 'POST' });
    }
}

async function startLocalImport() {
    if (!await showConfirm('导入本地 aliases.json', '确定要从插件数据目录中的 aliases.json 导入别名吗？', { okText: '开始导入' })) return;
    const btn = $('import-alias-btn');
    setBusy(btn, true);
    const { ok, data } = await api('/api/aliases/import', { method: 'POST' });
    setBusy(btn, false);
    if (!ok) { showToast(`导入失败：${data.error || '未知错误'}`, 'error'); return; }
    importRunning = true;
    $('import-progress')?.classList.remove('hidden');
    renderSyncStatus();
    startImportPoll();
}

function startImportPoll() {
    clearInterval(importPollInterval);
    importPollInterval = setInterval(async () => {
        const { ok, data } = await api('/api/aliases/import/status');
        if (!ok) return;
        const progress = toNum(data.progress);
        $('progress-fill').style.width = `${progress}%`;
        setText('progress-text', `本地 aliases.json 导入中：${fmtNum(data.imported ?? 0)} / ${fmtNum(data.total ?? 0)}（${progress}%）`);
        if (!data.running) {
            clearInterval(importPollInterval);
            importPollInterval = null;
            importRunning = false;
            $('import-progress')?.classList.add('hidden');
            $('progress-fill').style.width = '0%';
            renderSyncStatus();
            showToast(`导入完成：共导入 ${fmtNum(data.imported ?? 0)} 个别名`, 'success');
            loadAliases();
            loadSyncStatus();
        }
    }, 600);
}

// ---------------------------------------------------------------------------
// 名称匹配测试器
// ---------------------------------------------------------------------------
let resolveRevision = 0;

async function runResolve(q) {
    const query = String(q ?? $('resolve-input')?.value ?? '').trim();
    const box = $('resolve-result');
    if (!box) return;
    if (!query) { box.replaceChildren(); return; }
    const rev = ++resolveRevision;
    box.replaceChildren(el('div', { class: 'muted small', text: '解析中…' }));
    const { ok, status, data } = await api('/api/aliases/resolve', { query: { q: query } });
    if (rev !== resolveRevision) return;
    box.replaceChildren();
    if (!ok) {
        box.appendChild(el('div', { class: `notice ${apiMissing(status) ? '' : 'notice-bad'}`, text: apiMissing(status) ? '后端暂未提供名称匹配接口（/api/aliases/resolve）' : `解析失败：${data.error || '未知错误'}` }));
        return;
    }
    const entities = Array.isArray(data.matched_entities) ? data.matched_entities : [];
    const imageCount = toNum(data.matched_image_count);
    box.appendChild(el('div', { class: 'resolve-summary' },
        el('div', { class: 'metric' }, el('span', { class: 'metric-label', text: '规范化键 norm_key' }), el('span', { class: 'metric-value mono', text: data.norm_key || '—' })),
        el('div', { class: 'metric', dataset: { tone: entities.length ? 'accent' : '' } }, el('span', { class: 'metric-label', text: '匹配 Bangumi 条目' }), el('span', { class: 'metric-value', text: fmtNum(entities.length) })),
        el('div', { class: 'metric', dataset: { tone: imageCount ? 'ok' : '' } }, el('span', { class: 'metric-label', text: '当前图库命中' }), el('span', { class: 'metric-value', text: `${fmtNum(imageCount)} 张` }))));

    const variants = Array.isArray(data.variants) ? data.variants.filter(Boolean) : [];
    if (variants.length) {
        box.appendChild(el('div', { class: 'section-mini', text: '检索变体（简繁 / 去空格 / 规范化）' }));
        box.appendChild(el('div', { class: 'resolve-variants' }, variants.slice(0, 40).map(v => el('span', { class: 'chip', text: String(v) }))));
    }

    if (entities.length) {
        box.appendChild(el('div', { class: 'section-mini', text: '匹配到的标准条目与全部别名' }));
        const list = el('div', { class: 'resolve-entities' });
        entities.slice(0, 20).forEach(ent => {
            const type = ent.alias_type || ent.type;
            const aliases = (Array.isArray(ent.aliases) ? ent.aliases : [])
                .map(a => (typeof a === 'string' ? { alias: a } : a)).filter(a => a && (a.alias || a.name));
            list.appendChild(el('div', { class: 'resolve-entity' },
                el('div', { class: 'resolve-entity-head' },
                    el('span', { class: `chip ${type === 'work' ? 'chip-violet' : 'chip-accent'}`, text: type === 'work' ? '作品' : '角色' }),
                    el('strong', { text: String(ent.original_name || '') }),
                    el('button', { type: 'button', class: 'btn btn-xs', text: '检索图片', onclick: () => jumpToSearch(ent.original_name) })),
                el('div', { class: 'resolve-aliases' },
                    aliases.slice(0, 40).map(a => el('span', { class: `chip ${a.source === 'manual' ? 'chip-ok' : ''}`, title: a.source ? `来源：${a.source === 'manual' ? '手动' : 'Bangumi'}` : null, text: String(a.alias || a.name) })),
                    aliases.length > 40 ? el('span', { class: 'chip', text: `+${aliases.length - 40}` }) : null,
                    !aliases.length ? el('span', { class: 'muted small', text: '无别名' }) : null)));
        });
        box.appendChild(list);
    } else {
        box.appendChild(el('div', { class: 'notice', text: '未匹配到 Bangumi 条目：搜索时将按原词与上述变体进行模糊匹配。可在下方“别名字典”手动添加映射。' }));
    }

    const samples = Array.isArray(data.sample_gallery_names) ? data.sample_gallery_names.filter(Boolean) : [];
    const foot = el('div', { class: 'resolve-foot' });
    if (samples.length) {
        foot.append(el('span', { class: 'muted small', text: '图库中的命中名称：' }),
            ...samples.slice(0, 12).map(n => el('button', { type: 'button', class: 'chip chip-btn', text: String(n), onclick: () => jumpToSearch(n) })));
    }
    if (imageCount) foot.appendChild(el('button', { type: 'button', class: 'btn btn-sm btn-primary', text: `在图库中查看 ${fmtNum(imageCount)} 张 →`, onclick: () => jumpToSearch(query) }));
    if (foot.childNodes.length) box.appendChild(foot);
}

// ---------------------------------------------------------------------------
// 别名字典
// ---------------------------------------------------------------------------
let aliasCurrentPage = 1;
let aliasTotalPages = 1;
let aliasPageSize = 25;
let aliasTotal = 0;
let aliasRevision = 0;

function bindAliasControls() {
    const reload = () => { aliasCurrentPage = 1; loadAliases(); };
    $('alias-prev-page')?.addEventListener('click', () => { if (aliasCurrentPage > 1) { aliasCurrentPage--; loadAliases(); } });
    $('alias-next-page')?.addEventListener('click', () => { if (aliasCurrentPage < aliasTotalPages) { aliasCurrentPage++; loadAliases(); } });
    const goPage = () => {
        let p = parseInt($('alias-page-input')?.value || '1', 10);
        if (!Number.isFinite(p) || p < 1) p = 1;
        if (p > aliasTotalPages) p = aliasTotalPages;
        aliasCurrentPage = p;
        loadAliases();
    };
    $('alias-go-page')?.addEventListener('click', goPage);
    $('alias-page-input')?.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); goPage(); } });
    ['alias-page-size', 'alias-type-filter', 'alias-source-filter'].forEach(id => $(id)?.addEventListener('change', reload));
    $('search-alias-btn')?.addEventListener('click', reload);
    $('search-alias')?.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); reload(); } });

    $('sync-check-btn')?.addEventListener('click', syncCheck);
    $('sync-start-btn')?.addEventListener('click', syncStart);
    $('sync-stop-btn')?.addEventListener('click', stopRunningTask);
    $('import-alias-btn')?.addEventListener('click', startLocalImport);
    $('stop-import-btn')?.addEventListener('click', async () => {
        if (!await showConfirm('停止导入', '确定要停止 aliases.json 导入吗？', { okText: '停止', danger: true })) return;
        await api('/api/aliases/import/stop', { method: 'POST' });
    });

    const resolveInput = $('resolve-input');
    const debounced = debounce(() => runResolve(), 450);
    resolveInput?.addEventListener('input', debounced);
    resolveInput?.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); runResolve(); } });
    $('resolve-btn')?.addEventListener('click', () => runResolve());
    document.querySelectorAll('.resolve-example').forEach(btn => btn.addEventListener('click', () => {
        if (resolveInput) resolveInput.value = btn.dataset.q || '';
        runResolve();
    }));

    $('add-alias-btn')?.addEventListener('click', () => openModal('alias-modal'));
    $('cancel-alias-btn')?.addEventListener('click', () => closeModal('alias-modal'));
    $('add-alias-form')?.addEventListener('submit', async (e) => {
        e.preventDefault();
        const form = e.currentTarget;
        const submit = form.querySelector('button[type="submit"]');
        const body = {
            alias_type: $('alias-type')?.value,
            original_name: $('alias-original')?.value?.trim(),
            alias: $('alias-name')?.value?.trim(),
        };
        if (!body.original_name || !body.alias) { showToast('请填写原名与别名', 'warning'); return; }
        setBusy(submit, true);
        const { ok, data } = await api('/api/aliases', { method: 'POST', body });
        setBusy(submit, false);
        if (ok) {
            showToast('别名已添加', 'success');
            closeModal('alias-modal');
            form.reset();
            loadAliases();
            loadSyncStatus();
        } else {
            showToast(`添加失败：${data.error || '未知错误'}`, 'error');
        }
    });
}

async function loadAliases() {
    aliasPageSize = parseInt($('alias-page-size')?.value || '25', 10);
    const rev = ++aliasRevision;
    const { ok, data } = await api('/api/aliases', {
        query: {
            search: $('search-alias')?.value?.trim() || '',
            type: $('alias-type-filter')?.value || '',
            source: $('alias-source-filter')?.value || '',
            page: aliasCurrentPage,
            page_size: aliasPageSize,
        }
    });
    if (rev !== aliasRevision) return;
    if (!ok) {
        $('alias-list').replaceChildren(el('div', { class: 'alias-empty', text: `加载别名失败：${data.error || '未知错误'}` }));
        return;
    }
    aliasTotal = toNum(data.total);
    aliasTotalPages = Math.max(1, toNum(data.total_pages, 1));
    if (aliasCurrentPage > aliasTotalPages) aliasCurrentPage = aliasTotalPages;
    renderAliases(Array.isArray(data.aliases) ? data.aliases : []);
    updateAliasPagination(data);
}

function updateAliasPagination(data = {}) {
    const input = $('alias-page-input');
    if (input) { input.value = String(aliasCurrentPage); input.max = String(aliasTotalPages); }
    setText('alias-total-pages', fmtNum(aliasTotalPages));
    $('alias-prev-page').disabled = aliasCurrentPage <= 1;
    $('alias-next-page').disabled = aliasCurrentPage >= aliasTotalPages;
    const parts = [`共 ${fmtNum(aliasTotal)} 条`];
    if (data.bangumi_count !== undefined) parts.push(`Bangumi ${fmtNum(data.bangumi_count)}`);
    if (data.manual_count !== undefined) parts.push(`手动 ${fmtNum(data.manual_count)}`);
    setText('alias-summary', parts.join(' · '));
}

function aliasSourceBadge(source) {
    const s = String(source || '').toLowerCase();
    if (s === 'bangumi') return el('span', { class: 'chip chip-pink', title: '来自 Bangumi Archive 归档', text: 'Bangumi' });
    if (s === 'manual') return el('span', { class: 'chip chip-ok', title: '手动添加 / 本地导入', text: '手动' });
    return el('span', { class: 'chip', text: s ? s : '未知来源' });
}

function renderAliases(aliases) {
    const list = $('alias-list');
    list.replaceChildren();
    if (!aliases.length) {
        list.appendChild(el('div', { class: 'alias-empty' },
            el('strong', { text: '暂无别名记录' }), el('br'),
            el('span', { class: 'muted small', text: '可同步 Bangumi 归档、导入 aliases.json 或手动添加' })));
        return;
    }
    aliases.forEach(alias => {
        const isCharacter = alias.alias_type !== 'work';
        const del = el('button', { type: 'button', class: 'btn btn-xs btn-danger-soft alias-del', text: '删除' });
        del.addEventListener('click', async () => {
            const aliasText = String(alias.alias || '');
            const originText = String(alias.original_name || '');
            if (!await showConfirm('删除别名', '确定要删除别名“' + aliasText + '”（' + originText + '）吗？', { okText: '删除', danger: true })) return;
            const { ok, data } = await api(`/api/aliases/${encodeURIComponent(String(alias.id))}`, { method: 'DELETE' });
            if (ok) { showToast('别名已删除', 'success'); loadAliases(); }
            else showToast(`删除失败：${data.error || '未知错误'}`, 'error');
        });
        list.appendChild(el('div', { class: 'alias-row' },
            el('span', { class: `chip chip-strong ${isCharacter ? 'chip-accent' : 'chip-violet'}`, text: isCharacter ? '角色' : '作品' }),
            aliasSourceBadge(alias.source),
            el('span', { class: 'alias-orig', title: '原名 / 标准名', text: String(alias.original_name || '') }),
            el('span', { class: 'alias-arrow', 'aria-hidden': 'true', text: '⇄' }),
            el('span', { class: 'alias-val', title: '别名', text: String(alias.alias || '') }),
            del));
    });
}

// ---------------------------------------------------------------------------
// 插件配置
// ---------------------------------------------------------------------------
const CONFIG_CATEGORIES = [
    {
        id: 'collection',
        name: '群聊收图与去重',
        desc: '白名单群号、最小入库尺寸、感知哈希近重复去重与重复图片提示',
        keys: ['allowed_groups', 'min_image_width', 'min_image_height', 'enable_phash_dedup', 'phash_threshold', 'duplicate_reply_probability', 'duplicate_reply_messages']
    },
    {
        id: 'ai_vision',
        name: 'AI 视觉与筛选模型',
        desc: 'VLM 识图开关（标签与描述）、LLM 工具、筛选提示词与 JEV System One 判定',
        keys: ['enable_llm_filter', 'enable_llm_content', 'enable_llm_tools', 'llm_provider_id', 'filter_prompt', 'jev_filter_enabled', 'jev_filter_api_key', 'jev_filter_api_base', 'jev_filter_model', 'jev_filter_threshold']
    },
    {
        id: 'anime_trace',
        name: 'AnimeTrace 角色识别',
        desc: '角色识别仅使用 AnimeTrace API：请求间隔、429 限流重试、熔断冷却与超时',
        keys: ['anime_trace_delay', 'anime_trace_max_retries', 'anime_trace_cooldown', 'anime_trace_timeout']
    },
    {
        id: 'bangumi_archive',
        name: 'Bangumi 归档与别名同步',
        desc: '自动同步 Bangumi Archive 角色 / 作品别名的开关、周期与归档元数据地址',
        keys: ['bangumi_sync_enabled', 'bangumi_sync_interval_hours', 'bangumi_archive_meta_url']
    },
    {
        id: 'storage_perf',
        name: '压缩与缩略图缓存',
        desc: '下载大小上限、图片压缩质量、缩略图与 API 分页',
        keys: ['max_file_size_mb', 'max_download_size_mb', 'max_image_pixels', 'max_image_dimension', 'jpeg_quality', 'thumbnail_size', 'thumbnail_cache_size', 'max_api_images']
    },
    {
        id: 'webui_security',
        name: 'WebUI 服务与访问安全',
        desc: 'WebUI 监听地址、端口、登录密码与跨域来源',
        keys: ['webui_enabled', 'webui_host', 'webui_port', 'webui_password', 'cors_origins']
    }
];

// 常见配置项的中文友好标题（同时以小字展示原始 key）
const CONFIG_LABELS = {
    allowed_groups: '白名单群号',
    min_image_width: '最小图片宽度（px）',
    min_image_height: '最小图片高度（px）',
    enable_phash_dedup: '启用感知哈希近重复去重',
    phash_threshold: '感知哈希相似阈值',
    duplicate_reply_probability: '重复图回复概率（%）',
    duplicate_reply_messages: '重复图回复语',
    enable_llm_filter: '启用 VLM 筛选（自动收图总开关）',
    enable_llm_content: '启用标签与描述生成',
    enable_llm_tools: '启用 LLM 工具调用',
    llm_provider_id: '识图 LLM Provider',
    filter_prompt: 'AI 筛选提示词',
    jev_filter_enabled: '启用 JEV System One 判定',
    jev_filter_api_key: 'JEV API Key',
    jev_filter_api_base: 'JEV API 地址',
    jev_filter_model: 'JEV 模型',
    jev_filter_threshold: 'JEV 判定阈值',
    anime_trace_delay: '请求最小间隔（秒）',
    anime_trace_max_retries: '429 限流最大重试次数',
    anime_trace_cooldown: '熔断冷却时长（秒）',
    anime_trace_timeout: '请求超时（秒）',
    bangumi_sync_enabled: '自动同步 Bangumi 归档',
    bangumi_sync_interval_hours: '自动同步周期（小时）',
    bangumi_archive_meta_url: 'Bangumi 归档元数据地址',
    max_file_size_mb: '压缩触发阈值（MB）',
    max_download_size_mb: '最大下载体积（MB）',
    max_image_pixels: '最大像素总数',
    max_image_dimension: '压缩后最大边长（px）',
    jpeg_quality: 'JPEG 压缩质量',
    thumbnail_size: '缩略图边长（px）',
    thumbnail_cache_size: '缩略图缓存数量',
    max_api_images: 'API 单次最大返回数',
    webui_enabled: '启用 WebUI',
    webui_host: 'WebUI 监听地址',
    webui_port: 'WebUI 端口',
    webui_password: 'WebUI 登录密码',
    cors_origins: 'CORS 允许来源',
};

let configSchema = null;
let originalConfig = null;
let currentConfigCategory = 'all';
let configBaseline = new Map();
let configDirtyCount = 0;

function bindConfigControls() {
    $('save-config-btn')?.addEventListener('click', async () => {
        if (!configSchema) return;
        const n = configDirtyCount;
        if (!await showConfirm('保存配置', n ? `将保存 ${n} 项修改，插件会立即应用新配置（部分设置需重启插件生效）。继续？` : '当前没有检测到修改，仍要重新保存全部配置吗？', { okText: '保存配置' })) return;
        await saveConfig();
    });
    $('reset-config-btn')?.addEventListener('click', async () => {
        if (!originalConfig || !configSchema) return;
        if (configDirtyCount && !await showConfirm('撤销修改', `将撤销 ${configDirtyCount} 项未保存的修改，恢复为当前已保存的配置。继续？`, { okText: '撤销修改', danger: true })) return;
        renderConfigForm(originalConfig, configSchema);
        showToast('已撤销未保存的修改', 'info');
    });
    $('config-search')?.addEventListener('input', debounce(applyConfigFilter, 120));
    $('config-form')?.addEventListener('input', onConfigInput);
    $('config-form')?.addEventListener('change', onConfigInput);
}

async function loadConfig() {
    const configForm = $('config-form');
    const [cfg, sch] = await Promise.all([api('/api/config'), api('/api/config/schema')]);
    if (!cfg.ok || !sch.ok) {
        configForm.replaceChildren(el('div', { class: 'notice notice-bad', text: `加载配置失败：${cfg.data.error || sch.data.error || '未知错误'}` }));
        return;
    }
    const strip = (obj) => Object.fromEntries(Object.entries(obj).filter(([k]) => !['success', 'message', 'error'].includes(k)));
    originalConfig = strip(cfg.data);
    configSchema = strip(sch.data);
    renderConfigForm(originalConfig, configSchema);
}

function configLabel(key, def) {
    return CONFIG_LABELS[key] || def?.title || def?.name || key;
}

function configInputState(key, def) {
    const input = $(`config-${key}`);
    if (!input) return null;
    if (def.type === 'bool') return input.checked ? 'true' : 'false';
    return String(input.value);
}

function createConfigItemElement(key, def, config) {
    const value = config[key] !== undefined ? config[key] : def.default;
    const label = configLabel(key, def);
    const description = def.description || def.hint || '';
    const isWide = key === 'filter_prompt' || def.type === 'text' || def.type === 'object' || key === 'duplicate_reply_messages';
    const item = el('div', { class: `config-item${isWide ? ' is-wide' : ''}`, dataset: { key, search: `${key} ${label} ${description}`.toLowerCase() } });
    const titleRow = el('div', { class: 'config-item-title' },
        el('span', { class: 'config-item-name', text: label }),
        label !== key ? el('span', { class: 'config-item-key', text: key }) : null,
        el('span', { class: 'config-item-dirty hidden', text: '● 已修改' }));

    if (def.type === 'bool') {
        const input = el('input', { type: 'checkbox', id: `config-${key}`, role: 'switch' });
        input.checked = Boolean(value);
        item.appendChild(el('label', { class: 'config-bool', htmlFor: `config-${key}` },
            el('span', { class: 'switch' }, input, el('span', { class: 'switch-track', 'aria-hidden': 'true' })),
            el('span', {}, titleRow, description ? el('p', { class: 'config-item-help', text: description }) : null)));
        return item;
    }

    let input;
    if (Array.isArray(def.options) && def.options.length) {
        input = el('select', { class: 'input', id: `config-${key}` },
            def.options.map(opt => el('option', { value: String(opt), text: String(opt) })));
        input.value = value === undefined || value === null ? '' : String(value);
    } else if (isWide && def.type !== 'list') {
        input = el('textarea', { class: 'input', id: `config-${key}`, rows: def.type === 'object' ? 6 : 5 });
        input.value = def.type === 'object' ? JSON.stringify(value ?? {}, null, 2) : (value === undefined || value === null ? '' : String(value));
    } else {
        const secret = key === 'webui_password' || /api_key|secret|token/i.test(key);
        input = el('input', { class: 'input', id: `config-${key}`, type: secret ? 'password' : (def.type === 'int' || def.type === 'float' ? 'number' : 'text'), autocomplete: secret ? 'new-password' : 'off' });
        if (def.type === 'float') input.step = 'any';
        if (key === 'webui_password') {
            input.value = '';
            input.placeholder = config.webui_password_set ? '留空表示不修改密码' : '请输入至少 8 位的非默认密码';
        } else if (def.type === 'list') {
            input.value = Array.isArray(value) ? value.join(',') : '';
            input.placeholder = '多个值用英文逗号分隔';
        } else {
            input.value = value === undefined || value === null ? '' : String(value);
        }
        if (secret) {
            const reveal = el('button', { type: 'button', class: 'reveal-btn', text: '显示' });
            reveal.addEventListener('click', () => {
                const show = input.type === 'password';
                input.type = show ? 'text' : 'password';
                reveal.textContent = show ? '隐藏' : '显示';
            });
            input = el('div', { class: 'input-with-toggle' }, input, reveal);
        }
    }
    item.append(el('label', { htmlFor: `config-${key}` }, titleRow),
        description ? el('p', { class: 'config-item-help', text: description }) : null,
        input);
    return item;
}

function renderConfigForm(config, schema) {
    const configForm = $('config-form');
    const categoryNav = $('config-category-nav');
    if (!configForm) return;
    configForm.replaceChildren();

    const assigned = new Set();
    const groups = CONFIG_CATEGORIES.map(cat => {
        const matchedKeys = cat.keys.filter(k => Object.prototype.hasOwnProperty.call(schema, k));
        matchedKeys.forEach(k => assigned.add(k));
        return { ...cat, matchedKeys };
    }).filter(g => g.matchedKeys.length > 0);
    const remaining = Object.keys(schema).filter(k => !assigned.has(k));
    if (remaining.length) groups.push({ id: 'other', name: '其他扩展配置', desc: '未归类的插件参数', matchedKeys: remaining });
    if (currentConfigCategory !== 'all' && !groups.some(g => g.id === currentConfigCategory)) currentConfigCategory = 'all';

    groups.forEach(group => {
        const grid = el('div', { class: 'config-group-grid' }, group.matchedKeys.map(key => createConfigItemElement(key, schema[key], config)));
        configForm.appendChild(el('section', { class: 'config-group-section', dataset: { categoryId: group.id } },
            el('div', { class: 'config-group-header' },
                el('div', {}, el('h3', { class: 'config-group-title', text: group.name }), el('p', { class: 'config-group-desc', text: group.desc })),
                el('span', { class: 'config-cat-count', text: `${group.matchedKeys.length} 项` })),
            grid));
    });
    configForm.appendChild(el('div', { id: 'config-no-result', class: 'config-no-result hidden', text: '没有匹配的配置项' }));

    if (categoryNav) {
        categoryNav.replaceChildren(el('div', { class: 'config-cat-heading', text: '配置分类' }));
        [{ id: 'all', name: '全部配置', matchedKeys: Object.keys(schema) }, ...groups].forEach(cat => {
            const btn = el('button', { type: 'button', class: `config-cat-btn${currentConfigCategory === cat.id ? ' active' : ''}`, dataset: { catId: cat.id } },
                el('span', { text: cat.name }),
                el('span', { class: 'cat-dirty hidden', 'aria-hidden': 'true' }),
                el('span', { class: 'config-cat-count', text: String(cat.matchedKeys.length) }));
            btn.addEventListener('click', () => {
                currentConfigCategory = cat.id;
                categoryNav.querySelectorAll('.config-cat-btn').forEach(b => b.classList.toggle('active', b.dataset.catId === cat.id));
                applyConfigFilter();
                if (window.innerWidth > 820) window.scrollTo({ top: 0, behavior: 'smooth' });
            });
            categoryNav.appendChild(btn);
        });
    }

    configBaseline = new Map();
    Object.entries(schema).forEach(([key, def]) => configBaseline.set(key, configInputState(key, def)));
    recomputeConfigDirty();
    applyConfigFilter();
}

function applyConfigFilter() {
    const q = ($('config-search')?.value || '').trim().toLowerCase();
    let visibleTotal = 0;
    document.querySelectorAll('#config-form .config-group-section').forEach(sec => {
        const catOk = currentConfigCategory === 'all' || sec.dataset.categoryId === currentConfigCategory;
        let visible = 0;
        sec.querySelectorAll('.config-item').forEach(item => {
            const show = catOk && (!q || item.dataset.search.includes(q));
            item.classList.toggle('hidden', !show);
            if (show) visible++;
        });
        sec.classList.toggle('hidden', visible === 0);
        visibleTotal += visible;
    });
    $('config-no-result')?.classList.toggle('hidden', visibleTotal > 0);
}

function onConfigInput(e) {
    const item = e.target.closest?.('.config-item');
    if (!item) return;
    recomputeConfigDirty();
}

function recomputeConfigDirty() {
    if (!configSchema) return;
    let count = 0;
    const dirtyCats = new Set();
    Object.entries(configSchema).forEach(([key, def]) => {
        const input = $(`config-${key}`);
        if (!input) return;
        const current = configInputState(key, def);
        const dirty = key === 'webui_password' ? current !== '' : current !== configBaseline.get(key);
        const item = input.closest('.config-item');
        item?.classList.toggle('is-dirty', dirty);
        item?.querySelector('.config-item-dirty')?.classList.toggle('hidden', !dirty);
        if (dirty) {
            count++;
            const cat = item?.closest('.config-group-section')?.dataset.categoryId;
            if (cat) dirtyCats.add(cat);
        }
    });
    configDirtyCount = count;
    const ind = $('config-dirty-indicator');
    if (ind) {
        ind.classList.toggle('hidden', count === 0);
        ind.textContent = `● ${count} 项未保存`;
    }
    $('nav-badge-config')?.classList.toggle('hidden', count === 0);
    document.querySelectorAll('#config-category-nav .config-cat-btn').forEach(b => {
        const on = b.dataset.catId === 'all' ? count > 0 : dirtyCats.has(b.dataset.catId);
        b.querySelector('.cat-dirty')?.classList.toggle('hidden', !on);
    });
}

async function saveConfig() {
    if (!configSchema) return;
    const newConfig = {};
    for (const [key, def] of Object.entries(configSchema)) {
        const input = $(`config-${key}`);
        if (!input) continue;
        if (key === 'webui_password' && input.value === '') continue;
        const label = configLabel(key, def);
        if (def.type === 'bool') {
            newConfig[key] = input.checked;
        } else if (def.type === 'int' || def.type === 'float') {
            const number = Number(input.value);
            const valid = input.value.trim() !== '' && Number.isFinite(number) && (def.type === 'float' || Number.isInteger(number));
            if (!valid) { showToast(`“${label}”必须是${def.type === 'int' ? '整数' : '数字'}`, 'error'); input.focus(); return; }
            newConfig[key] = number;
        } else if (def.type === 'list') {
            const listStr = input.value.trim();
            newConfig[key] = listStr ? listStr.split(',').map(s => s.trim()).filter(Boolean) : [];
        } else if (def.type === 'object') {
            try { newConfig[key] = JSON.parse(input.value || '{}'); }
            catch (_) { showToast(`“${label}”不是合法的 JSON`, 'error'); input.focus(); return; }
        } else {
            newConfig[key] = input.value;
        }
    }
    const btn = $('save-config-btn');
    setBusy(btn, true);
    const { ok, data } = await api('/api/config', { method: 'PUT', body: newConfig });
    setBusy(btn, false);
    if (!ok) { showToast(`保存失败：${data.error || '未知错误'}`, 'error'); return; }
    const passwordChanged = Object.prototype.hasOwnProperty.call(newConfig, 'webui_password');
    showToast(data.message || '配置已保存并应用', 'success');
    if (passwordChanged) {
        showToast('WebUI 密码已修改，请使用新密码重新登录', 'warning', { duration: 6000 });
        configDirtyCount = 0;
        setTimeout(() => checkAuth(), 800);
        return;
    }
    await loadConfig();
    refreshAnimeTraceStats();
}

// ---------------------------------------------------------------------------
// 实时日志
// ---------------------------------------------------------------------------
const MAX_LOG_LINES = 1000;
let logBuffer = [];
let logCursor = 0;
let logPollTimer = null;
let logPaused = false;
let logPendingWhilePaused = 0;
let logLevelFilter = 'all';
let logKeyword = '';
let logLoading = false;

function detectLogLevel(line) {
    const m = /(?:\[|\|\s*)(INFO|WARN|WARNING|ERRO|ERROR|CRIT|CRITICAL|DEBU|DEBUG|TRACE)(?:\]|\s*\|)/i.exec(line);
    if (!m) return 'info';
    const t = m[1].toUpperCase();
    if (t.startsWith('WARN')) return 'warn';
    if (t.startsWith('ERR') || t.startsWith('CRIT')) return 'error';
    if (t.startsWith('DEB') || t === 'TRACE') return 'debug';
    return 'info';
}

function logMatches(entry) {
    if (logLevelFilter !== 'all' && entry.level !== logLevelFilter) return false;
    if (logKeyword && !entry.lower.includes(logKeyword)) return false;
    return true;
}

function buildLogLine(entry) {
    const node = el('div', { class: `log-line lv-${entry.level}` });
    if (!logKeyword) {
        node.textContent = entry.line;
        return node;
    }
    const text = entry.line;
    const lower = entry.lower;
    let pos = 0;
    let idx = lower.indexOf(logKeyword, pos);
    while (idx !== -1) {
        if (idx > pos) node.appendChild(document.createTextNode(text.slice(pos, idx)));
        node.appendChild(el('mark', { text: text.slice(idx, idx + logKeyword.length) }));
        pos = idx + logKeyword.length;
        idx = lower.indexOf(logKeyword, pos);
    }
    if (pos < text.length) node.appendChild(document.createTextNode(text.slice(pos)));
    return node;
}

function renderLogs() {
    const output = $('log-output');
    if (!output) return;
    const visible = logBuffer.filter(logMatches);
    output.replaceChildren();
    if (!visible.length) {
        output.appendChild(el('div', { class: 'log-empty', text: logBuffer.length ? '没有符合过滤条件的日志' : '暂无日志，等待新日志写入…' }));
    } else {
        const frag = document.createDocumentFragment();
        visible.forEach(entry => frag.appendChild(buildLogLine(entry)));
        output.appendChild(frag);
    }
    updateLogCount(visible.length);
    if ($('log-auto-scroll')?.checked) scrollLogsToBottom();
}

function appendLogEntries(entries) {
    const output = $('log-output');
    if (!output || !entries.length) return;
    output.querySelector('.log-empty')?.remove();
    const frag = document.createDocumentFragment();
    entries.filter(logMatches).forEach(entry => frag.appendChild(buildLogLine(entry)));
    output.appendChild(frag);
    while (output.childElementCount > MAX_LOG_LINES) output.firstElementChild.remove();
    updateLogCount();
    if ($('log-auto-scroll')?.checked) scrollLogsToBottom();
}

function updateLogCount(visibleCount) {
    const visible = visibleCount ?? $('log-output')?.querySelectorAll('.log-line').length ?? 0;
    const filtered = logLevelFilter !== 'all' || logKeyword;
    let text = filtered ? `显示 ${visible} / ${logBuffer.length} 行` : `${logBuffer.length} 行`;
    if (logPaused && logPendingWhilePaused) text += ` · 暂停中，缓冲 ${logPendingWhilePaused} 行`;
    setText('log-count', text);
}

function scrollLogsToBottom() {
    const output = $('log-output');
    if (output) output.scrollTop = output.scrollHeight;
}

async function loadLogs(reset = false) {
    if (logLoading) return;
    logLoading = true;
    try {
        if (reset) { logCursor = 0; logBuffer = []; }
        const query = { limit: reset ? 500 : 300 };
        if (logCursor > 0) query.since = logCursor;
        const { ok, data } = await api('/api/logs', { query });
        if (!ok) return;
        const logs = Array.isArray(data.logs) ? data.logs : [];
        const entries = logs.map(item => {
            const line = String(item.line ?? '');
            return { seq: item.seq, line, lower: line.toLowerCase(), level: detectLogLevel(line) };
        });
        logCursor = data.next || logCursor;
        if (entries.length) {
            logBuffer = logBuffer.concat(entries);
            if (logBuffer.length > MAX_LOG_LINES) logBuffer = logBuffer.slice(-MAX_LOG_LINES);
        }
        if (reset) renderLogs();
        else if (logPaused) { logPendingWhilePaused += entries.length; updateLogCount(); }
        else appendLogEntries(entries);
    } finally {
        logLoading = false;
    }
}

function startLogPolling(reset = false) {
    stopLogPolling();
    if (!reset && logBuffer.length) renderLogs();
    loadLogs(reset);
    logPollTimer = setInterval(() => { if (!document.hidden) loadLogs(false); }, 2000);
}

function stopLogPolling() {
    if (logPollTimer) {
        clearInterval(logPollTimer);
        logPollTimer = null;
    }
}

function bindLogControls() {
    document.querySelectorAll('#log-level-seg .seg-btn').forEach(btn => {
        btn.addEventListener('click', () => {
            logLevelFilter = btn.dataset.level || 'all';
            document.querySelectorAll('#log-level-seg .seg-btn').forEach(b => b.classList.toggle('active', b === btn));
            renderLogs();
        });
    });
    $('log-keyword')?.addEventListener('input', debounce((e) => {
        logKeyword = String(e.target.value || '').trim().toLowerCase();
        renderLogs();
    }, 160));
    $('log-pause-btn')?.addEventListener('click', (e) => {
        logPaused = !logPaused;
        const btn = e.currentTarget;
        btn.textContent = logPaused ? '▶ 继续' : '⏸ 暂停';
        btn.setAttribute('aria-pressed', logPaused ? 'true' : 'false');
        btn.classList.toggle('btn-accent-soft', logPaused);
        $('log-live-dot')?.classList.toggle('is-paused', logPaused);
        if (!logPaused) {
            logPendingWhilePaused = 0;
            renderLogs();
        } else {
            updateLogCount();
        }
    });
    $('log-auto-scroll')?.addEventListener('change', (e) => { if (e.target.checked) scrollLogsToBottom(); });
    $('log-clear-btn')?.addEventListener('click', () => {
        logBuffer = [];
        logPendingWhilePaused = 0;
        renderLogs();
        showToast('已清空日志视图（仅清空页面显示，不影响服务端日志）', 'info', { duration: 2200 });
    });
    $('log-output')?.addEventListener('scroll', debounce(() => {
        const out = $('log-output');
        const atBottom = out.scrollHeight - out.scrollTop - out.clientHeight < 24;
        const auto = $('log-auto-scroll');
        if (auto && auto.checked !== atBottom && logBuffer.length) auto.checked = atBottom;
    }, 120));
}

// ---------------------------------------------------------------------------
// 导入图片
// ---------------------------------------------------------------------------
let selectedFiles = [];

function resetImportSelection() {
    selectedFiles = [];
    const fileList = $('file-list');
    if (fileList) { fileList.replaceChildren(); fileList.classList.add('hidden'); }
    const fileInput = $('file-input');
    if (fileInput) fileInput.value = '';
}

function renderFileList() {
    const fileList = $('file-list');
    if (!fileList) return;
    fileList.replaceChildren();
    fileList.classList.toggle('hidden', selectedFiles.length === 0);
    selectedFiles.forEach((file, index) => {
        fileList.appendChild(el('div', { class: 'file-row' },
            el('span', { title: file.name, text: `${file.name} · ${fmtBytes(file.size)}` }),
            el('button', { type: 'button', class: 'btn btn-xs btn-danger-soft', text: '移除', onclick: () => {
                selectedFiles.splice(index, 1);
                renderFileList();
            } })));
    });
    const start = $('start-import-btn');
    if (start) start.textContent = selectedFiles.length ? `开始导入（${selectedFiles.length} 张）` : '开始导入';
}

function bindImportControls() {
    const dropZone = $('drop-zone');
    const fileInput = $('file-input');
    $('import-btn')?.addEventListener('click', () => openModal('import-modal'));
    $('cancel-import-btn')?.addEventListener('click', () => closeModal('import-modal'));
    dropZone?.addEventListener('click', () => fileInput?.click());
    dropZone?.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); fileInput?.click(); } });
    dropZone?.addEventListener('dragover', (e) => { e.preventDefault(); dropZone.classList.add('is-over'); });
    dropZone?.addEventListener('dragleave', () => dropZone.classList.remove('is-over'));
    dropZone?.addEventListener('drop', (e) => {
        e.preventDefault();
        dropZone.classList.remove('is-over');
        selectedFiles = selectedFiles.concat(Array.from(e.dataTransfer.files).filter(f => f.type.startsWith('image/')));
        renderFileList();
    });
    fileInput?.addEventListener('change', (e) => {
        selectedFiles = selectedFiles.concat(Array.from(e.target.files || []));
        e.target.value = '';
        renderFileList();
    });

    $('start-import-btn')?.addEventListener('click', async (e) => {
        const btn = e.currentTarget;
        if (!selectedFiles.length) { showToast('请选择要导入的图片', 'warning'); return; }
        setBusy(btn, true);
        const files = selectedFiles.slice();
        const progress = showToast(`上传中 0 / ${files.length}`, 'info', { persistent: true });
        let successCount = 0;
        let failCount = 0;
        const errors = [];
        for (const file of files) {
            const formData = new FormData();
            formData.append('file', file);
            try {
                const response = await fetch(`${API_BASE}/api/images/upload`, { method: 'POST', body: formData });
                const data = await response.json().catch(() => ({}));
                if (response.status === 401) { handleSessionExpired(); break; }
                if (data.success) successCount++;
                else { failCount++; if (data.error) errors.push(`${file.name}：${data.error}`); }
            } catch (_) {
                failCount++;
            }
            progress.update(`上传中 ${successCount + failCount} / ${files.length}`);
        }
        progress.close();
        setBusy(btn, false);
        closeModal('import-modal');
        if (failCount === 0) showToast(`成功导入 ${successCount} 张图片`, 'success');
        else showToast(`导入完成：${successCount} 成功，${failCount} 失败${errors.length ? `（${errors.slice(0, 2).join('；')}）` : ''}`, 'warning', { duration: 7000 });
        refreshMonitorFacts();
        if (activeTab === 'images') loadImages(); else imagesStale = true;
    });
}
