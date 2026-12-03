# 领队的 questions.json

领队要 Owner 定一件事时，把题写进项目协作目录里的 `questions.json`，看板直接读它出答题卡。
这份文档是这个文件的格式说明；`lead_questions.py` 按这里的规则读和校验。

## 文件格式（v1，两边都按这份写）

位置：项目主检出的协作目录里，`<coord-dir>/questions.json`（`<coord-dir>` 是 `.claude/coord/`，没有就是 `.scratch/coord/`）。

只有领队写这个文件，看板只读。写的时候先写临时文件再改名（原子替换），保证看板读不到写了一半的内容。

```json
{
  "version": 1,
  "updated_at": "2026-01-05T10:00:00+00:00",
  "lead": {"name": "lead-orcboard", "pane": "wP:pM4"},
  "questions": [
    {
      "id": "Q5",
      "title": "图书角是否在周末开放",
      "body": "给 Owner 看的题面，markdown，可以多段。",
      "reply": "choice",
      "options": [
        {"key": "A", "label": "开放", "detail": "周末安排一人值班。"},
        {"key": "B", "label": "不开放", "detail": "只在工作日开。"}
      ],
      "recommended": "A",
      "reason": "推荐理由，markdown。",
      "asked_at": "2026-01-05T09:00:00+00:00",
      "status": "open",
      "answer": null,
      "answered_at": null
    }
  ]
}
```

字段：
- `version`：整数，现在是 1。看板不认识的版本当作读不懂。
- `updated_at`：ISO 8601，带时区。
- `lead.pane`：写这个文件的领队所在的 Herdr pane。看板只在它等于项目当前领队的 pane 时才用这个文件（换了领队、文件还是旧领队写的，就不用）。`lead.name` 只用来显示。
- `questions[]`：领队问过 Owner、还要留在记录里的题。每道题：
  - `id`：这个项目里唯一、不变的编号（例如 `Q5`）。同一道题重问、换说法，都还是这个 `id`。
  - `title`：一句纯文字标题，不带路径、代码引用和半角冒号。
  - `header`：可选，卡顶的题头标签，不超过 12 个字；缺省或空串就不出标签。超过 12 个字整个文件读不懂。
  - `body`：题面，markdown。可以为空串。
  - `reply`：`choice`（从 `options` 里选，也允许 Owner 自己写）、`text`（只能自己写，`options` 为空）、`fixed`（只要 Owner 回一句固定的话，那句话是 `options[0].label`，例如「继续」）。
  - `options[]`：`key`（`A`、`B`…，同一题内唯一）、`label`（选项的名字，卡上按编号写在前面）、`detail`（可选，markdown，卡上写在名字下面一行）。
  - `recommended`：推荐选项的 `key`，没有推荐就是 `null`。
  - `reason`：推荐理由，markdown，可以为空串。
  - `asked_at`：第一次问的时间，ISO 8601，带时区。
  - `status`：`open`（在等 Owner 回）、`answered`（Owner 回了，领队已记下）、`withdrawn`（领队不再问了）。
  - `answer`：`status` 是 `answered` 时是 Owner 的回答原文，否则 `null`。
  - `answered_at`：同上，ISO 8601 或 `null`。
- 不认识的字段一律忽略（以后加字段不用升版本）。

约定：
1. 领队每次要 Owner 定一件事，先把题写进这个文件（`status: open`），再在回复里用大白话问。回复怎么写不再影响看板出不出卡。
2. Owner 在看板上答题时，看板往这份文件所属领队的 pane 发一行。选择题是 `回答 <id>「<title>」：<key>（<label>）`。点推荐选项，或只输入 ok、OK、好、好的、可以、行、同意（去掉头尾空白和标点之后只剩这一个词），发出推荐选项的 key 和 label，不带理由。没有推荐时，这些词按输入原文发送。自行填写的回答按原文发送。领队收到后把题目改成 `answered`，填上 `answer` 和 `answered_at`。Owner 在终端里回答的，领队同样记下。
3. 看板出卡只看 `status: open` 的题；`answered` 和 `withdrawn` 不出卡。发出回答之后、文件变成 `answered` 之前，这张卡留在看板上，显示「已发给领队，待其确认」，不能再发。
4. 文件不存在：这个项目还没用这份文件，看板仍从回复里认题，每张卡标明「来自对话，未在问题文件中登记」。文件存在但读不懂（不是合法 JSON、版本不认识、缺必填字段、`id` 重复）：同样退回回复里的卡并标明，同时在这个项目上显示读不懂的原因（`questions_file.error`）。退回会把原因留在页面上，不是静默的。
5. 领队技能里现有的 `questions.md` 是给人看的；它和这个文件谁生成谁，由领队技能定。

## 看板怎么用它

`lead_questions.py` 提供三个函数：

- `parse(text)`：校验文件内容，返回 `(结果, 原因)`。原因是 `None` 表示合法；不合法时结果里没有题。整个文件要么全部通过，要么全部不通过，不会只留下好的那几道。
- `load(path)`：读文件再校验。文件不存在返回 `(None, None)`，表示这个项目还没用新办法（约定 4）。
- `cards(结果)`：把 `status` 为 `open` 的题变成答题卡数据，顺序和文件一致。

卡片字段和现有答题卡一致，`ask_id` 与 `card_key` 都是 `file:<id>`，所以和旧办法算出来的 id 不会撞。`reply` 和卡片种类的对应：

| `reply` | 卡片 `kind` | 选项 |
| --- | --- | --- |
| `choice` | `choice` | 每个选项 `{label: key, reply: "选 <key>：<label>"}` |
| `fixed` | `choice` | 只有一项 `{label: 那句话, reply: 那句话}` |
| `text` | `input` | 没有选项，只有一个输入框 |

卡片上存的选项 reply 仍是上表那一列。发出去的时候，选择题改成 `<key>（<label>）`，不带「选」和理由。

## 看板每轮怎么读它（#414）

- 轮询（`server.py` 的 `Poller`）每一轮，对每个有领队的项目在它的协作目录里找 `questions.json`：两个目录都有就用修改时间新的那个。文件没变（路径、修改时间、大小都一样）就不重新解析。
- 读到的结果放在 `facts["lead_questions"]`，每个项目是 `present`（有没有文件）、`error`（读不懂的原因，没有就是 `null`）、`lead_pane`、`updated_at`、`cards`（开着的题对应的卡片数据）。读不懂只落到这个项目的 `error` 里，不影响别的项目，也不让这一轮失败。
- 看板给每个项目的 `lead` 加一个只读字段 `questions_file`：`present`、`error`、`updated_at`、`lead_pane`、`mine`（文件里的 `lead.pane` 等于这个领队当前的 pane）、`open`（开着的题数）。没有文件时 `present` 为 `false`，其余为 `null` / `false` / `0`。
- 协作目录的位置存进状态文件的 `coord_dirs`（#429）。看板重启后，慢采集还没跑完之前就用存着的位置读这个文件，不用等几分钟；慢采集给出新的位置后以新的为准。
- 文件可读，且 `lead.pane` 等于项目当前领队的 pane 时，答题卡换成文件里开着的题，不再从回复里出。题号是每个领队自己编的。另一位领队的回复里，题号和标题都相同才算同一道题，不再出卡；只是题号相同、标题不同的，仍从回复出卡。没有文件，或文件读不懂时，仍从回复出卡，并标明「来自对话，未在问题文件中登记」，读不懂的原因留在 `questions_file.error`。看板从不写这个文件。

## 从文字里猜出来的题（#681）

简报模型会从领队的自由文字里推出题（`lead_ask_records` 里带 `quote`、没有 `q` 的记录）。规则：

- 领队的问题文件可用（文件存在、读得懂、`lead.pane` 是这位领队，即 `board.file_answer_cards` 不返回 `None`）时，问题文件是唯一来源：推出来的题不出卡、不计入「待你回答」，领队那一行的问题文字（`lead.question`）也只取文件里的题或确定的等待（终端对话框、终端批准、Herdr 的 blocked），不再取推出来的题或回复里带问号的句子。这时不再写新的推断记录；已有的未清记录在看板第一次看到文件可用时一次清掉，原因记为 `questions_file`，同时在 server.log 写一行（`#681 <项目>: questions.json in use, cleared …`）。看板启动后的第一轮就是这次迁移。
- 答题接口同样把关：文件可用时，`/api/answer`（单题和成批）只接受 `file:<id>` 的回答，别的一律按「问题已更新」拒绝，不往领队窗格发字。
- 没有可用的问题文件时，推出来的题照旧兜底出卡，但会失效：
  - 简报的 `resolved` / `withdrawn` 照旧清掉（`chat_answered` / `lead_withdrawn`）；
  - 存着的简报不再列出这道题时清掉（`lead_no_longer_asks`）；
  - 从领队提问那条消息算起超过 24 小时（`INFERRED_ASK_SECONDS`）清掉（`expired`）。
- 领队请 Owner 自己动手（「请你运行下面这条命令。」「请在终端运行这条命令」）不是题：简报把它写进 `operate`（一句话，做什么），不写成「是否执行…」的是非题；旧简报里还挂着的这类题，在下一份简报里按 `operate_request` 清掉，看板也不再据此出卡。看板把 `operate` 显示成领队的「待你操作：…」（领队进待你决定，不计入待你回答，不出卡）；Owner 在那之后发过话、或简报已超过 24 小时，就不再显示。判断「请你动手」看的是领队原句（ask 的 `quote`），见 `infer.asks_owner_to_operate`。
