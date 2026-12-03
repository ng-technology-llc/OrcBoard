# 模型设置对话框（overlays/models）

看板自己用的模型（领队简报、回复概括、通俗标题、工单摘要、任务推断、发送前整理、备用模型）的设置对话框。负责单：S23。

## 入口与挂载

- 地址 `#models`。左栏底部「模型设置」、窄屏「更多」抽屉都调用 `navigate('#models')`。
- 由 `app/OverlayHost.tsx` 按 `app/registry.ts` 收到的 `overlays/*/index.ts` 挂载（`open: 'route'`），叠在原画面上。
- 关闭（Esc、关闭、点遮罩）时对话框发出 `ab-overlay-close` 事件（detail 为 `models`），由 `app/OverlayHost.tsx` 执行 `navigateBack()`，回到打开它的原画面；直接以地址打开时无历史，退回首页。
- 外框经 `ui/src/ui/Sheet`（#1662）：≥1024 居中浮卡，窄于 1024 底部升起的全高面板，外框取值在 `models.css`，和存储清理同一个样子；不直接引用 Radix；弹层不引用 `app/`（所以关闭由宿主做）。

## 数据

- 读：`GET /api/models`，契约 `docs/contract/schemas/endpoints/models.schema.json`。任务名与说明取回包的 `label`、`note`，不在代码里写死。
- 写：`POST /api/models`，选模型的请求体只有 `{ job, model }`。改动先乐观更新，失败回滚并写「保存失败，设置未改动。」。
- 自定义地址（#1420）：七项下面一块，三栏（地址、模型名、超时），请求体 `{ direct: { url, model, timeout } }`；地址留空再保存就是清空，回包的 `direct_reverted` 列出退回默认模型的用途。密钥不进界面：只显示 `direct.key_set` 对应的一行「密钥：已配置」或「密钥：未配置，在终端执行」加命令；没有地址时显示一块说明（`data-direct-key="pending"`）：「密钥：不在页面填写，放在系统钥匙串，在终端执行」加同一条命令，不说有没有配置。
- 远程访问（`board.access.remote`）时七项下拉照样能选；「自定义地址」四栏只读、保存键停用，块下写一次「自定义地址的四栏只能在本机修改」（#2601）。断线时下拉和四栏都停用。

## 文件

| 文件 | 作用 |
| --- | --- |
| `index.ts` | 弹层登记（`defineOverlay`，`id: 'models'`） |
| `models.css` | 外框：居中浮卡、全高底部面板的取值（#1662） |
| `ModelsDialog.tsx` | 对话框：顶部提示与「工人用的模型」链接、七项用途、页底默认模型、保存与远程时自定义地址只读 |
| `ModelJobRow.tsx` | 一项用途：名字、说明、直连缺失与备用同模型的说明、下拉框、统计行、「起使用」行 |
| `DirectAddress.tsx` | 「自定义地址」一块：三栏、保存键、密钥状态一块、保存结果与退回的用途 |
| `directApi.ts` | 保存自定义地址的请求（`POST /api/models`，`{ direct }`） |
| `direct-address.e2e.ts` | 自定义地址的端到端用例（保存、清空、密钥状态、远程只读） |
| `modelsText.ts` | 纯函数：平均耗时、统计行、分组、乐观更新、自定义地址的请求体与文字 |
| `modelsText.test.ts` | 纯函数单测 |
| `models.e2e.ts`、`models-save.e2e.ts` | 端到端用例，标题带验收编号（`B-resources-NNN`） |
| `modelsHarness.ts` | 端到端假后台（读本目录 `scenes/models-*.json`，按契约严格校验；看板底稿用 `../resources/scenes/board-idle.json`） |
| `scenes/` | `GET /api/models` 的完整回包场景（default、direct、direct-key、direct-missing、failures、long、names），只含契约里有的字段 |

## 用到它的画面

无。只由 `app/Shell.tsx` 的弹层宿主挂载。
