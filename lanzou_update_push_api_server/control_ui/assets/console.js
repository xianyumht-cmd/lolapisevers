(() => {
  'use strict';

  const TOKEN_KEY = 'lolapisevers_admin_token';
  const $ = (id) => document.getElementById(id);
  const state = { loading: false, authPrompted: false };

  class ApiError extends Error {
    constructor(message, status, path, payload = {}) {
      super(message);
      this.name = 'ApiError';
      this.status = status;
      this.path = path;
      this.payload = payload;
    }
  }

  function adminToken() {
    try {
      return sessionStorage.getItem(TOKEN_KEY) || '';
    } catch (_error) {
      return '';
    }
  }

  function storeAdminToken(value) {
    try {
      if (value) sessionStorage.setItem(TOKEN_KEY, value);
      else sessionStorage.removeItem(TOKEN_KEY);
      return true;
    } catch (_error) {
      return false;
    }
  }

  async function api(path) {
    const headers = { accept: 'application/json' };
    const token = adminToken();
    if (token) headers['x-admin-token'] = token;
    const response = await fetch(path, { headers, cache: 'no-store' });
    const raw = await response.text();
    let data;
    try {
      data = JSON.parse(raw);
    } catch (_error) {
      data = { ok: false, error: raw || response.statusText };
    }
    if (!response.ok) {
      throw new ApiError(
        data.detail || data.error || `HTTP ${response.status}`,
        response.status,
        path,
        data
      );
    }
    return data;
  }

  function text(value, fallback = '-') {
    if (value === null || value === undefined || value === '') return fallback;
    return String(value);
  }

  function escapeHtml(value) {
    return text(value, '')
      .replaceAll('&', '&amp;')
      .replaceAll('<', '&lt;')
      .replaceAll('>', '&gt;')
      .replaceAll('"', '&quot;')
      .replaceAll("'", '&#039;');
  }

  function clearSkeleton(node) {
    node?.classList.remove('skeleton-text', 'skeleton-title');
  }

  function setText(id, value) {
    const node = $(id);
    if (!node) return;
    node.textContent = value;
    clearSkeleton(node);
  }

  function badge(label, kind = 'neutral') {
    return `<span class="badge badge-${kind}">${escapeHtml(label)}</span>`;
  }

  function setBadge(id, label, kind) {
    const node = $(id);
    if (!node) return;
    node.textContent = label;
    node.className = `badge badge-${kind}`;
  }

  function isHealthy(payload) {
    if (!payload || typeof payload !== 'object') return false;
    if (payload.ok === false) return false;
    if (payload.status === 'error' || payload.status === 'down') return false;
    if (payload.ready === false || payload.running === false) return false;
    return Boolean(
      payload.ok === true ||
      payload.status === 'ok' ||
      payload.status === 'healthy' ||
      payload.ready === true ||
      payload.running === true ||
      payload.liveness === 'up'
    );
  }

  function healthMessage(payload) {
    if (!payload || typeof payload !== 'object') return '未返回状态';
    return text(
      payload.message ||
      payload.error ||
      payload.status ||
      payload.detail ||
      (payload.ready === true ? '服务已就绪' : ''),
      '状态已读取'
    );
  }

  function showToast(message, kind = 'info') {
    const region = $('toastRegion');
    if (!region) return;
    const node = document.createElement('div');
    node.className = `toast toast-${kind}`;
    node.setAttribute('role', kind === 'error' ? 'alert' : 'status');
    node.textContent = message;
    region.appendChild(node);
    window.setTimeout(() => node.remove(), 4200);
  }

  function renderMainService(overview) {
    const health = overview?.mainApi?.health || {};
    const healthy = isHealthy(health);
    setText('mainServiceState', healthy ? '运行正常' : '需要关注');
    setText('mainServiceDetail', healthy ? '5001 健康检查通过' : healthMessage(health));
    const transport = { playwright: 'Playwright', pure: 'HTTP 候选', unavailable: '不可用' }[health.so1_transport];
    setText('mainServiceMessage', transport
      ? `${healthMessage(health)} · SO1: ${transport}`
      : healthMessage(health));
    setBadge('mainServiceBadge', healthy ? '正常' : '异常', healthy ? 'success' : 'danger');
    return healthy;
  }

  function windowsServiceRunning(serviceStatus) {
    const stateValue = String(serviceStatus?.state || serviceStatus?.status || '').toLowerCase();
    return serviceStatus?.running === true || stateValue === 'running';
  }

  function renderControlService(serviceStatus, buildInfo, buildFailure = null) {
    const serviceRunning = windowsServiceRunning(serviceStatus);
    const consoleReachable = !buildFailure && Boolean(buildInfo && typeof buildInfo === 'object');
    const healthy = consoleReachable;
    setText('controlServiceState', healthy ? '运行正常' : '需要关注');
    setText('controlServiceDetail', healthy ? '6178 页面与状态接口可用' : '6178 构建信息读取失败');
    setText(
      'controlServiceMessage',
      serviceRunning ? 'Windows 托管服务正在运行' : (healthy ? '控制台响应正常，服务状态未确认' : '控制台状态读取失败')
    );
    setBadge('controlServiceBadge', healthy ? '正常' : '异常', healthy ? 'success' : 'danger');
    return healthy;
  }

  function renderBuild(buildInfo) {
    const release = text(buildInfo?.release || buildInfo?.version, '未知版本');
    const commit = text(buildInfo?.commit || buildInfo?.git_commit || buildInfo?.sha, '');
    setText('buildBadge', commit ? `${release} · ${commit.slice(0, 8)}` : release);
  }

  function providerRuntimeMap(lolban) {
    const map = new Map();
    const items = Array.isArray(lolban?.runtime_provider_identity) ? lolban.runtime_provider_identity : [];
    items.forEach((item) => map.set(String(item.id || item.name || ''), item));
    return map;
  }

  function renderProviders(lolban, failure = null) {
    const body = $('providerRows');
    const diskItems = Array.isArray(lolban?.disk?.active_provider_identity)
      ? lolban.disk.active_provider_identity
      : [];
    const runtimeMap = providerRuntimeMap(lolban);
    const runtimeCount = Array.isArray(lolban?.runtime?.providers) ? lolban.runtime.providers.length : runtimeMap.size;

    if (failure) {
      setText('providerMetric', '-');
      setText('providerMetricDetail', '运行态数据读取失败');
      body.innerHTML = `<tr><td colspan="5"><div class="empty-state empty-state-error">${escapeHtml(failure.message)}</div></td></tr>`;
      return { count: 0, mismatch: true };
    }

    setText('providerMetric', String(runtimeCount));
    setText('providerMetricDetail', lolban?.runtime_matches_disk ? '磁盘与运行态一致' : '磁盘与运行态需要核对');

    if (!diskItems.length) {
      body.innerHTML = '<tr><td colspan="5"><div class="empty-state">当前没有启用的封号 Provider</div></td></tr>';
      return { count: runtimeCount, mismatch: !lolban?.runtime_matches_disk };
    }

    body.innerHTML = diskItems.map((item, index) => {
      const id = String(item.id || item.name || `provider-${index + 1}`);
      const runtime = runtimeMap.get(id);
      const enabled = item.enabled !== false;
      return `<tr>
        <td>${escapeHtml(item.order || index + 1)}</td>
        <td><strong>${escapeHtml(id)}</strong></td>
        <td><span class="code">${escapeHtml(item.method || 'GET')}</span></td>
        <td>${badge(enabled ? '已启用' : '已停用', enabled ? 'success' : 'neutral')}</td>
        <td>${badge(runtime ? '已加载' : '未加载', runtime ? 'success' : 'warning')}</td>
      </tr>`;
    }).join('');

    return { count: runtimeCount, mismatch: !lolban?.runtime_matches_disk };
  }

  function collectDegraded(overview, lolban, serviceStatus, failures) {
    const items = [];
    const mainHealth = overview?.mainApi?.health || {};
    const lanzouHealth = overview?.lanzou?.health || {};
    if (!isHealthy(mainHealth)) items.push({ title: '5001 主接口健康异常', detail: healthMessage(mainHealth), kind: 'danger' });
    if (lanzouHealth?.running === false) {
      items.push({ title: '蓝奏监控后台循环未运行', detail: '6178 页面可访问，但后台扫描循环没有运行', kind: 'danger' });
    } else if (lanzouHealth?.degraded === true || String(lanzouHealth?.status || '').toLowerCase() === 'degraded') {
      const reasons = Array.isArray(lanzouHealth?.degraded_reasons)
        ? lanzouHealth.degraded_reasons.join('、')
        : healthMessage(lanzouHealth);
      items.push({ title: '蓝奏监控任务存在降级', detail: reasons || '部分监控项需要处理', kind: 'warning' });
    }
    if (lolban && lolban.runtime_matches_disk === false) {
      items.push({ title: '封号 Provider 配置未同步', detail: '磁盘配置与 5001 当前运行态不一致', kind: 'warning' });
    }
    const secret = lolban?.fourpng_secret;
    if (secret?.disk_configured && !secret?.runtime_configured) {
      items.push({ title: '4PNG Token 尚未加载到 5001', detail: 'Token 已保存，但运行态未加载', kind: 'warning' });
    }
    const serviceState = String(serviceStatus?.state || serviceStatus?.status || '').toLowerCase();
    if (serviceStatus?.supported !== false && serviceState && serviceState !== 'running') {
      items.push({ title: 'Windows 服务状态需要关注', detail: text(serviceStatus?.message || serviceStatus?.state || serviceStatus?.status), kind: 'warning' });
    }

    const authFailures = failures.filter((item) => item.error?.status === 401 || item.error?.status === 403);
    if (authFailures.length) {
      items.push({
        title: '管理令牌未通过验证',
        detail: adminToken() ? '当前标签页保存的令牌无效，请重新填写' : '管理接口需要 WEBUI_ADMIN_TOKEN',
        kind: 'warning'
      });
    }

    failures
      .filter((item) => item.error?.status !== 401 && item.error?.status !== 403)
      .slice(0, 4)
      .forEach((item) => items.push({
        title: `${item.label}读取失败`,
        detail: item.error?.message || '请求失败',
        kind: 'warning'
      }));
    return items;
  }

  function renderDegraded(items) {
    setText('degradedMetric', String(items.length));
    setText('degradedMetricDetail', items.length ? '存在需要处理的状态' : '当前没有已识别的降级项');
    const container = $('degradedList');
    if (!items.length) {
      container.innerHTML = '<div class="empty-state">当前没有已识别的降级或告警</div>';
      return;
    }
    container.innerHTML = items.map((item) => `<div class="stack-item">
      ${badge(item.kind === 'danger' ? '异常' : '降级', item.kind)}
      <strong>${escapeHtml(item.title)}</strong>
      <span>${escapeHtml(item.detail)}</span>
    </div>`).join('');
  }

  function normalizeAudit(data) {
    if (Array.isArray(data)) return data;
    for (const key of ['items', 'audit', 'records', 'events']) {
      if (Array.isArray(data?.[key])) return data[key];
    }
    return [];
  }

  function renderAudit(data, failure = null) {
    const container = $('auditList');
    if (failure) {
      container.innerHTML = `<div class="empty-state empty-state-error">${escapeHtml(failure.message)}</div>`;
      return;
    }
    const items = normalizeAudit(data).slice(0, 6);
    if (!items.length) {
      container.innerHTML = '<div class="empty-state">暂无可显示的配置变更</div>';
      return;
    }
    container.innerHTML = items.map((item) => `<div class="timeline-item">
      <strong>${escapeHtml(item.action || item.operation || item.kind || '配置操作')}</strong>
      <span>${escapeHtml(item.timestamp || item.created_at || item.time || '')} ${escapeHtml(item.target || item.path || item.message || '')}</span>
    </div>`).join('');
  }

  function normalizeLogs(data) {
    if (Array.isArray(data)) return data;
    for (const key of ['logs', 'files', 'items']) {
      if (Array.isArray(data?.[key])) return data[key];
    }
    return [];
  }

  function renderLogs(data, failure = null) {
    const container = $('logList');
    if (failure) {
      container.innerHTML = `<div class="empty-state empty-state-error">${escapeHtml(failure.message)}</div>`;
      return;
    }
    const items = normalizeLogs(data).slice(0, 8);
    if (!items.length) {
      container.innerHTML = '<div class="empty-state">暂无日志文件摘要</div>';
      return;
    }
    container.innerHTML = items.map((item) => {
      const name = typeof item === 'string' ? item : item.name || item.path || item.file || '日志文件';
      const detail = typeof item === 'string' ? '' : item.updated_at || item.modified || item.size || item.status || '';
      return `<div class="log-item"><strong class="code">${escapeHtml(name)}</strong><span>${escapeHtml(detail)}</span></div>`;
    }).join('');
  }

  function renderGlobalStatus(mainHealthy, controlHealthy, degradedCount) {
    const servicesHealthy = mainHealthy && controlHealthy;
    const good = servicesHealthy && degradedCount === 0;
    const dot = $('globalStatusDot');
    dot.className = `status-dot ${good ? 'status-dot-success' : (servicesHealthy ? '' : 'status-dot-danger')}`.trim();
    $('globalStatusText').textContent = good
      ? '生产状态正常'
      : (servicesHealthy ? '服务正常，存在业务告警' : '存在服务异常');
  }

  function endpointFailure(results, index) {
    const result = results[index];
    return result?.status === 'rejected' ? result.reason : null;
  }

  function setTokenUi() {
    const token = adminToken();
    const status = $('adminTokenStatus');
    const button = $('adminTokenButton');
    if (status) {
      status.innerHTML = token
        ? '<span class="status-dot status-dot-success"></span><span>当前标签页已保存管理令牌</span>'
        : '<span class="status-dot status-dot-neutral"></span><span>当前标签页尚未保存令牌</span>';
    }
    const label = button?.querySelector('span');
    if (label) label.textContent = token ? '令牌已保存' : '管理令牌';
    button?.classList.toggle('has-token', Boolean(token));
  }

  function openTokenDialog(reason = '') {
    const dialog = $('adminTokenDialog');
    const input = $('adminTokenInput');
    const hint = $('adminTokenHint');
    if (!dialog || !input) return;
    input.value = adminToken();
    if (hint) {
      hint.textContent = reason || '未配置令牌时，本机回环访问可以直接使用管理功能。';
      hint.classList.toggle('is-warning', Boolean(reason));
    }
    setTokenUi();
    if (!dialog.open) dialog.showModal();
    window.setTimeout(() => input.focus(), 0);
  }

  function closeTokenDialog() {
    const dialog = $('adminTokenDialog');
    if (dialog?.open) dialog.close();
  }


  let qualityPayload = null;
  const featureNames = { battle: '战绩', shard: '合集', aram: '海符榜', lolban: '封号', dynamic: '动态查询', scammer: '查骗子', peer: '查同行', unknown: '未分类' };
  const outcomeNames = {success: '成功', empty: '有效空结果', degraded: '降级', failed: '失败', invalid: '参数错误', cancelled: '取消', unknown: '未知', completed: '完成', shared: '共享'};
  function qualityNumber(value, suffix = '') {
    return value === null || value === undefined || !Number.isFinite(Number(value)) ? '—' : String(value) + suffix;
  }
  function qualityTime(value) {
    return value ? new Date(Number(value) * 1000).toLocaleString() : '—';
  }
  function qualityOutcome(item) {
    return Object.entries(item || {}).map(([key, value]) => (outcomeNames[key] || key) + ': ' + value).join(' · ') || '—';
  }
  function qualityRows(id, rows, width) {
    const target = $(id);
    if (!target) return;
    target.replaceChildren();
    if (!rows.length) {
      const tr = document.createElement('tr');
      const td = document.createElement('td');
      td.colSpan = width; td.className = 'empty-state'; td.textContent = '暂无真实样本';
      tr.append(td); target.append(tr);
      return;
    }
    rows.forEach(values => {
      const tr = document.createElement('tr');
      values.forEach(value => {
        const td = document.createElement('td');
        if (value instanceof Node) td.append(value);
        else td.textContent = String(value ?? '—');
        tr.append(td);
      });
      target.append(tr);
    });
  }
  function qualityStack(id, values) {
    const target = $(id);
    target.replaceChildren();
    (values.length ? values : ['暂无可用证据']).forEach(value => {
      const div = document.createElement('div');
      div.className = 'quality-stack-item';
      div.textContent = value;
      target.append(div);
    });
  }
  function renderQuality(data) {
    qualityPayload = data;
    const request = data.requests || {};
    const counts = request.outcomes || {};
    const statusNames = {ok: '采集正常', incomplete: '采集存在缺口', stale: '采集心跳过期', unavailable: '数据不可用'};
    setText('qualityState', (statusNames[data.state] || '未知状态') + ' · ' + qualityTime(data.from) + ' — ' + qualityTime(data.to));
    setText('qualityRequests', data.state === 'unavailable' ? '—' : qualityNumber(request.n));
    setText('qualityRequestsDetail', '失败 ' + qualityNumber(counts.failed || 0) + ' · 未知 ' + qualityNumber(counts.unknown || 0));
    setText('qualitySuccess', qualityNumber(request.success_rate, '%'));
    setText('qualitySuccessDetail', qualityOutcome(counts));
    setText('qualityP95', qualityNumber(request.p95, ' ms'));
    setText('qualityP95Detail', 'P50 ' + qualityNumber(request.p50, ' ms') + ' · P99 ' + qualityNumber(request.p99, ' ms'));
    setText('qualityDegraded', data.state === 'unavailable' ? '—' : qualityNumber(counts.degraded || 0));
    setText('qualityDegradedDetail', '数据回退或交付降级');
    const metricRows = data.metrics || [];
    qualityRows('qualityFeatureRows', (data.features || []).map(item => [featureNames[item.feature] || item.feature, item.n, qualityNumber(item.success_rate, '%'), qualityNumber(item.p50), qualityNumber(item.p95), qualityNumber(item.p99), qualityOutcome(item.outcomes)]), 7);
    qualityRows('qualityMetricRows', metricRows.filter(item => ['stage','stage_error','attempts','resource','response_bytes','data_age','omitted_spans'].includes(item.metric)).map(item => {
      const units = item.metric === 'stage' ? ' ms' : item.metric === 'data_age' ? ' s' : item.metric === 'response_bytes' ? ' B' : '';
      const duration = item.metric === 'stage';
      return [item.metric + ' / ' + (item.label || '总计'), item.n, qualityNumber(item.mean, units),
        duration ? qualityNumber(item.p50, units) : '—', duration ? qualityNumber(item.p95, units) : '—',
        duration ? qualityNumber(item.p99, units) : '—', qualityOutcome(item.outcomes)];
    }), 7);
    const rateLabels = {source: '数据缓存命中率', origin: '快照来源占比', image_cache: '图片缓存命中率'};
    const rateRows = Object.entries(data.rates || {}).map(([key, item]) => [rateLabels[key] || key, qualityNumber(item.rate, '%') + ' (' + item.numerator + '/' + item.denominator + ')']);
    qualityRows('qualitySourceRows', [...rateRows, ...metricRows.filter(item => ['source','origin','freshness','image_cache','image_assets','delivery','http','error'].includes(item.metric)).map(item => [item.metric + ' / ' + item.label, item.n])], 2);
    qualityRows('qualityBuildRows', (data.builds || []).map(item => [item.build, item.n, qualityNumber(item.success_rate, '%'), qualityNumber(item.p50), qualityNumber(item.p95), qualityNumber(item.p99)]), 6);
    const versionSelect = $('qualityBuild');
    if (versionSelect.value === 'all') {
      versionSelect.replaceChildren(new Option('全部', 'all'));
      (data.builds || []).forEach(item => versionSelect.add(new Option(item.build.slice(0, 12), item.build)));
    }
    const trend = data.trend || [];
    qualityRows('qualityTrendRows', trend.slice(-48).reverse().map(item => [qualityTime(item.bucket), item.n, item.outcomes?.failed || 0, qualityNumber(item.success_rate, '%'), qualityNumber(item.p95)]), 5);
    const chart = $('qualityTrend');
    chart.replaceChildren();
    const recentTrend = trend.slice(-48);
    const largest = Math.max(1, ...recentTrend.map(item => item.n));
    recentTrend.forEach(item => {
      const bar = document.createElement('div'); bar.className = 'quality-bar';
      const failures = item.outcomes?.failed || 0;
      bar.style.height = Math.max(3, Math.round(item.n / largest * 100)) + '%';
      bar.title = qualityTime(item.bucket) + ' 请求 ' + item.n + ' 失败 ' + failures;
      if (failures) bar.classList.add('quality-bar-failed');
      chart.append(bar);
    });
    if (!recentTrend.length) chart.textContent = '暂无真实趋势数据';
    const runtime = [];
    for (const [role, item] of Object.entries(data.runtime || {})) {
      runtime.push((role === 'api' ? '5001' : '6178') + ' · ' + (item.stale ? '过期' : '心跳正常') + ' · PID ' + item.pid + ' · ' + qualityTime(item.heartbeat_at));
      runtime.push('版本 ' + item.build + ' · CPU ' + qualityNumber(item.cpu_percent, '%') + ' · 工作集 ' + (item.rss_bytes == null ? '—' : (item.rss_bytes / 1048576).toFixed(1) + ' MiB'));
      runtime.push('已写入 ' + item.written + ' · 丢弃 ' + item.dropped + ' · 待写 ' + item.pending);
      if (item.so1) runtime.push('SO1 ' + item.so1.transport + ' · 配置账号 ' + qualityNumber(item.so1.configured_accounts) + ' · 并发 ' + qualityNumber(item.so1.capacity) + ' · 执行 ' + item.so1.inflight + ' · 等待 ' + item.so1.waiting);
    }
    qualityStack('qualityRuntime', runtime);
    qualityStack('qualityFindings', (data.findings || []).map(item => JSON.stringify(item)));
    qualityRows('qualityRecentRows', (data.recent || []).map(item => {
      const button = document.createElement('button');
      button.type = 'button'; button.className = 'button button-secondary'; button.textContent = item.request_id.slice(0, 12);
      button.addEventListener('click', async () => {
        try {
          const detail = await api('/admin/service-quality/trace/' + encodeURIComponent(item.request_id));
          setText('qualityTrace', JSON.stringify(detail, null, 2));
        } catch (error) {
          setText('qualityTrace', '请求明细不可用：' + error.message);
        }
      });
      return [qualityTime(item.timestamp), featureNames[item.feature] || item.feature, outcomeNames[item.outcome] || item.outcome, item.http_status, qualityNumber(item.duration_ms), button];
    }), 6);
    renderGlobalStatus(data.state === 'ok', !data.runtime?.control?.stale && Boolean(data.runtime?.control), (data.findings || []).length);
  }
  async function refreshQuality() {
    if (state.loading) return;
    state.loading = true;
    const button = $('refreshButton');
    button.disabled = true;
    const filters = ['qualityWindow', 'qualityFeature', 'qualityBuild'].map(id => $(id));
    filters.forEach(item => { item.disabled = true; });
    try {
      const params = new URLSearchParams({window: $('qualityWindow').value, feature: $('qualityFeature').value, build: $('qualityBuild').value});
      renderQuality(await api('/admin/service-quality?' + params.toString()));
    } catch (error) {
      qualityPayload = null;
      setText('qualityState', '读取失败，已显示的历史数据不可作为当前状态');
      if ((error.status === 401 || error.status === 403) && !state.authPrompted) {
        state.authPrompted = true; openTokenDialog('管理接口要求填写 WEBUI_ADMIN_TOKEN。');
      }
      showToast('服务质量读取失败', 'error');
    } finally {
      state.loading = false; button.disabled = false;
      filters.forEach(item => { item.disabled = false; });
    }
  }
  function bindQuality() {
    ['qualityWindow','qualityFeature','qualityBuild'].forEach(id => $(id)?.addEventListener('change', () => refreshQuality()));
    $('qualityExport')?.addEventListener('click', () => {
      if (!qualityPayload) { showToast('没有可导出的真实数据', 'error'); return; }
      const url = URL.createObjectURL(new Blob([JSON.stringify(qualityPayload, null, 2)], {type: 'application/json'}));
      const anchor = document.createElement('a'); anchor.href = url; anchor.download = 'service-quality.json'; anchor.click();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    });
    window.setInterval(() => { if (!document.hidden) refreshQuality(); }, 30000);
  }

  function storageBytes(value) {
    return value == null || !Number.isFinite(Number(value)) ? '—' :
      (Number(value) / 1048576).toFixed(2) + ' MiB';
  }

  async function refreshStorage() {
    if (state.loading) return;
    state.loading = true;
    const button = $('refreshButton');
    button.disabled = true;
    try {
      const data = await api('/admin/storage-governance');
      const snapshot = data.snapshot || {};
      const binlog = data.binlog || {};
      const labels = {image_cache:'图片缓存', upstream_snapshots:'上游快照', logs:'日志',
        updates:'更新暂存', deployment_backups:'部署备份', diagnostics:'诊断文件',
        service_quality:'体验采集 SQLite', contact_risk:'举报业务 SQLite',
        legacy_updates:'旧更新及状态目录', deployment_candidates:'部署候选',
        legacy_deployment_backups:'历史部署备份', legacy_deployment_candidates:'历史部署候选',
        storage_history:'存储历史', file_watch_state:'文件监控状态', file_watch_config:'文件监控配置',
        parser_config:'解析器配置', dynamic_config:'动态接口配置', main_config:'主服务配置',
        monitor_config:'蓝奏配置', monitor_state:'蓝奏状态', so1_session:'SO1 会话',
        so1_token:'SO1 凭据文件', browser_runtime:'浏览器组件'};
      const layout = data.layout || {};
      setText('storageLayout', '项目：' + (layout.project_root || '—') + '\n' +
        '现有业务数据：' + (layout.local_data || '—') + '\n' +
        '新部署数据根目录：' + (layout.deployment_data_home || '—') + '\n' +
        '新更新包：' + (layout.update_home || '—') + '\n' +
        '兼容状态目录：' + (layout.update_control_home || '—') + '\n' +
        '部署备份：' + (layout.backup_home || '—') + '\n' +
        '部署候选：' + (layout.candidate_home || '—') + '\n' +
        '旧数据保留，不自动迁移数据库或删除历史包。');
      setText('storageFree', storageBytes(data.project_volume?.free));
      setText('storageSnapshot', snapshot.data_bytes == null || snapshot.index_bytes == null ? '—' :
        storageBytes(Number(snapshot.data_bytes) + Number(snapshot.index_bytes)));
      setText('storageBinlog', storageBytes(binlog.bytes));
      setText('storageState', ({ok:'最近采集', stale:'采集已过期', unavailable:'尚未采集'})[data.state] || '未知');
      qualityRows('storageRows', Object.entries(data.assets || {}).map(([key,item]) =>
        [labels[key] || key, item.path || '—', storageBytes(item.bytes), item.files, storageBytes(item.volume?.free),
         item.exists === false ? '不存在' : (item.complete ? '完整' : '不完整')]), 6);
      qualityRows('storageHistory', (data.history || []).slice().reverse().map(item =>
        [qualityTime(item.hour), storageBytes(item.project_volume_free), storageBytes(item.snapshot_data_bytes),
         storageBytes(item.binlog_bytes)]), 4);
      const policy = data.policy || {};
      setText('storagePolicy', '快照可用期：' + (policy.snapshot_max_age_days ?? '—') + ' 天\n' +
        '物理记录保留：' + (policy.snapshot_retention_days ?? '—') + ' 天\n' +
        '行数上限：' + (policy.snapshot_max_rows ?? '—') + '\n' +
        '新记录载荷上限：' + storageBytes(policy.snapshot_max_payload_bytes) + '\n' +
        '图片缓存软预算：' + storageBytes(policy.image_cache_budget_bytes) + '\n' +
        '运行日志：' + storageBytes(policy.log_max_bytes) + ' × ' + ((policy.log_backups ?? 0) + 1) + '\n' +
        '磁盘预留：至少 ' + storageBytes(policy.minimum_free_bytes) + ' 或 ' +
        (policy.minimum_free_percent ?? '—') + '%（取较大者）');
      setText('storageReap', JSON.stringify({last_reap:data.last_reap, image_reap:data.image_reap, quarantine_reap:data.quarantine_reap, snapshot, binlog}, null, 2));
      state.authPrompted = false;
    } catch (error) {
      setText('storageState', '读取失败，之前显示的数据不可作为当前状态');
      if ((error.status === 401 || error.status === 403) && !state.authPrompted) {
        state.authPrompted = true;
        openTokenDialog('管理接口要求填写 WEBUI_ADMIN_TOKEN。');
      }
      showToast(error.message || '状态读取失败', 'error');
    } finally {
      state.loading = false;
      button.disabled = false;
    }
  }

  async function refresh() {
    if (document.body.dataset.consoleUi === 'storage-governance') return refreshStorage();
    if (document.body.dataset.consoleUi === 'service-quality') return refreshQuality();
    if (state.loading) return;
    state.loading = true;
    const button = $('refreshButton');
    button.disabled = true;
    button.setAttribute('aria-busy', 'true');
    button.querySelector('span').textContent = '刷新中';

    const requests = [
      { label: '系统总览', path: '/admin/overview' },
      { label: '封号 Provider', path: '/admin/query-console/lolban' },
      { label: '审计记录', path: '/admin/audit?limit=10' },
      { label: '日志摘要', path: '/admin/logs' },
      { label: 'Windows 服务状态', path: '/admin/service/status' },
      { label: '构建信息', path: '/build-info' }
    ];
    const results = await Promise.allSettled(requests.map((item) => api(item.path)));
    const values = results.map((result) => result.status === 'fulfilled' ? result.value : null);
    const failures = results
      .map((result, index) => result.status === 'rejected' ? { ...requests[index], error: result.reason } : null)
      .filter(Boolean);
    const [overview, lolban, audit, logs, serviceStatus, buildInfo] = values;

    try {
      const mainHealthy = renderMainService(overview || {});
      const controlHealthy = renderControlService(serviceStatus || {}, buildInfo || {}, endpointFailure(results, 5));
      renderBuild(buildInfo || {});
      renderProviders(lolban || {}, endpointFailure(results, 1));
      const degraded = collectDegraded(overview || {}, lolban || {}, serviceStatus || {}, failures);
      renderDegraded(degraded);
      renderAudit(audit || {}, endpointFailure(results, 2));
      renderLogs(logs || {}, endpointFailure(results, 3));
      renderGlobalStatus(mainHealthy, controlHealthy, degraded.length);

      const authFailure = failures.find((item) => item.error?.status === 401 || item.error?.status === 403);
      if (authFailure && !state.authPrompted) {
        state.authPrompted = true;
        openTokenDialog(adminToken() ? '管理令牌验证失败，请检查后重新保存。' : '管理接口要求填写 WEBUI_ADMIN_TOKEN。');
      }
      if (failures.length) {
        showToast(`有 ${failures.length} 项状态读取失败，已在页面中标明原因`, 'error');
      } else {
        state.authPrompted = false;
      }
    } finally {
      state.loading = false;
      button.disabled = false;
      button.removeAttribute('aria-busy');
      button.querySelector('span').textContent = '刷新状态';
    }
  }

  function bindNavigation() {
    const toggle = $('sidebarToggle');
    const backdrop = $('sidebarBackdrop');
    const close = () => document.body.classList.remove('sidebar-open');
    toggle?.addEventListener('click', () => document.body.classList.toggle('sidebar-open'));
    backdrop?.addEventListener('click', close);
    document.querySelectorAll('.sidebar a').forEach((link) => link.addEventListener('click', close));
    window.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') close();
    });
  }

  function bindTokenDialog() {
    const dialog = $('adminTokenDialog');
    const form = $('adminTokenForm');
    const input = $('adminTokenInput');
    $('adminTokenButton')?.addEventListener('click', () => openTokenDialog());
    $('adminTokenClose')?.addEventListener('click', closeTokenDialog);
    $('adminTokenCancel')?.addEventListener('click', closeTokenDialog);
    $('adminTokenClear')?.addEventListener('click', () => {
      storeAdminToken('');
      if (input) input.value = '';
      state.authPrompted = false;
      setTokenUi();
      closeTokenDialog();
      showToast('当前标签页保存的管理令牌已清除', 'success');
      refresh().catch((error) => showToast(error.message || '状态读取失败', 'error'));
    });
    form?.addEventListener('submit', (event) => {
      event.preventDefault();
      const value = input?.value.trim() || '';
      if (!value) {
        showToast('请输入管理令牌，或使用“清除令牌”恢复本机回环访问', 'error');
        input?.focus();
        return;
      }
      if (!storeAdminToken(value)) {
        showToast('浏览器会话存储不可用，无法保存管理令牌', 'error');
        return;
      }
      state.authPrompted = false;
      setTokenUi();
      closeTokenDialog();
      showToast('管理令牌已保存到当前标签页', 'success');
      refresh().catch((error) => showToast(error.message || '状态读取失败', 'error'));
    });
    dialog?.addEventListener('click', (event) => {
      if (event.target === dialog) closeTokenDialog();
    });
    setTokenUi();
  }

  document.addEventListener('DOMContentLoaded', () => {
    bindNavigation();
    bindTokenDialog();
    if (document.body.dataset.consoleUi === 'service-quality') bindQuality();
    if (document.body.dataset.consoleUi === 'storage-governance') {
      window.setInterval(() => { if (!document.hidden) refreshStorage(); }, 30000);
    }
    $('refreshButton')?.addEventListener('click', () => {
      refresh().catch((error) => showToast(error.message || '状态读取失败', 'error'));
    });
    refresh().catch((error) => showToast(error.message || '状态读取失败', 'error'));
  });
})();
