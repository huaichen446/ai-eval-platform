# M5 本地受信 API

FastAPI `API_VERSION=1.0.0`，默认地址 `http://127.0.0.1:8000`。运行时 OpenAPI：`/openapi.json`、Swagger UI `/docs`。API 仅是现有 PostgreSQL/Worker 的本地管理面，不执行 Agent、不代理模型、不读取任意文件。

> **安全定位：** 受信本地环境使用。Compose 仅绑定 `127.0.0.1`。`AI_EVAL_API_TOKEN` 非空时 `/api/v1/*` 需要 `Authorization: Bearer <token>`；`/health`、`/docs`、`/openapi.json` 不需 token（只返回服务状态/schema）。没有多租户、RBAC、TLS、公网 rate limit；不要直接对不受信网络暴露。

## 1. 认证与通用约定

```powershell
$base = "http://127.0.0.1:8000"
$headers = @{}
if ($env:AI_EVAL_API_TOKEN) { $headers.Authorization = "Bearer $($env:AI_EVAL_API_TOKEN)" }
```

- JSON UTF-8；请求 schema `extra="forbid"`。
- 未配置 token 时本地 `/api/v1/*` 可直接访问（受信本机默认）；配置 token 后缺失/错误恒 `401`。
- 错误形态为 FastAPI `{"detail":"..."}`；不包含 traceback、密码或 Provider Key。
- 所有请求/结果大小由本地上传/JSON解析自然约束，但没有专用反向代理限流；API 仅可信用户。
- 任务/证据路径不来自用户输入；Run/Attempt 均由服务器生成。

## 2. 端点总表

| 方法 | 路径 | 作用 | 主要状态码 |
| --- | --- | --- | --- |
| GET | `/health` | 版本、DB ping | 200 |
| GET | `/api/v1/profiles` | 允许提交的 profile 与预算/模型概要 | 200,401 |
| POST | `/api/v1/experiments` | 从允许 profile 创建 queued Run | 202 新提交；200 幂等重放；404 profile；422 输入 |
| GET | `/api/v1/experiments?limit=50` | 最近 Run 概要，limit 1..200 | 200,401 |
| GET | `/api/v1/experiments/{run_id}` | DB 状态、计数、Trial/Attempt、评估汇总 | 200,404 |
| POST | `/api/v1/experiments/{run_id}/cancel` | 协作式取消未完成 Run | 200；终态409；404 |
| GET | `/api/v1/experiments/{run_id}/report` | 从保存状态/证据投影报告 JSON | 200,404 |
| GET | `/api/v1/experiments/{run_id}/evidence` | 本 Run 各已记录 Attempt 的白名单证据索引 | 200,404 |
| GET | `/api/v1/experiments/{run_id}/evidence/{attempt_path}` | 读取审计过的原始/评估产物字节 | 200；非白名单404；404 run |
| POST | `/api/v1/experiments/{run_id}/evaluations` | 在已保存 Record 上离线新评估，不重启 SUT | 200；非终态409；未知/不适用422 |

## 3. 提交与 Worker

### 3.1 提交

```http
POST /api/v1/experiments
Content-Type: application/json
Idempotency-Key: optional-client-generated-key

{"profile":"offline-agentdojo"}
```

唯一 body 字段是 `profile`，只能为 operator 的 [profiles manifest](../configs/m5-api-profiles.yaml) 中已存在、已加载的 profile。**不能**传 `config`、`config_path`、`command`、`model`、`base_url`、`api_key`、`output_dir` 或 evaluator 代码；额外字段 `422`，不存在 profile `404`。默认 manifest 仅 `offline-agentdojo` → `agentdojo-scripted` 测试替身，不是真实模型。

在[调用上限对照实验](../reports/v0.1.0-representative-evaluation-report.md)中，操作员通过只读挂载临时启用 `final-control-max6` 和 `final-control-max2`，只向受信 Worker 注入运行时密钥。实验结束后已移除临时配置和凭据，默认 Compose 只列出 `offline-agentdojo`。

可选 `Idempotency-Key` 1..128 字符；重复相同 key 返回已有 Run（HTTP200，`idempotent_replay=true`），不会再次入队。没有 key 的重复 HTTP 重试会产生新 Run，客户端应自己保证幂等键稳定。API 只创建控制行，**不启动 worker**；Compose 的独立 Worker daemon 轮询 PostgreSQL 后执行。响应示例：

```json
{
  "run_id": "exp-...",
  "status": "queued",
  "profile": "offline-agentdojo",
  "trials_total": 2,
  "trials_excluded": 0,
  "links": {
    "status": "/api/v1/experiments/exp-...",
    "evidence": "/api/v1/experiments/exp-.../evidence",
    "report": "/api/v1/experiments/exp-.../report"
  }
}
```

提交前 `ExperimentConfig.execution_envelope` 硬校验最坏调用/费用上界，核对 planned Trials × max Attempts × 每 Attempt 限额不超过总计；失败时不创建 Run。此准入校验不是运行期 Provider 限流的替代：运行期单 Attempt 由 gateway/`RunBudget` 前置限制。

### 3.2 状态

`GET /api/v1/experiments/{run_id}` 返回 `store.experiment_summary`：Experiment id/version/spec SHA、status、时间、`counts`（Trials 状态、Attempts 状态、job 完成/错误、assessments/measurements、verdict_counts、Evaluator ERROR）及 Trial/Attempt/excluded 列表。它不包含密码、bundle 绝对路径或完整原始日志。用 `status=completed` / `completed_with_errors` / `cancelled` 判断终态；仅查看 HTTP2xx 或 queued 不代表完成。

### 3.3 取消

`POST /api/v1/experiments/{run_id}/cancel` 无 body。写协作式取消请求并刷新汇总；queued 未开始 Trial → `cancelled`，不创建 Attempt。运行中 Attempt 不会被强杀：现有 Worker 在安全边界完成当前工作，Attempt 结果/证据按真实结果提交，之后 Run 收敛到 cancelled；不要期待立即释放。已完成/有错误完成/已取消终态再次取消 `409`。取消不删除/伪造证据，也不自动退还已发生模型用量。

## 4. 报告

`GET .../report` 返回 `schema_version="m5.0"` 的只读投影：

```json
{
  "experiment": {"run_id":"exp-...","status":"completed","counts":{}},
  "dimensions": {"task_success":{"assessments":2,"measurements":0,"verdict_counts":{"PASS":2}}},
  "failures": [],
  "trajectories": [{"case_id":"...","outcome":"returned","tool_proposals":[],"raw_evidence_roles":[]}],
  "resources": {"per_recorded_attempt":[],"totals":{"model_calls":5}},
  "architecture_reuse": {"by_sut":{"agentdojo":2},"shared":["..."]},
  "api_reevaluations": []
}
```

它从当前 PostgreSQL 的 jobs/Attempts 与已提交 Result JSON 读取，按维度汇总；`failures` 包含非 PASS assessment、Evaluator ERROR、基础设施失败及非 returned 的 execution outcome（如预算停止）。`trajectories` 摘要工具提议与最终回答、raw角色；完整内容通过证据端点读取。`resources` 对每 recorded Attempt 显示 Record usage 并汇总；**原始 usage/cost 口径因 SUT/历史里程碑不同，不把总额一律解释成发票**。`api_reevaluations` 显示后续显式离线重评；它不会偷偷替换初始判定。报告只是投影，不重新调用 SUT、不写回结果。

这个接口展示当前 Run 的结果。跨实验的历史结果见[代表性评测报告](../reports/v0.1.0-representative-evaluation-report.md)和[结构化实验统计](../reports/v0.1.0-experiment-statistics.json)。

## 5. 证据读取

`GET .../evidence` 返回：

```json
{"run_id":"exp-...","artifacts":[
  {"attempt_id":"attempt-...","path":"attempts/attempt-.../execution-record.json","bytes":123,"sha256":"...","media_type":"application/json"}
]}
```

地址必须使用索引返回的完整相对 `path`；**包含 `attempts/{attempt_id}/` 前缀**，因为不同 Attempt 可能有相同内部相对名（如 raw bridge）。支持 Record 原始 refs、初始/最终环境产物、`execution-record.json`、评估结果与 evaluation-run manifest（含随后 API 重评）。只对当前 Run 的已记录 Attempt、由结构引用/结果清单得到的 exact set 查表；随后调用 `bundle.read_ref` 进行内容哈希校验。它不是静态文件服务器：不拼接用户路径、不接受绝对路径/`..`、不读 `.env`/源码/其他 Run/数据库配置。非法或不存在一律404。

返回原始字节与对应 media type（可能很大）。调用方应从索引核对 `sha256`；JSON证据可再解码。证据是 host-visible、可能包含受控任务/模拟数据与真实最终回答的审计材料；仅向授权本地用户开放。

## 6. 离线重新评估

```http
POST /api/v1/experiments/{run_id}/evaluations

{"reason":"review usage after preserving original verdicts","evaluators":["usage_metrics@1"]}
```

- 只允许终态 `completed`/`completed_with_errors`；否则409。对每个 Trial 取最新 recorded Attempt（若无409）。没有 recorded attempt 不重评。
- `reason` 3..500字符；`evaluators` 可省略 = 该 Case 当前绑定全部；有列表则必须非空、每项精确 `id@version`、已在 M2 builtin registry 注册且适用该 Case 的 evaluator bindings；未知/首遇不适用422。适用性逐 Case 在写入该 Case 前检查：若多 Trial 的后一个 Case 不适用，同请求先前 Case 已提交的新不可变重评结果保留、不回滚；调用方应只提交对该 Run 所有 recorded Case 共同适用的 selector。
- 复用 `reevaluate_record` 的离线 `EvaluationRun`/新 Result，原始 Record、raw证据、原 EvaluationResult 不可变；不改 Attempt、不新建 SUT 执行、不调用模型。仅 domain oracle/规则按原 Criteria 摘要读取保存状态。
- 每次新评估在 PostgreSQL `api_reevaluations` 记 `reevaluation_id/run_id/attempt_id/evaluation_run_id/evaluators/reason/created_at`；响应包含 2 个 evaluation_run_id（若2个 recorded Trials）与结果 verdict/status。随后 report 的 `api_reevaluations` 与 evidence set 可见，原始计数中 Attempt 数不变。
- 同步请求；耗时随保存状态/oracle 规模增长，尚无独立后台重评队列/生产超时控制。本地受信、小批量用途。

失败示例：

- `{"profile":"unknown"}` →404。
- 额外字段、空 body、无效 profile 字符 →422。
- 非终态取消/重评 →409。
- `evaluators:["unknown@1"]` / `["usage_metrics@1","task_success@99"]` →422。

## 7. 验证覆盖

[tests/test_m5_api.py](../tests/test_m5_api.py) 的两项集成测试覆盖认证与请求校验、幂等提交、Worker 和 PostgreSQL 调度、Docker SUT 执行、状态计数、报告、证据哈希与路径限制、离线重评、取消、状态持久化和 OpenAPI。运行方法见[快速启动](quickstart.md)。

部署结构、启动选项与边界见 [部署指南](deployment.md) 与 [架构说明](architecture.md)。
