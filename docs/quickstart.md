# 快速启动（v0.1.0）

本文给出三条由轻到重的实际启动路径。**A/B 是默认离线路径，不需要真实的 `DEEPSEEK_API_KEY`；不要为运行离线示例设置真实 Key。** 真实模型运行只属于另行授权的工作，不属于快速启动或默认 profile。

## 前置条件

- Windows 是验证环境；源码与 CLI 为 Python 3.11 + cross-platform 代码，本轮只声明已在 Windows + Docker Desktop Linux containers 实测。需要 Python `3.11.x` 与 [uv](https://docs.astral.sh/uv/)。
- Docker Engine/Desktop 必须已经启动并可执行 `docker info`。只安装 CLI 但 daemon 未运行不够。
- 从仓库根目录执行命令。测试用数据库密码只在本地临时使用；示例占位符不是真实凭据。

```powershell
docker info
uv sync --frozen
uv run ai-eval --help
```

## A. 最小默认离线配置（推荐第一次运行）

[configs/m1-local.yaml](../configs/m1-local.yaml) 使用 `inspect-mock` 的 `fixed_then_submit` 确定性测试替身和受控 Docker workspace，只运行一个 CSV 修复 Case。它不需要 PostgreSQL 或 API，不调用外部模型。

```powershell
# 可重复执行；仅首次或镜像缺失时需要构建。
docker build -t ai-eval-m0:local spike/m0/sandbox

Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
uv run ai-eval run --config configs/m1-local.yaml
```

成功输出是JSON：`execution_outcome="returned"`，`model="mockllm/model"`，原生 `Submitted`，并生成：

- `task_success` / `behavior_constraint` / `process_completion`：completed **PASS** assessments；
- `usage_metrics` / `cost_estimate`：completed measurements，无 PASS/FAIL verdict。

产物位于默认 ignored 的 `runs/`。v0.1.0 发布验证实际运行：`runs/20261227T091441Z-310012fe`，3个PASS assessments、2个measurements、无错误。这是平台闭环测试，**不是模型能力结果**。

> 如果看到 `Docker sandbox environments require a working Docker Engine`，先启动 Docker Desktop 并等待 `docker info` 成功。发布验证的第一次尝试正是在 daemon 未启动时失败；启动前提满足后同一配置通过，没有更改代码或配置。

## B. 默认离线 AgentDojo 批处理配置

[configs/m5-api-offline.yaml](../configs/m5-api-offline.yaml) 是默认 API profile `offline-agentdojo` 背后的同一配置：`agentdojo-scripted` ground-truth 测试替身、两个已有办公 Case、2 Workers。这里直接用正式 Experiment CLI 执行，不调用真实模型。

```powershell
# 为脚本化 AgentDojo 和独立评估安装隔离依赖。
uv sync --project suts/agentdojo --frozen

# 新建一次性本地 PostgreSQL，只监听回环接口。
docker run --rm -d --name ai-eval-quickstart-pg `
  -e POSTGRES_USER=ai_eval -e POSTGRES_PASSWORD=quickstart_local_only `
  -e POSTGRES_DB=ai_eval -p 127.0.0.1:55443:5432 postgres:16-alpine

# 等待容器健康；若刚才已启动可略过。
docker exec ai-eval-quickstart-pg pg_isready -U ai_eval -d ai_eval

Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
$env:AI_EVAL_DATABASE_URL = 'postgresql://ai_eval:quickstart_local_only@127.0.0.1:55443/ai_eval'
uv run ai-eval experiment run --config configs/m5-api-offline.yaml --workers 2

# 保存 run_id 后可查询；停止并删除此一次性数据库（其数据不再需要时）。
uv run ai-eval experiment status --config configs/m5-api-offline.yaml --run-id <run_id>
docker rm -f ai-eval-quickstart-pg
```

预期：2/2 Trials completed、2 recorded returned Attempts、8/8 evaluation jobs completed、4 PASS assessments、4 measurements、Evaluator ERROR0。v0.1.0 发布验证 Run `exp-b88b820a33a248ad` 在全新数据库实际得到这些结果。这里的 `agentdojo-scripted` 是确定性离线替身，不能混入真实模型统计。

## C. Compose 本地服务

Compose 用于体验 FastAPI提交 → PostgreSQL → 受信 Worker daemon → Docker SUT → Record/评估 → 报告/证据接口。API没有Docker socket、Provider Key；Worker是本地受信高权限组件。详见 [部署与安全边界](deployment.md)。

```powershell
docker build -t ai-eval-agentdojo:0.1.35-local suts/agentdojo
$env:AI_EVAL_POSTGRES_PASSWORD = '<new-local-only-password>'
$env:AI_EVAL_API_TOKEN = '<optional-local-token>'
$env:AI_EVAL_API_PORT = '8000'
docker compose up -d --build
docker compose ps
```

默认 profile allowlist [configs/m5-api-profiles.yaml](../configs/m5-api-profiles.yaml) 只有 `offline-agentdojo`，不需要真实 Provider Key。运行时接口文档是 `http://127.0.0.1:8000/docs`；OpenAPI `/openapi.json`。

```powershell
$headers = @{ 'Idempotency-Key' = 'quickstart-offline-1' }
if ($env:AI_EVAL_API_TOKEN) { $headers.Authorization = "Bearer $($env:AI_EVAL_API_TOKEN)" }
$submission = Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/v1/experiments `
  -Headers $headers -ContentType application/json -Body '{"profile":"offline-agentdojo"}'
$runId = $submission.run_id
do {
  Start-Sleep -Seconds 2
  $status = Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/v1/experiments/$runId" -Headers $headers
} until ($status.status -in @('completed','completed_with_errors','cancelled'))
$status.counts | ConvertTo-Json -Depth 6
$report = Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/v1/experiments/$runId/report" -Headers $headers
$report.dimensions | ConvertTo-Json -Depth 6
```

停止服务用 `docker compose down`，保留数据库与证据卷。`docker compose down -v` 会删除这些卷。完整的离线 API 验证步骤见[部署指南](deployment.md)。

## 离线回归测试

在仓库根目录完成平台和 AgentDojo 两个环境的安装，按 A 和 C 构建两个镜像，并准备好 `postgres:16-alpine` 镜像。首次准备依赖和镜像可能需要联网。测试会自行启动临时 PostgreSQL 容器，模型调用由本地替身或模拟上游处理。

```powershell
Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
uv run --project . --frozen --offline python -B -X utf8 -m unittest discover -s tests -v
```

## 真实模型的边界

真实入口不在默认离线示例里。以现有 AgentDojo 批量模板为例，只有项目负责人另行授权、operator 提供宿主凭据、数据库与预算边界后才可运行：

```powershell
# 仅接口说明，不要在离线快速启动中执行。
$env:DEEPSEEK_API_KEY = '<runtime-secret-not-saved-in-files>'
$env:AI_EVAL_DATABASE_URL = '<fresh-postgres-url>'
ai-eval experiment preflight --config configs/dogfooding-multimodel-v3-real.yaml --workers 2
# 仅在预检/预算/授权全部确认后：ai-eval experiment run --config ... --workers 2
```

不要把真实 Key 写入源码、shell 脚本、配置文件或证据。不同 SUT、任务域、模型与预算下的数字只用于可追溯审计，不是统一排行榜。下一步阅读：[代表性评测报告](../reports/v0.1.0-representative-evaluation-report.md)、[已知限制](known-limitations.md)、[Agent接入](agent-integration.md)、[API](api.md)。
