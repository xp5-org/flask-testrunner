"""Container activity report: build runs vs test runs over a time range, and test minutes per node.

One report row = one run of one testlist, the same unit as the container page's report lists. A run counts as:
  build  the testlist is a build_tool or tool_build, or the run registered a build_object / tool_object row;
  tool   another is_tool testlist, such as a deploy; listed in the totals, not drawn;
  test   everything else.
Borrowed builds count as builds too, one per build run of the owner: its builds in a PARENT ab_borrow slot, or a
depends_on slot for that entry's lanes only, and the stacks that lay that slot, builds of other containers this one pins, and the tool_object rows of borrowed tool tokens.
The owner's test runs and test minutes are never counted here.
A run's minutes are the sum of its steps' durations, the figure the container page shows per report. A run falls
in the bucket that holds its first step's start, local host time.

collect() returns the numbers; generate() also draws them with Pillow into reports/_activity/<container>/,
a full-size PNG, a thumbnail and the numbers as JSON, so the page can show thumbnails without redrawing.
"""
import datetime as _dt
import json
import os
import re
import sqlite3
import time

import dbhelper

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
import storagepaths


def _chart_root():
    return os.path.join(storagepaths.path("reports_scratch"), "_activity")
BUCKETS = ("hour", "day", "week", "month")
DEFAULT_DAYS = 30
MAX_BUCKETS = 400

# categorical order, light surface: blue, orange, aqua, yellow, magenta, green, violet, then darker navy, brown, red,
# olive, orchid; one per node, so "Other" (gray) only appears past 12 nodes
SERIES = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2",
          "#0f4c8a", "#9a5b2e", "#c0392b", "#7a8c00", "#b46bc8"]
OTHER = "#9c9c9c"
SURFACE = "#ffffff"
TEXT = "#191919"
TEXT2 = "#666666"
GRID = "#e6e6e6"
AXIS = "#bdbdbd"
# Chart type: Nimbus Sans, the URW Helvetica, then Liberation Sans, then DejaVu Sans; the first one installed wins.
FONTS = ["/usr/share/fonts/opentype/urw-base35/NimbusSans-Regular.otf",
         "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
         "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"]
FONTS_BOLD = ["/usr/share/fonts/opentype/urw-base35/NimbusSans-Bold.otf",
              "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
              "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"]
FONT_SCALE = 1.65
LABEL_ANGLE = 45  # x-axis date labels read upward at this angle, ending under their tick


def _borrow_sources(container):
    """What the container builds with but another container builds: ({(owner, lanes or None): slots},
    {owner: tool names}). Slots are an ab_borrow or depends_on slot plus the owner's stacks that lay it, the same
    builds slot resolution can hand over; ab_borrow takes every lane (None), depends_on only its lanes."""
    import buildhelper
    import projecthelper
    deps = {d["container"]: d for d in buildhelper.dependencies(container)}
    slot_srcs = {}
    for slot, owner in buildhelper.borrowed_slots(container).items():
        lanes = tuple(sorted(deps[owner]["lanes"])) if owner in deps and slot in deps[owner]["slots"] else None
        slots = slot_srcs.setdefault((owner, lanes), {slot})
        slots.add(slot)
        try:
            for name, st in buildhelper.slot_stacks(owner).items():
                if slot in (st.get("layers") or []):
                    slots.add(name)
        except Exception as e:
            print(f"[activityreport] stacks of {owner}: {e}")
    tool_srcs = {}
    for token, owner in projecthelper.tool_refs(container).items():
        tool_srcs.setdefault(owner, set()).add(token)
    return slot_srcs, tool_srcs


def _borrowed_runs(conn, container, since, until):
    """{report_id or "row:<id>": (created_at, owner)} for the build runs that made a borrowed build in the range.
    One build run that registers several outputs counts once."""
    slot_srcs, tool_srcs = _borrow_sources(container)
    runs = {}

    def add(rows, prefix):
        for rid, row_id, created, owner in rows:
            key = rid if rid is not None else f"{prefix}:{row_id}"
            if key not in runs or created < runs[key][0]:
                runs[key] = (created, owner)

    for (owner, lanes), slots in slot_srcs.items():
        q = ",".join("?" * len(slots))
        lane_sql = f" AND output_key IN ({','.join('?' * len(lanes))})" if lanes else ""
        add(conn.execute(f"SELECT report_id, id, created_at, container FROM build_object WHERE container = ? "
                         f"AND slot IN ({q}){lane_sql} AND created_at >= ? AND created_at < ?",
                         (owner, *sorted(slots), *(lanes or ()), since, until)).fetchall(), "build")
    add(conn.execute("SELECT b.report_id, b.id, b.created_at, b.container FROM container_ab_pin p "
                     "JOIN build_object b ON b.id = p.build_id WHERE p.container = ? AND b.container != ? "
                     "AND b.created_at >= ? AND b.created_at < ?", (container, container, since, until)).fetchall(),
        "build")
    for owner, names in tool_srcs.items():
        q = ",".join("?" * len(names))
        add(conn.execute(f"SELECT report_id, id, created_at, container FROM tool_object WHERE container = ? "
                         f"AND name IN ({q}) AND created_at >= ? AND created_at < ?",
                         (owner, *sorted(names), since, until)).fetchall(), "tool")
    secs = {}
    ids = [k for k in runs if isinstance(k, int)]
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        for rid, s in conn.execute(f"SELECT report_id, COALESCE(SUM(duration), 0) FROM test_result "
                                   f"WHERE report_id IN ({','.join('?' * len(chunk))}) GROUP BY report_id", chunk):
            secs[rid] = s
    return {k: (created, owner, secs.get(k, 0.0)) for k, (created, owner) in runs.items()}


def _release_node(tags, info):
    """The release node a run drove: its report tag, else the testlist's CONFIG release_node; "" for none."""
    try:
        node = (json.loads(tags) or {}).get("release_node") if tags else None
    except (ValueError, AttributeError):
        node = None
    return node or (info or {}).get("release_node") or ""


def _kind(test_id, registry, build_reports, report_id):
    info = registry.get(test_id) or {}
    if info.get("build_tool") or info.get("tool_build") or report_id in build_reports:
        return "build"
    if info.get("is_tool"):
        return "tool"
    return "test"


def auto_bucket(since, until):
    span = until - since
    if span <= 2 * 86400:
        return "hour"
    if span <= 92 * 86400:
        return "day"
    if span <= 2 * 366 * 86400:
        return "week"
    return "month"


def _floor(ts, bucket):
    d = _dt.datetime.fromtimestamp(ts)
    if bucket == "hour":
        d = d.replace(minute=0, second=0, microsecond=0)
    elif bucket == "day":
        d = d.replace(hour=0, minute=0, second=0, microsecond=0)
    elif bucket == "week":
        d = (d - _dt.timedelta(days=d.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    else:
        d = d.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return d


def _next(d, bucket):
    if bucket == "hour":
        return d + _dt.timedelta(hours=1)
    if bucket == "day":
        return (d + _dt.timedelta(days=1, hours=2)).replace(hour=0)
    if bucket == "week":
        return (d + _dt.timedelta(days=7, hours=2)).replace(hour=0)
    return (d.replace(day=28) + _dt.timedelta(days=4)).replace(day=1)


def _bucket_starts(since, until, bucket):
    out, d = [], _floor(since, bucket)
    while d.timestamp() <= until and len(out) <= MAX_BUCKETS:
        out.append(d)
        d = _next(d, bucket)
    return out


def _label(d, bucket):
    if bucket == "hour":
        return d.strftime("%m-%d %H:00")
    if bucket == "month":
        return d.strftime("%Y-%m")
    return d.strftime("%Y-%m-%d")


def collect(container, label, registry, since=None, until=None, bucket=None):
    """Counts and minutes per bucket for one container. label = PARENT name (test_result.testparentname)."""
    until = float(until) if until else time.time()
    since = float(since) if since else until - DEFAULT_DAYS * 86400
    if since >= until:
        raise ValueError("since must be before until")
    bucket = bucket or auto_bucket(since, until)
    if bucket not in BUCKETS:
        raise ValueError(f"bucket must be one of {', '.join(BUCKETS)}")
    starts = _bucket_starts(since, until, bucket)
    if len(starts) > MAX_BUCKETS:
        raise ValueError(f"more than {MAX_BUCKETS} {bucket} buckets; pick a wider bucket")

    conn = sqlite3.connect(f"file:{dbhelper.db.DB_PATH}?mode=ro", uri=True, timeout=10)
    try:
        rows = conn.execute("""
            SELECT tr.report_id, MIN(tr.test_id), MIN(tr.start_time), COALESCE(SUM(tr.duration), 0),
                   SUM(CASE WHEN tr.status IN ('FAIL', 'ERROR') THEN 1 ELSE 0 END), r.host, MIN(r.tags)
            FROM test_result tr LEFT JOIN report r ON r.id = tr.report_id
            WHERE tr.testparentname = ?
            GROUP BY tr.report_id
            HAVING MIN(tr.start_time) >= ? AND MIN(tr.start_time) < ?""", (label, since, until)).fetchall()
        build_reports = {r[0] for r in conn.execute(
            "SELECT report_id FROM build_object WHERE container = ? AND report_id IS NOT NULL "
            "UNION SELECT report_id FROM tool_object WHERE container = ? AND report_id IS NOT NULL",
            (container, container))}
        borrowed = _borrowed_runs(conn, container, since, until)
    finally:
        conn.close()

    edges = [d.timestamp() for d in starts]
    buckets = [{"start": e, "label": _label(d, bucket), "builds": 0, "tests": 0, "tools": 0,
                "build_minutes": 0.0, "test_minutes": 0.0, "tool_minutes": 0.0, "test_minutes_by_host": {},
                "tests_by_host": {}, "builds_own": 0, "builds_borrowed": 0, "build_minutes_borrowed": 0.0}
               for e, d in zip(edges, starts)]
    totals = {"builds": 0, "builds_failed": 0, "tests": 0, "tests_failed": 0, "tools": 0, "tools_failed": 0,
              "build_minutes": 0.0, "test_minutes": 0.0, "tool_minutes": 0.0,
              "builds_own": 0, "builds_borrowed": 0, "build_minutes_borrowed": 0.0}
    by_host, by_test, borrowed_from = {}, {}, {}

    def _slot_of(ts):
        i = 0
        while i + 1 < len(edges) and edges[i + 1] <= ts:
            i += 1
        return buckets[i]
    for report_id, test_id, start, secs, fails, host, tags in rows:
        kind = _kind(test_id, registry, build_reports, report_id)
        node = _release_node(tags, registry.get(test_id))
        if node and kind == "test":
            host = node
        b, mins, plural = _slot_of(start), (secs or 0) / 60.0, kind + "s"
        host = host or "unknown"
        b[plural] += 1
        b[kind + "_minutes"] += mins
        totals[plural] += 1
        totals[kind + "_minutes"] += mins
        if kind == "build":
            b["builds_own"] += 1
            totals["builds_own"] += 1
        if fails:
            totals[plural + "_failed"] += 1
        h = by_host.setdefault(host, {"builds": 0, "tests": 0, "tools": 0, "build_minutes": 0.0,
                                      "test_minutes": 0.0, "tool_minutes": 0.0})
        h[plural] += 1
        h[kind + "_minutes"] += mins
        if kind == "test":
            b["test_minutes_by_host"][host] = b["test_minutes_by_host"].get(host, 0.0) + mins
            b["tests_by_host"][host] = b["tests_by_host"].get(host, 0) + 1
        t = by_test.setdefault(test_id, {"kind": kind, "runs": 0, "failed": 0, "minutes": 0.0})
        t["runs"] += 1
        t["failed"] += 1 if fails else 0
        t["minutes"] += mins

    # borrowed builds: counted as builds of this container; the owner's test runs are never counted here
    for created, owner, secs in borrowed.values():
        b, mins = _slot_of(created), (secs or 0) / 60.0
        b["builds"] += 1
        b["builds_borrowed"] += 1
        b["build_minutes_borrowed"] += mins
        totals["builds"] += 1
        totals["builds_borrowed"] += 1
        totals["build_minutes_borrowed"] += mins
        o = borrowed_from.setdefault(owner, {"builds": 0, "build_minutes": 0.0})
        o["builds"] += 1
        o["build_minutes"] += mins

    def _r(v):
        return round(v, 2)
    for o in borrowed_from.values():
        o["build_minutes"] = _r(o["build_minutes"])
    for b in buckets:
        b["build_minutes_borrowed"] = _r(b["build_minutes_borrowed"])
        for k in ("build_minutes", "test_minutes", "tool_minutes"):
            b[k] = _r(b[k])
        b["test_minutes_by_host"] = {h: _r(m) for h, m in b["test_minutes_by_host"].items()}
    for k in ("build_minutes", "test_minutes", "tool_minutes", "build_minutes_borrowed"):
        totals[k] = _r(totals[k])
    totals["nodes"] = len(by_host)
    for h in by_host.values():
        for k in ("build_minutes", "test_minutes", "tool_minutes"):
            h[k] = _r(h[k])
    for t in by_test.values():
        t["minutes"] = _r(t["minutes"])
    return {"container": container, "label": label, "since": since, "until": until, "bucket": bucket,
            "buckets": buckets, "totals": totals,
            "borrowed_from": dict(sorted(borrowed_from.items(), key=lambda kv: -kv[1]["builds"])),
            "by_host": dict(sorted(by_host.items(), key=lambda kv: (-kv[1]["test_minutes"], -kv[1]["tests"], kv[0]))),
            "by_test": dict(sorted(by_test.items(), key=lambda kv: -kv[1]["minutes"]))}


# ---------------------------------------------------------------- drawing

def _nice_ticks(vmax, n=5):
    if vmax <= 0:
        return [0, 1]
    raw = vmax / n
    mag = 10 ** int(f"{raw:e}".split("e")[1])
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    if step < 1 and vmax >= 1 and float(vmax).is_integer():
        step = 1
    ticks, v = [], 0.0
    while v < vmax + step * 0.999:
        ticks.append(round(v, 6))
        v += step
    return ticks


def _fmt(v):
    if v >= 1000:
        return f"{v:,.0f}"
    if float(v).is_integer():
        return f"{int(v)}"
    return f"{v:g}"


def _hours(mins):
    return f"{mins:,.1f} min, {mins / 60:,.1f} h"


def render_png(data, path, width=2000, height=None):
    """Draw the chart; height follows the layout unless given."""
    import math
    from PIL import Image, ImageDraw, ImageFont
    S = 2  # draw at 2x and downsample, so lines and text are smooth

    def font(size, bold=False):
        px = round(size * FONT_SCALE * S)
        for path in FONTS_BOLD if bold else FONTS:
            try:
                return ImageFont.truetype(path, px)
            except OSError:
                continue
        return ImageFont.load_default(px)

    f_title, f_head, f_txt, f_small, f_smallb = font(22, True), font(15, True), font(13), font(12), font(12, True)
    measure = ImageDraw.Draw(Image.new("RGB", (1, 1)))

    def tw(s, f):
        return measure.textlength(s, font=f) / S

    def th(f):
        asc, desc = f.getmetrics()
        return (asc + desc) / S

    tot, buckets, bucket = data["totals"], data["buckets"], data["bucket"]
    fmt_day = "%Y-%m-%d %H:%M" if bucket == "hour" else "%Y-%m-%d"
    since_s = _dt.datetime.fromtimestamp(data["since"]).strftime(fmt_day)
    until_s = _dt.datetime.fromtimestamp(data["until"]).strftime(fmt_day)
    own_b, bor_b = tot.get("builds_own", tot["builds"]), tot.get("builds_borrowed", 0)
    builds_txt = f"Builds {tot['builds']}: {own_b} own, {tot['builds_failed']} failed"
    if bor_b:
        builds_txt += f"; {bor_b} borrowed from " + ", ".join(
            f"{o} {v['builds']}" for o, v in (data.get("borrowed_from") or {}).items())
    parts = [builds_txt,
             f"Tests {tot['tests']}, {tot['tests_failed']} failed",
             f"Test time {_hours(tot['test_minutes'])} across {sum(1 for h in data['by_host'].values() if h['tests'])} nodes",
             f"Own build time {_hours(tot['build_minutes'])}"]
    if tot["tools"]:
        parts.append(f"Other tool runs {tot['tools']}")

    left, right = 110, width - 40
    n = max(1, len(buckets))
    slot = (right - left) / n
    row_t, row_h = th(f_txt) + 6, th(f_small) + 8

    # header left column: range and totals, each wrapped at its "; " and ", " to the column width
    col_w = (width - 80) * 0.45
    left_lines = [(f"{since_s} to {until_s}, per {bucket}", TEXT2, 0)]
    for p in parts:
        cur, ind = "", 0
        for tok in re.split(r"(?<=[;,]) ", p):
            cand = cur + " " + tok if cur else tok
            if cur and ind + tw(cand, f_txt) > col_w:
                left_lines.append((cur, TEXT, ind))
                cur, ind = tok, 16
            else:
                cur = cand
        left_lines.append((cur, TEXT, ind))

    # x labels: every step-th bucket, spaced so rotated labels never touch
    lab_h = th(f_small)
    lab_gap = lab_h * 1.5 / math.sin(math.radians(LABEL_ANGLE))
    lab_step = max(1, math.ceil(lab_gap / slot))
    lab_w = max([tw(b["label"], f_small) for b in buckets] + [0])
    lab_drop = 10 + lab_w * math.sin(math.radians(LABEL_ANGLE)) + lab_h

    sw = round(th(f_small) * 0.6)  # legend swatch side
    # every node that ran a test gets its own color, the same in both panels
    hosts = sorted((h for h, v in data["by_host"].items() if v["tests"]),
                   key=lambda h: (-data["by_host"][h]["test_minutes"], -data["by_host"][h]["tests"], h))
    shown = hosts if len(hosts) <= len(SERIES) else hosts[:len(SERIES) - 1]
    colors = {h: SERIES[i] for i, h in enumerate(shown)}
    rest = hosts[len(shown):]
    # header right column: node color index, tests and test minutes per node
    idx_rows = [(h, colors[h], data["by_host"][h]["tests"], data["by_host"][h]["test_minutes"]) for h in shown]
    if rest:
        idx_rows.append(("Other", OTHER, sum(data["by_host"][h]["tests"] for h in rest),
                         sum(data["by_host"][h]["test_minutes"] for h in rest)))
    idx_cols = [("node", [r[0] for r in idx_rows]),
                ("tests", [f"{r[2]:,}" for r in idx_rows]),
                ("test min", [f"{r[3]:,.0f}" for r in idx_rows])]
    idx_w = [max([tw(c[0], f_smallb)] + [tw(v, f_small) for v in c[1]]) for c in idx_cols]
    idx_w[0] += sw + 6
    # the index splits into side-by-side blocks so it is no taller than the left column, as far as width allows
    blk_w = sum(idx_w) + 24 * (len(idx_w) - 1)
    max_blk = max(1, int(((width - 80) * 0.55 - 60 + 40) // (blk_w + 40)))
    fit_rows = max(3, int(len(left_lines) * row_t // row_h) - 2)
    n_blk = max(1, min(max_blk, math.ceil(len(idx_rows) / fit_rows)))
    per_blk = max(1, math.ceil(len(idx_rows) / n_blk))

    head1, head2 = f"Tests per {bucket} by node, builds as a line", f"Test minutes per {bucket}, by node"

    # vertical layout, top down, from the text heights
    y = 24
    y_title = y
    y += th(f_title) + 18
    y_cols = y
    y += max(len(left_lines) * row_t, (per_blk + 2) * row_h) + 30
    y_head1 = y
    p1_top = y + th(f_head) + 36
    p1_bot = p1_top + 340
    y_head2 = p1_bot + lab_drop + 30
    p2_top = y_head2 + th(f_head) + 36
    p2_bot = p2_top + 320
    height = height or round(p2_bot + lab_drop + th(f_small) + 24)

    img = Image.new("RGB", (width * S, height * S), SURFACE)
    dr = ImageDraw.Draw(img)

    def text(x, y, s, f, fill=TEXT, anchor="la"):
        dr.text((x * S, y * S), s, font=f, fill=fill, anchor=anchor)

    def text_rot(x, y, s, f, fill=TEXT2):
        """s rotated LABEL_ANGLE degrees counterclockwise, its right end's middle at x, y."""
        w = math.ceil(dr.textlength(s, font=f)) + 4
        asc, desc = f.getmetrics()
        h = asc + desc + 4
        mask = Image.new("L", (w, h), 0)
        ImageDraw.Draw(mask).text((2, 2), s, font=f, fill=255)
        rot = mask.rotate(LABEL_ANGLE, resample=Image.BICUBIC, expand=True)
        a = math.radians(LABEL_ANGLE)
        dx, dy = w - 2 - w / 2, h / 2 - h / 2
        rx = dx * math.cos(a) + dy * math.sin(a) + rot.width / 2
        ry = -dx * math.sin(a) + dy * math.cos(a) + rot.height / 2
        ox, oy = round(x * S - rx), round(y * S - ry)
        img.paste(Image.new("RGB", rot.size, fill), (ox, oy), rot)

    text(width / 2, y_title, f"{data['label']}: builds and tests", f_title, TEXT, "ma")
    for k, (line, fill, ind) in enumerate(left_lines):
        text(40 + ind, y_cols + k * row_t, line, f_txt, fill)

    # right column: header row, one row per node, then the builds line key
    x0 = right - n_blk * blk_w - 40 * (n_blk - 1)
    for blk in range(n_blk):
        xs = [x0 + blk * (blk_w + 40)]
        for w in idx_w[:-1]:
            xs.append(xs[-1] + w + 24)
        text(xs[0], y_cols, idx_cols[0][0], f_smallb, TEXT2)
        for c in (1, 2):
            text(xs[c] + idx_w[c], y_cols, idx_cols[c][0], f_smallb, TEXT2, "ra")
        for r in range(per_blk):
            k = blk * per_blk + r
            if k >= len(idx_rows):
                break
            name, color = idx_rows[k][0], idx_rows[k][1]
            ym = y_cols + (r + 1) * row_h + th(f_small) / 2
            dr.rounded_rectangle([xs[0] * S, (ym - sw / 2) * S, (xs[0] + sw) * S, (ym + sw / 2) * S],
                                 radius=3 * S, fill=color)
            text(xs[0] + sw + 6, ym, name, f_small, TEXT, "lm")
            for c in (1, 2):
                text(xs[c] + idx_w[c], ym, idx_cols[c][1][k], f_small, TEXT, "rm")
    ym = y_cols + (per_blk + 1) * row_h + th(f_small) / 2
    dr.line([x0 * S, ym * S, (x0 + sw) * S, ym * S], fill=TEXT, width=2 * S)
    dr.ellipse([(x0 + sw / 2 - 3) * S, (ym - 3) * S, (x0 + sw / 2 + 3) * S, (ym + 3) * S], fill=TEXT)
    text(x0 + sw + 6, ym, f"Builds {tot['builds']:,}, the line in the top panel", f_small, TEXT, "lm")

    def xc(i):
        return left + (i + 0.5) * slot

    def y_axis(top, bot, ticks):
        vmax = ticks[-1] or 1
        for t in ticks:
            y = bot - (bot - top) * t / vmax
            dr.line([left * S, y * S, right * S, y * S], fill=GRID if t else AXIS, width=S)
            text(left - 10, y, _fmt(t), f_small, TEXT2, "rm")
        return lambda v: bot - (bot - top) * v / vmax

    def x_labels(bot):
        for i in range(0, n if buckets else 0, lab_step):
            dr.line([xc(i) * S, bot * S, xc(i) * S, (bot + 5) * S], fill=AXIS, width=S)
            text_rot(xc(i) + lab_h * 0.35, bot + 10 + lab_h * 0.35, buckets[i]["label"], f_small)

    bw = max(1.0, min(slot * 0.7, 48))

    def bar(i, ymap, segs):
        """Stacked segments [(color, value)] bottom up at bucket i, a 2px surface gap between them."""
        acc = 0.0
        for k, (c, m) in enumerate(segs):
            y0, y1 = ymap(acc), ymap(acc + m)
            acc += m
            top_seg = k == len(segs) - 1
            y0g = y0 - (0 if k == 0 else 1)  # 2px surface gap between stacked segments (1px each side)
            y1g = y1 + (0 if top_seg else 1)
            if y0g - y1g < 0.5:
                continue
            box = [(xc(i) - bw / 2) * S, y1g * S, (xc(i) + bw / 2) * S, y0g * S]
            r = min(4, bw / 2, (y0g - y1g) / 2) * S
            if top_seg and r >= 1:
                dr.rounded_rectangle(box, radius=r, fill=c, corners=(True, True, False, False))
            else:
                dr.rectangle(box, fill=c)

    def stacked(ymap, by_host_of):
        """One bar per bucket, a segment per node in legend order, the rest gray."""
        for i, b in enumerate(buckets):
            per = by_host_of(b)
            segs = [(colors[h], per.get(h, 0)) for h in shown]
            segs.append((OTHER, sum(m for h, m in per.items() if h not in colors)))
            bar(i, ymap, [(c, m) for c, m in segs if m > 0])

    # panel 1: tests per bucket stacked by node; builds as a line on the same count axis
    text(left, y_head1, head1, f_head)
    vmax1 = max([b["builds"] for b in buckets] + [b["tests"] for b in buckets] + [1])
    ymap1 = y_axis(p1_top, p1_bot, _nice_ticks(vmax1))
    # a chart saved before tests_by_host existed draws its tests as one gray stack
    stacked(ymap1, lambda b: b["tests_by_host"] if "tests_by_host" in b else {"": b["tests"]})
    pts = [(xc(i) * S, ymap1(b["builds"]) * S) for i, b in enumerate(buckets)]
    if len(pts) > 1:
        dr.line(pts, fill=TEXT, width=2 * S, joint="curve")
    if n <= 60 or len(pts) == 1:
        for x, y in pts:
            dr.ellipse([x - 6 * S, y - 6 * S, x + 6 * S, y + 6 * S], fill=SURFACE)  # surface ring
            dr.ellipse([x - 4 * S, y - 4 * S, x + 4 * S, y + 4 * S], fill=TEXT)
    for key, name in (("tests", "tests"), ("builds", "builds")):  # direct labels on each series' peak
        vals = [b[key] for b in buckets]
        if vals and max(vals) > 0:
            i = vals.index(max(vals))
            text(xc(i), ymap1(vals[i]) - 10, f"{vals[i]} {name}", f_small, TEXT, "md")
    x_labels(p1_bot)

    # panel 2: test minutes per bucket, stacked by node
    text(left, y_head2, head2, f_head)
    vmax2 = max([b["test_minutes"] for b in buckets] + [1])
    ymap2 = y_axis(p2_top, p2_bot, _nice_ticks(vmax2))
    stacked(ymap2, lambda b: b["test_minutes_by_host"])
    peak = max(range(n), key=lambda i: buckets[i]["test_minutes"]) if buckets else None
    if peak is not None and buckets[peak]["test_minutes"] > 0:
        text(xc(peak), ymap2(buckets[peak]["test_minutes"]) - 8,
             f"{buckets[peak]['test_minutes']:,.0f} min", f_small, TEXT, "md")
    x_labels(p2_bot)

    if not tot["builds"] and not tot["tests"] and not tot["tools"]:
        text(width / 2, (p1_top + p1_bot) / 2, "No runs in this range", f_head, TEXT2, "mm")
    text(right, height - 14, "generated " + _dt.datetime.now().strftime("%Y-%m-%d %H:%M"), f_small, TEXT2, "rd")

    out = img.resize((width, height), Image.LANCZOS)
    out.save(path, optimize=True)
    thumb = out.copy()
    thumb.thumbnail((480, 300), Image.LANCZOS)
    thumb_path = re.sub(r"\.png$", "_thumb.png", path)
    thumb.save(thumb_path, optimize=True)
    return path, thumb_path


# ---------------------------------------------------------------- stored charts

def _safe(container):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", container)


def _record(container, chart_id, meta):
    base = f"/reports/_activity/{_safe(container)}/{chart_id}"
    return {"id": chart_id, "png": base + ".png", "thumb": base + "_thumb.png",
            "created_at": meta.get("created_at"), "since": meta.get("since"), "until": meta.get("until"),
            "bucket": meta.get("bucket"), "totals": meta.get("totals")}


def generate(container, label, registry, since=None, until=None, bucket=None):
    data = collect(container, label, registry, since, until, bucket)
    d = os.path.join(_chart_root(), _safe(container))
    os.makedirs(d, exist_ok=True)
    chart_id = time.strftime("%Y%m%d_%H%M%S") + f"_{bucket or data['bucket']}"
    data["created_at"] = time.time()
    render_png(data, os.path.join(d, chart_id + ".png"))
    with open(os.path.join(d, chart_id + ".json"), "w") as fh:
        json.dump(data, fh, indent=1)
    return _record(container, chart_id, data), data


def list_charts(container, limit=50):
    d = os.path.join(_chart_root(), _safe(container))
    if not os.path.isdir(d):
        return []
    out = []
    for name in sorted((n for n in os.listdir(d) if n.endswith(".json")), reverse=True)[:limit]:
        chart_id = name[:-5]
        try:
            with open(os.path.join(d, name)) as fh:
                meta = json.load(fh)
        except (OSError, ValueError):
            continue
        if os.path.isfile(os.path.join(d, chart_id + ".png")):
            out.append(_record(container, chart_id, meta))
    return out


def delete_chart(container, chart_id):
    if not re.fullmatch(r"[A-Za-z0-9_]+", chart_id or ""):
        return False
    d = os.path.join(_chart_root(), _safe(container))
    gone = False
    for suffix in (".png", "_thumb.png", ".json"):
        p = os.path.join(d, chart_id + suffix)
        if os.path.isfile(p):
            os.remove(p)
            gone = True
    return gone
