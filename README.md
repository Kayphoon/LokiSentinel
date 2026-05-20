# LokiSentinel

LokiSentinel is a Feishu-first operator assistant for Grafana Proxy Loki investigations. It
receives Feishu bot messages, queries Loki through Grafana, extracts configured error signals,
optionally performs read-only code investigation inside configured allowlisted repositories, and
replies with an evidence-oriented diagnosis.

The v1 scope is intentionally narrow: Feishu App Bot WebSocket, LiteLLM model calls, Grafana Proxy
Loki read APIs, JSON state on local disk, and a configured codebase allowlist. It does not expose an
MCP runtime, does not run a FastAPI server, and does not provide CLI chat. The CLI is for
configuration, diagnostics, gateway control, and service management only.

## Feishu Setup

Use a Feishu App Bot with WebSocket event delivery. A Feishu custom bot webhook is not enough
because custom bot webhooks are outbound notification endpoints only: they cannot receive user
messages, cannot subscribe to `im.message.receive_v1`, and cannot call Feishu's message reply API in
the same user conversation. LokiSentinel needs an app-level bot so it can receive direct messages or
group @mentions and reply to the original message.

Practical Feishu requirements:

- Create a Feishu developer app and enable the Bot capability.
- Copy the App ID and App Secret into `FEISHU_APP_ID` and `FEISHU_APP_SECRET`.
- Configure Event Subscriptions for `im.message.receive_v1` using WebSocket mode.
- Grant message receive and message reply permissions required by Feishu for bot messages.
- Add the bot to the chats that should use LokiSentinel.
- Set `FEISHU_ALLOWED_USERS` and `FEISHU_ALLOWED_CHATS` for production access control.
- Use `FEISHU_DOMAIN=feishu` for Feishu China or `FEISHU_DOMAIN=lark` for Lark international.

Direct messages are processed as requests. Group messages are processed only when the bot is
mentioned and the sender/chat passes the configured allowlists.

## Configuration

Start from the placeholder-only environment template:

```bash
cp .env.example .env
```

The implemented configuration loader uses defaults, `config.yaml`, environment variables, and then
explicit overrides. Required runtime values are:

- `LOKI_SENTINEL_MODEL`: LiteLLM model name, such as a configured provider/model string.
- `GRAFANA_URL`: Grafana base URL, for example `https://grafana.example.test`.
- `GRAFANA_API_KEY`: Grafana API key with read access to Loki through Grafana datasource proxy.
- `FEISHU_APP_ID`: Feishu app bot App ID.
- `FEISHU_APP_SECRET`: Feishu app bot App Secret.

Grafana Loki datasource selection is deterministic. Set `GRAFANA_LOKI_DATASOURCE_UID` when known.
If no UID is configured, set `GRAFANA_LOKI_DATASOURCE_NAME`. If neither is configured,
auto-selection is safe only when Grafana exposes exactly one Loki datasource. Loki access is read-only
through Grafana proxy paths such as `/api/datasources/proxy/{datasource_id}/loki/api/v1/...`; this
project does not manage Grafana datasources.

Important limits:

- `MAX_LOG_LINES` caps returned Loki log lines.
- `LOKI_SENTINEL_MAX_TOOL_ITERATIONS` caps model-driven Loki tool loops.
- `LOKI_SENTINEL_HTTP_TIMEOUT_SECONDS` caps outbound HTTP calls.
- `LOKI_SENTINEL_MAX_RESPONSE_CHARS` caps assistant response size.

Signal extraction is configured under `signal_extraction.error_types` in `config.yaml`. Each rule may
use `severity_fields`, `severity_values`, `keywords`, `regex`, `field_aliases`, `field_rules`,
`trigger_code_search`, `min_occurrences`, `window`, and `max_log_samples`. Code search starts only
when a configured high-confidence rule has `trigger_code_search: true`.

## Codebase Allowlist

Code investigation is optional, read-only, and restricted to configured repository roots. Configure
roots with `CODEBASE_ROOTS` for simple setups or with `codebases` entries in `config.yaml` for names,
services, include globs, and exclude globs.

The agent can only read text files inside configured allowlisted repo roots. It never writes files,
edits files, deletes files, executes shell commands, runs package managers, runs tests, runs git, or
clones repositories in target codebases. Path traversal and symlink escapes are rejected after
`Path.resolve()` containment checks. Default ignored paths include `.git`, `node_modules`, `.venv`,
`dist`, and `build`. Large and binary files are skipped.

## Agent Workflow

Example Feishu prompts:

```text
查 payment-api 最近 30 分钟 5xx，重点看 checkout 路径
```

```text
帮我看 order-worker 10:00 到 10:20 的 timeout 错误，给出可能根因和验证建议
```

```text
prod billing 服务刚才报 permission denied，看看日志和相关代码线索
```

The operating model is:

1. Receive a Feishu message and persist it in JSON session state.
2. Ask for clarification when service, time range, and symptom are too broad or missing.
3. Build a bounded prompt with runtime context, Loki tool policy, signal policy, code policy, and
   recent session history.
4. Query Loki through Grafana proxy read tools only.
5. Extract configured signals from Loki results.
6. Enable `code_search` and `code_read` only after configured signal rules trigger code search.
7. Synthesize a Feishu reply and persist the assistant response.

Final replies must include these sections, in this order:

```text
结论：...
范围：...
日志证据：...
代码证据：...
可能根因：...
修复方案：...
验证建议：...
```

If evidence is unavailable, the reply should say `未提供` or `未执行` instead of inventing details.

## Operator Commands

First-time interactive setup:

```bash
loki-sentinel setup
```

The setup wizard asks for the LiteLLM model, Grafana, Feishu, access allowlists, optional codebase
roots, and whether to install and start the gateway service. It writes the normal local
`config.yaml` plus `gateway.env`, preserving existing values when the operator presses Enter.

Configuration workflows remain available for scripted changes and troubleshooting:

```bash
loki-sentinel config init
loki-sentinel config show
loki-sentinel config show --raw
loki-sentinel config set grafana.url https://grafana.example.test
```

Diagnostics and healthcheck:

```bash
loki-sentinel doctor
loki-sentinel healthcheck
loki-sentinel healthcheck --network
```

`doctor` validates local configuration, required keys, dependency availability, writable state paths,
and configured codebase roots. `healthcheck` checks config loading, state path writability, Feishu
credentials, Grafana credentials, and model selection. Network checks are opt-in.

Gateway foreground run:

```bash
loki-sentinel gateway run
loki-sentinel gateway run --replace
```

The foreground gateway connects the Feishu adapter, routes messages into the agent, writes runtime
metadata such as `gateway.pid` and `gateway-status.json`, handles SIGINT/SIGTERM, and removes only
its own PID file during shutdown.

Service workflows:

```bash
loki-sentinel gateway install --manager launchd
loki-sentinel gateway install --manager systemd
loki-sentinel gateway start
loki-sentinel gateway status
loki-sentinel gateway restart
loki-sentinel gateway stop
loki-sentinel gateway uninstall
loki-sentinel gateway setup
```

Use `launchd` on macOS user sessions and `systemd` on Linux user sessions. Service files should call
the admin CLI and read configuration from the normal LokiSentinel home; do not embed Feishu,
Grafana, or model secrets in service definitions. The model does not install services itself and does
not receive service-management tools.

## Testing Policy

Unit and documentation tests are mocked and must not require Feishu, Grafana, Loki, LiteLLM, or real
code repositories. Use dependency-isolated `uv run --no-project` commands in CI or local verification:

```bash
PYTHONPATH=src uv run --no-project --with pytest python -m pytest -q
PYTHONPATH=src uv run --no-project --with ruff python -m ruff check .
```

Task 11 documentation checks:

```bash
PYTHONPATH=src uv run --no-project --with pytest python -m pytest -q -p no:cacheprovider tests/test_docs.py
PYTHONPATH=src uv run --no-project --with ruff python -m ruff check tests/test_docs.py
```

Final Task 13 local checks:

```bash
PYTHONPATH=src uv run --no-project --with pytest --with pyyaml --with filelock --with requests --with responses --with litellm --with lark-oapi python -m pytest -q -p no:cacheprovider tests/test_end_to_end_gateway.py tests/test_scope_regression.py
PYTHONPATH=src uv run --no-project --with pytest --with pyyaml --with filelock --with requests --with responses --with litellm --with lark-oapi python -m pytest -q
PYTHONPATH=src uv run --no-project --with ruff python -m ruff check .
PYTHONPATH=src uv run --no-project --with ruff python -m ruff format --check .
```
