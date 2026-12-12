"""/batchreport/<batch_id>: HTML row per finished test (host, build, runtime, PASS/FAIL/WARN, link to run report).
Rendered per request from cluster/batches/<batch_id>.json and reports/<run_id>/result.json.
"""

import html
import time

import buildhelper
import resultstore

_STYLE = """
    body { font-family: sans-serif; }
    table { border-collapse: collapse; width: 100%; }
    th, td { border: 1px solid #ccc; padding: 8px; text-align: left; }
    .green { background-color: #c8f7c5; }
    .red   { background-color: #f7c5c5; }
    .gray  { background-color: #eeeeee; }
    .warn  { background-color: #ffdb99; }
"""

_COLOR = {"PASS": "green", "FAIL": "red", "WARN": "warn"}
FINAL = ("pass", "fail", "error", "refused", "lost", "cancelled")


def url_for(batch_id):
    return f"/batchreport/{batch_id}"


def _build_cells(item, res):
    """(slot, build #, branch, commit, md5) strings for a row."""
    attr = (res or {}).get("build_attr") or {}
    slot = (buildhelper.slot_text(attr) or (
            buildhelper.slot_text({"slot": item["slot"], "builds": [
                {"output_key": k} for k in item.get("build_keys") or []]})
            if item.get("slot") and item.get("build_keys") else item.get("slot"))
            or attr.get("slot") or "")
    build_id = attr.get("build_id") or item.get("build_id")
    build = buildhelper.get_build(build_id) if build_id else None
    md5 = attr.get("md5") or (build or {}).get("md5") or ""
    branch = (build or {}).get("git_branch") or ""
    commit = ((build or {}).get("git_sha") or "")[:10]
    if commit and (build or {}).get("git_dirty"):
        commit += "+dirty"
    if build and buildhelper.is_system(build):
        branch, commit = "system", build.get("orig_path") or "—"
    elif build:
        branch, commit = branch or "—", commit or "—"
    return slot, f"#{build['num']}" if build else (f"#{build_id}" if build_id else ""), branch, commit, md5


def _outcome(item):
    """(status, runtime s | None, report href | None, note, result) for a finished item."""
    res = None
    if item.get("run_id"):
        try:
            res = resultstore.load_result(item["run_id"])
        except (OSError, ValueError):
            res = None
    if res is None:
        runtime = None
        if item.get("started_at") and item.get("finished_at"):
            runtime = item["finished_at"] - item["started_at"]
        return item["state"].upper(), runtime, None, item.get("error") or "", None
    statuses = [(r.get("status") or "").upper() for r in res.get("results") or []]
    if any(s in ("FAIL", "ERROR") for s in statuses) or not statuses:
        status = "FAIL"
    elif "WARN" in statuses:
        status = "WARN"
    else:
        status = "PASS"
    first_bad = next((r["name"] for r in res["results"]
                      if (r.get("status") or "").upper() in ("FAIL", "ERROR")), "")
    rel = (res.get("report_rel_path") or "").replace("\\", "/")
    href = "/reports/" + rel if rel else None
    return status, res.get("total_duration"), href, first_bad, res


def render(batch):
    """The batch's page as an HTML string."""
    items = batch.get("items") or []
    finished = sorted((i for i in items if i["state"] in FINAL),
                      key=lambda i: (i.get("finished_at") or 0, i["idx"]))
    counts = {}
    rows = []
    for n, i in enumerate(finished, 1):
        status, runtime, href, note, res = _outcome(i)
        counts[status] = counts.get(status, 0) + 1
        slot, build_no, branch, commit, md5 = _build_cells(i, res)
        link = f'<a href="{html.escape(href)}">report</a>' if href else ""
        rows.append(
            f'<tr><td>{n}</td><td>{html.escape(i.get("label") or i["test_id"])}</td>'
            f'<td>{html.escape(i.get("host") or "")}</td>'
            f'<td>{html.escape(slot)}</td><td>{html.escape(build_no)}</td>'
            f'<td>{html.escape(branch)}</td><td><code>{html.escape(commit)}</code></td>'
            f'<td><code title="{html.escape(md5)}">{html.escape(md5[:10])}</code></td>'
            f'<td>{"" if runtime is None else f"{runtime:.2f}"}</td>'
            f'<td class="{_COLOR.get(status, "gray")}">{status}</td>'
            f'<td>{link}</td><td>{html.escape(note)}</td></tr>')
    running = sum(1 for i in items if i["state"] == "running")
    state = batch.get("state", "running")
    summary = " · ".join(f"{v} {k}" for k, v in sorted(counts.items()))
    page = f"""<!DOCTYPE html>
<html>
<head>
  <title>Batch Report - {html.escape(batch["batch_id"])}</title>
  <style>{_STYLE}  </style>
</head>
<body>

<h1>Batch Report: {html.escape(batch.get("container") or "")}</h1>
<p>{html.escape(batch["batch_id"])} · {html.escape(state)} ·
{len(finished)} of {len(items)} finished{f" · {running} running" if running else ""}
{f" · {html.escape(summary)}" if summary else ""}<br>
manager {html.escape(batch.get("manager") or "")} ·
as of {time.strftime("%Y-%m-%d %H:%M:%S")} -- reload for newer results</p>
<table>
  <tr><th>#</th><th>Test</th><th>Host</th><th>Slot</th><th>Build</th><th>Branch</th><th>Commit</th><th>MD5</th><th>Duration (s)</th><th>Result</th><th>Report</th><th>First failure</th></tr>
  {chr(10).join("  " + r for r in rows)}
</table>

</body>
</html>
"""
    return page
