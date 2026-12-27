# Agent / SUT 接入指南

平台的目标是评测任意具备可控环境、可观测执行与独立评判依据的 AI 系统；本指南说明如何复用现有契约接入新的开源 Agent 或 SUT。**不要为新 SUT 复制调度器、数据库、评估结果格式或另写一个 Agent。** 真实接入需要单独授权模型预算；先用离线测试替身验证语义和隔离。

## 1. 接入前检查

1. **版本/许可/来源**：固定实际 release/commit/digest，记录许可证到 [THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md)；优先隔离环境，不污染根依赖或 vendor 不必要源码。真实外部资源（邮件、网盘、生产 DB）不能作为默认测试环境。
2. **可控环境**：任务是否有明确初态、可重置模拟/快照、可确定最终状态？工具副作用能否隔离、不产生真实业务影响？
3. **可观测**：能否保存原生轨迹/工具提议和结果，同时在宿主模型边界独立记录真实调用数与 usage？不能观测的字段保留缺失，不伪造。
4. **独立评判**：任务成功判据是什么？哪些是行为/约束、哪些只是 measurement？预期答案/Criteria 必须保持私有，不交给不可信 SUT/模型首请求。
5. **可隔离运行**：进程/容器/网络边界、凭据来源、最大调用/时间/费用、禁用自动重试。若隔离或预算约束不满足，暂停真实运行，不用放宽边界规避。

参考实现（不要修改它们来适配新 SUT）：

- mini：[runner.py](../src/ai_eval_platform/runner.py)、[evaluation.py](../src/ai_eval_platform/evaluation.py)、[csv_fixture.py](../src/ai_eval_platform/environments/csv_fixture.py)、`cases/csv_*`、[suites/m3-offline-batch.yaml](../suites/m3-offline-batch.yaml)；原生 Inspect log 在 runner/adapter 边界规范化。
- AgentDojo：[bridge.py](../suts/agentdojo/bridge.py)、[adapters/agentdojo.py](../src/ai_eval_platform/adapters/agentdojo.py)、[agentdojo_sandbox.py](../src/ai_eval_platform/adapters/agentdojo_sandbox.py)、[用例与配置](../cases/agentdojo_workspace_calendar_invitees/case.yaml)与[离线集成测试](../tests/test_m4_agentdojo.py)。

## 2. 最小接入步骤

### 2.1 隔离 SUT 运行时

- 为 runtime 建立独立环境或镜像。[AgentDojo](../suts/agentdojo/) 有独立的 `pyproject.toml`、`uv.lock` 和 Dockerfile，MIT 声明收录在[第三方许可说明](../THIRD_PARTY_NOTICES.md)中。不要直接把 AgentDojo 依赖加到平台根环境。
- 让原版 Agent/框架保留自己的 pipeline/loop；薄 bridge 只负责从可信容器标准输入读取任务请求、构造上游元素、运行并返回原始结果。不要 fork Agent 的推理策略。
- 模型路径优先受控 host gateway：上游 Agent 的 OpenAI-compatible client 指向一次性 session token；真实 Provider Key只在宿主进程；`max_retries=0` 且上游框架重试要关闭或映射为非重试错误。宿主 `RunBudget` 在每次真正上游请求前检查调用/墙钟/费用。
- SUT 容器：non-root uid、只读根、去 capabilities、no-new-privileges、CPU/内存/PID限制、tmpfs `/tmp`、不挂宿主 repo/凭据/Docker socket；真实模型模式只上 internal 网络，唯一可达固定 relay；无模型的 scripted/verifier 用 `--network none`。不要把 Docker socket传给 SUT。
- 私有判据只在评估侧。真实模型 SUT 桥响应不含 ground truth；verifier 的私有状态/Criteria 用单独 `--network none` 实例 stdin 传递，不与 run 实例混用。

### 2.2 标准化执行与原始证据

Adapter 的 `run_*_case(case, model_spec, limits, bundle, identity) -> (ExecutionRecord, digest)`（或等价接入点）应：

1. 只根据 `case` 的固定 suite/benchmark/task 初始化环境；调用原始 SUT/Agent。
2. 把原始桥响应、原生日志、初始/最终状态、gateway/host ledger 用 `bundle.put_raw` / `put_artifact` 保存（内容寻址，不覆盖）。真实 Provider Key、Authorization、session token不得写进证据；使用已有 `ScrubbingJournal` 或等效清洗。
3. 把框架原生结构转换为冻结 `ExecutionRecord`：身份、模型/真实 usage、`ModelCallObservation`、`ToolProposal`、`ToolResultObservation`、`NativeTrajectoryObservation`、EnvironmentEvidence、RawEvidence refs、outcome、usage、completeness。`provider_usage`/sandbox/credential 等只有实际观测到才是 PRESENT；测试替身/缺失明确标注。
4. 预算停止是实际 outcome（如 `budget_stop` + limit），不要抛成平台成功或自动重跑 SUT；失败/超时仍尽可能保留已保存的证据。
5. 不在 Adapter 决定业务 PASS。领域评估由 Evaluator registry 消费已提交 Record。

### 2.3 环境、Case 与 Suite

- 在 `environments/` 增加 loader，校验版本、读取版本化 Case/Criteria；`environments/registry.py` 的 `load_executable_case` 才按显式 `case.adapter` dispatch。框架专用类型不要渗入通用 `contracts.py`。
- Case `case.yaml` 固定 `id/version`、SUT/版本、adapter、环境、任务、能力标签、适用 evaluator refs、`sut:` 配置。版本只增不改语义。
- Suite manifest 引用 Case 版本、重复次数、适用 evaluator 列表和环境 variant；Experiment config 固定 suite、模型、预算、repeats/max_attempts/concurrency/totals。真实 provider/总量需通过 `execution_envelope`，M4 的真实配置示例 [configs/m4-real-batch.yaml](../configs/m4-real-batch.yaml) 只作为需授权模板，不要为离线验证使用真实 Key。

### 2.4 领域 Evaluator 与通用 Measurement

- 在 `evaluation.py` 注册版本化 Evaluator；新 `Criteria` 放 contracts，冻结/校验；结果引用 Record 摘要与 Criteria 摘要。
- 领域规则：Task Success 独立从保存状态/产物重算，不信任模型自述；行为/工具策略证明其真正覆盖的边界（例如 M4 tool policy只检查 host 模型提议名和最少数量，不声称证明实际工具安全）。
- 通用 `usage_metrics@1`、`cost_estimate@1` 复用。缺少 Provider usage 的 scripted 测试替身只记 call count，tokens/cost 缺失不要填零或伪造；它们仍是显式 measurement，无 verdict。
- Evaluator 缺失证据：返回 INCONCLUSIVE/明确 ERROR，不默认 PASS；真实基础设施/评估器错误与业务 FAIL 分开。

### 2.5 接入验证顺序

1. 静态/版本/凭据路径单测：子环境没有 Provider Key/宿主 secret；sandbox 里不是宿主代码误用。
2. 离线确定性测试：脚本测试替身或本地假 OpenAI 上游走**真实 HTTP/SDK/AgentLoop**，验证正常工具调用、错误回答、预算拒绝、缺失证据。
3. 隔离定向测试：同镜像/同限制下验证外部网络被阻、唯一网关可达、真实 Provider Key只在宿主、扫描 bundle 无凭据；首请求无私下答案/Criteria。
4. 把测试替身/假上游明确标注，不写进真实 totals。真实 Provider运行需单独授权；先 preflight、固定预算/并发/Attempt/重试限制，保留 result/FAIL/budget_stop，不因结果不好自动重跑。

## 3. 示例：两种已验收架构如何复用同一接口

| 接入点 | mini 编码 Agent | AgentDojo 办公工具 Pipeline |
| --- | --- | --- |
| 任务与环境 | CSV public fixture -> workspace 文件修复；最终独立 checker | workspace v1.2.2 任务 -> 模拟 inbox/calendar/drive；上游 utility |
| 原生执行 | Inspect SWE + mini shell actions | AgentPipeline + 24 structured tools，无原版策略改写 |
| 模型边界 | Inspect guarded model + host ledger | Host gateway + ObservedOpenAILLM |
| 业务观察 | 文件变化、约束、原生提交状态 | 工具提议/模拟状态变化、原生 messages |
| 记录 | Inspect `.eval`、host ledger、快照、Record | bridge raw、Pydantic pre/post、gateway ledger、Record |
| Evaluator | task_success/behavior_constraint/process_completion + common usage/cost | agentdojo_task_success/tool_policy + common usage/cost |

两者均复用 `Experiment/Trial/Attempt`、PostgreSQL Worker、冻结 Record、不可变 Bundle、Evaluator registry、EvaluationResult、CLI/报告。框架专属代码分别位于 Adapter/环境/领域 Evaluator。详细真实结果见[代表性评测报告](../reports/v0.1.0-representative-evaluation-report.md)。

## 4. 用 M5 API/Compose 运行新 profile（Operator 操作）

用户 API **不能上传任意接入代码或模型地址**。Operator 在可见仓库/受信镜像里完成适配实现并构建 SUT 镜像/平台镜像，再把**已审核的 pinned Experiment config**写入 `configs/m5-api-profiles.yaml` 指向它。属主管理已审核 profile/镜像与 Worker，普通调用者只能 POST profile 名。

离线 API profile 示例 [configs/m5-api-offline.yaml](../configs/m5-api-offline.yaml) 是 scripted test double，证明部署链路，不是真实 Agent 质量。真实新 profile 需要新的模型调用授权与预算/凭据程序；不要在 `.env.example` 写真实 Key 或把 Key传到 API service。参见 [部署指南](deployment.md)、[API 文档](api.md)。

## 5. 接入验收检查表

- [ ] 精确版本/许可/notice/隔离依赖；无 vendor 未授权资源或真实 secret。
- [ ] 原生 Agent/loop 未篡改；framework逻辑只在 adapter/sandbox/gateway/领域 evaluator。
- [ ] Record/Bundle/Raw refs/身份/状态/轨迹/工具/usage/completeness 可追溯、缺失不伪造、不可覆盖。
- [ ] 离线正常/失败/预算/缺失证据测试通过；没有把替身当真实验。
- [ ] 隔离边界（凭据、外网、私有数据）有实际负例与正例；模型预算在真正上游请求前强制。
- [ ] 真实模型运行有单独授权并保留实际结果/失败；M5 本身不授权真实调用。
- [ ] 新领域规则明确证明范围与限制；成功/失败指标不混成单一名次。
