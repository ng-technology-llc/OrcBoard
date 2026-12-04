"""tests/support/fake_github.py：测试用的假 gh（#56）。

世界里的仓库名、作者名、正文都是现编的。
"""

import json
import shutil
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

import ci_queue
from tests.support import fake_github as fg
from tests.support.run import clear_fakes, run

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "lead" / "scripts"

HEAD = "1111111111111111111111111111111111111111"
OTHER = "2222222222222222222222222222222222222222"
WRONG = "9999999999999999999999999999999999999999"

ISSUE_7 = "repos/{owner}/{repo}/issues/7"

COMMENT_FIELDS = {"id", "author", "authorAssociation", "body", "createdAt", "includesCreatedEdit", "isMinimized",
                  "minimizedReason", "reactionGroups", "url", "viewerDidAuthor"}
ROLLUP_FIELDS = {"__typename", "completedAt", "conclusion", "detailsUrl", "name", "startedAt", "status",
                 "workflowName"}

# 看板按编号批量查单子的那一种查询，照 watcher.py 的 _fetch_graphql_issues 拼。
ISSUE_FIELDS = ("{ __typename ... on Issue { number title state url closedAt updatedAt stateReason "
                "labels(first: 20) { nodes { name } } } }")
GRAPHQL_QUERY = ("query($owner: String!, $name: String!) { repository(owner: $owner, name: $name) { "
                 f"i7: issueOrPullRequest(number: 7) {ISSUE_FIELDS} "
                 f"i12: issueOrPullRequest(number: 12) {ISSUE_FIELDS} "
                 f"i404: issueOrPullRequest(number: 404) {ISSUE_FIELDS} "
                 "} }")


def relay_module():
    if str(SCRIPTS) not in sys.path:
        sys.path.append(str(SCRIPTS))
    import relay

    return relay


def head_and_body(out):
    """`gh api -i` 的标准输出拆成 (第一行, 头, 正文)。"""
    head, _, body = out.partition("\n\n")
    first, *lines = head.split("\n")
    headers = {}
    for line in lines:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    return first, headers, body


class FakeGithubCase(unittest.TestCase):
    def setUp(self):
        self.addCleanup(clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="fake-github-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.state = fg.new_world(self.tmp / "world" / "state.json")
        fg.install_fake_gh(self.state)

    def gh(self, *args, stdin=None, env=None):
        return run(["gh", *args], cwd=self.tmp, stdin=stdin, env=env)

    def gh_json(self, *args):
        done = self.gh(*args)
        self.assertEqual(done.code, 0, done.err)
        return json.loads(done.out)

    def seed(self):
        """单 7（三条留言）、单 8、合并请求 12（头提交 HEAD，检查 test 成功）、运行 11（一个任务失败）。"""
        fg.add_issue(self.state, 7, title="Seven", body="seven body", labels=("bug",),
                     created_at="2026-01-01T00:00:07Z")
        for index, author in enumerate(("alice-demo", "bob-demo", "carol-demo"), start=1):
            fg.add_comment(self.state, 7, author=author, body=f"note {index}",
                           created_at=f"2026-01-02T00:00:0{index}Z")
        fg.add_issue(self.state, 8, title="Eight", created_at="2026-01-01T00:00:08Z")
        fg.add_pr(self.state, 12, title="Fix seven", head_ref="issue-7", head_sha=HEAD, body="Closes #7",
                  checks=[("test", "completed", "success")], closes=[7], files=["a.py", "docs/b.md"])
        fg.add_run(self.state, 11, name="CI", head_sha=HEAD, branch="dev", conclusion="failure",
                   jobs=[("test", "success"), ("drive", "failure")], log_failed="drive\tstep\tboom\n")


class DocumentedFormsTest(FakeGithubCase):
    """「真实数据的样子」里列的每一种写法各调一次：退出码和字段名。"""

    def setUp(self):
        super().setUp()
        self.seed()

    def test_issue_forms(self):
        view = self.gh_json("issue", "view", "7", "--json",
                            "body,comments,state,url,number,title,labels,updatedAt,createdAt,"
                            "closedByPullRequestsReferences")
        self.assertEqual(set(view), {"body", "comments", "state", "url", "number", "title", "labels", "updatedAt",
                                     "createdAt", "closedByPullRequestsReferences"})
        self.assertEqual(view["state"], "OPEN")
        self.assertEqual([label["name"] for label in view["labels"]], ["bug"])

        body = self.gh("issue", "view", "7", "-R", "example-org/demo", "--json", "body", "--jq", ".body")
        self.assertEqual((body.code, body.out), (0, "seven body\n"))
        state = self.gh("issue", "view", "7", "--repo", "example-org/demo", "--json", "state", "--jq", ".state")
        self.assertEqual((state.code, state.out), (0, "OPEN\n"))

        listed = self.gh_json("issue", "list", "--repo", "example-org/demo", "--state", "open", "--label", "bug",
                              "--limit", "1000", "--json", "number,title,closedAt,stateReason")
        self.assertEqual(listed, [{"number": 7, "title": "Seven", "closedAt": None, "stateReason": ""}])
        listed = self.gh_json("issue", "list", "-R", "example-org/demo", "--state", "all", "--json", "number")
        self.assertEqual(listed, [{"number": 8}, {"number": 7}])

        comment = self.gh("issue", "comment", "8", "--body", "a note")
        self.assertEqual(comment.code, 0, comment.err)
        self.assertRegex(comment.out, r"^https://github\.com/example-org/demo/issues/8#issuecomment-\d+\n$")

        closed = self.gh("issue", "close", "8", "--comment", "done here")
        self.assertEqual(closed.code, 0, closed.err)

    def test_pr_forms(self):
        view = self.gh_json("pr", "view", "12", "--json",
                            "state,mergedAt,headRefOid,comments,body,statusCheckRollup,mergeCommit,isDraft,mergeable")
        self.assertEqual(view["state"], "OPEN")
        self.assertIsNone(view["mergedAt"])
        self.assertIsNone(view["mergeCommit"])
        self.assertEqual(view["headRefOid"], HEAD)
        self.assertEqual((view["isDraft"], view["mergeable"]), (False, "MERGEABLE"))
        self.assertEqual(len(view["statusCheckRollup"]), 1)
        rollup = view["statusCheckRollup"][0]
        self.assertEqual(set(rollup), ROLLUP_FIELDS)
        self.assertEqual((rollup["__typename"], rollup["name"], rollup["status"], rollup["conclusion"]),
                         ("CheckRun", "test", "COMPLETED", "SUCCESS"))
        self.assertEqual(self.gh_json("pr", "view", "12", "--repo", "example-org/demo", "--json", "state"),
                         {"state": "OPEN"})

        listed = self.gh_json("pr", "list", "--head", "issue-7", "--state", "open", "--limit", "5", "--json",
                              "number,headRefName,baseRefName,closingIssuesReferences,title,url,createdAt")
        self.assertEqual(len(listed), 1)
        self.assertEqual(set(listed[0]), {"number", "headRefName", "baseRefName", "closingIssuesReferences",
                                          "title", "url", "createdAt"})
        self.assertEqual((listed[0]["number"], listed[0]["baseRefName"]), (12, "dev"))
        self.assertEqual([ref["number"] for ref in listed[0]["closingIssuesReferences"]], [7])
        merged = self.gh_json("pr", "list", "-R", "example-org/demo", "--state", "merged", "--limit", "20",
                              "--search", "closes #7", "--json", "number,mergedAt,body,closingIssuesReferences")
        self.assertEqual(merged, [])

        diff = self.gh("pr", "diff", "12", "--name-only")
        self.assertEqual((diff.code, diff.out), (0, "a.py\ndocs/b.md\n"))

        fg.add_pr(self.state, 13, title="Other", head_ref="issue-8", head_sha=OTHER)
        merge = self.gh("pr", "merge", "13", "--squash", "--match-head-commit", OTHER)
        self.assertEqual(merge.code, 0, merge.err)

    def test_run_forms(self):
        listed = self.gh_json("run", "list", "--commit", HEAD, "--branch", "dev", "--event", "push", "--limit", "5",
                              "--json", "databaseId,conclusion,name,attempt")
        self.assertEqual(listed, [{"databaseId": 11, "conclusion": "failure", "name": "CI", "attempt": 1}])
        listed = self.gh_json("run", "list", "--commit", HEAD, "--json", "workflowName,status")
        self.assertEqual(listed, [{"workflowName": "CI", "status": "completed"}])

        jobs = self.gh_json("run", "view", "11", "--json", "jobs")["jobs"]
        self.assertEqual([(job["name"], job["status"], job["conclusion"]) for job in jobs],
                         [("test", "completed", "success"), ("drive", "completed", "failure")])
        self.assertEqual(set(self.gh_json("run", "view", "11", "--json", "jobs,conclusion")), {"jobs", "conclusion"})
        self.assertEqual(self.gh_json("run", "view", "11", "--json", "headSha,attempt"),
                         {"headSha": HEAD, "attempt": 1})
        self.assertEqual(self.gh_json("run", "view", "11", "--json", "headBranch"), {"headBranch": "dev"})
        log = self.gh("run", "view", "11", "--log-failed")
        self.assertEqual((log.code, log.out), (0, "drive\tstep\tboom\n"))

        rerun = self.gh("run", "rerun", "11", "--failed")
        self.assertEqual(rerun.code, 0, rerun.err)

    def test_repo_and_rest_forms(self):
        self.assertEqual(self.gh_json("repo", "view", "--json", "nameWithOwner"), {"nameWithOwner": "example-org/demo"})

        state = self.gh("api", ISSUE_7, "--jq", ".state")
        self.assertEqual((state.code, state.out), (0, "open\n"))

        pull = self.gh("api", "-i", "-H", 'If-None-Match: W/"0000"', "repos/{owner}/{repo}/pulls/12")
        self.assertEqual(pull.code, 0, pull.err)
        first, headers, body = head_and_body(pull.out)
        self.assertEqual(first, "HTTP/2.0 200 OK")
        self.assertRegex(headers["etag"], r'^W/"[0-9a-f]+"$')
        self.assertEqual(headers["x-ratelimit-remaining"], "4998")
        self.assertIn("x-ratelimit-reset", headers)
        self.assertEqual(json.loads(body)["head"]["sha"], HEAD)

        listed = self.gh_json("api", "repos/example-org/demo/issues?state=all&sort=updated&direction=desc&per_page=1")
        self.assertEqual([item["number"] for item in listed], [12])
        fg.add_issue(self.state, 3, title="Old", state="CLOSED", created_at="2025-01-01T00:00:00Z")
        fg.add_issue(self.state, 4, title="Older", state="CLOSED", created_at="2025-01-02T00:00:00Z")
        closed = self.gh("api", "-i", "repos/{owner}/{repo}/issues?state=closed&sort=updated&direction=asc"
                                      "&since=2024-12-31T00:00:00Z&per_page=1")
        self.assertEqual(closed.code, 0, closed.err)
        _, headers, body = head_and_body(closed.out)
        self.assertEqual([item["number"] for item in json.loads(body)], [3])
        self.assertIn('page=2>; rel="next"', headers["link"])

        runs = self.gh_json("api", "repos/{owner}/{repo}/actions/runs?per_page=5")
        self.assertEqual(runs["total_count"], 1)
        self.assertEqual({"id", "status", "conclusion", "head_sha", "run_attempt"} - set(runs["workflow_runs"][0]),
                         set())
        done = self.gh_json("api", "repos/{owner}/{repo}/actions/runs?status=completed&per_page=100&page=1")
        self.assertEqual([item["id"] for item in done["workflow_runs"]], [11])
        jobs = self.gh_json("api", "repos/{owner}/{repo}/actions/runs/11/jobs?per_page=100")
        self.assertEqual([(job["name"], job["conclusion"]) for job in jobs["jobs"]],
                         [("test", "success"), ("drive", "failure")])
        attempt = self.gh_json("api", "repos/{owner}/{repo}/actions/runs/11/attempts/1")
        self.assertEqual((attempt["id"], attempt["run_attempt"]), (11, 1))
        attempt_jobs = self.gh_json("api", "repos/{owner}/{repo}/actions/runs/11/attempts/1/jobs?per_page=100")
        self.assertEqual(attempt_jobs["total_count"], 2)
        runners = self.gh_json("api", "orgs/example-org/actions/runners?per_page=100")
        self.assertEqual(runners, {"total_count": 0, "runners": []})

        failed_job = jobs["jobs"][1]["id"]
        log = self.gh("api", "--allow-escape-sequences", f"repos/{{owner}}/{{repo}}/actions/jobs/{failed_job}/logs")
        self.assertEqual((log.code, log.out), (0, "drive\tstep\tboom\n"))

        checks = self.gh_json("api", f"repos/{{owner}}/{{repo}}/commits/{HEAD}/check-runs?per_page=100")
        self.assertEqual(checks["check_runs"], [{"id": checks["check_runs"][0]["id"], "name": "test",
                                                 "head_sha": HEAD, "status": "completed", "conclusion": "success"}])
        status = self.gh_json("api", f"repos/{{owner}}/{{repo}}/commits/{HEAD}/status")
        self.assertEqual((status["state"], status["statuses"]), ("success", []))

        put = self.gh("api", "-X", "PUT", "repos/example-org/demo/pulls/12/update-branch", "-f",
                      f"expected_head_sha={HEAD}")
        self.assertEqual(put.code, 0, put.err)
        self.assertNotEqual(self.gh_json("pr", "view", "12", "--json", "headRefOid")["headRefOid"], HEAD)
        stale = self.gh("api", "-X", "PUT", "repos/example-org/demo/pulls/12/update-branch", "-f",
                        f"expected_head_sha={HEAD}")
        self.assertEqual(stale.code, 1)
        self.assertIn("(HTTP 422)", stale.err)

        limits = self.gh_json("api", "rate_limit")
        for kind in ("core", "graphql", "search"):
            self.assertEqual(set(limits["resources"][kind]) - {"resource"}, {"limit", "used", "remaining", "reset"})

    def test_graphql_batch_query(self):
        done = self.gh("api", "graphql", "-f", f"query={GRAPHQL_QUERY}", "-f", "owner=example-org", "-f", "name=demo")
        self.assertEqual(done.code, 1)  # 404 那个别名报错
        payload = json.loads(done.out)
        repository = payload["data"]["repository"]
        self.assertEqual(set(repository["i7"]), {"__typename", "number", "title", "state", "url", "closedAt",
                                                 "updatedAt", "stateReason", "labels"})
        self.assertEqual(repository["i7"]["labels"], {"nodes": [{"name": "bug"}]})
        self.assertEqual(repository["i12"], {"__typename": "PullRequest"})
        self.assertIsNone(repository["i404"])
        self.assertEqual([(e["type"], e["path"]) for e in payload["errors"]], [("NOT_FOUND", ["repository", "i404"])])

        other = self.gh("api", "graphql", "-f", "query=query { viewer { login } }")
        self.assertEqual(other.code, 2)


class FakeGithubTest(FakeGithubCase):
    def test_issue_view_comments_fields(self):
        self.seed()
        payload = self.gh_json("issue", "view", "7", "--json", "comments")
        self.assertEqual(list(payload), ["comments"])
        self.assertEqual(len(payload["comments"]), 3)
        for comment in payload["comments"]:
            self.assertEqual(set(comment), COMMENT_FIELDS)
        first = payload["comments"][0]
        self.assertEqual((first["author"], first["body"], first["createdAt"]),
                         ({"login": "alice-demo"}, "note 1", "2026-01-02T00:00:01Z"))

    def test_conditional_read(self):
        self.seed()
        relay = relay_module()

        first = self.gh("api", "-i", ISSUE_7)
        self.assertEqual(first.code, 0, first.err)
        self.assertEqual(first.out.split("\n", 1)[0], "HTTP/2.0 200 OK")
        etag = head_and_body(first.out)[1]["etag"]
        self.assertTrue(etag)
        spent = fg.spent(self.state)

        again = self.gh("api", "-i", "-H", f"If-None-Match: {etag}", ISSUE_7)
        self.assertEqual(again.code, 1)
        self.assertEqual(again.out.split("\n", 1)[0], "HTTP/2.0 304 Not Modified")
        self.assertEqual(head_and_body(again.out)[2], "")
        self.assertEqual(again.err, "gh: HTTP 304\n")
        self.assertEqual(fg.spent(self.state), spent)

        fg.add_comment(self.state, 7, author="dave-demo", body="new note")
        changed = self.gh("api", "-i", "-H", f"If-None-Match: {etag}", ISSUE_7)
        self.assertEqual(changed.code, 0, changed.err)
        self.assertEqual(changed.out.split("\n", 1)[0], "HTTP/2.0 200 OK")
        self.assertNotEqual(head_and_body(changed.out)[1]["etag"], etag)

        statuses = [relay.parse_http_response(done.out).status for done in (first, again, changed)]
        self.assertEqual(statuses, [200, 304, 200])
        replies = [ci_queue.parse_gh_api(done.out, done.err, time.time()) for done in (first, again, changed)]
        self.assertEqual([reply.status for reply in replies], [200, 304, 200])
        self.assertEqual(replies[0].etag, etag)

    def test_comments_rest_pages(self):
        self.seed()
        page1 = self.gh("api", "-i", "repos/{owner}/{repo}/issues/7/comments?per_page=2&page=1")
        self.assertEqual(page1.code, 0, page1.err)
        _, headers1, body1 = head_and_body(page1.out)
        comments = json.loads(body1)
        self.assertEqual([c["body"] for c in comments], ["note 1", "note 2"])
        self.assertIn('rel="next"', headers1["link"])
        self.assertIn("per_page=2&page=2>; rel=\"next\"", headers1["link"])
        for comment in comments:
            self.assertEqual({"id", "node_id", "user", "author_association", "created_at", "updated_at", "html_url",
                              "body"} - set(comment), set())
            self.assertIsInstance(comment["id"], int)
        self.assertEqual((comments[0]["user"], comments[0]["created_at"]),
                         ({"login": "alice-demo"}, "2026-01-02T00:00:01Z"))
        self.assertRegex(comments[0]["html_url"],
                         r"^https://github\.com/example-org/demo/issues/7#issuecomment-\d+$")

        page2 = self.gh("api", "-i", "repos/{owner}/{repo}/issues/7/comments?per_page=2&page=2")
        _, headers2, body2 = head_and_body(page2.out)
        self.assertEqual([c["body"] for c in json.loads(body2)], ["note 3"])
        self.assertNotIn('rel="next"', headers2.get("link", ""))

        again = self.gh("api", "-i", "-H", f"If-None-Match: {headers1['etag']}",
                        "repos/{owner}/{repo}/issues/7/comments?per_page=2&page=1")
        self.assertEqual(again.code, 1)
        self.assertEqual(again.out.split("\n", 1)[0], "HTTP/2.0 304 Not Modified")

        graphql_ids = [c["id"] for c in self.gh_json("issue", "view", "7", "--json", "comments")["comments"]]
        self.assertEqual(comments[0]["node_id"], graphql_ids[0])
        self.assertEqual(comments[1]["node_id"], graphql_ids[1])

    def test_not_found(self):
        done = self.gh("api", "-i", "repos/{owner}/{repo}/issues/999")
        self.assertEqual(done.code, 1)
        self.assertIn("(HTTP 404)", done.err)
        self.assertEqual(ci_queue.parse_gh_api(done.out, done.err, time.time()).status, 404)

    def test_commit_checks(self):
        fg.add_pr(self.state, 12, title="Fix", head_ref="issue-7", head_sha=HEAD,
                  checks=[("test", "completed", "success")])
        path = f"repos/{{owner}}/{{repo}}/commits/{HEAD}/check-runs?per_page=100"
        first = self.gh("api", "-i", path)
        self.assertEqual(first.code, 0, first.err)
        status_line, headers, body = head_and_body(first.out)
        self.assertEqual(status_line, "HTTP/2.0 200 OK")
        payload = json.loads(body)
        self.assertEqual(payload["total_count"], 1)
        self.assertEqual([(c["name"], c["conclusion"]) for c in payload["check_runs"]], [("test", "success")])

        again = self.gh("api", "-i", "-H", f"If-None-Match: {headers['etag']}", path)
        self.assertEqual(again.code, 1)
        self.assertEqual(again.out.split("\n", 1)[0], "HTTP/2.0 304 Not Modified")

    def test_two_quotas(self):
        self.seed()
        reset = 1893456000
        limits = self.gh_json("api", "rate_limit")  # 额度没用完时读，也不扣
        self.assertEqual(limits["resources"]["core"]["remaining"], 5000)
        self.assertEqual(limits["resources"]["graphql"]["remaining"], 5000)
        self.assertEqual(fg.spent(self.state), 0)

        fg.set_quota(self.state, "graphql", remaining=1, reset=reset)
        self.assertEqual(self.gh("issue", "view", "7", "--json", "state").code, 0)
        second = self.gh("issue", "view", "7", "--json", "state")
        self.assertEqual(second.code, 1)
        self.assertIn("API rate limit exceeded", second.err)
        rest = self.gh("api", "-i", ISSUE_7)
        self.assertEqual(rest.code, 0, rest.err)
        self.assertEqual(rest.out.split("\n", 1)[0], "HTTP/2.0 200 OK")
        self.assertEqual((fg.spent(self.state, "graphql"), fg.spent(self.state, "core")), (1, 1))

        fg.set_quota(self.state, "core", remaining=0, reset=reset)
        limited = self.gh("api", "-i", ISSUE_7)
        self.assertEqual(limited.code, 1)
        status_line, headers, _ = head_and_body(limited.out)
        self.assertEqual(status_line, "HTTP/2.0 403 Forbidden")
        self.assertEqual(headers["x-ratelimit-remaining"], "0")
        reply = ci_queue.parse_gh_api(limited.out, limited.err, time.time())
        self.assertEqual((reply.status, reply.retry_at), (403, float(reset)))

        spent = fg.spent(self.state)
        limits = self.gh("api", "rate_limit")
        self.assertEqual(limits.code, 0, limits.err)
        resources = json.loads(limits.out)["resources"]
        self.assertEqual((resources["core"]["remaining"], resources["graphql"]["remaining"]), (0, 0))
        self.assertEqual(resources["graphql"]["reset"], reset)
        self.assertEqual(fg.spent(self.state), spent)

    def test_issue_list_order_and_limit(self):
        created = {1: "2026-01-05T00:00:00Z", 2: "2026-01-01T00:00:00Z", 3: "2026-01-04T00:00:00Z",
                   4: "2026-01-02T00:00:00Z", 5: "2026-01-03T00:00:00Z"}
        for n, at in created.items():
            fg.add_issue(self.state, n, title=f"Issue {n}", state="CLOSED" if n in (1, 3) else "OPEN",
                         created_at=at)
        newest = self.gh_json("issue", "list", "--state", "all", "--limit", "2", "--json", "number")
        self.assertEqual(newest, [{"number": 1}, {"number": 3}])
        open_ones = self.gh_json("issue", "list", "--state", "open", "--limit", "2", "--json", "number")
        self.assertEqual(open_ones, [{"number": 5}, {"number": 4}])

    def test_writes(self):
        self.seed()
        fg.set_clock(self.state, at="2026-03-01T10:00:00Z")

        wrong = self.gh("pr", "merge", "12", "--squash", "--match-head-commit", WRONG)
        self.assertEqual(wrong.code, 1)
        self.assertEqual(self.gh_json("pr", "view", "12", "--json", "state,mergedAt"),
                         {"state": "OPEN", "mergedAt": None})
        right = self.gh("pr", "merge", "12", "--squash", "--match-head-commit", HEAD)
        self.assertEqual(right.code, 0, right.err)
        self.assertEqual(self.gh_json("pr", "view", "12", "--json", "state,mergedAt"),
                         {"state": "MERGED", "mergedAt": "2026-03-01T10:00:00Z"})

        rerun = self.gh("run", "rerun", "11", "--failed")
        self.assertEqual(rerun.code, 0, rerun.err)
        run_view = self.gh_json("run", "view", "11", "--json", "attempt,jobs")
        self.assertEqual(run_view["attempt"], 2)
        self.assertEqual([(job["name"], job["status"], job["conclusion"]) for job in run_view["jobs"]],
                         [("test", "completed", "success"), ("drive", "queued", "")])

        closed = self.gh("issue", "close", "7", "--comment", "closing note")
        self.assertEqual(closed.code, 0, closed.err)
        issue = self.gh_json("issue", "view", "7", "--json", "state,comments")
        self.assertEqual(issue["state"], "CLOSED")
        self.assertEqual([c["body"] for c in issue["comments"]], ["note 1", "note 2", "note 3", "closing note"])

    def test_clock(self):
        fg.add_issue(self.state, 7, title="Seven")
        body = self.tmp / "body.txt"
        body.write_text("from file", encoding="utf-8")
        fake = Path(fg.__file__)
        fg.set_clock(self.state, after_now=5)
        before = time.time()
        added = run([sys.executable, "-I", fake, "add-comment", "--state", self.state, "--kind", "issue",
                     "--number", "7", "--author", "erin-demo", "--body-file", body], cwd=self.tmp)
        self.assertEqual(added.code, 0, added.err)
        given = run([sys.executable, "-I", fake, "add-comment", "--state", self.state, "--kind", "issue",
                     "--number", "7", "--author", "erin-demo", "--body-file", body,
                     "--created-at", "2026-02-03T04:05:06Z"], cwd=self.tmp)
        self.assertEqual(given.code, 0, given.err)

        comments = self.gh_json("issue", "view", "7", "--json", "comments")["comments"]
        first = datetime.strptime(comments[0]["createdAt"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        self.assertGreaterEqual(first.timestamp(), before + 4)
        self.assertEqual(comments[1]["createdAt"], "2026-02-03T04:05:06Z")

    def test_unknown_command_and_field(self):
        fg.add_issue(self.state, 7, title="Seven")
        frob = self.gh("issue", "frob")
        self.assertEqual(frob.code, 2)
        self.assertIn("unknown command: issue frob", frob.err)
        nosuch = self.gh("issue", "view", "7", "--json", "nosuch")
        self.assertEqual(nosuch.code, 2)
        self.assertIn("nosuch", nosuch.err)
        option = self.gh("issue", "view", "7", "--bogus")
        self.assertEqual(option.code, 2)
        self.assertIn("unknown command: issue view 7 --bogus", option.err)
        self.assertEqual(fg.spent(self.state), 0)

    def test_counting(self):
        fg.add_issue(self.state, 7, title="Seven")
        first = self.gh("api", "-i", ISSUE_7)
        etag = head_and_body(first.out)[1]["etag"]
        self.gh("api", "-i", "-H", f"If-None-Match: {etag}", ISSUE_7)
        self.gh("api", "-i", "-H", f"If-None-Match: {etag}", ISSUE_7)
        self.gh("issue", "view", "7", "--json", "state")
        self.gh("run", "list", "--json", "databaseId")

        recorded = fg.calls(self.state)
        self.assertEqual(len(recorded), 5)
        self.assertEqual([(c["exit"], c["http"], c["quota"]) for c in recorded],
                         [(0, 200, "core"), (1, 304, None), (1, 304, None), (0, None, "graphql"), (0, None, "core")])
        self.assertEqual(recorded[3]["argv"], ["issue", "view", "7", "--json", "state"])
        self.assertEqual(fg.spent(self.state), 3)
        self.assertEqual((fg.spent(self.state, "core"), fg.spent(self.state, "graphql")), (2, 1))
        self.assertEqual(fg.load(self.state)["quota"]["core"]["remaining"], 4998)

    def test_add_comment_command(self):
        fg.add_issue(self.state, 7, title="Seven")
        fake = Path(fg.__file__)
        before = len(self.gh_json("issue", "view", "7", "--json", "comments")["comments"])
        calls_before, spent_before = len(fg.calls(self.state)), fg.spent(self.state)

        body = self.tmp / "body.txt"
        body.write_text("line one\nline two", encoding="utf-8")
        by_file = run([sys.executable, "-I", fake, "add-comment", "--state", self.state, "--kind", "issue",
                       "--number", "7", "--author", "frank-demo", "--body-file", body], cwd=self.tmp)
        self.assertEqual(by_file.code, 0, by_file.err)
        by_stdin = run([sys.executable, "-I", fake, "add-comment", "--state", self.state, "--kind", "issue",
                        "--number", "7", "--author", "frank-demo", "--body-file", "-"],
                       cwd=self.tmp, stdin="from stdin")
        self.assertEqual(by_stdin.code, 0, by_stdin.err)
        self.assertEqual((len(fg.calls(self.state)), fg.spent(self.state)), (calls_before, spent_before))

        comments = self.gh_json("issue", "view", "7", "--json", "comments")["comments"]
        self.assertEqual(len(comments), before + 2)
        self.assertEqual([c["body"] for c in comments[-2:]], ["line one\nline two", "from stdin"])
        self.assertEqual(len(fg.calls(self.state)), calls_before + 1)
        self.assertEqual(fg.spent(self.state), spent_before + 1)

    def test_parallel_calls_lose_nothing(self):
        fg.add_issue(self.state, 7, title="Seven")
        results = []

        def comment(index):
            results.append(self.gh("issue", "comment", "7", "--body", f"parallel {index}").code)

        threads = [threading.Thread(target=comment, args=(index,)) for index in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(results, [0] * 8)
        bodies = sorted(c["body"] for c in self.gh_json("issue", "view", "7", "--json", "comments")["comments"])
        self.assertEqual(bodies, [f"parallel {index}" for index in range(8)])
        self.assertEqual(len(fg.calls(self.state)), 9)
        self.assertEqual(fg.load(self.state)["quota"]["graphql"]["remaining"], 4991)

    def test_child_of_run_reaches_the_fake_without_the_guard(self):
        fg.add_issue(self.state, 7, title="Seven")
        own_log = self.tmp / "fake-bin.log"
        own_log.write_text("", encoding="utf-8")
        child = ("import subprocess,sys;"
                 "done=subprocess.run(['gh','issue','view','7','--json','state'],capture_output=True,text=True);"
                 "sys.stdout.write(done.stdout);sys.exit(done.returncode)")
        done = run([sys.executable, "-c", child], cwd=self.tmp, env={"ORCBOARD_FAKE_BIN_LOG": str(own_log)})
        self.assertEqual(done.code, 0, done.err)
        self.assertEqual(json.loads(done.out), {"state": "OPEN"})
        self.assertEqual(own_log.read_text(encoding="utf-8"), "")
        self.assertEqual([c["argv"] for c in fg.calls(self.state)], [["issue", "view", "7", "--json", "state"]])


if __name__ == "__main__":
    unittest.main()
