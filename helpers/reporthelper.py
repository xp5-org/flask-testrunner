import os
import re
import shutil
import hashlib
from html import escape as html_escape
from collections import defaultdict
from urllib.parse import quote

TEMPLATE_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "templates", "report_template.html")

# project tree served by app.py /projfiles (PROJFILES_URL_PREFIX)
import buildhelper
import testsrcpaths
PROJECT_ROOT = testsrcpaths.TESTSRC_BASE
PROJFILES_URL_PREFIX = "/projfiles"
# a REPORT_COPY file opens in a new tab; other artifacts download
_VIEW_ATTR = ' target="_blank"'


def _project_file_url(path: str):
    """Path inside the project tree -> /projfiles URL; else None (caller copies it into the report dir)."""
    ap = os.path.abspath(path)
    root = PROJECT_ROOT.rstrip("/\\")
    if ap != root and not ap.startswith(root + os.sep):
        return None
    rel = os.path.relpath(ap, root).replace(os.sep, "/")
    return f"{PROJFILES_URL_PREFIX}/{quote(rel)}"


def _load_template() -> str:
    with open(TEMPLATE_PATH, "r") as f:
        return f.read()


def _build_summary_rows(results: list) -> str:
    rows = []
    for name, status, color, _, _, duration, _ in results:
        rows.append(
            f'<tr data-status="{status}"><td>{name}</td><td>{duration:.2f}</td>'
            f'<td class="{color}">{status}</td></tr>'
        )
    return "\n  ".join(rows)


def _build_screenshot_map(subdir_path: str) -> defaultdict:
    """step number -> [(instance_label, filename)] sorted by label; files are screenshot-<name>-<step>-<count>.png."""
    screenshot_map = defaultdict(list)
    for fname in os.listdir(subdir_path):
        if fname.endswith((".png", ".gif")):
            m = re.match(r"screenshot-([^-]+)-(\d+)(?:-\d+)?\.(png|gif)$", fname)
            if m:
                label, step_num = m.group(1), int(m.group(2))
                screenshot_map[step_num].append((label, fname))
    for step_num in screenshot_map:
        screenshot_map[step_num].sort()
    return screenshot_map


def _extract_artifacts(output: str) -> list:
    """Pull out file paths logged by build steps as 'ARTIFACT: <path>' lines."""
    artifacts = []
    if not output:
        return artifacts
    for line in output.splitlines():
        line = line.strip()
        if line.startswith("ARTIFACT:"):
            path = line[len("ARTIFACT:"):].strip()
            if path:
                artifacts.append(path)
    return artifacts


def _extract_report_copies(output: str) -> list:
    """File paths a step logged as 'REPORT_COPY: <path>': always copied into the report and opened in place, not downloaded."""
    return [line.strip()[len("REPORT_COPY:"):].strip() for line in (output or "").splitlines()
            if line.strip().startswith("REPORT_COPY:") and line.strip()[len("REPORT_COPY:"):].strip()]


def _extract_tags(output: str) -> dict:
    """'REPORT_TAG: key=value' lines a step printed (see pyhelpers/box86cfg.py)."""
    tags = {}
    for line in (output or "").splitlines():
        line = line.strip()
        if line.startswith("REPORT_TAG:"):
            k, sep, v = line[len("REPORT_TAG:"):].strip().partition("=")
            if sep and k.strip():
                tags[k.strip()] = v.strip()
    return tags


def collect_tags(results) -> dict:
    """All report tags from every step's output (later steps win); queryable metadata. Only the title tag is shown."""
    tags = {}
    for row in results:
        tags.update(_extract_tags(row[3]))
    return tags


def _format_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def _sha256_of(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _copy_artifacts(artifact_paths: list, subdir_path: str) -> list:
    """Copy build artifacts (.prg, .d64, .s, .o, ...) into the report subdir; originals stay.
    Returns [{name, size, size_bytes, checksum}].
    """
    copied = []
    seen = set()
    used_names = set()
    for path in artifact_paths:
        if not path or path in seen or not os.path.isfile(path):
            continue
        seen.add(path)
        dest_name = os.path.basename(path)
        if dest_name in used_names:
            parent = os.path.basename(os.path.dirname(path))
            dest_name = f"{parent}_{dest_name}" if parent else dest_name
        used_names.add(dest_name)
        try:
            shutil.copy2(path, os.path.join(subdir_path, dest_name))
        except OSError:
            continue
        size_bytes = os.path.getsize(path)
        copied.append({
            "name": dest_name,
            "size": _format_size(size_bytes),
            "size_bytes": size_bytes,
            "checksum": _sha256_of(path),
        })
    return copied


def _build_artifacts_table(results: list, subdir_path: str, build_links: dict = None) -> str:
    """One consolidated Build Artifacts table from the ARTIFACT: paths logged by all steps (deduped).
    Project-tree artifacts: linked via /projfiles. Others: copied. Build-API objects (BUILD_STORE/<container>/<md5>/ or build_links {path: (container, md5)}): row links to the API download.
    """
    build_links = build_links or {}
    all_paths = []
    copies = []
    for (_name, _status, _color, output, _stdout, _duration, _info) in results:
        all_paths.extend(_extract_artifacts(output))
        copies.extend(_extract_report_copies(output))

    entries = []  # linked in place
    to_copy = []  # copied into report dir
    seen = set()
    for path in all_paths:
        if not path or path in seen or not os.path.isfile(path):
            continue
        seen.add(path)
        ref = build_links.get(path)
        if ref is None:
            stored = buildhelper.stored_ref(path)
            ref = stored[:2] if stored else None
        url = buildhelper.download_url(*ref) if ref else _project_file_url(path)
        if url is None:
            to_copy.append(path)
            continue
        size_bytes = os.path.getsize(path)
        entries.append({
            "name": os.path.basename(path),
            "href": url,
            "size": _format_size(size_bytes),
            "checksum": _sha256_of(path),
        })

    for a in _copy_artifacts(to_copy, subdir_path):
        entries.append({
            "name": a["name"],
            "href": a["name"],
            "size": a["size"],
            "checksum": a["checksum"],
        })

    for a in _copy_artifacts([p for p in copies if p not in seen], subdir_path):
        entries.append({
            "name": a["name"],
            "href": a["name"],
            "size": a["size"],
            "checksum": a["checksum"],
            "view": True,
        })

    if not entries:
        return "<p>No build artifacts.</p>"

    artifact_rows = "\n".join(
        f'<tr><td><a href="{e["href"]}"{_VIEW_ATTR if e.get("view") else " download"}>{e["name"]}</a></td>'
        f'<td>{e["size"]}</td>'
        f'<td><code style="font-size:0.85em;">{e["checksum"]}</code></td></tr>'
        for e in entries
    )
    return (
        '<table><tr><th>File</th><th>Size</th><th>SHA-256</th></tr>'
        f'{artifact_rows}</table>'
    )


def _build_image_cell(matching_images: list) -> str:
    """Step screenshot(s) -> one <img>, or for several instances a table (one row per instance: bold label above its image, stacked)."""
    if not matching_images:
        return "<p>No screenshot available.</p>"

    if len(matching_images) == 1:
        _, img = matching_images[0]
        return f'<img src="{img}" alt="{img}" style="max-width: 100%; border: 1px solid #ccc;">'

    rows = "".join(
        f'<tr><td style="padding: 2px; font-weight: bold; font-size: 0.85em;">{label}</td></tr>'
        f'<tr><td style="padding: 0 2px 6px;">'
        f'<img src="{img}" alt="{img}" style="max-width: 100%; display: block; border: 1px solid #ccc;">'
        f'</td></tr>'
        for label, img in matching_images
    )
    return f'<table style="width:100%; border-collapse: collapse;">{rows}</table>'


def _build_detail_sections(results: list, screenshot_map: defaultdict, subdir_path: str) -> str:
    sections = []
    for idx, (header, status, color, output, stdout, duration, info) in enumerate(results, start=1):
        matching_images = screenshot_map.get(idx, [])
        img_tags = _build_image_cell(matching_images)

        # in: step console output; out: same minus ARTIFACT: marker lines
        display_output = "\n".join(
            line for line in (output or "").splitlines() if not line.strip().startswith(("ARTIFACT:", "REPORT_TAG:", "REPORT_COPY:"))
        )

        info_para = f"<p>INFO: {info}</p>\n    " if info else ""
        sections.append(f"""<div class="step-sec" data-status="{status}">
<hr>
<div class="flex-container">
  <div class="output-column">
    <h3>{header}</h3>
    {info_para}<p><strong>RESULTS:</strong></p>
    <p>Duration: {duration:.2f} seconds</p>
    <pre>OUTPUT:
    {display_output}

STDOUT:
{stdout}</pre>
  </div>
  <div class="image-column">
    <h4>Screenshot</h4>
    {img_tags}
  </div>
</div>
</div>""")

    return "\n".join(sections)


def _move_assets(report_dir: str, compile_logs_dir, subdir_path: str) -> None:
    """Copy this run's compile logs and move loose screenshots into the report subdir (generate_report removes the compile-log source dir afterwards)."""
    if compile_logs_dir and os.path.isdir(compile_logs_dir):
        for filename in os.listdir(compile_logs_dir):
            shutil.copy2(os.path.join(compile_logs_dir, filename), subdir_path)

    for filename in os.listdir(report_dir):
        if (re.match(r"test\d+\.(png|ppm|gif)$", filename) or
                filename.startswith("screenshot-")):
            shutil.move(os.path.join(report_dir, filename), subdir_path)


def generate_report(
    results: list,
    report_path: str,
    report_dir: str,
    compile_logs_dir,
    testlist_name: str = "",
    build_banner: str = "",
    build_links: dict = None,
) -> None:
    """Render and write an HTML test report.
    results:          [(name, status, color, output, stdout, duration, info)]
    report_path:      .html file to write
    report_dir:       base report dir (locates loose screenshots)
    compile_logs_dir: this run's compile_logs/<run_id> or None (copied, then deleted after the report is written)
    testlist_name:    heading; a step's 'REPORT_TAG: title=<text>' line is appended to it
    build_banner:     optional HTML line naming the build (commit, md5, A/B slot)
    build_links:      {path: (container, md5)} for registered build objects (API download links, not copied)
    """
    subdir_path = os.path.dirname(report_path)
    if subdir_path and not os.path.exists(subdir_path):
        os.makedirs(subdir_path, exist_ok=True)

    _move_assets(report_dir, compile_logs_dir, subdir_path)

    screenshot_map = _build_screenshot_map(subdir_path)
    summary_rows    = _build_summary_rows(results)
    artifacts_table = _build_artifacts_table(results, subdir_path, build_links)
    detail_sections = _build_detail_sections(results, screenshot_map, subdir_path)

    title = collect_tags(results).get("title")
    if title:
        testlist_name = f"{testlist_name} · {title}"
    html = _load_template()
    html = html.replace("{{testlist_name}}", html_escape(testlist_name))
    html = html.replace("{{build_banner}}", build_banner or "")
    html = html.replace("{{summary_rows}}", summary_rows)
    html = html.replace("{{artifacts_table}}", artifacts_table)
    html = html.replace("{{detail_sections}}", detail_sections)

    with open(report_path, "w") as f:
        f.write(html)

    print(f"Wrote report to {report_path}")

    if compile_logs_dir and os.path.isdir(compile_logs_dir):
        shutil.rmtree(compile_logs_dir, ignore_errors=True)