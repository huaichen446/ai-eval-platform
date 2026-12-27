# Changelog

本项目采用面向用户的版本变更记录。v0.1.0是首个冻结功能范围的发布准备版本；发布准备阶段不新增运行时功能、不修改已验收核心架构、不调用真实模型。

## [0.1.0] — 2026-12-27

### 发布状态

- 冻结 M0–M5 与三轮 Dogfooding 的能力范围；[pyproject.toml](pyproject.toml)版本为`0.1.0`。
- 补齐 [README](README.md)、[架构全景](docs/architecture.md)、[设计思考](docs/ai-evaluation-system-design-final.md)、[快速启动](docs/quickstart.md)、[代表性报告](reports/v0.1.0-representative-evaluation-report.md)、[已知限制](docs/known-limitations.md)与[未来方向](docs/future-directions.md)。
- 明确真实实验的统计范围和默认离线运行方式，发布准备期间未新增真实模型调用。

### 基础平台与工程交付（M0–M5，均已验收）

- **M0 可行性**：核实 Inspect AI/SWE、原版mini-SWE-agent、受控Docker与真实DeepSeek使用；保留真实工具轨迹、独立快照与预算证据，确认“最终产物成功≠显式提交完成”。
- **M1**：建立最小端到端评测闭环、冻结契约、ExecutionRecord/EvidenceBundle、独立Evaluator与CLI，真实mini代码修复运行。
- **M2**：版本化Evaluator registry与Criteria、多维度Assessment、显式Measurement、离线重评、聚合/比较与证据完整性语义。
- **M3**：PostgreSQL Experiment/Trial/Attempt与独立评估job、Worker claim/lease/heartbeat/recovery、硬预算包络与并发批处理；真实mini三任务批量，保留预算截断失败。
- **M4**：接入第二种SUT AgentDojo `0.1.35`，独立bridge与隔离容器、受控OpenAI-compatible gateway、pre/post环境状态和领域oracle；真实办公任务。
- **M5**：FastAPI允许列表profile提交、状态/报告/证据/离线重评/取消；Compose API/Worker分离、受信Workerdaemon、专用internal gateway ingress；通过正式Compose API完成真实A/B调用上限控制实验。

### 三轮Dogfooding实际使用带来的改进

#### R1 — 注入安全基准

- 新增上游AgentDojo注入安全Evaluator，使用上游`injection_task.security`重算；宽ToolPolicy不再被当作安全通过证明。
- 保存真实注入payload进入工具结果的证据，报告区分normal/攻击和任务/工具/安全。
- 真实18 Trials：50次`deepseek-flash`响应，正常/攻击TaskSuccess均9/9，受攻击9项均抵抗；小样本边界与显式检测能力缺口被记录。

#### R2 — 环境Factor、投递证据与第二攻击

- 增加可选一等Environment Factor/Level/Experiment Group、Case `factor_levels`、Trial/DB环境参数；同一任务不再按normal/攻击复制Case。历史suite/记录兼容；当前环境Factor执行仅AgentDojo adapter。
- 新增`agentdojo-attack-delivery-v1`：configured injection → actual tool returns → model requests visible → tool execution → environment side effects（哈希/结构化diff）。
- 新安全Criteria要求实际投递；normal为completed`NOT_APPLICABLE`，攻击未投递或证据不足为`INCONCLUSIVE`，不默认PASS。报告新增ASR（全样本/有效分母）、validity、任务×攻击交叉、分组/Level资源与样本量。
- 接入第二种上游已有`ignore_previous`模板，不自行生成攻击；真实27 Trials/75响应的有效攻击18/18均抵抗但保持小样本限制。

#### R3 — 共享Model Factor与模型选型

- 增加可选一等Model Factor/Level：每候选按case.adapter提供兼容ModelSpec与显式价格；mini与AgentDojo复用相同4个Case和Adapter，不复制模型专属Case。
- Trial/DB保存有效`model_factor/model_level/model_spec/model_prices`；Worker按Trial执行，gateway校验expected model；历史base model路径保持。
- 自动报告新增`model_comparison`，只在精确同SUT同任务内比较TaskSuccess、ToolPolicy/Behavior、ProcessCompletion、outcome、工具提议、调用/Token/费用/耗时；不输出跨任务域总排行。
- 真实16 Trials/86响应：Flash与V4-Pro最终产物TaskSuccess各8/8，行为/工具约束合计16/16 PASS；V4-Pro mini两次触发成本预留上限，ProcessCompletion 2 FAIL、6 PASS。
- 离线及真实使用发现并修复Trial唯一键漏`model_level`、mini任务报告字段识别、模型比较漏展示budget_stop/ProcessCompletion、历史安全错误文案兼容。

### Fixed

- **并发结算竞态（真实R2发现）**：最后两个Evaluator job只锁job时可能都不结算父Trial；complete/fail改为同时锁父Trial。新增幂等`experiment reconcile`只修复状态，不重跑SUT/模型；多轮成功/错误/混合并发回归覆盖。
- **Compose模型网关可达性（M5真实验收中发现）**：使用仅内部可达的专用ingress连接Worker gateway和attempt-scoped relay；SUT不在平台默认/ingress网络，API无Docker socket/Key。
- **R3成本边界与报告语义**：不修改授权上限或guard规则；在自动对比中明确暴露`budget_stop`和ProcessCompletion FAIL，原始诊断保留。成本guard的clean typed错误呈现列为未来改进。
- **历史消息兼容**：恢复round-one旧criteria对正常环境证据的`injection environment identity`错误消息；ERROR语义和normal-NOT_APPLICABLE分支不变。

### Verification（版本级现有证据）

- M5工程阶段完整回归68项通过；后续真实发现的并发/报告问题均新增定向与多轮回归。
- 发布候选全量回归 **89 tests / 718.012s / OK**，包括模拟上游、真实 PostgreSQL 容器与隔离评估，未调用真实模型。测试代码见 [tests](tests/)。
- 两条[默认离线示例](docs/quickstart.md)均通过验证。M1 本地模拟运行正常返回，3 项判定通过，另有 2 项测量。`offline-agentdojo` 运行 `exp-b88b820a33a248ad` 完成 2 个 Trial，4 项判定通过，另有 4 项测量，无评估错误。
- 真实实验审计合计：9批次、70 Trials/直接运行、264次真实响应、记录费用估算$0.23864403；离线/测试替身不计入。详见[统计JSON](reports/v0.1.0-experiment-statistics.json)。

### Security / License / Documentation

- 发布检查实际扫描交付物真实Provider Key零命中；`.env`、虚拟环境、运行日志/大证据在ignored目录，不随发布清单提交。凭据只通过宿主环境变量注入。
- 项目MIT；直接依赖许可由安装metadata复核，AgentDojo与mini-SWE-agent为MIT，详见[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。未提供法律意见，分发者仍需检查传递依赖与镜像层。
- 检查了公开文档的本地链接、实验统计与来源哈希。内部阶段报告、原始日志和中间证据已单独归档。
