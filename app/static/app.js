const state = {
  user: null,
  currentPage: 'dashboard',
  dashRange: '1h',
  autoRefreshTimer: null,
  trafficChart: null,
  modelsChart: null,
  dashData: null,
  nodes: [],
  keys: [],
  chatHistory: [],
  snippetLang: 'curl',
  logDebounce: null,
};

const ICONS = {
  moon: `<svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.79A9 9 0 1 1 11.21 3a7 7 0 0 0 9.79 9.79Z"/></svg>`,
  sun: `<svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M4.93 19.07l1.41-1.41M17.66 6.34l1.41-1.41"/></svg>`,
};

const PAGE_TITLES = {
  dashboard: 'Monitor Dashboard',
  nodes: 'Colab GPU Nodes',
  keys: 'API Keys & Quota',
  playground: 'AI Playground',
  settings: 'Settings & Admin',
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
    text: isLight ? '#6C6C70' : '#AEAEB2',
    grid: isLight ? 'rgba(0,0,0,0.06)' : 'rgba(255,255,255,0.08)',
    tooltipBg: isLight ? 'rgba(255,255,255,0.96)' : 'rgba(28,28,30,0.95)',
    tooltipText: isLight ? '#1C1C1E' : '#F5F5F7',
    blue: isLight ? '#007AFF' : '#0A84FF',
    green: isLight ? '#34C759' : '#30D158',
    amber: isLight ? '#FF9500' : '#FF9F0A',
    red: isLight ? '#FF3B30' : '#FF453A',
    purple: isLight ? '#AF52DE' : '#BF5AF2',
    blueFill: isLight ? 'rgba(0,122,255,0.14)' : 'rgba(10,132,255,0.18)',
  };
}

function applyThemeUI(theme) {
  document.documentElement.setAttribute('data-theme', theme);
  const meta = $('meta-theme-color');
  if (meta) meta.setAttribute('content', theme === 'dark' ? '#000000' : '#F2F2F7');
  const ico = theme === 'dark' ? ICONS.sun : ICONS.moon;
  ['theme-toggle-btn', 'auth-theme-toggle'].forEach(id => {
    const b = $(id);
    if (b) b.innerHTML = ico;
  });
  if (state.dashData) renderDashboardCharts(state.dashData);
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

function openModal(title, html) {
  $('modal-title').textContent = title;
  $('modal-body').innerHTML = html;
  $('modal-overlay').classList.remove('hidden');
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
async function bootApp() {
  $('auth-view').classList.add('hidden');
  $('app-shell').classList.remove('hidden');
  $('sidebar-username').textContent = state.user.full_name || state.user.username;
  $('sidebar-role').textContent = state.user.role;
  $('sidebar-avatar').textContent = (state.user.username || 'U')[0];

  const isAdmin = state.user.role === 'admin';
  document.querySelectorAll('.admin-only').forEach(el => el.classList.toggle('hidden', !isAdmin));
  renderCodeSnippet();
  navigate('dashboard');
}

function navigate(page) {
  state.currentPage = page;
  toggleSidebar(false);
  document.querySelectorAll('.page').forEach(p => p.classList.add('hidden'));
  $(`page-${page}`).classList.remove('hidden');
  document.querySelectorAll('.nav-item, .bnav-item').forEach(b => b.classList.toggle('active', b.dataset.page === page));
  if ($('topbar-page-title')) $('topbar-page-title').textContent = PAGE_TITLES[page] || page;

  if (page === 'dashboard') {
    refreshDashboard(false);
    startAutoRefresh();
  } else {
    stopAutoRefresh();
    if (page === 'nodes') loadNodesPage();
    if (page === 'keys') loadKeysPage();
    if (page === 'playground') loadPlaygroundModels();
    if (page === 'settings') loadSettingsPage();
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
  await Promise.all([loadDashboardSummary(), loadAppMonitor(), loadLogs()]);
  if (showToast) toast('อัปเดตข้อมูล Dashboard แล้ว', 'success');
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
    const apps = d.apps || d.services || [];
    const host = d.host || d.system || {};
    if ($('host-uptime-meta')) {
      $('host-uptime-meta').textContent = `Host Uptime: ${formatUptime(host.uptime_seconds)} • Load Avg: ${host.load_1m ?? '-'} / ${host.load_5m ?? '-'}`;
    }
    $('apps-health-list').innerHTML = apps.map(a => {
      const ok = a.ok || a.status === 'ONLINE' || a.status === 'UP' || a.status === 'healthy';
      return `
        <div class="app-health-item">
          <div>
            <div class="app-health-name">${esc(a.name)}</div>
            <div class="app-health-sub mono">${esc(a.target || a.url || '')}</div>
          </div>
          <div class="row-gap">
            <span class="mono small muted tabular">${a.latency_ms != null ? `${a.latency_ms}ms` : ''}</span>
            <span class="badge ${ok ? 'badge-success' : 'badge-danger'}">${ok ? 'ONLINE' : 'DOWN'}</span>
          </div>
        </div>
      `;
    }).join('') || '<div class="muted small">ไม่มีข้อมูลบริการ</div>';

    const cpuPct = Math.min(100, Math.max(0, Number(host.cpu_percent ?? ((Number(host.load_1m || 0) / Math.max(1, Number(host.cpu_cores || 2))) * 100)))).toFixed(0);
    const ramPct = Math.min(100, Math.max(0, Number(host.ram_percent ?? 0))).toFixed(1);
    const diskPct = Math.min(100, Math.max(0, Number(host.disk_percent ?? 0))).toFixed(1);

    $('host-resources-box').innerHTML = `
      ${renderProgressRow('CPU Load', `${host.load_1m ?? 0} (${cpuPct}%)`, cpuPct)}
      ${renderProgressRow('Memory (RAM)', `${host.ram_used_mb ?? 0} / ${host.ram_total_mb ?? 0} MB (${ramPct}%)`, ramPct)}
      ${renderProgressRow('Disk Usage', `${host.disk_used_gb ?? 0} / ${host.disk_total_gb ?? 0} GB (${diskPct}%)`, diskPct)}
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
        { label: 'Errors', data: errs, borderColor: p.red, backgroundColor: 'rgba(255,69,58,0.12)', borderWidth: 1.8, fill: false, tension: 0.35, pointRadius: 2 },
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

// ==================== 2. Colab GPU Node Orchestrator ====================
async function loadNodesPage() {
  const wrap = $('nodes-page-grid');
  try {
    const res = await api('/api/nodes');
    state.nodes = res.nodes || [];
    const isAdmin = state.user?.role === 'admin';
    if (!state.nodes.length) {
      wrap.innerHTML = '<div class="bento-card glass muted small" style="grid-column:1/-1;">ยังไม่มี Colab GPU Node — กด "+ เพิ่ม Colab Node" เพื่อสร้าง Secret และ One-Click Colab Worker Script</div>';
      return;
    }
    wrap.innerHTML = state.nodes.map(n => {
      const vramUsed = Number(n.vram_used_mb || 0);
      const vramTotal = Math.max(1, Number(n.vram_total_mb || 15360));
      const vramPct = Math.min(100, (vramUsed / vramTotal) * 100).toFixed(1);
      const stCls = n.status === 'ONLINE' ? 'badge-success' : n.status === 'MAINTENANCE' ? 'badge-warn' : 'badge-danger';
      const isMaint = n.status === 'MAINTENANCE';
      return `
        <div class="bento-card glass node-card">
          <div class="node-head">
            <div>
              <div class="node-title">${esc(n.node_name)}</div>
              <div class="muted small">${esc(n.gpu_name || 'No GPU reported yet')}</div>
            </div>
            <div class="row-gap">
              ${n.ws_connected ? '<span class="badge badge-success">WS Bridge Connected</span>' : ''}
              <span class="badge ${stCls}">${esc(n.status)}</span>
            </div>
          </div>
          ${renderProgressRow('VRAM', `${vramUsed} / ${n.vram_total_mb || 0} MB (${vramPct}%)`, vramPct)}
          <div class="muted small mono" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${esc(n.tunnel_url || '')}">Tunnel: ${esc(n.tunnel_url || 'Not connected')}</div>
          <div class="muted small">Models: <span class="mono">${esc(n.supported_models || '-')}</span></div>
          <div class="muted small tabular">Heartbeat: ${esc(n.last_heartbeat_at || '-')} • Latency: ${n.latency_ms || 0}ms</div>
          ${isAdmin ? `
            <div class="node-actions">
              <label class="ios-switch-wrap">
                <input type="checkbox" class="ios-switch-input" ${isMaint ? 'checked' : ''} onchange="toggleNodeMaintenance(${n.id}, this.checked)" />
                <span class="ios-switch"></span>
                <span class="ios-switch-label">Maintenance</span>
              </label>
              <div class="row-gap">
                ${n.ws_connected ? `<button class="btn btn-primary btn-pill btn-xs" onclick="openNodeModelsModal(${n.id}, '${esc(n.node_name)}')">จัดการโมเดล</button>` : ''}
                <button class="btn btn-ghost btn-pill btn-xs" onclick="downloadWorkerScript(${n.id})">local-llm-worker.py</button>
                <button class="btn btn-ghost btn-pill btn-xs" onclick="pingNode(${n.id})">Test Ping</button>
                <button class="btn btn-danger-ghost btn-pill btn-xs" onclick="deleteNode(${n.id})">ลบ</button>
              </div>
            </div>
          ` : ''}
        </div>
      `;
    }).join('');
  } catch (err) { toast(err.message, 'error'); }
}

function downloadWorkerScript(id) {
  window.open(`/api/nodes/${id}/worker-script`, '_blank');
}

async function openNodeModelsModal(nodeId, nodeName) {
  openModal(`จัดการโมเดล Ollama — ${nodeName}`, `
    <div class="form-stack">
      <form onsubmit="pullNodeModel(event, ${nodeId})" class="form-stack">
        <div class="field">
          <label>Pull / ดาวน์โหลดโมเดลใหม่ลงเครื่อง Local</label>
          <div class="row-gap" style="flex-wrap:nowrap;">
            <input type="text" id="pull-model-input" class="mono" placeholder="เช่น qwen2.5:1.5b" required />
            <button type="submit" class="btn btn-primary btn-pill btn-sm" id="pull-model-btn">Pull Model</button>
          </div>
        </div>
        <div class="chip-row">
          ${['qwen2.5:1.5b', 'qwen2.5:3b', 'llama3.2:1b', 'gemma3:1b', 'deepseek-r1:1.5b'].map(m =>
            `<button type="button" class="model-chip" onclick="$('pull-model-input').value='${m}'">${m}</button>`
          ).join('')}
        </div>
      </form>
      <div class="row-gap" style="justify-content:space-between;">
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
  openModal('เพิ่ม Google Colab GPU Node', `
    <form onsubmit="submitCreateNode(event)" class="form-stack">
      <div class="field"><label>ชื่อ Node (เช่น colab-t4-worker-01)</label><input type="text" id="cn-name" class="mono" required placeholder="colab-t4-01" /></div>
      <div class="field"><label>Priority (ตัวเลขน้อย = ถูกเลือกก่อน)</label><input type="number" id="cn-prio" value="10" min="1" max="100" /></div>
      <button type="submit" class="btn btn-primary btn-pill">สร้าง Node &amp; รับ Colab Script</button>
    </form>
  `);
}

async function submitCreateNode(e) {
  e.preventDefault();
  try {
    const res = await api('/api/nodes', {
      method: 'POST',
      body: JSON.stringify({ node_name: $('cn-name').value.trim(), priority: Number($('cn-prio').value) || 10 }),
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

// ==================== 3. API Keys & Quotas ====================
async function loadKeysPage() {
  try {
    const res = await api('/api/keys');
    state.keys = res.keys || [];
    $('keys-body').innerHTML = state.keys.map(k => `
      <tr>
        <td><strong>${esc(k.name)}</strong></td>
        <td class="mono small">${esc(k.key_prefix)}...</td>
        <td><span class="badge badge-info mono">${esc(k.scopes)}</span></td>
        <td class="mono small tabular">${k.rpm_limit} / ${k.rpd_limit}</td>
        <td class="mono small tabular">${esc(k.last_used_at || '-')}</td>
        <td class="mono small tabular">${esc(k.expires_at || 'Never')}</td>
        <td>
          <label class="ios-switch-wrap">
            <input type="checkbox" class="ios-switch-input" ${k.is_active ? 'checked' : ''} onchange="toggleKeyActive(${k.id}, this.checked)" />
            <span class="ios-switch"></span>
          </label>
        </td>
        <td><button class="btn btn-danger-ghost btn-pill btn-xs" onclick="deleteApiKey(${k.id})">Revoke</button></td>
      </tr>
    `).join('') || '<tr><td colspan="8" class="center muted">ยังไม่มี API Key — กด "+ สร้าง API Key" เพื่อเริ่มต้น</td></tr>';
  } catch (err) { toast(err.message, 'error'); }
}

function openCreateKeyModal() {
  openModal('สร้าง AI Gateway API Key', `
    <form onsubmit="submitCreateKey(event)" class="form-stack">
      <div class="field"><label>ชื่อ API Key</label><input type="text" id="ck-name" required placeholder="เช่น Production Chatbot App" /></div>
      <div class="field"><label>สิทธิ์การใช้งาน (Scopes)</label>
        <select id="ck-scopes">
          <option value="llm,ocr">LLM + OCR (ทั้งหมด)</option>
          <option value="llm">LLM Chat Only</option>
          <option value="ocr">OCR Extract Only</option>
        </select>
      </div>
      <div class="form-grid-2">
        <div class="field"><label>Rate Limit (RPM / นาที)</label><input type="number" id="ck-rpm" value="60" min="1" max="10000" /></div>
        <div class="field"><label>Daily Quota (RPD / วัน)</label><input type="number" id="ck-rpd" value="1000" min="1" max="1000000" /></div>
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
        rpm_limit: Number($('ck-rpm').value) || 60,
        rpd_limit: Number($('ck-rpd').value) || 1000,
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

// ==================== 4. AI Playground & Code Snippets ====================
function switchPlaygroundTab(tab) {
  ['chat', 'ocr', 'code'].forEach(t => {
    $(`pgtab-${t}`).classList.toggle('active', t === tab);
    $(`pg-panel-${t}`).classList.toggle('hidden', t !== tab);
  });
  if (tab === 'code') renderCodeSnippet();
}

async function loadPlaygroundModels(showToast = false) {
  try {
    const res = await api('/v1/models');
    const list = res.data || [];
    const sel = $('pg-model');
    if (list.length && sel) {
      const prev = sel.value;
      sel.innerHTML = list.map(m => `<option value="${esc(m.id)}">${esc(m.id)}</option>`).join('');
      if (list.some(m => m.id === prev)) sel.value = prev;
    }
    if (showToast) toast(`โหลดรายการโมเดล ${list.length} รายการแล้ว`, 'success');
  } catch {}
}

function renderChatHistory() {
  const wrap = $('pg-chat-history');
  if (!wrap) return;
  if (!state.chatHistory.length) {
    wrap.innerHTML = '<div class="muted small center" style="padding:1.2rem;">เริ่มพิมพ์ข้อความด้านล่างเพื่อคุยกับ Local LLM / Colab Worker แบบ Multi-Turn</div>';
    return;
  }
  wrap.innerHTML = state.chatHistory.map(m => `
    <div class="chat-bubble ${m.role === 'user' ? 'user' : 'assistant'}">
      <div>${esc(m.content)}</div>
      ${m.meta ? `<div class="chat-meta mono">${esc(m.meta)}</div>` : ''}
    </div>
  `).join('');
  wrap.scrollTop = wrap.scrollHeight;
}

function clearChatPlayground() {
  state.chatHistory = [];
  renderChatHistory();
  $('pg-chat-meta').textContent = 'ล้างประวัติแชทแล้ว';
}

async function runChatPlayground() {
  const prompt = $('pg-prompt').value.trim();
  if (!prompt) return toast('กรุณาพิมพ์ข้อความก่อนส่ง', 'error');
  const btn = $('pg-chat-btn');
  btn.disabled = true;
  $('pg-prompt').value = '';

  state.chatHistory.push({ role: 'user', content: prompt });
  renderChatHistory();
  $('pg-chat-meta').textContent = `กำลังส่งคำขอไปยัง ${$('pg-model').value}...`;

  const messages = [];
  const sys = $('pg-system').value.trim();
  if (sys) messages.push({ role: 'system', content: sys });
  state.chatHistory.forEach(m => messages.push({ role: m.role, content: m.content }));

  const t0 = performance.now();
  try {
    const res = await api('/v1/chat/completions', {
      method: 'POST',
      body: JSON.stringify({
        model: $('pg-model').value,
        messages,
        temperature: Number($('pg-temp').value) || 0.7,
        stream: false,
      }),
    });
    const ms = Math.round(performance.now() - t0);
    const content = res.choices?.[0]?.message?.content ?? JSON.stringify(res, null, 2);
    const tokens = res.usage?.total_tokens ?? '-';
    const meta = `${res.model || $('pg-model').value} • ${ms} ms • ${tokens} tokens`;
    state.chatHistory.push({ role: 'assistant', content, meta });
    renderChatHistory();
    $('pg-chat-meta').textContent = `สำเร็จ • ${meta}`;
  } catch (err) {
    state.chatHistory.push({ role: 'assistant', content: `Error: ${err.message}` });
    renderChatHistory();
    $('pg-chat-meta').textContent = `ไม่สำเร็จ: ${err.message}`;
    toast(err.message, 'error');
  } finally {
    btn.disabled = false;
    $('pg-prompt').focus();
  }
}

async function runOcrPlayground() {
  const inp = $('pg-ocr-file');
  if (!inp.files || !inp.files.length) return toast('กรุณาเลือกไฟล์รูปภาพหรือ PDF ก่อน', 'error');
  const fd = new FormData();
  fd.append('file', inp.files[0]);
  const btn = $('pg-ocr-btn');
  btn.disabled = true;
  $('pg-ocr-meta').textContent = 'กำลังสกัดข้อความ OCR...';
  const t0 = performance.now();
  try {
    const res = await api('/v1/ocr/extract', { method: 'POST', body: fd });
    const ms = Math.round(performance.now() - t0);
    $('pg-ocr-meta').textContent = `สำเร็จ • ${ms} ms`;
    $('pg-ocr-output').textContent = typeof res === 'string' ? res : JSON.stringify(res, null, 2);
  } catch (err) {
    $('pg-ocr-meta').textContent = `ไม่สำเร็จ: ${err.message}`;
    $('pg-ocr-output').textContent = err.message;
    toast(err.message, 'error');
  } finally {
    btn.disabled = false;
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
  };
  const fbKey = $('set-fallback-key').value.trim();
  if (fbKey) payload.fallback_api_key = fbKey;
  try {
    await api('/api/admin/settings', { method: 'PATCH', body: JSON.stringify(payload) });
    toast('บันทึกการตั้งค่าเรียบร้อย', 'success');
  } catch (err) { toast(err.message, 'error'); }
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
  } catch {
    showAuth();
  }
})();
