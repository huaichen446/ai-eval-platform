# 部署指南：本地 Docker Compose

M5 交付的 Compose 是**单机、本地受信**的可复现部署，不是生产高可用/多租户方案。它复用已有 Experiment/Worker，不引入消息队列/Kubernetes。文件：[compose.yaml](../compose.yaml)、[Dockerfile](../Dockerfile)、[.env.example](../.env.example)、[SUT Dockerfile](../suts/agentdojo/Dockerfile)。

## 1. 要求与准备

- Docker Engine/Desktop 与 Compose v2（实际验证 Docker 29.2.0、Compose v5.0.2；Linux 容器模式）。
- 约数 GB 可用磁盘、4GB+ 可用内存；首次构建需要下载 pinned Python/平台依赖/AgentDojo 依赖，需网络。之后已构建镜像上的离线 profile 不需要 Provider Key/网络 API。
- Python 仅运行 host smoke client/测试；Compose 部署本身在平台镜像里安装 runtime。
- 本地 PostgreSQL 密码与可选 API token 自行生成，不用真实系统凭据；`.env` 与本地 session 文件被 gitignore。不要把 `.env` 或密钥提交/贴到报告。

## 2. 镜像构建与启动

```powershell
# AgentDojo SUT 隔离镜像（仅当宿主 Docker 尚未有该 tag 时构建）
docker build -t ai-eval-agentdojo:0.1.35-local suts/agentdojo

# 本地部署变量只在当前 shell 生效；选择新的随机值，不要用示例占位当真实密码。
$env:AI_EVAL_POSTGRES_PASSWORD = '<new-local-only-password>'
$env:AI_EVAL_API_TOKEN = '<optional-local-token>'
$env:AI_EVAL_API_PORT = '8000'       # 或未占用本地端口，例如18080
$env:DEEPSEEK_API_KEY = ''            # 离线验证明确不提供真实 Key

docker compose up -d --build
docker compose ps
```

`api` 与 `worker` 都从根 `Dockerfile` 构建 `ai-eval-platform:m5-local`。平台镜像从固定 digest `python:3.11-slim-bookworm` 起，从 `docker:27-cli` 复制 CLI，用 `uv==0.13.6` 和仓库 `uv.lock` `--frozen` 安装平台环境，然后拷贝源码/配置/用例/suites。根 `.dockerignore` 排除本地 venv、运行证据、文档、测试与 secrets，不让构建 context 把本机数据带入镜像。

不设 `AI_EVAL_API_TOKEN` 表示只在受信本机无 API auth；仍建议生成 token。`/health` 用于 Compose healthcheck，无需 token。API端口只发布到 `127.0.0.1`，PostgreSQL 不发布 host port。

### 2.1 无缓存干净构建复验

要验证从头安装依赖，可用以下命令重建镜像。构建会使用锁定的依赖版本，需要网络连接。

```powershell
docker build --no-cache -t ai-eval-platform:m5-local -f Dockerfile .
docker build --no-cache -t ai-eval-agentdojo:0.1.35-local suts/agentdojo
```

随后用**全新 named volumes** `docker compose up -d --no-build` 并运行离线 smoke。不要仅重建镜像而沿用旧失败证据/旧数据库代替干净部署验证。

## 3. 服务、网络与卷

| Compose 服务 | 镜像/命令 | 职责/边界 | 持久化 |
| --- | --- | --- | --- |
| `postgres` | `postgres:16-alpine` | 控制/评测状态；仅 Compose private network，无 host port | `ai_eval_pgdata` |
| `api` | 平台镜像 `ai-eval api --host 0.0.0.0 --port 8000 --profiles /app/configs/m5-api-profiles.yaml` | profile允许列表、DB 查询/提交、报告/证据/重评；只读根；**无 Docker socket** | `ai_eval_runs` 只读业务结果；`/tmp` tmpfs |
| `worker` | 平台镜像 `ai-eval worker-daemon --poll-seconds 0.5` | 受信平台执行侧；轮询 PostgreSQL active Runs，启动相同 `ai-eval worker` 子进程；只读根；同时连接专用gateway ingress | `ai_eval_runs` 可写；临时 `/tmp`；**宿主 `/var/run/docker.sock`** |

API 与 Worker 端口/命令见 [compose.yaml](../compose.yaml)。Compose 默认 bridge 网络连接API、PostgreSQL和Worker；另一个显式命名的 **`ai-eval-platform-gateway-ingress` internal网络**只连接Worker与短时固定relay。真实gateway在容器化Worker内，relay通过该网络 DNS `worker:<gateway临时端口>`到达，不再错误假设`host.docker.internal`能到Worker容器。SUT只加入自己的attempt `--internal`网络，通过固定relay反向访问Worker gateway；SUT不在平台默认或ingress网络。离线scripted与独立verifier仍是 `--network none`。SUT容器没有宿主挂载/Docker socket/Provider Key。

**Docker socket 是高权限宿主能力。** 仅受信 Worker 能挂载；API 绝不挂。使用不可信 profile/插件/镜像时不要运行；Compromised Worker 等同本地 Docker 权限，不能宣称抵抗恶意 Operator。多租户/不受信网络需要额外隔离部署/认证，不在 M5。

## 4. 离线完整链路 smoke

部署成功后从仓库根运行 stdlib-only [smoke_m5_compose.py](../tools/smoke_m5_compose.py)。它针对运行中的 API：检查健康与允许 profile，提交 `offline-agentdojo`，由 Compose Worker 经 PostgreSQL 执行隔离 SUT，轮询终态，读取报告/证据，再显式离线重评 `usage_metrics@1`。**明确 scripted 假模型，不调用真实 Provider。**

```powershell
# 与 compose up 相同的 shell env token/port；不要提交该 token。
$env:AI_EVAL_API_BASE = "http://127.0.0.1:$env:AI_EVAL_API_PORT"
New-Item -ItemType Directory -Force -Path runs | Out-Null
uv run --project . --frozen --offline python tools/smoke_m5_compose.py `
  --output runs/m5-compose-smoke.json
```

默认 `GET /api/v1/profiles` 只列出 `offline-agentdojo`，使用 `agentdojo-scripted`。一次离线验证完成了 2 个 Trial、2 个 Attempt 和 8 个评估任务。4 项判定通过，4 项测量没有 verdict，评估错误为 0。客户端还读回了 27 个证据文件，并完成 2 次离线用量重评。可以在本机的 `runs/m5-compose-smoke.json` 中查看本次运行结果。

[网关验证脚本](../tools/verify_m5_compose_gateway.py)配合[专用 Compose 覆盖文件](../tests/fixtures/m5_compose_gateway/compose.override.yaml)使用本地模拟上游，检查网关可达性、SUT 网络隔离、凭据隔离和预算拒绝。另行授权的真实 A/B 实验结果见[代表性评测报告](../reports/v0.1.0-representative-evaluation-report.md)。

如果运行失败，先用 `docker compose ps` 确认三个服务均为 healthy，再检查 `docker compose logs worker` 和容器内的 `/app/runs/`。若 Worker 找不到 `ai-eval-agentdojo:0.1.35-local`，请先构建 SUT 镜像。独立验证容器无法读取宿主临时文件，平台通过标准输入传递评判所需的数据。

## 5. 停止、清理与结果访问

```powershell
# 保留 PostgreSQL/runs named volumes，可重启后继续查询。
docker compose down

# 破坏性：删除本地测试数据库和全部 runs 卷。确认无需复核后手动执行。
# docker compose down -v
```

需要保留证据时请勿执行 `docker compose down -v`。可通过 [API](api.md) 的 `/report`、`/evidence` 端点读取卷内结果。公开仓库保留[结构化实验统计](../reports/v0.1.0-experiment-statistics.json)，原始运行数据由操作员另行保存。不要把 `.env`、会话令牌或数据库密码复制进证据。

## 6. API 安全默认与部署限制

- Compose 仅绑定 loopback `127.0.0.1`；API 不开放任意命令、路径、模型端点/正文配置。`api` 没有 Provider Key/Docker socket；`worker` 的 `DEEPSEEK_API_KEY` 是唯一受信运行时槽，仅在另行授权的真实profile运行时注入。最终授权A/B已实际通过此部署完成（API→PG→Worker→隔离SUT→真实gateway）；之后已移除临时真实allowlist/Key env并恢复默认离线，不保留真实Key。真实部署验收限本地受信单任务链路，不等于生产认证。
- 本地可选 bearer token 但无 TLS、外部身份、RBAC、多租户隔离、限流和审计身份归属。不要公开端口/放入不可信共享主机。
- Worker daemon 设计为**单实例**本地 supervisor（Compose single replica）；没有分布式 leader election、多副本水平扩展或高可用保证。运行期取消协作式。API 同步离线重评没有独立队列；报告读大证据时会随规模增加耗时。
- Postgres 使用 `16-alpine` tag而非 digest，默认本地开发只；平台 Python base/SUT Python base用 digest，AgentDojo/SUT lock exact。Compose 不提供生产备份/监控/TLS/升级迁移。未来真实对比/生产化需新范围确认。
- 详细的信任边界见[架构说明](architecture.md)和 [API 文档](api.md)。
