# 看板与领队技能之间的数据格式约定

约定版本：1（2026-11-12，#602）

看板显示的内容大多读自领队技能（源在本仓库的 `skills/lead/`，装在 `~/.claude/skills/lead/`）写出的文件，反过来，看板也往领队窗格里发话。这份约定逐项写明两边交换的东西：谁写、谁读、在哪、每个字段的名字、类型、是否必填、允许的取值，以及看板在缺失或不认识时怎么办。每个字段都标了看板代码里读它的位置（`文件:行`）。

机器可读的部分在 `docs/contract/schemas/`：`manifest.json` 列出全部 12 项，每项一份 JSON Schema。schema 只用标准库就能校验的一小套关键字，校验器是 `tools/contract_check.py`。

已有的两份细则仍然有效，这里不重抄，只列字段和代码位置：[`docs/lead-questions-file.md`](../lead-questions-file.md)、[`docs/lead-requests-file.md`](../lead-requests-file.md)。领队回复正文里的答题卡写法见 [`docs/lead-reply-format.md`](../lead-reply-format.md)，那是自由文本，由 `tests/test_lead_reply_format.py` 守着，不在本约定的 schema 里。

## 怎么读这份约定

**两档问题。** schema 里每条规则属于两档之一：

- `error`：看板读不懂、会显示错或会出错。领队写的文件必须满足。
- `warn`：不合约定，但看板按下面写的办法降级，照常显示。schema 里用 `"x-severity": "warn"` 标出。

**版本。** 约定版本是 `manifest.json` 的 `contract_version`，每份 schema 的 `x-contract-version` 和它一致。只加可选字段、只加 `warn` 档的规则，不升版本；改字段的意思、加 `error` 档的必填项、删字段，升版本，两边同时改。`questions.json` 和 `requests.json` 自己的 `version` 字段（现在都是 1）是那两个文件的格式版本，看板不认识就当读不懂，和约定版本分开算。

**不认识的字段一律忽略。** 所有 JSON 文件都是这样，以后加字段不用升版本。

**只读。** 看板从不写领队技能的任何文件；`tools/contract_check.py` 也只读。

## 协作目录在哪

| 项 | 内容 | 看板读取位置 |
|---|---|---|
| 目录 | 项目主检出下的 `.claude/coord/` 或 `.scratch/coord/`，两个都认 | `watcher.py:28` |
| 主检出 | 窗格工作目录所属 git 仓库的 common dir 的上一级（worktree 也归到主检出） | `watcher.py:470` |
| 两个目录都有同一个文件 | `questions.json`、`requests.json`、`seat.json`、`HANDOFF.md` 取修改时间新的那个；`watch.json` 取 `updated_at` 字符串大的那个；`relay-*.json` 两个目录都读 | `jobs/lead_reads.py:213`、`watcher.py:622`、`watcher.py:63` |
| 目录记忆 | 位置存进看板状态文件的 `coord_dirs`，重启后先用存着的 | `jobs/poll.py:229` |

## questions.json

领队问 Owner 的题。领队写（先写临时文件再改名），看板只读。schema：`questions.schema.json`。细则见 `docs/lead-questions-file.md`。

| 字段 | 类型 | 必填 | 取值 | 缺失或不认识时 | 读取位置 |
|---|---|---|---|---|---|
| `version` | 整数 | 是 | `1` | 整个文件读不懂，退回从回复认题，项目上写明原因 | `lead_questions.py:134` |
| `updated_at` | 字符串 | 否（warn） | 带时区的 ISO 8601 | 显示为空 | `lead_questions.py:156` |
| `lead.pane` | 字符串 | 否（warn） | 写文件的领队所在窗格 | 不等于现任领队的窗格（含缺失）时，不用这份文件出卡 | `lead_questions.py:155` |
| `lead.name` | 字符串 | 否 | 只用来显示 | 忽略 | `lead_questions.py:155` |
| `questions` | 列表 | 是 | | 读不懂 | `lead_questions.py:142` |
| `questions[].id` | 非空字符串 | 是 | 项目内唯一，例如 `Q5` | 缺失或重复：读不懂 | `lead_questions.py:167`、`lead_questions.py:150` |
| `questions[].title` | 非空字符串 | 是 | 一句纯文字 | 读不懂 | `lead_questions.py:168` |
| `questions[].header` | 字符串或 null | 否 | 卡顶的题头标签，不超过 12 个字 | 缺省或空串不出标签；超过 12 个字：读不懂 | `lead_questions.py:243`、`lead_questions.py:297` |
| `questions[].body` | 字符串或 null | 否 | markdown | 当空串 | `lead_questions.py:176` |
| `questions[].reply` | 字符串 | 是 | `choice`、`text`、`fixed` | 读不懂 | `lead_questions.py:169` |
| `questions[].options[]` | 列表 | `choice` 至少 2 项，`fixed` 正好 1 项，`text` 为空 | | 数量不对：读不懂 | `lead_questions.py:178` |
| `options[].key` | 非空字符串 | 是 | 题内唯一 | 读不懂 | `lead_questions.py:215` |
| `options[].label` | 非空字符串 | 是 | 按钮上的字 | 读不懂 | `lead_questions.py:216` |
| `options[].detail` | 字符串或 null | 否 | markdown | 当空串 | `lead_questions.py:223` |
| `questions[].recommended` | 字符串或 null | 否 | 某个 `options[].key` | 不是选项：读不懂 | `lead_questions.py:187` |
| `questions[].reason` | 字符串或 null | 否 | markdown | 当空串 | `lead_questions.py:177` |
| `questions[].asked_at` | 字符串 | 否（warn） | 带时区的 ISO 8601 | 不是字符串时当没写 | `lead_questions.py:191` |
| `questions[].status` | 字符串 | 是 | `open`、`answered`、`withdrawn` | 读不懂 | `lead_questions.py:172` |
| `questions[].answer` | 字符串或 null | 否（warn） | `answered` 时是 Owner 的原话 | 不是字符串时不用来对账 | `jobs/lead_reads.py:52` |
| `questions[].answered_at` | 字符串或 null | 否（warn） | ISO 8601 | 看板不读 | |

只有 `status: open` 的题出卡（`lead_questions.py:123`）。整个文件要么全部通过，要么全部不通过。

一道 open 的题在看板上只有三种状态（#692），各处（左栏、首页、待你决定、工作台、手机）读同一个判断（`board.owner_turn`）：

1. 待你回答：计数，出红卡。
2. 已回答，待领队确认：Owner 回过，领队之后还没有新发言。不计数，卡收成灰色。
3. 结束：领队把 `status` 改成 `answered` 或 `withdrawn`，卡消失。

从 2 回到 1 有两种情况：领队改写了题（#595，指纹变了），或者 Owner 回的不是答案、领队之后又发过言而题仍是 open（#692）。「不是答案」按规则判断，不靠模型：选了某个选项、只回 ok 类的词、文字正好是某个选项（key、「选 key」、label 或选项发出的那句）、`text` 类的题，都算答案；别的（例如反过来交办一件事）不算。回到 1 的卡带 `reasked: true`、`reasked_reason`（`rewritten` 或 `lead_spoke`）、`previous_answer`、`previous_answer_at`。领队要 Owner 只回「好」时，写成选项或 `fixed` 题，Owner 点了就停在 2，直到领队把题关掉。

## requests.json

Owner 交代领队的事。领队写，看板只读。schema：`requests.schema.json`。细则见 `docs/lead-requests-file.md`。

| 字段 | 类型 | 必填 | 取值 | 缺失或不认识时 | 读取位置 |
|---|---|---|---|---|---|
| `version` | 整数 | 是 | `1` | 整个文件读不懂；读懂过的显示上一份并写明从何时起读不懂 | `lead_requests.py:21` |
| `updated_at`、`lead.pane`、`lead.name` | 同 questions.json | 否（warn） | | 同 questions.json | `lead_requests.py:110` |
| `requests` | 列表 | 是 | | 读不懂 | `lead_requests.py:97` |
| `requests[].id` | 非空字符串 | 是 | 项目内唯一，例如 `R5` | 缺失或重复：读不懂 | `lead_requests.py:122`、`lead_requests.py:105` |
| `requests[].origin` | 字符串 | 否（缺省为 `owner`） | `origin` 为 `owner`（Owner 交代）或 `lead`（领队发现） | 不是允许值：读不懂 | `lead_requests.py:183`、`lead_requests.py:23` |
| `requests[].said` | 非空字符串 | 是 | Owner 原话 | 读不懂 | `lead_requests.py:123` |
| `requests[].said_at` | 非空字符串 | 是 | 带时区的 ISO 8601（格式 warn） | 读不懂 | `lead_requests.py:124` |
| `requests[].state` | 字符串 | 是 | `done`、`doing`、`queued`、`waiting_owner`、`unplanned`、`declined`、`handed_off` | 读不懂 | `lead_requests.py:125`、`lead_requests.py:22` |
| `requests[].handed_to` | 字符串或 null | `handed_off` 必填非空 | 转给哪个项目（项目名） | 缺失、空白或不是字符串：读不懂 | `lead_requests.py:192` |
| `requests[].did`、`result` | 字符串或 null | 否 | | 当空串；不是字符串：读不懂 | `lead_requests.py:130`、`lead_requests.py:131` |
| `requests[].reason` | 字符串或 null | `unplanned`、`declined` 必填非空 | | 读不懂 | `lead_requests.py:132`、`lead_requests.py:25` |
| `requests[].issues` | 正整数列表或 null | 否 | 本仓库单号 | 不是正整数：读不懂 | `lead_requests.py:136` |
| `requests[].waiting_on` | 对象或 null | `queued` 要 `{"issue": 正整数}`，`waiting_owner` 要 `{"question": 非空字符串}` | | 读不懂 | `lead_requests.py:247` |
| `requests[].updated_at` | 字符串或 null | 否（warn） | ISO 8601 | 不是字符串：这一条标 `field_error` | `lead_requests.py:173` |
| `requests[].title`、`now`、`next` | 字符串或 null | 否（warn） | 去掉首尾空白后最多 24、60、40 字 | 超长或不是字符串：这一条的该项当没写，标 `field_error`，别的条目照常 | `lead_requests.py:162`、`lead_requests.py:27` |
| `requests[].taken_from` | 对象或 null | 否（warn） | `{"project": 非空字符串, "id": 非空字符串}` | 格式不对：这一条的该项当没写（置 `null`），标 `field_error`，别的条目照常 | `lead_requests.py:205` |

## relay-&lt;N&gt;.json

一张单的接力记录，`N` 是单号。领队技能的接力进程写，看板只读。schema：`relay.schema.json`。真实记录里还有 `pr`、`head`、`round`、`launch_args` 等二十多个字段，看板都不读。

| 字段 | 类型 | 必填 | 取值 | 缺失或不认识时 | 读取位置 |
|---|---|---|---|---|---|
| 文件名 | | 是 | `relay-<数字>.json`，数字就是单号 | 不符合：跳过 | `watcher.py:32` |
| 整个文件 | 对象 | 是 | | 不是对象或不是合法 JSON：跳过 | `watcher.py:63` |
| `step` | 字符串 | 是 | 见下表；不认识的值 warn | 不认识：显示「接力 · 在跑」，「你交代的事」里显示「有人在做」。**不是字符串：同不认识** | `watcher.py:70`、`domain/relays.py:10`、`domain/relays.py:17` |
| `pid` | 正整数 | 是 | 接力进程号 | 缺失或不是整数：当接力没在跑；单还开着就报「接力停了」 | `watcher.py:570`、`collect/relays.py:17` |
| `workers` | 对象 | 否（warn） | 角色 → 工人名字符串，或 `{"pane", "name", ...}` | 缺失：窗格对应的单改从窗格名、分支名认。**`pane`、`name` 不是字符串：这一项跳过** | `watcher.py:164`、`watcher.py:154`、`watcher.py:175` |
| `stage_times.first_implement_dispatched_at` | 字符串 | 否（warn） | 带时区的 ISO 8601 | 缺失或读不懂：依次改用 `stage_times.events` 里最早一条的时间、`dispatched_at` 里最早的时间，都没有才用文件修改时间（#605 起） | `watcher.py:84`、`watcher.py:111` |
| `stage_times.merged_at` | 字符串 | `step` 为 `merged` 时（warn） | 带时区的 ISO 8601 | 缺失：合并时间改用文件修改时间 | `watcher.py:114` |
| `stage_times.wakes` | 列表 | 否 | 每次叫醒领队一项 `{"woken_at", "resumed_at", "reason"}`；看板只读**最后一项**（#626） | 缺失、不是列表、最后一项不是对象：当没叫醒过；三个字段不是字符串的当缺失 | `watcher.py:118` |
| `stage_times.wakes[-1].reason` | 字符串 | 否 | 叫醒原因，见下面第二张表；不认识的值 warn | 不认识：按「其余原因」照常提醒，消息里写「唤醒原因 <reason>」 | `domain/relays.py:45`、`lead_health.py:81` |
| `stage_times.wakes[-1].woken_at` | 字符串 | 否 | 带时区的 ISO 8601 | 「同一次停下」按它认，同一个值只提醒一次；缺失：改按接力进程号认 | `domain/relays.py:45`、`auto_notify.py:335` |
| `stage_times.wakes[-1].resumed_at` | 字符串或 null | 否 | 领队恢复接力的时间 | 有值：这次叫醒已经结束，不再按它的原因分流 | `domain/relays.py:45` |
| `stage_times.events[].detail` | 字符串 | 否 | `event` 为 `wake` 的最后一条的说明，例如 `PR #610` | 只用来写人话（前 40 字）和找 PR 号，不作判断依据 | `watcher.py:118`、`domain/relays.py:45` |
| `capacity_wait` | 对象 | 否（类型 warn） | 接力在排队等全机工人上限空出位置，`{"role", "since", "detail"}`；派出后删掉 | 有这个键且不为空：工单显示「排队中」（灰，在「没人在做」下），不算接力停了、不提醒 | `watcher.py:137`、`domain/relays.py:54` |

`step` 的取值和看板显示的话（`domain/relays.py:10`、`domain/relays.py:17`）：

| `step` | 工单进度里 | 「你交代的事」里 |
|---|---|---|
| `waiting_test_writer`、`waiting_implementer`、`waiting_fixer` | 在等写测试的人／实现的人／修改的人交活 | 有人在做 |
| `implementer_done`、`waiting_review` | 在等评审 | 做完了，在等评审 |
| `reviewed`、`merging` | 评审过了，在等测试跑完再合并 | 评审过了，在等检查跑完合并 |
| `waiting_main_red` | 在等主干的测试转绿再合并 | 主干的检查没过，等它恢复再合并 |
| `waiting_fix` | 在等修复单合入（`waiting_fix: {issue, since}` 记单号和起始时间） | 在等修复单合入 |
| `waiting_merge_main` | 在等把主干的新改动合进来 | 在等把主干的新改动合进来 |
| `post_merge_check` | 已合并，在等主干的测试结果 | 已合并，在等主干的检查结果 |
| `merged` | 记录不再算在途（`watcher.py:70`） | |
| `woken` | 接力叫醒领队后退出；领队在工作时不算「接力停了」（`domain/relays.py:54`） | |

接力已不在、单还开着时，看板按最后一次叫醒的 `reason` 分流（#626，`domain/relays.py:38`、`auto_notify.py:335`）：

| `reason` | 看板怎么做 | 自动消息里的话 |
|---|---|---|
| `awaiting-approval` | 不算接力停了、不提醒；工单进度里列在「待你决定」，状态写「待你批准」 | 不发 |
| `checks-failed` | 这张单的 PR 检查正在跑：不算停了、不提醒；跑完仍未通过再提醒一次。叫醒后 6 分钟内不提醒，等 GitHub 读到领队重跑的检查 | 检查未通过；重跑后再提醒时写「检查重跑后仍未通过」 |
| 任何原因，这张单有工人正在工作 | 不算停了、不提醒 | 不发 |
| 记录带 `capacity_wait` | 不算停了、不提醒；工单显示「排队中」 | 不发 |
| `blocked`、`error`、`worker-error` | 照常提醒，同一次停下只提醒一次 | 工人报告被卡住／接力出错／工人报错，后接 `detail` 前 40 字 |
| 其余认识的原因（`checks-pending`、`busy`、`conflict`、`main-red`、`main-red-waiting`、`merge-failed`、`review-failed`、`sha-mismatch`、`stalled`、`timeout`、`loop`、`exhausted`、`no-start`、`no-pr`、`format-unrecognized`、`github-rate-limit`、`mergeable-unknown`） | 照常提醒，同一次停下只提醒一次 | 每个原因一句，见 `lead_health.py:81` |
| 不认识的原因 | 同上 | 唤醒原因 <reason>：<detail 前 40 字> |
| 没有叫醒记录（进程自己退出） | 同上，按接力进程号认「同一次」 | 只写单号 |

## seat.json

领队的座位：现在是哪个窗格、哪个会话在当领队。领队写，看板只读。schema：`seat.schema.json`。

| 字段 | 类型 | 必填 | 取值 | 缺失或不认识时 | 读取位置 |
|---|---|---|---|---|---|
| 整个文件 | 对象 | 是 | | 读不了、不是 JSON、不是对象：座位 `unreadable`，领队健康里写明原因 | `lead_health.py:37` |
| `pane_id` | 非空字符串 | 是 | Herdr 窗格号，例如 `wP:pM4` | 座位 `unreadable`（「没有 pane_id」） | `lead_health.py:47` |
| `agent_session` | 字符串，或 `{"value": 字符串}` | 否（warn） | 领队会话号 | 缺失或别的形状：座位 `unknown`，不报问题 | `lead_health.py:24`、`lead_health.py:61` |
| `workspace_id` | 字符串 | 否 | | 看板不读 | |
| `claimed_at` | 字符串 | 否（warn） | 带时区的 ISO 8601 | 缺失或不是合法的 ISO 时间：新领队刚认领换班提示不触发 | `lead_health.py:52` |

文件不存在：座位 `missing`，报「座位文件 seat.json 不存在」（`lead_health.py:17`）。

### 领队名字丢失时的席位认领（#716）

领队进程重启后会话名字变成 `null` / 空时，若工作区内没有任何名字以 `lead-` 开头的在场会话，看板用 `seat.json` 兜底认领队：
- 当 `seat.json` 记录的 `pane_id` 和 `agent_session` 与一个在场会话两项都一致时，把这个会话认作领队；
- 只对上窗格号或只对上会话号均不认；
- 这样认出的领队在领队状况（`lead.health`）中附带一条提示：`notice = "领队会话的名字丢了，按席位记录认出"`，该提示不计入异常（不进入 `problems`）；领队名字恢复后提示消失；
- 发消息（`/api/compose/hold`、`_deliver_held`）、答题（`answer_dialog`）与自动通知（`receiver_of`）共用看板的认定结果。

## watch.json

看守程序（`lead/scripts/watch.py`）每轮扫描后写的记录。看板只读。schema：`watch.schema.json`，整份都是 warn 档：看守在不在跑由进程表决定，这个文件只补充最近一次扫描的时间和报过的问题。

| 字段 | 类型 | 必填 | 取值 | 缺失或不认识时 | 读取位置 |
|---|---|---|---|---|---|
| 整个文件 | 对象 | | | 不是对象：当没有这个文件 | `watcher.py:619` |
| `updated_at` | 字符串 | 是（warn） | 带时区的 ISO 8601 | 不是字符串：最近扫描时间显示为空，看守没在跑时不会判成「两轮之间」或「报了问题」 | `domain/anomalies.py:100` |
| `reported` | 对象，值为字符串 | 否 | 键是看守自己的编号（如 `relay-12::unhandled_wake`），值是给人看的一句话 | 不是对象：当没报过问题 | `domain/anomalies.py:100` |
| `workers` | 对象 | 否 | | 看板不读 | |

看守进程本身：看板在进程表里找命令行含 `lead/scripts/watch.py` 且带 `--coord-dir <目录>` 的进程（`watcher.py:30`、`watcher.py:31`），目录等于项目的协作目录才算这个项目的看守（`watcher.py:608`）。停了但 30 分钟内的扫描报过问题，算「报了问题」（`domain/anomalies.py:100`）。

## HANDOFF.md

领队的交接文件。看板取修改时间，再从正文里找出写到的单号 `#<n>`，别的内容不读（`lead_health.read_handoff`、`server.py` 的 `_seat_and_handoff_of`）。schema：`handoff.schema.json`（只要求是 UTF-8 文本）。

- 修改时间之后有接力派出或合并：领队在岗时不报异常（#718）。仅在交接进行中（席位已被接管或新领队刚接手）才出提示「交接文件早于最近的派单／合并，接班前请更新」（<!-- copy-ok: 原文提示词 -->）。派出、合并时间来自 relay 记录的 `stage_times`。
- 派出时间晚于文件、但文件正文已经写到这张单（`#<单号>`）的，不算「之后又派出」：领队常常先写交接、紧接着派出（#647）。合并不看正文，文件之后合并的一律算。
- 读不了：报「HANDOFF.md 读不了」。不存在：不报问题。

## decisions.md

领队记下的决定，由领队自己查阅。看板不读这个文件（#2012 起）；格式只约定为文本，schema：`decisions.schema.json`。

## roles.json

领队技能的角色表。看板只用每个角色的 `letter` 认工人名。位置 `~/.claude/skills/lead/roles.json`，环境变量 `ORCBOARD_ROLES` 可改（`common/names.py:16`、`common/names.py:43`）。schema：`roles.schema.json`。

| 字段 | 类型 | 必填 | 取值 | 缺失或不认识时 | 读取位置 |
|---|---|---|---|---|---|
| `roles` | 对象 | 是 | 角色名 → `{"letter": ...}` | 文件读不了或格式不对：退回看板内置的旧字母表 | `common/names.py:43` |
| 角色名 | 键 | | `implement`、`test-writer`、`fixer`、`merge-main`、`review`、`plan-review`、`judge`、`research`、`plan`、`prod-evidence`、`relay`、`lead` | 不认识（warn）：用它的字母起名的工人不显示角色 | `common/names.py:16` |
| `roles.<角色>.letter` | 字符串 | 否 | 小写字母 | 不是字符串：这个角色忽略 | `common/names.py:43` |

旧字母表（`common/names.py:29`）：`tw`/`t` 测试，`c`/`x` 实现，`fx`/`f` 修复，`rv`/`r` 评审，`s` 调研，`m` 合并，`n` 计划，`p` 计划评审，`j` 评判，`e` 取证，`q` 接力（#605 起与 roles.json 的缺省字母一致）。

## roles.py show --json

领队技能 `roles.py show --json` 的标准输出。看板只读，用于在「工人用的模型」页显示真实生效的角色模型表（`roles_view.py:183`）。schema：`roles-show.schema.json`。

与 `roles.json` 一节的区别：`roles.json` 是基础表，看板只用它认工人名里的角色字母（`common/names.py:58`），不包含本机改动（`roles.local.json`）和当前模式；`roles.py show --json` 给出的则是三层合成后真实生效的完整表。

| 字段 | 类型 | 必填 | 取值 | 缺失或不认识时 | 读取位置 |
|---|---|---|---|---|---|
| `roles` | 对象 | 是 | 角色名 → 角色配置对象 | 无法解析或缺失：接口返回错误提示 | `roles_view.py:183` |
| `agents` | 对象 | 是 | agent 名字 → agent 详情 | 无法解析或缺失：接口返回错误提示 | `roles_view.py:183` |
| `mode` | 字符串 | 否 | 当前生效模式，如 `default` | 缺失时按 `default` 显示 | `roles_view.py:183` |
| `max_working_workers` | 整数 | 否 | 同时工作的工人上限 | 缺失时按默认值（72）显示 | `roles_view.py:183` |
| `sources` | 对象 | 否 | 各项来源（`local` / `default`） | 缺失时按 `default` 处理 | `roles_view.py:183` |
| `sha256` | 字符串 | 否 | 64 位十六进制哈希 | 缺失时不传给前端 | `roles_view.py:183` |
| `roles.<角色>.model` | 字符串 | 否 | 模型名 | 取不到时取 `agents` 对应配置 | `roles_view.py:183` |
| `roles.<角色>.effort` | 字符串/null | 否 | 思考档（`low`/`medium`/`high`/`xhigh`/`max`） | null 或缺失时不显示思考档 | `roles_view.py:183` |
| `roles.<角色>.fallback` | 数组 | 否 | 失败时改用的 agent 名列表 | 查 `agents` 解析出对应模型 | `roles_view.py:183` |
| `roles.<角色>.source` | 字符串 | 否 | `local` 或 `default` | 非 `local` 不标「本机改过」 | `roles_view.py:183` |
| `roles.<角色>.by_risk` | 对象 | 否 | `high`/`normal`/`low` 三档配置 | 各档不同时项下缩进三行显示 | `roles_view.py:183` |

读不到时：后台缓存上一次成功读取的数据，若无缓存则返回人话错误提示。

## roles.py now --json

领队技能 `roles.py now --json` 的标准输出：每个角色此刻派工会用谁、首选为什么被跳过（额度用完、Claude 用量超线）。只读：不拿表锁、不调账号池脚本、不写任何文件。看板只读（`collect/roles_now.py`），GET `/api/roles` 原样带上其中的 `checked_at`、`sha256`、`roles`（回包的 `now`），别的顶层字段不带。schema：`roles-now.schema.json`。

「此刻会用谁」只由领队技能算，看板不读 agy-swap、账本或用量文件另算一份。

| 字段 | 类型 | 必填 | 取值 | 缺失或不认识时 | 读取位置 |
|---|---|---|---|---|---|
| `checked_at` | 字符串 | 是 | 算的时刻（ISO，UTC，`Z` 结尾） | 缺 `checked_at`、`sha256`、`roles` 任一项：回包写 `now_error`「领队技能返回的内容看不懂」 | `collect/roles_now.py` |
| `sha256` | 字符串/null | 是 | 本机覆盖文件此刻的哈希，同 `show --json` 的 `sha256`；文件不存在为 null | 同上 | `collect/roles_now.py` |
| `roles` | 对象 | 是 | 角色名 → 一条结果；`relay` 不出现 | 不是对象：同上 | `collect/roles_now.py` |
| `roles.<角色>.agent` | 字符串/null | 否 | 会用的 agent 名，全都用不了时为 null | 原样转给页面 | `collect/roles_now.py` |
| `roles.<角色>.model` | 字符串/null | 否 | 模型名 | 原样转给页面 | `collect/roles_now.py` |
| `roles.<角色>.effort` | 字符串/null | 否 | 思考档，没有为 null | 原样转给页面 | `collect/roles_now.py` |
| `roles.<角色>.pool` | 字符串/null | 否 | 走账号池时为 `account-pool`，否则 null | 原样转给页面 | `collect/roles_now.py` |
| `roles.<角色>.skipped` | 数组 | 否 | 按表里顺序被跳过的候选：`agent`、`reason`（`exhausted` 带 `until`、`basis`；`claude-usage` 带 `used_pct`、`threshold`） | 原样转给页面 | `collect/roles_now.py` |
| `roles.<角色>.dormant` | 布尔 | 否 | 派工此刻会因停用拒掉这个角色时为 true | 原样转给页面 | `collect/roles_now.py` |
| `roles.<角色>.by_risk` | 对象 | 否 | `high`/`normal`/`low` 三档，每档一条结果 | 原样转给页面 | `collect/roles_now.py` |

退出码：0 成功；2（领队技能还没有 `now` 子命令）：`now_error`「领队技能还不能告诉看板此刻会用谁」；4（表不合法）：`now_error`「领队技能的表有错，领队需要先修好」；15 秒没回：`now_error`「领队技能 15 秒没有回应」。读不到不影响表的显示。


## 窗格和工人的命名

领队给 Herdr 窗格起名，看板靠名字认角色。schema：`names.schema.json`。

| 名字 | 写法 | 看板怎么认 | 读取位置 |
|---|---|---|---|
| 现任领队 | `lead-<项目>` | 以 `lead-` 开头，且不以 `-old` 加可选数字结尾；工作区无 `lead-*` 会话时按 `seat.json` 的 `pane_id` + `agent_session` 兜底认出（#716） | `common/names.py:37`、`domain/lead.py:178` |
| 被换下的领队 | `lead-<项目>-old[N]` | 不算现任领队 | `common/names.py:37` |
| 工人 | `[<项目前缀>-]<角色字母><单号>[-<序号>或 b-z 一个字母]`，例如 `ab-x602`、`x602b`、`ab-r598-2` | 字母先查 roles.json，再查旧表；查不到：不是工人 | `common/names.py:73`、`common/names.py:85` |
| 接力窗口 | `<项目前缀>-<接力字母><单号>[b-z]`，接力字母是 roles.json 里 `relay` 角色的字母，没有 roles.json 时是 `q` | 角色是 `relay`（进程，不算工人）；闲置资源页用同一个字母认（#605 起） | `common/names.py:66`、`resources.py:344` |

工人在哪张单上：先看 relay 记录的 `workers` 里有没有这个窗格或名字，再看名字里的单号，最后看分支名 `issue-<N>`（`common/names.py:105`）。窗格标题从不读。

### 项目显示名（name / workspace_names，#657、#745）

看板各接口给出的项目显示名 `projects[].name` 与 `workspace_names`（`board.py:146`）统一按以下规则计算，页面各处直接使用，不另拼：

- **有仓库**：按仓库名显示（如 `project-a`）；两个工作区对应同一个仓库时，后面带工作区名（`label`）及可选的工作区序号（`number`）区分（`仓库名（工作区名）`、`仓库名（工作区名 · 序号）`）。
- **没有仓库且名字在所有项目里唯一**：使用工作区名，不加括号。
- **没有仓库且重名**：使用「工作区名 · 能区分的短后缀」，后缀优先取该工作区里第一个窗口的工作目录末段；仍然重名、与其他项目重名或取不到时才使用工作区序号。任何情况下不把同一个名字重复写两遍（不会出现形如 `project（project · 10）` 的重复）。


## audit.py 的输出

闲置资源页跑领队技能的 `~/.claude/skills/lead/scripts/audit.py`（`resources.py:44`），逐行解析它的标准输出（`resources.py:134`）。schema：`audit-line.schema.json`。不符合任何一种写法的行，看板跳过不显示。

| 行 | 写法 | 读取位置 |
|---|---|---|
| 一项资源 | `<分组>: object=<种类> <名字> key=value ...` | `resources.py:73` |
| 一类合计 | `<分组>: object=images|volumes|session-temps count=... [unused=...|stale=...] [size=...]` | `resources.py:60` |
| 某一类没查成 | `<分组>: <说明，含 unavailable>`，例如 `unsure: herdr unavailable` | `resources.py:61`、`resources.py:62` |

- 分组：`reclaim`、`in-use`、`unsure`（`resources.py:50`）。
- 种类：`worker`、`worktree`、`process`、`container`、`terminal`、`worktree-registration`、`image`、`volume`、`session-temp`（`resources.py:52`）。不认识：跳过这一行。
- 名字是种类后面到第一个 ` key=` 为止的部分，可以含空格（`terminal` 行除外，见下面「空终端」）。键的写法是字母开头、字母数字和 `_?-`（`resources.py:74`）。
- `worktree` 行：名字后第一个字段必须是 `project=`，否则看板疑心路径里有「空格加等号」被截断，标成可疑、不清理（`resources.py:162`）。
- `process` 行：`command=` 放在最后，后面只能跟 `issue=`、`issue_state=`、`evidence=`（`resources.py:76`）。
- 看板读的字段：`project`、`workspace`、`status`、`issue`（`#<数字>`，`resources.py:277`）、`evidence`、`cwd`、`pane`、`size`、`idle_days`（`resources.py:451`、`resources.py:464`），`owner-or-unscoped=true`（不清理，`resources.py:287`），`stalled?=true` 和 `unchanged=<时长>`（`resources.py:336`、`resources.py:320`）。没有的字段当空串。

### 空终端（#688 起）

写法见领队技能 `AUDIT.md` 第 8 节「Idle terminals」：`<分组>: object=terminal <窗格 id> name=<标签名> tab=… workspace=… workspace_name=… project=… prefix=… registered=… fg=… bg=… last_cmd=… idle=… idle_s=… tab_panes=… evidence=…`。每个值都经过 `shlex.quote`，看板用 `shlex.split` 读回：第三个词是窗格 id，其余是 `key=value`（`resources.py:188`）。切不开的行跳过。

- 条目 id 是 `terminal:<窗格 id>`；页面显示标签名（`name=`，为 `-` 时显示窗格 id）、`project=` 和空闲时长（`idle=`）。
- 分区（`resources.py:212`）：`reclaim` 且 `evidence=empty-shell`、`idle_s` 不小于 300 的进「可直接清理」，按钮「关闭窗口」。`unsure` 且 `evidence=unregistered-prefix` 或 `split-pane`、`idle_s` 不小于 300 的进「无法自动判断」的「窗口仍开着」，页面确认、带着显示的那次检查才关。这两种 `idle_s` 不满 300 或是 `unknown` 的，进「不可清理」，写「空闲不满 5 分钟，下次检查时再查看」。`process-info-unreadable` 进「不可清理」。`unsure` 且 `evidence=relay-pending` 进「不可清理」，写「接力停在半路，由领队续跑或收尾」，没有按钮，不进「待你决定」，空闲多久都一样。`unsure` 且 `evidence=process-table-unreadable` 进「不可清理」，写「读不到进程表，不清理」。`in-use`（含 `evidence=relay-running`）只计入「使用中」，不列出。其他值不给按钮。
- 标签名像接力窗口（如 `ab-q521`）不挡终端；挡不挡只看审计给的 `evidence`：`relay-running` 计入使用中，`relay-pending`（接力文件停在半路）不可清理。没有接力文件的 `ab-q521` 可清。
- 终端行没有 `cwd=`。检查时看板对每个可能给按钮的终端取一次 `herdr pane process-info --pane <窗格>` 的 `cwd` 交给保留闸，读不出就挡（`resources.py:1564`）。这一步计入 `audit_stages` 的「读终端工作目录」。
- 关之前（`resources.py:2327`）：重新审计的 `idle_s` 仍不小于 300；再取一次 `process-info`，前台只有 shell（读不出、没有前台列表或有别的进程都不关）；`herdr pane list` 里这个窗格还在、`tab_id` 与审计一致、没有 `agent`、`focused` 不为真。前台检查之后再读一次整张进程表（`ps -ax -o pid=,ppid=`，经看板注入的 `run`）：shell 有不在前台列表里的子进程，写「后台还有进程在跑，不清理」；`ps` 失败，或 `process-info` 没有 `shell_pid`，写「读不到进程表，不清理」，都不关。这次取到的 `cwd` 交给 `_act` 开头的保留闸，不用检查时的旧值。
- 只发 `herdr pane close <窗格 id>`，不关标签页，不调用 `docker`（`resources.py:2582`）。

### 保留闸（#685 起）

看板在定按钮的最后一步和动手的第一句，用同一个函数 `protection_of` 再核对一遍（`resources.py:1175`；调用处 `resources.py:1788`、`resources.py:2950`）。上游的判定（审计的分组、看板的 `_hold_reason`、`_offer_closed_research_windows` 和以后加的规则）都在它之前，所以绕不过。命中就没有按钮；动手时命中就返回「未处理：<原因>」，不调用任何关闭、删除、结束的命令。

**失败即挡。** 读不出的一律当作要保留：

1. 看板名单读不出（仓库里的 `config/board-keep.json` 缺失、任一份 JSON 坏、某条路径不是 `/` 或 `~` 开头）：所有清理暂停（`resources.py:928`）。
2. 名字等于看板名单里的名字：工人名、终端的标签名、容器名（逗号分开的每一个）、目录的最后一段、进程的 `workspace=`。比较时不分大小写。
3. 路径（目录本身；工人、进程的 `cwd=`；终端由看板取的 `cwd`；容器的 `ng.worktree` 标签，动手前重新读）`realpath` 后等于看板名单或 `owner-keep` 目录行的某条路径，或在它下面；要删的目录把这些路径包在里面也挡（只对删目录算）。按路径段比，不分大小写，`ab-s56` 不算 `ab-s562`。
4. 工人、进程、终端的 `cwd` 是 `-`、空或 `unknown`，或者解析出错；容器读不到 `ng.worktree` 标签。
5. 所属项目的目录登记读不出（审计的 `worktree registrations unavailable project=<项目>` 行，或看板自己读不出这个仓库的 `git worktree list`）；或者位于 `evidence=locked` 的目录里。
6. 核对所需的信息缺任何一部分，例如还没有完成过一次检查就直接动手。
7. 审计给的两个保留值：这一行 `evidence=owner-keep`，挡，写「Owner 要求保留，不清理」；某个项目的任何一行（含看板不显示的终端行）是 `evidence=keep-unreadable`，挡这个项目（按 `project=`）的所有项；那一行的 `project=` 是 `unknown` 或缺失，所有清理暂停。
8. 核对时出错：这一项按命中处理。

**看板名单。** 仓库里的 `config/board-keep.json`（`names`、`paths` 两个列表，路径用 `~/` 写法；`delivered_projects` 列出已确认保留清单的项目，#723）并上看板状态目录（`state.json` 所在目录）里的 `board-keep.local.json`（同样格式，不进仓库；不存在当作空，存在但坏了按读不出）。内容和 orcboard 的 `.claude/coord/keep.json` 逐条相同，由看板领队维护，两份一起改。只对 `delivered_projects` 列出的项目认 `delivered` 会话并给按钮；不在列表、字段缺失或文件读不出均不可清理（`resources.py:1713`）。动手前每一项都重读一次，清理中途加进本地名单的，下一项就生效。每次检查在日志写一行「只靠看板名单挡住 N 项」（命中看板名单、审计行却不是 `owner-keep`），`/api/resources` 带同一个数 `board_keep_only`；它应当是 0，不为 0 说明 `keep.json` 少记了或审计没读到。

**认识值表。** 看板只给认识的 `evidence` 值按钮（`resources.py:872`）。审计写出的值以 `audit.py`、`reclaim.py` 为准逐个登记（`delivered` 在 #723 移入认识值表）；确定暂不给按钮的值单列「故意不认」（`resources.py:899`，现在是终端使用中的 `foreground-process`、`background-job`）。终端的 `empty-shell`、`unregistered-prefix`、`split-pane`、`process-info-unreadable`（#688 登记）只在终端行上算认识，出现在别的种类上照样不给按钮（`resources.py:908`）。不在表里的值（含空值）不可清理，写「看板还不认这种判断，不清理：<值>」。审计新加一个值，先登记进表再给按钮。这张表只让新判断先显示、不清理，不是保留的依据；保留靠上面的闸。

### 附注：清理记录 clean.jsonl（#715）

看板执行清理时，在看板状态目录（默认 `~/.local/state/orcboard/clean.jsonl`，`resources.py:1185`）追加写入 JSON Lines 格式的清理记录。这份记录供领队手工查阅，不进 `manifest.json`，不增加独立 schema（后续程序需要读取时再升级为正式约定项）。

- 每一项资源清理记两步：动手前追加一行「准备」（`step: "prepare"`），做完追加一行「结果」（`step: "result"`）。
- 写「准备」失败时该项不清理，结果记为「记不下清理记录，未清理」（`resources.py:1547`）。
- 记录内容：时间（带时区的 ISO 8601）、步骤（`prepare`／`result`）、种类、名字、项目、窗格、agent_session、目录、分支或 HEAD 提交号。
- 目录是分离 HEAD 的，记录 HEAD 提交号并注明只能按提交号重建（`resources.py:1593`）。
- 已清理的行在界面上显示「已记入清理记录（<记录文件路径>）。要找回，联系这一项所属项目的领队」。

## issue／PR 留言的首行

工人每轮结束时留言的第一行：`DONE <40 位 sha>`、`REVIEW PASS <sha>` 或 `REVIEW FAIL <sha>`、`BLOCKED <原因>`、`RESEARCH DONE`。schema：`comment-first-line.schema.json`。

**看板目前不读这些首行。** 盘点时在全部代码里找过 `DONE`、`REVIEW PASS`、`BLOCKED`、`RESEARCH`，没有解析它们的地方；工单的阶段来自接力记录的 `step`（见上）和 GitHub 上单、PR 的状态。看板读留言的地方只有一处：工单详情的「结论」取最新一条前三行里含「决定」「裁定」「结论」「拍板」「定论」或 ruling、verdict、decision、decided、final 的留言，引用第一段（`watcher.py:317`、`watcher.py:289`）。schema 写在这里，是为了以后看板要读首行时两边按同一份格式。

## 领队的提问卡（lead.dialog，#1380）

领队的提问卡（`board/lead.json` 的 `lead.dialog`）有三个来源，按这个次序取，只出一张：

1. 答题钩子登记的提问（`source: "hook"`）。钩子是 Claude Code 的 PermissionRequest 钩子（#1379），对 `AskUserQuestion` 调用
   `POST /api/hook/ask` 登记，每秒心跳一次；10 秒没有心跳就不再出卡。`tool_id` 为 `hook:<编号>`，`questions` 是提问原样，
   顶层 `question`、`options` 是第一道题。窗格不是现任领队时回 `{"track": false}`，钩子不登记。
   Owner 在看板上答完后，下一次心跳的回复里带上 `answers`（题目原文 → 所选标签）或 `decline`，只交出一次；
   提问结束时钩子 `POST /api/hook/ask-close` 报告 `by`（`board` / `terminal` / `gone`）。
2. 会话记录里的待决工具（`source: "transcript"`）。
3. 终端屏幕解析出的单选题（`source: "screen"`，`tool_id` 以 `screen:` 开头）。

有钩子题的领队不再读屏幕（`jobs/lead_reads.py` 的 `_screen_dialogs`）。没有钩子题时，`lead.dialog` 只多了 `source`，其余字段与之前相同。
`source` 不在 `required` 里：旧读法不认识它时当没有来源。

## 看板发给领队的消息

看板经 Herdr 往领队窗格发字。看板写，领队读。schema：`board-message.schema.json`。

| 消息 | 写法 | 写出位置 |
|---|---|---|
| Owner 的话 | `<Owner 写的话>` 原样发出，前面不加开头（#672 起；以前是 `【看板 · 单聊】<Owner 写的话>`）。对话输入框、首页「已处理」、「补充或催办」、「催领队确认」、待送达合并发出的都是这样。没有开头的就是 Owner 说的；带 `【看板自动消息】` 的不是 Owner 说的 | `act/send.py:54` |
| 回答有题号的题 | `回答 <题号>「<标题>」：<回答>` | `act/send.py:473` |
| 回答没有题号的题 | `回答「<问题>」：<回答>` | `act/send.py:474` |
| questions.json 选择题的回答 | `回答 <id>「<title>」：<key>（<label>）`，不带「选」，不带理由 | `lead_questions.py:93` |
| 只回 ok 类词 | Owner 只输入 `ok`、`OK`、`好`、`好的`、`可以`、`行`、`同意`（去掉首尾空白和标点后只剩这一个词，大小写照原样）且题有推荐时，发推荐选项；没有推荐时照原文发 | `lead_questions.py:24`、`lead_questions.py:76`、`act/send.py:451` |
| 请领队补推荐 | `回答 Q<n>「<标题>」：请按 grilling 格式重问这道题，给推荐答案和理由。`；没有题号时是 `回答「<问题>」：...`（#605 起，「回答」后不加空格） | `domain/asks.py:241` |
| 看板自动消息 | `【看板自动消息】...`：额度恢复唤醒、看守停了、接力停了三类。接力停了写成 `接力已停止，工单 #12（检查未通过）、#13 未合并。…`，括号里是停下原因的人话（#626） | `autoresume.py:29`、`auto_notify.py:45`、`auto_notify.py:58`、`auto_notify.py:59` |
| 保留前缀 | `【看板 · 单聊】`（#672 以前 Owner 的话前面的开头，旧的对话记录里还有，显示时去掉）、`【看板 · 群发】`、`【看板 · 查询】`：看板认得（不当成 Owner 的新话），但目前没有代码发 | `asks_ledger.py:40` |

反过来，领队技能发进领队窗格的这几种话，看板据开头认出不是 Owner 打的字（你交代的事只来自领队写的 `requests.json`，`asks_ledger.py:11`、`asks_ledger.py:19`、`asks_ledger.py:41`）：`TAKEOVER `（接班）、`RESUME：`（恢复）、`来自 <名字> lead：` 或 `来自 <名字> 领队：`（别的领队的话）、`来自 <名字> 的通知（`（通知）。schema 里是 `$defs/lead_skill_message`。

## 怎么检查

- `python3 tools/contract_check.py <协作目录> [--roles <roles.json>]`：只读检查一个真实的协作目录，逐个文件列出 `OK`、`WARN`、`ERROR` 或「缺失」，问题写到字段（例如 `$.questions[0].status`）。有 `ERROR` 时退出码是 1。
- `python3 tools/contract_check.py --self-test`：每份 schema 只用了校验器支持的关键字，`docs/contract/examples/<项>.json` 里的合格例子不报错、不合格例子在写明的字段上报出写明的档。`./tools/check.sh` 会跑它。
- `tests/test_contract_schemas.py`：仓库里的夹具符合 schema；schema 和看板的解析代码对同一批例子判得一样；文档里的 `文件:行` 都指得到。
- `tests/test_contract_board_output.py`：看板自己发出的消息（用看板的函数拼出来）符合 schema。
- `tests/test_contract_degrade.py`：缺字段、多字段、不认识的取值，看板按上面写的降级。

schema 支持的关键字见 `tools/contract_check.py` 的 `SUPPORTED`；`x-severity`、`x-unique-by`（列表里某个字段不重复）、`x-member-of`（某字段的值是另一个列表里某项的某字段）是本仓库自己加的。`maxLength` 按去掉首尾空白后的字数算，和看板一致。

## 看板读取时的几点现状

看板不读留言首行（`DONE`、`REVIEW PASS|FAIL`、`BLOCKED`、`RESEARCH DONE`），阶段只看 relay 记录的 `step`，没有接力的单在看板上看不出工人交没交活。`questions.json`、`requests.json`、`watch.json`、relay 记录里不带时区的时间按本机时区算，约定要求带时区。同一个 `relay-<N>.json` 在 `.claude/coord/` 和 `.scratch/coord/` 里都有时，两份都读：`step`、`pid` 和时间以 `.scratch/coord/` 那份为准，认窗格对应哪张单时两份的 `workers` 都用。`【看板 · 群发】`、`【看板 · 查询】` 两个前缀看板认得，但没有代码发。没有题号时，「请领队补推荐」和答题都写成 `回答「…」`。

## 领队技能的约定：两边同在本仓库

领队技能已搬进本仓库（`skills/lead/`，#1346 的 T8，#1363 落地）。这份约定的两边都在这里：以后改格式，在同一张单里改 schema、看板读取和领队写入。

**技能里的拷贝。** `skills/lead/contract/` 是本文档、`docs/contract/schemas/` 和 `tools/contract_check.py` 的拷贝，名单 27 个文件，见 `skills/lead/contract/UPSTREAM.json`。改了名单里的文件，跑 `python3 tools/lead_contract_copy.py --write` 重新拷；`--check` 只比对，不一致退出码 1。

**写入前跑同一份检查。** 领队每个写这些文件的脚本（写 questions.json、requests.json、seat.json、relay 记录、watch.json 的），写完临时文件、改名之前，用 schema 校验一次：有 `error` 就不替换旧文件，报给领队；有 `warn` 照写，但在日志里留一句。relay 已经这样做（`skills/lead/scripts/relay.py` 经 `skills/lead/scripts/boardcontract.py`）。

**现状。** relay 记录的 `step`、`workers.*.pane`、`workers.*.name` 都写字符串；每条 `merged` 的记录都写 `stage_times.merged_at`；领队写协作文件的时间用 `coordfile.now_iso()`，带时区。领队在派出写测试的人时写 `stage_times.first_dispatched_at`，看板还不读它，派出时间照 relay 一节写的顺序取。加新的 `step` 时，先在 relay 一节的表里加上。同一个项目不要同时有 `.claude/coord/` 和 `.scratch/coord/` 两份。Owner 从看板发的话不带开头，带 `【看板自动消息】` 的不是 Owner 说的。
