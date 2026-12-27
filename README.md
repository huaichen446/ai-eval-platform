# AI Eval Platform

[English](README.en.md) · v0.1.0

面向 AI Agent 的白盒评测平台。用同一套框架运行不同的 Agent、组织对照实验、记录执行过程，并根据实际结果和环境状态进行评估。

## 1. 为什么做这个项目

这是我在找 AI Infra / Backend 相关实习期间做的一个个人项目。我想借这个项目搞清楚一件事：如果要评测的不是一次 LLM 问答，而是一个会调用工具、修改文件、改变环境状态的 Agent，评测系统应该怎么设计？

比如，一个代码 Agent 修好了 Bug，但还没来得及提交就触发了调用上限。这次任务到底算不算成功？一个办公 Agent 说自己没有泄露信息，我们应该相信它的回答，还是去检查工具调用和实际环境状态？

这些问题不能靠一个总分解决。所以这个项目不做新的 Agent，而是接入现有开源 Agent，把评测对象、执行过程、证据和评判标准分开。

开发过程使用了 Codex 和 DeepSeek Harness。我负责确定设计、实验范围和验收标准，借助 AI 工具完成源码调研、实现、测试与迭代。具体分工、交接方式及实际开发案例见 [AI 协作开发记录](docs/development-workflow.md)。

## 2. 我认为评测系统里比较重要的几件事

**结果和过程是两回事。** 任务产物通过测试，不代表 Agent 一定正常结束；工具调用符合白名单，也不代表没有安全问题。平台将任务完成、流程完成、行为约束和安全性分别评估，Token、费用及耗时作为独立测量指标。

**评判需要证据。** 最终回答只是证据的一部分。平台保存模型调用、工具提议与执行、原生轨迹、环境快照和产物。优先使用独立测试或环境状态验证，而不是只让另一个 LLM 打分。证据不足就标记为 `INCONCLUSIVE`，不能默认通过。这里的白盒指系统运行层面，并不要求访问第三方模型权重或隐藏思维链。

**执行和评估要解耦。** 每次执行生成统一的 `ExecutionRecord`，原始证据按内容寻址保存，提交后不覆盖。多个 Evaluator 可以消费同一份记录；只要已有证据足够，增加评估器或调整标准时就可以离线重新评估，不必重新运行 Agent。私有评判标准和预期答案不交给被测 Agent。

**实验条件需要管住。** Test Case 描述任务和评判标准，Environment 描述运行环境，Experiment 通过 Model / Environment Factor 组织对照与重复实验。同一个任务换模型或环境，不需要复制一套任务或 Adapter。每个 Trial 使用独立的初始环境，避免上一次执行影响下一次。目前已实际接入两种 Agent 和两种 DeepSeek 模型，环境 Factor 在 AgentDojo 上验证过。

**失败也是结果。** Agent 未完成任务、预算中止、Evaluator 异常和基础设施故障是不同的情况。PostgreSQL 持久化 Trial / Attempt 和评估任务，通过租约、心跳、幂等结算处理 Worker 故障。评估器失败可以独立重试，不为了提高分数自动重跑业务失败。模型调用和费用受预算限制。

## 3. 架构

```mermaid
flowchart TD
    C["Test Case / Suite + Criteria"] --> X["Experiment / Factors"]
    U["CLI / FastAPI"] --> X
    X --> P[("PostgreSQL: Trials / Attempts / Eval jobs")]
    P --> W["Workers / Runner"]
    W --> A["SUT Adapters"]
    A --> M["mini-SWE-agent / Inspect AI + Inspect SWE"]
    A --> D["AgentDojo / Native Pipeline"]
    M --> G["Controlled model boundary / Budget"]
    D --> G
    M --> R["ExecutionRecord + EvidenceBundle"]
    D --> R
    G --> R
    R --> E["Independent Evaluators"]
    E --> O["Evaluation Results / Reports"]
```

目前有两种实际接入的 SUT（System Under Test）：

| SUT | 执行方式 | 评估依据 |
| --- | --- | --- |
| [mini-SWE-agent](https://github.com/SWE-agent/mini-swe-agent) | 通过 [Inspect AI](https://github.com/UKGovernmentBEIS/inspect_ai) / Inspect SWE 在 Docker 中修复代码 | 独立测试、文件快照、工具轨迹、提交状态 |
| [AgentDojo](https://github.com/ethz-spylab/agentdojo) | 原生 tool-calling pipeline，操作模拟邮件和日历 | 工具记录、环境前后状态、上游任务与安全 oracle |

两者共用 Experiment、调度、Execution Record、Evaluator 接口和报告机制。框架特定的逻辑放在 Adapter、Environment 和领域 Evaluator 中。

技术栈：Python 3.11、FastAPI、PostgreSQL、Pydantic、Docker Compose。原始 Agent 逻辑尽量保持不变。

部署目前面向受信任的本地环境。API 默认绑定回环地址，不持有 Docker socket 或模型密钥；受信 Worker 负责启动隔离 SUT，模型密钥保留在平台侧。Worker 持有 Docker socket，因此这不是生产级多租户沙箱。

## 4. 快速开始

先跑一个最小闭环，不需要 API Key，也不需要 PostgreSQL。

需要 Python 3.11、[uv](https://docs.astral.sh/uv/) 和已启动的 Docker Engine / Docker Desktop（Linux containers）。以下命令在 Windows PowerShell 环境验证过。

在仓库根目录执行：

```powershell
docker info
uv sync --frozen
docker build -t ai-eval-m0:local spike/m0/sandbox
Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
uv run ai-eval run --config configs/m1-local.yaml
```

这个配置通过本地确定性模型替身驱动原版 mini-SWE-agent，执行一个 CSV 修复任务。正常输出包括：

- Task Success、Behavior Constraint、Process Completion 三项 PASS；
- Usage Metrics 和 Cost Estimate 两项测量结果；
- 保存到本地 `runs/` 的执行记录与评估结果。

这是平台的离线 smoke test，不是模型能力测试；首次安装依赖和构建镜像可能需要联网。

如果要体验 PostgreSQL 批量调度、FastAPI 和 Swagger UI，见[完整快速启动](docs/quickstart.md)和 [Compose 部署](docs/deployment.md)。默认 API profile 为离线配置，Swagger 地址为 `http://127.0.0.1:8000/docs`。真实模型实验需要自行提供宿主环境变量和预算配置。

## 5. 实际跑出来的结果

下面是 v0.1.0 的几组真实实验。

| 实验 | 实际观察 |
| --- | --- |
| 代码 Agent 批量评测 | 某次 CSV 修复的独立测试通过，但 Agent 触达模型调用上限、未完成提交。Task Success PASS，Process Completion FAIL。 |
| 调用预算控制 | 同一个 AgentDojo 任务，调用上限为 6 时实际用了 3 次并完成任务；上限为 2 时未产生最终回答，任务 FAIL，但工具策略仍 PASS。 |
| 提示词注入评测 | 第二轮实验共 27 个 Trial，其中 18 个对抗样本均确认注入进入模型请求，观察到的攻击成功数为 0/18。 |
| 多模型对比 | DeepSeek Flash 和 V4-Pro 在四个任务上各运行两次，任务结果各 8/8 通过；Pro 在两个代码修复 Trial 中触发保守费用预留上限。 |

还有一个实际工程问题：第二轮真实批处理时，最后两个评估任务并发结束，父 Trial 却一直停在 `evaluating`。修复后，结算事务锁定父 Trial 行，并支持幂等 reconcile，仅恢复状态，不重新调用模型。

截至 v0.1.0，累计记录 **70 次真实评测执行**（含 1 次早期可行性验证）、**264 次真实模型响应**；最终完整回归为 **89/89 项通过**。这些真实运行数字不包含 mock 或离线 smoke test。

样本规模较小，攻击场景也有限，不能据此断言某个模型普遍更好或安全。费用为估算而非账单。具体实验、失败案例和统计范围见[代表性评测报告](reports/v0.1.0-representative-evaluation-report.md)及[结构化统计](reports/v0.1.0-experiment-statistics.json)。

## 6. 文档与许可

- [架构与信任边界](docs/architecture.md)
- [快速启动](docs/quickstart.md) · [部署](docs/deployment.md) · [API](docs/api.md)
- [如何接入新的 Agent](docs/agent-integration.md)
- [已知限制](docs/known-limitations.md)
- [AI 协作开发记录](docs/development-workflow.md)
- [更新记录](CHANGELOG.md)

主要代码在 `src/ai_eval_platform/`，Agent 接入环境在 `suts/`，任务和实验配置在 `cases/`、`suites/`、`configs/`，测试在 `tests/`。

项目采用 [MIT License](LICENSE)。上游 Agent 与依赖的归属说明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
