# Planning

Read the project's `交付设定` first.

## Plan (at most 15 minutes)

Owner 的交办事项、看板三条开头，规则在 REQUESTS.md，用 requests.py 写。


1. Restate the goal and measurable success criteria. When requirements are
   unclear: for one or two points, ask directly with recommended answers; for
   large requirements or unclear direction, load `grilling`; ask questions from
   desired outcomes, keeping them as simple as possible; for verifiable facts,
   dispatch a research worker to investigate. Before splitting, check criteria
   against real data (read-only production, or real sample files) and record
   any fact that contradicts the plan.
2. Split into vertical slices. Each changes something the Owner can see or
   measure, can ship alone, and owns its files. An issue takes at most about 60
   minutes; merge an issue estimated at less than 15 minutes into an adjacent
   issue. Before splitting, adding tests, or adding checks, compare the cost of
   prevention with the cost of repairing the mistake.
   For the light path, `merge:` is a reminder only: do not merge the tickets.
   A low- or normal-risk pair that writes the same code file is a lane conflict:
   the later number prints `wait: #b 同车道 #a <路径>` and stays out of
   `startable:` until #a is no longer in flight, unless either body's
   `## 可并行` names the other. A shared Markdown file holds no lane. A conflict
   still wakes the lead (`wake: conflict`), who handles it per `WAKE.md` or opens
   a follow-up issue if it is not resolvable inside one issue. For the full path, merge issues that touch the same files or
   change the meaning of the same data unless the issue records why they stay
   separate. Dispatch the breakdown without asking first, whatever its size;
   afterwards say in the reply how many issues it became and why, with the path
   of the breakdown file. Ask first only when the goal itself is unclear.
   6 张及以上的单（或任何全路径计划）要在做到一半时中途验收：约一半的单合入后，派一个新开的独立工人（不是这份计划里任何一张单的实现者），按计划的成功标准只读验收已合入的部分，输出发现清单；每条发现开一张单，先修它，再继续后一半。最后照常再验一次。
3. Every issue states the claim, scope paths, the other places the same rule
   applies (search command and result, or "none"), acceptance as checks, the
   invariants it must keep (the same number on every surface; parts add up to
   the total; Owner decisions win; no row is counted twice), and the real data
   shape (formats, mislabelled rows, edge cases seen in production).
   - 从 Owner 请求开的单，正文第一段写 `来源：R<编号>`（`requests.json` 里那条交办的编号，如 `来源：R12`）；一句话拆成多张单时，每张写各自对应的编号。`来源：Owner …` 是旧写法，闸和 `go.py` 继续认，旧工单不改，新单不再用。不是 Owner 请求的单（例如领队自己发现的缺陷、别的项目领队转来的）写
     `来源：<谁> YYYY-MM-DD：<简述>`，不加「」，`<谁>` 写角色，不写账号名或其他项目名。
   - 原话只留在本机的 `requests.json`。工单（标题和正文）和评论不写原话、邮箱、账号名、机器名、私网地址、带用户名的路径、其他项目和客户名；要求用自己的话写成要做的事。`dispatch.json` 的 `privacy` 为 `required` 时，`ticket-gate.py` 扫开放工单的标题和正文，每类命中打一行 `missing: #n 隐私 <类别>`（不打命中的值），这张单不进 `startable:`，改掉再派；哪些单不扫见 `DISPATCH.md` §4.1 的 `privacy_since`。
   - 单子「出处」里凡是声称某样东西不存在的，只能来自未截断的完整搜索结果，并写上那条命令；不得来自 `head`、`tail` 截过的输出。
   - 来源不是 `来源：R<编号>`（或旧写法 `来源：Owner`）的单（没有 `来源：` 行的也算）：正文第一个 `## ` 标题之前必须有一行 `值得做：<一句话，说明不做会怎样>`；这一行与 `来源：` 行之间可以隔着别的行。来源是 `来源：R<编号>` 的单可写可不写。
   - 风险为普通或高的单必须有 `## 合入后确认` 一节，写一条领队在合入并送达后能执行的命令或能观察的现象，以及期望结果。需要过一段时间才看得出的，写 `- 到 <时间或事件>：<命令或现象>，期望 <结果>`；合入后由叫醒例行自动登记、到期提示，领队不再抄进 `next`。确实无法确认的，写 `- 无：<原因>`。
   - `ticket-gate.py` 只检查 2026-11-12 08:00 UTC及以后创建的单：缺 `值得做：` 打印 `missing: #n 值得做`，缺 `## 合入后确认` 节打印 `missing: #n 合入后确认`；这两种单不进 `startable:`，补齐后再派。
   - 排顺序的三节，`ticket-gate.py` 只检查 2026-11-15 08:00 UTC及以后创建的单：
     - `## 负责`：恰好一行 `- <文字>`，写这张单负责的是哪一件事。两张单的「负责」规整后相同（去首尾空白和标点、折叠空白、英文小写）时，号大的那张打 `missing: #b 负责重复 #a`，不进 `startable:`。缺 `## 负责` 打 `missing: #n 负责`。
     - `## 先后理由`：`## 依赖` 里的每个 `#a` 各一行 `- #<a>：<理由>`，理由写排在后面的依据，引用下面「先后六条规则」的条号。缺的打 `missing: #n 先后理由 #a`。没有理由的先后一律视为可并行。
     - `## 可并行`：与哪张单可以同时派、即使共写代码文件也不排队的，每行 `- #<n>：<理由>`。
     - 这三节的每一行都是 `- #<n>：<理由>`（`## 负责` 是 `- <文字>`）；其他写法打 `bad-line:`，同 `## 依赖` 的规则。
     - 「先后六条规则」（按优先级排，上面的压过下面的）：
       1. **安全网先于改动**：会让检查说真话的单（假绿、假数据与真数据对齐、性能基线）排在它要保护的改动之前；保护闸排在会动手的功能之前。
       2. **开路的先于走路的**：能消掉撞点、增加车道的单（登记表改自动登记、拆大文件、接口表、数据格式约定）最先做，它们合入后其余才能真正并行。
       3. **定规则的先于用规则的**：共用部件、唯一出处（一个数一处算、设置文件、存储层、AI 调用模块）先于用到它们的画面和功能；后者只许用，不许另做一份。
       4. **同一片代码里，改结构的先于改行为的，改行为的先于改样子的**：否则后面的单要在旧结构上做一遍、新结构上再做一遍。
       5. **不可逆或难回退的一步前后留空档**：它合入并在线上观察过之前，不叠第二张同样性质的单。
       6. **Owner 每天用得到的毛病穿插在前**：在不违反 1–5 的前提下，他看得见的先做，让每天都有能感觉到的改善。
       每张单写明：排在谁后面、为什么（引用上面的第几条）；没有理由的先后一律视为可并行。
   - Owner 请求开的单，开单后同时跑 `python3 <skill-dir>/scripts/requests.py update --id <R> --issue <N>`：单子正文的 `来源：` 行和 `requests.json` 的 `issues` 是同一件事的两个方向，两边都要有。
   - Fixed ticket format: every issue must contain `## 依赖` (each line
     `- #<n>`, or `- 无` when none) and `## 可写的文件` (each line
     `- `path``, or a single `- 无` line for a ticket that changes no repository file); all other sections use `## ` headings. `ticket-gate.py`
     checks these sections and prints `missing: #n 依赖` or
     `missing: #n 可写的文件` for missing or malformed sections.
     Both sections are pure lists: one item per line, with no parenthetical
     note and no explanatory sentence (put those in another section). For each
     bad line the gate also prints `bad-line: #n <节名> 「<原文>」 应为 <格式>`.
     `## 可写的文件` is the expected set of files the change will touch (预计会改的文件),
     not a hard wall. An issue may add an optional `## 不许碰` section in the same
     line format for files no worker may touch under any risk tier; `ticket-gate.py`
     does not parse it.
   - 修复单（修某条不稳的测试，或修 dev、main 变红的单）的正文加一节
     `## 修的测试`，每行一个测试文件路径，格式同 `## 可写的文件`：
     `- `<路径>``，不写说明文字。接力按这一节判断：某个 PR 的检查红了，失败的测试
     文件全在一张还开着的修复单的这一节里、又没有一个在该 PR 的改动里，接力不重跑、
     不叫醒领队，进入 `waiting_fix`，等修复单合入（见 `WAKE.md` 的 `checks-failed`）；
     `rerun.py` 遇到同样的情况也拒绝手工重跑，打「等 #<修复单> 合入」。所以修一条
     测试的修复单必须填这一节，列全它修的所有测试文件；漏列一个文件，那条失败的 PR
     就不会被挂起。不是修测试的普通单不写这一节，也不受影响。`ticket-gate.py`
     认这一节：有这一节但没有一行路径、或混进不是路径的行，报
     `missing: #n 修的测试`。
   - Other places: search once for every identifier the change renames,
     removes or redefines (constant, function, column, route, job or file
     name), across source and tests, including tests that assert on the name.
     Write each command and its result into the issue. Every hit is in scope or
     named out of scope with the reason; "none" needs the commands that
     returned nothing. Before filing each issue, also run
     `python3 <skill-dir>/scripts/scope-closure.py --repo-dir <checkout> --body <body file>`
     (or `--issue <n>`), passing every name the issue renames, removes or
     redefines as `--name <identifier>`. It lists the files outside
     `## Scope` / `## 可写的文件` that import a scope file, write its path, or
     build it from a directory constant, and the files that use each name.
     Every line it prints is added to the scope or named under Other places
     with why it needs no change.
   - Generated ignored directories: a ticket that adds a tool or build step
     which writes a new ignored directory (reports, generated code, caches)
     also updates the project's `.lead-rebuildable` declaration in the same
     ticket, and lists `.lead-rebuildable` under `## 可写的文件`. Without the
     line the finished worktree is judged `unsure` with `evidence=ignored-files`
     and piles up (#1578; format in `AUDIT.md`).
   - 共因单（同一个原因在多处出现）按整类写：范围写成一条扫描命令加一条判定条件，不列名单；单子要处理这条扫描在实现时找到的全部命中；验收是重跑同一条扫描没有命中。
   - An issue that changes CI itself is verified by CI: its worker opens a
     draft pull request from a separate evidence branch, never merged and
     deleted afterward.
4. Dependencies. Merge overlapping issues when neither is dispatched, unless
   the written exception above applies; sequence them only after one is
   dispatched. A low- or normal-risk code-file overlap is sequenced by the lane
   rule in step 2 (`wait: 同车道`); the `## 先后理由` line says why the earlier
   one goes first. Interface dependency: write the interface into both issues and
   start both now.

**估时。** 完成时间按本项目实测的轮次算，不按「一轮就过」估。数据用两条命令（由 #1016 提供；命令不存在或没有数据（新项目）时按默认估，并写明用的是默认值）：整张单的底数取 `python3 <skill-dir>/scripts/stats.py report` 印的「派出到合入」中位数；每次 REVIEW FAIL 加上 `python3 <skill-dir>/scripts/stats.py rounds --days 14` 印的「每多一次退回约多 X 小时」（它量的是开 PR 到合入，不含派出到开 PR；不拿它的 0 次组中位数当底数，那只量到评审和合入）。碰共用画面或共用结构的单按 1 次 FAIL 估。不做自动 ETA，由领队按这几条手算。

5. Give each issue a risk tier from `Delivery Settings`: high, normal, or low.
   Use the worst-consequence judgment in DELIVERY.md step 1 when the project
   does not override it.
   Before dispatching a ticket whose approach reads or writes secret values,
   changes a payment callback (收款回调), or writes a config store, check it: a worker
   stops on such a ticket at any risk tier, so split out the secret-touching
   part and ask the Owner first per `SKILL.md`'s `Always ask the user before`
   list, or, when the ticket only adds variable names and never reads or writes
   secret values, write 「不属于密钥处理」 in its body. This check does not change
   the risk tier, which still follows DELIVERY.md step 1.
6. Ticket gate and independent plan review. Run `ticket-gate.py` for
   every plan. Gate output decides the light path: a `startable:` ticket
   dispatches once the lead resolves the gate, and a `review-needed:` ticket
   first gets the approach check described below. For a full-path
   plan, resolve every `merge:` before dispatching `plan-review`, whose
   `ab-p<n>` tab holds no lane (only implement, test-writer, fixer, review,
   merge-main and relay labels count as running). A fresh independent agent checks the plan
   within 10 minutes: do the issues together meet every success criterion; does
   any requirement contradict another, inside an issue or across issues; has
   every line of each issue's `scope-closure.py` output been handled (added to
   the scope or named under Other places with a reason) — the reviewer checks
   that output and does not rerun the search by hand; is anything unchecked
   being treated as passed. Plan review gets
   at most two rounds. If the second round still FAILs, the lead applies only
   the changes the review specifies to the issue bodies and records them in
   `decisions.md` instead of opening a third round. After plan-review, change
   only what the review specifies; new scope goes to a separate issue. A review
   that asks for new scope still goes to the Owner. Full-path plans dispatch
   only after this review.

   Light path with `review-needed:`: a normal-risk ticket that writes code, and
   any ticket whose body says `动已有能力：是`, gets one approach check before
   dispatch. Write `动已有能力：是` in the body of any ticket that deletes,
   stops, or changes existing capability, whatever its risk. One `plan-review`
   worker in 做法复核 mode checks the whole batch opened by the same Owner
   answer: `ISSUE` is its first ticket and `PLAN` lists every number. Then
   run `python3 <skill-dir>/scripts/ticket-gate.py --reviewed <n…>` after the review comment and after any edit, and dispatch each PASS ticket. A FAIL ticket gets one round: change only
   what its `必须改` findings specify, record that in `decisions.md`, run
   `ticket-gate.py --reviewed <n…>`, and dispatch. Do not start a second review round. Tickets the gate
   prints only as `startable:` dispatch without a review.

   **派做法复核。** 准备 `PLAN` 与 `OUT` 两个文件：
   - `PLAN` 文件放在 `<coord-dir>/plan-review/<第一张单号>-plan.md`，每行一个 `- #<n>`，第一行就是 `ISSUE` 那张。
   - `OUT` 放在 `<coord-dir>/plan-review/<第一张单号>-review.md`。同一张单派几个完整审查时，各用 `--tag <单号>a`、`--tag <单号>b`（见 `briefs/plan-review.md`，第二个仍用 `--issue` 会撞名），`OUT` 文件名各加同样的字母（如 `<coord-dir>/plan-review/<第一张单号>a-review.md`）。
   - 整条派工命令（照抄可用）：
     `python3 <skill-dir>/scripts/roles.py dispatch plan-review --new-tab --prefix <prefix> --cwd <只读检出> --issue <第一张单号> --risk normal --prompt "做法复核。读 <skill-dir>/briefs/plan-review.md。ISSUE=#<n> WORKTREE=<只读检出> PLAN=<PLAN 文件> OUT=<OUT 文件>"`
     完整审查去掉「做法复核。」，可加 `FOCUS=<角度>`（并行多份时把 `--issue <第一张单号>` 换成 `--tag <单号>a` 等）。
   - 怎么等结果：派完后 `roles.py` 会输出 `started: name=<工人名> …`（做法复核的工人名是 `<prefix>-p<单号>`），在后台跑一次：
     `herdr agent wait <工人名> --timeout <毫秒>`
     不带 `--until` 时会在状态变为 idle、done 或 blocked 任一种时返回（`--timeout` 单位是毫秒），等待期间不调 GitHub；醒来后读一次 `ISSUE` 的最后一条留言，首行是 `REVIEW PASS`、`REVIEW FAIL` 或 `BLOCKED`，再照上一段跑 `python3 <skill-dir>/scripts/ticket-gate.py --reviewed <n…>` 和派工。不要写查 GitHub 的循环；这条等待是一次性的，等到就退出，不替代、不重启 `watch.py`（项目常驻的后台等待仍然只有 `watch.py` 一个）。

   **开单。** 按下面顺序准备并过闸：
   - 先把正文写进一个文件。
   - `dispatch.json` 的 `privacy` 是 `required` 的项目，先跑 `python3 <skill-dir>/scripts/privacy_scan.py text < <正文文件>`，退出码为 0 才往下走。
   - 跑范围核对：`python3 <skill-dir>/scripts/scope-closure.py --repo-dir <检出> --body <正文文件> [--name <要改名或删的名字> …]`，把输出逐条收进范围或写进「同一规则的其他地方」并说明原因。
   - 创建工单：`gh issue create --repo <owner/name> --title "<标题>" --body-file <正文文件> --label ready-for-agent`
   - 过工单闸：`python3 <skill-dir>/scripts/ticket-gate.py --repo <owner/name> --issue <新单号>`，输出里有 `missing:` 或 `bad-line:` 就改正文再重跑。

**删除前先问。** Owner 说某样东西「不用了」「先不用」时，默认只做到「不再报错、不再默认选它」。要删代码、删配置、删文档、或通知别的项目删条款之前，先问清是「不再用」还是「暂时不用」，并在问题里列出会删掉的东西；这一条按 `SKILL.md` Rules 的 `Always ask the user before` 清单执行。问过并得到「不再用」之后，把 Owner 的原话记进本机的 `requests.json`，删除单的 `来源：` 只写它的编号 `R<编号>`。修报错、清理确认没人引用的死配置不受此限。

## Work split defects

A worker blocked by a missing claim, acceptance check, invariant, or
other-places result proves the plan was incomplete. For a high-risk issue, or
one whose risk line is missing or unclear, a worker blocked by a missing scope
path proves it too. On a low- or normal-risk issue, a worker that edits a file
outside the expected list is not a split defect when that file is strictly
needed and the worker lists it under `清单外的改动`. Stop that issue, record
the missing fact on it, and amend the plan before restarting. Do not turn the
worker's improvisation into the specification.

## Owner 报的问题：先诊断，再问走完整修法还是直接修

Owner 报问题（发截图、说哪里不对、怀疑是 bug）时，领队不当场开修复单：先把原因查清，再问 Owner 这件事怎么修。本节只管这一类；Owner 交办的新功能和改动照常按上面的 Plan 走。

1. **逐条列出。** 把 Owner 这次发来的每一处（每张截图里的每个点、每句话）一处一行列出来。有说不清的，先按 `grilling` 问，问清了再往下。
2. **开诊断单。** 一次派一个 `research` 工人（只读，不改代码）诊断列出的全部点。诊断要答：原因（文件:行、复现步骤、量出的数字、截图）、设计怎么规定、是哪张单引入的、建议修法和要拆几张单。
3. **逐条回应。** 回复 Owner 时，对这次发来的每一处各回一句，说清去向：诊断中、已开单（带单号）、不改（带理由），一处不漏。诊断回来后再回一次，把「诊断中」改成最终去向。
4. **问走哪条。** 诊断结论回来后，用 `python3 <skill-dir>/scripts/questions.py ask --reply choice --recommended <键> --reason <理由>` 问 Owner 这件事走「完整修法」还是「直接修」，带推荐和理由：影响面、Owner 是不是天天用、以前修过没好、工作量。每次都问：这是 `SKILL.md` 第 7 步「不问做法」和「同一类事第二次改提常设授权」两条的例外，不因它们省掉，也不改成常设授权。
5. **已说过的不再问。** Owner 已明确表示直接修、不用问的，照办，不再问，按直接修走。
6. **完整修法：并行审计划。** 领队按诊断写一份计划文件（列出拆出的单号和每张单的验收），同时派 2–3 个 `plan-review` 并行审这一份计划，每个带一个 `FOCUS`：计划能不能真的修好 Owner 说的每一处；范围有没有漏掉同一规则的其他地方；验收能不能证明修好。并行审用完整审查模式，按 `FOCUS` 侧重，每个问题照旧引 `file:line`；`PLAN` 写计划文件路径加这批单号。
7. **并行审的派法。** 同一张单的多个 `plan-review` 不能都用 `--issue`（第二个会撞名）：每个用 `--tag <单号>a`、`--tag <单号>b`、`--tag <单号>c`，prompt 首行写 `ISSUE=#<单号>`。三份结论是三条 `REVIEW PASS` 或 `REVIEW FAIL` 的 issue 留言，派工记录 `dispatch-<单号>.json` 每个角色只留最后一个；go.py 的 wait 不认这两种留言，领队自己在后台等这三条留言，三条都到了再往下走。
8. **取代做法复核。** 拆出的单的路径仍按 `DELIVERY.md` 的风险和阶段定；这次并行审取代这批单的做法复核（高风险时取代全路径的那一次 `plan-review`），不再另派。三份都 PASS（或按「必须改」改完）后，对这批单跑 `python3 <skill-dir>/scripts/ticket-gate.py --reviewed <单号…>` 再派；`WAKE.md` §2 的轻路径规则旁有指到这里的例外。
9. **独立验收。** 拆出的单全部合入后，派一个独立验收工人（不是实现者，也不是写测试的；用 `research`，只读），按 Owner 的原话（在本机的 `requests.json` 里）逐条验，一处一个结论，留言里不引原话，没验过的不报「修好了」。
10. **直接修。** 按诊断开修复单，路径仍按 `DELIVERY.md` 的风险分级和阶段走：开发期的普通或低风险走 light path，高风险或阶段是 `production` 的走 full path，不因为选了「直接修」就降级；只免掉完整修法额外加的几步（多份并行审计划、最后的独立验收）。
