import copy
import json
import os
import sqlite3
import hashlib
from collections import defaultdict
import re


BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
import storagepaths
FLASKRUNNER_HELPERDIR = "/testrunnerapp/helpers"
import testsrcpaths
TESTSRC_HELPERDIR = testsrcpaths.PYHELPERS


def __getattr__(name):
    """dbhelper.DB_PATH / REPORT_DIR, resolved per access so a storage move applies at once."""
    if name == "DB_PATH":
        return storagepaths.path("report_db")
    if name == "REPORT_DIR":
        return storagepaths.path("testlistruns")
    raise AttributeError(name)


def _may_write_schema():
    """Only a manager-capable host migrates report.sqlite (avoids two NFS write locks)."""
    try:
        import hostflags
        return hostflags.is_manager_capable()
    except Exception:
        return True


def db_stamp():
    """Changes whenever report.sqlite is written (rollback-journal mode rewrites the main file): cheap cache key, no query."""
    try:
        st = os.stat(db.DB_PATH)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _stamped(fn):
    """Memoize a read-only report query until report/test_result change (new rows, or reports removed).
    Pages call these on every refresh while results only change when a run finishes."""
    cache = {}

    def wrapper(self, *args, **kwargs):
        stamp = db_stamp()
        if cache.get("stamp") != stamp:
            cache.clear()
            cache["stamp"] = stamp
        key = (args, tuple(sorted(kwargs.items())))
        if key not in cache:
            cache[key] = fn(self, *args, **kwargs)
        return copy.deepcopy(cache[key])
    wrapper.__doc__ = fn.__doc__
    wrapper.__name__ = fn.__name__
    wrapper.cache = cache
    return wrapper


class ReportDB:
    def __init__(self):
        db_dir = os.path.dirname(self.DB_PATH)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir, exist_ok=True)
        self._init_db()


    @property
    def DB_PATH(self):
        """report_db from storagepaths per access, unless a path was assigned to this instance."""
        return self.__dict__.get("_db_path_fixed") or storagepaths.path("report_db")

    @DB_PATH.setter
    def DB_PATH(self, value):
        self.__dict__["_db_path_fixed"] = value

    @DB_PATH.deleter
    def DB_PATH(self):
        self.__dict__.pop("_db_path_fixed", None)

    def _connect(self):
        return sqlite3.connect(self.DB_PATH)


    def _init_db(self):
        if not _may_write_schema():
            return
        conn = self._connect()
        cur = conn.cursor()

        cur.execute("""
            CREATE TABLE IF NOT EXISTS report (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                path TEXT
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS test_result (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                report_id INTEGER,
                test_index INTEGER,
                test_id TEXT,
                testparentname TEXT,
                test_types TEXT,
                name TEXT,
                status TEXT,
                color TEXT,
                output TEXT,
                stdout TEXT,
                duration REAL,
                start_time REAL,
                stop_time REAL,
                screenshot TEXT
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS build_artifact (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                report_id     INTEGER NOT NULL,
                test_id       TEXT,
                artifact_key  TEXT,
                artifact_path TEXT,
                artifact_filename TEXT,
                exists_on_disk INTEGER DEFAULT 0,
                file_size     INTEGER,
                md5_hash      TEXT,
                FOREIGN KEY (report_id) REFERENCES report(id)
            )
        """)

        conn.commit()
        conn.close()


    def fetch_results_for_report(self, report_id):
        conn = self._connect()
        cur = conn.cursor()
        cur.execute(
            "SELECT * FROM test_result WHERE report_id = ? ORDER BY test_index",
            (report_id,)
        )
        rows = cur.fetchall()
        conn.close()
        return rows


    def get_latest_report_summary(self, target_id=None, known_test_ids=None):
        """Most recent report's step summary. known_test_ids (e.g. testfile_registry.keys()) restricts to reports this instance could have produced."""
        conn = self._connect()
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        if known_test_ids is not None:
            known_test_ids = list(known_test_ids)
            if not known_test_ids:
                conn.close()
                return []
            placeholders = ",".join("?" * len(known_test_ids))
            cur.execute(
                "SELECT r.id FROM report r "
                "JOIN test_result tr ON tr.report_id = r.id "
                "WHERE tr.test_id IN (%s) "
                "ORDER BY r.id DESC LIMIT 1" % placeholders,
                known_test_ids,
            )
        else:
            cur.execute("SELECT id FROM report ORDER BY id DESC LIMIT 1")
        row = cur.fetchone()
        if not row:
            conn.close()
            return []

        latest_report_id = row["id"]
        cur.execute("SELECT * FROM test_result WHERE report_id = ?", (latest_report_id,))
        rows = cur.fetchall()
        conn.close()

        summary = []
        for r in rows:
            if target_id and r["test_id"] != target_id:
                continue

            step_name = r["name"] or "Unnamed Step"
            status_raw = r["status"].upper() if r["status"] else "SKIP"
            duration_val = f"{r['duration']:.2f}" if r["duration"] is not None else "0.00"

            if "FAIL" in status_raw:
                status = "FAIL"
            elif "WARN" in status_raw:
                status = "WARN"
            elif "PASS" in status_raw:
                status = "PASS"
            else:
                status = "SKIP"

            summary.append({
                "step_name": step_name,
                "duration": duration_val,
                "status": status,
                "test_id": r["test_id"],
                "types": r["test_types"]
            })

        return summary


    def get_failed_steps_log(self, testparentname, test_types="*"):
            conn = self._connect()
            cur = conn.cursor()

            sql = """
                SELECT testparentname, test_types, name, output
                FROM test_result
                WHERE report_id = (
                    SELECT MAX(report_id)
                    FROM test_result
                    WHERE testparentname = ?
            """
            params = [testparentname]

            if test_types != "*":
                sql += " AND test_types = ?"
                params.append(test_types)

            sql += """
                )
                AND status IN ('FAIL', 'ERROR')
                ORDER BY test_index ASC
            """

            cur.execute(sql, tuple(params))
            rows = cur.fetchall()
            conn.close()

            results = [
                {
                    "testparentname": r[0],
                    "test_type": r[1],
                    "name": r[2],
                    "output": r[3]
                }
                for r in rows
            ]
            return results




    def get_max_report_id(self):
        conn = self._connect()
        cur = conn.cursor()
        cur.execute("SELECT MAX(id) FROM report")
        row = cur.fetchone()
        conn.close()
        return row[0] if row else None


    @_stamped
    def get_all_reports_summary(self, test_parent_name=None, per_parent_limit=None):
        """Report-level summaries newest first. per_parent_limit: N newest reports per parent testlist."""
        conn = self._connect()
        cur = conn.cursor()

        query = """
            SELECT
                r.id as report_id,
                r.path,
                SUM(tr.duration) as total_duration,
                CASE
                    WHEN SUM(CASE WHEN tr.status IN ('FAIL', 'ERROR') THEN 1 ELSE 0 END) > 0 THEN 'FAIL'
                    WHEN SUM(CASE WHEN tr.status = 'WARN' THEN 1 ELSE 0 END) > 0 THEN 'WARN'
                    ELSE 'PASS'
                END as overall_status,
                MIN(tr.start_time) as report_start,
                MIN(tr.test_id) as test_id,
                MIN(tr.testparentname) as testparentname
            FROM report r
            LEFT JOIN test_result tr ON r.id = tr.report_id
        """

        params = []
        if test_parent_name:
            query += " WHERE tr.testparentname = ?"
            params.append(test_parent_name)

        query += """
            GROUP BY r.id, r.path
        """

        if per_parent_limit is not None:
            query = """
                SELECT path, total_duration, overall_status, report_start, test_id, testparentname
                FROM (
                    -- test_id  the parent name is a display
                    -- label that gets renamed ("openwatcom1" -> "OpenWatcom
                    -- Bartest"), which would split one testlist's history into
                    -- several partitions and show 3 reports for each of them.
                    SELECT *, ROW_NUMBER() OVER (
                        PARTITION BY test_id ORDER BY report_id DESC
                    ) as parent_rank
                    FROM (%s)
                )
                WHERE parent_rank <= ?
            """ % query
            params.append(per_parent_limit)
        else:
            query = """
                SELECT path, total_duration, overall_status, report_start, test_id, testparentname
                FROM (%s)
            """ % query

        query += " ORDER BY report_id DESC"

        cur.execute(query, params)
        rows = cur.fetchall()
        conn.close()

        return [(r[0], f"{r[1]:.2f}" if r[1] is not None else "0.00", r[2].upper() if r[2] else "", r[3], r[4], r[5])
                for r in rows]


    def init_report_db(self):
        if not _may_write_schema():
            return
        db_dir = os.path.dirname(self.DB_PATH)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir, exist_ok=True)

        conn = self._connect()
        cur = conn.cursor()

        cur.execute("""
            CREATE TABLE IF NOT EXISTS report (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                path TEXT
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS test_result (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                report_id INTEGER,
                test_index INTEGER,
                test_id TEXT,
                testparentname TEXT,
                test_types TEXT,
                name TEXT,
                status TEXT,
                color TEXT,
                output TEXT,
                stdout TEXT,
                duration REAL,
                start_time REAL,
                stop_time REAL,
                screenshot TEXT
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS build_artifact (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                report_id         INTEGER NOT NULL,
                test_id           TEXT,
                artifact_key      TEXT,
                artifact_path     TEXT,
                artifact_filename TEXT,
                exists_on_disk    INTEGER DEFAULT 0,
                file_size         INTEGER,
                md5_hash          TEXT,
                FOREIGN KEY (report_id) REFERENCES report(id)
            )
        """)

        cur.execute("""
            CREATE INDEX IF NOT EXISTS ix_test_result_parent_types_report
            ON test_result (testparentname, test_types, report_id)
        """)

        cur.execute("""
            CREATE INDEX IF NOT EXISTS ix_test_result_report
            ON test_result (report_id)
        """)

        # get_latest_by_cell* filter on test_id; without this each call scans all of test_result
        # (once per VM config on the container page).
        cur.execute("""
            CREATE INDEX IF NOT EXISTS ix_test_result_test_report
            ON test_result (test_id, report_id, status, start_time)
        """)

        # Covering indexes for the container page's summaries: test_result rows carry the
        # output text (~20 MB in all), so reading them over NFS is what made the page slow.
        cur.execute("""
            CREATE INDEX IF NOT EXISTS ix_test_result_parent_report_cov
            ON test_result (testparentname, report_id, test_id, status, duration, start_time)
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS ix_test_result_named_status_cov
            ON test_result (testparentname, test_types, report_id, test_id, status)
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS ix_test_result_report_status
            ON test_result (report_id, status, start_time)
        """)

        self._ensure_report_host_columns(conn)

        conn.commit()
        conn.close()

    HOST_COLUMNS = ("host", "host_arch", "host_flags", "tags")  # tags: JSON {key: value} from reporthelper.collect_tags

    def _ensure_report_host_columns(self, conn):
        if getattr(self, "_host_columns_ok", False):
            return
        self._host_columns_ok = True
        have ={r[1] for r in conn.execute("PRAGMA table_info(report)")}
        for col in self.HOST_COLUMNS:
            if col not in have:
                try:
                    conn.execute(f"ALTER TABLE report ADD COLUMN {col} TEXT")
                except sqlite3.OperationalError:
                    pass

    def populate_sqlite(self, test_id, testparentname, test_types, results, html_report_path, total_duration=0.00, get_start=None, get_stop=None, config=None, host=None, host_arch=None, host_flags=None, tags=None):
        subdir_path = os.path.dirname(html_report_path)
        screenshot_map = defaultdict(list)
        for fname in os.listdir(subdir_path):
            if fname.endswith((".png", ".gif")):
                m = re.match(r"screenshot-[^-]+-(\d+)(?:-\d+)?\.(png|gif)$", fname)
                if m:
                    step_num = int(m.group(1))
                    screenshot_map[step_num].append(fname)

        conn = self._connect()
        cur = conn.cursor()

        try:
            cur.execute("ALTER TABLE report ADD COLUMN total_duration REAL")
        except sqlite3.OperationalError:
            pass

        rel_path = os.path.relpath(html_report_path, os.path.dirname(subdir_path)).replace(os.sep, "/")
        self._ensure_report_host_columns(conn)
        cur.execute(
            "INSERT INTO report (path, total_duration, host, host_arch, host_flags, tags) VALUES (?, ?, ?, ?, ?, ?)",
            (rel_path, round(total_duration, 2), host, host_arch, host_flags,
             json.dumps(tags, sort_keys=True) if tags else None)
        )

        report_id = cur.lastrowid

        for idx, (name, status, color, output, stdout, duration) in enumerate(results, start=1):
            start_ts = get_start(name) if get_start else None
            stop_ts = get_stop(name) if get_stop else None
            screenshots = ",".join(screenshot_map.get(idx, []))
            cur.execute(
                """
                INSERT INTO test_result
                (report_id, test_index, test_id, testparentname, test_types, name, status, color, output, stdout, duration, start_time, stop_time, screenshot)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    report_id,
                    idx,
                    test_id,
                    testparentname,
                    test_types,
                    name,
                    status,
                    color,
                    output,
                    stdout,
                    duration,
                    start_ts,
                    stop_ts,
                    screenshots
                )
            )

        conn.commit()
        conn.close()

        if config:
            self.save_build_artifacts(report_id, test_id, config)

        return report_id



    # (config_key, label) of build output artifacts
    ARTIFACT_KEYS = [
        ("prg_filepath",    "PRG file"),
        ("d64_drive8_file", "Disk image (drive 8)"),
        ("d64_drive9_file", "Disk image (drive 9)"),
    ]

    @staticmethod
    def _resolve_config(tmpl: str, config: dict, passes: int = 6) -> str:
        """Multi-pass {token} resolver — mirrors repair_config._resolve."""
        s = str(tmpl)
        for _ in range(passes):
            prev = s
            s = re.sub(
                r"\{([^}]+)\}",
                lambda m: str(config[m.group(1)]) if m.group(1) in config else m.group(0),
                s,
            )
            if s == prev:
                break
        return s

    def extract_build_artifacts(self, config: dict) -> list[dict]:
        """Resolve build artifact paths from a CONFIG dict -> [{artifact_key, artifact_path, artifact_filename, exists_on_disk, file_size, md5_hash}]"""
        artifacts = []
        token_re = re.compile(r"\{[^}]+\}")

        for key, label in self.ARTIFACT_KEYS:
            raw = config.get(key)
            if not raw or str(raw).strip() in ("", "None", "null"):
                continue

            resolved = self._resolve_config(str(raw), config)

            if token_re.search(resolved) or not resolved.startswith("/"):
                continue

            exists    = os.path.isfile(resolved)
            file_size = None
            md5_hash  = None

            if exists:
                file_size = os.path.getsize(resolved)
                try:
                    h = hashlib.md5()
                    with open(resolved, "rb") as f:
                        for chunk in iter(lambda: f.read(65536), b""):
                            h.update(chunk)
                    md5_hash = h.hexdigest()
                except OSError:
                    pass

            artifacts.append({
                "artifact_key":      label,
                "artifact_path":     resolved,
                "artifact_filename": os.path.basename(resolved),
                "exists_on_disk":    1 if exists else 0,
                "file_size":         file_size,
                "md5_hash":          md5_hash,
            })

        return artifacts

    def save_build_artifacts(self, report_id: int, test_id: str, config: dict) -> None:
        """CONFIG build artifacts -> build_artifact table."""
        artifacts = self.extract_build_artifacts(config)
        if not artifacts:
            return

        conn = self._connect()
        cur = conn.cursor()

        cur.execute("""
            CREATE TABLE IF NOT EXISTS build_artifact (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                report_id         INTEGER NOT NULL,
                test_id           TEXT,
                artifact_key      TEXT,
                artifact_path     TEXT,
                artifact_filename TEXT,
                exists_on_disk    INTEGER DEFAULT 0,
                file_size         INTEGER,
                md5_hash          TEXT,
                FOREIGN KEY (report_id) REFERENCES report(id)
            )
        """)
        for col, coldef in [
            ("artifact_filename", "TEXT"),
            ("md5_hash",          "TEXT"),
        ]:
            try:
                cur.execute(f"ALTER TABLE build_artifact ADD COLUMN {col} {coldef}")
            except sqlite3.OperationalError:
                pass

        for a in artifacts:
            cur.execute(
                """
                INSERT INTO build_artifact
                    (report_id, test_id, artifact_key, artifact_path,
                     artifact_filename, exists_on_disk, file_size, md5_hash)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (report_id, test_id,
                 a["artifact_key"], a["artifact_path"],
                 a["artifact_filename"],
                 a["exists_on_disk"], a["file_size"], a["md5_hash"])
            )

        conn.commit()
        conn.close()

    def get_build_artifacts(self, report_id: int) -> list[dict]:
        """Return all build artifacts for a given report_id."""
        conn = self._connect()
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("""
            SELECT artifact_key, artifact_path, artifact_filename,
                   exists_on_disk, file_size, md5_hash
            FROM build_artifact
            WHERE report_id = ?
            ORDER BY id ASC
        """, (report_id,))
        rows = cur.fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def get_latest_build_artifacts(self, test_id: str) -> list[dict]:
        """Build artifacts of the most recent report for a test_id."""
        conn = self._connect()
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("""
            SELECT ba.artifact_key, ba.artifact_path, ba.artifact_filename,
                   ba.exists_on_disk, ba.file_size, ba.md5_hash
            FROM build_artifact ba
            WHERE ba.report_id = (
                SELECT MAX(report_id) FROM build_artifact WHERE test_id = ?
            )
            ORDER BY ba.id ASC
        """, (test_id,))
        rows = cur.fetchall()
        conn.close()
        return [dict(r) for r in rows]


    def get_reports_by_test_id(self, test_id):
        conn = self._connect()
        cur = conn.cursor()
        cur.execute("""
            SELECT DISTINCT r.id,
                            r.path
            FROM report r
            JOIN test_result tr ON tr.report_id = r.id
            WHERE tr.test_id = ?
            ORDER BY r.id DESC
        """, (test_id,))
        rows = cur.fetchall()
        conn.close()

        reports = []
        for r in rows:
            filepath = r[1]
            reports.append({
                "report_id": r[0],
                "filepath": filepath,
                "filename": os.path.basename(filepath),
                "timestamp": os.path.dirname(filepath)
            })
        return reports
    

    @_stamped
    def get_latest_namedteststatus(self, testparentname=None):
        conn = self._connect()
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()

        query = """
        SELECT t1.testparentname, t1.test_id, t1.test_types, t1.status 
        FROM test_result t1
        WHERE t1.report_id = (
            SELECT MAX(t2.report_id) 
            FROM test_result t2 
            WHERE t2.testparentname = t1.testparentname 
            AND t2.test_types = t1.test_types
        )
        """
        params = []

        if testparentname:
            query += " AND t1.testparentname = ?"
            params.append(testparentname)

        cur.execute(query, params)
        rows = cur.fetchall()
        conn.close()

        results = {}
        for r in rows:
            test_id = r["test_id"]
            types = r["test_types"]
            parent_name = r["testparentname"]
            status_raw = r["status"].upper() if r["status"] else "None"

            dict_key = (parent_name, test_id, types)

            if dict_key not in results:
                results[dict_key] = {
                    "testparentname": parent_name,
                    "test_id": test_id,
                    "types": types,
                    "status": "None"
                }

            if status_raw == "FAIL" or status_raw == "ERROR":
                results[dict_key]["status"] = "FAIL"
            elif status_raw == "WARN" and results[dict_key]["status"] not in ("FAIL",):
                results[dict_key]["status"] = "WARN"
            elif "SKIP" in status_raw and results[dict_key]["status"] not in ("FAIL", "WARN"):
                results[dict_key]["status"] = "SKIP"
            elif status_raw == "PASS" and results[dict_key]["status"] not in ("FAIL", "WARN", "SKIP"):
                results[dict_key]["status"] = "PASS"

        return list(results.values())



    @staticmethod
    def _derive_status(results):
        """Per-step statuses -> PASS/WARN/FAIL/SKIP; precedence FAIL > WARN > SKIP > PASS."""
        statuses = [(r.get("status") or "").upper() for r in results]
        if any(s in ("FAIL", "ERROR") for s in statuses):
            return "FAIL"
        if any(s == "WARN" for s in statuses):
            return "WARN"
        if any("SKIP" in s for s in statuses):
            return "SKIP"
        return "PASS" if results else "UNKNOWN"

    def list_reports(self, limit=50):
        """Reports with rolled-up status, newest first: [{report_id, path, timestamp, total_duration, status}]
        timestamp = report subdir name (e.g. 20260704_120000).
        """
        conn = self._connect()
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("""
            SELECT r.id AS report_id,
                   r.path AS path,
                   SUM(tr.duration) AS total_duration,
                   CASE
                       WHEN SUM(CASE WHEN tr.status IN ('FAIL', 'ERROR') THEN 1 ELSE 0 END) > 0 THEN 'FAIL'
                       WHEN SUM(CASE WHEN tr.status = 'WARN' THEN 1 ELSE 0 END) > 0 THEN 'WARN'
                       WHEN SUM(CASE WHEN tr.status LIKE '%SKIP%' THEN 1 ELSE 0 END) > 0 THEN 'SKIP'
                       ELSE 'PASS'
                   END AS status,
                   MIN(tr.start_time) AS started_at
            FROM report r
            LEFT JOIN test_result tr ON tr.report_id = r.id
            GROUP BY r.id, r.path
            ORDER BY r.id DESC
            LIMIT ?
        """, (limit,))
        rows = cur.fetchall()
        conn.close()

        out = []
        for r in rows:
            path = r["path"] or ""
            out.append({
                "report_id":      r["report_id"],
                "path":           path,
                "timestamp":      os.path.dirname(path) or path,
                "total_duration": round(r["total_duration"], 2) if r["total_duration"] is not None else 0.0,
                "status":         (r["status"] or "UNKNOWN").upper(),
                "started_at":     r["started_at"],
            })
        return out

    def get_report_json(self, report_id):
        """Report metadata + per-step results + build artifacts; None if report_id is unknown."""
        conn = self._connect()
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()

        self._ensure_report_host_columns(conn)
        cur.execute("SELECT id, path, host, host_arch, host_flags, tags FROM report WHERE id = ?", (report_id,))
        report_row = cur.fetchone()
        if not report_row:
            conn.close()
            return None

        cur.execute(
            "SELECT * FROM test_result WHERE report_id = ? ORDER BY test_index",
            (report_id,),
        )
        result_rows = cur.fetchall()
        conn.close()

        results = []
        for r in result_rows:
            screenshots = [s for s in (r["screenshot"] or "").split(",") if s]
            results.append({
                "index":     r["test_index"],
                "test_id":   r["test_id"],
                "name":      r["name"],
                "status":    r["status"],
                "duration":  r["duration"],
                "output":    r["output"],
                "stdout":    r["stdout"],
                "start_time": r["start_time"],
                "stop_time":  r["stop_time"],
                "screenshots": screenshots,
            })

        path = report_row["path"] or ""
        return {
            "report_id":      report_row["id"],
            "path":           path,
            "timestamp":      os.path.dirname(path) or path,
            "status":         self._derive_status(results),
            "total_duration": round(sum(x["duration"] or 0.0 for x in results), 2),
            "host":           report_row["host"],
            "host_arch":      report_row["host_arch"],
            "host_flags":     [f for f in (report_row["host_flags"] or "").split(",") if f],
            "tags":           json.loads(report_row["tags"] or "{}"),
            "results":        results,
            "artifacts":      self.get_build_artifacts(report_id),
        }

    def get_report_id_for_path(self, rel_path):
        """Stored relative report path (e.g. '20260704.../mod.html') -> report_id, else None."""
        conn = self._connect()
        cur = conn.cursor()
        cur.execute(
            "SELECT id FROM report WHERE path = ? ORDER BY id DESC LIMIT 1",
            (rel_path,),
        )
        row = cur.fetchone()
        conn.close()
        return row[0] if row else None



    def get_report_ids_for_test_id(self, test_id):
        """Report ids holding results for one test_id, newest first."""
        conn = self._connect()
        cur = conn.cursor()
        cur.execute(
            """
            SELECT DISTINCT r.id FROM report r
            JOIN test_result tr ON tr.report_id = r.id
            WHERE tr.test_id = ?
            ORDER BY r.id DESC
            """,
            (test_id,),
        )
        ids = [r[0] for r in cur.fetchall()]
        conn.close()
        return ids

    def get_latest_by_cell(self, test_id, cells=None):
        """{cell: {report_id, path, status, start, host}}: newest report of a test_id per cell (report tag "cell").
        cells=None: all found; "" = runs with no cell. Status rule as get_reports_index.
        """
        conn = self._connect()
        self._ensure_report_host_columns(conn)
        cur = conn.cursor()
        cur.execute("""
            SELECT r.id, r.path, r.host, r.tags,
                   CASE
                       WHEN SUM(CASE WHEN tr.status IN ('FAIL', 'ERROR') THEN 1 ELSE 0 END) > 0 THEN 'FAIL'
                       WHEN SUM(CASE WHEN tr.status = 'WARN' THEN 1 ELSE 0 END) > 0 THEN 'WARN'
                       ELSE 'PASS'
                   END,
                   MIN(tr.start_time)
            FROM report r
            JOIN test_result tr ON tr.report_id = r.id
            WHERE tr.test_id = ?
            GROUP BY r.id
            ORDER BY r.id DESC
        """, (test_id,))
        out = {}
        for rid, path, host, tags, status, start in cur.fetchall():
            try:
                cell = (json.loads(tags) if tags else {}).get("cell") or ""
            except ValueError:
                cell = ""
            if cell in out or (cells is not None and cell not in cells):
                continue
            out[cell] = {"report_id": rid, "path": path, "status": status,
                         "start": start, "host": host}
        conn.close()
        return out

    def get_latest_by_cell_many(self, test_ids):
        """{test_id: {cell: run}} as get_latest_by_cell, for many test ids in one query (one connection, no per-test scan)."""
        test_ids = sorted(set(test_ids))
        out = {t: {} for t in test_ids}
        if not test_ids:
            return out
        conn = self._connect()
        try:
            stamp = (tuple(test_ids), db_stamp())
            hit = getattr(self, "_latest_many_cache", None)
            if hit and hit[0] == stamp:
                return copy.deepcopy(hit[1])
            for i in range(0, len(test_ids), 500):
                chunk = test_ids[i:i + 500]
                cur = conn.execute(f"""
                    SELECT tr.test_id, r.id, r.path, r.host, r.tags,
                           CASE
                               WHEN SUM(CASE WHEN tr.status IN ('FAIL', 'ERROR') THEN 1 ELSE 0 END) > 0 THEN 'FAIL'
                               WHEN SUM(CASE WHEN tr.status = 'WARN' THEN 1 ELSE 0 END) > 0 THEN 'WARN'
                               ELSE 'PASS'
                           END,
                           MIN(tr.start_time)
                    FROM report r
                    JOIN test_result tr ON tr.report_id = r.id
                    WHERE tr.test_id IN ({','.join('?' * len(chunk))})
                    GROUP BY tr.test_id, r.id
                    ORDER BY r.id DESC
                """, chunk)
                for tid, rid, path, host, tags, status, start in cur.fetchall():
                    try:
                        cell = (json.loads(tags) if tags else {}).get("cell") or ""
                    except ValueError:
                        cell = ""
                    out[tid].setdefault(cell, {"report_id": rid, "path": path, "status": status,
                                               "start": start, "host": host})
            self._latest_many_cache = (stamp, copy.deepcopy(out))
        finally:
            conn.close()
        return out

    def get_latest_by_cell_system(self, test_id, cells=None):
        """{cell: {system: {report_id, path, status, start, host}}}: as get_latest_by_cell, per system type
        (report.host_arch: LINUX_PHY, WIN_PHY, ...; "UNKNOWN" if unrecorded).
        """
        conn = self._connect()
        self._ensure_report_host_columns(conn)
        cur = conn.cursor()
        cur.execute("""
            SELECT r.id, r.path, r.host, r.host_arch, r.tags,
                   CASE
                       WHEN SUM(CASE WHEN tr.status IN ('FAIL', 'ERROR') THEN 1 ELSE 0 END) > 0 THEN 'FAIL'
                       WHEN SUM(CASE WHEN tr.status = 'WARN' THEN 1 ELSE 0 END) > 0 THEN 'WARN'
                       ELSE 'PASS'
                   END,
                   MIN(tr.start_time)
            FROM report r
            JOIN test_result tr ON tr.report_id = r.id
            WHERE tr.test_id = ?
            GROUP BY r.id
            ORDER BY r.id DESC
        """, (test_id,))
        out = {}
        for rid, path, host, arch, tags, status, start in cur.fetchall():
            try:
                cell = (json.loads(tags) if tags else {}).get("cell") or ""
            except ValueError:
                cell = ""
            if cells is not None and cell not in cells:
                continue
            by_sys = out.setdefault(cell, {})
            system = arch or "UNKNOWN"
            if system not in by_sys:
                by_sys[system] = {"report_id": rid, "path": path, "status": status,
                                  "start": start, "host": host}
        conn.close()
        return out

    def get_latest_by_cell_system_slot(self, test_id, cells, slot_of):
        """{slot: {cell: {system: run}}} as get_latest_by_cell_system, split by the build slot each report ran against
        (slot_of: {report_id: slot}); reports with no slot are left out."""
        conn = self._connect()
        self._ensure_report_host_columns(conn)
        cur = conn.cursor()
        cur.execute("""
            SELECT r.id, r.path, r.host, r.host_arch, r.tags,
                   CASE
                       WHEN SUM(CASE WHEN tr.status IN ('FAIL', 'ERROR') THEN 1 ELSE 0 END) > 0 THEN 'FAIL'
                       WHEN SUM(CASE WHEN tr.status = 'WARN' THEN 1 ELSE 0 END) > 0 THEN 'WARN'
                       ELSE 'PASS'
                   END,
                   MIN(tr.start_time)
            FROM report r
            JOIN test_result tr ON tr.report_id = r.id
            WHERE tr.test_id = ?
            GROUP BY r.id
            ORDER BY r.id DESC
        """, (test_id,))
        out = {}
        for rid, path, host, arch, tags, status, start in cur.fetchall():
            slot = slot_of.get(rid)
            if not slot:
                continue
            try:
                cell = (json.loads(tags) if tags else {}).get("cell") or ""
            except ValueError:
                cell = ""
            if cells is not None and cell not in cells:
                continue
            by_sys = out.setdefault(slot, {}).setdefault(cell, {})
            system = arch or "UNKNOWN"
            if system not in by_sys:
                by_sys[system] = {"report_id": rid, "path": path, "status": status,
                                  "start": start, "host": host}
        conn.close()
        return out

    def get_reports_index(self):
        """/reports page rows newest first: dicts (report_id, path, duration, status, start, test_id, parent). Grouping/status as get_all_reports_summary."""
        conn = self._connect()
        self._ensure_report_host_columns(conn)
        cur = conn.cursor()
        cur.execute("""
            SELECT r.id, r.path, SUM(tr.duration),
                   CASE
                       WHEN SUM(CASE WHEN tr.status IN ('FAIL', 'ERROR') THEN 1 ELSE 0 END) > 0 THEN 'FAIL'
                       WHEN SUM(CASE WHEN tr.status = 'WARN' THEN 1 ELSE 0 END) > 0 THEN 'WARN'
                       ELSE 'PASS'
                   END,
                   MIN(tr.start_time), MIN(tr.test_id), MIN(tr.testparentname),
                   r.host, r.host_arch, r.host_flags, r.tags
            FROM report r
            LEFT JOIN test_result tr ON r.id = tr.report_id
            GROUP BY r.id, r.path
            ORDER BY r.id DESC
        """)
        rows = cur.fetchall()
        conn.close()
        return [{"host": r[7], "host_arch": r[8], "host_flags": r[9],
                 "tags": json.loads(r[10]) if r[10] else {}, "report_id": r[0], "path": r[1],
                 "duration": f"{r[2]:.2f}" if r[2] is not None else "0.00",
                 "status": r[3], "start": r[4], "test_id": r[5], "parent": r[6]}
                for r in rows]

    def get_report_hosts_by_test_id(self, test_id):
        """{report_id: {"host", "host_arch", "status"}} for every report of a test_id; status = this test's verdict (FAIL > WARN > PASS)."""
        conn = self._connect()
        self._ensure_report_host_columns(conn)
        cur = conn.cursor()
        cur.execute("""
            SELECT r.id, r.host, r.host_arch,
                   CASE
                       WHEN SUM(CASE WHEN tr.status IN ('FAIL', 'ERROR') THEN 1 ELSE 0 END) > 0 THEN 'FAIL'
                       WHEN SUM(CASE WHEN tr.status = 'WARN' THEN 1 ELSE 0 END) > 0 THEN 'WARN'
                       ELSE 'PASS'
                   END
            FROM report r
            JOIN test_result tr ON tr.report_id = r.id
            WHERE tr.test_id = ?
            GROUP BY r.id
        """, (test_id,))
        rows = cur.fetchall()
        conn.close()
        return {r[0]: {"host": r[1], "host_arch": r[2], "status": r[3]} for r in rows}

    def get_report_ids_for_testparentname(self, testparentname):
        """Report ids for every test_id that shares this container's testparentname, newest first
        (keyed on testparentname, not the live registry, so renamed testlists are included).
        Used by both archive modes: newest N of the container, or whole container.
        """
        conn = self._connect()
        cur = conn.cursor()
        cur.execute(
            """
            SELECT DISTINCT r.id FROM report r
            JOIN test_result tr ON tr.report_id = r.id
            WHERE tr.testparentname = ?
            ORDER BY r.id DESC
            """,
            (testparentname,),
        )
        ids = [row[0] for row in cur.fetchall()]
        conn.close()
        return ids

    @_stamped
    def runtime_estimate(self, test_id, n=3):
        """Median total_duration of test_id's n newest reports as {"seconds", "runs"}, or None with no history."""
        conn = self._connect()
        try:
            rows = [r[0] for r in conn.execute(
                "SELECT total_duration FROM report WHERE id IN "
                "(SELECT report_id FROM test_result WHERE test_id = ?) "
                "AND total_duration > 0 ORDER BY id DESC LIMIT ?", (test_id, n))]
        finally:
            conn.close()
        if not rows:
            return None
        rows.sort()
        mid = len(rows) // 2
        med = rows[mid] if len(rows) % 2 else (rows[mid - 1] + rows[mid]) / 2
        return {"seconds": round(med, 1), "runs": len(rows)}

    @_stamped
    def get_results_since(self, since_ts, test_ids=None, status="FAIL", include_steps=False, limit=200):
        """Per-run results that started at/after since_ts (epoch seconds), newest first.

        One row per (report, test_id), rolled up like list_reports: FAIL (any FAIL/ERROR step),
        WARN, SKIP, else PASS. status = "FAIL" | "PASS" | "ALL" (anything else = that rollup value).
        test_ids = tuple of module dot-paths to restrict to (None = every test).
        include_steps adds each non-passing step's name/status/output to the row.
        A run's start = its first step's start_time; runs with no step timestamps are not matched.
        """
        status = (status or "ALL").upper()
        where, params = [], []
        if test_ids is not None:
            if not test_ids:
                return []
            where.append("tr.test_id IN (%s)" % ",".join("?" * len(test_ids)))
            params.extend(test_ids)
        sql = """
            SELECT tr.report_id AS report_id, tr.test_id AS test_id,
                   MAX(tr.testparentname) AS testparentname,
                   r.path AS path, r.host AS host,
                   MIN(tr.start_time) AS started_at, MAX(tr.stop_time) AS stopped_at,
                   COUNT(*) AS steps,
                   SUM(CASE WHEN tr.status IN ('FAIL', 'ERROR') THEN 1 ELSE 0 END) AS n_fail,
                   SUM(CASE WHEN tr.status = 'WARN' THEN 1 ELSE 0 END) AS n_warn,
                   SUM(CASE WHEN tr.status LIKE '%SKIP%' THEN 1 ELSE 0 END) AS n_skip
            FROM test_result tr
            JOIN report r ON r.id = tr.report_id
        """
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " GROUP BY tr.report_id, tr.test_id HAVING MIN(tr.start_time) >= ?"
        params.append(float(since_ts))

        conn = self._connect()
        self._ensure_report_host_columns(conn)
        conn.row_factory = sqlite3.Row
        out = []
        for row in conn.execute(sql + " ORDER BY started_at DESC", params):
            if row["n_fail"]:
                roll = "FAIL"
            elif row["n_warn"]:
                roll = "WARN"
            elif row["n_skip"]:
                roll = "SKIP"
            else:
                roll = "PASS"
            if status != "ALL" and roll != status:
                continue
            out.append({
                "report_id": row["report_id"], "test_id": row["test_id"],
                "testparentname": row["testparentname"], "status": roll,
                "started_at": row["started_at"], "stopped_at": row["stopped_at"],
                "steps": row["steps"], "failed_steps": row["n_fail"],
                "path": row["path"], "host": row["host"],
            })
            if len(out) >= limit:
                break
        if include_steps:
            for item in out:
                item["bad_steps"] = [
                    {"index": s["test_index"], "name": s["name"], "status": s["status"], "output": s["output"]}
                    for s in conn.execute(
                        "SELECT test_index, name, status, output FROM test_result "
                        "WHERE report_id = ? AND test_id = ? AND status IN ('FAIL', 'ERROR', 'WARN') "
                        "ORDER BY test_index", (item["report_id"], item["test_id"]))]
        conn.close()
        return out

    def get_report_bundle(self, report_id):
        """Report row + test_result + build_artifact rows as plain dicts, for archiving; None if missing."""
        conn = self._connect()
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()

        cur.execute("SELECT * FROM report WHERE id = ?", (report_id,))
        report_row = cur.fetchone()
        if report_row is None:
            conn.close()
            return None

        cur.execute(
            "SELECT * FROM test_result WHERE report_id = ? ORDER BY test_index",
            (report_id,),
        )
        test_results = [dict(r) for r in cur.fetchall()]

        cur.execute("SELECT * FROM build_artifact WHERE report_id = ?", (report_id,))
        build_artifacts = [dict(r) for r in cur.fetchall()]

        conn.close()
        return {
            "report": dict(report_row),
            "test_results": test_results,
            "build_artifacts": build_artifacts,
        }

    def delete_report(self, report_id):
        """Remove a report and its child rows (only after the archive.db copy is verified)."""
        conn = self._connect()
        cur = conn.cursor()
        try:
            cur.execute("DELETE FROM build_artifact WHERE report_id = ?", (report_id,))
            cur.execute("DELETE FROM test_result WHERE report_id = ?", (report_id,))
            cur.execute("DELETE FROM report WHERE id = ?", (report_id,))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


db = ReportDB()