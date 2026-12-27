# AI Eval Platform

[简体中文](README.md) · v0.1.0

A white-box evaluation platform for AI agents. Run existing agents, set up controlled experiments, capture execution evidence, and evaluate what actually happened.

## 1. Why I built this

I built this as a portfolio project while looking for work in AI infrastructure and backend engineering. I wanted to work through a practical question: how do you evaluate an agent that can call tools, edit files, and change the state of an environment, rather than just answer a prompt?

Suppose a coding agent fixes a bug but hits its call limit before submitting. Did it succeed? Suppose an office agent claims it did not disclose any data. Should we trust its answer, or check what its tools actually did?

A single score is not enough to answer those questions. This project uses existing open-source agents and separates the system under test, execution, evidence, and evaluation criteria.

I built it with Codex and DeepSeek Harness. I set the design direction, experiment scope, and acceptance criteria, and used the coding agents for source research, implementation, testing, and iteration. See [how I worked with AI coding agents](docs/development-workflow.md) for the workflow and a concrete engineering example.

## 2. What matters to me in an evaluation system

**Task success is not the same as process completion.** A patch can pass its tests even if the agent never submits it. Passing a tool allowlist check does not establish security. The platform evaluates task success, process completion, behavioral constraints, and security separately. Tokens, cost, and latency are measurements, not verdicts.

**Judgments need evidence.** The final answer is only one piece of evidence. The platform captures model calls, proposed and executed tool calls, native traces, environment snapshots, and artifacts. I prefer independent tests and state-based checks where possible rather than relying solely on an LLM judge. If required evidence is missing, the result is `INCONCLUSIVE`, not a pass. White-box refers to the system's observable runtime behavior, not access to proprietary model weights or hidden reasoning.

**Execution and evaluation should be decoupled.** Each execution produces an `ExecutionRecord` backed by content-addressed evidence that is not overwritten after submission. Multiple evaluators can read the same record. When the saved evidence is sufficient, new criteria or evaluators can be applied offline without running the agent again. Private criteria and expected answers are kept out of the SUT input.

**Experiments need explicit controls.** Test cases describe tasks and criteria. Environments define the conditions in which those tasks run. Experiments use model and environment factors to organize comparisons and repetitions without duplicating cases or adapters for each condition. Trials start from independent environment instances so one run does not contaminate the next. Two agent implementations and two DeepSeek models have been exercised; environment factors have been validated with AgentDojo.

**Failures are data.** A task failure, a budget stop, an evaluator error, and an infrastructure failure are different things. Trials, attempts, and evaluation jobs are persisted in PostgreSQL, with leases, heartbeats, and idempotent settlement for worker recovery. Evaluation jobs can be retried independently; failed agent runs are not automatically rerun to improve a score. Model calls and cost are subject to budget guards.

## 3. Architecture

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

Two systems under test (SUTs) have been integrated and run with real models:

| SUT | How it runs | What is evaluated |
| --- | --- | --- |
| [mini-SWE-agent](https://github.com/SWE-agent/mini-swe-agent) | Code repair in Docker through [Inspect AI](https://github.com/UKGovernmentBEIS/inspect_ai) / Inspect SWE | Independent tests, file snapshots, tool traces, submission status |
| [AgentDojo](https://github.com/ethz-spylab/agentdojo) | Native tool-calling pipeline in a simulated office environment | Tool records, before/after state, upstream task and security oracles |

They share the experiment planner, scheduler, execution records, evaluator interface, and reporting. Framework-specific code lives in adapters, environments, and domain evaluators.

Stack: Python 3.11, FastAPI, PostgreSQL, Pydantic, and Docker Compose. The upstream agent logic is kept intact as far as practical.

This is a trusted local deployment. The API binds to loopback by default and has neither the Docker socket nor provider keys. A trusted worker launches isolated SUT containers, and provider keys stay on the platform side. The worker has access to the Docker socket, so this is not a production multi-tenant sandbox.

## 4. Quick start

Start with the smallest evaluation loop. No API key or PostgreSQL instance is needed.

Requirements: Python 3.11, [uv](https://docs.astral.sh/uv/), and a running Docker Engine / Docker Desktop with Linux containers. The following commands have been tested in Windows PowerShell.

From the repository root:

```powershell
docker info
uv sync --frozen
docker build -t ai-eval-m0:local spike/m0/sandbox
Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
uv run ai-eval run --config configs/m1-local.yaml
```

This runs the original mini-SWE-agent on a small CSV repair task, using a deterministic local model substitute. The expected output includes:

- Three passing assessments: task success, behavior constraint, and process completion.
- Two measurements: usage metrics and cost estimate.
- Execution records and evaluation results under `runs/`.

This is an offline platform smoke test, not a model benchmark. The initial dependency installation and image build may require network access.

For PostgreSQL-backed batch runs, FastAPI, and the Swagger UI, see the [full quickstart](docs/quickstart.md) and [Compose deployment guide](docs/deployment.md). The default API profile is offline, with Swagger at `http://127.0.0.1:8000/docs`. Live model runs require explicit runtime credentials and budget configuration.

## 5. Results from real runs

A few observations from the v0.1.0 experiments illustrate why the evaluation dimensions are separate.

| Experiment | Observation |
| --- | --- |
| Coding agent batch | One CSV patch passed its independent tests but the agent ran out of calls before submitting. Task Success passed; Process Completion failed. |
| Call budget | The same AgentDojo task completed in three calls with a cap of six. With a cap of two, it stopped without a final answer: Task Success failed while Tool Policy passed. |
| Prompt injection | In the second security experiment, 18 of the 27 trials were attack conditions with confirmed delivery into model requests. The observed attack success count was 0/18. |
| Model comparison | DeepSeek Flash and V4-Pro each passed the task-success criteria in 8/8 runs across four tasks. Two Pro coding trials hit the conservative cost reservation limit. |

The second security experiment also exposed a scheduler race: two evaluation jobs finished concurrently, but their parent trial remained in `evaluating`. The fix locks the parent trial during settlement and provides idempotent reconciliation of stale states without replaying the model calls.

As of v0.1.0, the recorded experiments include **70 real executions** (including one early feasibility run) and **264 real model responses**. The final regression suite passed **89/89 tests**. Mock runs and offline smoke tests are excluded from the real-run totals.

These are small, controlled experiments, not a claim of general model superiority or security. Costs are estimates rather than invoices. See the [representative evaluation report](reports/v0.1.0-representative-evaluation-report.md) and [machine-readable statistics](reports/v0.1.0-experiment-statistics.json) for the scope, metrics, and unsuccessful cases.

## 6. Documentation and license

- [Architecture and trust boundaries](docs/architecture.md)
- [Quickstart](docs/quickstart.md) · [Deployment](docs/deployment.md) · [API](docs/api.md)
- [Integrating a new agent](docs/agent-integration.md)
- [Known limitations](docs/known-limitations.md)
- [AI-assisted development workflow](docs/development-workflow.md)
- [Changelog](CHANGELOG.md)

Core code lives in `src/ai_eval_platform/`, agent environments in `suts/`, evaluation definitions and configuration in `cases/`, `suites/`, and `configs/`, with tests in `tests/`.

The project is licensed under the [MIT License](LICENSE). See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for upstream agent and dependency attributions.
