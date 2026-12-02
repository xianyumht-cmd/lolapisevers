from __future__ import annotations

from .components import icon, render_console_shell


def _metric_card(
    icon_name: str,
    label: str,
    state_id: str,
    detail_id: str,
    detail: str,
) -> str:
    return f'''<article class="metric-card">
  <div class="metric-icon">{icon(icon_name)}</div>
  <div>
    <span>{label}</span>
    <strong id="{state_id}" class="skeleton-text skeleton-title">读取中</strong>
    <small id="{detail_id}" class="skeleton-text">{detail}</small>
  </div>
</article>'''


def _loading_state(label: str) -> str:
    return (
        '<div class="empty-state loading-state">'
        '<span class="loading-spinner" aria-hidden="true"></span>'
        f'{label}</div>'
    )


def render_overview_page() -> str:
    content = f'''
<section class="page-header">
  <div>
    <p class="eyebrow">WEBUI-CONTROL-PANEL-003 · P0</p>
    <h1>控制台总览</h1>
    <p>统一查看服务健康、查询 Provider、降级项、配置变更和最近错误。</p>
  </div>
  <div class="page-actions">
    <button class="button button-primary" id="refreshButton" type="button">{icon('refresh')}<span>刷新状态</span></button>
  </div>
</section>

<section class="metric-grid" aria-label="核心状态">
  {_metric_card('server', '5001 主接口', 'mainServiceState', 'mainServiceDetail', '等待健康检查')}
  {_metric_card('monitor', '6178 控制台', 'controlServiceState', 'controlServiceDetail', '等待服务状态')}
  {_metric_card('plug', '已加载 Provider', 'providerMetric', 'providerMetricDetail', '等待运行态数据')}
  {_metric_card('alert-triangle', '当前降级项', 'degradedMetric', 'degradedMetricDetail', '等待诊断结果')}
</section>

<section class="dashboard-grid">
  <article class="panel panel-span-2">
    <header class="panel-header">
      <div><h2>服务运行状态</h2><p>5001 与 6178 的实时健康和构建信息</p></div>
      <span class="badge badge-neutral skeleton-text" id="buildBadge">构建信息读取中</span>
    </header>
    <div class="service-list">
      <div class="service-row">
        <div class="service-name"><span class="service-symbol">{icon('server')}</span><div><strong>LOLDataSystem API</strong><small>http://127.0.0.1:5001</small></div></div>
        <span class="badge badge-neutral" id="mainServiceBadge">读取中</span>
        <span class="service-message skeleton-text" id="mainServiceMessage">等待健康检查</span>
      </div>
      <div class="service-row">
        <div class="service-name"><span class="service-symbol">{icon('monitor')}</span><div><strong>Control WebUI</strong><small>http://127.0.0.1:6178</small></div></div>
        <span class="badge badge-neutral" id="controlServiceBadge">读取中</span>
        <span class="service-message skeleton-text" id="controlServiceMessage">等待运行状态</span>
      </div>
    </div>
  </article>

  <article class="panel">
    <header class="panel-header"><div><h2>快捷操作</h2><p>进入常用管理功能</p></div></header>
    <div class="quick-actions">
      <a href="/query-console/lolban">{icon('shield')}<span><strong>封号查询</strong><small>Provider 与正式链路</small></span>{icon('chevron-right')}</a>
      <a href="/parser-center">{icon('workflow')}<span><strong>接口与解析中心</strong><small>请求、解析和模板</small></span>{icon('chevron-right')}</a>
      <a href="/parser-center/secrets">{icon('key')}<span><strong>Secret 与备份</strong><small>密钥、备份和回滚</small></span>{icon('chevron-right')}</a>
      <a href="/diagnostics">{icon('activity')}<span><strong>诊断与修复</strong><small>检查生产运行状态</small></span>{icon('chevron-right')}</a>
    </div>
  </article>

  <article class="panel panel-span-2">
    <header class="panel-header">
      <div><h2>封号 Provider</h2><p>磁盘配置与 5001 当前运行态</p></div>
      <a class="text-link" href="/query-console/lolban">管理 Provider {icon('arrow-up-right')}</a>
    </header>
    <div class="table-wrap">
      <table>
        <thead><tr><th>顺序</th><th>Provider</th><th>方法</th><th>状态</th><th>运行态</th></tr></thead>
        <tbody id="providerRows"><tr><td colspan="5">{_loading_state('正在读取 Provider…')}</td></tr></tbody>
      </table>
    </div>
  </article>

  <article class="panel">
    <header class="panel-header"><div><h2>降级与告警</h2><p>需要关注但未必阻断服务</p></div></header>
    <div class="stack-list" id="degradedList">{_loading_state('正在读取诊断状态…')}</div>
  </article>

  <article class="panel">
    <header class="panel-header"><div><h2>最近配置变更</h2><p>来自操作审计记录</p></div><a class="text-link" href="/?tab=system">查看审计</a></header>
    <div class="timeline" id="auditList">{_loading_state('正在读取审计记录…')}</div>
  </article>

  <article class="panel panel-span-2">
    <header class="panel-header"><div><h2>最近错误与日志</h2><p>只展示文件与状态，不暴露 Secret</p></div><a class="text-link" href="/?tab=logs">打开日志中心</a></header>
    <div class="log-summary" id="logList">{_loading_state('正在读取日志摘要…')}</div>
  </article>
</section>
'''
    return render_console_shell(
        active="overview",
        title="控制台总览",
        content=content,
        body_marker="p0",
    )


def render_service_quality_page() -> str:
    content = f'''
<section class="page-header">
  <div><p class="eyebrow">服务质量 · 被动观测</p><h1>服务质量</h1>
    <p>查询结果、阶段耗时、数据来源和实际运行版本。刷新不发起任何上游查询。</p></div>
  <div class="page-actions">
    <button class="button button-secondary" id="qualityExport" type="button">导出脱敏摘要</button>
    <button class="button button-primary" id="refreshButton" type="button">{icon('refresh')}<span>刷新状态</span></button>
  </div>
</section>
<section class="panel quality-filters">
  <label>时间范围 <select id="qualityWindow"><option value="1h">最近 1 小时</option><option value="24h" selected>最近 24 小时</option><option value="7d">最近 7 天</option><option value="30d">最近 30 天</option><option value="365d">最近一年</option></select></label>
  <label>业务 <select id="qualityFeature"><option value="all">全部</option><option value="battle">战绩</option><option value="shard">合集</option><option value="aram">海符榜</option><option value="lolban">封号</option><option value="dynamic">动态查询</option><option value="scammer">查骗子</option><option value="peer">查同行</option><option value="unknown">未分类</option></select></label>
  <label>运行版本 <select id="qualityBuild"><option value="all">全部</option></select></label>
  <span id="qualityState" role="status">读取中</span>
</section>
<section class="metric-grid" aria-label="服务质量指标">
  {_metric_card('activity', '业务请求', 'qualityRequests', 'qualityRequestsDetail', '待采集')}
  {_metric_card('check', '有效结果率', 'qualitySuccess', 'qualitySuccessDetail', '待采集')}
  {_metric_card('history', 'P95 响应耗时', 'qualityP95', 'qualityP95Detail', '待采集')}
  {_metric_card('alert-triangle', '降级结果', 'qualityDegraded', 'qualityDegradedDetail', '待采集')}
</section>
<section class="dashboard-grid">
  <article class="panel panel-span-2">
    <header class="panel-header"><div><h2>请求趋势</h2><p>按时间桶显示请求量、失败及 P95；无样本不补零。</p></div></header>
    <div id="qualityTrend" class="quality-trend"></div>
    <div class="table-wrap"><table><thead><tr><th>时间</th><th>请求</th><th>失败</th><th>有效率</th><th>P95 (ms)</th></tr></thead><tbody id="qualityTrendRows"></tbody></table></div>
  </article>
  <article class="panel">
    <header class="panel-header"><div><h2>采集与运行状态</h2><p>来自本地采集心跳，不触发 SO1 登录或探测。</p></div></header>
    <div id="qualityRuntime" class="stack-list"></div>
  </article>
  <article class="panel panel-span-2">
    <header class="panel-header"><div><h2>业务质量</h2><p>成功、有效空结果、降级、失败、未知均独立统计。</p></div></header>
    <div class="table-wrap"><table><thead><tr><th>业务</th><th>样本</th><th>有效率</th><th>P50</th><th>P95</th><th>P99</th><th>结果分类</th></tr></thead><tbody id="qualityFeatureRows"></tbody></table></div>
  </article>
  <article class="panel">
    <header class="panel-header"><div><h2>异常线索</h2><p>候选规则，不自动重启、切换账号或修改配置。</p></div></header>
    <div id="qualityFindings" class="stack-list"></div>
  </article>
  <article class="panel panel-span-2">
    <header class="panel-header"><div><h2>专项阶段与 Provider</h2><p>阶段可并行或嵌套，耗时不可直接求和；账号及 Provider 槽位为匿名编号。</p></div></header>
    <div class="table-wrap"><table><thead><tr><th>指标</th><th>样本</th><th>均值</th><th>P50</th><th>P95</th><th>P99</th><th>结果分类</th></tr></thead><tbody id="qualityMetricRows"></tbody></table></div>
  </article>
  <article class="panel">
    <header class="panel-header"><div><h2>缓存及数据来源</h2><p>命中率仅以已知来源为分母；读取方式与原始来源分开，未知数据年龄不显示为零。</p></div></header>
    <div class="table-wrap"><table><thead><tr><th>分类</th><th>数量</th></tr></thead><tbody id="qualitySourceRows"></tbody></table></div>
  </article>
  <article class="panel panel-span-2">
    <header class="panel-header"><div><h2>实际运行版本比较</h2><p>按事件所携带的运行提交比较，非 GitHub 最新代码；样本结构不同不可直接归因。</p></div></header>
    <div class="table-wrap"><table><thead><tr><th>提交</th><th>请求</th><th>有效率</th><th>P50</th><th>P95</th><th>P99</th></tr></thead><tbody id="qualityBuildRows"></tbody></table></div>
  </article>
  <article class="panel">
    <header class="panel-header"><div><h2>统计说明</h2><p>有效率包括有效空结果与降级成功；参数错误不计入分母，未知与取消不算成功。</p></div></header>
    <p>P95 至少 20 个样本，P99 至少 100 个样本。分位数为固定直方图上界，超过最大桶显示未知。</p>
    <p>本页面统计 API 交付，不表示 OneBot 或 QQ 已成功投递。完整请求明细保留 7 天。</p>
  </article>
  <article class="panel panel-span-2">
    <header class="panel-header"><div><h2>最近脱敏请求</h2><p>点击请求 ID 查看阶段明细。只保留随机请求 ID、分类、耗时与版本。</p></div></header>
    <div class="table-wrap"><table><thead><tr><th>时间</th><th>业务</th><th>结果</th><th>HTTP</th><th>耗时 (ms)</th><th>追踪</th></tr></thead><tbody id="qualityRecentRows"></tbody></table></div>
  </article>
  <article class="panel">
    <header class="panel-header"><div><h2>请求明细</h2><p>已脱敏事件</p></div></header>
    <pre id="qualityTrace" class="quality-trace">请选择请求</pre>
  </article>
</section>
'''
    return render_console_shell(active="service-quality", title="服务质量",
                                content=content, body_marker="service-quality")

def render_storage_governance_page() -> str:
    content = """
<section class="page-header">
  <div><p class="eyebrow">本地运维 · 数据生命周期</p><h1>存储治理</h1>
  <p>后台定期采集，刷新不触发扫描、删除、上游访问或 MySQL 全局变更。</p></div>
  <button class="button button-primary" id="refreshButton" type="button"><span>刷新状态</span></button>
</section>
<section class="metric-grid">
  <article class="metric-card"><div><span>项目所在卷可用空间</span><strong id="storageFree">—</strong></div></article>
  <article class="metric-card"><div><span>MySQL 快照分配空间（估算）</span><strong id="storageSnapshot">—</strong></div></article>
  <article class="metric-card"><div><span>MySQL binlog</span><strong id="storageBinlog">—</strong></div></article>
  <article class="metric-card"><div><span>采集状态</span><strong id="storageState">读取中</strong></div></article>
</section>
<section class="dashboard-grid">
  <article class="panel panel-span-2">
    <header class="panel-header"><div><h2>存储资产</h2><p>不完整扫描仅显示已见下限；目录大小不等于物理磁盘占用。重叠路径不要相加。</p></div></header>
    <div class="table-wrap"><table><thead><tr><th>资产</th><th>实际路径</th><th>已见字节</th><th>文件数</th><th>所在卷剩余</th><th>扫描</th></tr></thead><tbody id="storageRows"></tbody></table></div>
  </article>
  <article class="panel">
    <header class="panel-header"><div><h2>生命周期策略</h2><p>当前运行策略，非可编辑配置。</p></div></header>
    <pre id="storageLayout" class="quality-trace"></pre>
    <pre id="storagePolicy" class="quality-trace"></pre>
  </article>
  <article class="panel">
    <header class="panel-header"><div><h2>快照回收与数据库诊断</h2><p>仅缓存自动回收；binlog 及物理压缩由管理员评估。</p></div></header>
    <pre id="storageReap" class="quality-trace"></pre>
  </article>
  <article class="panel panel-span-2">
    <header class="panel-header"><div><h2>近七天每小时观测</h2><p>缺少样本不补零；以字节观测变化而非假定可回收空间。</p></div></header>
    <div class="table-wrap"><table><thead><tr><th>时间</th><th>项目卷剩余</th><th>快照数据分配</th><th>binlog</th></tr></thead><tbody id="storageHistory"></tbody></table></div>
  </article>
</section>
"""
    return render_console_shell(active="storage-governance", title="存储治理",
                                content=content, body_marker="storage-governance")
