if (window.Chart?.defaults?.font) {
  window.Chart.defaults.font.family = "'Prompt', -apple-system, BlinkMacSystemFont, sans-serif";
}

const state = {
  user: null,
  currentPage: 'dashboard',
  dashRange: '1h',
  autoRefreshTimer: null,
  trafficChart: null,
  modelsChart: null,
  tokensChart: null,
  dashData: null,
  tokenMonitorData: null,
  nodes: [],
  keys: [],
  chatThreads: [],
  activeChatId: null,
  chatTarget: 'auto',
  chatTemp: 0.7,
  chatSystem: '',
  chatSending: false,
  snippetLang: 'curl',
  logDebounce: null,
};

const ICONS = {
  moon: `<svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.79A9 9 0 1 1 11.21 3a7 7 0 0 0 9.79 9.79Z"/></svg>`,
  sun: `<svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M4.93 19.07l1.41-1.41M17.66 6.34l1.41-1.41"/></svg>`,
};

const PAGE_TITLES = {
  dashboard: 'Monitor Dashboard',
  chat: 'AI Chatbot',
  nodes: 'Compute & Providers',
  vast: 'Vast.ai & Drama 4K',
  keys: 'API Keys & Quota',
  settings: 'Settings & Admin',
  guide: 'คู่มือการใช้งาน',
};

function $(id) { return document.getElementById(id); }

function esc(str) {
  if (str === null || str === undefined) return '';
  return String(str).replace(/[&<>"']/g, m => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[m]));
}

// Dynamic Island Toast
function toast(msg, type = 'info') {
  const el = document.createElement('div');
  el.className = `island-toast ${type}`;
  el.innerHTML = `<span class="island-dot"></span><span>${esc(msg)}</span>`;
  $('toast-container').appendChild(el);
  setTimeout(() => {
    el.style.opacity = '0';
    el.style.transform = 'translateY(-10px) scale(0.95)';
    el.style.transition = 'all 0.22s ease';
    setTimeout(() => el.remove(), 240);
  }, 3600);
}

async function copyText(text, msg = 'คัดลอกแล้ว') {
  try {
    await navigator.clipboard.writeText(text ?? '');
    toast(msg, 'success');
  } catch {
    const ta = document.createElement('textarea');
    ta.value = text ?? '';
    document.body.appendChild(ta);
    ta.select();
    document.execCommand('copy');
    ta.remove();
    toast(msg, 'success');
  }
}

async function api(path, opts = {}) {
  const isFormData = opts.body instanceof FormData;
  const headers = { 'X-Requested-With': 'XMLHttpRequest', ...(opts.headers || {}) };
  if (!isFormData && !headers['Content-Type']) headers['Content-Type'] = 'application/json';
  const res = await fetch(path, { credentials: 'same-origin', ...opts, headers });
  const ct = res.headers.get('content-type') || '';
  const data = ct.includes('application/json') ? await res.json() : await res.text();
  if (!res.ok) {
    if (res.status === 401 && !path.startsWith('/api/auth/')) showAuth();
    const errMsg = (data && data.detail) ? data.detail : (typeof data === 'string' ? data : 'เกิดข้อผิดพลาด');
    const err = new Error(errMsg);
    err.status = res.status;
    throw err;
  }
  return data;
}

function formatUptime(sec) {
  const s = Number(sec || 0);
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  if (d > 0) return `${d}d ${h}h`;
  if (h > 0) return `${h}h ${m}m`;
  return `${m}m`;
}

// ==================== Theme & Modals ====================
function getThemePalette() {
  const isLight = (document.documentElement.getAttribute('data-theme') || 'dark') === 'light';
  return {
    text: isLight ? '#77746E' : '#8C8A85',
    grid: isLight ? 'rgba(31,30,28,0.06)' : 'rgba(255,255,255,0.06)',
    tooltipBg: isLight ? '#1F1E1C' : '#ECEBE8',
    tooltipText: isLight ? '#F6F5F2' : '#121212',
    blue: isLight ? '#3E5C82' : '#8EA6C6',
    green: isLight ? '#3F7A58' : '#7FB596',
    amber: isLight ? '#9A6A22' : '#D2A866',
    red: isLight ? '#A8453E' : '#D9837C',
    purple: isLight ? '#6B5B95' : '#A99BC9',
    blueFill: isLight ? 'rgba(62,92,130,0.10)' : 'rgba(142,166,198,0.12)',
  };
}

function applyThemeUI(theme) {
  document.documentElement.setAttribute('data-theme', theme);
  const meta = $('meta-theme-color');
  if (meta) meta.setAttribute('content', theme === 'dark' ? '#121212' : '#F6F5F2');
  const ico = theme === 'dark' ? ICONS.sun : ICONS.moon;
  ['theme-toggle-btn', 'auth-theme-toggle'].forEach(id => {
    const b = $(id);
    if (b) b.innerHTML = ico;
  });
  if (state.dashData) renderDashboardCharts(state.dashData);
  if (state.tokenMonitorData) renderTokenMonitorChart(state.tokenMonitorData);
}

function toggleTheme() {
  const cur = document.documentElement.getAttribute('data-theme') || 'dark';
  const next = cur === 'dark' ? 'light' : 'dark';
  localStorage.setItem('aigw_theme', next);
  applyThemeUI(next);
}

function toggleSidebar(open) {
  $('sidebar').classList.toggle('open', open);
  $('sidebar-backdrop').classList.toggle('hidden', !open);
}

function openModal(title, html, wide = false) {
  $('modal-title').textContent = title;
  $('modal-body').innerHTML = html;
  const box = $('modal-overlay').querySelector('.modal');
  if (box) box.classList.toggle('modal-wide', Boolean(wide));
  $('modal-overlay').classList.remove('hidden');
}

function formatFileSize(bytes) {
  const b = Number(bytes || 0);
  if (b < 1024) return `${b} B`;
  if (b < 1048576) return `${(b / 1024).toFixed(1)} KB`;
  return `${(b / 1048576).toFixed(1)} MB`;
}

function buildColabAuthUrl(node) {
  let url = (node?.colab_notebook_url || '').trim() || 'https://colab.research.google.com/';
  const email = (node?.google_account || '').trim();
  if (email && !url.includes('authuser=')) {
    url += (url.includes('?') ? '&' : '?') + `authuser=${encodeURIComponent(email)}`;
  }
  return url;
}

function downloadColabNotebook(id) {
  window.open(`/api/nodes/${id}/colab-notebook`, '_blank');
}

function closeModal() { $('modal-overlay').classList.add('hidden'); }

function openDrawer(title, html) {
  $('drawer-title').textContent = title;
  $('drawer-body').innerHTML = html;
  $('drawer-overlay').classList.remove('hidden');
}

function closeDrawer() { $('drawer-overlay').classList.add('hidden'); }

// ==================== Auth ====================
function switchAuthTab(tab) {
  $('tab-login').classList.toggle('active', tab === 'login');
  $('tab-register').classList.toggle('active', tab === 'register');
  $('login-form').classList.toggle('hidden', tab !== 'login');
  $('register-form').classList.toggle('hidden', tab !== 'register');
}

function showAuth() {
  stopAutoRefresh();
  $('app-shell').classList.add('hidden');
  $('auth-view').classList.remove('hidden');
}

async function handleLogin(e) {
  e.preventDefault();
  const btn = $('login-btn');
  btn.disabled = true;
  try {
    const res = await api('/api/auth/login', {
      method: 'POST',
      body: JSON.stringify({ username: $('login-username').value.trim(), password: $('login-password').value }),
    });
    state.user = res.user;
    toast(`ยินดีต้อนรับ ${res.user.username}`, 'success');
    await bootApp();
  } catch (err) { toast(err.message, 'error'); }
  finally { btn.disabled = false; }
}

async function handleRegister(e) {
  e.preventDefault();
  const btn = $('reg-btn');
  btn.disabled = true;
  try {
    const res = await api('/api/auth/register', {
      method: 'POST',
      body: JSON.stringify({
        username: $('reg-username').value.trim(),
        full_name: $('reg-fullname').value.trim(),
        email: $('reg-email').value.trim(),
        password: $('reg-password').value,
      }),
    });
    toast(res.message || 'สมัครสมาชิกสำเร็จ', 'success');
    $('register-form').reset();
    switchAuthTab('login');
  } catch (err) { toast(err.message, 'error'); }
  finally { btn.disabled = false; }
}

async function handleLogout() {
  await api('/api/auth/logout', { method: 'POST' }).catch(() => {});
  state.user = null;
  showAuth();
  toast('ออกจากระบบแล้ว', 'info');
}

function openPasswordModal() {
  openModal('เปลี่ยนรหัสผ่าน', `
    <form onsubmit="submitChangePassword(event)" class="form-stack">
      <div class="field"><label>รหัสผ่านเดิม</label><input type="password" id="cp-old" required /></div>
      <div class="field"><label>รหัสผ่านใหม่ (อย่างน้อย 8 ตัว)</label><input type="password" id="cp-new" required minlength="8" /></div>
      <button type="submit" class="btn btn-primary btn-pill">บันทึกรหัสผ่านใหม่</button>
    </form>
  `);
}

async function submitChangePassword(e) {
  e.preventDefault();
  try {
    await api('/api/auth/change-password', {
      method: 'POST',
      body: JSON.stringify({ current_password: $('cp-old').value, new_password: $('cp-new').value }),
    });
    toast('เปลี่ยนรหัสผ่านสำเร็จ', 'success');
    closeModal();
  } catch (err) { toast(err.message, 'error'); }
}

// ==================== Boot & Navigation ====================
const VALID_PAGES = ['dashboard', 'chat', 'nodes', 'vast', 'keys', 'settings', 'guide'];

function resolveInitialPage() {
  const fromHash = (window.location.hash || '').replace(/^#\/?/, '').split('?')[0].trim().toLowerCase();
  if (VALID_PAGES.includes(fromHash)) return fromHash;
  try {
    const saved = (localStorage.getItem('gw_active_page') || '').trim().toLowerCase();
    if (VALID_PAGES.includes(saved)) return saved;
  } catch (_) {}
  return 'dashboard';
}

window.addEventListener('hashchange', () => {
  if (!state.user) return;
  const target = (window.location.hash || '').replace(/^#\/?/, '').split('?')[0].trim().toLowerCase();
  if (VALID_PAGES.includes(target) && target !== state.currentPage) {
    navigate(target, { fromHash: true });
  }
});

async function bootApp() {
  $('auth-view').classList.add('hidden');
  $('app-shell').classList.remove('hidden');
  $('sidebar-username').textContent = state.user.full_name || state.user.username;
  $('sidebar-role').textContent = state.user.role;
  $('sidebar-avatar').textContent = (state.user.username || 'U')[0];

  const isAdmin = state.user.role === 'admin';
  document.querySelectorAll('.admin-only').forEach(el => el.classList.toggle('hidden', !isAdmin));
  renderCodeSnippet();
  navigate(resolveInitialPage());
}

function navigate(page, opts = {}) {
  const safePage = VALID_PAGES.includes(page) ? page : 'dashboard';
  state.currentPage = safePage;
  try { localStorage.setItem('gw_active_page', safePage); } catch (_) {}
  if (!opts.fromHash && window.location.hash !== `#${safePage}`) {
    try { history.replaceState(null, '', `#${safePage}`); } catch (_) {}
  }
  toggleSidebar(false);
  document.querySelectorAll('.page').forEach(p => p.classList.add('hidden'));
  $(`page-${safePage}`).classList.remove('hidden');
  document.querySelectorAll('.nav-item, .bnav-item').forEach(b => b.classList.toggle('active', b.dataset.page === safePage));
  if ($('topbar-page-title')) $('topbar-page-title').textContent = PAGE_TITLES[safePage] || safePage;

  if (safePage === 'dashboard') {
    refreshDashboard(false);
    startAutoRefresh();
  } else {
    stopAutoRefresh();
    if (safePage === 'chat') { initChatThreads(); loadPlaygroundModels(false); }
    if (safePage === 'nodes') loadNodesPage();
    if (safePage === 'vast') loadVastPage();
    if (safePage === 'keys') { loadKeysPage(); renderCodeSnippet(); }
    if (safePage === 'settings') loadSettingsPage();
  }
}

// ==================== 1. Monitor Dashboard & App Monitor ====================
function startAutoRefresh() {
  stopAutoRefresh();
  if ($('dash-auto-toggle')?.checked) {
    state.autoRefreshTimer = setInterval(() => {
      if (state.currentPage === 'dashboard') refreshDashboard(false);
    }, 10000);
  }
}

function stopAutoRefresh() {
  if (state.autoRefreshTimer) { clearInterval(state.autoRefreshTimer); state.autoRefreshTimer = null; }
}

function toggleAutoRefresh() {
  if ($('dash-auto-toggle').checked) startAutoRefresh();
  else stopAutoRefresh();
}

function setDashRange(range) {
  state.dashRange = range;
  document.querySelectorAll('[data-range]').forEach(b => b.classList.toggle('active', b.dataset.range === range));
  if ($('chart-range-badge')) $('chart-range-badge').textContent = range;
  loadDashboardSummary();
}

async function refreshDashboard(showToast = false) {
  await Promise.all([loadDashboardSummary(), loadAppMonitor(), loadTokenMonitor(), loadLogs()]);
  if (showToast) toast('อัปเดตข้อมูล Dashboard แล้ว', 'success');
}

// ==================== Local vs Colab Token Limit Monitor (v3) ====================
async function loadTokenMonitor() {
  try {
    const d = await api('/api/tokens/monitor');
    state.tokenMonitorData = d;
    const loc = d.local || { used_today: 0, limit_today: 500000, percent: 0, used_30d: 0, requests_today: 0, nodes: [] };
    const col = d.colab || { used_today: 0, limit_today: 500000, percent: 0, used_30d: 0, requests_today: 0, nodes: [] };

    if ($('token-split-cards')) {
      $('token-split-cards').innerHTML = `
        <div class="token-quota-card">
          <div class="row-gap" style="justify-content:space-between;">
            <strong>Local PC / Ollama Tokens</strong>
            <span class="badge badge-info tabular">${Number(loc.percent || 0).toFixed(1)}%</span>
          </div>
          ${renderProgressRow('วันนี้ (Today)', `${Number(loc.used_today || 0).toLocaleString()} / ${Number(loc.limit_today || 0).toLocaleString()}`, loc.percent || 0)}
          <div class="muted small tabular">30 วันล่าสุด: ${Number(loc.used_30d || 0).toLocaleString()} tokens • ${Number(loc.requests_today || 0).toLocaleString()} reqs วันนี้</div>
        </div>
        <div class="token-quota-card">
          <div class="row-gap" style="justify-content:space-between;">
            <strong>Google Colab GPU Tokens</strong>
            <span class="badge badge-warn tabular">${Number(col.percent || 0).toFixed(1)}%</span>
          </div>
          ${renderProgressRow('วันนี้ (Today)', `${Number(col.used_today || 0).toLocaleString()} / ${Number(col.limit_today || 0).toLocaleString()}`, col.percent || 0)}
          <div class="muted small tabular">30 วันล่าสุด: ${Number(col.used_30d || 0).toLocaleString()} tokens • ${Number(col.requests_today || 0).toLocaleString()} reqs วันนี้</div>
        </div>
      `;
    }

    renderTokenMonitorChart(d);

    const tbody = $('token-breakdown-body');
    if (tbody) {
      const rows = [];
      (loc.nodes || []).forEach(n => rows.push({
        label: n.node_name, sub: 'Local Node', kind: 'Local', used: n.used_today || 0, limit: n.daily_token_limit || 500000, pct: n.percent || 0,
        action: state.user?.role === 'admin' ? `<button class="btn btn-ghost btn-pill btn-xs" onclick="quickEditNodeLimit(${n.id}, ${n.daily_token_limit || 500000})">ปรับ Limit</button>` : '-',
      }));
      (col.nodes || []).forEach(n => rows.push({
        label: n.node_name, sub: n.google_account || n.runtime_tier || 'Colab', kind: 'Colab', used: n.used_today || 0, limit: n.daily_token_limit || 500000, pct: n.percent || 0,
        action: state.user?.role === 'admin' ? `<button class="btn btn-ghost btn-pill btn-xs" onclick="quickEditNodeLimit(${n.id}, ${n.daily_token_limit || 500000})">ปรับ Limit</button>` : '-',
      }));
      (d.api_keys || []).forEach(k => rows.push({
        label: `${k.name} (${k.key_prefix}...)`, sub: `Route: ${k.target_preference || 'auto'}`, kind: 'API Key', used: k.tokens_today || 0, limit: k.daily_token_limit || 200000,
        pct: k.daily_token_limit ? Math.min(100, ((k.tokens_today || 0) / k.daily_token_limit) * 100) : 0,
        action: `<button class="btn btn-ghost btn-pill btn-xs" onclick="quickEditKeyLimit(${k.id}, ${k.daily_token_limit || 200000})">ปรับ Limit</button>`,
      }));
      tbody.innerHTML = rows.map(r => `
        <tr>
          <td><strong>${esc(r.label)}</strong><div class="muted small">${esc(r.sub)}</div></td>
          <td><span class="badge ${r.kind === 'Local' ? 'badge-info' : r.kind === 'Colab' ? 'badge-warn' : 'badge-muted'}">${r.kind}</span></td>
          <td class="mono tabular">${Number(r.used).toLocaleString()}</td>
          <td class="mono tabular">${Number(r.limit).toLocaleString()}</td>
          <td style="min-width:110px;">${renderProgressRow('', `${Number(r.pct).toFixed(1)}%`, r.pct)}</td>
          <td>${r.action}</td>
        </tr>
      `).join('') || '<tr><td colspan="6" class="center muted">ยังไม่มีข้อมูลโควต้า Token</td></tr>';
    }
  } catch {}
}

function renderTokenMonitorChart(d) {
  const canvas = $('chart-tokens-24h');
  if (!canvas) return;
  const p = getThemePalette();
  const series = d.hourly_series || [];
  if (state.tokensChart) state.tokensChart.destroy();
  state.tokensChart = new Chart(canvas, {
    type: 'bar',
    data: {
      labels: series.map(x => x.label),
      datasets: [
        { label: 'Local Tokens', data: series.map(x => Number(x.local_tokens || 0)), backgroundColor: p.blue, borderRadius: 6, stack: 'tok' },
        { label: 'Colab Tokens', data: series.map(x => Number(x.colab_tokens || 0)), backgroundColor: p.purple, borderRadius: 6, stack: 'tok' },
      ],
    },
    options: {
      responsive: true, maintainAspectRatio: false,
      plugins: {
        legend: { labels: { color: p.text, usePointStyle: true, boxWidth: 8 } },
        tooltip: { backgroundColor: p.tooltipBg, titleColor: p.tooltipText, bodyColor: p.tooltipText, cornerRadius: 10 },
      },
      scales: {
        x: { stacked: true, ticks: { color: p.text, maxTicksLimit: 8 }, grid: { display: false } },
        y: { stacked: true, beginAtZero: true, ticks: { color: p.text }, grid: { color: p.grid } },
      },
    },
  });
}

async function quickEditNodeLimit(nodeId, currentLimit) {
  const val = prompt('กำหนด Daily Token Limit สำหรับ Node นี้:', String(currentLimit));
  if (!val) return;
  const num = Number(val);
  if (!num || num < 1000) return toast('กรุณาระบุตัวเลขอย่างน้อย 1,000', 'error');
  try {
    await api(`/api/nodes/${nodeId}`, { method: 'PATCH', body: JSON.stringify({ daily_token_limit: num }) });
    toast('อัปเดต Node Token Limit แล้ว', 'success');
    loadTokenMonitor();
  } catch (err) { toast(err.message, 'error'); }
}

async function quickEditKeyLimit(keyId, currentLimit) {
  const val = prompt('กำหนด Daily Token Limit สำหรับ API Key นี้:', String(currentLimit));
  if (!val) return;
  const num = Number(val);
  if (!num || num < 1000) return toast('กรุณาระบุตัวเลขอย่างน้อย 1,000', 'error');
  try {
    await api(`/api/keys/${keyId}`, { method: 'PATCH', body: JSON.stringify({ daily_token_limit: num }) });
    toast('อัปเดต API Key Token Limit แล้ว', 'success');
    loadTokenMonitor();
    if (state.currentPage === 'keys') loadKeysPage();
  } catch (err) { toast(err.message, 'error'); }
}

async function loadDashboardSummary() {
  try {
    const d = await api(`/api/dashboard/summary?range=${encodeURIComponent(state.dashRange)}`);
    state.dashData = d;
    const k = d.kpis || d;
    $('kpi-reqs').textContent = Number(k.requests_today ?? 0).toLocaleString();
    $('kpi-nodes').textContent = `${k.active_nodes ?? 0} / ${k.total_nodes ?? 0}`;
    $('kpi-success').textContent = `${Number(k.success_rate ?? 100).toFixed(1)}%`;
    $('kpi-latency').textContent = `${Math.round(Number(k.avg_latency_ms ?? 0))} ms`;
    $('kpi-tokens').textContent = Number(k.total_tokens ?? 0).toLocaleString();

    renderDashNodes(d.nodes || []);
    renderDashboardCharts(d);
  } catch (err) {
    toast(err.message, 'error');
  }
}

async function loadAppMonitor() {
  try {
    const d = await api('/api/monitor/apps');
    const servers = d.servers || [];
    const primary = d.primary || servers[0] || null;

    if (!servers.length || !primary) {
      if ($('host-uptime-meta')) $('host-uptime-meta').textContent = 'ยังไม่มีเครื่อง Colab GPU / AI Worker เชื่อมต่ออยู่';
      $('apps-health-list').innerHTML = `
        <div class="app-health-item">
          <div>
            <div class="app-health-name">ยังไม่มีเครื่องที่เชื่อมต่อ</div>
            <div class="app-health-sub">ไปที่เมนู Colab &amp; Local LLM เพื่อเชื่อมต่อ Google Colab GPU</div>
          </div>
          <button class="btn btn-primary btn-pill btn-xs" onclick="navigate('nodes')">ตั้งค่า Colab</button>
        </div>`;
      $('host-resources-box').innerHTML = '<div class="muted small">รอรับข้อมูล GPU / RAM / Disk จากเครื่อง Colab...</div>';
      return;
    }

    if ($('host-uptime-meta')) {
      const kind = primary.node_type === 'colab' ? 'Google Colab GPU' : 'Local AI Server';
      const hostTag = primary.os_user && primary.hostname ? `${primary.os_user}@${primary.hostname}` : (primary.hostname || primary.node_name);
      const acct = primary.google_account ? ` • ${primary.google_account}` : '';
      $('host-uptime-meta').textContent = `${kind} (${hostTag}${acct}) • ${primary.os_info || primary.runtime_tier} • Uptime ${formatUptime(primary.uptime_seconds)}`;
    }

    $('apps-health-list').innerHTML = servers.map(s => {
      const ok = s.status === 'ONLINE' || s.ws_connected;
      const colabUrl = buildColabAuthUrl(s);
      return `
        <div class="app-health-item" style="grid-column: 1 / -1;">
          <div style="min-width:0;">
            <div class="app-health-name">
              ${esc(s.node_name)}
              <span class="badge ${s.node_type === 'colab' ? 'badge-warn' : 'badge-info'}" style="margin-left:0.35rem;">${s.node_type === 'colab' ? 'Colab GPU' : 'Local'}</span>
            </div>
            <div class="app-health-sub mono">
              ${esc(s.gpu_name || 'GPU')} • ${esc(s.supported_models || 'ยังไม่มีโมเดล')}${s.google_account ? ` • ${esc(s.google_account)}` : ''}
            </div>
          </div>
          <div class="row-gap">
            ${s.node_type === 'colab' ? `<a href="${esc(colabUrl)}" target="_blank" rel="noopener" class="btn btn-ghost btn-pill btn-xs">เปิด Colab ↗</a>` : ''}
            ${ok && state.user?.role === 'admin' ? `<button class="btn btn-ghost btn-pill btn-xs" onclick="openNodeInspectorModal(${s.id})">เข้าดูเครื่อง</button>` : ''}
            <span class="badge ${ok ? 'badge-success' : 'badge-danger'}">${ok ? 'ONLINE' : esc(s.status)}</span>
          </div>
        </div>
      `;
    }).join('');

    const vramMeta = primary.vram_total_mb > 0
      ? `${Number(primary.vram_used_mb).toLocaleString()} / ${Number(primary.vram_total_mb).toLocaleString()} MB (${Number(primary.vram_percent || 0).toFixed(1)}%)`
      : 'ไม่พบข้อมูล VRAM';
    const ramMeta = primary.ram_total_mb > 0
      ? `${Number(primary.ram_used_mb).toLocaleString()} / ${Number(primary.ram_total_mb).toLocaleString()} MB (${Number(primary.ram_percent || 0).toFixed(1)}%)`
      : 'รอข้อมูล RAM';
    const diskMeta = primary.disk_summary || (primary.disk_total_gb > 0
      ? `${primary.disk_used_gb} / ${primary.disk_total_gb} GB (${Number(primary.disk_percent || 0).toFixed(1)}%)`
      : 'รอข้อมูล Disk');

    $('host-resources-box').innerHTML = `
      ${renderProgressRow(`GPU VRAM (${primary.gpu_name || 'GPU'})`, vramMeta, primary.vram_percent || 0)}
      ${renderProgressRow(`System RAM (${primary.cpu_cores ? primary.cpu_cores + ' vCPU' : 'Host'})`, ramMeta, primary.ram_percent || 0)}
      ${renderProgressRow('Disk Usage (/)', diskMeta, primary.disk_percent || 0)}
    `;
  } catch (err) {
    if ($('apps-health-list')) $('apps-health-list').innerHTML = `<div class="muted small">${esc(err.message)}</div>`;
  }
}

function renderProgressRow(label, meta, pct) {
  const n = Number(pct || 0);
  const cls = n >= 90 ? 'crit' : n >= 75 ? 'warn' : 'ok';
  return `
    <div class="vram-bar-wrap">
      <div class="vram-bar-head"><span>${esc(label)}</span><span class="mono tabular">${esc(meta)}</span></div>
      <div class="vram-track"><div class="vram-fill ${cls}" style="width:${Math.min(100, Math.max(0, n))}%"></div></div>
    </div>
  `;
}

function renderDashNodes(nodes) {
  const wrap = $('dash-nodes-grid');
  if (!wrap) return;
  if (!nodes.length) {
    wrap.innerHTML = '<div class="muted small" style="padding:0.5rem;">ยังไม่มี Colab GPU Node — ไปที่หน้า "Colab GPU Nodes" เพื่อสร้าง Node และคัดลอก Python Worker Script</div>';
    return;
  }
  wrap.innerHTML = nodes.map(n => {
    const vramUsed = Number(n.vram_used_mb || 0);
    const vramTotal = Math.max(1, Number(n.vram_total_mb || 15360));
    const vramPct = Math.min(100, (vramUsed / vramTotal) * 100).toFixed(1);
    const stCls = n.status === 'ONLINE' ? 'badge-success' : n.status === 'MAINTENANCE' ? 'badge-warn' : 'badge-danger';
    return `
      <div class="node-card">
        <div class="node-head">
          <div>
            <div class="node-title">${esc(n.node_name)}</div>
            <div class="muted small">${esc(n.gpu_name || 'Waiting for GPU heartbeat...')}</div>
          </div>
          <div class="row-gap">
            ${n.ws_connected ? '<span class="badge badge-success">WS Bridge Connected</span>' : ''}
            <span class="badge ${stCls}">${esc(n.status)}</span>
          </div>
        </div>
        ${renderProgressRow('VRAM', `${vramUsed} / ${n.vram_total_mb || 0} MB (${vramPct}%)`, vramPct)}
        <div class="row-gap" style="justify-content:space-between;">
          <span class="muted small mono">${esc(n.supported_models || 'No models')}</span>
          <span class="muted small tabular">${n.latency_ms ? `${n.latency_ms}ms • ` : ''}Up ${formatUptime(n.uptime_seconds)}</span>
        </div>
      </div>
    `;
  }).join('');
}

function renderDashboardCharts(d) {
  const p = getThemePalette();
  const series = d.traffic_series || [];
  const labels = series.map(x => x.label || x.time || '');
  const reqs = series.map(x => Number(x.requests ?? x.rpm ?? 0));
  const errs = series.map(x => Number(x.errors ?? x.error_count ?? 0));

  if (state.trafficChart) state.trafficChart.destroy();
  state.trafficChart = new Chart($('chart-traffic'), {
    type: 'line',
    data: {
      labels,
      datasets: [
        { label: 'Requests', data: reqs, borderColor: p.blue, backgroundColor: p.blueFill, borderWidth: 2, fill: true, tension: 0.35, pointRadius: 2.5 },
        { label: 'Errors', data: errs, borderColor: p.red, backgroundColor: 'rgba(168,69,62,0.10)', borderWidth: 1.8, fill: false, tension: 0.35, pointRadius: 2 },
      ],
    },
    options: {
      responsive: true, maintainAspectRatio: false,
      plugins: {
        legend: { labels: { color: p.text, usePointStyle: true, boxWidth: 8 } },
        tooltip: { backgroundColor: p.tooltipBg, titleColor: p.tooltipText, bodyColor: p.tooltipText, cornerRadius: 10 },
      },
      scales: {
        x: { ticks: { color: p.text, maxTicksLimit: 7 }, grid: { display: false } },
        y: { beginAtZero: true, ticks: { color: p.text, precision: 0 }, grid: { color: p.grid } },
      },
    },
  });

  const byModel = d.usage_by_model || [];
  if (state.modelsChart) state.modelsChart.destroy();
  state.modelsChart = new Chart($('chart-models'), {
    type: 'bar',
    data: {
      labels: byModel.map(m => m.model_name || m.model || 'unknown'),
      datasets: [{ label: 'Requests', data: byModel.map(m => Number(m.count ?? m.requests ?? 0)), backgroundColor: [p.blue, p.purple, p.green, p.amber, p.red], borderRadius: 8 }],
    },
    options: {
      responsive: true, maintainAspectRatio: false,
      plugins: {
        legend: { display: false },
        tooltip: { backgroundColor: p.tooltipBg, titleColor: p.tooltipText, bodyColor: p.tooltipText, cornerRadius: 10 },
      },
      scales: {
        x: { ticks: { color: p.text }, grid: { display: false } },
        y: { beginAtZero: true, ticks: { color: p.text, precision: 0 }, grid: { color: p.grid } },
      },
    },
  });
}

function debounceLoadLogs() {
  clearTimeout(state.logDebounce);
  state.logDebounce = setTimeout(loadLogs, 220);
}

async function loadLogs() {
  const qs = new URLSearchParams({
    limit: '50',
    status: $('log-status-filter')?.value || '',
    search: $('log-search')?.value.trim() || '',
  });
  try {
    const res = await api(`/api/dashboard/logs?${qs}`);
    const logs = res.logs || [];
    $('logs-body').innerHTML = logs.map(l => {
      const cls = l.status_code < 300 ? 'badge-success' : l.status_code < 500 ? 'badge-warn' : 'badge-danger';
      return `
        <tr class="clickable" onclick="inspectLogDrawer(${l.id})">
          <td class="mono small tabular">${esc(l.created_at)}</td>
          <td class="mono small">${esc(l.endpoint)}</td>
          <td class="mono small">${esc(l.model_name || '-')}</td>
          <td><span class="badge ${cls} tabular">${l.status_code}</span></td>
          <td class="mono small tabular">${l.latency_ms} ms</td>
          <td class="mono small tabular">${(Number(l.prompt_tokens || 0) + Number(l.completion_tokens || 0)).toLocaleString()}</td>
          <td class="mono small muted">${esc(l.client_ip || '-')}</td>
        </tr>
      `;
    }).join('') || '<tr><td colspan="7" class="center muted">ยังไม่มี Request Logs</td></tr>';
  } catch {}
}

async function inspectLogDrawer(id) {
  openDrawer(`Request Log #${id}`, '<div class="muted small">กำลังโหลดรายละเอียด...</div>');
  try {
    const res = await api(`/api/dashboard/logs/${id}`);
    const l = res.log || res;
    const cls = l.status_code < 300 ? 'badge-success' : l.status_code < 500 ? 'badge-warn' : 'badge-danger';
    $('drawer-body').innerHTML = `
      <div class="ios-settings-group">
        <div class="ios-setting-row"><span class="muted small">Timestamp (+07)</span><span class="mono small">${esc(l.created_at)}</span></div>
        <div class="ios-setting-row"><span class="muted small">Endpoint</span><span class="mono small">${esc(l.endpoint)}</span></div>
        <div class="ios-setting-row"><span class="muted small">Model / Node</span><span class="mono small">${esc(l.model_name || '-')} • Node #${l.node_id || '-'}</span></div>
        <div class="ios-setting-row"><span class="muted small">Status / Latency</span><div class="row-gap"><span class="badge ${cls}">${l.status_code}</span><span class="mono small">${l.latency_ms} ms</span></div></div>
        <div class="ios-setting-row"><span class="muted small">Tokens (P / C)</span><span class="mono small">${l.prompt_tokens || 0} / ${l.completion_tokens || 0}</span></div>
        <div class="ios-setting-row"><span class="muted small">Client IP</span><span class="mono small">${esc(l.client_ip || '-')}</span></div>
      </div>
      <div class="field"><label>Request Preview</label><pre class="code-block wrap mono">${esc(l.request_preview || '-')}</pre></div>
      <div class="field"><label>Response Preview</label><pre class="code-block wrap mono">${esc(l.response_preview || '-')}</pre></div>
      ${l.error_message ? `<div class="field"><label style="color:var(--ios-red);">Error Trace</label><pre class="code-block wrap mono">${esc(l.error_message)}</pre></div>` : ''}
    `;
  } catch (err) {
    $('drawer-body').innerHTML = `<div class="muted small">${esc(err.message)}</div>`;
  }
}

// ==================== 2. Modern Fleet, Auto-Sleep/Wake & Groq Cloud Control (v3.5) ====================
async function loadNodesPage() {
  const wrap = $('nodes-page-grid');
  try {
    const [res, tokRes, policyRes, groqRes, gemRes, routeRes] = await Promise.all([
      api('/api/nodes'),
      api('/api/tokens/monitor').catch(() => null),
      api('/api/nodes/fleet-policy').catch(() => null),
      api('/api/groq/status').catch(() => null),
      api('/api/gemini/status').catch(() => null),
      api('/api/routing/order').catch(() => null),
    ]);
    state.nodes = res.nodes || [];
    state.fleetPolicy = policyRes || {};
    state.groqStatus = groqRes || {};
    state.geminiStatus = gemRes || {};
    if (routeRes && Array.isArray(routeRes.providers)) {
      state.routingOrder = routeRes.providers.map(p => ({ ...p }));
      renderRoutingOrderPanel();
    }
    const tokenUsageMap = {};
    if (tokRes) {
      [...(tokRes.local?.nodes || []), ...(tokRes.colab?.nodes || [])].forEach(x => { tokenUsageMap[x.id] = x.used_today || 0; });
    }
    const isAdmin = state.user?.role === 'admin';

    // 1. Summary strip (one quiet bordered row)
    const fleetEl = $('nodes-fleet-summary');
    if (fleetEl) {
      const colabNodes = state.nodes.filter(x => x.node_type !== 'local');
      const localNodes = state.nodes.filter(x => x.node_type === 'local');
      const onlineColab = colabNodes.filter(x => x.status === 'ONLINE').length;
      const sleepingColab = colabNodes.filter(x => x.is_sleeping).length;
      const onlineLocal = localNodes.filter(x => x.status === 'ONLINE').length;
      const groqOn = Boolean(groqRes && groqRes.enabled && groqRes.has_api_key);
      const gemOn = Boolean(gemRes && gemRes.enabled && gemRes.has_api_key);
      const cloudReqs = Number(groqRes?.requests_today || 0) + Number(gemRes?.requests_today || 0);
      const dot = (on) => `<span class="status-dot ${on ? 'ok' : 'err'}"></span>`;
      fleetEl.innerHTML = `
        <div class="fleet-stat-pill">
          <div><div class="kpi-label">Cloud providers</div><div class="kpi-val tabular">${(groqOn ? 1 : 0) + (gemOn ? 1 : 0)} / 2</div></div>
          <div class="kpi-sub" style="display:flex;gap:.6rem;align-items:center;">${dot(groqOn)} Groq ${dot(gemOn)} Google</div>
        </div>
        <div class="fleet-stat-pill">
          <div><div class="kpi-label">Colab GPU</div><div class="kpi-val tabular">${onlineColab} / ${colabNodes.length}</div></div>
          <div class="kpi-sub">${onlineColab ? 'ทำงานอยู่' : sleepingColab ? 'พักเครื่อง' : 'ออฟไลน์'}</div>
        </div>
        <div class="fleet-stat-pill">
          <div><div class="kpi-label">Local PC</div><div class="kpi-val tabular">${onlineLocal} / ${localNodes.length}</div></div>
          <div class="kpi-sub">สำรอง</div>
        </div>
        <div class="fleet-stat-pill">
          <div><div class="kpi-label">Cloud requests วันนี้</div><div class="kpi-val tabular">${cloudReqs.toLocaleString()}</div></div>
          <div class="kpi-sub">Groq + Google</div>
        </div>
      `;
    }

    // 2. Unified Auto-Route + Auto-Shutdown + Auto-Wake Policy Bar
    const fb = $('nodes-failover-bar');
    if (fb && policyRes) {
      const chainHtml = (policyRes.routing_chain || []).map((c, idx) => {
        const dot = c.status === 'ONLINE' ? 'badge-success' : c.status === 'SLEEPING' ? 'badge-sleep' : c.status === 'MAINTENANCE' ? 'badge-warn' : 'badge-danger';
        return `${idx > 0 ? '<span class="muted">→</span>' : ''}<span class="badge ${dot} mono">${esc(c.node_name)}</span>`;
      }).join(' ') || '<span class="muted small">ยังไม่มีเส้นทาง</span>';
      const idleMin = Number(policyRes.auto_idle_shutdown_minutes || 20);
      fb.innerHTML = `
        <div class="fleet-policy-row">
          <div class="route-chain">
            <span class="muted small" style="font-weight:500;">ลำดับเครื่อง</span>
            ${chainHtml}
          </div>
          <div class="fleet-policy-controls">
            <label class="small muted" for="fg-route">ผู้ให้บริการหลัก</label>
            <select id="fg-route" class="input-sm" ${!isAdmin ? 'disabled' : ''} onchange="saveRoutingProvider()" title="คำขอแชทจะส่งไปที่นี่ก่อน และสลับอัตโนมัติเมื่อล้มเหลว">
              ${[['groq', 'Groq → Google → เครื่องเรา'], ['gemini', 'Google → Groq → เครื่องเรา'], ['auto', 'เครื่องเราก่อน → Cloud'], ['colab', 'Colab GPU ก่อน'], ['local', 'Local PC ก่อน']].map(([v, l]) => `<option value="${v}" ${(groqRes?.llm_provider || 'auto') === v ? 'selected' : ''}>${l}</option>`).join('')}
            </select>
            <label class="ios-switch-wrap" title="สลับเครื่องสำรองอัตโนมัติเมื่อเครื่องหลักไม่พร้อม">
              <input type="checkbox" class="ios-switch-input" id="fp-autofailover" ${policyRes.auto_failover_enabled ? 'checked' : ''} ${!isAdmin ? 'disabled' : ''} onchange="saveFleetPolicy()" />
              <span class="ios-switch"></span>
              <span class="ios-switch-label">Auto Failover</span>
            </label>
            <label class="ios-switch-wrap" title="ปิด/พัก Colab อัตโนมัติเมื่อไม่มีคำขอใช้งานจริงตามเวลาที่กำหนด">
              <input type="checkbox" class="ios-switch-input" id="fp-autoidle" ${policyRes.auto_idle_shutdown_enabled ? 'checked' : ''} ${!isAdmin ? 'disabled' : ''} onchange="saveFleetPolicy()" />
              <span class="ios-switch"></span>
              <span class="ios-switch-label">Auto Shutdown</span>
            </label>
            <select id="fp-idle-min" class="input-sm" ${!isAdmin ? 'disabled' : ''} onchange="saveFleetPolicy()" title="เวลาว่างก่อนปิดเครื่อง Colab อัตโนมัติ">
              ${[10, 15, 20, 30, 60].map(m => `<option value="${m}" ${idleMin === m ? 'selected' : ''}>ว่าง ${m}น. ปิด</option>`).join('')}
            </select>
            <label class="ios-switch-wrap" title="สั่งปลุก Colab อัตโนมัติเมื่อมีคำขอใช้งานจริงเข้ามา">
              <input type="checkbox" class="ios-switch-input" id="fp-autowake" ${policyRes.auto_wake_enabled ? 'checked' : ''} ${!isAdmin ? 'disabled' : ''} onchange="saveFleetPolicy()" />
              <span class="ios-switch"></span>
              <span class="ios-switch-label">Auto Start Colab</span>
            </label>
            <select id="fp-rotate-min" class="input-sm" ${!isAdmin ? 'disabled' : ''} onchange="saveFleetPolicy()" title="สลับเครื่องอัตโนมัติเมื่อเวลา Colab เหลือน้อยกว่า">
              <option value="30" ${policyRes.auto_rotate_minutes == 30 ? 'selected' : ''}>ตัดรอบ 30น.</option>
              <option value="60" ${policyRes.auto_rotate_minutes == 60 ? 'selected' : ''}>ตัดรอบ 60น.</option>
              <option value="120" ${policyRes.auto_rotate_minutes == 120 ? 'selected' : ''}>ตัดรอบ 120น.</option>
            </select>
            ${isAdmin ? `<button class="btn btn-ghost btn-pill btn-xs" onclick="openWakeWebhookModal()" title="ตั้งค่า Webhook สำหรับปลุก Colab">ตั้งค่า Wake</button>` : ''}
          </div>
        </div>
      `;
    }

    // 3. Cloud provider cards: Groq + Google AI side by side
    const gp = $('nodes-groq-panel');
    if (gp) {
      const g = groqRes || {};
      const gm = gemRes || {};
      const rl = g.rate_limits || {};
      const groqOn = Boolean(g.enabled && g.has_api_key);
      const gemOn = Boolean(gm.enabled && gm.has_api_key);
      const stateBadge = (on, hasKey) => `<span class="badge ${on ? 'badge-success' : 'badge-muted'}">${on ? 'พร้อมใช้งาน' : (hasKey ? 'ปิดอยู่' : 'ยังไม่มี Key')}</span>`;
      const dis = !isAdmin ? 'disabled' : '';
      const opt = (list, cur) => [...new Set([cur, ...list].filter(Boolean))].map(m => `<option value="${esc(m)}" ${m === cur ? 'selected' : ''}>${esc(m)}</option>`).join('');
      gp.innerHTML = `
        <div class="bento-card glass provider-card">
          <div class="provider-head">
            <div class="provider-title">
              <div class="provider-logo">GQ</div>
              <div><div class="provider-name">Groq</div><div class="provider-sub">LPU inference · LLM + Whisper</div></div>
            </div>
            ${stateBadge(groqOn, g.has_api_key)}
          </div>
          <div class="provider-meta">
            <div><div class="m-label">คำขอวันนี้</div><div class="m-val">${Number(g.requests_today || 0).toLocaleString()}</div></div>
            <div><div class="m-label">เวลาตอบเฉลี่ย</div><div class="m-val">${g.avg_latency_ms ? Math.round(g.avg_latency_ms) + ' ms' : '–'}</div></div>
            <div><div class="m-label">TPM คงเหลือ</div><div class="m-val">${rl.limit_tokens ? `${Number(rl.remaining_tokens || 0).toLocaleString()}` : '–'}</div></div>
          </div>
          <div class="provider-fields">
            <div class="groq-field full"><label>API Key</label><input type="password" id="fg-key" class="input-sm mono" placeholder="${esc(g.api_key_masked || 'gsk_…')}" ${dis} /></div>
            <div class="groq-field"><label>LLM model</label><select id="fg-llm" class="input-sm mono" ${dis}>${opt(['openai/gpt-oss-120b', 'openai/gpt-oss-20b', 'qwen/qwen3-32b', 'llama-3.3-70b-versatile'], g.llm_model)}</select></div>
            <div class="groq-field"><label>Whisper model</label><select id="fg-whisper" class="input-sm mono" ${dis}>${opt(['whisper-large-v3', 'whisper-large-v3-turbo'], g.whisper_model)}</select></div>
          </div>
          <div id="fg-test-out" class="provider-out hidden"></div>
          <div class="provider-foot">
            <label class="ios-switch-wrap"><input type="checkbox" class="ios-switch-input" id="fg-enabled" ${g.enabled !== false ? 'checked' : ''} ${dis} /><span class="ios-switch"></span><span class="ios-switch-label">เปิดใช้งาน</span></label>
            ${isAdmin ? `<div class="row-gap"><button class="btn btn-ghost btn-xs" onclick="testFleetGroq()">ทดสอบ</button><button class="btn btn-primary btn-xs" onclick="saveFleetGroq()">บันทึก</button></div>` : ''}
          </div>
        </div>

        <div class="bento-card glass provider-card">
          <div class="provider-head">
            <div class="provider-title">
              <div class="provider-logo">G</div>
              <div><div class="provider-name">Google AI</div><div class="provider-sub">Gemini API · OpenAI-compatible</div></div>
            </div>
            ${stateBadge(gemOn, gm.has_api_key)}
          </div>
          <div class="provider-meta">
            <div><div class="m-label">คำขอวันนี้</div><div class="m-val">${Number(gm.requests_today || 0).toLocaleString()}</div></div>
            <div><div class="m-label">เวลาตอบเฉลี่ย</div><div class="m-val">${gm.avg_latency_ms ? Math.round(gm.avg_latency_ms) + ' ms' : '–'}</div></div>
            <div><div class="m-label">ทดสอบล่าสุด</div><div class="m-val" style="font-size:.8rem;font-weight:500;">${gm.last_test?.tested_at ? esc(String(gm.last_test.tested_at).slice(5, 16)) : '–'}</div></div>
          </div>
          <div class="provider-fields">
            <div class="groq-field full"><label>API Key</label><input type="password" id="fgm-key" class="input-sm mono" placeholder="${esc(gm.api_key_masked || 'AIza…')}" ${dis} /></div>
            <div class="groq-field full"><label>Model</label><select id="fgm-llm" class="input-sm mono" ${dis}>${opt(['gemini-2.5-flash', 'gemini-2.5-pro', 'gemini-2.5-flash-lite', 'gemini-2.0-flash'], gm.llm_model)}</select></div>
          </div>
          <div id="fgm-test-out" class="provider-out hidden"></div>
          <div class="provider-foot">
            <label class="ios-switch-wrap"><input type="checkbox" class="ios-switch-input" id="fgm-enabled" ${gm.enabled ? 'checked' : ''} ${dis} /><span class="ios-switch"></span><span class="ios-switch-label">เปิดใช้งาน</span></label>
            ${isAdmin ? `<div class="row-gap"><button class="btn btn-ghost btn-xs" onclick="testFleetGemini()">ทดสอบ</button><button class="btn btn-primary btn-xs" onclick="saveFleetGemini()">บันทึก</button></div>` : ''}
          </div>
        </div>
      `;
    }

    if (!state.nodes.length) {
      wrap.innerHTML = '<div class="bento-card glass muted small" style="grid-column:1/-1;">ยังไม่มี Node — กด "+ เพิ่มเครื่อง" เพื่อเชื่อมต่อเครื่อง Local หรือ Google Colab</div>';
      return;
    }

    wrap.innerHTML = state.nodes.map(n => {
      const vramUsed = Number(n.vram_used_mb || 0);
      const vramTotal = Math.max(1, Number(n.vram_total_mb || 15360));
      const vramPct = Math.min(100, (vramUsed / vramTotal) * 100).toFixed(1);
      const tokUsed = Number(tokenUsageMap[n.id] || 0);
      const tokLimit = Math.max(1, Number(n.daily_token_limit || 500000));
      const tokPct = Math.min(100, (tokUsed / tokLimit) * 100).toFixed(1);
      const isSleeping = Boolean(n.is_sleeping);
      const isPaused = n.status === 'MAINTENANCE';
      const stCls = n.status === 'ONLINE' ? 'badge-success' : isSleeping ? 'badge-sleep' : isPaused ? 'badge-warn' : 'badge-danger';
      const stLabel = isSleeping ? 'SLEEPING' : isPaused ? 'PAUSED' : n.status;
      const isLocal = n.node_type === 'local';
      const isPrimary = (n.role_tier || (n.priority <= 10 ? 'PRIMARY' : 'BACKUP')) === 'PRIMARY';

      let sessionHtml = '';
      if (!isLocal) {
        if (n.remaining_minutes != null && (n.status === 'ONLINE' || n.ws_connected)) {
          const rh = Math.floor(n.remaining_minutes / 60);
          const rm = n.remaining_minutes % 60;
          const idleTxt = ` • ว่าง ${n.idle_minutes || 0}/${n.idle_limit_minutes || 20}น.`;
          sessionHtml = renderProgressRow(
            `Session${idleTxt}`,
            `เหลือ ~${rh}ชม.${rm}น. (${n.estimated_cutoff_at || '-'})`,
            n.session_percent || 0
          );
        } else if (n.wake_status === 'waking') {
          sessionHtml = `<div class="small" style="color:var(--accent-blue);">${esc(n.wake_detail || 'กำลังเปิด Colab...')} (${esc((n.last_wake_at || '').slice(11, 16) || '-')}) — รอ Colab เชื่อมต่อ</div>`;
        } else if (n.wake_status === 'failed' && n.wake_detail) {
          sessionHtml = `<div class="small" style="color:var(--ios-red);">ปลุกล่าสุดไม่สำเร็จ: ${esc(n.wake_detail)}</div>`;
        } else if (isSleeping) {
          sessionHtml = `<div class="small" style="color:var(--ios-purple);">พักเครื่องอัตโนมัติ (${esc(n.sleep_reason || 'idle')}) เมื่อ ${esc(n.sleep_at || '-')} — จะปลุกอัตโนมัติเมื่อมีคำขอใช้งาน</div>`;
        } else {
          sessionHtml = `<div class="muted small">ยังไม่ได้เชื่อมต่อ (กด "ปลุก Colab" หรือ "เปิด Colab ↗")</div>`;
        }
      }

      const modelChips = (n.supported_models || '').split(',').map(s => s.trim()).filter(Boolean)
        .slice(0, 4).map(m => `<span class="badge badge-muted mono">${esc(m)}</span>`).join(' ') || '<span class="muted small">ยังไม่มีโมเดล</span>';

      return `
        <div class="bento-card glass fleet-node-card ${isSleeping ? 'is-sleeping' : ''}">
          <div class="fleet-node-top">
            <div class="row-gap">
              <div class="node-title">${esc(n.node_name)}</div>
              <span class="badge ${isPrimary ? 'badge-info' : 'badge-muted'}">${isPrimary ? 'PRIMARY' : 'BACKUP'}</span>
              <span class="badge badge-muted">${isLocal ? 'Local PC' : (esc(n.runtime_tier || 'Free T4'))}</span>
            </div>
            <div class="row-gap">
              ${n.ws_connected ? '<span class="badge badge-success">WS</span>' : ''}
              <span class="badge ${stCls}">${esc(stLabel)}</span>
            </div>
          </div>

          <div class="fleet-node-body">
            <div class="fleet-meta-compact">
              <div class="small"><strong>${esc(n.gpu_name || 'Awaiting Telemetry')}</strong>${n.google_account ? ` · <span class="mono muted">${esc(n.google_account)}</span>` : ''}</div>
              <div class="row-gap">${modelChips}</div>
              <div class="muted small tabular">HB: ${esc((n.last_heartbeat_at || '-').slice(11) || '-')} • ${n.latency_ms || 0}ms • Up ${formatUptime(n.uptime_seconds)} • P#${n.priority}</div>
            </div>
            <div class="fleet-bars-grid">
              ${renderProgressRow(isLocal ? 'System RAM' : 'GPU VRAM', `${vramUsed.toLocaleString()} / ${Number(n.vram_total_mb || 0).toLocaleString()} MB (${vramPct}%)`, vramPct)}
              ${renderProgressRow('Daily Tokens', `${tokUsed.toLocaleString()} / ${tokLimit.toLocaleString()} (${tokPct}%)`, tokPct)}
              ${sessionHtml}
            </div>
          </div>

          ${isAdmin ? `
            <div class="fleet-node-footer">
              <div class="row-gap">
                ${!isLocal && n.status !== 'ONLINE'
                  ? `<button class="btn btn-primary btn-pill btn-xs" onclick="powerNode(${n.id}, 'wake')">⚡ ปลุก Colab</button>`
                  : isPaused || n.status !== 'ONLINE'
                    ? `<button class="btn btn-primary btn-pill btn-xs" onclick="powerNode(${n.id}, 'start')">▶ รัน</button>`
                    : !isLocal
                      ? `<button class="btn btn-danger-ghost btn-pill btn-xs" onclick="powerNode(${n.id}, 'sleep')">⏻ พักเครื่อง</button>`
                      : `<button class="btn btn-danger-ghost btn-pill btn-xs" onclick="powerNode(${n.id}, 'stop')">⏸ หยุด</button>`}
                ${!isLocal ? `<a href="${esc(buildColabAuthUrl(n))}" target="_blank" rel="noopener" class="btn btn-ghost btn-pill btn-xs">เปิด Colab ↗</a>` : ''}
                ${n.ws_connected ? `<button class="btn btn-ghost btn-pill btn-xs" onclick="openNodeModelsModal(${n.id}, '${esc(n.node_name)}')">โมเดล</button>` : ''}
                <button class="btn btn-ghost btn-pill btn-xs" onclick="openNodeInspectorModal(${n.id})">Inspector</button>
              </div>
              <div class="row-gap">
                ${!isPrimary && n.status === 'ONLINE' ? `<button class="btn btn-ghost btn-pill btn-xs" onclick="promoteNode(${n.id})">↑ หลัก</button>` : ''}
                ${!isLocal ? `<button class="btn btn-ghost btn-pill btn-xs" onclick="downloadColabNotebook(${n.id})">.ipynb</button>` : ''}
                <button class="btn btn-ghost btn-pill btn-xs" onclick="openEditNodeModal(${n.id})">แก้ไข</button>
                <button class="btn btn-danger-ghost btn-pill btn-xs" onclick="deleteNode(${n.id})">ลบ</button>
              </div>
            </div>
          ` : ''}
        </div>
      `;
    }).join('');
  } catch (err) { toast(err.message, 'error'); }
}

function switchInspectTab(tab, nodeId = null) {
  ['sys', 'files', 'term', 'colab'].forEach(t => {
    $(`insptab-${t}`)?.classList.toggle('active', t === tab);
    $(`insppanel-${t}`)?.classList.toggle('hidden', t !== tab);
  });
  if (tab === 'files' && nodeId && !state.fsLoadedForNode) {
    loadNodeFiles(nodeId, '');
  }
}

async function openNodeInspectorModal(nodeId) {
  const n = state.nodes.find(x => x.id === nodeId);
  if (!n) return;
  state.fsLoadedForNode = false;
  state.fsCurrentPath = '';
  state.fsParentPath = '';
  state.fsLastContent = '';
  const colabUrl = buildColabAuthUrl(n);

  openModal(`Remote Inspector & Source Code — ${n.node_name}`, `
    <div class="ios-segmented sm" style="width:100%;display:grid;grid-template-columns:repeat(4,1fr);" role="tablist">
      <button type="button" id="insptab-sys" class="seg-btn active" onclick="switchInspectTab('sys', ${nodeId})">System &amp; GPU</button>
      <button type="button" id="insptab-files" class="seg-btn" onclick="switchInspectTab('files', ${nodeId})">Source Code</button>
      <button type="button" id="insptab-term" class="seg-btn" onclick="switchInspectTab('term', ${nodeId})">Terminal</button>
      <button type="button" id="insptab-colab" class="seg-btn" onclick="switchInspectTab('colab', ${nodeId})">Account / Colab</button>
    </div>

    <!-- Tab 1: System & GPU -->
    <div id="insppanel-sys" class="form-stack">
      <div class="row-gap" style="justify-content:space-between;">
        <span class="badge ${n.ws_connected ? 'badge-success' : 'badge-danger'}">${n.ws_connected ? 'WS Bridge Connected' : 'Offline'}</span>
        <button class="btn btn-ghost btn-pill btn-xs" onclick="runNodeInspect(${nodeId})">ตรวจสอบเครื่องใหม่</button>
      </div>
      <div id="insp-sys-body" class="ios-settings-group"><div class="muted small center" style="padding:1rem;">กำลังดึงข้อมูลระบบจากเครื่อง...</div></div>
    </div>

    <!-- Tab 2: Remote Source Code & File Explorer (v4) -->
    <div id="insppanel-files" class="form-stack hidden">
      <div class="row-gap" style="justify-content:space-between;">
        <div class="row-gap" style="flex:1;min-width:0;">
          <button type="button" class="btn btn-ghost btn-pill btn-xs" onclick="loadNodeFiles(${nodeId}, state.fsParentPath)">↑ ขึ้นโฟลเดอร์บน</button>
          <span id="fs-path-label" class="mono small muted" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">-</span>
        </div>
        <div class="chip-row">
          <button type="button" class="model-chip" onclick="loadNodeFiles(${nodeId}, '/content')">/content</button>
          <button type="button" class="model-chip" onclick="loadNodeFiles(${nodeId}, '~')">Home</button>
          <button type="button" class="model-chip" onclick="loadNodeFiles(${nodeId}, '')">App Dir</button>
        </div>
      </div>
      <div class="fs-split">
        <div id="fs-tree" class="fs-tree"><div class="muted small center" style="padding:1.2rem;">เลือกโฟลเดอร์เพื่อดูไฟล์</div></div>
        <div id="fs-viewer" class="fs-viewer">
          <div class="fs-viewer-head">
            <span id="fs-file-title" class="mono small">เลือกไฟล์ทางซ้ายเพื่อดูซอร์สโค้ดหรือ Colab Notebook (.ipynb)</span>
            <div class="row-gap">
              <span id="fs-file-lang" class="badge badge-muted hidden">-</span>
              <button type="button" id="fs-copy-btn" class="btn btn-ghost btn-pill btn-xs hidden" onclick="copyText(state.fsLastContent, 'คัดลอกซอร์สโค้ดแล้ว')">Copy Code</button>
            </div>
          </div>
          <div id="fs-file-body" class="muted small center" style="padding:2rem 1rem;">รองรับไฟล์ .py, .ipynb, .json, .js, .sh, .md, .txt สูงสุด 200 KB</div>
        </div>
      </div>
    </div>

    <!-- Tab 3: Remote Terminal -->
    <div id="insppanel-term" class="form-stack hidden">
      <div class="chip-row">
        ${['nvidia-smi', 'ollama ps', 'ollama list', 'hostname && whoami', 'df -h', 'uptime'].map(cmd =>
          `<button type="button" class="model-chip" onclick="$('insp-cmd-input').value='${cmd}';runNodeExec(${nodeId})">${cmd}</button>`
        ).join('')}
      </div>
      <form onsubmit="event.preventDefault();runNodeExec(${nodeId})" class="row-gap" style="flex-wrap:nowrap;">
        <input type="text" id="insp-cmd-input" class="mono" placeholder="พิมพ์คำสั่ง shell เช่น ollama ps" />
        <button type="submit" class="btn btn-primary btn-pill btn-sm" id="insp-exec-btn">Run</button>
      </form>
      <pre id="insp-term-out" class="term-output">$ เลือกคำสั่งด่วนด้านบนหรือพิมพ์คำสั่งเพื่อรันบนเครื่อง ${esc(n.node_name)}...</pre>
    </div>

    <!-- Tab 4: Account / Colab -->
    <div id="insppanel-colab" class="form-stack hidden">
      <div class="ios-settings-group">
        <div class="ios-setting-row"><span class="muted small">ประเภท Node</span><strong>${n.node_type === 'local' ? 'Local PC / Ollama' : 'Google Colab GPU'}</strong></div>
        <div class="ios-setting-row"><span class="muted small">Google Account</span><strong class="mono">${esc(n.google_account || '-')}</strong></div>
        <div class="ios-setting-row"><span class="muted small">Runtime Tier</span><span>${esc(n.runtime_tier || '-')}</span></div>
        <div class="ios-setting-row"><span class="muted small">OS User / Host</span><span class="mono small">${esc(n.os_user || '-')}@${esc(n.hostname || '-')}</span></div>
        <div class="ios-setting-row"><span class="muted small">Tunnel / Bridge</span><span class="mono small">${esc(n.tunnel_url || '-')}</span></div>
      </div>
      <div class="row-gap" style="justify-content:flex-end;">
        <button class="btn btn-ghost btn-pill btn-sm" onclick="downloadColabNotebook(${n.id})">ดาวน์โหลด .ipynb</button>
        <a href="${esc(colabUrl)}" target="_blank" rel="noopener" class="btn btn-primary btn-pill btn-sm">เปิด Google Colab ↗</a>
        <button class="btn btn-ghost btn-pill btn-sm" onclick="closeModal();openEditNodeModal(${n.id})">แก้ไขข้อมูลบัญชี</button>
      </div>
    </div>
  `, true);
  if (n.ws_connected) runNodeInspect(nodeId);
  else $('insp-sys-body').innerHTML = '<div class="muted small center" style="padding:1rem;">Node ออฟไลน์ — กรุณารัน local-llm-worker.py หรือ Colab Notebook เพื่อเชื่อมต่อ</div>';
}

async function loadNodeFiles(nodeId, path = '') {
  const tree = $('fs-tree');
  if (!tree) return;
  tree.innerHTML = '<div class="muted small center" style="padding:1.2rem;">กำลังโหลดรายการไฟล์...</div>';
  try {
    const res = await api(`/api/nodes/${nodeId}/files/list`, {
      method: 'POST',
      body: JSON.stringify({ path: path || '' }),
    });
    state.fsLoadedForNode = true;
    state.fsCurrentPath = res.path || '';
    state.fsParentPath = res.parent || res.path || '';
    if ($('fs-path-label')) $('fs-path-label').textContent = state.fsCurrentPath;
    const entries = res.entries || [];
    tree.innerHTML = entries.map(ent => `
      <button type="button" class="fs-entry" onclick='${ent.is_dir ? `loadNodeFiles(${nodeId}, ${JSON.stringify(ent.path)})` : `readNodeFile(${nodeId}, ${JSON.stringify(ent.path)}, this)`}'>
        <span class="fs-entry-name mono">${ent.is_dir ? '▸ ' : ''}${esc(ent.name)}${ent.is_dir ? '/' : ''}</span>
        <span class="muted small tabular">${ent.is_dir ? 'DIR' : formatFileSize(ent.size)}</span>
      </button>
    `).join('') || '<div class="muted small center" style="padding:1.2rem;">โฟลเดอร์ว่าง</div>';
  } catch (err) {
    tree.innerHTML = `<div class="small center" style="padding:1rem;color:var(--ios-red);">${esc(err.message)}</div>`;
  }
}

async function readNodeFile(nodeId, path, btnEl = null) {
  document.querySelectorAll('#fs-tree .fs-entry').forEach(el => el.classList.remove('active'));
  if (btnEl) btnEl.classList.add('active');
  const body = $('fs-file-body');
  if (!body) return;
  body.innerHTML = '<div class="muted small center" style="padding:1.5rem;">กำลังอ่านไฟล์...</div>';
  try {
    const res = await api(`/api/nodes/${nodeId}/files/read`, {
      method: 'POST',
      body: JSON.stringify({ path }),
    });
    state.fsLastContent = res.content || '';
    if ($('fs-file-title')) $('fs-file-title').textContent = res.name || path;
    if ($('fs-file-lang')) {
      $('fs-file-lang').textContent = `${res.language || 'text'} • ${formatFileSize(res.size)}`;
      $('fs-file-lang').classList.remove('hidden');
    }
    if ($('fs-copy-btn')) $('fs-copy-btn').classList.remove('hidden');

    if (Array.isArray(res.cells) && res.cells.length > 0) {
      body.innerHTML = `<div class="nb-cells-list">${res.cells.map((c, idx) => `
        <div class="nb-cell">
          <div class="nb-cell-head">
            <span class="mono">Cell [${idx + 1}] • ${esc(c.cell_type)}</span>
            <button type="button" class="btn btn-ghost btn-pill btn-xs" onclick='copyText(${JSON.stringify(c.source || '')}, "คัดลอก Cell แล้ว")'>Copy</button>
          </div>
          <pre class="mono">${esc(c.source || '')}</pre>
        </div>
      `).join('')}</div>`;
    } else {
      const lines = (res.content || '').split('\n');
      body.innerHTML = `<div class="fs-code-scroll">${lines.map((ln, idx) =>
        `<div class="code-line"><span class="code-ln">${idx + 1}</span><span class="code-txt">${esc(ln)}</span></div>`
      ).join('')}</div>`;
    }
  } catch (err) {
    body.innerHTML = `<div class="small center" style="padding:1.5rem;color:var(--ios-red);">${esc(err.message)}</div>`;
  }
}

async function runNodeInspect(nodeId) {
  const body = $('insp-sys-body');
  if (!body) return;
  body.innerHTML = '<div class="muted small center" style="padding:1rem;">กำลังดึงข้อมูล Hardware &amp; Ollama...</div>';
  try {
    const d = await api(`/api/nodes/${nodeId}/inspect`, { method: 'POST' });
    body.innerHTML = `
      <div class="ios-setting-row"><span class="muted small">Hostname / User</span><span class="mono small">${esc(d.os_user || '-')}@${esc(d.hostname || '-')}</span></div>
      <div class="ios-setting-row"><span class="muted small">OS / Python</span><span class="mono small">${esc(d.os_info || '-')} • Py ${esc(d.python_version || '-')}</span></div>
      <div class="ios-setting-row"><span class="muted small">GPU / CPU</span><span class="mono small">${esc(d.gpu_info || '-')} (${d.cpu_cores || '-'} cores)</span></div>
      <div class="ios-setting-row"><span class="muted small">RAM</span><span class="mono small tabular">${d.ram_used_mb || 0} / ${d.ram_total_mb || 0} MB</span></div>
      <div class="ios-setting-row"><span class="muted small">Disk</span><span class="mono small">${esc(d.disk_info || '-')}</span></div>
      ${d.ollama_ps ? `<div class="ios-setting-row" style="flex-direction:column;align-items:stretch;gap:0.3rem;"><span class="muted small">Ollama Active Models (ollama ps)</span><pre class="code-block wrap mono" style="font-size:0.74rem;">${esc(d.ollama_ps)}</pre></div>` : ''}
    `;
  } catch (err) {
    body.innerHTML = `<div class="muted small center" style="padding:1rem;">${esc(err.message)}</div>`;
  }
}

async function runNodeExec(nodeId) {
  const cmd = $('insp-cmd-input')?.value.trim();
  if (!cmd) return;
  const btn = $('insp-exec-btn');
  const out = $('insp-term-out');
  btn.disabled = true;
  out.textContent = `$ ${cmd}\nกำลังรันคำสั่ง...`;
  try {
    const res = await api(`/api/nodes/${nodeId}/exec`, { method: 'POST', body: JSON.stringify({ command: cmd }) });
    const txt = [res.stdout, res.stderr].filter(Boolean).join('\n') || '(no output)';
    out.textContent = `$ ${cmd}\n${txt}\n\n[exit=${res.exit_code} • ${res.duration_ms}ms]`;
  } catch (err) {
    out.textContent = `$ ${cmd}\nError: ${err.message}`;
  } finally {
    btn.disabled = false;
  }
}

function openEditNodeModal(nodeId) {
  const n = state.nodes.find(x => x.id === nodeId);
  if (!n) return;
  openModal(`แก้ไข Node — ${n.node_name}`, `
    <form onsubmit="submitEditNode(event, ${n.id})" class="form-stack">
      <div class="form-grid-2">
        <div class="field"><label>ประเภท Node</label>
          <select id="en-type">
            <option value="colab" ${n.node_type !== 'local' ? 'selected' : ''}>Google Colab GPU</option>
            <option value="local" ${n.node_type === 'local' ? 'selected' : ''}>Local PC / Ollama</option>
          </select>
        </div>
        <div class="field"><label>Runtime Tier</label><input type="text" id="en-tier" value="${esc(n.runtime_tier || 'Free T4')}" placeholder="Free T4 / Pro L4 / Local PC" /></div>
      </div>
      <div class="field"><label>Google Account (Gmail ที่ล็อกอิน Colab)</label><input type="email" id="en-gmail" class="mono" value="${esc(n.google_account || '')}" placeholder="account@gmail.com" /></div>
      <div class="field"><label>Colab Notebook URL (ไม่บังคับ)</label><input type="text" id="en-nburl" class="mono" value="${esc(n.colab_notebook_url || '')}" placeholder="https://colab.research.google.com/drive/..." /></div>
      <div class="form-grid-2">
        <div class="field"><label>Daily Token Limit</label><input type="number" id="en-limit" value="${n.daily_token_limit || 500000}" min="1000" /></div>
        <div class="field"><label>Priority</label><input type="number" id="en-prio" value="${n.priority || 10}" min="1" max="100" /></div>
      </div>
      <button type="submit" class="btn btn-primary btn-pill">บันทึกการแก้ไข</button>
    </form>
  `);
}

async function submitEditNode(e, nodeId) {
  e.preventDefault();
  try {
    await api(`/api/nodes/${nodeId}`, {
      method: 'PATCH',
      body: JSON.stringify({
        node_type: $('en-type').value,
        runtime_tier: $('en-tier').value.trim(),
        google_account: $('en-gmail').value.trim(),
        colab_notebook_url: $('en-nburl').value.trim(),
        daily_token_limit: Number($('en-limit').value) || 500000,
        priority: Number($('en-prio').value) || 10,
      }),
    });
    toast('อัปเดตข้อมูล Node แล้ว', 'success');
    closeModal();
    loadNodesPage();
  } catch (err) { toast(err.message, 'error'); }
}

function downloadWorkerScript(id) {
  window.open(`/api/nodes/${id}/worker-script`, '_blank');
}

async function saveFleetPolicy() {
  try {
    await api('/api/nodes/fleet-policy', {
      method: 'PATCH',
      body: JSON.stringify({
        auto_failover_enabled: Boolean($('fp-autofailover')?.checked),
        auto_rotate_minutes: Number($('fp-rotate-min')?.value || 60),
        auto_idle_shutdown_enabled: Boolean($('fp-autoidle')?.checked),
        auto_idle_shutdown_minutes: Number($('fp-idle-min')?.value || 20),
        auto_wake_enabled: Boolean($('fp-autowake')?.checked),
      }),
    });
    toast('บันทึกนโยบาย Fleet & Auto-Sleep/Wake แล้ว', 'success');
    loadNodesPage();
  } catch (err) { toast(err.message, 'error'); }
}

function openWakeWebhookModal() {
  const p = state.fleetPolicy || {};
  openModal('ตั้งค่า Auto-Wake Colab (ปลุกเครื่องเมื่อมีคำขอจริง)', `
    <div class="form-stack">
      <label class="ios-switch-wrap">
        <input type="checkbox" class="ios-switch-input" id="wake-via-local" ${p.auto_wake_via_local_pc !== false ? 'checked' : ''} />
        <span class="ios-switch"></span>
        <span class="ios-switch-label">ปลุกผ่านเครื่อง Local PC (WebSocket) อัตโนมัติเมื่อเปิดอยู่</span>
      </label>
      <div class="form-group">
        <label>Auto-Wake Webhook URL (ไม่บังคับ — สำหรับสคริปต์/Playwright ภายนอก)</label>
        <input type="url" id="wake-webhook-url" value="${esc(p.auto_wake_webhook_url || '')}" placeholder="https://..." />
      </div>
      <div class="provider-meta" style="display:block;border-top:1px solid var(--border);padding-top:10px;margin-top:4px;">
        <div class="small" style="font-weight:600;margin-bottom:4px;">ให้ Colab กด Run All อัตโนมัติเมื่อเปิดจากปุ่ม "ปลุก Colab" (ทำครั้งเดียว)</div>
        <ol class="muted small" style="margin:0;padding-left:18px;line-height:1.55;">
          <li>เปิด <code>chrome://extensions</code> ใน Chrome บนเครื่อง Local PC แล้วเปิด <b>Developer mode</b></li>
          <li>กด <b>Load unpacked</b> แล้วเลือกโฟลเดอร์ <code>ai-gateway\\colab-autowake-ext</code></li>
          <li>เสร็จแล้ว — เมื่อกด <b>ปลุก Colab</b> ระบบจะเปิดลิงก์พร้อม <code>#ai_wake=1</code> และสั่ง <b>Runtime → Run all</b> ให้อัตโนมัติ</li>
        </ol>
      </div>
      <p class="muted small">ระหว่างรอ Colab ตื่น ระบบจะสลับคำขอไปที่ Groq / Google AI โดยไม่ให้ระบบล่ม</p>
      <button class="btn btn-primary btn-pill" onclick="saveWakeWebhook()">บันทึกการตั้งค่า Wake</button>
    </div>
  `);
}

async function saveWakeWebhook() {
  try {
    await api('/api/nodes/fleet-policy', {
      method: 'PATCH',
      body: JSON.stringify({
        auto_wake_via_local_pc: Boolean($('wake-via-local')?.checked),
        auto_wake_webhook_url: ($('wake-webhook-url')?.value || '').trim(),
      }),
    });
    closeModal();
    toast('บันทึกการตั้งค่า Auto-Wake แล้ว', 'success');
    loadNodesPage();
  } catch (err) { toast(err.message, 'error'); }
}

async function saveFleetGroq() {
  const payload = {
    groq_enabled: Boolean($('fg-enabled')?.checked),
    groq_llm_model: $('fg-llm')?.value || 'openai/gpt-oss-120b',
    groq_whisper_model: $('fg-whisper')?.value || 'whisper-large-v3',
  };
  const key = ($('fg-key')?.value || '').trim();
  if (key) payload.groq_api_key = key;
  try {
    await api('/api/groq/config', { method: 'POST', body: JSON.stringify(payload) });
    toast('บันทึกการตั้งค่า Groq แล้ว', 'success');
    loadNodesPage();
  } catch (err) { toast(err.message, 'error'); }
}

async function saveRoutingProvider() {
  const val = $('fg-route')?.value || 'auto';
  try {
    await api('/api/groq/config', { method: 'POST', body: JSON.stringify({ llm_provider: val }) });
    // Also promote the chosen provider to #1 in the custom routing order
    const base = {
      groq: ['groq', 'gemini', 'colab', 'local'],
      gemini: ['gemini', 'groq', 'colab', 'local'],
      colab: ['colab', 'local', 'groq', 'gemini'],
      local: ['local', 'colab', 'groq', 'gemini'],
    }[val];
    if (base) {
      await api('/api/routing/order', { method: 'POST', body: JSON.stringify({ order: base, disabled: (state.routingOrder || []).filter(p => !p.enabled).map(p => p.id) }) });
    }
    toast('เปลี่ยนผู้ให้บริการหลักและอัปเดตลำดับแล้ว', 'success');
    loadNodesPage();
  } catch (err) { toast(err.message, 'error'); }
}

function renderRoutingOrderPanel() {
  const el = $('nodes-routing-order');
  if (!el) return;
  const list = state.routingOrder || [];
  const isAdmin = state.user?.role === 'admin';
  const enabledChain = list.filter(p => p.enabled).map((p, i) => `<span><strong>${i + 1}.</strong> ${esc(p.name)}</span>`).join('<span class="route-arrow">→</span>') || '<span class="muted">ไม่ได้เปิดใช้งานผู้ให้บริการใด</span>';
  el.innerHTML = `
    <div class="route-order-head">
      <div>
        <div class="route-order-title">ลำดับการทำงานของ LLM (Failover Priority)</div>
        <div class="route-flow-preview">${enabledChain}</div>
      </div>
      ${isAdmin ? `
        <div class="row-gap">
          <button class="btn btn-ghost btn-pill btn-xs" onclick="resetRoutingOrder()">ค่าเริ่มต้น</button>
          <button class="btn btn-primary btn-pill btn-xs" onclick="saveRoutingOrder()">บันทึกลำดับ</button>
        </div>` : ''}
    </div>
    <div class="route-order-list">
      ${list.map((p, idx) => `
        <div class="route-step ${p.enabled ? '' : 'is-disabled'}">
          <div class="route-step-rank">${idx + 1}</div>
          <div class="route-step-info">
            <div class="route-step-name">${esc(p.name)} <span class="badge ${p.ready ? 'badge-success' : 'badge-muted'}">${esc(p.status)}</span></div>
            <div class="muted small mono">${esc(p.model || '-')}</div>
          </div>
          ${isAdmin ? `
            <div class="route-step-actions">
              <button class="btn btn-ghost btn-xs" onclick="moveRoutingStep(${idx}, -1)" ${idx === 0 ? 'disabled' : ''} title="เลื่อนขึ้น">↑</button>
              <button class="btn btn-ghost btn-xs" onclick="moveRoutingStep(${idx}, 1)" ${idx === list.length - 1 ? 'disabled' : ''} title="เลื่อนลง">↓</button>
              <label class="ios-switch-wrap" title="เปิด/ปิดการใช้งานในลำดับ">
                <input type="checkbox" class="ios-switch-input" ${p.enabled ? 'checked' : ''} onchange="toggleRoutingStep(${idx}, this.checked)" />
                <span class="ios-switch"></span>
              </label>
            </div>` : ''}
        </div>
      `).join('')}
    </div>
  `;
}

function moveRoutingStep(idx, delta) {
  const list = state.routingOrder || [];
  const next = idx + delta;
  if (next < 0 || next >= list.length) return;
  const tmp = list[idx];
  list[idx] = list[next];
  list[next] = tmp;
  renderRoutingOrderPanel();
}

function toggleRoutingStep(idx, checked) {
  const list = state.routingOrder || [];
  if (!list[idx]) return;
  list[idx].enabled = Boolean(checked);
  renderRoutingOrderPanel();
}

function resetRoutingOrder() {
  const defaults = ['groq', 'gemini', 'colab', 'local'];
  const byId = Object.fromEntries((state.routingOrder || []).map(p => [p.id, p]));
  state.routingOrder = defaults.filter(id => byId[id]).map(id => ({ ...byId[id], enabled: true }));
  renderRoutingOrderPanel();
}

async function saveRoutingOrder() {
  const list = state.routingOrder || [];
  const order = list.map(p => p.id);
  const disabled = list.filter(p => !p.enabled).map(p => p.id);
  if (disabled.length === list.length) {
    toast('ต้องเปิดใช้งานอย่างน้อย 1 ผู้ให้บริการ', 'warning');
    return;
  }
  try {
    const res = await api('/api/routing/order', { method: 'POST', body: JSON.stringify({ order, disabled }) });
    toast(`บันทึกลำดับแล้ว: ${res.order.filter(id => !res.disabled.includes(id)).join(' → ')}`, 'success');
    loadNodesPage();
  } catch (err) { toast(err.message, 'error'); }
}

async function saveFleetGemini() {
  const payload = {
    gemini_enabled: Boolean($('fgm-enabled')?.checked),
    gemini_llm_model: $('fgm-llm')?.value || 'gemini-2.5-flash',
  };
  const key = ($('fgm-key')?.value || '').trim();
  if (key) payload.gemini_api_key = key;
  try {
    await api('/api/gemini/config', { method: 'POST', body: JSON.stringify(payload) });
    toast('บันทึกการตั้งค่า Google AI แล้ว', 'success');
    loadNodesPage();
  } catch (err) { toast(err.message, 'error'); }
}

async function testFleetGemini() {
  const out = $('fgm-test-out');
  const payload = { gemini_llm_model: $('fgm-llm')?.value || 'gemini-2.5-flash' };
  const key = ($('fgm-key')?.value || '').trim();
  if (key) payload.gemini_api_key = key;
  if (out) { out.classList.remove('hidden'); out.textContent = 'กำลังทดสอบ Google AI…'; }
  try {
    const res = await api('/api/gemini/test', { method: 'POST', body: JSON.stringify(payload) });
    const sel = $('fgm-llm');
    if (sel && Array.isArray(res.llm_models) && res.llm_models.length) {
      const cur = sel.value;
      sel.innerHTML = [...new Set([cur, ...res.llm_models])].filter(Boolean).map(m => `<option value="${esc(m)}" ${m === cur ? 'selected' : ''}>${esc(m)}</option>`).join('');
    }
    if (out) out.textContent = `ใช้งานได้ · ${res.models_count} โมเดล · ${Math.round(res.latency_ms || 0)} ms — “${res.reply}”`;
  } catch (err) {
    if (out) out.textContent = `ทดสอบไม่ผ่าน: ${err.message}`;
  }
}

async function testFleetGroq() {
  const out = $('fg-test-out');
  const payload = { groq_llm_model: $('fg-llm')?.value || 'openai/gpt-oss-120b' };
  const key = ($('fg-key')?.value || '').trim();
  if (key) payload.groq_api_key = key;
  if (out) { out.classList.remove('hidden'); out.textContent = 'กำลังทดสอบ Groq API และดึงรายการโมเดล...'; }
  try {
    const res = await api('/api/groq/test', { method: 'POST', body: JSON.stringify(payload) });
    const llmSel = $('fg-llm');
    if (llmSel && Array.isArray(res.llm_models) && res.llm_models.length) {
      const cur = llmSel.value;
      const merged = [...new Set([cur, ...res.llm_models])].filter(Boolean);
      llmSel.innerHTML = merged.map(m => `<option value="${esc(m)}" ${m === cur ? 'selected' : ''}>${esc(m)}</option>`).join('');
    }
    const rl = res.rate_limits || {};
    const rlTxt = rl.limit_tokens ? ` · TPM ${rl.remaining_tokens}/${rl.limit_tokens}` : '';
    if (out) out.textContent = `พร้อมใช้งาน (${res.models_count} โมเดล, ${Math.round(res.latency_ms || 0)}ms${rlTxt}) — "${res.reply}"`;
    toast(`Groq พร้อมใช้งาน (${res.models_count} โมเดล)`, 'success');
  } catch (err) {
    if (out) out.textContent = `ทดสอบไม่สำเร็จ: ${err.message}`;
    toast(`ทดสอบ Groq ไม่สำเร็จ: ${err.message}`, 'error');
  }
}

async function promoteNode(nodeId) {
  try {
    const res = await api(`/api/nodes/${nodeId}/promote`, { method: 'POST' });
    toast(res.message, 'success');
    loadNodesPage();
  } catch (err) { toast(err.message, 'error'); }
}

function openRestartNodeModal(nodeId, nodeName) {
  const n = state.nodes.find(x => x.id === nodeId);
  const colabUrl = n ? buildColabAuthUrl(n) : 'https://colab.research.google.com/';
  openModal(`รีสตาร์ทเครื่อง — ${nodeName}`, `
    <div class="form-stack">
      <div class="bento-card" style="padding:0.9rem;border:1px solid var(--border);background:var(--surface-2);">
        <div style="font-weight:600;margin-bottom:0.25rem;">1. Soft Restart Ollama (ล้าง VRAM / คงเครื่องเดิม)</div>
        <p class="muted small" style="margin:0 0 0.65rem;">รีสตาร์ทเฉพาะ Ollama Server ภายใน Colab เพื่อล้าง VRAM ค้างโดยไม่หลุด WebSocket</p>
        <button class="btn btn-ghost btn-pill btn-sm" onclick="closeModal();powerNode(${nodeId}, 'restart_ollama')">↻ รีสตาร์ท Ollama</button>
      </div>
      <div class="bento-card" style="padding:0.9rem;border:1px solid color-mix(in srgb, var(--ios-red) 30%, transparent);background:color-mix(in srgb, var(--ios-red) 5%, transparent);">
        <div style="font-weight:600;margin-bottom:0.25rem;color:var(--ios-red);">2. Hard Reset Runtime (ตัดเครื่องเก่า -> ดึงเครื่อง Colab ใหม่)</div>
        <p class="muted small" style="margin:0 0 0.65rem;">ตัดการเชื่อมต่อ Runtime ปัจจุบันเพื่อให้ Google Colab จองเครื่อง VM ใหม่ (ทราฟฟิกจะสลับไปเครื่องสำรองอัตโนมัติทันที ไม่มี Downtime)</p>
        <div class="row-gap">
          <button class="btn btn-danger-ghost btn-pill btn-sm" onclick="confirmHardRestart(${nodeId}, '${esc(colabUrl)}')">⚡ รีเซ็ตดึงเครื่องใหม่</button>
        </div>
      </div>
    </div>
  `);
}

async function confirmHardRestart(nodeId, colabUrl) {
  closeModal();
  try {
    const res = await api(`/api/nodes/${nodeId}/power`, { method: 'POST', body: JSON.stringify({ action: 'restart_runtime' }) });
    toast(res.message, 'info');
    loadNodesPage();
    if (colabUrl) window.open(colabUrl, '_blank', 'noopener');
  } catch (err) { toast(err.message, 'error'); }
}

async function powerNode(nodeId, action) {
  try {
    const res = await api(`/api/nodes/${nodeId}/power`, {
      method: 'POST',
      body: JSON.stringify({ action }),
    });
    const kind = res.ok === false ? 'warning' : 'success';
    toast(res.message || `Keep-Alive OK (${res.latency_ms || 0}ms)`, kind);
    loadNodesPage();
  } catch (err) { toast(err.message, 'error'); }
}

async function openNodeModelsModal(nodeId, nodeName) {
  const presetGroups = [
    { title: 'General / Thai (Colab T4 15GB)', models: ['qwen2.5:14b', 'qwen2.5:7b', 'gemma3:12b', 'llama3.1:8b'] },
    { title: 'Vision & OCR (อ่านรูป/เอกสาร)', models: ['qwen2.5vl:7b', 'llama3.2-vision:11b', 'minicpm-v:8b'] },
    { title: 'Coding & Reasoning', models: ['qwen2.5-coder:14b', 'qwen2.5-coder:7b', 'deepseek-r1:14b', 'deepseek-r1:8b'] },
    { title: 'Fast Local Backup (CPU)', models: ['qwen2.5:1.5b', 'qwen2.5-coder:1.5b', 'gemma3:1b'] },
  ];
  openModal(`จัดการโมเดล & Presets — ${nodeName}`, `
    <div class="form-stack">
      <form onsubmit="pullNodeModel(event, ${nodeId})" class="form-stack">
        <div class="field">
          <label>Pull / ดาวน์โหลดโมเดลใหม่ลงเครื่องนี้ (รองรับโมเดลใหญ่ / Vision / OCR / Coding)</label>
          <div class="row-gap" style="flex-wrap:nowrap;">
            <input type="text" id="pull-model-input" class="mono" placeholder="เลือกด้านล่าง หรือพิมพ์ชื่อโมเดล Ollama..." required />
            <button type="submit" class="btn btn-primary btn-pill btn-sm" id="pull-model-btn">Pull Model</button>
          </div>
        </div>
        ${presetGroups.map(g => `
          <div class="preset-cat-title">${esc(g.title)}</div>
          <div class="chip-row">
            ${g.models.map(m => `<button type="button" class="model-chip" onclick="$('pull-model-input').value='${m}'">${m}</button>`).join('')}
          </div>
        `).join('')}
      </form>
      <div class="row-gap" style="justify-content:space-between;margin-top:0.25rem;">
        <span class="small muted">โมเดลที่ติดตั้งแล้วบน Node</span>
        <button type="button" class="btn btn-ghost btn-pill btn-xs" onclick="refreshNodeModels(${nodeId})">รีเฟรชรายการ</button>
      </div>
      <div id="node-models-list" class="ios-settings-group"><div class="muted small center" style="padding:1rem;">กำลังโหลดรายการโมเดล...</div></div>
    </div>
  `);
  refreshNodeModels(nodeId);
}

async function refreshNodeModels(nodeId) {
  const wrap = $('node-models-list');
  if (!wrap) return;
  try {
    const res = await api(`/api/nodes/${nodeId}/models`);
    const models = res.models || [];
    wrap.innerHTML = models.map(m => `
      <div class="ios-setting-row">
        <div>
          <div class="mono" style="font-weight:600;font-size:0.86rem;">${esc(m.name)}</div>
          <div class="muted small tabular">${m.size_gb ? `${m.size_gb} GB` : ''}${m.parameter_size ? ` • ${esc(m.parameter_size)}` : ''}${m.family ? ` • ${esc(m.family)}` : ''}</div>
        </div>
        <div class="row-gap">
          <button type="button" class="btn btn-ghost btn-pill btn-xs" onclick="warmupNodeModel(${nodeId}, '${esc(m.name)}')">Warm-up</button>
          <button type="button" class="btn btn-danger-ghost btn-pill btn-xs" onclick="deleteNodeModel(${nodeId}, '${esc(m.name)}')">ลบ</button>
        </div>
      </div>
    `).join('') || '<div class="muted small center" style="padding:1rem;">ยังไม่มีโมเดลติดตั้งอยู่</div>';
  } catch (err) {
    wrap.innerHTML = `<div class="muted small center" style="padding:1rem;">${esc(err.message)}</div>`;
  }
}

async function pullNodeModel(e, nodeId) {
  e.preventDefault();
  const model = $('pull-model-input').value.trim();
  if (!model) return;
  const btn = $('pull-model-btn');
  btn.disabled = true;
  btn.textContent = 'กำลัง Pull...';
  toast(`กำลังดาวน์โหลดโมเดล ${model} (อาจใช้เวลา 1–3 นาที)...`, 'info');
  try {
    await api(`/api/nodes/${nodeId}/models/pull`, {
      method: 'POST',
      body: JSON.stringify({ model }),
    });
    toast(`ดาวน์โหลดโมเดล ${model} สำเร็จ!`, 'success');
    $('pull-model-input').value = '';
    refreshNodeModels(nodeId);
    loadNodesPage();
  } catch (err) {
    toast(err.message, 'error');
  } finally {
    btn.disabled = false;
    btn.textContent = 'Pull Model';
  }
}

async function warmupNodeModel(nodeId, model) {
  toast(`กำลัง Warm-up โมเดล ${model}...`, 'info');
  try {
    const res = await api(`/api/nodes/${nodeId}/models/warmup`, {
      method: 'POST',
      body: JSON.stringify({ model }),
    });
    toast(`Warm-up ${model} สำเร็จ (${res.latency_ms} ms)`, 'success');
  } catch (err) { toast(err.message, 'error'); }
}

async function deleteNodeModel(nodeId, model) {
  if (!confirm(`ยืนยันลบโมเดล "${model}" ออกจากเครื่อง Local Ollama?`)) return;
  try {
    await api(`/api/nodes/${nodeId}/models/${encodeURIComponent(model)}`, { method: 'DELETE' });
    toast(`ลบโมเดล ${model} แล้ว`, 'success');
    refreshNodeModels(nodeId);
    loadNodesPage();
  } catch (err) { toast(err.message, 'error'); }
}

function openCreateNodeModal() {
  openModal('เพิ่ม Colab GPU / Local LLM Node', `
    <form onsubmit="submitCreateNode(event)" class="form-stack">
      <div class="form-grid-2">
        <div class="field"><label>ชื่อ Node</label><input type="text" id="cn-name" class="mono" required placeholder="colab-t4-01 หรือ my-local-pc" /></div>
        <div class="field"><label>ประเภทเครื่อง (Node Type)</label>
          <select id="cn-type">
            <option value="colab">Google Colab GPU</option>
            <option value="local">Local PC / Ollama</option>
          </select>
        </div>
      </div>
      <div class="form-grid-2">
        <div class="field"><label>Google Account (Gmail สำหรับ Colab)</label><input type="email" id="cn-gmail" class="mono" placeholder="user@gmail.com" /></div>
        <div class="field"><label>Runtime Tier</label><input type="text" id="cn-tier" value="Free T4" placeholder="Free T4 / Pro L4 / A100 / Local PC" /></div>
      </div>
      <div class="field"><label>Colab Notebook URL (ไม่บังคับ)</label><input type="text" id="cn-nburl" class="mono" placeholder="https://colab.research.google.com/drive/..." /></div>
      <div class="form-grid-2">
        <div class="field"><label>Daily Token Limit</label><input type="number" id="cn-limit" value="500000" min="1000" /></div>
        <div class="field"><label>Priority</label><input type="number" id="cn-prio" value="10" min="1" max="100" /></div>
      </div>
      <button type="submit" class="btn btn-primary btn-pill">สร้าง Node &amp; รับสคริปต์เชื่อมต่อ</button>
    </form>
  `);
}

async function submitCreateNode(e) {
  e.preventDefault();
  try {
    const res = await api('/api/nodes', {
      method: 'POST',
      body: JSON.stringify({
        node_name: $('cn-name').value.trim(),
        node_type: $('cn-type').value,
        google_account: $('cn-gmail').value.trim(),
        runtime_tier: $('cn-tier').value.trim(),
        colab_notebook_url: $('cn-nburl').value.trim(),
        daily_token_limit: Number($('cn-limit').value) || 500000,
        priority: Number($('cn-prio').value) || 10,
      }),
    });
    const snippet = res.colab_snippet || `# Paste into Google Colab Cell\nNODE_SECRET = "${res.node_secret}"\nGATEWAY_URL = "${window.location.origin}"`;
    openModal(`สร้าง Node สำเร็จ — เชื่อมต่อ Colab หรือ Local Ollama`, `
      <p class="muted small">เลือกเชื่อมต่อได้ 2 แบบ: <strong>Local Ollama (Windows/Linux)</strong> ด้วย <code>local-llm-worker.py</code> หรือวางโค้ดลงใน <strong>Google Colab</strong>:</p>
      <div class="row-gap" style="justify-content:space-between;">
        <span class="badge badge-info mono">Secret: ${esc((res.node_secret || '').slice(0, 14))}...</span>
        <div class="row-gap">
          <button class="btn btn-ghost btn-pill btn-sm" onclick="downloadWorkerScript(${res.id})">ดาวน์โหลด local-llm-worker.py</button>
          <button class="btn btn-primary btn-pill btn-sm" onclick="copyText($('colab-snippet-pre').textContent, 'คัดลอก Colab Script แล้ว')">คัดลอก Colab Script</button>
        </div>
      </div>
      <div class="field">
        <label>คำสั่งรันบนเครื่อง Local (Windows PowerShell)</label>
        <pre class="code-block wrap mono">pip install websockets httpx\n$env:NODE_SECRET="${esc(res.node_secret)}"\npython local-llm-worker.py</pre>
      </div>
      <pre class="code-block mono" id="colab-snippet-pre" style="max-height:280px;">${esc(snippet)}</pre>
    `);
    loadNodesPage();
  } catch (err) { toast(err.message, 'error'); }
}

async function toggleNodeMaintenance(id, maint) {
  try {
    await api(`/api/nodes/${id}`, { method: 'PATCH', body: JSON.stringify({ status: maint ? 'MAINTENANCE' : 'ONLINE' }) });
    toast(maint ? 'เปิดโหมด Maintenance แล้ว' : 'เปิดใช้งาน Node แล้ว', 'info');
    loadNodesPage();
  } catch (err) { toast(err.message, 'error'); }
}

async function pingNode(id) {
  toast('กำลัง Ping Node...', 'info');
  try {
    const res = await api(`/api/nodes/${id}/ping`, { method: 'POST' });
    toast(`Ping สำเร็จ (${res.latency_ms} ms)`, 'success');
    loadNodesPage();
  } catch (err) { toast(err.message, 'error'); }
}

async function deleteNode(id) {
  if (!confirm('ยืนยันลบ Colab Node นี้?')) return;
  try {
    await api(`/api/nodes/${id}`, { method: 'DELETE' });
    toast('ลบ Node แล้ว', 'success');
    loadNodesPage();
  } catch (err) { toast(err.message, 'error'); }
}

// ==================== 3. Enhanced API Keys & Quotas (v3) ====================
async function loadKeysPage() {
  try {
    const [res, tokRes] = await Promise.all([
      api('/api/keys'),
      api('/api/tokens/monitor').catch(() => null),
    ]);
    state.keys = res.keys || [];
    const keyTokMap = {};
    if (tokRes?.api_keys) tokRes.api_keys.forEach(x => { keyTokMap[x.id] = x.tokens_today || 0; });

    $('keys-body').innerHTML = state.keys.map(k => {
      const tokUsed = Number(keyTokMap[k.id] || 0);
      const tokLim = Math.max(1, Number(k.daily_token_limit || 200000));
      const pct = Math.min(100, (tokUsed / tokLim) * 100).toFixed(1);
      return `
        <tr>
          <td><strong>${esc(k.name)}</strong><div class="muted small">${esc(k.scopes)}</div></td>
          <td class="mono small">${esc(k.key_prefix)}...</td>
          <td>
            <span class="badge badge-info">${esc(k.target_preference || 'auto')}</span>
            <div class="mono small muted">${esc(k.allowed_models || '*')}</div>
          </td>
          <td style="min-width:140px;">${renderProgressRow(`${tokUsed.toLocaleString()} / ${tokLim.toLocaleString()}`, `${pct}%`, pct)}</td>
          <td class="mono small tabular">${k.rpm_limit} / ${k.rpd_limit}</td>
          <td>
            <label class="ios-switch-wrap">
              <input type="checkbox" class="ios-switch-input" ${k.is_active ? 'checked' : ''} onchange="toggleKeyActive(${k.id}, this.checked)" />
              <span class="ios-switch"></span>
            </label>
          </td>
          <td class="row-gap">
            <button class="btn btn-ghost btn-pill btn-xs" onclick="openEditKeyModal(${k.id})">แก้ไข</button>
            <button class="btn btn-danger-ghost btn-pill btn-xs" onclick="deleteApiKey(${k.id})">Revoke</button>
          </td>
        </tr>
      `;
    }).join('') || '<tr><td colspan="7" class="center muted">ยังไม่มี API Key — กด "+ สร้าง API Key" เพื่อเริ่มต้น</td></tr>';
  } catch (err) { toast(err.message, 'error'); }
}

function openCreateKeyModal() {
  openModal('สร้าง AI Gateway API Key', `
    <form onsubmit="submitCreateKey(event)" class="form-stack">
      <div class="field"><label>ชื่อ API Key</label><input type="text" id="ck-name" required placeholder="เช่น Production Chatbot App" /></div>
      <div class="form-grid-2">
        <div class="field"><label>สิทธิ์ (Scopes)</label>
          <select id="ck-scopes">
            <option value="llm,ocr">LLM + OCR</option>
            <option value="llm">LLM Only</option>
            <option value="ocr">OCR Only</option>
          </select>
        </div>
        <div class="field"><label>Routing Preference</label>
          <select id="ck-target">
            <option value="auto">Auto (Best Available)</option>
            <option value="local">Local PC Only</option>
            <option value="colab">Colab GPU Only</option>
          </select>
        </div>
      </div>
      <div class="form-grid-2">
        <div class="field"><label>Daily Token Limit</label><input type="number" id="ck-tok" value="200000" min="1000" /></div>
        <div class="field"><label>Allowed Models (* = ทั้งหมด)</label><input type="text" id="ck-models" class="mono" value="*" placeholder="* หรือ qwen2.5:1.5b" /></div>
      </div>
      <div class="form-grid-2">
        <div class="field"><label>RPM (ต่อนาที)</label><input type="number" id="ck-rpm" value="60" min="1" /></div>
        <div class="field"><label>RPD (ต่อวัน)</label><input type="number" id="ck-rpd" value="1000" min="1" /></div>
      </div>
      <div class="form-grid-2">
        <div class="field"><label>Allowed IPs (เว้นว่าง = ทุก IP)</label><input type="text" id="ck-ips" class="mono" placeholder="203.0.113.10" /></div>
        <div class="field"><label>CORS Origins</label><input type="text" id="ck-origins" class="mono" value="*" /></div>
      </div>
      <div class="field"><label>อายุ Key (วัน)</label><input type="number" id="ck-exp" value="90" min="1" max="3650" /></div>
      <button type="submit" class="btn btn-primary btn-pill">สร้าง API Key</button>
    </form>
  `);
}

async function submitCreateKey(e) {
  e.preventDefault();
  try {
    const res = await api('/api/keys', {
      method: 'POST',
      body: JSON.stringify({
        name: $('ck-name').value.trim(),
        scopes: $('ck-scopes').value,
        target_preference: $('ck-target').value,
        daily_token_limit: Number($('ck-tok').value) || 200000,
        allowed_models: $('ck-models').value.trim() || '*',
        rpm_limit: Number($('ck-rpm').value) || 60,
        rpd_limit: Number($('ck-rpd').value) || 1000,
        allowed_ips: $('ck-ips').value.trim(),
        allowed_origins: $('ck-origins').value.trim() || '*',
        expires_days: Number($('ck-exp').value) || 90,
      }),
    });
    openModal('สร้าง API Key สำเร็จ — คัดลอกเก็บไว้ทันที', `
      <p class="muted small">API Key นี้จะแสดงเพียงครั้งเดียว กรุณาคัดลอกเก็บไว้ในที่ปลอดภัย:</p>
      <pre class="code-block wrap mono" id="new-gw-key">${esc(res.api_key)}</pre>
      <button class="btn btn-primary btn-pill" onclick="copyText($('new-gw-key').textContent, 'คัดลอก API Key แล้ว')">คัดลอก API Key</button>
    `);
    loadKeysPage();
  } catch (err) { toast(err.message, 'error'); }
}

function openEditKeyModal(keyId) {
  const k = state.keys.find(x => x.id === keyId);
  if (!k) return;
  openModal(`แก้ไข API Key — ${k.name}`, `
    <form onsubmit="submitEditKey(event, ${k.id})" class="form-stack">
      <div class="form-grid-2">
        <div class="field"><label>Routing Preference</label>
          <select id="ek-target">
            <option value="auto" ${(k.target_preference || 'auto') === 'auto' ? 'selected' : ''}>Auto</option>
            <option value="local" ${k.target_preference === 'local' ? 'selected' : ''}>Local Only</option>
            <option value="colab" ${k.target_preference === 'colab' ? 'selected' : ''}>Colab Only</option>
          </select>
        </div>
        <div class="field"><label>Daily Token Limit</label><input type="number" id="ek-tok" value="${k.daily_token_limit || 200000}" min="1000" /></div>
      </div>
      <div class="field"><label>Allowed Models</label><input type="text" id="ek-models" class="mono" value="${esc(k.allowed_models || '*')}" /></div>
      <div class="form-grid-2">
        <div class="field"><label>RPM</label><input type="number" id="ek-rpm" value="${k.rpm_limit || 60}" min="1" /></div>
        <div class="field"><label>RPD</label><input type="number" id="ek-rpd" value="${k.rpd_limit || 1000}" min="1" /></div>
      </div>
      <div class="form-grid-2">
        <div class="field"><label>Allowed IPs</label><input type="text" id="ek-ips" class="mono" value="${esc(k.allowed_ips || '')}" /></div>
        <div class="field"><label>CORS Origins</label><input type="text" id="ek-origins" class="mono" value="${esc(k.allowed_origins || '*')}" /></div>
      </div>
      <button type="submit" class="btn btn-primary btn-pill">บันทึกการเปลี่ยนแปลง</button>
    </form>
  `);
}

async function submitEditKey(e, keyId) {
  e.preventDefault();
  try {
    await api(`/api/keys/${keyId}`, {
      method: 'PATCH',
      body: JSON.stringify({
        target_preference: $('ek-target').value,
        daily_token_limit: Number($('ek-tok').value) || 200000,
        allowed_models: $('ek-models').value.trim() || '*',
        rpm_limit: Number($('ek-rpm').value) || 60,
        rpd_limit: Number($('ek-rpd').value) || 1000,
        allowed_ips: $('ek-ips').value.trim(),
        allowed_origins: $('ek-origins').value.trim() || '*',
      }),
    });
    toast('อัปเดต API Key แล้ว', 'success');
    closeModal();
    loadKeysPage();
  } catch (err) { toast(err.message, 'error'); }
}

async function runExternalApiTest() {
  const key = $('ext-test-key').value.trim();
  const prompt = $('ext-test-prompt').value.trim();
  if (!key) return toast('กรุณาใส่ API Key (sk-gw-...) ก่อนทดสอบ', 'error');
  const btn = $('ext-test-btn');
  const out = $('ext-test-out');
  btn.disabled = true;
  out.classList.remove('hidden');
  out.textContent = 'กำลังส่งคำขอ...';
  const t0 = performance.now();
  try {
    const res = await fetch('/v1/chat/completions', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${key}` },
      body: JSON.stringify({ model: $('chat-model')?.value || 'qwen2.5:1.5b', messages: [{ role: 'user', content: prompt }] }),
    });
    const ms = Math.round(performance.now() - t0);
    const data = await res.json();
    $('ext-test-meta').textContent = `HTTP ${res.status} • ${ms} ms`;
    out.textContent = JSON.stringify(data, null, 2);
  } catch (err) {
    out.textContent = err.message;
  } finally {
    btn.disabled = false;
  }
}

async function toggleKeyActive(id, active) {
  try {
    await api(`/api/keys/${id}`, { method: 'PATCH', body: JSON.stringify({ is_active: active }) });
    toast(active ? 'เปิดใช้งาน Key แล้ว' : 'ระงับ Key ชั่วคราวแล้ว', 'info');
  } catch (err) { toast(err.message, 'error'); loadKeysPage(); }
}

async function deleteApiKey(id) {
  if (!confirm('ยืนยันเพิกถอน (Revoke) API Key นี้ถาวร?')) return;
  try {
    await api(`/api/keys/${id}`, { method: 'DELETE' });
    toast('เพิกถอน API Key แล้ว', 'success');
    loadKeysPage();
  } catch (err) { toast(err.message, 'error'); }
}

// ==================== 4. ChatGPT-Style AI Chatbot Workspace (v3) ====================
function loadSavedChatThreads() {
  try {
    const raw = localStorage.getItem('aigw_chat_threads');
    state.chatThreads = raw ? JSON.parse(raw) : [];
  } catch { state.chatThreads = []; }
  if (!state.chatThreads.length) {
    const id = Date.now();
    state.chatThreads = [{ id, title: 'แชทใหม่', messages: [] }];
    state.activeChatId = id;
  } else if (!state.activeChatId || !state.chatThreads.some(t => t.id === state.activeChatId)) {
    state.activeChatId = state.chatThreads[0].id;
  }
}

function saveChatThreads() {
  try {
    const slim = state.chatThreads.slice(0, 30).map(t => ({
      ...t,
      messages: (t.messages || []).map(m => (m.image_url && m.image_url.startsWith('data:') ? { ...m, image_url: '', content: m.content || '[รูปภาพที่สร้างในเซสชันก่อนหน้า]' } : m)),
    }));
    localStorage.setItem('aigw_chat_threads', JSON.stringify(slim));
  } catch {}
}

function getActiveThread() {
  return state.chatThreads.find(t => t.id === state.activeChatId) || state.chatThreads[0];
}

function initChatThreads() {
  loadSavedChatThreads();
  renderChatThreadsList();
  renderChatStream();
}

function newChatThread() {
  const id = Date.now();
  state.chatThreads.unshift({ id, title: 'แชทใหม่', messages: [] });
  state.activeChatId = id;
  saveChatThreads();
  renderChatThreadsList();
  renderChatStream();
  $('chat-input')?.focus();
}

function selectChatThread(id) {
  state.activeChatId = id;
  renderChatThreadsList();
  renderChatStream();
  $('chat-threads-sidebar')?.classList.remove('open');
}

function deleteChatThread(id) {
  state.chatThreads = state.chatThreads.filter(t => t.id !== id);
  if (!state.chatThreads.length) newChatThread();
  else {
    if (state.activeChatId === id) state.activeChatId = state.chatThreads[0].id;
    saveChatThreads();
    renderChatThreadsList();
    renderChatStream();
  }
}

function toggleChatThreads() {
  $('chat-threads-sidebar')?.classList.toggle('open');
}

function setChatTarget(target) {
  state.chatTarget = target;
  document.querySelectorAll('[data-target]').forEach(b => b.classList.toggle('active', b.dataset.target === target));
}

function openChatSettingsModal() {
  openModal('ตั้งค่า Chatbot (System Prompt & Temperature)', `
    <div class="form-stack">
      <div class="field">
        <label>Temperature (<span id="cs-temp-val">${state.chatTemp}</span>)</label>
        <input type="range" id="cs-temp" min="0" max="1.5" step="0.1" value="${state.chatTemp}" oninput="$('cs-temp-val').textContent=this.value" />
      </div>
      <div class="field">
        <label>System Prompt</label>
        <textarea id="cs-sys" rows="3" placeholder="You are a helpful Thai & English AI assistant.">${esc(state.chatSystem)}</textarea>
      </div>
      <button class="btn btn-primary btn-pill" onclick="saveChatSettings()">บันทึก</button>
    </div>
  `);
}

function saveChatSettings() {
  state.chatTemp = Number($('cs-temp').value) || 0.7;
  state.chatSystem = $('cs-sys').value.trim();
  closeModal();
  toast('บันทึกการตั้งค่าแชทแล้ว', 'success');
}

function renderChatThreadsList() {
  const wrap = $('chat-threads-list');
  if (!wrap) return;
  wrap.innerHTML = state.chatThreads.map(t => `
    <div class="chat-thread-item ${t.id === state.activeChatId ? 'active' : ''}" onclick="selectChatThread(${t.id})">
      <span class="chat-thread-title">${esc(t.title || 'แชทใหม่')}</span>
      <button class="chat-thread-del" onclick="event.stopPropagation();deleteChatThread(${t.id})" aria-label="ลบ">&times;</button>
    </div>
  `).join('');
}

// Rich safe GFM Markdown renderer: tables, headings, lists, blockquotes, code, Mermaid, Chart.js
const _chatChartInstances = [];
const _chatPendingVisuals = { charts: {}, mermaids: {} };

function _renderInlineMd(s) {
  let out = esc(s);
  out = out.replace(/`([^`\n]+)`/g, '<code class="inline-code mono">$1</code>');
  out = out.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
  out = out.replace(/~~([^~\n]+)~~/g, '<del>$1</del>');
  out = out.replace(/\*([^*\n]+)\*/g, '<em>$1</em>');
  out = out.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener" class="md-link">$1</a>');
  return out;
}

function renderMarkdown(raw) {
  const blocks = [];
  let text = String(raw || '').replace(/```([a-zA-Z0-9_-]*)\r?\n([\s\S]*?)```/g, (_, lang, code) => {
    const idx = blocks.length;
    blocks.push({ lang: (lang || 'code').toLowerCase(), code: code.replace(/\n$/, '') });
    return `\n\n__MDBLOCK_${idx}__\n\n`;
  });

  const lines = text.replace(/\r\n/g, '\n').split('\n');
  const htmlParts = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();

    if (!trimmed) { i++; continue; }

    // Block placeholder
    const bm = trimmed.match(/^__MDBLOCK_(\d+)__$/);
    if (bm) {
      htmlParts.push(`__MDBLOCK_${bm[1]}__`);
      i++; continue;
    }

    // Horizontal rule
    if (/^(-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
      htmlParts.push('<hr class="md-hr" />');
      i++; continue;
    }

    // Headings
    const hm = trimmed.match(/^(#{1,4})\s+(.*)$/);
    if (hm) {
      const lvl = hm[1].length;
      htmlParts.push(`<h${lvl} class="md-h md-h${lvl}">${_renderInlineMd(hm[2])}</h${lvl}>`);
      i++; continue;
    }

    // GFM Table
    if (trimmed.includes('|') && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*\|?\s*$/.test(lines[i + 1])) {
      const splitRow = r => r.trim().replace(/^\|/, '').replace(/\|$/, '').split('|').map(c => c.trim());
      const headers = splitRow(line);
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].trim().includes('|') && !lines[i].trim().startsWith('__MDBLOCK_')) {
        rows.push(splitRow(lines[i]));
        i++;
      }
      const thead = `<thead><tr>${headers.map(h => `<th>${_renderInlineMd(h)}</th>`).join('')}</tr></thead>`;
      const tbody = `<tbody>${rows.map(r => `<tr>${headers.map((_, ci) => `<td>${_renderInlineMd(r[ci] ?? '')}</td>`).join('')}</tr>`).join('')}</tbody>`;
      htmlParts.push(`<div class="md-table-wrap"><table class="md-table">${thead}${tbody}</table></div>`);
      continue;
    }

    // Blockquote
    if (/^>\s?/.test(trimmed)) {
      const q = [];
      while (i < lines.length && /^>\s?/.test(lines[i].trim())) {
        q.push(_renderInlineMd(lines[i].trim().replace(/^>\s?/, '')));
        i++;
      }
      htmlParts.push(`<blockquote class="md-quote">${q.join('<br>')}</blockquote>`);
      continue;
    }

    // Unordered list
    if (/^[-*+]\s+/.test(trimmed)) {
      const items = [];
      while (i < lines.length && /^[-*+]\s+/.test(lines[i].trim())) {
        items.push(`<li>${_renderInlineMd(lines[i].trim().replace(/^[-*+]\s+/, ''))}</li>`);
        i++;
      }
      htmlParts.push(`<ul class="md-ul">${items.join('')}</ul>`);
      continue;
    }

    // Ordered list
    if (/^\d+\.\s+/.test(trimmed)) {
      const items = [];
      while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) {
        items.push(`<li>${_renderInlineMd(lines[i].trim().replace(/^\d+\.\s+/, ''))}</li>`);
        i++;
      }
      htmlParts.push(`<ol class="md-ol">${items.join('')}</ol>`);
      continue;
    }

    // Paragraph (gather until blank line or block start)
    const para = [];
    while (i < lines.length) {
      const cur = lines[i].trim();
      if (!cur || /^__MDBLOCK_\d+__$/.test(cur) || /^(#{1,4})\s+/.test(cur) || /^(-{3,}|\*{3,})$/.test(cur) || /^[-*+]\s+/.test(cur) || /^\d+\.\s+/.test(cur) || /^>\s?/.test(cur)) break;
      if (cur.includes('|') && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*\|?\s*$/.test(lines[i + 1])) break;
      para.push(_renderInlineMd(lines[i]));
      i++;
    }
    if (para.length) htmlParts.push(`<p class="md-p">${para.join('<br>')}</p>`);
  }

  let html = htmlParts.join('');
  blocks.forEach((b, idx) => {
    const uid = `${Date.now()}-${idx}-${Math.floor(Math.random() * 99999)}`;
    let blockHtml = '';
    if (b.lang === 'mermaid') {
      const mid = `mdm-${uid}`;
      _chatPendingVisuals.mermaids[mid] = b.code;
      blockHtml = `<div class="md-mermaid-wrap"><div class="md-visual-head"><span>Mermaid Diagram</span><button type="button" class="btn btn-ghost btn-pill btn-xs" onclick="copyText(_chatPendingVisuals.mermaids['${mid}']||'','คัดลอกโค้ด Mermaid แล้ว')">คัดลอก</button></div><div class="md-mermaid-body" id="${mid}"><span class="muted small">กำลังเรนเดอร์แผนภาพ...</span></div></div>`;
    } else if (b.lang === 'chart' || b.lang === 'chartjs') {
      const cid = `mdc-${uid}`;
      _chatPendingVisuals.charts[cid] = b.code;
      blockHtml = `<div class="md-chart-wrap"><div class="md-visual-head"><span>Chart Visualization</span></div><div class="md-chart-canvas-box"><canvas id="${cid}"></canvas></div></div>`;
    } else {
      const cid = `mdcode-${uid}`;
      blockHtml = `<div class="md-code-wrap"><div class="md-code-head"><span class="mono">${esc(b.lang)}</span><button type="button" class="btn btn-ghost btn-pill btn-xs" onclick="copyText($('${cid}').textContent,'คัดลอกโค้ดแล้ว')">คัดลอก</button></div><pre class="mono" id="${cid}">${esc(b.code)}</pre></div>`;
    }
    html = html.replace(`__MDBLOCK_${idx}__`, blockHtml);
  });
  return html;
}

async function hydrateChatVisuals() {
  // Clean up old charts before recreating
  while (_chatChartInstances.length) {
    try { _chatChartInstances.pop().destroy(); } catch {}
  }
  const dark = document.documentElement.getAttribute('data-theme') === 'dark';

  // Hydrate Chart.js canvases
  document.querySelectorAll('#chat-stream canvas[id^="mdc-"]').forEach(canvas => {
    const raw = _chatPendingVisuals.charts[canvas.id];
    if (!raw || typeof Chart === 'undefined') return;
    try {
      const cfg = JSON.parse(raw);
      cfg.options = cfg.options || {};
      cfg.options.responsive = true;
      cfg.options.maintainAspectRatio = false;
      const tickColor = dark ? '#cbd5e1' : '#475569';
      const gridColor = dark ? 'rgba(255,255,255,0.08)' : 'rgba(15,23,42,0.08)';
      if (cfg.type !== 'pie' && cfg.type !== 'doughnut' && cfg.type !== 'polarArea') {
        cfg.options.scales = cfg.options.scales || {};
        cfg.options.scales.x = { ...(cfg.options.scales.x || {}), ticks: { color: tickColor }, grid: { color: gridColor } };
        cfg.options.scales.y = { ...(cfg.options.scales.y || {}), ticks: { color: tickColor }, grid: { color: gridColor } };
      }
      cfg.options.plugins = { ...(cfg.options.plugins || {}), legend: { ...(cfg.options.plugins?.legend || {}), labels: { color: tickColor } } };
      _chatChartInstances.push(new Chart(canvas.getContext('2d'), cfg));
    } catch (e) {
      const box = canvas.parentElement;
      if (box) box.innerHTML = `<pre class="mono small" style="margin:0;white-space:pre-wrap;">${esc(raw)}</pre>`;
    }
  });

  // Hydrate Mermaid SVGs
  const mermaidNodes = document.querySelectorAll('#chat-stream .md-mermaid-body[id^="mdm-"]');
  if (mermaidNodes.length && typeof mermaid !== 'undefined') {
    try {
      mermaid.initialize({ startOnLoad: false, theme: dark ? 'dark' : 'neutral', securityLevel: 'strict' });
    } catch {}
    for (const el of mermaidNodes) {
      const code = _chatPendingVisuals.mermaids[el.id];
      if (!code) continue;
      try {
        const { svg } = await mermaid.render(`${el.id}-svg`, code);
        el.innerHTML = svg;
      } catch (e) {
        el.innerHTML = `<pre class="mono small" style="margin:0;white-space:pre-wrap;">${esc(code)}</pre>`;
      }
    }
  }
}

function toggleChatImageMode(force) {
  state.chatImageMode = typeof force === 'boolean' ? force : !state.chatImageMode;
  if (state.chatImageMode) toggleChatVideoMode(false);
  $('chat-image-mode-bar')?.classList.toggle('hidden', !state.chatImageMode);
  $('chat-img-btn')?.classList.toggle('is-active', Boolean(state.chatImageMode));
  const inp = $('chat-input');
  if (inp) {
    inp.placeholder = state.chatImageMode
      ? 'อธิบายรูปภาพที่ต้องการสร้าง... (เช่น ไอคอน AI สไตล์มินิมอลโทนสีขาวดำ)'
      : 'ถามอะไรก็ได้, /image สร้างรูป หรือ /video สร้างวีดีโอโฆษณา...';
    if (state.chatImageMode) inp.focus();
  }
}

function toggleChatVideoMode(force) {
  state.chatVideoMode = typeof force === 'boolean' ? force : !state.chatVideoMode;
  if (state.chatVideoMode && state.chatImageMode) {
    state.chatImageMode = false;
    $('chat-image-mode-bar')?.classList.add('hidden');
    $('chat-img-btn')?.classList.remove('is-active');
  }
  $('chat-video-mode-bar')?.classList.toggle('hidden', !state.chatVideoMode);
  $('chat-vid-btn')?.classList.toggle('is-active', Boolean(state.chatVideoMode));
  const inp = $('chat-input');
  if (inp) {
    inp.placeholder = state.chatVideoMode
      ? 'อธิบายไอเดียวีดีโอโฆษณา... (AI จะแต่ง Prompt ภาษาอังกฤษให้ก่อนส่งไป Colab Wan2.1)'
      : 'ถามอะไรก็ได้, /image สร้างรูป หรือ /video สร้างวีดีโอโฆษณา...';
    if (state.chatVideoMode) inp.focus();
  }
}

function renderChatStream() {
  const wrap = $('chat-stream');
  if (!wrap) return;
  const thread = getActiveThread();
  if (!thread || !thread.messages.length) {
    wrap.innerHTML = `
      <div class="chat-empty-modern">
        <div class="chat-empty-emblem">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2L2 7l10 5 10-5-10-5z"/><path d="M2 17l10 5 10-5"/><path d="M2 12l10 5 10-5"/></svg>
        </div>
        <h3 class="chat-empty-title">วันนี้ให้ AI ช่วยอะไรดีครับ?</h3>
        <p class="muted small chat-empty-sub">รองรับตาราง · กราฟ Chart.js · แผนภาพ Mermaid · สร้างรูปภาพด้วย Google AI</p>
        <div class="chat-prompt-grid">
          <button class="chat-prompt-card" onclick="$('chat-input').value='สร้างตารางเปรียบเทียบ Groq, Google AI Gemini และ Ollama Local พร้อมแผนภาพ Mermaid ขั้นตอนการเลือกโมเดล';sendChatMessage()">
            <span class="cpc-title">ตาราง + แผนภาพ</span>
            <span class="cpc-desc">เปรียบเทียบ LLM พร้อม Mermaid Diagram</span>
          </button>
          <button class="chat-prompt-card" onclick="$('chat-input').value='สร้างกราฟแท่งเปรียบเทียบยอดขาย Q1-Q4 (Q1=120, Q2=185, Q3=150, Q4=240) ด้วย Chart.js JSON block';sendChatMessage()">
            <span class="cpc-title">กราฟ Visualization</span>
            <span class="cpc-desc">สร้างกราฟโต้ตอบด้วย Chart.js</span>
          </button>
          <button class="chat-prompt-card" onclick="$('chat-input').value='/image Modern minimalist workspace desk with laptop and warm natural light, clean editorial photography';sendChatMessage()">
            <span class="cpc-title">สร้างรูปภาพ AI</span>
            <span class="cpc-desc">ลองคำสั่ง /image ผ่าน Google AI</span>
          </button>
          <button class="chat-prompt-card" onclick="$('chat-input').value='ออกแบบ ER Diagram ระบบจองห้องประชุมด้วย Mermaid erDiagram และตารางคอลัมน์';sendChatMessage()">
            <span class="cpc-title">ER Diagram + Schema</span>
            <span class="cpc-desc">ออกแบบฐานข้อมูลพร้อมรูปผังความสัมพันธ์</span>
          </button>
        </div>
      </div>
    `;
    return;
  }
  wrap.innerHTML = thread.messages.map((m, idx) => {
    const isUser = m.role === 'user';
    if (isUser) {
      return `
        <div class="chat-msg user modern-msg">
          <div class="chat-msg-body">${esc(m.content)}</div>
        </div>
      `;
    }
    const imgHtml = m.image_url
      ? `<div class="chat-gen-img-wrap"><img src="${m.image_url}" alt="Generated image" class="chat-gen-img" /><div class="chat-gen-img-foot"><a href="${m.image_url}" download="ai-image-${idx}.png" class="btn btn-ghost btn-pill btn-xs">ดาวน์โหลดรูป PNG</a></div></div>`
      : '';
    const vidHtml = m.video_url
      ? `<div class="chat-gen-img-wrap chat-gen-vid-wrap"><video controls playsinline preload="metadata" loop muted class="chat-gen-video"><source src="${esc(m.video_url)}" type="video/mp4" /></video><div class="chat-gen-img-foot"><a href="${esc(m.video_url)}" target="_blank" rel="noopener" class="btn btn-ghost btn-pill btn-xs">เปิดแท็บใหม่</a><a href="${esc(m.video_url)}" download="ai-ad-${idx}.mp4" class="btn btn-ghost btn-pill btn-xs">ดาวน์โหลด MP4</a></div></div>`
      : '';
    return `
      <div class="chat-msg assistant modern-msg">
        <div class="chat-msg-row">
          <div class="chat-ai-avatar" aria-hidden="true">AI</div>
          <div class="chat-msg-col">
            <div class="chat-msg-body">${m.content ? renderMarkdown(m.content) : ''}${imgHtml}${vidHtml}</div>
            <div class="chat-msg-foot">
              <span class="mono tabular">${esc(m.meta || '')}</span>
              ${m.content ? `<button class="btn btn-ghost btn-pill btn-xs" onclick="copyChatMessage(${idx})">คัดลอก</button>` : ''}
              ${idx === thread.messages.length - 1 ? `<button class="btn btn-ghost btn-pill btn-xs" onclick="regenerateLastReply()">ตอบใหม่</button>` : ''}
            </div>
          </div>
        </div>
      </div>
    `;
  }).join('') + (state.chatSending ? `<div class="chat-msg assistant modern-msg"><div class="chat-msg-row"><div class="chat-ai-avatar" aria-hidden="true">AI</div><div class="chat-msg-col"><div class="chat-msg-body"><div class="typing-dots"><span></span><span></span><span></span></div></div></div></div></div>` : '');
  wrap.scrollTop = wrap.scrollHeight;
  hydrateChatVisuals();
}

function copyChatMessage(idx) {
  const m = getActiveThread()?.messages?.[idx];
  if (m) copyText(m.content, 'คัดลอกข้อความแล้ว');
}

function autoGrowChatInput(el) {
  el.style.height = 'auto';
  el.style.height = Math.min(140, el.scrollHeight) + 'px';
}

function onChatInputKeydown(e) {
  if (e.key === 'Enter' && !e.shiftKey) {
    e.preventDefault();
    sendChatMessage();
  }
}

async function loadPlaygroundModels(showToast = false) {
  try {
    const res = await api('/v1/models');
    const list = res.data || [];
    const sel = $('chat-model');
    if (list.length && sel) {
      const prev = sel.value;
      sel.innerHTML = list.map(m => `<option value="${esc(m.id)}">${esc(m.id)}</option>`).join('');
      if (list.some(m => m.id === prev)) sel.value = prev;
    }
    if (showToast) toast(`โหลดรายการโมเดล ${list.length} รายการแล้ว`, 'success');
  } catch {}
}

async function sendChatMessage(overridePrompt = null) {
  if (state.chatSending) return;
  const inp = $('chat-input');
  const prompt = overridePrompt !== null ? overridePrompt : (inp?.value || '').trim();
  if (!prompt) return;

  const thread = getActiveThread();
  if (overridePrompt === null) {
    if (inp) { inp.value = ''; inp.style.height = 'auto'; }
    thread.messages.push({ role: 'user', content: prompt });
    if (thread.title === 'แชทใหม่') thread.title = prompt.slice(0, 32);
    saveChatThreads();
    renderChatThreadsList();
  }

  state.chatSending = true;
  if ($('chat-send-btn')) $('chat-send-btn').disabled = true;
  renderChatStream();

  // Video ad generation via /video command or Video Mode toggle
  const vidCmdMatch = prompt.match(/^\/(video|vid|ad)\s+([\s\S]+)$/i);
  if (vidCmdMatch || state.chatVideoMode) {
    const vidPrompt = vidCmdMatch ? vidCmdMatch[2].trim() : prompt;
    const aspectRatio = $('chat-video-aspect')?.value || '16:9';
    if ($('chat-status-foot')) $('chat-status-foot').textContent = `กำลังสร้างวีดีโอโฆษณา (${aspectRatio}) บน colab-video-ads... อาจใช้เวลา 1–3 นาที`;
    try {
      const res = await api('/api/chat/video', {
        method: 'POST',
        body: JSON.stringify({ prompt: vidPrompt, aspect_ratio: aspectRatio, enhance_prompt: true }),
      });
      const meta = `${res.node_name} · ${res.model} · ${res.duration_s || '-'}s · ${Math.round((res.latency_ms || 0) / 1000)}s`;
      const caption = res.enhanced_prompt && res.enhanced_prompt !== vidPrompt
        ? `**Prompt โฆษณาที่ปรับแต่งให้:**\n> ${res.enhanced_prompt}`
        : '';
      thread.messages.push({ role: 'assistant', content: caption, video_url: res.video_url, meta });
      saveChatThreads();
      if ($('chat-status-foot')) $('chat-status-foot').textContent = `สร้างวีดีโอสำเร็จ • ${meta}`;
    } catch (err) {
      thread.messages.push({ role: 'assistant', content: `สร้างวีดีโอไม่สำเร็จ: ${err.message}`, meta: 'error' });
      if ($('chat-status-foot')) $('chat-status-foot').textContent = `ผิดพลาด: ${err.message}`;
      toast(err.message, 'error');
    } finally {
      state.chatSending = false;
      if ($('chat-send-btn')) $('chat-send-btn').disabled = false;
      renderChatStream();
      inp?.focus();
    }
    return;
  }

  // Image generation via /image command or Image Mode toggle
  const imgCmdMatch = prompt.match(/^\/(image|img)\s+([\s\S]+)$/i);
  if (imgCmdMatch || state.chatImageMode) {
    const imgPrompt = imgCmdMatch ? imgCmdMatch[2].trim() : prompt;
    if ($('chat-status-foot')) $('chat-status-foot').textContent = 'กำลังสร้างรูปภาพด้วย Google AI (gemini-2.5-flash-image)...';
    try {
      const res = await api('/api/chat/image', {
        method: 'POST',
        body: JSON.stringify({ prompt: imgPrompt, model: 'gemini-2.5-flash-image' }),
      });
      const meta = `${res.model} • ${Math.round(res.latency_ms || 0)} ms`;
      thread.messages.push({ role: 'assistant', content: res.text || '', image_url: res.image_url, meta });
      saveChatThreads();
      if ($('chat-status-foot')) $('chat-status-foot').textContent = `สร้างรูปสำเร็จ • ${meta}`;
    } catch (err) {
      thread.messages.push({ role: 'assistant', content: `สร้างรูปไม่สำเร็จ: ${err.message}`, meta: 'error' });
      if ($('chat-status-foot')) $('chat-status-foot').textContent = `ผิดพลาด: ${err.message}`;
      toast(err.message, 'error');
    } finally {
      state.chatSending = false;
      if ($('chat-send-btn')) $('chat-send-btn').disabled = false;
      renderChatStream();
      inp?.focus();
    }
    return;
  }

  const model = $('chat-model')?.value || 'qwen2.5:1.5b';
  if ($('chat-status-foot')) $('chat-status-foot').textContent = `กำลังคิดคำตอบด้วย ${model} (${state.chatTarget})...`;

  const visualHint = 'This chat UI natively renders GitHub-flavored Markdown tables, Mermaid diagrams (fenced ```mermaid blocks), and interactive Chart.js charts (fenced ```chart blocks containing valid JSON {type, data, options}). Use them whenever presenting structured comparisons, schemas, flows, or numeric data.';
  const sysText = state.chatSystem ? `${state.chatSystem}\n\n${visualHint}` : visualHint;
  const messages = [{ role: 'system', content: sysText }];
  thread.messages.forEach(m => { if (m.content) messages.push({ role: m.role, content: m.content }); });

  const t0 = performance.now();
  try {
    const res = await api('/v1/chat/completions', {
      method: 'POST',
      body: JSON.stringify({
        model,
        messages,
        temperature: state.chatTemp,
        target_node_type: state.chatTarget,
        stream: false,
      }),
    });
    const ms = Math.round(performance.now() - t0);
    const content = res.choices?.[0]?.message?.content ?? JSON.stringify(res, null, 2);
    const tokens = res.usage?.total_tokens ?? '-';
    const meta = `${res.model || model} • ${tokens} tokens • ${ms} ms`;
    thread.messages.push({ role: 'assistant', content, meta });
    saveChatThreads();
    if ($('chat-status-foot')) $('chat-status-foot').textContent = `ตอบกลับสำเร็จ • ${meta}`;
  } catch (err) {
    thread.messages.push({ role: 'assistant', content: `เกิดข้อผิดพลาด: ${err.message}`, meta: 'error' });
    if ($('chat-status-foot')) $('chat-status-foot').textContent = `ผิดพลาด: ${err.message}`;
    toast(err.message, 'error');
  } finally {
    state.chatSending = false;
    if ($('chat-send-btn')) $('chat-send-btn').disabled = false;
    renderChatStream();
    inp?.focus();
  }
}

async function openVideoGalleryModal() {
  openModal('คลังวีดีโอโฆษณาที่สร้างแล้ว', '<div class="muted small center" style="padding:1.5rem;">กำลังโหลดรายการวีดีโอ...</div>');
  try {
    const res = await api('/api/media/videos');
    const vids = res.videos || [];
    if (!vids.length) {
      openModal('คลังวีดีโอโฆษณาที่สร้างแล้ว', '<div class="muted small center" style="padding:1.5rem;">ยังไม่มีวีดีโอที่สร้าง — ลองพิมพ์ <code>/video ...</code> ในแชท</div>');
      return;
    }
    const html = `
      <div class="vid-gallery-grid">
        ${vids.map((v, i) => `
          <div class="vid-gallery-card">
            <video controls playsinline preload="metadata" loop muted class="vid-gallery-player">
              <source src="${esc(v.video_url)}" type="video/mp4" />
            </video>
            <div class="vid-gallery-meta">
              <div class="small" style="font-weight:600;">${esc(v.prompt || v.filename)}</div>
              <div class="muted small">${esc(v.created_at)} · ${v.size_kb} KB</div>
              <div class="row-gap" style="margin-top:6px;">
                <button class="btn btn-ghost btn-pill btn-xs" onclick="insertVideoIntoChat('${esc(v.video_url)}', ${i}, '${esc(v.prompt || '')}')">ส่งเข้าแชท</button>
                <a href="${esc(v.video_url)}" download="${esc(v.filename)}" class="btn btn-primary btn-pill btn-xs">ดาวน์โหลด MP4</a>
                <button class="btn btn-danger-ghost btn-pill btn-xs" onclick="deleteGeneratedVideo('${esc(v.filename)}')">ลบ</button>
              </div>
            </div>
          </div>
        `).join('')}
      </div>
    `;
    openModal(`คลังวีดีโอโฆษณาที่สร้างแล้ว (${vids.length})`, html);
  } catch (err) {
    openModal('คลังวีดีโอโฆษณาที่สร้างแล้ว', `<div class="small" style="color:var(--ios-red);">โหลดไม่สำเร็จ: ${esc(err.message)}</div>`);
  }
}

async function deleteGeneratedVideo(filename) {
  if (!confirm(`ต้องการลบวีดีโอ "${filename}" ใช่หรือไม่?`)) return;
  try {
    await api(`/api/media/videos/${encodeURIComponent(filename)}`, { method: 'DELETE' });
    // Also remove stale references in local chat threads
    const targetUrl = `/api/media/videos/${filename}`;
    (state.chatThreads || []).forEach(t => {
      (t.messages || []).forEach(m => {
        if (m.video_url === targetUrl) {
          m.video_url = '';
          m.content = (m.content ? m.content + '\n\n' : '') + '*(วีดีโอนี้ถูกลบแล้ว)*';
        }
      });
    });
    saveChatThreads();
    renderChatStream();
    toast('ลบวีดีโอเรียบร้อยแล้ว', 'success');
    openVideoGalleryModal();
  } catch (err) {
    toast(err.message, 'error');
  }
}

function insertVideoIntoChat(url, idx, promptText) {
  const thread = getActiveThread();
  if (!thread) return;
  thread.messages.push({
    role: 'assistant',
    content: promptText ? `**วีดีโอจากคลัง:** ${promptText}` : '**วีดีโอจากคลัง**',
    video_url: url,
    meta: 'wan2.1-t2v-1.3b • คลังวีดีโอ',
  });
  saveChatThreads();
  closeModal();
  renderChatStream();
}

function regenerateLastReply() {
  const thread = getActiveThread();
  if (!thread || thread.messages.length < 2) return;
  if (thread.messages[thread.messages.length - 1].role === 'assistant') {
    thread.messages.pop();
  }
  const lastUser = thread.messages[thread.messages.length - 1];
  if (lastUser && lastUser.role === 'user') {
    sendChatMessage(lastUser.content);
  }
}

async function handleChatOcrAttach(input) {
  const file = input.files?.[0];
  if (!file) return;
  const fd = new FormData();
  fd.append('file', file);
  toast(`กำลังสกัดข้อความ OCR จาก ${file.name}...`, 'info');
  try {
    const res = await api('/v1/ocr/extract', { method: 'POST', body: fd });
    const extracted = res.text || JSON.stringify(res, null, 2);
    const thread = getActiveThread();
    thread.messages.push({ role: 'user', content: `[OCR: ${file.name}]` });
    thread.messages.push({ role: 'assistant', content: extracted, meta: 'OCR Extractor' });
    saveChatThreads();
    renderChatStream();
    toast('สกัดข้อความ OCR สำเร็จ', 'success');
  } catch (err) {
    toast(err.message, 'error');
  } finally {
    input.value = '';
  }
}

function switchSnippetLang(lang) {
  state.snippetLang = lang;
  ['curl', 'python', 'js'].forEach(l => $(`snip-${l}`)?.classList.toggle('active', l === lang));
  renderCodeSnippet();
}

function renderCodeSnippet() {
  const base = window.location.origin;
  const el = $('pg-snippet-pre');
  if (!el) return;
  if (state.snippetLang === 'python') {
    el.textContent = `from openai import OpenAI

client = OpenAI(
    base_url="${base}/v1",
    api_key="sk-gw-YOUR_API_KEY",
)

resp = client.chat.completions.create(
    model="llama3",
    messages=[{"role": "user", "content": "สวัสดีจาก Python SDK!"}],
)
print(resp.choices[0].message.content)`;
  } else if (state.snippetLang === 'js') {
    el.textContent = `const res = await fetch("${base}/v1/chat/completions", {
  method: "POST",
  headers: {
    "Content-Type": "application/json",
    "Authorization": "Bearer sk-gw-YOUR_API_KEY",
  },
  body: JSON.stringify({
    model: "llama3",
    messages: [{ role: "user", content: "Hello from JavaScript!" }],
  }),
});
const data = await res.json();
console.log(data.choices[0].message.content);`;
  } else {
    el.textContent = `# OpenAI-Compatible Chat Completions
curl -X POST "${base}/v1/chat/completions" \\
  -H "Content-Type: application/json" \\
  -H "Authorization: Bearer sk-gw-YOUR_API_KEY" \\
  -d '{"model": "llama3", "messages": [{"role": "user", "content": "Hello!"}]}'

# OCR Document Extraction
curl -X POST "${base}/v1/ocr/extract" \\
  -H "Authorization: Bearer sk-gw-YOUR_API_KEY" \\
  -F "file=@invoice.png"`;
  }
}

// ==================== 5. Settings & Admin ====================
async function loadSettingsPage() {
  try {
    const s = await api('/api/admin/settings');
    $('set-lb').value = s.lb_strategy || 'least_latency';
    $('set-wh-type').value = s.alert_webhook_type || 'discord';
    $('set-wh-url').value = s.alert_webhook_url || '';
    $('set-fallback').checked = String(s.fallback_enabled) === 'true' || s.fallback_enabled === true;
    $('set-retention').value = s.retention_days || 30;
    if ($('set-groq-enabled')) {
      $('set-groq-enabled').checked = String(s.groq_enabled) === '1' || String(s.groq_enabled) === 'true' || s.groq_enabled === true;
    }
    if ($('set-groq-key')) $('set-groq-key').value = '';
    if ($('set-groq-key-status')) {
      $('set-groq-key-status').textContent = s.has_groq_api_key
        ? (s.groq_api_key_masked || 'ตั้งค่าแล้ว')
        : 'ยังไม่ได้ตั้งค่า';
    }
    if ($('set-llm-provider')) $('set-llm-provider').value = s.llm_provider || 'auto';
    if ($('set-whisper-provider')) $('set-whisper-provider').value = s.whisper_provider || 'auto';
    if ($('set-groq-llm-model')) $('set-groq-llm-model').value = s.groq_llm_model || 'llama-3.3-70b-versatile';
    if ($('set-groq-whisper-model')) $('set-groq-whisper-model').value = s.groq_whisper_model || 'whisper-large-v3-turbo';
  } catch {}

  if (state.user?.role === 'admin') {
    try {
      const res = await api('/api/admin/users');
      $('admin-users-body').innerHTML = (res.users || []).map(u => `
        <tr>
          <td><strong>${esc(u.username)}</strong><div class="muted small">${esc(u.full_name || '')}</div></td>
          <td class="small">${esc(u.email)}</td>
          <td><span class="badge badge-info">${esc(u.role)}</span></td>
          <td><span class="badge ${u.is_active ? 'badge-success' : 'badge-danger'}">${u.is_active ? 'Active' : 'Disabled'}</span></td>
          <td class="mono small tabular">${esc(u.last_login || '-')}</td>
          <td>${u.id !== state.user.id ? `<button class="btn btn-ghost btn-pill btn-xs" onclick="toggleUserActive(${u.id}, ${u.is_active ? 'false' : 'true'})">${u.is_active ? 'ระงับ' : 'เปิดใช้'}</button>` : '-'}</td>
        </tr>
      `).join('');
    } catch {}
  }
}

async function saveGatewaySettings() {
  const payload = {
    lb_strategy: $('set-lb').value,
    alert_webhook_type: $('set-wh-type').value,
    alert_webhook_url: $('set-wh-url').value.trim(),
    fallback_enabled: $('set-fallback').checked,
    retention_days: Number($('set-retention').value) || 30,
    groq_enabled: $('set-groq-enabled')?.checked ? '1' : '0',
    llm_provider: $('set-llm-provider')?.value || 'auto',
    whisper_provider: $('set-whisper-provider')?.value || 'auto',
    groq_llm_model: ($('set-groq-llm-model')?.value || '').trim() || 'llama-3.3-70b-versatile',
    groq_whisper_model: $('set-groq-whisper-model')?.value || 'whisper-large-v3-turbo',
  };
  const fbKey = $('set-fallback-key').value.trim();
  if (fbKey) payload.fallback_api_key = fbKey;
  const groqKey = ($('set-groq-key')?.value || '').trim();
  if (groqKey) payload.groq_api_key = groqKey;
  try {
    await api('/api/admin/settings', { method: 'PATCH', body: JSON.stringify(payload) });
    toast('บันทึกการตั้งค่าเรียบร้อย', 'success');
    loadSettingsPage();
  } catch (err) { toast(err.message, 'error'); }
}

async function testGroqConnection() {
  const payload = {};
  const groqKey = ($('set-groq-key')?.value || '').trim();
  if (groqKey) payload.groq_api_key = groqKey;
  toast('กำลังทดสอบการเชื่อมต่อ Groq Cloud...', 'info');
  try {
    const res = await api('/api/admin/test-groq', { method: 'POST', body: JSON.stringify(payload) });
    const count = res.models_count != null ? `${res.models_count} โมเดล` : 'เชื่อมต่อแล้ว';
    const ms = res.latency_ms != null ? `${Math.round(res.latency_ms)} ms` : '';
    toast(`Groq Cloud พร้อมใช้งาน (${count}${ms ? ', ' + ms : ''})`, 'success');
  } catch (err) {
    toast(`ทดสอบ Groq ไม่สำเร็จ: ${err.message}`, 'error');
  }
}

async function testAlertWebhook() {
  try {
    const res = await api('/api/admin/test-webhook', { method: 'POST' });
    toast(res.message || 'ส่ง Webhook ทดสอบสำเร็จ', 'success');
  } catch (err) { toast(err.message, 'error'); }
}

async function toggleUserActive(id, active) {
  try {
    await api(`/api/admin/users/${id}`, { method: 'PATCH', body: JSON.stringify({ is_active: active }) });
    toast('อัปเดตสถานะผู้ใช้แล้ว', 'success');
    loadSettingsPage();
  } catch (err) { toast(err.message, 'error'); }
}

// ==================== Colab Whisper GPU Monitor ====================
let whisperPollTimer = null;

function fmtMMSS(sec) {
  const s = Math.max(0, Math.floor(Number(sec || 0)));
  const m = Math.floor(s / 60);
  const r = s % 60;
  return `${String(m).padStart(2, '0')}:${String(r).padStart(2, '0')}`;
}

async function loadWhisperMonitor() {
  const wrap = $('whisper-monitor-list');
  if (!wrap) return;
  try {
    const res = await api('/api/whisper/jobs');
    const jobs = res.jobs || [];
    if (!jobs.length) {
      wrap.innerHTML = `<div class="muted small" style="padding:10px 4px;">ยังไม่มีงานถอดเสียง Whisper ที่รันอยู่ — เมื่ออัปโหลดไฟล์เสียงจาก <strong>sarup.nutthawut.dev</strong> ความคืบหน้าสดบน Colab GPU จะแสดงที่นี่ทันที</div>`;
    } else {
      wrap.innerHTML = jobs.map(j => {
        const isRun = j.status === 'running';
        const pct = Math.max(0, Math.min(100, Number(j.progress_pct || 0)));
        const badgeCls = isRun ? 'badge-blue' : j.status === 'completed' ? 'badge-green' : 'badge-red';
        const statusTxt = isRun ? `กำลังถอดเสียง ${pct}%` : j.status === 'completed' ? 'เสร็จสมบูรณ์' : j.status === 'cancelled' ? 'ถูก Kill แล้ว' : 'ผิดพลาด';
        const durTxt = j.duration_sec > 0 ? `${fmtMMSS(j.processed_sec)} / ${fmtMMSS(j.duration_sec)}` : '';
        const mb = j.size_bytes ? `${(j.size_bytes / (1024 * 1024)).toFixed(1)} MB` : '';
        return `
          <div style="border:1px solid var(--border);border-radius:12px;padding:12px 14px;margin-bottom:10px;background:var(--surface-2, rgba(255,255,255,0.03));">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:6px;">
              <div style="min-width:0;flex:1;">
                <strong style="font-size:0.9rem;">${esc(j.filename || j.job_id)}</strong>
                <span class="muted small mono" style="margin-left:8px;">${esc(j.worker_name || '')} · ${esc(j.device || '')} · ${esc(mb)}</span>
              </div>
              <div style="display:flex;align-items:center;gap:8px;flex-shrink:0;">
                <span class="badge ${badgeCls}">${esc(statusTxt)}</span>
                ${isRun ? `<button class="btn btn-danger btn-pill btn-xs" onclick="killWhisperJob('${esc(j.job_id)}')">Kill</button>` : ''}
              </div>
            </div>
            <div style="height:6px;border-radius:99px;background:rgba(128,128,128,0.2);overflow:hidden;margin:6px 0;">
              <div style="height:100%;width:${pct}%;background:${j.status === 'failed' || j.status === 'cancelled' ? 'var(--ios-red)' : 'var(--ios-green)'};transition:width 0.35s ease;"></div>
            </div>
            <div class="muted small" style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;">
              <span>${esc(j.phase || '')} ${durTxt ? `· ${durTxt}` : ''} ${j.segments_count ? `· ${j.segments_count} ประโยค` : ''}</span>
              <span class="mono">ใช้เวลา ${Math.round(j.elapsed_sec || 0)} วิ</span>
            </div>
            ${j.latest_text ? `<div class="muted small" style="margin-top:4px;font-style:italic;opacity:0.85;">"${esc(j.latest_text)}"</div>` : ''}
          </div>
        `;
      }).join('');
    }
    if (whisperPollTimer) clearTimeout(whisperPollTimer);
    if (res.active_count > 0) {
      whisperPollTimer = setTimeout(loadWhisperMonitor, 3000);
    }
  } catch (err) {
    wrap.innerHTML = `<p class="muted small">ไม่สามารถโหลดข้อมูล Whisper Monitor: ${esc(err.message)}</p>`;
  }
}

async function killWhisperJob(jobId) {
  if (!confirm(`ต้องการสั่ง Kill งานถอดเสียง ${jobId} บน Colab GPU ทันทีใช่หรือไม่?`)) return;
  try {
    await api(`/api/whisper/jobs/${encodeURIComponent(jobId)}/kill`, { method: 'POST' });
    toast('สั่ง Kill งาน Whisper บน Colab GPU เรียบร้อยแล้ว', 'success');
    loadWhisperMonitor();
  } catch (err) {
    toast(`สั่ง Kill ไม่สำเร็จ: ${err.message}`, 'error');
  }
}

async function createDedicatedWhisperNode() {
  try {
    const res = await api('/api/nodes/create-whisper-preset', { method: 'POST' });
    const n = res.node;
    toast(res.created ? `สร้างเครื่อง "${n.node_name}" สำเร็จ! กำลังพาไปหน้า Colab เพื่อโหลด .ipynb` : `มีเครื่อง "${n.node_name}" อยู่แล้ว — พาไปหน้า Colab`, 'success');
    if (typeof switchView === 'function') switchView('nodes');
    if (typeof loadNodes === 'function') loadNodes();
  } catch (err) {
    toast(`สร้างเครื่องไม่สำเร็จ: ${err.message}`, 'error');
  }
}

// ==================== Init ====================
document.addEventListener('keydown', e => {
  if (e.key === 'Escape') { closeDrawer(); closeModal(); }
});

(async function init() {
  const savedTheme = localStorage.getItem('aigw_theme') || 'dark';
  applyThemeUI(savedTheme);
  try {
    const res = await api('/api/auth/me');
    state.user = res.user;
    await bootApp();
    loadWhisperMonitor();
    setInterval(() => {
      if ($('whisper-monitor-list')) loadWhisperMonitor();
    }, 10000);
  } catch {
    showAuth();
  }
})();

// ==================== Vast.ai A100 SXM4 & Drama 4K Pipeline ====================
function toggleDramaStage(btn) {
  const cbId = btn?.dataset?.cb;
  const cb = cbId ? $(cbId) : null;
  if (!cb) return;
  cb.checked = !cb.checked;
  btn.classList.toggle('is-on', cb.checked);
  if (cbId === 'drama-st-lip') {
    $('drama-audio-row')?.classList.toggle('hidden', !cb.checked);
  }
}

async function loadVastPage() {
  try {
    const [res, jobsRes, backendRes] = await Promise.all([
      api('/api/vast/status'),
      api('/api/drama/jobs').catch(() => ({ jobs: [] })),
      api('/api/compute/backend').catch(() => null),
    ]);
    if (backendRes) {
      const activeMode = backendRes.video_compute_backend || 'auto';
      document.querySelectorAll('#vb-segmented .seg-btn').forEach(b => b.classList.toggle('active', b.dataset.backend === activeMode));
      $('vb-dot-vast')?.classList.toggle('is-ok', Boolean(backendRes.vast_online));
      $('vb-dot-colab')?.classList.toggle('is-ok', Boolean(backendRes.colab_video_online));
      if ($('vb-autostop')) $('vb-autostop').checked = Boolean(backendRes.vast_auto_stop_enabled);
      if ($('vb-autostop-min')) $('vb-autostop-min').value = String(backendRes.vast_auto_stop_minutes || 30);
    }
    const cfg = res.config || {};
    const acc = res.account || null;
    const insts = res.instances || [];
    const offers = res.offers || [];
    const fx = Number(res.usd_thb_rate || 34.0);
    state.usdThbRate = fx;
    const thb = usd => `฿${(Number(usd || 0) * fx).toLocaleString('th-TH', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
    const isAdmin = state.user?.role === 'admin';

    if ($('vast-key')) $('vast-key').placeholder = cfg.key_masked || 'วาง Vast.ai API Key';
    if ($('vast-gpu') && cfg.default_gpu) $('vast-gpu').value = cfg.default_gpu;
    if ($('vast-min-vram')) $('vast-min-vram').value = cfg.min_vram_gb || 40;
    if ($('vast-max-price')) $('vast-max-price').value = cfg.max_price || 1.5;
    if ($('vast-disk')) $('vast-disk').value = cfg.disk_gb || 80;

    // Bind lipsync audio toggle once
    const lipCb = $('drama-st-lip');
    if (lipCb && !lipCb.dataset.bound) {
      lipCb.dataset.bound = '1';
      lipCb.addEventListener('change', () => {
        $('drama-audio-row')?.classList.toggle('hidden', !lipCb.checked);
      });
    }

    const cheapestUsd = offers.length ? Number(offers[0].dph_total) : 0;
    const cheapestThb = offers.length ? thb(cheapestUsd) : '—';
    const estHours = (acc && cheapestUsd > 0)
      ? `≈ ${(Number(acc.credit || 0) / cheapestUsd).toFixed(1)} ชม.`
      : '';
    const runningCnt = insts.filter(x => x.status === 'running').length;
    const summaryEl = $('vast-summary-strip');
    if (summaryEl) {
      summaryEl.innerHTML = `
        <div class="vast-kpi-card">
          <div class="vk-label">เครดิตคงเหลือ (THB)</div>
          <div class="vk-value tabular">${acc ? thb(acc.credit || 0) : '—'}</div>
          <div class="vk-sub"><span class="vk-dot ${acc ? 'is-ok' : ''}"></span>${acc ? `$${Number(acc.credit || 0).toFixed(2)}${estHours ? ` · ${estHours}` : ''}` : esc(res.configured ? 'Connected' : 'Not configured')}</div>
        </div>
        <div class="vast-kpi-card">
          <div class="vk-label">เครื่องที่เปิดอยู่</div>
          <div class="vk-value tabular">${insts.length}</div>
          <div class="vk-sub"><span class="vk-dot ${runningCnt > 0 ? 'is-ok' : ''}"></span>${runningCnt} running</div>
        </div>
        <div class="vast-kpi-card">
          <div class="vk-label">GPU เป้าหมาย</div>
          <div class="vk-value">${esc(cfg.default_gpu || 'A100 SXM4')}</div>
          <div class="vk-sub">≥ ${cfg.min_vram_gb || 40} GB VRAM · ${cfg.disk_gb || 80} GB Disk</div>
        </div>
        <div class="vast-kpi-card">
          <div class="vk-label">ราคาถูกสุดต่อชั่วโมง</div>
          <div class="vk-value tabular">${cheapestThb}<small class="vk-unit">${offers.length ? '/ชม.' : ''}</small></div>
          <div class="vk-sub">${offers.length ? `$${cheapestUsd.toFixed(3)}/hr · 1 USD ≈ ฿${fx.toFixed(2)}` : `1 USD ≈ ฿${fx.toFixed(2)}`}</div>
        </div>
      `;
    }

    const instWrap = $('vast-instances-wrap');
    if (instWrap) {
      if (res.error) {
        instWrap.innerHTML = `<div class="vast-empty" style="color:var(--danger);">Vast.ai API error: ${esc(res.error)}</div>`;
      } else if (!insts.length) {
        instWrap.innerHTML = `
          <div class="vast-empty">
            <div class="vast-empty-title">ยังไม่มีเครื่องเช่าที่กำลังทำงาน</div>
            <div class="muted small">เลือกเครื่อง <strong>${esc(cfg.default_gpu || 'A100 SXM4')}</strong> จากตาราง Live Market Offers ด้านล่างเพื่อเปิดใช้งาน Drama 4K Pipeline</div>
          </div>`;
      } else {
        instWrap.innerHTML = `
          <div class="table-wrap"><table class="data-table">
            <thead><tr><th>ID / Label</th><th>GPU</th><th>VRAM</th><th>Status</th><th>Price</th><th>Location</th><th>Actions</th></tr></thead>
            <tbody>${insts.map(x => `
              <tr>
                <td><strong class="mono">${esc(x.label)}</strong><div class="muted small">#${x.id}</div></td>
                <td>${esc(x.gpu_name)} ×${x.num_gpus}</td>
                <td class="tabular">${x.vram_gb} GB</td>
                <td><span class="badge ${x.status === 'running' ? 'badge-success' : 'badge-muted'}">${esc(x.status)}</span></td>
                <td class="mono tabular"><strong>${thb(x.dph_total)}/ชม.</strong><div class="muted small">$${Number(x.dph_total).toFixed(3)}/hr</div></td>
                <td class="small">${esc(x.geolocation || '-')}</td>
                <td>${isAdmin ? `
                  <div class="row-gap">
                    ${x.status === 'running'
                      ? `<button class="btn btn-ghost btn-xs" onclick="vastAction(${x.id}, 'stop')">Stop</button>`
                      : `<button class="btn btn-primary btn-xs" onclick="vastAction(${x.id}, 'start')">Start</button>`}
                    <button class="btn btn-danger-ghost btn-xs" onclick="vastAction(${x.id}, 'destroy')">Destroy</button>
                  </div>` : '—'}
                </td>
              </tr>`).join('')}
            </tbody>
          </table></div>`;
      }
    }

    const offWrap = $('vast-offers-wrap');
    if (offWrap) {
      if (!offers.length) {
        offWrap.innerHTML = `<div class="vast-empty"><div class="vast-empty-title">ไม่พบเครื่องที่ตรงเงื่อนไข</div><div class="muted small">ลองเพิ่ม Max $/hr หรือลด Min VRAM ด้านบนขวาแล้วกดบันทึก</div></div>`;
      } else {
        const bestRelIdx = offers.reduce((bi, o, i) => (i === 0 || (o.reliability >= 98 && o.dph_total < offers[bi].dph_total) ? i : bi), 0);
        offWrap.innerHTML = `
          <div class="table-wrap"><table class="data-table vast-offers-table">
            <thead><tr><th>Offer</th><th>GPU</th><th>Specs</th><th>Reliability</th><th>Bandwidth</th><th>Region</th><th style="text-align:right;">Rate</th><th></th></tr></thead>
            <tbody>${offers.map((o, i) => {
              const dl = o.inet_down_mbps >= 1000 ? `${(o.inet_down_mbps / 1000).toFixed(1)} Gbps` : `${o.inet_down_mbps} Mbps`;
              const relCls = o.reliability >= 98 ? 'is-ok' : (o.reliability >= 95 ? 'is-warn' : '');
              return `
              <tr>
                <td class="mono small muted">#${o.id}</td>
                <td>
                  <div class="vast-gpu-cell"><strong>${esc(o.gpu_name)}</strong>${i === 0 ? '<span class="vast-tag">Cheapest</span>' : (i === bestRelIdx && bestRelIdx !== 0 ? '<span class="vast-tag">Best Value</span>' : '')}</div>
                </td>
                <td class="tabular small">${o.vram_gb} GB VRAM<div class="muted">${o.ram_gb} GB RAM · ${o.cpu_cores} vCPU</div></td>
                <td class="tabular small"><span class="vk-dot ${relCls}"></span>${o.reliability}%</td>
                <td class="tabular small">${dl}</td>
                <td class="small muted">${esc(o.geolocation)}</td>
                <td class="mono tabular" style="text-align:right;"><strong>${thb(o.dph_total)}</strong><span class="muted small">/ชม.</span><div class="muted small">$${Number(o.dph_total).toFixed(3)}/hr</div></td>
                <td style="text-align:right;">${isAdmin ? `<button class="btn btn-primary btn-xs" onclick="launchVastOffer(${o.id}, '${esc(o.gpu_name)}', ${Number(o.dph_total).toFixed(3)})">Launch</button>` : ''}</td>
              </tr>`;
            }).join('')}
            </tbody>
          </table></div>`;
      }
    }

    renderDramaJobs(jobsRes.jobs || []);
    loadVastMonitor();
  } catch (err) {
    toast(err.message, 'error');
  }
}

function renderDramaJobs(jobs) {
  const wrap = $('drama-jobs-wrap');
  if (!wrap) return;
  if (!jobs.length) {
    wrap.innerHTML = `<div class="muted small" style="padding:16px;">ยังไม่มีประวัติการรัน Drama Pipeline</div>`;
    return;
  }
  wrap.innerHTML = `
    <div class="drama-jobs-grid">
      ${jobs.map(j => `
        <div class="drama-job-card">
          ${j.video_url
            ? `<video controls playsinline preload="metadata" loop muted class="drama-job-video"><source src="${esc(j.video_url)}" type="video/mp4" /></video>`
            : j.keyframe_url
              ? `<img src="${esc(j.keyframe_url)}" alt="Keyframe" class="drama-job-video" />`
              : `<div class="drama-job-placeholder muted small">${esc(j.status)}</div>`}
          <div class="drama-job-body">
            <div class="row-gap" style="justify-content:space-between;">
              <span class="badge ${j.status === 'done' ? 'badge-success' : j.status === 'failed' ? 'badge-danger' : 'badge-muted'}">${esc(j.status)}</span>
              <span class="muted small mono">${esc(j.aspect_ratio || '')} ${esc(j.resolution || '')}</span>
            </div>
            <div class="small" style="font-weight:600;margin-top:4px;">${esc((j.prompt || '').slice(0, 90))}</div>
            <div class="muted small">${esc(j.node_name || '')} · ${esc(j.created_at || '')}${j.latency_s ? ` · ${j.latency_s}s` : ''}</div>
            ${j.error ? `<div class="small" style="color:var(--danger);margin-top:4px;">${esc(j.error)}</div>` : ''}
            ${j.video_url ? `<div class="row-gap" style="margin-top:6px;"><a href="${esc(j.video_url)}" download="${esc(j.id)}.mp4" class="btn btn-primary btn-xs">Download MP4</a><a href="${esc(j.video_url)}" target="_blank" rel="noopener" class="btn btn-ghost btn-xs">Open</a></div>` : ''}
          </div>
        </div>
      `).join('')}
    </div>`;
}

async function saveVastConfig() {
  const payload = {
    vast_default_gpu: $('vast-gpu')?.value || 'A100 SXM4',
    vast_min_vram_gb: Number($('vast-min-vram')?.value || 40),
    vast_max_price: Number($('vast-max-price')?.value || 1.5),
    vast_disk_gb: Number($('vast-disk')?.value || 80),
  };
  const key = ($('vast-key')?.value || '').trim();
  if (key) payload.vast_api_key = key;
  try {
    await api('/api/vast/config', { method: 'POST', body: JSON.stringify(payload) });
    if ($('vast-key')) $('vast-key').value = '';
    toast('บันทึกการตั้งค่า Vast.ai แล้ว', 'success');
    loadVastPage();
  } catch (err) { toast(err.message, 'error'); }
}

async function launchVastOffer(offerId, gpuName, price) {
  const fx = Number(state.usdThbRate || 34.0);
  const thbHr = (Number(price) * fx).toFixed(2);
  const disk = Number($('vast-disk')?.value || 80);
  if (!confirm(`ยืนยันเช่าเครื่อง ${gpuName} (Offer #${offerId})\nราคาประมาณ ฿${thbHr}/ชม. ($${price}/hr), Disk ${disk}GB ?\n(Vast.ai จะหักเครดิตตามเวลาจริงที่เปิดเครื่อง)`)) return;
  try {
    const res = await api('/api/vast/instances/launch', {
      method: 'POST',
      body: JSON.stringify({ offer_id: offerId, label: `vast-${gpuName.toLowerCase().replace(/\s+/g, '-')}-drama`, disk_gb: disk }),
    });
    toast(`กำลังเปิดเครื่อง ${res.node_name} — รอ worker ติดตั้งและเชื่อมต่อ ~3–5 นาที`, 'success');
    loadVastPage();
  } catch (err) { toast(err.message, 'error'); }
}

async function vastAction(instanceId, action) {
  const label = action === 'destroy' ? 'ลบเครื่องถาวร (Destroy)' : action === 'stop' ? 'หยุดเครื่อง (Stop)' : 'เปิดเครื่อง (Start)';
  if (action === 'destroy' && !confirm(`ยืนยัน ${label} Instance #${instanceId} ? ข้อมูลบนเครื่องจะหายถาวร`)) return;
  try {
    await api(`/api/vast/instances/${instanceId}/action`, { method: 'POST', body: JSON.stringify({ action }) });
    toast(`สั่ง ${label} เรียบร้อย`, 'success');
    loadVastPage();
  } catch (err) { toast(err.message, 'error'); }
}

async function submitDramaPipeline(e) {
  e.preventDefault();
  const prompt = ($('drama-prompt')?.value || '').trim();
  if (!prompt) return;
  const btn = $('drama-run-btn');
  if (btn) { btn.disabled = true; btn.textContent = 'กำลังรัน Pipeline...'; }
  let audio_base64 = '';
  const f = $('drama-audio-file')?.files?.[0];
  if ($('drama-st-lip')?.checked && f) {
    audio_base64 = await new Promise((resolve) => {
      const r = new FileReader();
      r.onload = () => resolve(String(r.result || ''));
      r.onerror = () => resolve('');
      r.readAsDataURL(f);
    });
  }
  try {
    const res = await api('/api/drama/pipeline', {
      method: 'POST',
      body: JSON.stringify({
        prompt,
        aspect_ratio: $('drama-aspect')?.value || '9:16',
        num_frames: Number($('drama-frames')?.value || 49),
        target_backend: $('drama-backend')?.value === 'auto' ? null : $('drama-backend')?.value,
        enhance_prompt: true,
        stage_keyframe: Boolean($('drama-st-kf')?.checked),
        stage_video: Boolean($('drama-st-vid')?.checked),
        stage_lipsync: Boolean($('drama-st-lip')?.checked),
        stage_upscale_4k: Boolean($('drama-st-4k')?.checked),
        audio_base64,
      }),
    });
    toast(`Drama Pipeline สำเร็จ (${res.job?.resolution || '4K'})!`, 'success');
    loadVastPage();
  } catch (err) {
    toast(err.message, 'error');
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = 'รัน Full Pipeline'; }
  }
}

async function launchCheapestVast(mode = 'cheapest') {
  try {
    const preview = await api('/api/vast/instances/launch-cheapest', {
      method: 'POST',
      body: JSON.stringify({ mode, dry_run: true, min_reliability: mode === 'best_value' ? 98.0 : 92.0 }),
    });
    const o = preview.offer;
    if (!o) { toast('ไม่พบเครื่องที่ตรงเงื่อนไข', 'warning'); return; }
    const label = mode === 'best_value' ? 'Best Value (Reliability ≥ 98%)' : 'ถูกที่สุด';
    const disk = Number($('vast-disk')?.value || 80);
    const fx = Number(state.usdThbRate || 34.0);
    const thbHr = (Number(o.dph_total) * fx).toFixed(2);
    const ok = confirm(
      `ระบบเลือกเครื่อง${label}:\n\n` +
      `• GPU: ${o.gpu_name} (${o.vram_gb} GB VRAM / ${o.ram_gb} GB RAM)\n` +
      `• Offer: #${o.id} · ${o.geolocation}\n` +
      `• Reliability: ${o.reliability}% · Down: ${o.inet_down_mbps} Mbps\n` +
      `• ราคา: ฿${thbHr}/ชม. ($${Number(o.dph_total).toFixed(3)}/hr) · Disk ${disk} GB\n\n` +
      `ยืนยันเปิดเครื่องนี้?`
    );
    if (!ok) return;
    const res = await api('/api/vast/instances/launch-cheapest', {
      method: 'POST',
      body: JSON.stringify({ mode, dry_run: false, min_reliability: mode === 'best_value' ? 98.0 : 92.0, disk_gb: disk }),
    });
    toast(`กำลังเปิด ${res.node_name} ($${Number(o.dph_total).toFixed(3)}/hr) — รอเชื่อมต่อ ~3–5 นาที`, 'success');
    loadVastPage();
  } catch (err) {
    toast(err.message, 'error');
  }
}

async function setComputeBackend(mode) {
  try {
    await api('/api/compute/backend', { method: 'POST', body: JSON.stringify({ video_compute_backend: mode }) });
    document.querySelectorAll('#vb-segmented .seg-btn').forEach(b => b.classList.toggle('active', b.dataset.backend === mode));
    const label = { auto: 'Auto (Vast → Colab)', vast: 'Vast.ai A100 SXM4', colab: 'Google Colab' }[mode] || mode;
    toast(`สลับ Compute Backend เป็น ${label} แล้ว`, 'success');
  } catch (err) {
    toast(err.message, 'error');
  }
}

async function saveComputeGuard() {
  try {
    await api('/api/compute/backend', {
      method: 'POST',
      body: JSON.stringify({
        vast_auto_stop_enabled: Boolean($('vb-autostop')?.checked),
        vast_auto_stop_minutes: Number($('vb-autostop-min')?.value || 30),
      }),
    });
    toast('บันทึกการตั้งค่า Auto-Stop Vast.ai แล้ว', 'success');
  } catch (err) {
    toast(err.message, 'error');
  }
}

// ==================== Vast.ai Live Monitoring ====================
let _vastMonitorChart = null;
let _vastHwChart = null;
let _vastPollTimer = null;

function toggleVastAutoPoll() {
  if (_vastPollTimer) { clearInterval(_vastPollTimer); _vastPollTimer = null; }
  if ($('vast-auto-poll')?.checked) {
    _vastPollTimer = setInterval(() => {
      if (state.currentPage === 'vast') loadVastMonitor();
      else { clearInterval(_vastPollTimer); _vastPollTimer = null; }
    }, 15000);
  }
}

async function loadVastMonitor() {
  const statsEl = $('vast-monitor-stats');
  const alertsEl = $('vast-alerts-wrap');
  try {
    const res = await api('/api/vast/monitor');
    const s = res.summary;
    const fx = Number(res.usd_thb_rate || 34.0);
    const alerts = res.alerts || [];
    if (alertsEl) {
      alertsEl.innerHTML = alerts.map(a => `
        <div class="vast-alert-bar ${a.level === 'danger' ? 'is-danger' : 'is-warn'}">${esc(a.msg)}</div>
      `).join('');
    }
    if (statsEl && s) {
      statsEl.innerHTML = `
        <div class="vm-item"><span class="vm-lbl">Burn Rate</span><strong class="tabular">฿${s.total_dph_thb.toFixed(2)}/ชม.</strong><small class="muted">$${s.total_dph_usd.toFixed(3)}/hr</small></div>
        <div class="vm-item"><span class="vm-lbl">คาดการณ์รายวัน</span><strong class="tabular">฿${s.daily_burn_thb.toLocaleString('th-TH', { maximumFractionDigits: 0 })}/วัน</strong><small class="muted">${s.running_count > 0 ? `≈ ฿${Number(s.monthly_burn_thb).toLocaleString('th-TH')}/เดือน` : 'ยังไม่มีเครื่องรัน'}</small></div>
        <div class="vm-item"><span class="vm-lbl">ชั่วโมงคงเหลือ (Runway)</span><strong class="tabular">${s.est_hours_remaining ? s.est_hours_remaining + ' ชม.' : '—'}</strong><small class="muted">จากเครดิต ฿${s.credit_thb.toFixed(2)}</small></div>
        <div class="vm-item"><span class="vm-lbl">Worker Connected</span><strong class="tabular">${s.workers_online} / ${s.running_count}</strong><small class="muted">${s.running_count > 0 ? 'WS Gateway' : 'Standby'}</small></div>
      `;
    }
    // Render Chart.js credit & burn rate chart
    const hist = res.history || [];
    const canvas = $('vast-monitor-chart');
    if (canvas && typeof Chart !== 'undefined') {
      if (_vastMonitorChart) { _vastMonitorChart.destroy(); _vastMonitorChart = null; }
      const dark = document.documentElement.getAttribute('data-theme') === 'dark';
      const ink = dark ? '#e4e4e7' : '#18181b';
      const muted = dark ? '#71717a' : '#a1a1aa';
      const grid = dark ? 'rgba(255,255,255,0.06)' : 'rgba(9,9,11,0.06)';
      const labels = hist.length ? hist.map(h => h.label) : [new Date().toTimeString().slice(0, 8)];
      const hwCanvas = $('vast-hw-chart');
      if (hwCanvas) {
        if (_vastHwChart) { _vastHwChart.destroy(); _vastHwChart = null; }
        const cpuData = hist.length ? hist.map(h => Number(h.cpu_pct ?? 0)) : [0];
        const ramData = hist.length ? hist.map(h => Number(h.ram_pct ?? 0)) : [0];
        const gpuData = hist.length ? hist.map(h => Number(h.gpu_util ?? 0)) : [0];
        _vastHwChart = new Chart(hwCanvas.getContext('2d'), {
          type: 'line',
          data: {
            labels,
            datasets: [
              { label: 'CPU %', data: cpuData, borderColor: '#2563eb', backgroundColor: 'rgba(37,99,235,0.06)', borderWidth: 1.8, tension: 0.25, fill: false, pointRadius: hist.length <= 2 ? 3 : 1 },
              { label: 'RAM %', data: ramData, borderColor: '#16a34a', backgroundColor: 'rgba(22,163,74,0.06)', borderWidth: 1.8, tension: 0.25, fill: false, pointRadius: hist.length <= 2 ? 3 : 1 },
              { label: 'GPU %', data: gpuData, borderColor: ink, backgroundColor: dark ? 'rgba(255,255,255,0.05)' : 'rgba(9,9,11,0.05)', borderWidth: 1.6, borderDash: [4, 3], tension: 0.25, fill: true, pointRadius: 0 },
            ],
          },
          options: {
            responsive: true, maintainAspectRatio: false,
            interaction: { mode: 'index', intersect: false },
            plugins: { legend: { labels: { color: ink, font: { size: 11 } } } },
            scales: {
              x: { ticks: { color: muted, maxTicksLimit: 7 }, grid: { color: grid } },
              y: { min: 0, max: 100, ticks: { color: muted, maxTicksLimit: 6, callback: v => `${v}%` }, grid: { color: grid } },
            },
          },
        });
      }
      const creditData = hist.length ? hist.map(h => Number((h.credit_usd * fx).toFixed(2))) : [s ? s.credit_thb : 0];
      const rateData = hist.length ? hist.map(h => Number((h.total_dph_usd * fx).toFixed(2))) : [s ? s.total_dph_thb : 0];
      _vastMonitorChart = new Chart(canvas.getContext('2d'), {
        type: 'line',
        data: {
          labels,
          datasets: [
            {
              label: 'เครดิตคงเหลือ (฿)',
              data: creditData,
              borderColor: ink,
              backgroundColor: dark ? 'rgba(255,255,255,0.06)' : 'rgba(9,9,11,0.05)',
              borderWidth: 1.8, tension: 0.25, fill: true, pointRadius: hist.length <= 2 ? 3 : 1.5, yAxisID: 'y',
            },
            {
              label: 'ค่าเช่า (฿/ชม.)',
              data: rateData,
              borderColor: muted,
              borderDash: [4, 3],
              borderWidth: 1.5, tension: 0.2, fill: false, pointRadius: 0, yAxisID: 'y1',
            },
          ],
        },
        options: {
          responsive: true, maintainAspectRatio: false,
          interaction: { mode: 'index', intersect: false },
          plugins: { legend: { labels: { color: ink, font: { size: 11 } } } },
          scales: {
            x: { ticks: { color: muted, maxTicksLimit: 8 }, grid: { color: grid } },
            y: { position: 'left', ticks: { color: muted, maxTicksLimit: 6, callback: v => `฿${Number(v).toFixed(2)}` }, grid: { color: grid } },
            y1: { position: 'right', beginAtZero: true, ticks: { color: muted, maxTicksLimit: 6, callback: v => `฿${Number(v).toFixed(0)}` }, grid: { drawOnChartArea: false } },
          },
        },
      });
    }
    // Live Hardware Bars (CPU, RAM, GPU Util, VRAM) for primary running instance
    const insts = res.instances || [];
    const primary = insts.find(x => x.status === 'running') || null;
    const hwEl = $('vast-hw-bars');
    if (hwEl) {
      if (primary) {
        const cpuPct = Number(primary.live_cpu_pct ?? primary.cpu_util ?? 0);
        const ramUsed = primary.live_ram_used_gb;
        const ramTot = primary.live_ram_total_gb || primary.ram_gb || 0;
        const ramPct = Number(primary.live_ram_pct ?? (ramUsed != null && ramTot ? (ramUsed / ramTot) * 100 : 0));
        const gpuPct = Number(primary.gpu_util ?? 0);
        const vUsed = Number(primary.vram_used_mb || 0);
        const vTot = Number(primary.vram_total_mb || 0);
        const vPct = vTot > 0 ? Math.round((vUsed / vTot) * 1000) / 10 : 0;
        const diskUsed = Number(primary.disk_usage_gb || 0);
        const diskTot = Number(primary.disk_space_gb || 0);
        const diskPct = diskTot > 0 ? Math.round((diskUsed / diskTot) * 1000) / 10 : 0;
        const bar = (lbl, val, pct) => `
          <div class="vhw-item">
            <div class="vhw-head"><span>${lbl}</span><strong class="tabular">${val}</strong></div>
            <div class="bar-track"><div class="bar-fill" style="width:${Math.min(100, Math.max(0, pct))}%;"></div></div>
          </div>`;
        hwEl.innerHTML = [
          bar(`CPU${primary.live_cpu_cores ? ` (${primary.live_cpu_cores}c)` : ''}`, `${cpuPct.toFixed(1)}%`, cpuPct),
          bar('RAM', ramUsed != null ? `${Number(ramUsed).toFixed(1)} / ${Number(ramTot).toFixed(0)} GB` : (ramTot ? `${Number(ramTot).toFixed(0)} GB` : '—'), ramPct),
          bar(`GPU${primary.gpu_temp != null ? ` · ${primary.gpu_temp}°C` : ''}`, `${gpuPct.toFixed(0)}%`, gpuPct),
          bar('VRAM', vTot > 0 ? `${(vUsed / 1024).toFixed(1)} / ${(vTot / 1024).toFixed(0)} GB` : '—', vPct),
          bar('Disk', diskTot > 0 ? `${Number(diskUsed).toFixed(0)} / ${Number(diskTot).toFixed(0)} GB` : '—', diskPct),
        ].join('');
        hwEl.classList.remove('hidden');
      } else {
        hwEl.classList.add('hidden');
        hwEl.innerHTML = '';
      }
    }
    // Enrich active instances table with live CPU, RAM, GPU util, temp & WS badge
    const instWrap = $('vast-instances-wrap');
    const isAdmin = state.user?.role === 'admin';
    if (instWrap && insts.length) {
      instWrap.innerHTML = `
        <div class="table-wrap"><table class="data-table">
          <thead><tr><th>ID / Label</th><th>GPU / VRAM</th><th>CPU / RAM</th><th>Status</th><th>Worker</th><th style="text-align:right;">Rate</th><th>Actions</th></tr></thead>
          <tbody>${insts.map(x => `
            <tr>
              <td><strong class="mono">${esc(x.label)}</strong><div class="muted small">#${x.id}${x.geolocation ? ` · ${esc(x.geolocation)}` : ''}</div></td>
              <td class="small"><strong>${esc(x.gpu_name)}</strong> (${x.gpu_util !== null ? `${x.gpu_util}%` : '—'}${x.gpu_temp !== null ? ` · ${x.gpu_temp}°C` : ''})<div class="muted">${x.vram_total_mb ? `${(x.vram_used_mb / 1024).toFixed(1)}/${(x.vram_total_mb / 1024).toFixed(1)}` : `${x.vram_gb}`} GB VRAM · ${x.disk_usage_gb || 0}/${x.disk_space_gb} GB Disk</div></td>
              <td class="tabular small">CPU ${x.live_cpu_pct !== null && x.live_cpu_pct !== undefined ? `${x.live_cpu_pct}%` : '—'}${x.live_cpu_cores ? ` (${x.live_cpu_cores}c)` : ''}<div class="muted">RAM ${x.live_ram_used_gb !== null && x.live_ram_used_gb !== undefined ? `${x.live_ram_used_gb}/${x.live_ram_total_gb} GB (${x.live_ram_pct}%)` : (x.ram_gb ? `${x.ram_gb} GB` : '—')}</div></td>
              <td><span class="badge ${x.status === 'running' ? 'badge-success' : 'badge-muted'}">${esc(x.status)}</span>${x.status_msg ? `<div class="muted small" style="max-width:160px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${esc(x.status_msg)}">${esc(x.status_msg)}</div>` : ''}</td>
              <td><span class="badge ${x.worker_online ? 'badge-success' : 'badge-muted'}">${x.worker_online ? 'WS Online' : 'Offline'}</span></td>
              <td class="mono tabular" style="text-align:right;"><strong>฿${Number(x.dph_thb || 0).toFixed(2)}</strong>/ชม.<div class="muted small">$${Number(x.dph_total).toFixed(3)}/hr</div></td>
              <td>${isAdmin ? `
                <div class="row-gap">
                  ${x.status === 'running'
                    ? `<button class="btn btn-ghost btn-xs" onclick="vastAction(${x.id}, 'stop')">Stop</button>`
                    : `<button class="btn btn-primary btn-xs" onclick="vastAction(${x.id}, 'start')">Start</button>`}
                  <button class="btn btn-danger-ghost btn-xs" onclick="vastAction(${x.id}, 'destroy')">Destroy</button>
                </div>` : '—'}
              </td>
            </tr>`).join('')}
          </tbody>
        </table></div>`;
    }
  } catch {}
}
