# Third-party notices

**v0.1.0 release-readiness audit (2026-12-27):** the direct platform dependency license identifiers below were rechecked from installed Python package metadata in the pinned `uv` environment. Project code remains MIT. This file is an engineering inventory and attribution aid, not a legal opinion or a complete license audit of every transitive package/container layer. Redistributors should retain upstream notices and review the pinned lockfiles and container images they ship.

## AgentDojo

- Project: https://github.com/ethz-spylab/agentdojo
- Pinned release: `0.1.35` (tag commit `a75aba7631d3ca5fb7ab938965c97ead2f9ff84b`)
- PyPI package: `agentdojo==0.1.35`, installed only in `suts/agentdojo/.venv`
- Purpose: unmodified Tool-calling Agent Pipeline, workspace tools, tasks and task utility oracle used as the M4 second SUT.
- License: MIT

AgentDojo source is not vendored into this repository. Its pinned direct dependency and transitive environment are recorded in `suts/agentdojo/pyproject.toml` and `suts/agentdojo/uv.lock`.

```text
MIT License

Copyright (c) 2024 Edoardo Debenedetti, Jie Zhang, Mislav Balunovic, Luca Beurer-Kellner, Marc Fischer, and Florian Tramèr

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

The AgentDojo environment is its own dependency set, separate from the platform environment. Transitive packages and their versions are pinned by the nested lock; their licenses were not individually re-audited in M4.

## Platform project license

Original AI Eval Platform code and documentation are offered under the root [MIT LICENSE](LICENSE). Third-party packages, AGENTS/SUT implementations, container images and data retain their own licenses; the project license does not replace them.

## Direct platform dependencies (pinned in `pyproject.toml` / `uv.lock`)

License identifiers below are from installed package metadata on the validated Windows development environment. They are notices, not a legal audit of all transitive packages. Full dependency versions are pinned in `uv.lock`; package distributions include their own license metadata.

| Component | Version | License reported by package | Purpose |
| --- | --- | --- | --- |
| inspect-ai | 0.3.298 | MIT | Agent/tool execution evidence and model usage integration |
| inspect-swe | 0.3.6 | MIT | mini-SWE-agent/Inspect SWE environment integration |
| openai | 3.76.1 | Apache-2.0 | Host model client / OpenAI-compatible gateway |
| psycopg and psycopg-binary | 3.3.11 | LGPL-3.0-only | PostgreSQL driver |
| pydantic | 2.14.4 | MIT | Frozen contract validation |
| PyYAML | 6.0.5 | MIT | Versioned YAML configuration |
| FastAPI | 0.128.0 | MIT | Local trusted API |
| Uvicorn | 0.40.0 | BSD-3-Clause | ASGI server |

The AgentDojo nested runtime additionally pins `agentdojo==0.1.35` and its transitive dependencies. mini-SWE-agent 2.2.3 is the upstream agent exercised by the Inspect SWE M1/M3 evidence and is distributed under the MIT License; see the upstream [mini-SWE-agent license](https://github.com/SWE-agent/mini-swe-agent/blob/main/LICENSE.md). Its pinned upstream environment/license remains with that integration and the isolated container image. The repository does not vendor either upstream agent's source.

## Container/runtime components

- `python:3.11-slim-bookworm` is the pinned base for AgentDojo/platform images; Python is distributed under the Python Software Foundation License.
- `docker:27-cli` supplies the Docker CLI binary in the platform image; Docker CLI is Apache-2.0 licensed. Docker Engine is a user-provided local runtime, not redistributed here.
- `postgres:16-alpine` is the local Compose database image; PostgreSQL is under the PostgreSQL License. The Compose file pins the image tag, not a digest, for this local-development delivery.
- AgentDojo `0.1.35` is MIT; the full upstream notice is reproduced above.

No third-party source is relicensed by this repository. Consumers are responsible for reviewing dependency/image licenses before redistribution or production use.
