# 角色标签与模型名部件（RoleTag / ModelName）

本目录提供看板统一的角色标签（`RoleTag`）与模型名（`ModelName` / `ModelTag`）共用展示部件。

## 1. 角色标签（RoleTag）

用于区分领队、普通工人以及评审人员的角色标识。

### 入参（RoleTagProps）

| 属性 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `role` | `AgentRole \| AgentRoleKind \| null` | - | 角色对象（含 `kind` 与 `word`）或角色种类名 |
| `agent` | `AgentWithRoleLike \| null` | - | 带有 `role` 或 `name` 的工人对象 |
| `name` | `string \| null` | - | 工人名称（如 `lead-alpha`、`x11`、`rv1325-2`），未提供 `role` 时自动推断 |
| `showLead` | `boolean` | `true` | 是否展示领队角色标签；为 `false` 且角色为领队时返回 `null` |
| `className` | `string` | - | 附加 CSS 类名 |
| `children` | `ReactNode` | - | 自定义展示文字，未提供时使用规范角色词 |

### 外观规范

- **领队**：采用唯一实心底色标签（`.rtag.lead`），深色底（`--ink`）、反色文字（`--paper`）。
- **工人**：采用描边标签（`.rtag.worker`），中性灰文字（`--ink-2`），无填充底色。
- **评审**：采用描边标签（`.rtag.reviewer`），中性灰文字（`--ink-2`），无填充底色。
- **辅助或未识别工人**：不渲染标签。

---

## 2. 模型名（ModelName / ModelTag）

用于展示工人或领队运行的大模型名称，包含模型家族与色彩档位属性。

### 入参（ModelNameProps）

| 属性 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `model` | `string \| null` | - | 模型名称文本（如 `Opus 5.5`、`Gemini 3.8 Flash (High)`） |
| `row` / `agent` | `ModelRowLike \| null` | - | 包含 `harness`、`model`、`kind`、`cross` 属性的行对象 |
| `children` | `ReactNode` | - | 自定义子节点文字，未提供时优先使用格式化名称或 `model` |
| `className` | `string` | - | 附加 CSS 类名 |
| `showCross` | `boolean` | `true` | 跨模型运行时是否附带悬停提示文字 |

### 外观与行为规范

- 已知模型：渲染带有 `.mdl` 类名的标签元素，包含 `data-family` 与 `data-tier` 属性，背景保持透明，字色使用中性辅助灰（`--ink-2`）。
- 未知模型：作为普通纯文本呈现，不添加 `.mdl` 类名与家族属性。
- 跨模型标识：当检测到跨模型运行且开启 `showCross` 时，设置 `title="跑的不是自家模型"`。

---

## 3. 用到它的画面

- **项目页**：工人清单（`WorkerRow`）、任务执行链（`task-agents`）、详情侧栏（`sheet`）。
- **工作台**：页头领队信息栏、对话消息发送方标识。
- **首页**：领队卡片与待办任务列表中的执行人员标注。
- **角色配置页**：全站预设角色与对应模型列表。
