# Architecture

## LolBan 处罚与登录提示契约

`parse_response` 按指令类型处理完整数组，`to_lolban_payload`、`clean_payload` 和快照恢复复用同一规范化器。v2 数据保留旧键、精确处罚状态、处罚和提示数组，并分别给出 `login_status` 与 `query_status`。HTTP 与 GroupGuard 共用文本格式和业务错误类别。WebUI 直连与正式链路展示相同语义，继续按实际端点显示有效解析模式。参阅 [JudgeLogin 观察契约](contracts/WEGAME_JUDGELOGIN.md)。

## Query image latency boundary

Business/query data and decorative image assets have different freshness requirements and therefore different request boundaries.

1. Business services fetch player history, ranks, augment statistics and other query data through their existing upstream/snapshot policy. Image optimization must not replace current business data with a long-lived image cache.
2. Once a business payload is available, renderers resolve profile/champion/item/augment artwork from the local image cache first.
3. Missing decorative assets do **not** synchronously block the user query by default. The current render uses available local assets or a placeholder and schedules the missing CDN asset in a bounded process-wide background pool.
4. Background asset refresh uses single-flight per URL plus a short failure cooldown. Background failures are not written into the long-lived negative cache, so a temporary CDN failure can be retried later.
5. `IMAGE_ASSET_BLOCKING_FETCH_ENABLED=1` is an explicit maintenance/diagnostic escape hatch. Normal query rendering must not depend on it.
6. Battle PNGs use a short server-side final-image cache keyed only by fields that affect the visible render plus a renderer version and footer values. A changed business payload therefore gets a different cache key.
7. A battle render produced while required local image assets are still warming is returned immediately but is not stored in the final-image cache. After background refresh completes, the next query can render the complete artwork and then cache it.
8. HTTP responses remain `Cache-Control: no-store`; the server-side render cache is an implementation optimization and does not authorize clients or intermediaries to retain player query images.

The request path is therefore:

```text
third-party business/query data
        |
        v
short-lived final render cache ---- hit ---> return
        |
       miss
        v
local image asset cache
        | missing decorative asset
        +---------------------------> background CDN refresh
        |
        v
Pillow render -> latency-oriented PNG encode -> return
                                      |
                                      +-> cache only when required assets are complete
```

This boundary deliberately optimizes image latency without claiming that a slow third-party business API can be made sub-second locally.

## Release self-update execution boundary

The 6178 control process owns Release discovery, download, pause/resume/reconnect, SHA-256 verification, safe extraction, and V3 manifest validation.

After verification, the deployment boundary moves outside the NSSM service process tree:

1. The updater writes `Start-VerifiedReleaseUpdate.ps1` into the verified Release staging directory.
2. `release_task_scheduler.py` writes `Task-VerifiedReleaseUpdate.ps1` beside it.
3. Windows Task Scheduler creates/overwrites the fixed `LOLDataSystem-ReleaseDeploy` task and runs it as `SYSTEM` with highest privileges.
4. The Task Scheduler-owned PowerShell writes `deployment.pid` before any deployment delay, then writes `launch.log` and invokes the verified helper.
5. The verified helper starts the formal V3 deployer, whose transcript is `update.log`.
6. The V3 deployer may stop and replace the `LOLDataSystem` service without losing its own launcher, because Task Scheduler—not the service being replaced—owns the deployment process.
7. After 6178 returns, status reconciliation uses the real deployment PID plus current build commit to classify `deploying`, `complete`, or `failed`.

The task action contains no GitHub credential. GitHub Release Token use ends at the authenticated GitHub API/download boundary; the scheduler receives only local verified staging paths.

## SO1 HTTP candidate safety boundary (unreleased)

Separate worker-owned HTTP Sessions from private account cookie snapshots. Authentication refresh may serialize state updates, but the query body does not hold an account-wide lock. Readiness checks transport and authentication separately, without login or account rotation. Session initialization belongs to startup or the explicit existing admin action, not the readiness route. Preserve the existing V3 field names and readiness assertions; transport reachability alone is not authenticated readiness.

## WeGame battle-history fallback provider

`core.lifespan` wraps the configured So1 client with `services.wegame_gateway_client.HybridSo1Client` only when `WEGAME_GATEWAY_URL` is configured; otherwise the original client object is returned unchanged. Attribute access (`transport`, `_accounts`, `_max_concurrent_pages`, browser lifecycle, `check_readiness`, manual login) stays delegated to the primary So1 client, so readiness continues to describe So1 rather than the optional fallback.

Data flow for battle history:

```text
query_cross / query_cross_time
        |
        v
HybridSo1Client ---- primary success / recoverable partial ----> So1 raw (unchanged)
        |
        +-- primary exception or unusable payload
        v
WeGameSo1Adapter -> WeGameGatewayClient -> LAN gateway /wegame/cross_raw or /wegame/basic
        |
        +-- legacy basic/ranked/history (basic marked _resolved_provider=wegame)
        v
consume_cross_raw -> validate_battle_identity -> build_cross_pretty
```

The fallback gateway runs on a Windows host with a logged-in WeGame client. Its results are bounded to the recent WeGame window and use the WeGame openid in the legacy `puuid` slot. The marker keeps them out of the So1 snapshot namespace: `query_cross` serves a fresh WeGame fallback response but never writes or replaces a So1 history snapshot with it, and recoverable So1 partial-history snapshots keep their existing behavior. The gateway URL, Token, HTTP timeout and total fallback timeout are validated in `core/config.py`; the Token is never logged or returned by the WebUI/admin summaries.


## Passive service quality

5001 ASGI middleware opens one scoped trace per supported business route, records completion after ASGI response send, and enqueues an allowlisted event. Context variables propagate to `asyncio.to_thread` and explicitly to ARAM worker tasks. A bounded daemon writes `data/service-quality.db` using SQLite WAL. The 6178 control process reads history without upstream calls and independently writes its own process heartbeat. `/service-quality` is the public UI shell; `/admin/service-quality` and `/admin/service-quality/trace/{request_id}` inherit the existing admin authentication. Aggregation uses mergeable histogram bins rather than averaging percentiles. Request IDs are random server UUIDs; raw payloads, URLs, usernames, QQ IDs and credential material are excluded. Resource gauges describe the Python processes, not whole-machine utilization or browser children.

## Storage governance

services/storage_governance.py defines canonical policy and an API-owned daemon started in lifespan after a 60-second grace. It observes the actual project and configured asset volumes, queries local MySQL metadata/binlog inventory without upstream calls, and records at most 168 hourly points in an atomically replaced data/storage-governance.json. Inventory is bounded by entry count/time and avoids following symlinks/reparse points; incomplete values are lower bounds. 6178 /storage-governance is a public shell, /admin/storage-governance is authenticated and reads the status file only. Database methods own snapshot admission and reaping; quality writer owns SQLite pruning and WAL pressure; image store owns regenerable cache eviction; updater owns its stale partials; no generic recursive deletion of arbitrary runtime assets. Protected business records, credentials, verified packages and rollback backups are inventory-only until recovery requirements are proven.

## Deployment storage layout

core/storage_paths.py is the common path registry for local runtime defaults, deployment paths and inventory. The existing project/data directory and project logs/config/state retain their physical paths for backward-compatible upgrade/rollback. The new deployment artifact root is a sibling of the checkout (<project>-data), containing updates, backups and candidates. A distinct control root preserves updater state and token across old/new releases, including Task Scheduler PID/exit marker reconciliation across both staging roots. Existing old staging/backup/candidate locations remain visible. MySQL remains a separately managed server; actual @@datadir and log_bin_basename are diagnostic metadata only. No new upstream requests or additional always-on service.


## BDU — Battle Data Utilization

SBC GroupGuard sends typed battle parameters and passes an opaque list context
when selecting a match. The released route still accepts name/region and
query_tail through the compatibility adapter. The server owns resolution,
match and participant identity checks, and statistics. Live response status is determined by the upstream contract,
not an undocumented profile metadata enum. Upstream access and applicable
data-use restrictions remain authoritative. The legacy direct API retains
its ten-row projection; group delivery uses the versioned 15-row model.
Non-target participant account identifiers are excluded from detailed output;
the direct raw envelope is intentionally narrowed to known anonymous peer
metrics. This does not grant new upstream access or permission to disclose
restricted data.

`server_info` resolves server/PUUID, followed by the existing overview and match
analysis requests. The pure activity-only path skips match analysis. Group
views share at-most-60-second data and at-most-30-second activity caches,
bounded per-app singleflight (64 in-flight keys), at most 128 entries per data
cache and per-name revocation across region aliases. Explicit refusal does not
cause account rotation or snapshot fallback. The compatibility correction
does not extend historical storage/reuse: the existing PUBLIC metadata
admission rule and identity binding remain prerequisites for snapshot
writes/recovery, and a typed transient history error is required for recovery.
Other live responses do not enter persistent history. Unknown or old unbound
snapshots cannot authorize a result. On other history failures,
normal refusal/failure semantics apply. Snapshot persistence is optional,
bounded to 8 in-flight writers, pretty-only, and retains all existing DLM
admission/retention limits. Historical reads check both the DB row age and
actual observed timestamp; older observations cannot overwrite newer ones.

An opaque random context token identifies the exact platform/gameId sequence
of a delivered list for five minutes (max 256 server contexts); match selection
must not use a newly shifted index. The consumer scopes token forwarding by
backend, group, requester and target, without sending QQ identities to this
service. This token is not an authorization grant.

Overview and list use bounded local asset lookup with the existing optional
nonblocking refresh. Match images take peer Riot IDs from a view-only
projection associated with the exact cached match and roster. The existing
cache TTL and revocation apply to these labels. Public structured output
and stored snapshots keep the shared statistics roster. Last activity is the
observed lastGameDate in Beijing time, not presence. Arena placement is not
converted to an ordinary win/loss. Statistics are derived from validated
matches; unverified upstream aggregate denominators are not assumed.

## SBC service ownership

GET /api/v1/query/capabilities describes the canonical lol-query.v1 contract.
POST /api/v1/query accepts stable feature IDs and typed parameters. The
GroupGuard query/report endpoints keep their released compatibility contracts.
The legacy query adapter translates prior battle tails into a BattleQueryIntent.
Canonical battle requests build the same intent from typed region, mode, view
and match selection fields. Both share upstream execution, identity validation,
data cache, singleflight, snapshot and analytical projection.

Overview and list images can render bounded plain-text consumer annotations in
a footer after business and freshness information. The business payload, cache
and snapshot carry no annotations. The service renders generic images and
text and returns structured battle data. Consumer commands, help and transport
remain in the consumer. The GroupGuard architecture document records the
cross-repository responsibility matrix.

## BDU-VQ rendering audit and budgets

PNG budgets apply to the dedicated renderer. The overview retains its
100 KiB ceiling and 80 KiB encode target without annotations. The list
keeps its previous 450 KiB ceiling for exceptional icon-heavy images.
A failed or oversized detail or analysis renderer can use the existing
generic card with the 450 KiB ceiling. An unrenderable image uses the
existing compatible text/forward fallback. Existing global delivery
limits and SHA-256 integrity are unchanged.

| View | SBC renderer and main deficiency | BDU-VQ rendering | PNG target/ceiling | Verification |
| --- | --- | --- | --- | --- |
| Overview | Dedicated 820px summary, latest match, freshness, optional guidance | Preserve the existing layout, statistics, guidance and source labels | 80 KiB without guidance, 100 KiB annotated | Compare encoded images; verify live, cache, historical and partial states |
| List | Dedicated 960px layout with up to 15 rows, including assets; RGB payload could be large | Same rows, layout, ordering, optional annotation, and bounded local assets. Prefer indexed PNG | 250 KiB target, existing 450 KiB ceiling | Compare 15 rows, worst-case assets, context stability and response size |
| Match | Generic text card, decimal configuration IDs and an unstructured participant report | Verified target identity, compact match metrics and configuration, stable team rows, KDA and damage bars. Keep all 24 supported rows | 150 KiB | Ten-player ranked and Hextech, 24-player Arena, missing data, long names and PNG integrity |
| Ranked | Generic card repeated queue/rank text and lacked a comparison layout | Align current, highest, and previous ranks with wins and available losses | 80 KiB | Known/unknown history and empty ranked data |
| Champions | Generic card listed champion results without aligned metrics | Usage counts and share bars, win rate and average KDA | 100 KiB | All supported champion rows and mode-filtered scope |
| Performance | Generic card repeated long prose per mode | Compact aligned blocks for validated per-mode metrics and sample counts | 100 KiB | Missing denominators, per-mode labels, and filtered scope |
| Modes | Generic text card made mode counts difficult to compare | Aligned counts, proportion bars, win rate and KDA | 80 KiB | All modes, empty results and non-binary modes |
| Time | Direct text from verified last-game activity | Preserve text delivery and structured time where requested | No image | Existing time and delivery contract tests |
| Text, forward, structured | Shared content projection | Preserve existing formats and data; dedicated cards consume the same projection | Existing transport limits | Canonical and legacy wire regression |

New analysis cards use flat bounded canvases and the existing cached fonts
and PNG encoder. The palette-first pass uses the existing Pillow dependency
with the fast octree quantizer. Layouts have fixed column widths and bounded
row counts. Team ordering preserves provider order within the same team,
uses neutral treatment for unknown or nonstandard groups, and never assumes
a two-team format for Arena. Rendering neither calls player upstreams nor
adds new fetch queues, image cache keys, storage fields, or persistent writers.
