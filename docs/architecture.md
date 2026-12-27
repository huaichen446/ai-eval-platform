# 架构与信任边界

本文介绍 **v0.1.0** 的架构和部署方式。核心抽象和设计取舍见[我对 AI 评测系统设计的理解](ai-evaluation-system-design-final.md)，具体字段和评估规则见[数据契约](../src/ai_eval_platform/contracts.py)和[评估器](../src/ai_eval_platform/evaluators/)。架构图使用 Mermaid 绘制。

## 0. v0.1.0 全景：从 Case 到可复核报告

```mermaid
flowchart LR
  subgraph design["实验设计"]
    C["既有 Cases + Criteria"] --> S["Suite<br/>可选 Environment Factor<br/>可选 Model Factor（按adapter映射）"]
    S --> P["TrialPlan<br/>分配环境 / 模型 / 价格 / repeats"]
  end
  subgraph run["受控执行"]
    P --> T["Trial → Attempt"]
    T --> R{"SUT Adapter"}
    R --> M["mini-SWE-agent<br/>Inspect Docker"]
    R --> A["AgentDojo<br/>原生 Pipeline + bridge"]
    M --> X["模型边界<br/>预算 + 逐次usage + 清洗"]
    A --> X
  end
  subgraph evidence["不可变观测"]
    X --> REC["ExecutionRecord"]
    M --> RAW["原生轨迹 / workspace快照"]
    A --> RAW2["bridge / 工具结果 / pre-post状态"]
    RAW --> REC
    RAW2 --> REC
    X --> LED["Host ledger"]
    LED --> REC
    REC --> B[("EvidenceBundle<br/>内容寻址")]
  end
  subgraph eval["离线独立评判与报告"]
    B --> E["领域 Evaluator Registry"]
    E --> RES["Assessment：PASS/FAIL/…<br/>Measurement：Token/费用/耗时"]
    RES --> REP["自动报告<br/>维度/失败/轨迹/资源<br/>安全ASR/投递证据/同任务模型比较"]
  end
```

**边界：** Factor只在计划和执行分配层展开；Case、Criteria、Adapter与领域Evaluator不按环境/模型复制。运行产生的事实进入不可变Record/Bundle，评判可以离线重放；报告是读取投影，不发起模型调用。真实与测试替身必须分开统计。

## 1. 平台与 SUT

```mermaid
flowchart TB
  subgraph local["受信本地环境（不直接暴露公网）"]
    user["用户 / 本地 CLI / 脚本"]
    api["FastAPI API 容器\n127.0.0.1:8000\nprofile允许列表 / 查询 / 白名单证据 / 重评 / 报告"]
    pg[("PostgreSQL 16\nRun/Trial/Attempt\nEval jobs/API reevaluations")]
    wd["受信 Worker daemon 容器\n发现 queued Run；只领状态行"]
    worker["per-Attempt worker 子进程\n执行 + 独立评判"]
    bundle[("不可变 runs 卷\nEvidenceBundle + eval results")]
    user --> api
    api -->|写控制行 / 只读结果| pg
    wd -->|轮询 active Run| pg
    wd -->|同 PG 协议启动/回收| worker
    worker -->|领取/心跳/结果| pg
    worker --> bundle
    api -->|哈希校验后的只读产物| bundle
  end
  subgraph trust["受信模型侧"]
    gw["受信模型网关\n宿主CLI或Compose Worker内\n一次性 session token\nRunBudget + ScrubbingJournal"]
  end
  subgraph suts["受控 SUT 容器：每Task独立"]
    s["AgentDojo/SUT镜像\nnonroot uid10001\n只读根, cap-drop ALL\nno-new-privileges\n无宿主挂载"]
    relay["attempt internal网络固定目的relay\n宿主模式→host gateway\nCompose模式→专用internal ingress→Worker gateway"]
  end
  subgraph ext["外部或离线替身"]
    real["DeepSeek API（仅单独授权）"]
    fake["本地假OpenAI/脚本SUT（离线验证）"]
  end
  api -. "API容器没有Docker socket" .- wd
  wd -->|Docker socket：平台受信侧启动SUT| s
  s -->|internal网络| relay
  relay --> gw
  gw -->|Key只在宿主网关出站| real
  gw -. 离线假上游测试 .-> fake
```

**Compose 网络拓扑**见[部署指南](deployment.md)。`worker` 同时连接平台默认网络和仅内部可达的 `ai-eval-platform-gateway-ingress`。每个 Attempt 的 relay 加入 ingress 和该 Attempt 的内部网络。SUT 只连接后者，无法直接访问 ingress 和平台网络。Worker gateway 用一次性 session token 验证请求。API 和 PostgreSQL 不接入 ingress。宿主 CLI 通过 `bridge` 和 `host.docker.internal` 访问宿主进程网关。两种模式共用 RunBudget 和证据边界。

### 1.1 职责

| 层 | 做什么 | 不做什么 |
| --- | --- | --- |
| CLI / FastAPI | 提交、状态、取消、报告投影、白名单读证据、触发离线重评 | API 不执行 Agent、不接受命令/任意路径/模型端点/任意配置正文 |
| PostgreSQL | Run/Trial/Attempt、Eval job、claim/lease/heartbeat、汇总、API 幂等与重评审计 | 不保存原始大日志替代 EvidenceBundle |
| Worker | 领取执行任务、启动隔离 SUT、保存 Record、领取独立评估任务 | 不修改已提交记录/不可变证据来让结果变绿 |
| SUT Adapter / Bridge | 运行上游 Agent、规范化原生轨迹/工具/状态、保存 raw evidence | 不决定业务 PASS、不将缺失观测补为零 |
| Evaluator Registry | 领域规则与通用 measurement 消费 Record/Criteria/Bundle | 不调度 SUT、不重写 raw evidence |
| 报告投影 | 从持久化状态与保存证据生成多维/失败/轨迹/资源汇总 | 不发起模型调用；measurement 不混入业务分母 |

## 2. Run 生命周期

```mermaid
sequenceDiagram
  participant U as 本地用户
  participant A as FastAPI
  participant P as PostgreSQL
  participant D as Worker daemon
  participant W as Attempt worker
  participant S as SUT容器
  participant E as Evaluators
  U->>A: POST /experiments {profile}
  A->>P: INSERT queued Run + planned Trials（硬包络校验）
  A-->>U: 202 {run_id}（Idempotency-Key 可重放）
  D->>P: active_run_ids
  D->>W: 启动 config.concurrency 个相同 CLI worker
  W->>P: claim Trial + Attempt，心跳
  W->>S: 执行（容器边界/受控模型/预算）
  S-->>W: raw轨迹/状态/usage
  W->>W: 校验并提交不可变 ExecutionRecord / EvidenceBundle
  W->>P: Attempt recorded，创建独立 evaluation jobs
  loop 每个适用 evaluator
    W->>P: claim eval job
    W->>E: 离线消费 Record + Criteria
    E-->>W: PASS/FAIL/INCONCLUSIVE/ERROR 或 measurement
    W->>W: 提交新 EvaluationResult
    W->>P: job completed + summary
  end
  U->>A: GET status/report/evidence
  A->>P: 读状态/汇总/报告投影
  A->>U: 不泄露凭据、仅白名单产物
```

取消为协作式：写 `cancel_requested`，未开始的 Trial 标 `cancelled`，已运行 Attempt 不被强杀；worker 在安全边界完成后按取消状态收敛。API 同义地拒绝对已完成/取消终态再次取消（409）。详细状态转换见 DESIGN。

## 3. 数据与不变量

- **ExecutionRecord**：冻结的观测契约，固定 Run/Trial/Attempt/SUT/环境身份、模型调用边界、工具提议/结果、原生轨迹、初始/最终状态、原始 EvidenceRef、completeness、usage、outcome 与派生摘要。缺失证据不伪造成 `0` 或 PASS。
- **EvidenceBundle**：内容寻址，提交后不可覆盖；原始 bridge、模型 ledger、环境和 Evaluator 结果均可追溯。哈希验证读取用于 API 与报告。
- **Criteria 与 EvaluationResult**：每次 Assessment 绑定 evaluator 与 criteria 摘要和 Record 摘要；Measurement 无 verdict。评估错误与业务 FAIL 分离。
- **PostgreSQL**：M3 四表为调度事实，M5 仅增加 API 提交幂等键和一个离线重评审计表；没有第二套队列或执行状态机。`worker_daemon` 轮询已有 `experiment_runs`，复用既有 worker/lease/recovery。
- **M5 API 重评**：仅终态 Run 的最新 recorded Attempt；在已保存 Record 上调用既有 `reevaluate_record`，写入新 EvaluationRun/Result 与 `api_reevaluations` 关联，不创建执行 Attempt、不重新调用 SUT/模型。
- **API 证据地址**：`attempts/<attempt_id>/<bundle-relative path>`，只允许该 Run 的已记录 Attempt 中由 Record/环境/Evaluation manifest 引用的文件；同一相对路径在不同 Attempt 不会冲突。

## 4. 两个 SUT 架构映射

| 公共扩展点 | mini-SWE-agent | AgentDojo |
| --- | --- | --- |
| `case.adapter` dispatch | `inspect_swe_mini`，Inspect SWE + Docker | `agentdojo_tool_pipeline`，独立 pinned bridge |
| 原生执行 | 编码 Agent 在 workspace shell 修复 CSV | 原生 Pipeline/OpenAILLM/24 workspace工具 |
| 受控模型边界 | Inspect Guarded Model + RunBudget | 宿主 gateway RunBudget + ObservedOpenAILLM |
| 环境 raw/状态 | Inspect log、宿主 ledger、workspace 快照 | bridge JSON、pre/post Pydantic状态、gateway ledger |
| 领域 Evaluators | TaskSuccess/Behavior/Process | AgentDojo task success/tool policy |
| 共享 | **Experiment/Trial/Attempt、PG Worker、Bundle、Record、M2 registry/result、usage/cost measurement、CLI/API/report** | 同左 |

API、报告和 Worker daemon 复用现有契约与调度逻辑。在 [Compose API 调用上限对照实验](../reports/v0.1.0-representative-evaluation-report.md)中，同一个 AgentDojo 任务使用相同模型。上限为 6 时正常返回，两项评判通过。上限为 2 时触发 `budget_stop`，任务失败，工具策略通过。两组实际调用 5 次，估算费用为 $0.00089952。默认配置已恢复为离线模式，离线测试不计入真实实验统计。

## 5. Dogfooding 对平台的真实反馈与最小演进

以下能力均由实际使用触发、经过定向/离线/真实证据验收，未更换核心状态机或存储：

| 使用轮次 | 观察/反馈 | 最小演进 |
| --- | --- | --- |
| R1 真实注入基准 | 仅“配置了注入”不能证明模型看见；宽工具allowlist不是安全证明 | 上游安全oracle成为独立领域Evaluator；真实payload进入工具结果的证据；ASR小样本边界 |
| R2 投递/因子/第二攻击 | 正常/攻击复制Case；被预算拒绝或模型没看到注入的Trial不能算抵抗；最后两评估job并发结算可留置Trial | 环境Factor/Group一等配置；`agentdojo-attack-delivery-v1`五段证据；投递门槛与报告分母；锁父Trial及幂等reconcile；现有上游`ignore_previous` |
| R3 多模型选型 | 两SUT需共享模型维度；同任务比较不能混成跨域排行；最终产物成功≠流程完成 | Model Factor按adapter映射ModelSpec/价格；Trial保存有效模型；自动报告仅在精确SUT+Case内比较并单列ProcessCompletion/budget_stop |

安全投递证据的五段为：上游配置payload → 实际tool return是否包含 → 后续真实model request是否可见 → 实际tool execution → environment side effects。模型提议、执行、状态变化与环境副作用不混为一体。`AgentDojoInjectionResistanceEvaluator`仅在投递有效时用上游oracle判抵抗/成功；未投递/缺证据为INCONCLUSIVE。新报告显式保留`attack_not_delivered/missing_evidence/undetermined/evaluator_error`，不把这些并入“抵抗”。

三轮真实局限与实验数字见 [代表性评测报告](../reports/v0.1.0-representative-evaluation-report.md)；冻结范围的已知限制见 [known-limitations](known-limitations.md)。

## 6. 安全边界摘要

1. **本地 API** 是受信 management plane；可选 bearer token 只是本地保护，不是多租户认证。Compose 只在 `127.0.0.1` 发布端口。
2. **API 无 Docker socket**。只有受信 Worker 有宿主 Docker 接口，因为启动 SUT 容器是它的职责；Worker 容器 compromised 等价本地高权限，这不是针对恶意 Operator 的沙箱。
3. **SUT 容器** 不继承宿主 env/Provider Key/宿主目录/Docker socket；只收 stdin 的任务/网关会话 token。`--network none` 用于 scripted/verifier；真实 gateway 则是 internal-only network + 固定 relay，不允许外部任意地址。只读根、去 capabilities、non-root、受限 CPU/内存/PID、tmpfs `/tmp`。
4. **私有评判数据**：桥真实 run 响应没有 ground truth；Criteria/预期答案不进首次模型请求或 SUT 宿主挂载。独立 verifier 可在另一个 `--network none` 实例内消费 via stdin 的 evaluator-private 输入，与 SUT run 分离。
5. **Web 面** 无任意配置正文、文件下载路径、命令、evaluator源码或模型 URL；Pydantic `extra=forbid` profile 仅字符串。错误不返回堆栈/凭据。

接口和部署边界见 [API 文档](api.md)和[部署指南](deployment.md)。
