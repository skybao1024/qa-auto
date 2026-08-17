---
name: setup-qa-auto
description: Prepare or diagnose a QA Auto v2 project, its Web target, local PingCode credential, and read-only PingCode connection while keeping generated setup files and protocol details out of the tester experience. Use when a tester asks to start QA work, prepare the current project, run `qa-auto configure`, initialize or validate the environment, check credential readiness, verify the read-only connection, or troubleshoot setup.
---

# Set up QA Auto

## Tester-facing contract

- Keep `preview_id`, `scope_digest`, operation IDs, digests, roots, generated directories, config/state filenames, internal database details, and candidate-config paths internal. Pass exact protocol fields directly between preview and apply. Never ask a tester to copy, repeat, compare, or inspect them.
- Do not list generated setup assets in normal responses. Report only `测试环境已准备好`, a concise business blocker such as `PingCode 尚未连接`, or the next tester action. Provide technical diagnostics only when the user explicitly asks to troubleshoot.
- A clear request to initialize, set up, prepare, or start testing in the active project is confirmation for creating only the missing bounded QA Auto v2 assets in that project. A status or diagnosis question alone is not write authorization.

## Direct setup command

- When the tester asks for a manual command, an installation-to-configuration next step, or a command they can run themselves, give only `qa-auto configure --workspace-root .` after telling them to run it from the project under test. Do not ask them to invoke this Skill again or construct a candidate config.
- `qa-auto configure` owns the complete tester-facing flow: bounded initialization, business-value prompts, normalized test URL and exact Origin, automatic read-only PingCode project resolution, internal config preview/apply, hidden Keychain prompts, and the optional read-only PingCode connection check. It must not display internal protocol fields or start Chromium.
- Mention advanced non-secret flags only when the tester asks for scripting or troubleshooting. Never put `client_id` or `client_secret` in flags.

## Workflow

1. Treat the active user workspace as `workspace_root`. Never select the installed plugin directory or a directory inside it as the workspace, and never redirect `.qa-auto/` outside the workspace.
2. Call `get_workspace_status` first. If v1 assets, mixed v1/v2 assets, an invalid root, or an unsupported version is reported, stop without changing files. Explain the business impact first; keep paths and structural diagnostics hidden unless troubleshooting was requested. Never migrate, overwrite, or delete assets implicitly.
3. When initialization is authorized, call `preview_workspace_init` internally. If it reports no conflict, immediately call `apply_workspace_init` with the returned exact `preview_id`, `scope_digest`, and `confirmed=true`; do not insert a second technical confirmation step. If the scope changes, preview again only when the same user authorization still applies. Never overwrite a conflict.
4. After initialization, call `get_config`. The generated placeholders are not a working PingCode configuration. Tell the tester only whether PingCode is ready; do not expose placeholder values or storage layout.
5. For an agent-driven setup, ask for the PingCode project code shown in the normal product UI, such as `PUL`, or an exact unique project name. Never ask the tester to discover an API-internal project ID. Resolve the supplied value through the read-only project list and store the exact resolved ID only inside the validated config. Prepare a complete candidate config that preserves fixed Chromium, explicit ports and Origins, workspace-relative paths, and disabled PingCode publication fields. Ask only for missing business values. Call `validate_config` before saving the candidate; do not stage an invalid candidate. Prefer the direct command above whenever the tester asked to run setup manually.
6. Keep candidate-file creation and `qa-auto config-preview` protocol details internal. If the tester supplied or clearly approved the exact business settings, run `qa-auto config-apply` with the same candidate, exact `preview_id`, exact `scope_digest`, and `--confirm` without asking them to inspect a file or hash. Otherwise present only the business changes and ask for natural-language confirmation. Never edit `qa-auto.yaml` directly.
7. Call `get_config` again after apply and compare its normalized config digest internally. Never insert a client ID, client secret, API key, access token, password, Cookie, authorization header, or browser credential value into YAML, files, commands, reports, or chat.
8. Store PingCode Client Credentials only through a local hidden-prompt CLI. Derive the workspace-scoped Keychain alias automatically and keep it out of the normal tester prompts and output. `qa-auto configure` performs this step in the normal manual flow. Use the lower-level `qa-auto credential-set` command only for credential repair or replacement. Do not request, receive, echo, or type the secret on the tester's behalf.
9. Use `qa-auto credential-status` for a local redacted status and `qa-auto credential-delete` only after the user explicitly requests credential removal. These commands must report zero PingCode network requests and zero PingCode writes. Keep the configured alias internal unless troubleshooting requires it.
10. Treat credential presence as only `ready_for_readonly_check`; never describe it as connected, authenticated, authorized, or project-visible. After placeholders are resolved and the credential status is ready, call `check_pingcode_connection` when the tester asks to verify setup. This performs only the documented token and project-list reads, requires no confirmation, records the exact PingCode request-attempt count, and must report zero PingCode writes.
11. Describe the connection as successful only when `state=connected` and `project_visible=true`. Treat every other state and diagnostic as authoritative. Do not infer broader permission from a successful project read, and do not invent scopes when `SCOPES_UNAVAILABLE` is returned.
12. Do not start Chromium during setup. The plugin installation prepares the matching browser runtime internally; actual execution begins only after an approved case scope reaches `$run-automation` and receives its required business confirmation. Never ask the tester to install or operate a browser.
13. Finish with a short readiness statement and the next business action: select a requirement, review generated cases, or run approved cases. Do not finish with roots, digests, filenames, or structural asset lists.

Success means the workspace has conflict-free v2 assets, a valid non-secret config, a redacted local credential state, and—when requested—a read-only result for the exact configured project. Project visibility does not prove broader PingCode permissions.
