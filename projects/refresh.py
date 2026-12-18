#!/usr/bin/env python3
"""Refresh the project tree's data.json from public GitHub data.

Usage: refresh.py CONFIG OLD_DATA NEW_DATA
Reads only public repos. Writes NEW_DATA and, under GitHub Actions,
sets the step output changed=true|false.
"""
import json, os, re, sys, time
from datetime import datetime, timezone
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

API = os.environ.get("GITHUB_API_URL", "https://api.github.com")
TOKEN = os.environ.get("GITHUB_TOKEN", "")
CALLS = 0


class NotFound(Exception):
    pass


def get(path, params=None, full=False):
    global CALLS
    url = API + path + ("?" + urlencode(params) if params else "")
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
               "User-Agent": "project-tree-refresh"}
    if TOKEN:
        headers["Authorization"] = "Bearer " + TOKEN
    for attempt in range(3):
        CALLS += 1
        try:
            with urlopen(Request(url, headers=headers), timeout=30) as r:
                body = json.load(r)
                return (body, r.headers) if full else body
        except HTTPError as e:
            if e.code in (404, 409, 422):
                raise NotFound(path)
            if e.code >= 500 and attempt < 2:
                time.sleep(3 * (attempt + 1))
                continue
            raise


def pages(path, params=None, limit=5):
    out = []
    for n in range(1, limit + 1):
        chunk = get(path, dict(params or {}, per_page=100, page=n))
        if isinstance(chunk, dict):
            chunk = chunk.get("workflow_runs", [])
        out += chunk
        if len(chunk) < 100:
            break
    return out


def count_commits(o, r, sha, **extra):
    try:
        body, h = get(f"/repos/{o}/{r}/commits", dict(sha=sha, per_page=1, **extra), full=True)
    except NotFound:
        return 0, None
    last = None
    if body:
        last = body[0]["commit"]["committer"]["date"]
    m = re.search(r'[?&]page=(\d+)>; rel="last"', h.get("Link") or "")
    return (int(m.group(1)) if m else len(body)), last


def day(iso):
    d = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    return f"{d.day} {d:%b}"


def run_state(run):
    if run["status"] != "completed":
        return "running"
    c = run["conclusion"]
    if c == "success":
        return "pass"
    if c in ("failure", "timed_out", "startup_failure", "action_required"):
        return "fail"
    return None  # cancelled, skipped, neutral: not decisive


class Repo:
    def __init__(self, owner, name, skip_wf):
        self.o, self.n = owner, name
        info = get(f"/repos/{owner}/{name}")
        self.private = info.get("private", True)
        self.db = info.get("default_branch", "main")
        self.skip_wf = skip_wf

    def load(self, data_branch):
        o, n = self.o, self.n
        self.commit_count, _ = count_commits(o, n, self.db)
        self.commits = [(c["commit"]["committer"]["date"], c["commit"]["message"].splitlines()[0])
                        for c in get(f"/repos/{o}/{n}/commits", dict(sha=self.db, per_page=5))]
        prs = pages(f"/repos/{o}/{n}/pulls", dict(state="all"))
        self.merged_prs = [p for p in prs if p.get("merged_at")]
        merged_heads = {p["head"]["ref"] for p in self.merged_prs}
        open_heads = {p["head"]["ref"] for p in prs if p["state"] == "open"}
        self.prs = prs
        self.branches = []
        for b in pages(f"/repos/{o}/{n}/branches"):
            name = b["name"]
            if name == data_branch:
                continue
            if name == self.db:
                state = "merged"
            else:
                try:
                    cmp = get(f"/repos/{o}/{n}/compare/{quote(self.db, safe='')}...{quote(name, safe='/')}")
                    ahead = cmp.get("ahead_by", 1)
                except NotFound:
                    ahead = 1
                merged = ahead == 0 or (name in merged_heads and name not in open_heads)
                state = "merged" if merged else "open"
            self.branches.append([name, state])
        wf = get(f"/repos/{o}/{n}/actions/workflows", dict(per_page=100))
        self.has_ci = any(w["path"] not in self.skip_wf for w in wf.get("workflows", []))
        runs = get(f"/repos/{o}/{n}/actions/runs", dict(per_page=60)).get("workflow_runs", []) if self.has_ci else []
        self.runs = [r for r in runs if r.get("path") not in self.skip_wf]
        for br in self.branches:
            if br[1] == "open" or br[0] == self.db:
                st = self.branch_state(br[0])
                if st:
                    br.append(st)

    def branch_state(self, branch):
        for r in self.runs:
            if r["head_branch"] == branch:
                st = run_state(r)
                if st:
                    return st
        return None


def folder_tree(o, r, branch):
    """Each top-level folder and the projects inside it, with the number of
    files in each project's folder (write-up, screenshots, evidence)."""
    tree = get(f"/repos/{o}/{r}/git/trees/{quote(branch, safe='')}", dict(recursive=1))
    if tree.get("truncated"):
        raise RuntimeError("tree listing truncated")
    counts = {}
    for e in tree["tree"]:
        parts = e["path"].split("/")
        if e["type"] != "blob" or len(parts) < 3 or parts[0].startswith("."):
            continue
        counts.setdefault(parts[0], {}).setdefault(parts[1], 0)
        counts[parts[0]][parts[1]] += 1
    folders = [{"name": f, "projects": sorted(([n, c] for n, c in ps.items()), key=lambda x: (-x[1], x[0]))}
               for f, ps in counts.items()]
    folders.sort(key=lambda f: (-len(f["projects"]), f["name"]))
    return folders


def project_entry(cfg, p, old, repos):
    live = [repos[n] for n in p["repos"] if n in repos]
    if not live:
        return None
    labels = p.get("repo_labels", {})
    q = {k: v for k, v in p.items() if k not in ("repos", "repo_labels", "figs", "ci_none", "tracks", "folders_from_tree")}
    main = live[0]
    if p.get("folders_from_tree"):
        q["folders"] = folder_tree(main.o, main.n, main.db)
        nproj = sum(len(f["projects"]) for f in q["folders"])
        q["sub"] = f"{nproj} projects \u00b7 {len(q['folders'])} folders"
    # branches
    branches = []
    for rp in live:
        pre = labels.get(rp.n)
        for b in rp.branches:
            if pre and b[0] == rp.db:
                continue
            branches.append([f"{pre}: {b[0]}" if pre else b[0]] + b[1:])
    branches.sort(key=lambda b: (b[0] != main.db, b[1] == "merged", b[0]))
    q["branches"] = branches[:14]
    # commits
    commits = []
    for rp in live:
        pre = labels.get(rp.n)
        for d, m in rp.commits:
            m = (f"{pre[0].upper()}{pre[1:]}: " if pre else "") + m
            commits.append((d, m[:110]))
    commits.sort(reverse=True)
    q["commits"] = [[day(d), m] for d, m in commits[:4]]
    # figures
    metric = {
        "commits": sum(rp.commit_count for rp in live),
        "prs_merged": sum(len(rp.merged_prs) for rp in live),
        "open_branches": sum(1 for b in branches if b[1] == "open"),
        "branches": len(branches),
        "projects": sum(len(f["projects"]) for f in q.get("folders", [])),
        "folders": len(q.get("folders", [])),
    }
    figs = []
    for f in p["figs"]:
        if "m" in f:
            v = metric[f["m"]]
            figs.append([str(v), f["one"] if v == 1 else f["many"]])
        else:
            figs.append([f["v"], f["l"]])
    q["figs"] = figs
    # CI
    runs = []
    for rp in live:
        pre = labels.get(rp.n)
        for r in rp.runs:
            st = run_state(r) or "none"
            runs.append((r["created_at"], [f"{pre + ' ' if pre else ''}{r['name']} #{r['run_number']}",
                                           r["head_branch"] or "", st, day(r["created_at"]), r["html_url"]]))
    runs.sort(key=lambda x: x[0], reverse=True)
    rows = [r for _, r in runs[:4]]
    fails = [r for _, r in runs if r[2] == "fail"]
    if fails and fails[0] not in rows:
        rows.append(fails[0])
    states = [rp.branch_state(rp.db) for rp in live if rp.has_ci]
    if not any(rp.has_ci for rp in live):
        none = p.get("ci_none", {})
        ci = {"state": "none", "summary": none.get("summary", "No pipeline"), "runs": [], "note": none.get("note", "")}
    else:
        if "fail" in states:
            state, summary = "fail", f"Failing on {main.db}"
        elif "running" in states:
            state, summary = "running", f"Running on {main.db}"
        elif "pass" in states:
            state, summary = "pass", f"Passing on {main.db}"
        else:
            state, summary = "none", "No runs yet"
        bad = sum(1 for b in branches if b[1] == "open" and len(b) > 2 and b[2] == "fail")
        if bad:
            summary += ", one branch failing" if bad == 1 else f", {bad} branches failing"
        ci = {"state": state, "summary": summary, "runs": rows, "note": ""}
    q["ci"] = ci
    # planned work shown as buds
    if "tracks" in p:
        q["tracks"] = [{"name": t["name"], "items": [bud(it, main, live) for it in t["items"]]} for t in p["tracks"]]
    return q


def bud(it, main, live):
    o, n = main.o, main.n
    out = {"n": it["n"], "state": "bud"}
    commits, last = 0, None
    if "path" in it:
        commits, last = count_commits(o, n, main.db, path=it["path"], since=it["since"])
    if "slug" in it:
        for b in main.branches:
            if it["slug"] in b[0] and b[1] == "open":
                try:
                    cmp = get(f"/repos/{o}/{n}/compare/{quote(main.db, safe='')}...{quote(b[0], safe='/')}")
                    commits += cmp.get("ahead_by", 0)
                    if cmp.get("commits"):
                        d = cmp["commits"][-1]["commit"]["committer"]["date"]
                        last = max(last or d, d)
                except NotFound:
                    pass
    if "pr_head" in it:
        for pr in main.prs:
            if pr["head"]["ref"] == it["pr_head"]:
                detail = get(f"/repos/{o}/{n}/pulls/{pr['number']}")
                commits += detail.get("commits", 0)
                d = pr.get("merged_at") or pr["updated_at"]
                last = max(last or d, d)
    if "after" in it:
        c, l = count_commits(o, n, main.db, since=it["after"])
        commits += c
        if l:
            last = max(last or l, l)
        for b in main.branches:
            if b[0] != main.db and b[0] not in it.get("exclude_branches", []):
                commits = max(commits, 1)
                last = last or None
    if commits:
        out.update(state="started", commits=commits, last=day(last) if last else "")
        if "ci_match" in it:
            for r in main.runs:
                if it["ci_match"] in (r.get("path") or ""):
                    st = run_state(r)
                    if st:
                        out["ci"] = st
                        break
    return out


def bush_entry(b, repos):
    rp = repos.get(b["repo"])
    if not rp:
        return None
    q = dict(b)
    q["note"] = f"{b['note']} {rp.commit_count} {'commit' if rp.commit_count == 1 else 'commits'}."
    if not rp.has_ci:
        q["ci"] = {"state": "none"}
    else:
        q["ci"] = {"state": rp.branch_state(rp.db) or "none"}
    return q


def main():
    cfg_path, old_path, new_path = sys.argv[1:4]
    cfg = json.load(open(cfg_path))
    try:
        old = json.load(open(old_path))
    except (OSError, ValueError):
        old = {}
    owner, skip_wf, data_branch = cfg["owner"], cfg.get("skip_workflows", []), cfg.get("data_branch", "")
    names = {n for p in cfg["projects"] for n in p["repos"]} | {b["repo"] for b in cfg["bushes"]}
    repos, failed = {}, []
    for n in sorted(names):
        try:
            rp = Repo(owner, n, skip_wf)
            if rp.private:
                print(f"skip {n}: private repo, left off the public page")
                continue
            rp.load(data_branch)
            repos[n] = rp
        except Exception as e:  # keep going; old data covers this repo
            print(f"warn {n}: {e}")
            failed.append(n)
    if len(failed) > len(names) // 2:
        sys.exit(f"too many repos failed: {failed}")
    old_p = {p["id"]: p for p in old.get("projects", [])}
    old_b = {b["id"]: b for b in old.get("bushes", [])}
    data = {"title": cfg["title"], "statuses": cfg["statuses"], "cistates": cfg["cistates"], "projects": [], "bushes": []}
    for p in cfg["projects"]:
        if any(n in failed for n in p["repos"]) and p["id"] in old_p:
            data["projects"].append(old_p[p["id"]])
            continue
        e = project_entry(cfg, p, old, repos)
        if e:
            data["projects"].append(e)
    for b in cfg["bushes"]:
        if b["repo"] in failed and b["id"] in old_b:
            data["bushes"].append(old_b[b["id"]])
            continue
        e = bush_entry(b, repos)
        if e:
            data["bushes"].append(e)
    comparable = {k: v for k, v in old.items() if k != "snapshot"}
    changed = comparable != data
    now = datetime.now(timezone.utc)
    data["snapshot"] = (f"{now.day} {now:%b %Y}, {now:%H:%M} UTC, from git history and GitHub Actions"
                        if changed else old.get("snapshot", ""))
    with open(new_path, "w") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
        f.write("\n")
    print(f"{'changed' if changed else 'unchanged'}; {CALLS} API calls; {len(repos)} repos read")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"changed={'true' if changed else 'false'}\n")


if __name__ == "__main__":
    main()
