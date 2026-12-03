import { spawnSync } from "node:child_process";
import { pathToFileURL } from "node:url";
import { realpathSync } from "node:fs";

export const TESTED_TREE_TITLE = "ci-tested-tree";

// 记录的正文：`tree <树> mode <模式>`（#1712）。旧记录只有 `tree <树>`，没有模式，mode 为空串。
export function parseTestedTree(message) {
  const match = /^tree (\S+)(?: mode (\S+))?/.exec(String(message || "").trim());
  return match ? { tree: match[1], mode: match[2] || "" } : null;
}

// needMode（#1712）：只认这个模式的记录。main 推送的 drive 跳过只认 "full"，pr 模式的记录不算。
export async function verifiedOnPullRequest({
  sha,
  tree,
  repo,
  token,
  apiUrl = "https://api.github.com",
  workflowPath = ".github/workflows/ci.yml",
  fetchImpl = fetch,
  needMode = "",
}) {
  const get = async (path) => {
    const response = await fetchImpl(`${apiUrl}${path}`, {
      headers: {
        Accept: "application/vnd.github+json",
        Authorization: `Bearer ${token}`,
        "X-GitHub-Api-Version": "2022-11-28",
      },
    });
    if (!response.ok) throw new Error(`GET ${path}: HTTP ${response.status}`);
    return response.json();
  };
  try {
    const pulls = await get(`/repos/${repo}/commits/${sha}/pulls`);
    const pr = (Array.isArray(pulls) ? pulls : []).find(
      (item) => item?.merge_commit_sha === sha && item?.merged_at,
    );
    if (!pr) return { verified: false, reason: `${sha.slice(0, 7)} 不是从 PR 合入的` };
    const head = pr.head?.sha;
    const runs = await get(
      `/repos/${repo}/actions/runs?event=pull_request&head_sha=${head}&status=success&per_page=30`,
    );
    const passed = (runs?.workflow_runs || [])
      .filter((run) => run.conclusion === "success" && run.path === workflowPath && run.head_sha === head)
      .sort((a, b) => b.id - a.id);
    if (!passed.length) return { verified: false, reason: `PR #${pr.number} 的头 ${head?.slice(0, 7)} 没有通过的 CI` };
    let weaker = null;
    for (const run of passed) {
      const jobs = await get(`/repos/${repo}/actions/runs/${run.id}/jobs?per_page=50`);
      const test = (jobs?.jobs || []).find((job) => job.name === "test" && job.conclusion === "success");
      if (!test) continue;
      const notes = await get(`/repos/${repo}/check-runs/${test.id}/annotations?per_page=50`);
      const records = (Array.isArray(notes) ? notes : [])
        .filter((note) => note.title === TESTED_TREE_TITLE)
        .map((note) => parseTestedTree(note.message))
        .filter((record) => record && record.tree === tree);
      const match = records.find((record) => !needMode || record.mode === needMode);
      if (match) {
        return {
          verified: true,
          mode: match.mode,
          reason: `这次合入的树 ${tree.slice(0, 7)} 已在 PR #${pr.number} 的 CI（run ${run.id}）里通过`,
        };
      }
      if (records.length && !weaker) weaker = { run, record: records[0] };
    }
    if (weaker) {
      return {
        verified: false,
        mode: weaker.record.mode,
        reason: `PR #${pr.number} 的 CI（run ${weaker.run.id}）按「${weaker.record.mode || "旧规则"}」测过这棵树，不是「${needMode}」，不够跳过`,
      };
    }
    return {
      verified: false,
      mode: "",
      reason: `PR #${pr.number} 通过的 CI 检查的不是这棵树（合入前 main 又前进了，或是旧规则的 run）`,
    };
  } catch (error) {
    return { verified: false, reason: `查 PR 的 CI 出错：${error?.message || error}` };
  }
}

function runningAsCli() {
  const entry = process.argv[1];
  if (!entry || !entry.endsWith("ci-tested-tree.mjs")) return false;
  try {
    return import.meta.url === pathToFileURL(realpathSync(entry)).href;
  } catch {
    return true;
  }
}

const git = (args) => {
  const result = spawnSync("git", ["--no-pager", ...args], { encoding: "utf8" });
  if (result.error) throw result.error;
  return result.stdout.trim();
};

async function main() {
  const sha = process.env.HEAD_SHA || git(["rev-parse", "HEAD"]);
  const tree = process.env.TREE || git(["rev-parse", "HEAD^{tree}"]);
  const repo = process.env.GITHUB_REPOSITORY || "";
  const token = process.env.GITHUB_TOKEN || "";
  const apiUrl = process.env.GITHUB_API_URL || "https://api.github.com";

  const result = await verifiedOnPullRequest({ sha, tree, repo, token, apiUrl });
  if (process.argv.includes("--json")) {
    process.stdout.write(JSON.stringify(result) + "\n");
  } else {
    process.stdout.write(result.verified ? "true\n" : "false\n");
  }
}

if (runningAsCli()) {
  main().catch((error) => {
    console.error(error.message || error);
    process.exit(1);
  });
}
