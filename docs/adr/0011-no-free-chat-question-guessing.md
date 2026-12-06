# 看板禁止从自由对话或简报回复猜测题目

看板不再从领队的自由对话或简报回复中猜测、抽取或续传待回答问题；「待你回答」卡片一律以结构化 `questions.json` 与终端工具提问／审批为唯二来源。2026-12-05 定。

## 背景

- 看板早期为了兼容还没有写 `questions.json` 的领队，维护了两套从文本猜题的逻辑：一套基于正则从领队回复和固定写法里抽取问题，另一套让简报模型从自由对话里归纳 `asks` 与 `waiting_on_owner`，并配合聊天回答解析回写 `lead_answered` 与 `lead_ask_records`。
- 随着 `questions.json` 和终端钩子／屏幕对话框 `AskUserQuestion` 落地，猜题链路不仅多余，还经常在领队总结现状、引用别的项目问题或重述进度时误出待答卡，打断 Owner 判断，并在 `questions.json` 缺失或暂不可读时悄悄退回旧链路。
- 简报里的 `headline`、`done`、`next` 与请 Owner 动手的 `operate`（`asks_owner_to_operate` / `operate_text`），以及用于非提问工单阻塞标记的 `parse_lead_waiting`（「在等你、现在不用回的：」）本身不依赖猜题，仍需要保留。

## 决定

- 彻底删除自由聊天与文本猜题模块 `domain/lead_asks.py` 与 `domain/question_text.py`，以及看板装配、轮询、发话、追踪和采集中的全部猜题与退回路径。
- `infer.py` 的 `brief_lead`、`REPORT_SYSTEM` 与 `REPORT_SCHEMA` 不再让模型输出或续传 `asks`、`waiting_on_owner`、`resolved`、`withdrawn`；简报仅输出 `headline` 与 `operate`（以及既有的 `done`、`next`），`waiting_on_owner`、`asks`、`cleared` 仅作兼容字段固定输出空值。
- 待你回答卡片与问题行仅有两个来源：
  1. 项目协作目录里有效且属于现任领队的 `questions.json`（`file:<id>`）；
  2. 领队在终端停下等待的 `AskUserQuestion` 选择框（钩子、会话记录或屏幕识别）以及终端工具审批（`terminal_approval`）。
- `questions.json` 缺失、读不懂或不属于现任领队时，绝不退回从领队回复或历史 `lead_ask_records` 出卡，仅保留 `questions_file.error` 提示；`/api/answer` 对非 `file:<id>` 或无可用 `questions.json` 的请求直接拒绝并返回 409。
- 保留 `owner_answers.parse_lead_waiting` 解析「在等你、现在不用回的：」作非提问工单阻塞标记，保留 `brief_lead` 的 `headline`、`done`、`next` 与 `operate`。

## 为什么

- 单一事实源：题目生命周期（提出、改写重问、回答确认、撤回）由领队通过原子替换 `questions.json` 显式控制，终端阻断由真实工具等待触发，不再靠自然语言猜意图。
- 消除误报与隐式退回：避免正常汇报、转述或残留状态继续吐出过时待答卡，也避免提问文件出错时被退回猜题掩盖问题。
- 简化简报与持久化路径：简报模型聚焦进度总结与操作提示，减少提示词长度和错漏。

## 放弃了什么

- 保留正则或模型猜题作为 `questions.json` 缺失时的兜底：这会让旧格式继续存活，且在文件短暂不可读时制造重复或错误卡片。
- 一并删除 `/api/board` 的 `waiting_on_owner`、`waiting_answered`、`asks` 等兼容字段或历史 `state.json` 里的 `lead_ask_records` / `lead_answered` 字段：前后端和既有状态文件仍在读取这些键名，服务端改为空值或停读停写即可兼容过渡，不在此处改动前端界面或破坏旧状态读取。

## 后果

- 领队若要让看板出待答卡，必须按 `docs/lead-questions-file.md` 写入 `questions.json`，或在终端触发 `AskUserQuestion`。
- `state.json` 中历史遗留的 `lead_ask_records` 原样保留不改写，但运行时不再读取或出卡；`/api/reply` 与轮询不再从聊天文本推断并写入 `lead_answered`。
