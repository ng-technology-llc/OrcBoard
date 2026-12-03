# 公开仓库网页侧巡查（`tools/public_audit.py`）

本文档说明 `tools/public_audit.py` 的巡查范围、运行周期，以及每一项发现问题时的处理方法。

## 巡查范围与用法

在仓库检出根目录下运行：

```sh
python3 -I tools/public_audit.py
```

工具从检出的 `origin` 远端解析所属的 GitHub 仓库，只发起只读的 `gh`（REST 与 GraphQL）请求，不修改仓库内容、工单、评论或设置。输出中不会出现命中的原词、正文原文或附件内容，仅报告位置、类别与条数。

前提条件：

- 本机已通过 `gh auth login` 登录且具备公开仓库只读权限。
- 隐私扫描名单已按 [testing.md](testing.md) 放置于 `~/.config/orcboard/privacy-terms.json`（权限 `600`）或通过环境变量 `PRIVACY_TERMS` 注入；本工具不接受仅跑通用规则。

工具逐项输出以下 6 项结果：

1. **仓库可见性**：报告当前仓库为「公开」或「私有」（只报告，不判错）。
2. **强推记录**：读取 `repos/<owner>/<repo>/activity` 中的 `force_push` 记录，列出被强推的引用、时间与被顶掉的提交号。
3. **历史版本与标题**：通过 GraphQL 读取全部工单（`Issue`）、合并请求（`PullRequest`）、工单与合并请求评论（`IssueComment`）、评审正文（`PullRequestReview`）、代码行评论（`PullRequestReviewComment`）、提交评论（`CommitComment`）的每一版 `userContentEdits`（含当前正文），以及当前标题与 `RenamedTitleEvent` 中的历史标题，全部送入 `skills/lead/scripts/privacy_scan.py text` 扫描。已在网页端删掉且内容为空、带 `deletedAt` 的旧版本计入「已删的版本」条数，不判为问题。
4. **附件链接**：扫描上述全部内容的当前正文、历史版本与标题，检查是否存在 GitHub 上传图片或附件地址（`user-attachments`、`githubusercontent.com` 下带 `assets` 的路径、`user-images.githubusercontent.com/<数字>/...`、以及 `github.com/<owner>/<repo>/assets/...` 与 `files/...`）。
5. **仓库设置**：对照 `config/public-repo-expect.json` 逐项核对：
   - 密钥扫描（`secret_scanning`）与推送保护（`secret_scanning_push_protection`）均已开启；
   - Actions 默认权限（`default_workflow_permissions`）为只读（`read`），且不允许工作流批准合并请求（`can_approve_pull_request_reviews` 为 `false`）；
   - 仓库变量中不存在 `CI_RUNNER` 等禁止项；
   - `main` 与 `dev` 分支均已开启保护；
   - 发言限制（`interaction_limits`）为「仅协作者」（`collaborators_only`）且距离到期多于 30 天；
   - 讨论区（`has_discussions`）处于关闭状态。
6. **参与账号**：核对全部分支提交的作者（`author`）与提交人（`committer`）、工单／合并请求／评论／评审／代码行评论／提交评论的作者，以及强推与建分支事件的操作人，均在 `config/public-repo-expect.json` 的 `accounts` 名单内；提交作者或提交人为空（未关联任何 GitHub 账号）也计为问题。

退出码：

- `0`：全部通过；
- `1`：至少存在一项问题；
- `2`：命令行参数错误、无法解析仓库、期望文件或名单不可用、`gh` 调用失败、返回格式异常或翻页未完成（出错时不会对未确认的项报告通过）。

## 运行频率

- **每批工单合入后**：在主检出上跑一次完整巡查，确认该批合入与网页操作未留下旧版本暴露、设置回退或意外账号。
- **每周定期**：每周固定跑一次巡查，用于及时发现发言限制临近到期、分支保护或安全设置被改动等长期漂移。

## 发现问题时的处理步骤

- **强推记录（`force_push`）有条目**：
  GitHub 上被强推顶掉的提交仍可通过提交号直接访问。先本地核对被顶掉提交里是否曾包含敏感内容或密钥；若包含，立即轮换对应凭据，并联系 GitHub Support 申请清理缓存与悬空提交对象；若仅为分支维护记录且确认无泄漏，由仓库 Owner 评估记录并关注后续不再强推受保护分支。
- **历史版本或标题命中隐私扫描**：
  1. 按输出中的位置（如工单 `#编号`、评论或评审链接／编号）和版本号（「第 N 版」）在 GitHub 网页打开对应条目。
  2. 点击右上角 `edited` 打开编辑历史，对带命中的旧版本执行删除单条历史（Delete revision）；若当前版本或标题也有命中，先编辑替换为脱敏文字，再删除带命中的旧版本；若旧标题（`RenamedTitleEvent`）有命中，需删除或联系 GitHub Support 清理对应历史事件。
  3. 删完后重跑 `python3 -I tools/public_audit.py`，确认命中清零且对应条目已计入「已删的版本」。
- **发现附件链接**：
  评论或正文改写后，已上传的附件地址仍可直接访问。按输出中的位置与版本号打开对应条目，在网页编辑并删除附件引用及带有该链接的旧版本；若附件内含敏感截图或日志，联系 GitHub Support 删除托管资产文件并轮换其中暴露的凭据，之后重跑工具确认。
- **仓库设置不一致**：
  由仓库 Owner 进入 GitHub 仓库 `Settings` 逐项恢复：
  - `Code security`：重新开启 Secret scanning 与 Push protection；
  - `Actions -> General`：将 Workflow permissions 改回 Read repository contents and packages permissions，取消勾选 Allow GitHub Actions to create and approve pull requests；
  - `Secrets and variables -> Actions -> Variables`：删除禁止的仓库变量（如 `CI_RUNNER`）；
  - `Branches`：恢复 `main` 与 `dev` 的分支保护规则；
  - `Moderation options -> Interaction limits`：将限制设为 Limit to prior contributors / collaborators only，或在距离到期不足 30 天时重新续期；
  - `General -> Features`：关闭 Discussions。
- **参与账号不在名单内或提交关联不到账号**：
  - 若出现意外账号：核实该账号是否为新加入的协作者或自动化机器人；属实且经 Owner 批准的，补充进 `config/public-repo-expect.json` 的 `accounts` 并合入；否则排查仓库协作者权限、PR 来源与分支操作记录。
  - 若出现作者或提交人为空的提交：核查该提交使用的 Git 邮箱（公开仓库须使用 `users.noreply.github.com` 地址）及推送来源；未合入的分支按规定重写并清查缓存，已合入 `main` 的按安全事件评估处理。
- **退出码为 `2`**：
  根据标准错误输出排查：核对 `gh auth status` 登录状态与网络连通性，确认 `config/public-repo-expect.json` 格式完整，并按 [testing.md](testing.md) 核对 `~/.config/orcboard/privacy-terms.json` 权限为 `600` 或已注入 `PRIVACY_TERMS`。
