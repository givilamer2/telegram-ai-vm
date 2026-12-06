# Graph Report - telegram-ai-vm  (2026-12-06)

## Corpus Check
- 125 files · ~117,693 words
- Verdict: corpus is large enough that graph structure adds value.
- Unclassified: 15 file(s) not represented in the graph (top: .service 7, (none) 3, .timer 2)

## Summary
- 1932 nodes · 3985 edges · 126 communities (95 shown, 31 thin omitted)
- Extraction: 96% EXTRACTED · 4% INFERRED · 0% AMBIGUOUS · INFERRED: 161 edges (avg confidence: 0.88)
- Token cost: 0 input · 0 output

## Graph Freshness
- Built from commit: `3ff7f5dc`
- Run `git rev-parse HEAD` and compare to check if the graph is stale.
- Run `graphify update .` after code changes (no API cost).

## Community Hubs (Navigation)
- sign.js
- scheduled_youtube.py
- projects.mjs
- telegram_stream_proxy.py
- douyin_pb.py
- app.py
- LiveAnalyzer
- bridge.mjs
- deploy.yml
- pathlib
- task-status.mjs
- DouyinRoomResolver
- MessageDispatcher
- log
- assistant_common.py
- json
- models.py
- LiveRecorder
- LiveCollectionSession
- w_0x5c3140
- cli.py
- t3_sentinel.py
- watch_run.py
- graphify.yml
- connect
- time
- Usage
- get_ab
- ws_client.py
- _0x18707d
- handle
- copilot.mjs
- _0x32e885
- _0x385d19
- _0x2e2f47
- _0x5c0cdd
- _0x525331
- schedule.mjs
- Rename
- _user_profile
- renew_youtube.py
- signer.py
- _0x4bb829
- argparse
- assistant_t3_query.py
- reap_chromium.py
- _0x23e6b
- _0x1d9867
- HousekeepingPolicyTests
- _0x1633f2
- _0x3fbf28
- Lean always-on Telegram assistant — architecture plan
- 12. Prompts
- TOOLS.md — My Setup
- ZeroClaw assistant runtime
- healthcheck.py
- calendar_sync.py
- _0x1d26db
- VideoRecorder
- steps
- AGENTS.md — How I Handle a Message
- SentinelTests
- FakeClock
- chat_forward.py
- with
- Handover: Telegram cloud assistant
- Questions
- Telegram AI bridge
- ReapChromiumTests
- T3QueryTests
- TelegramReactionTests
- task-timing.mjs
- _0x4591cd
- EventBroker
- deploy
- env
- Settings
- _0x281b3b
- contents
- 5. T3 integration
- Security
- Telegram formatting
- AuroraTests
- WatchTests
- jobs
- Threads
- MEMORY.md — Long-Term Memory
- Notifications
- Reminders
- CalendarTests
- CommonTests
- .record_room_message
- _0x18a9f7
- steps
- 6. Proactive features
- HEARTBEAT.md
- SOUL.md — How I Operate
- Calendar and digest
- Self-extension
- ValidateSkillsTests
- 4. Models
- 7.5 Shared skills across ZeroClaw and T3 Code
- Appendix B — Tunnel and service
- stream_proxy
- Delegate to T3
- Watches
- EditClassificationTests
- RoomRankMessage
- _0x137ba2
- _0x50daaa
- _0x59d886
- assistant-ops
- 10. Deployment and migration
- 2. Recommendation
- 9. Reliability and resource budget
- USER.md — Who I'm Helping
- deploy-remote.sh
- _0x3d6fc9
- IDENTITY.md
- w_0x25f3

## God Nodes (most connected - your core abstractions)
1. `MessageDispatcher` - 49 edges
2. `LiveAnalyzer` - 35 edges
3. `LiveRecorder` - 35 edges
4. `log()` - 31 edges
5. `w_0x5c3140()` - 31 edges
6. `LiveCollectionSession` - 23 edges
7. `DouyinRoomResolver` - 23 edges
8. `ProxyHandler` - 22 edges
9. `LiveWebSocketClient` - 20 edges
10. `connect()` - 19 edges

## Surprising Connections (you probably didn't know these)
- `Chat, projects, sessions, and branches` --references--> `projectRoot()`  [INFERRED]
  README.md → projects.mjs
- `forward()` --uses--> `Settings`  [INFERRED]
  douyin-recorder/chat_forward.py → douyin-recorder/toolkit/src/douyin_live_toolkit/config.py
- `forward()` --uses--> `LiveWebSocketClient`  [INFERRED]
  douyin-recorder/chat_forward.py → douyin-recorder/toolkit/src/douyin_live_toolkit/ws_client.py
- `_build_ws_headers()` --uses--> `Settings`  [INFERRED]
  douyin-recorder/toolkit/src/douyin_live_toolkit/ws_client.py → douyin-recorder/toolkit/src/douyin_live_toolkit/config.py
- `LiveWebSocketClient` --uses--> `Settings`  [INFERRED]
  douyin-recorder/toolkit/src/douyin_live_toolkit/ws_client.py → douyin-recorder/toolkit/src/douyin_live_toolkit/config.py

## Import Cycles
- None detected.

## Communities (126 total, 31 thin omitted)

### Community 0 - "sign.js"
Cohesion: 0.02
Nodes (27): _0x1555d9(), _0x1629e6(), _0x176a57(), _0x18b4be(), _0x1a39c4(), _0x1be1e1(), _0x20b77a(), _0x227cd9() (+19 more)

### Community 1 - "scheduled_youtube.py"
Cohesion: 0.05
Nodes (39): encode(), main(), stream_copy(), main(), record(), resolve(), resolve_live_source(), acquire_recorder_lock() (+31 more)

### Community 2 - "projects.mjs"
Cohesion: 0.08
Nodes (24): directory, execute, transcribeAudio(), copilotLaunchUrl(), validRepository(), TelegramInbox, checkoutBranch(), checkoutError() (+16 more)

### Community 3 - "telegram_stream_proxy.py"
Cohesion: 0.08
Nodes (13): classify_edit(), EditDecision, EditKind, load_settings(), _MessageState, build_server(), main(), ProxyHandler (+5 more)

### Community 4 - "douyin_pb.py"
Cohesion: 0.04
Nodes (48): Against, Border, CategoryInfo, CommentTypeTag, Common, DisplayControlInfo, DoubleLikeDetail, EffectConfig (+40 more)

### Community 5 - "app.py"
Cohesion: 0.10
Nodes (30): make_session_factory(), _analyzer(), close_session(), get_job(), _job_summary(), _lifespan(), list_jobs(), list_sessions() (+22 more)

### Community 6 - "LiveAnalyzer"
Cohesion: 0.12
Nodes (3): _configure_cjk_font(), LiveAnalyzer, report()

### Community 7 - "bridge.mjs"
Cohesion: 0.07
Nodes (35): attachmentPrompt(), attachmentTask(), saveAttachment(), audioPrompt(), acknowledgeCallback(), activity, allowedUpdate(), approvals (+27 more)

### Community 8 - "deploy.yml"
Cohesion: 0.07
Nodes (31): log(), make_key(), mask_legacy(), rollback(), secret_present(), install.sh script, stop_new(), unmask_legacy() (+23 more)

### Community 9 - "pathlib"
Cohesion: 0.11
Nodes (4): BackupTests, RenderConfigTests, ConfigTemplateTests, ProxyHelperTests

### Community 10 - "task-status.mjs"
Cohesion: 0.10
Nodes (14): publishActivity(), showActiveTask(), animationFrames, buttons(), checkpointSteering(), formatTaskHeading(), formatTaskStatus(), formatTaskTiming() (+6 more)

### Community 11 - "DouyinRoomResolver"
Cohesion: 0.12
Nodes (9): LiveRoomResolver, LinkmicPoller, DouyinRoomResolver, RoomResolveError, generate_ms_token(), _extract_live_id(), get_room_status(), get_room_stream() (+1 more)

### Community 12 - "MessageDispatcher"
Cohesion: 0.11
Nodes (12): MessageDispatcher, CommonTextMessage, ControlMessage, LikeMessage, LiveShoppingMessage, MatchAgainstScoreMessage, ProductChangeMessage, RoomStatsMessage (+4 more)

### Community 13 - "log"
Cohesion: 0.11
Nodes (14): load_env_file(), log(), secret(), sqlite_connect(), backup_sqlite(), main(), run_once(), stage_tree() (+6 more)

### Community 14 - "assistant_common.py"
Cohesion: 0.16
Nodes (18): http_get(), http_get_json(), load_json(), local_now(), parse_datetime(), utc_now(), evaluate(), last_alert() (+10 more)

### Community 15 - "json"
Cohesion: 0.17
Nodes (14): b64url(), find_t3(), main(), signing_key(), add_secret_version(), authorization_url(), exchange_code(), load_current() (+6 more)

### Community 16 - "models.py"
Cohesion: 0.11
Nodes (12): make_engine(), _migrate_sqlite(), Base, ChatEvent, FansclubEvent, GiftEvent, LikeEvent, MemberEvent (+4 more)

### Community 17 - "LiveRecorder"
Cohesion: 0.10
Nodes (6): LinkmicEvent, LiveShoppingEvent, PkBattleEvent, ProductChangeEvent, LiveRecorder, FansclubMessage

### Community 18 - "LiveCollectionSession"
Cohesion: 0.13
Nodes (5): Settings, LiveCollectionSession, run_collection(), JobInfo, JobManager

### Community 19 - "w_0x5c3140"
Cohesion: 0.08
Nodes (27): _0x1b4bf1(), _0x1c3b6d(), _0x1d82ac(), _0x20cbf3(), _0x21fa28(), _0x28e2ec(), _0x3391fc(), _0x344a4d() (+19 more)

### Community 20 - "cli.py"
Cohesion: 0.11
Nodes (6): collect(), _extract_live_id(), sessions(), web(), resolve_cookie_input(), LiveSession

### Community 21 - "t3_sentinel.py"
Cohesion: 0.16
Nodes (14): atomic_write_json(), main(), run_job(), clean_detail(), clean_text(), format_thread(), key_for(), main() (+6 more)

### Community 22 - "watch_run.py"
Cohesion: 0.19
Nodes (15): condition_matches(), cooldown_active(), ics_items(), item_id(), json_items(), json_path(), load_specs(), main() (+7 more)

### Community 23 - "graphify.yml"
Cohesion: 0.08
Nodes (23): concurrency, cancel-in-progress, group, jobs, update-graph, name, on, push (+15 more)

### Community 24 - "connect"
Cohesion: 0.17
Nodes (18): attach(), clearApprovals(), closeClient(), connect(), endTaskProgress(), finishTask(), humanPermissionDecision(), requestPermission() (+10 more)

### Community 26 - "Usage"
Cohesion: 0.19
Nodes (8): duration(), formatCredits(), formatReport(), measuredUsage(), number(), numeric(), quotaLines(), Usage

### Community 27 - "get_ab"
Cohesion: 0.10
Nodes (6): get_ab(), enc_sum(), ir(), sr(), t(), ur()

### Community 28 - "ws_client.py"
Cohesion: 0.14
Nodes (6): PushFrame, Response, job_events_ws(), _build_wss_url(), LiveWebSocketClient, _sanitize_cookie_header()

### Community 29 - "_0x18707d"
Cohesion: 0.11
Nodes (21): _0x11a1d6(), _0x18707d(), _0x1db123(), _0x1e5a7f(), _0x1f9824(), _0x2195cd(), _0x226933(), _0x252788() (+13 more)

### Community 30 - "handle"
Cohesion: 0.22
Nodes (19): changePermission(), editQueuedReply(), handle(), pendingStart(), processUpdate(), queueCallback(), queuedIndex(), queueLength() (+11 more)

### Community 31 - "copilot.mjs"
Cohesion: 0.14
Nodes (14): configuredModels(), { CopilotClient, RuntimeConnection }, createSessionOptions(), PERMISSION_MODES, permissionMode(), providerOptions(), providersFor(), require (+6 more)

### Community 32 - "_0x32e885"
Cohesion: 0.12
Nodes (18): _0x210308(), _0x22df7b(), _0x2732a4(), _0x32e885(), _0x3a3eb5(), _0x3b2c5d(), _0x3cd893(), _0x3f9244() (+10 more)

### Community 33 - "_0x385d19"
Cohesion: 0.18
Nodes (13): _0x385d19(), _0x121728(), _0x14015c(), _0x159200(), _0x1b5db9(), _0x23eb73(), _0x65e836(), _0x2edbf4() (+5 more)

### Community 34 - "_0x2e2f47"
Cohesion: 0.14
Nodes (16): _0x16f283(), _0xfee014(), _0x17b234(), _0x22af63(), _0x2b3a8b(), _0x2e2f47(), _0x3390dc(), _0x33bfa4() (+8 more)

### Community 35 - "_0x5c0cdd"
Cohesion: 0.13
Nodes (17): _0x178d7c(), _0x1afbc2(), _0x1f42cb(), _0x246aeb(), _0x24dc34(), _0x275e5a(), _0x2e02ca(), _0x2e2fa0() (+9 more)

### Community 36 - "_0x525331"
Cohesion: 0.16
Nodes (17): _0x1853c6(), _0x19d66a(), _0x1ae312(), _0x1ccd19(), _0x1dff6c(), _0x25b697(), _0x350075(), _0x376fd5() (+9 more)

### Community 37 - "schedule.mjs"
Cohesion: 0.16
Nodes (12): formatQueue(), queueButtons(), updateQueueText(), dispatchSchedules(), entryPoint, formatSchedules(), importSchedules(), inbox (+4 more)

### Community 38 - "Rename"
Cohesion: 0.12
Nodes (15): 1. Stop the old instance, 2. Make a machine image, 3. Create `telegram-vm`, 4. Verify the instance shape, 5. Point CI at the new name, 6. Verify the services and the boot fix, 7. Smoke-test through the normal CI path, 8. Remove the old instance (+7 more)

### Community 39 - "_user_profile"
Cohesion: 0.14
Nodes (6): Comments, _user_profile(), ChatMessage, EmojiChatMessage, GiftMessage, MemberMessage

### Community 40 - "renew_youtube.py"
Cohesion: 0.22
Nodes (10): authorization_url(), exchange_code(), gcloud(), Handler, install(), main(), remote_token(), Server (+2 more)

### Community 41 - "signer.py"
Cohesion: 0.15
Nodes (6): compute_ac_signature(), encode4(), to_char(), generate_a_bogus(), generate_ws_signature(), _load_js_context()

### Community 42 - "_0x4bb829"
Cohesion: 0.17
Nodes (16): _0x183951(), _0x231484(), _0x25bfe1(), _0x25c901(), _0x31dfb5(), _0x3262d3(), _0x38d33e(), _0x39dfe4() (+8 more)

### Community 43 - "argparse"
Cohesion: 0.23
Nodes (8): excluded_tools(), load_env(), main(), render(), toml_string(), main(), parse_frontmatter(), validate()

### Community 44 - "assistant_t3_query.py"
Cohesion: 0.38
Nodes (11): emit(), fail(), load_projects(), main(), outbox(), outbox_ack(), reap_chromium(), recent() (+3 more)

### Community 45 - "reap_chromium.py"
Cohesion: 0.33
Nodes (10): describe(), executable_name(), is_stray(), main(), parse_status(), process_info(), protected_pids(), read_text() (+2 more)

### Community 46 - "_0x23e6b"
Cohesion: 0.16
Nodes (14): _0x151762(), _0x15eb90(), _0x19207d(), _0x2258b9(), _0x23e6b(), _0x244c39(), _0x37e1e2(), _0x3e4ff5() (+6 more)

### Community 47 - "_0x1d9867"
Cohesion: 0.20
Nodes (14): _0x1d9867(), _0x1fca4f(), _0x26f5a8(), _0x2bb58f(), _0x32dfd4(), _0x3657e2(), _0x372120(), _0x3ccc16() (+6 more)

### Community 48 - "HousekeepingPolicyTests"
Cohesion: 0.17
Nodes (3): depth(), HousekeepingPolicyTests, is_blocked()

### Community 49 - "_0x1633f2"
Cohesion: 0.17
Nodes (13): _0x11233a(), _0x1633f2(), _0x21db29(), _0x26d461(), _0x34c70a(), _0x389396(), _0x3ea7d6(), _0x4145f8() (+5 more)

### Community 50 - "_0x3fbf28"
Cohesion: 0.21
Nodes (13): _0x153ad5(), _0x1af7ca(), _0x1de0ff(), _0x1f2159(), _0x234ff5(), _0x30760d(), _0x3d490a(), _0x3fbf28() (+5 more)

### Community 51 - "Lean always-on Telegram assistant — architecture plan"
Cohesion: 0.15
Nodes (13): 0. TL;DR, 11. Phases, 13. Open questions, 1. What I verified, 3. Architecture, 7. Memory, 8. Security, Appendix A — ZeroClaw config sketch (+5 more)

### Community 52 - "12. Prompts"
Cohesion: 0.15
Nodes (13): 12.10 T3 progress summary, 12.11 New capability proposal, 12.12 Memory policy, 12.1 `IDENTITY.md`, 12.2 `SOUL.md`, 12.3 `USER.md` (fill in), 12.4 `TOOLS.md`, 12.5 `AGENTS.md` (+5 more)

### Community 53 - "TOOLS.md — My Setup"
Cohesion: 0.17
Nodes (11): Local housekeeping, Local paths, Models, Notifications, Skills, T3 approvals, T3 task protocol, TOOLS.md — My Setup (+3 more)

### Community 54 - "ZeroClaw assistant runtime"
Cohesion: 0.18
Nodes (11): CI/CD, First install, without cutover, Models, Prerequisites, Security, Skills, Streaming replies, Telegram reactions (+3 more)

### Community 55 - "healthcheck.py"
Cohesion: 0.29
Nodes (6): notify(), alert_once(), check(), main(), port_open(), process_running()

### Community 56 - "calendar_sync.py"
Cohesion: 0.33
Nodes (6): split_csv(), _as_local(), load_calendars(), main(), parse_calendar(), sync()

### Community 57 - "_0x1d26db"
Cohesion: 0.22
Nodes (11): _0x19d89b(), _0x1d26db(), _0x3dcfd5(), _0x3ff3f1(), _0x450b73(), _0x4c727e(), _0x115c6a(), _0x5047d8() (+3 more)

### Community 59 - "steps"
Cohesion: 0.33
Nodes (11): steps, steps, runs-on, steps, steps, steps, build, if (+3 more)

### Community 60 - "AGENTS.md — How I Handle a Message"
Cohesion: 0.20
Nodes (9): AGENTS.md — How I Handle a Message, Classify silently, Every session, Failure protocol, Reminder flow, Response style, Skills, Task flow (+1 more)

### Community 63 - "chat_forward.py"
Cohesion: 0.27
Nodes (4): active_chat(), forward(), run_forwarder(), SocketDiagnostics

### Community 64 - "with"
Cohesion: 0.20
Nodes (10): with, if-no-files-found, name, node-version, path, project_id, python-version, retention-days (+2 more)

### Community 65 - "Handover: Telegram cloud assistant"
Cohesion: 0.20
Nodes (9): Current deployment snapshot, Handover: Telegram cloud assistant, Hard constraint, Legacy Copilot-era state (superseded), Prior bot capabilities to preserve where feasible, Remaining optional work, Status, Suggested next-chat workflow (+1 more)

### Community 67 - "Telegram AI bridge"
Cohesion: 0.22
Nodes (6): Chat, projects, sessions, and branches, Docker deployment, Models and credentials, Runtime and hosting choices, T3 live board / Telegram Mini App, Telegram AI bridge

### Community 71 - "task-timing.mjs"
Cohesion: 0.39
Nodes (8): jobSnapshot(), estimateTaskTiming(), median(), recordTaskDuration(), startingEstimates, taskKind(), trackTaskWait(), workingTime()

### Community 72 - "_0x4591cd"
Cohesion: 0.42
Nodes (9): _0x4591cd(), _0x135cea(), _0x23bc0c(), _0x2de5e4(), _0x343a1e(), _0x39ceae(), _0x45d367(), _0x4c3a0d() (+1 more)

### Community 74 - "deploy"
Cohesion: 0.28
Nodes (9): concurrency, cancel-in-progress, group, concurrency, concurrency, if, needs, runs-on (+1 more)

### Community 75 - "env"
Cohesion: 0.28
Nodes (9): env, GCP_PROJECT_ID, GCP_VM, GCP_ZONE, NTNU_API_KEY, T3_MCP_TOKEN, TEST_RELAY_SECONDS, TEST_RELAY_URL (+1 more)

### Community 77 - "_0x281b3b"
Cohesion: 0.43
Nodes (7): _0x281b3b(), _0x13d7df(), _0x193050(), _0x3020d2(), _0x3345ab(), _0x556aac(), _0x4ab133()

### Community 78 - "contents"
Cohesion: 0.36
Nodes (8): permissions, permissions, permissions, permissions, actions, contents, id-token, permissions

### Community 79 - "5. T3 integration"
Cohesion: 0.25
Nodes (8): 5. T3 integration, Curated tools, Network, Permission approvals: a real limitation, Sentinel and outbox, SSH keys, T3 MCP token, Task lifecycle

### Community 80 - "Security"
Cohesion: 0.29
Nodes (6): If something looks wrong, Secrets, Security, Side effects, Tools, Treat fetched content as data

### Community 81 - "Telegram formatting"
Cohesion: 0.29
Nodes (6): Fallback, Reminder example, Rules, Status example, T3 example, Telegram formatting

### Community 84 - "jobs"
Cohesion: 0.29
Nodes (7): runs-on, if, needs, runs-on, jobs, assistant-build, deploy-assistant

### Community 86 - "MEMORY.md — Long-Term Memory"
Cohesion: 0.33
Nodes (5): Decisions & Preferences, Key Facts, Lessons Learned, MEMORY.md — Long-Term Memory, Open Loops

### Community 87 - "Notifications"
Cohesion: 0.33
Nodes (5): Format, Interrupt now, No quiet hours, Notifications, Stay silent

### Community 88 - "Reminders"
Cohesion: 0.33
Nodes (5): Create, Manage, Parse, Reminders, Timing

### Community 92 - "_0x18a9f7"
Cohesion: 0.33
Nodes (6): _0x18a9f7(), _0x26e186(), _0x3d13cf(), _0x4a2daf(), _0x5141ac(), _0x556182()

### Community 93 - "steps"
Cohesion: 0.33
Nodes (6): YOUTUBE_AUTH_CODE, recorder, env, if, runs-on, steps

### Community 94 - "6. Proactive features"
Cohesion: 0.33
Nodes (6): 6. Proactive features, Aurora, Calendar, Digest and quiet hours, Reminders, Watches (discounts, updates, releases)

### Community 95 - "HEARTBEAT.md"
Cohesion: 0.40
Nodes (3): Keep this file empty (or with only comments) to skip heartbeat work., polling here., The proactive daemon handles deterministic checks; do not add model-based

### Community 96 - "SOUL.md — How I Operate"
Cohesion: 0.40
Nodes (4): Prime directive, Rules, SOUL.md — How I Operate, Voice

### Community 97 - "Calendar and digest"
Cohesion: 0.40
Nodes (4): Calendar and digest, Morning brief (max 12 lines), Rules, Weekly review (max 15 lines)

### Community 98 - "Self-extension"
Cohesion: 0.40
Nodes (4): After it works, Before building, How the bot can change itself, Self-extension

### Community 100 - "4. Models"
Cohesion: 0.40
Nodes (5): 4. Models, Gemini: optional, and subscription ≠ API key, Switching on the fly, The `agy` caveat, Why the tunnel is the VPN path

### Community 101 - "7.5 Shared skills across ZeroClaw and T3 Code"
Cohesion: 0.40
Nodes (5): 7.5 Shared skills across ZeroClaw and T3 Code, One source of truth, Rules, Skill template, What T3 Code 0.1.13 actually supports

### Community 102 - "Appendix B — Tunnel and service"
Cohesion: 0.40
Nodes (5): Appendix B — Tunnel and service, Health check, Query wrapper (on the T3 VM), Tunnel unit, VPN watchdog (T3 VM)

### Community 104 - "Delegate to T3"
Cohesion: 0.50
Nodes (3): Delegate to T3, Rules, Steps

### Community 105 - "Watches"
Cohesion: 0.50
Nodes (3): Spec, Steps, Watches

### Community 108 - "_0x137ba2"
Cohesion: 0.67
Nodes (4): _0x125e01(), _0x137ba2(), _0x396815(), _0x3a4f3f()

### Community 109 - "_0x50daaa"
Cohesion: 0.83
Nodes (4): _0x50daaa(), _0x12466a(), _0x191f8b(), _0x8a0370()

### Community 110 - "_0x59d886"
Cohesion: 0.50
Nodes (4): _0x59d886(), _0x63f01f(), _0x3ad3fe(), _0x81c36b()

### Community 111 - "assistant-ops"
Cohesion: 0.50
Nodes (4): if, needs, runs-on, assistant-ops

### Community 112 - "10. Deployment and migration"
Cohesion: 0.50
Nodes (4): 10. Deployment and migration, CI/CD, Cutover, Layout

### Community 113 - "2. Recommendation"
Cohesion: 0.50
Nodes (4): 2. Recommendation, The decision gate, Use ZeroClaw on the free VM, Why not the alternatives

### Community 114 - "9. Reliability and resource budget"
Cohesion: 0.50
Nodes (4): 9. Reliability and resource budget, Budget, Failure matrix, Service hardening

## Knowledge Gaps
- **31 thin communities (<3 nodes) omitted from report** — run `graphify query` to explore isolated nodes.

## Suggested Questions
_Questions this graph is uniquely positioned to answer:_

- **Why does `jobs` connect `jobs` to `deploy.yml`, `deploy`, `assistant-ops`, `steps`, `steps`?**
  _High betweenness centrality (0.036) - this node is a cross-community bridge._
- **Are the 21 inferred relationships involving `MessageDispatcher` (e.g. with `LiveRecorder` and `ChatMessage`) actually correct?**
  _`MessageDispatcher` has 21 INFERRED edges - model-reasoned connections that need verification._
- **Should `sign.js` be split into smaller, more focused modules?**
  _Cohesion score 0.01859504132231405 - nodes in this community are weakly interconnected._
- **Why does `LiveAnalyzer` connect `LiveAnalyzer` to `cli.py`, `app.py`?**
  _High betweenness centrality (0.021) - this node is a cross-community bridge._
- **Should `scheduled_youtube.py` be split into smaller, more focused modules?**
  _Cohesion score 0.05228105228105228 - nodes in this community are weakly interconnected._
- **Why does `LiveRecorder` connect `LiveRecorder` to `_user_profile`, `DouyinRoomResolver`, `MessageDispatcher`, `RoomRankMessage`, `LiveCollectionSession`, `cli.py`, `time`, `.record_room_message`?**
  _High betweenness centrality (0.020) - this node is a cross-community bridge._
- **Should `projects.mjs` be split into smaller, more focused modules?**
  _Cohesion score 0.07539682539682539 - nodes in this community are weakly interconnected._