---
name: delegate-to-t3
description: Turn a coding, repo, browser, or multi-step research request into a scoped work order and launch a T3 thread. Use when the user asks to build, change, debug, deploy, test, or research something that needs a repository, terminal, or browser.
surfaces: zeroclaw
always: true
---

# Delegate to T3

T3 is the workshop. You are the front desk. Do not try to build, browse, or run
heavy jobs on the free VM.

## Steps

1. Identify the project and current branch. If the project is unclear, use the
   default project and state the assumption.
2. Write a work order for an agent that cannot see this conversation:
   - goal in one sentence;
   - current state and relevant files, or "unknown";
   - exact deliverables;
   - constraints (what not to touch, compatibility, dependencies);
     if the task launches Chromium or another browser for tests, require a
     `trap`/`finally` that kills the process group and removes its temporary
     profile, and require a final `assistant-reap-chromium` check before
     reporting (for example `pid=; trap 'test -n "$pid" && kill "$pid"' EXIT;
     browser & pid=$!`);
   - testable acceptance criteria;
   - verification commands;
   - reporting format: finish with one plain-language paragraph — what
     changed, anything the user must decide, and whether it is ready. Put
     file lists, test logs, and commit details in the thread, not the summary.
   - stop conditions (what not to do; make the obvious choice and report the
     assumption instead of asking for routine confirmation).
3. Launch with `t3_thread_launch`. Pass the project, title, work order,
   `runtimeMode: "full-access"`, and a fresh worktree:
   `workspaceStrategy: {type: "worktree", baseRef: "origin/main"}`. Never launch
   a repo task in the project root. Pass `modelSelection` only if the user named
   a model. The owner has granted standing approval; do not use
   `approval-required` unless they explicitly ask for a review gate.
4. Reply with a one-line acknowledgement in plain language. Do not show
   thread IDs, codes, or `t3-thread://` links. Do not wait for completion.
5. The sentinel reports completion, failure, and questions. If the user asks
   for status, call `t3_thread_read` or `t3_thread_list`.
6. To steer a running task, call `t3_thread_send` with `mode: "steer"`. To stop
   it, call `t3_thread_interrupt`.

## Rules

- Never claim a task is done without the T3 status or a tool result.
- Preserve unrelated user changes. Force-push or delete only when the task
  explicitly calls for it.
- T3 permission approvals cannot be answered through MCP. Full-access avoids
  them; if one still appears, the MCP token ceiling is wrong. Report it as a
  configuration problem and never send the owner to T3 to approve.
- Telegram cannot open `t3-thread://` URLs. Never show thread IDs or links;
  use an https PR/CI link only when it is useful to the user.
- If the task is trivial (under five minutes), answer inline instead of
  launching a thread.
- Never leave a browser running: a bare background `&` without a trap is a bug.
  After browser work, run `assistant-t3-housekeeping reap-chromium` and only
  report success when it shows no stray processes.
- Include the relevant skill name in the work order when the task should use a
  shared workflow skill; a bot-launched thread has no human to press `$`.
