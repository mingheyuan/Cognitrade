# 报告与采集埋点（2026-10-02）

项目内只保留 OTel 初始化、上下文传递和埋点。监控存储、查询、账号、看板均由项目外的 SigNoz 提供，不新增业务表、API 或监控页面。

## 链路与边界

```text
Cognitrade Python OTel SDK
  → OTLP/HTTP protobuf（/v1/logs 和 /v1/traces）
  → SigNoz Collector（Docker 内 4318）
  → ClickHouse → SigNoz UI（http://localhost:3301）
```

独立部署目录：`/Users/zhoujiaming/Documents/ChatGPT/cognitrade-observability`。本地运行命令、账号及看板见该目录的 `README.md`。

项目通过环境变量启用，默认关闭：

```dotenv
COGNITRADE_OTEL_ENABLED=true
OTEL_SERVICE_NAME=cognitrade
OTEL_RESOURCE_ATTRIBUTES=deployment.environment.name=local
OTEL_EXPORTER_OTLP_ENDPOINT=http://cognitrade-monitoring-ingester:4318
OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
```

Collector 地址是独立 Docker 网络内的服务别名；宿主机上的 Python 改用 `http://127.0.0.1:4318`。监控端不可用不阻断业务。

## 报告埋点

业务属性均以 `cognitrade.` 开头，下表省略前缀。OTel 自动携带 trace ID、span ID、时间戳和 service resource。

| 事件 / Span | 内容 | 落点 |
|---|---|---|
| `report.generate` | run ID、manifest ID/hash、耗时、结果、token 汇总、完整性、输入快照数、缺失字段数、披露缺口数 | `TurnRunner.run` 执行及 finalize 外围 |
| `codex.generate` | 一次 SDK 调用的 input/output/total/cached/reasoning tokens、模型、SDK thread/turn ID、耗时、失败类型、用量完整性 | `codex_transport.execute` |
| `report.input` | 快照 ID/hash、标的、维度、可用性、质量 | 冻结 request 的 snapshots |
| `data.field`，`usage=report_input` | 输入中的每个字段路径、缺失情况、已有来源绑定 | 同上，仅元数据 |
| `report.input_gap` | 原有输入检查的 data issues / evidence gaps / input blockers | frozen manifest 的 preflight |
| `report.document_read` | 工具实际返回的文档 hash、字符范围、corpus hash | `FrozenReadSession.call`，排除只列目录 |
| `report.gap` | 最终披露的维度、字段、原因、状态、级别 | UZI synthesis 的 `data_gaps` |

执行开始另发 `.started` 事件，长任务可先在 Logs 中找到 run ID。大量字段作为结构化日志，避免 Span 属性数量上限。

### Token 与耗时口径

- 每次 transport 创建新的 ephemeral SDK thread；只取本次调用最后一份累计 `total`，不累加连续更新。
- cached input 是 input 的子集，reasoning output 是 output 的子集，不重复加入 total。
- 失败后收到过用量记 `partial`，没有用量记 `unknown`；未知用量的模型调用不写 token=0。
- 报告汇总是**已观测用量**；同时看 `usage_complete`、`unknown_calls`、`partial_calls`。不完整时只是下界。
- 重试调用各计一次；恢复保持同一个 run ID，每次执行独立 Span，`usage_scope=execution_attempt`。跨恢复可按 run ID 求和。
- 从已完成 response 缓存直接返回不产生新的生成事件或 token。
- 生成耗时是执行至 finalize 的墙钟耗时，不是并行模型耗时之和；排队、此前冻结输入、之后按需下载 HTML/PDF 不计入。
- Graph、超时工具线程、UZI 并发阶段用每次新建的 `copy_context()` 传递关联，防止报告串线。

“报告输入”表示交给流程的材料，“工具实际读取”表示返回给模型的范围，均不证明最终结论采用了该事实。历史未采集的 token 不能事后精确还原。

## 采集与字段埋点

| 事件 / Span | 内容 |
|---|---|
| `collection.execute` | job ID、耗时、异常类型；`returned` 只表示协调器返回，业务成功与否以数据结果/原任务状态为准 |
| `data.snapshot` | 快照 ID/hash、task ID、标的、维度、日期、availability、quality、origin、来源版本、缺口原因、字段数量 |
| `data.field` | field path、field role、provider、origin type、来源精度、字段状态、值数量、空值数量、业务缺失数量 |
| `data.source` | evidence ID/hash、provider、来源种类、去掉认证信息和查询参数的 URL |
| `data.lineage` | 已有宏观/护城河/公司画像派生记录的输入快照 ID/hash、规则版本 |

统一落在 ingestion，并覆盖采集复用、Bundle materialization 及报告输入。采集和报告有独立 Trace，通过 snapshot ID/hash、manifest ID、run ID 关联。

### 每个字段如何覆盖

1. 遍历完整嵌套 payload，时序点 value 也单独覆盖。
2. 数组归并为 `history.*.close` 这样的字段路径，统计**全部行**的 `value_count` / `missing_count`，不抽样、不上传每个单元格原值。
3. 对原生 UZI 的 22 个维度，只补记原生声明但未返回的顶层字段；不增加项目自定义必需字段、数组必需键、类型或最少行数要求。异构数组不按键并集制造缺口。
4. `0` / `false` 是有效值；空值规则直接读取 vendored UZI 的 `EMPTY_SENTINELS`。按 2026-10-07 用户要求，龙虎榜增加有证明的空值例外：完整窗口确实未上榜时，`lhb_records=[]` 和 `matched_youzi=[]` 标为 `allowed_empty`；完整席位与原生关键词匹配无命中时，后者也是合法空。缺少字段、`null`、查询失败或覆盖不完整不获得豁免，策略以 `empty_value_policy=lhb_query_proof_v1` 标明。其他维度继续使用原生规则，非 UZI 自定义契约沿用自己的合法空规则。
5. 优先用已有 `field_sources` 最接近的字段绑定；类型为 `direct` / `derived` / `manual` / `unknown`。
6. `source_scope` / `origin_scope` 标明字段级、快照级继承或未知。只有 `$` 级来源时，不能凭埋点推断精确的每字段引用；派生快照中有明确 provider 绑定的未变字段仍可标为 direct。
7. 相同 snapshot ID 下的 `data.source` 和 `data.lineage` 可追溯证据与派生输入；不上传文档正文、prompt、response、原始财务值或自由文本异常。
8. `field_role=data/diagnostic/metadata` 区分业务字段、采集诊断和元信息。`field_requirement=required/optional/unknown/diagnostic/metadata` 与 `contract_basis` 分开表达要求和依据。当前字段契约版本为 3；22 个 UZI 维度只有 `native_uzi` 声明能产生必需/可选缺口，未声明空值为 `unknown_empty`。`missing_count` 仅为必需缺失；`optional_missing_count`、`allowed_empty_count`、`unknown_empty_count` 分别记录可选缺失、有证明的合法空、未声明空。旧版本的 `ingestion` 要求只保留为历史记录，不能混入当前缺口。
9. 原生声明从 vendored `scripts/lib/pipeline/fetchers/registry.py` 只读解析，22 个维度不另维护复制字典；文件内容哈希形成 `native_contract_version`。原生只校验顶层声明，未声明叶子不继承父字段的必需/可选要求。`native_gap_count` 是按声明计算的缺口，`native_gap_basis=contract_presence_projection`；实际 `_pipeline.quality/data_gaps` 单独保留，绝不据此改写质量或业务数据。
10. 已知 `price_evidence.error_reason` 为诊断，`history.adjust=""` 是未复权配置。归一化 `indicators={}` 未被原生声明为必需，保留为未知空，不伪装成合法空或必需缺口。verified-empty 原生字节仅经现有哈希绑定校验恢复；没有保留字节时不制造 `$` 或一组必需缺失。
11. 每次完整字段投影共享 `field_observation_id`，以 `data.snapshot.field_count` 检查接收完整性。相同快照的新投影替换旧字段集合；`source_fingerprint` 区分同路径不同来源，精确路径和 wildcard 绑定优先于祖先绑定。

`usage=ingestion_validated` 是外层事务提交前的观测，**不声称已持久化**。`collection_reused` 是复用，`bundle_materialized` 是读取冻结材料，不能相加当作新采集量。缺口披露也不代表取得了派生事实。

## 查询与验证

- 报告：按 `cognitrade.run_id` 查报告总览、SDK 调用、输入、读取范围与缺口。
- 字段：筛选 `cognitrade.event = 'data.field'`，再按 snapshot ID、dimension、field_path、provider、origin_type、data_missing 过滤。
- 来源：相同 snapshot ID 下看 `data.source`，派生关系看 `data.lineage`。
- 跨恢复 token：对 `codex.generate` 终态记录按 run ID 求和，不再加上 `report.generate` 中相同的汇总数。

离线测试覆盖累计 token 去重、超时部分用量、未知用量、并发隔离、字段缺失、verified_empty、来源脱敏、派生关系及工具读取。真实 OTLP/HTTP protobuf 回环测试验证两个端点及 trace/span 关联。相关 SDK、TurnRunner、ingestion/materialization、股票及基金采集回归测试不调用真实模型或远程行情。

全量记录、不采样；异步有界队列、短网络超时，正常退出尝试 flush。长期离线、队列溢出或强制终止仍可能丢遥测，本系统不承担零丢失计费账本职责。

### 字段看板 v2（历史）

独立 SigNoz 看板采用“批次/报告 → 维度汇总 → 字段筛选统计 → 明细”。数据范围、维度、类别、状态、字段层使用下拉；批次、报告 ID 和路径搜索使用文本。默认业务层，原始封装与时序字段可切换。字段明细上限 2000，并显示总匹配数、未展示数和观测不完整快照数；不再静默截取 250 行。来源和派生表跟随范围与维度。报告 token 面板独立，旧报告的空字段计数仍标为历史未判定。

本次使用已完成真实采集快照与真实报告的 22 维冻结输入只读重分类；重分类通过 `data.reclassification` 标记，不产生新的采集执行、报告生成或 token 事件。K 线新口径为 0 必需缺口、5 原生可选缺失；其余未声明空字段保持可查，不能称为已证实无业务影响。

### 原生字段规则与看板 v3

`research_system/market_data/native_field_contracts.py` 只读解析固定原生 `registry.py` 与 `validators.py`；采集质量、默认入库业务字段校验、报告输入及 OTel 字段投影共享这些规则。原生共 4 个必需字段（`0_basic.name/price`、`1_financials.roe/net_margin`）和 107 个可选字段。未声明子字段的空值不会增加缺口；空字典在无必需字段的维度按原生规则为 `partial`，不是 `full` 或 `missing`。原生来源 `ERROR`、超时和历史截止日信息独立保留。

默认快照契约升级为 `uzi-3.9.4-b3665e8-native-v2`。已有冻结 Bundle 按创建时版本读取，保留内容和哈希；新旧快照契约不可混装。来源证据、时间和哈希校验仍是存储真实性校验，不增加业务字段要求。

外部 SigNoz 看板只把字段契约版本 3 且 `contract_basis=native_uzi` 的记录算作当前缺口。按批次隔离，优先选完整观测，同快照 v3 高于 v2，以整份字段集合替换；历史规则单列。所有维度都展示，饼图用于定位，明细用于核实字段与来源。看板和部署配置仍位于项目外部，项目内只保留埋点。

参考：[OTel Python](https://opentelemetry.io/docs/languages/python/instrumentation/)、[SigNoz 本地部署](https://signoz.io/docs/install/docker/)、[Dashboard V2 API](https://signoz.io/docs/dashboards/dashboards-v2-api/)。
