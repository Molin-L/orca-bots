#!/usr/bin/env python3
"""GitLab work-item fetcher and fact renderer for imple-swarm decision-maker.

Stdlib only (Python 3.9+). Fetches GitLab project metadata (including numeric
project ID), issues, merge requests, and epics via `glab api` (with a
GITLAB_TOKEN / GL_TOKEN HTTPS fallback), caches normalized facts in
`<state>/work-items.json`, and renders deterministic fact-only Markdown for
the decision-maker prompt and the final full-context decision document.
"""
import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

MAX_DESC_CHARS = 6000
MAX_NOTE_CHARS = 1200
MAX_NOTES = 20
MAX_MR_FILES = 60
MAX_EPIC_ISSUES = 40


def now():
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def clip(text, limit):
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + f"\n... [truncated {len(text) - limit} chars]"


def parse_remote_url(url):
    """Extract (host, path_with_namespace) from an SSH or HTTPS git remote."""
    url = (url or "").strip()
    if not url:
        return None, None
    m = re.match(r"^(?:ssh://)?git@([^:/]+)(?::\d+)?[:/](.+?)(?:\.git)?/?$", url)
    if m:
        return m.group(1), m.group(2).strip("/")
    p = urllib.parse.urlparse(url)
    if p.scheme in ("http", "https") and p.hostname:
        path = p.path.strip("/")
        if path.endswith(".git"):
            path = path[:-4]
        return p.hostname, path or None
    return None, None


def detect_gitlab_remote(cwd=None):
    """Best-effort (host, project_path) from the repo's git remote."""
    try:
        r = subprocess.run(["git", "remote"], cwd=cwd, capture_output=True, text=True)
        remotes = r.stdout.split() if r.returncode == 0 else []
    except FileNotFoundError:
        return None, None
    remote = "origin" if "origin" in remotes else (remotes[0] if remotes else None)
    if not remote:
        return None, None
    r = subprocess.run(["git", "remote", "get-url", remote], cwd=cwd,
                       capture_output=True, text=True)
    if r.returncode != 0:
        return None, None
    return parse_remote_url(r.stdout.strip())


def parse_gitlab_url(url):
    """Parse a GitLab issue, MR, epic, work_item, or project URL into a ref dict."""
    raw = (url or "").strip()
    p = urllib.parse.urlparse(raw)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError(f"not a valid http(s) GitLab URL: {raw!r}")
    host = p.hostname
    path = urllib.parse.unquote(p.path).strip("/")

    # Group epic or group work_item: groups/<group>/-/epics/<iid>
    m = re.match(r"^groups/(.+?)/-/(epics|work_items)/(\d+)(?:/.*)?$", path)
    if m:
        return {"kind": "epic", "host": host, "group": m.group(1),
                "iid": int(m.group(3)), "url": raw}

    # Project issue / work_item / merge_request
    m = re.match(r"^(.+?)/-/(issues|work_items|merge_requests)/(\d+)(?:/.*)?$", path)
    if m:
        seg = m.group(2)
        kind = "mr" if seg == "merge_requests" else "issue"
        return {"kind": kind, "host": host, "project": m.group(1),
                "iid": int(m.group(3)), "url": raw}

    # Legacy URL without /-/: <project>/issues/<iid> or <project>/merge_requests/<iid>
    m = re.match(r"^(.+?)/(issues|merge_requests)/(\d+)(?:/.*)?$", path)
    if m:
        kind = "mr" if m.group(2) == "merge_requests" else "issue"
        return {"kind": kind, "host": host, "project": m.group(1),
                "iid": int(m.group(3)), "url": raw}

    # Plain project URL: https://<host>/<group>/<project>
    if "/" in path and "/-/" not in path and not path.startswith("groups/"):
        return {"kind": "project", "host": host, "project": path, "url": raw}

    raise ValueError(f"unrecognized GitLab URL shape: {raw!r}")


def ref_key(ref):
    host = ref.get("host") or os.environ.get("GITLAB_HOST") or "default"
    kind = ref["kind"]
    if kind == "project":
        return f"project:{host}:{ref['project']}"
    if kind == "issue":
        return f"issue:{host}:{ref['project']}#{ref['iid']}"
    if kind == "mr":
        return f"mr:{host}:{ref['project']}!{ref['iid']}"
    if kind == "epic":
        return f"epic:{host}:{ref['group']}&{ref['iid']}"
    raise ValueError(f"unknown work-item kind: {kind!r}")


def _encode_id(val):
    s = str(val).strip()
    return s if s.isdigit() else urllib.parse.quote(s, safe="")


def _http_fallback(endpoint, host, graphql_body=None):
    token = os.environ.get("GITLAB_TOKEN") or os.environ.get("GL_TOKEN")
    if not token:
        return None, "no GITLAB_TOKEN/GL_TOKEN set for HTTP fallback"
    h = host or os.environ.get("GITLAB_HOST") or "gitlab.com"
    scheme = "https" if not h.startswith(("http://", "https://")) else ""
    base = f"{scheme}://{h}" if scheme else h.rstrip("/")
    if graphql_body is not None:
        url = f"{base}/api/graphql"
        data = json.dumps(graphql_body).encode()
        req = urllib.request.Request(
            url, data=data,
            headers={"PRIVATE-TOKEN": token, "Content-Type": "application/json"})
    else:
        url = f"{base}/api/v4/{endpoint.lstrip('/')}"
        req = urllib.request.Request(url, headers={"PRIVATE-TOKEN": token})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode()), None
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")[:300]
        return None, f"HTTP {e.code} for {url}: {body}"
    except Exception as e:
        return None, f"HTTP request failed for {url}: {e}"


def gitlab_api(endpoint, host=None):
    """GET a GitLab REST v4 endpoint via `glab api` (fallback: HTTPS + token)."""
    glab_err = None
    if shutil.which("glab"):
        cmd = ["glab", "api"]
        if host:
            cmd += ["--hostname", host]
        cmd.append(endpoint.lstrip("/"))
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode == 0:
            try:
                return json.loads(r.stdout), None
            except json.JSONDecodeError as e:
                return None, f"invalid JSON from `glab api {endpoint}`: {e}"
        glab_err = (r.stderr or r.stdout).strip()[:400]
    else:
        glab_err = "`glab` CLI not on PATH"

    data, http_err = _http_fallback(endpoint, host)
    if data is not None:
        return data, None
    return None, f"{glab_err}; fallback: {http_err}"


def gitlab_graphql(query, variables, host=None):
    """POST a GitLab GraphQL query via `glab api graphql` (fallback: HTTPS)."""
    glab_err = None
    if shutil.which("glab"):
        cmd = ["glab", "api", "graphql"]
        if host:
            cmd += ["--hostname", host]
        cmd += ["-f", f"query={query}"]
        for k, v in (variables or {}).items():
            cmd += ["-F" if isinstance(v, (int, bool)) else "-f", f"{k}={v}"]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode == 0:
            try:
                return json.loads(r.stdout), None
            except json.JSONDecodeError as e:
                return None, f"invalid GraphQL JSON: {e}"
        glab_err = (r.stderr or r.stdout).strip()[:400]
    else:
        glab_err = "`glab` CLI not on PATH"

    data, http_err = _http_fallback(None, host, {"query": query, "variables": variables or {}})
    if data is not None:
        return data, None
    return None, f"{glab_err}; fallback: {http_err}"


def _clean_notes(raw_notes):
    if not isinstance(raw_notes, list):
        return []
    out = []
    for n in raw_notes:
        if not isinstance(n, dict) or n.get("system"):
            continue
        body = (n.get("body") or "").strip()
        if not body:
            continue
        author = n.get("author") or {}
        out.append({
            "author": author.get("username") or author.get("name") or "unknown",
            "created_at": (n.get("created_at") or "")[:19],
            "body": clip(body, MAX_NOTE_CHARS),
        })
    return out[-MAX_NOTES:]


def fetch_project(project, host=None):
    enc = _encode_id(project)
    data, err = gitlab_api(f"projects/{enc}", host=host)
    if err:
        raise RuntimeError(f"failed to fetch GitLab project {project!r}: {err}")
    ns = data.get("namespace") or {}
    return {
        "kind": "project",
        "host": host,
        "id": data.get("id"),
        "name": data.get("name"),
        "path_with_namespace": data.get("path_with_namespace") or str(project),
        "default_branch": data.get("default_branch"),
        "description": clip(data.get("description"), MAX_DESC_CHARS),
        "web_url": data.get("web_url"),
        "namespace_id": ns.get("id"),
        "namespace_full_path": ns.get("full_path"),
        "fetched_at": now(),
    }


def fetch_issue(project, iid, host=None):
    enc = _encode_id(project)
    data, err = gitlab_api(f"projects/{enc}/issues/{iid}", host=host)
    if err:
        raise RuntimeError(f"failed to fetch GitLab issue {project}#{iid}: {err}")
    notes_raw, _ = gitlab_api(
        f"projects/{enc}/issues/{iid}/notes?per_page=50&sort=asc", host=host)
    mrs_raw, _ = gitlab_api(
        f"projects/{enc}/issues/{iid}/related_merge_requests?per_page=20", host=host)
    epic = data.get("epic") or {}
    milestone = data.get("milestone") or {}
    author = data.get("author") or {}
    return {
        "kind": "issue",
        "host": host,
        "project": str(project),
        "project_id": data.get("project_id"),
        "iid": data.get("iid", iid),
        "title": data.get("title"),
        "state": data.get("state"),
        "labels": data.get("labels") or [],
        "author": author.get("username") or author.get("name"),
        "assignees": [a.get("username") or a.get("name")
                      for a in (data.get("assignees") or []) if isinstance(a, dict)],
        "milestone": milestone.get("title"),
        "epic": {"iid": epic.get("iid"), "group_id": epic.get("group_id"),
                 "title": epic.get("title"), "url": epic.get("url")} if epic else None,
        "web_url": data.get("web_url"),
        "description": clip(data.get("description"), MAX_DESC_CHARS),
        "notes": _clean_notes(notes_raw),
        "related_mrs": [
            {"iid": m.get("iid"), "title": m.get("title"), "state": m.get("state"),
             "web_url": m.get("web_url")}
            for m in (mrs_raw if isinstance(mrs_raw, list) else [])[:15]
        ],
        "fetched_at": now(),
    }


def fetch_mr(project, iid, host=None):
    enc = _encode_id(project)
    data, err = gitlab_api(f"projects/{enc}/merge_requests/{iid}", host=host)
    if err:
        raise RuntimeError(f"failed to fetch GitLab MR {project}!{iid}: {err}")
    notes_raw, _ = gitlab_api(
        f"projects/{enc}/merge_requests/{iid}/notes?per_page=50&sort=asc", host=host)
    diffs_raw, _ = gitlab_api(
        f"projects/{enc}/merge_requests/{iid}/diffs?per_page=100", host=host)
    if not isinstance(diffs_raw, list):
        changes_raw, _ = gitlab_api(
            f"projects/{enc}/merge_requests/{iid}/changes", host=host)
        diffs_raw = (changes_raw or {}).get("changes") if isinstance(changes_raw, dict) else []
    files = []
    for d in (diffs_raw or [])[:MAX_MR_FILES]:
        if not isinstance(d, dict):
            continue
        files.append({
            "old_path": d.get("old_path"),
            "new_path": d.get("new_path"),
            "new_file": bool(d.get("new_file")),
            "deleted_file": bool(d.get("deleted_file")),
        })
    author = data.get("author") or {}
    return {
        "kind": "mr",
        "host": host,
        "project": str(project),
        "project_id": data.get("project_id"),
        "iid": data.get("iid", iid),
        "title": data.get("title"),
        "state": data.get("state"),
        "draft": bool(data.get("draft") or data.get("work_in_progress")),
        "source_branch": data.get("source_branch"),
        "target_branch": data.get("target_branch"),
        "author": author.get("username") or author.get("name"),
        "labels": data.get("labels") or [],
        "web_url": data.get("web_url"),
        "description": clip(data.get("description"), MAX_DESC_CHARS),
        "changed_files": files,
        "changed_files_total": len(diffs_raw or []),
        "notes": _clean_notes(notes_raw),
        "fetched_at": now(),
    }


EPIC_GRAPHQL = """
query($group: ID!, $iid: String!) {
  group(fullPath: $group) {
    id
    fullPath
    workItem(iid: $iid) {
      iid
      title
      state
      webUrl
      widgets {
        ... on WorkItemWidgetDescription { description }
        ... on WorkItemWidgetLabels { labels { nodes { title } } }
        ... on WorkItemWidgetHierarchy {
          children(first: 40) {
            nodes { iid title state webUrl }
          }
        }
        ... on WorkItemWidgetNotes {
          discussions(first: 25) {
            nodes {
              notes(first: 10) {
                nodes { system body createdAt author { username } }
              }
            }
          }
        }
      }
    }
  }
}
"""


def _fetch_epic_graphql(group, iid, host=None):
    data, err = gitlab_graphql(EPIC_GRAPHQL, {"group": str(group), "iid": str(iid)}, host=host)
    if err:
        return None, err
    grp = ((data or {}).get("data") or {}).get("group") or {}
    wi = grp.get("workItem")
    if not wi:
        return None, f"GraphQL workItem {group}&{iid} not found"
    desc, labels, children, notes = "", [], [], []
    for w in wi.get("widgets") or []:
        if "description" in w and w["description"] is not None:
            desc = w["description"]
        if "labels" in w and w["labels"]:
            labels = [n.get("title") for n in (w["labels"].get("nodes") or []) if n.get("title")]
        if "children" in w and w["children"]:
            for c in (w["children"].get("nodes") or [])[:MAX_EPIC_ISSUES]:
                children.append({"iid": c.get("iid"), "title": c.get("title"),
                                 "state": c.get("state"), "web_url": c.get("webUrl")})
        if "discussions" in w and w["discussions"]:
            for disc in (w["discussions"].get("nodes") or []):
                for n in ((disc.get("notes") or {}).get("nodes") or []):
                    if n.get("system") or not (n.get("body") or "").strip():
                        continue
                    notes.append({
                        "author": (n.get("author") or {}).get("username") or "unknown",
                        "created_at": (n.get("createdAt") or "")[:19],
                        "body": clip(n.get("body"), MAX_NOTE_CHARS),
                    })
    return {
        "kind": "epic",
        "host": host,
        "group": grp.get("fullPath") or str(group),
        "group_id": grp.get("id"),
        "iid": int(wi.get("iid", iid)),
        "title": wi.get("title"),
        "state": (wi.get("state") or "").lower(),
        "labels": labels,
        "web_url": wi.get("webUrl"),
        "description": clip(desc, MAX_DESC_CHARS),
        "issues": children,
        "notes": notes[-MAX_NOTES:],
        "fetched_at": now(),
    }, None


def fetch_epic(group, iid, host=None):
    enc = _encode_id(group)
    data, err = gitlab_api(f"groups/{enc}/epics/{iid}", host=host)
    if err:
        # Newer GitLab instances may serve group epics via Work Items GraphQL.
        gql, gql_err = _fetch_epic_graphql(group, iid, host=host)
        if gql is not None:
            return gql
        raise RuntimeError(f"failed to fetch GitLab epic {group}&{iid}: {err} "
                           f"(GraphQL fallback: {gql_err})")
    issues_raw, _ = gitlab_api(
        f"groups/{enc}/epics/{iid}/issues?per_page={MAX_EPIC_ISSUES}", host=host)
    notes_raw, _ = gitlab_api(
        f"groups/{enc}/epics/{iid}/notes?per_page=50&sort=asc", host=host)
    return {
        "kind": "epic",
        "host": host,
        "group": str(group),
        "group_id": data.get("group_id"),
        "iid": data.get("iid", iid),
        "title": data.get("title"),
        "state": data.get("state"),
        "labels": data.get("labels") or [],
        "web_url": data.get("web_url"),
        "description": clip(data.get("description"), MAX_DESC_CHARS),
        "issues": [
            {"project_id": x.get("project_id"), "iid": x.get("iid"),
             "title": x.get("title"), "state": x.get("state"),
             "web_url": x.get("web_url")}
            for x in (issues_raw if isinstance(issues_raw, list) else [])[:MAX_EPIC_ISSUES]
        ],
        "notes": _clean_notes(notes_raw),
        "fetched_at": now(),
    }


def fetch_ref(ref):
    kind = ref["kind"]
    host = ref.get("host")
    if kind == "project":
        return fetch_project(ref["project"], host=host)
    if kind == "issue":
        return fetch_issue(ref["project"], ref["iid"], host=host)
    if kind == "mr":
        return fetch_mr(ref["project"], ref["iid"], host=host)
    if kind == "epic":
        return fetch_epic(ref["group"], ref["iid"], host=host)
    raise ValueError(f"unsupported work item kind: {kind!r}")


# ---------------------------------------------------------------- store

def load_store(path):
    p = Path(path)
    if not p.exists():
        return {"refs": {}, "items": {}, "errors": {}, "updated": None}
    return json.loads(p.read_text())


def save_store(path, store):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    store["updated"] = now()
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(store, indent=2) + "\n")
    tmp.replace(p)


def build_refs(urls=(), project=None, group=None, issues=(), mrs=(), epics=(),
               host=None, cwd=None):
    """Build normalized work-item ref dicts from URLs and explicit flags."""
    det_host, det_project = detect_gitlab_remote(cwd=cwd)
    eff_host = host or os.environ.get("GITLAB_HOST") or det_host
    eff_project = project or det_project
    eff_group = group
    if not eff_group and eff_project and "/" in str(eff_project):
        eff_group = str(eff_project).rsplit("/", 1)[0]

    refs = []
    if project:
        refs.append({"kind": "project", "host": eff_host, "project": str(project)})
    for u in urls or ():
        r = parse_gitlab_url(u)
        refs.append(r)
        if r.get("project"):
            refs.append({"kind": "project", "host": r.get("host"), "project": r["project"]})
    for iid in issues or ():
        if not eff_project:
            raise ValueError("--issue requires --project (or a GitLab git remote)")
        refs.append({"kind": "project", "host": eff_host, "project": str(eff_project)})
        refs.append({"kind": "issue", "host": eff_host, "project": str(eff_project),
                     "iid": int(iid)})
    for iid in mrs or ():
        if not eff_project:
            raise ValueError("--mr requires --project (or a GitLab git remote)")
        refs.append({"kind": "project", "host": eff_host, "project": str(eff_project)})
        refs.append({"kind": "mr", "host": eff_host, "project": str(eff_project),
                     "iid": int(iid)})
    for iid in epics or ():
        if not eff_group:
            raise ValueError("--gitlab-epic requires --group (or a project path with a group)")
        refs.append({"kind": "epic", "host": eff_host, "group": str(eff_group),
                     "iid": int(iid)})

    # Deduplicate preserving order
    seen, unique = set(), []
    for r in refs:
        k = ref_key(r)
        if k not in seen:
            seen.add(k)
            unique.append((k, r))
    return unique


def sync_work_items(store_path, new_refs=(), fetch=True, allow_partial=False):
    """Register refs into work-items.json and fetch them from GitLab."""
    store = load_store(store_path)
    for k, r in new_refs:
        store["refs"][k] = r
    errors = {}
    if fetch:
        for k, r in list(store["refs"].items()):
            try:
                store["items"][k] = fetch_ref(r)
                store.get("errors", {}).pop(k, None)
            except Exception as e:
                errors[k] = str(e)
                store.setdefault("errors", {})[k] = str(e)
    save_store(store_path, store)
    if errors and not allow_partial:
        msg = "; ".join(f"{k}: {v}" for k, v in errors.items())
        raise RuntimeError(f"work-item fetch failed: {msg}")
    return store, errors


# ---------------------------------------------------------------- render

def render_work_items_md(store, compact=False):
    """Render fetched GitLab work items as deterministic fact-only Markdown."""
    items = (store or {}).get("items") or {}
    refs = (store or {}).get("refs") or {}
    errors = (store or {}).get("errors") or {}
    if not items and not refs:
        return "_No GitLab work items attached to this epic yet._\n"

    order = {"project": 0, "epic": 1, "issue": 2, "mr": 3}
    ordered = sorted(items.items(), key=lambda kv: (order.get(kv[1].get("kind"), 9), kv[0]))
    lines = []

    for key, it in ordered:
        kind = it.get("kind")
        if kind == "project":
            lines += [
                f"### GitLab Project: `{it.get('path_with_namespace')}` (Project ID: `{it.get('id')}`)",
                f"- URL: {it.get('web_url') or '-'} · Default branch: `{it.get('default_branch') or '-'}`"
                f" · Namespace: `{it.get('namespace_full_path') or '-'}` (ID `{it.get('namespace_id') or '-'}`)",
            ]
            if it.get("description") and not compact:
                lines += ["", it["description"]]
            lines.append("")
        elif kind == "epic":
            lines += [
                f"### GitLab Epic `&{it.get('iid')}`: {it.get('title')}",
                f"- Group: `{it.get('group')}` (ID `{it.get('group_id') or '-'}`) · "
                f"State: `{it.get('state')}` · Labels: `{', '.join(it.get('labels') or []) or '-'}`",
                f"- URL: {it.get('web_url') or '-'} · Fetched: `{it.get('fetched_at')}`",
            ]
            if not compact:
                if it.get("description"):
                    lines += ["", "**Description:**", "", it["description"]]
                if it.get("issues"):
                    lines += ["", "**Child issues:**"]
                    for ch in it["issues"]:
                        lines.append(f"- #{ch.get('iid')} [{ch.get('state')}] {ch.get('title')} "
                                     f"(project_id `{ch.get('project_id') or '-'}`, {ch.get('web_url') or '-'})")
                if it.get("notes"):
                    lines += ["", "**Discussion notes:**"]
                    for n in it["notes"]:
                        lines.append(f"- @{n['author']} ({n['created_at']}): {n['body']}")
            lines.append("")
        elif kind == "issue":
            lines += [
                f"### GitLab Issue `#{it.get('iid')}`: {it.get('title')}",
                f"- Project: `{it.get('project')}` (Project ID `{it.get('project_id') or '-'}`) · "
                f"State: `{it.get('state')}` · Author: `@{it.get('author') or '-'}` · "
                f"Labels: `{', '.join(it.get('labels') or []) or '-'}`",
                f"- URL: {it.get('web_url') or '-'} · Milestone: `{it.get('milestone') or '-'}` · "
                f"Fetched: `{it.get('fetched_at')}`",
            ]
            if it.get("epic"):
                ep = it["epic"]
                lines.append(f"- Parent epic: `&{ep.get('iid')}` {ep.get('title')} ({ep.get('url') or '-'})")
            if not compact:
                if it.get("description"):
                    lines += ["", "**Description:**", "", it["description"]]
                if it.get("related_mrs"):
                    lines += ["", "**Related MRs:**"]
                    for m in it["related_mrs"]:
                        lines.append(f"- !{m.get('iid')} [{m.get('state')}] {m.get('title')} ({m.get('web_url') or '-'})")
                if it.get("notes"):
                    lines += ["", "**Discussion notes:**"]
                    for n in it["notes"]:
                        lines.append(f"- @{n['author']} ({n['created_at']}): {n['body']}")
            lines.append("")
        elif kind == "mr":
            lines += [
                f"### GitLab MR `!{it.get('iid')}`: {it.get('title')}",
                f"- Project: `{it.get('project')}` (Project ID `{it.get('project_id') or '-'}`) · "
                f"State: `{it.get('state')}`{' (draft)' if it.get('draft') else ''} · "
                f"Branches: `{it.get('source_branch')}` -> `{it.get('target_branch')}`",
                f"- Author: `@{it.get('author') or '-'}` · Labels: `{', '.join(it.get('labels') or []) or '-'}` · "
                f"URL: {it.get('web_url') or '-'} · Fetched: `{it.get('fetched_at')}`",
            ]
            if not compact:
                if it.get("description"):
                    lines += ["", "**Description:**", "", it["description"]]
                if it.get("changed_files"):
                    tot = it.get("changed_files_total", len(it["changed_files"]))
                    lines += ["", f"**Changed files ({len(it['changed_files'])}/{tot}):**"]
                    for f in it["changed_files"]:
                        tag = "new" if f.get("new_file") else ("deleted" if f.get("deleted_file") else "modified")
                        lines.append(f"- `{f.get('new_path') or f.get('old_path')}` ({tag})")
                if it.get("notes"):
                    lines += ["", "**Discussion notes:**"]
                    for n in it["notes"]:
                        lines.append(f"- @{n['author']} ({n['created_at']}): {n['body']}")
            lines.append("")

    unfetched = [k for k in refs if k not in items]
    if unfetched or errors:
        lines.append("### Unfetched / fetch errors")
        for k in unfetched:
            lines.append(f"- `{k}`: {errors.get(k, 'not fetched yet')}")
        for k, err in errors.items():
            if k not in unfetched:
                lines.append(f"- `{k}` (stale cache): {err}")
        lines.append("")

    return "\n".join(lines)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--store", required=True, help="path to work-items.json")
    p.add_argument("--url", action="append", default=[], help="GitLab issue/MR/epic/project URL")
    p.add_argument("--project", help="GitLab project ID or path")
    p.add_argument("--group", help="GitLab group ID or path (for epics)")
    p.add_argument("--issue", type=int, action="append", default=[], help="GitLab issue IID")
    p.add_argument("--mr", type=int, action="append", default=[], help="GitLab MR IID")
    p.add_argument("--gitlab-epic", type=int, action="append", default=[], help="GitLab epic IID")
    p.add_argument("--host", help="GitLab hostname")
    p.add_argument("--cwd", help="Repo directory for git remote detection")
    p.add_argument("--no-fetch", action="store_true", help="register refs without fetching")
    p.add_argument("--allow-partial", action="store_true", help="do not exit non-zero on partial fetch failure")
    p.add_argument("--markdown", action="store_true", help="print rendered Markdown instead of JSON")
    a = p.parse_args()
    try:
        refs = build_refs(urls=a.url, project=a.project, group=a.group,
                          issues=a.issue, mrs=a.mr, epics=a.gitlab_epic,
                          host=a.host, cwd=a.cwd)
        store, _ = sync_work_items(a.store, refs, fetch=not a.no_fetch,
                                   allow_partial=a.allow_partial)
    except Exception as e:
        print(f"work_items: {e}", file=sys.stderr)
        sys.exit(1)
    if a.markdown:
        print(render_work_items_md(store))
    else:
        print(json.dumps(store, indent=2))


if __name__ == "__main__":
    main()
