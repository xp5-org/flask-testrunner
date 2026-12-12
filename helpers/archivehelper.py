"""archive.db connector: archived twin of report.sqlite.
Archive = rows to archive.db, read back and verified, reports/<dir> moved to reports_archive/, rows removed from report.sqlite.
"""
import os
import shutil
import sqlite3

import storagepaths


class ArchiveDB:
    """report/test_result/build_artifact shape of ReportDB plus archived_at; separate file."""

    def __init__(self, db_path=None):
        self._fixed = db_path
        self._ready = None

    @property
    def db_path(self):
        """The given path, else archive_db from storagepaths, read per call so a move applies at once."""
        return self._fixed or storagepaths.path("archive_db")

    def _connect(self):
        p = self.db_path
        if self._ready != p:
            self._ready = p
            if os.path.dirname(p):
                os.makedirs(os.path.dirname(p), exist_ok=True)
            self._init_db()
        conn = sqlite3.connect(p)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        conn = self._connect()
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS report (
                id INTEGER PRIMARY KEY,
                path TEXT,
                total_duration REAL,
                archived_at REAL
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS test_result (
                id INTEGER PRIMARY KEY,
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
                id INTEGER PRIMARY KEY,
                report_id INTEGER,
                test_id TEXT,
                artifact_key TEXT,
                artifact_path TEXT,
                artifact_filename TEXT,
                exists_on_disk INTEGER DEFAULT 0,
                file_size INTEGER,
                md5_hash TEXT
            )
        """)
        have = {r[1] for r in cur.execute("PRAGMA table_info(report)")}
        for col in ("host", "host_arch", "host_flags", "tags"):
            if col not in have:
                cur.execute(f"ALTER TABLE report ADD COLUMN {col} TEXT")
        cur.execute("CREATE INDEX IF NOT EXISTS ix_archive_test_result_report ON test_result (report_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS ix_archive_build_artifact_report ON build_artifact (report_id)")
        conn.commit()
        conn.close()

    def write_bundle(self, bundle):
        """Insert one report's rows (ids preserved; INSERT OR REPLACE)."""
        report = bundle["report"]
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute(
                "INSERT OR REPLACE INTO report (id, path, total_duration, host, host_arch, "
                "host_flags, tags, archived_at) VALUES (?, ?, ?, ?, ?, ?, ?, strftime('%s','now'))",
                (report["id"], report["path"], report.get("total_duration"),
                 report.get("host"), report.get("host_arch"), report.get("host_flags"),
                 report.get("tags")),
            )

            cur.execute("DELETE FROM test_result WHERE report_id = ?", (report["id"],))
            for r in bundle["test_results"]:
                cur.execute(
                    """INSERT INTO test_result
                       (id, report_id, test_index, test_id, testparentname, test_types,
                        name, status, color, output, stdout, duration, start_time,
                        stop_time, screenshot)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (r["id"], r["report_id"], r["test_index"], r["test_id"],
                     r["testparentname"], r["test_types"], r["name"], r["status"],
                     r["color"], r["output"], r["stdout"], r["duration"],
                     r["start_time"], r["stop_time"], r["screenshot"]),
                )

            cur.execute("DELETE FROM build_artifact WHERE report_id = ?", (report["id"],))
            for a in bundle["build_artifacts"]:
                cur.execute(
                    """INSERT INTO build_artifact
                       (id, report_id, test_id, artifact_key, artifact_path,
                        artifact_filename, exists_on_disk, file_size, md5_hash)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (a["id"], a["report_id"], a["test_id"], a["artifact_key"],
                     a["artifact_path"], a["artifact_filename"], a["exists_on_disk"],
                     a["file_size"], a["md5_hash"]),
                )

            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def read_bundle(self, report_id):
        """Rows persisted by write_bundle, for verification; None if absent."""
        conn = self._connect()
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

    def list_reports(self, limit=200):
        """For verifying/browsing what's already archived."""
        conn = self._connect()
        cur = conn.cursor()
        cur.execute(
            "SELECT id, path, total_duration, archived_at FROM report "
            "ORDER BY archived_at DESC, id DESC LIMIT ?",
            (limit,),
        )
        rows = [dict(r) for r in cur.fetchall()]
        conn.close()
        return rows


archive_db = ArchiveDB()


def _bundle_rows_match(source_rows, archived_rows):
    if len(source_rows) != len(archived_rows):
        return False
    by_id = {r["id"]: r for r in archived_rows}
    for src in source_rows:
        arc = by_id.get(src["id"])
        if arc is None:
            return False
        for key, value in src.items():
            if arc.get(key) != value:
                return False
    return True


def _bundles_match(source, archived):
    if archived is None:
        return False
    src_report = source["report"]
    arc_report = archived["report"]
    for key in ("id", "path", "total_duration", "host", "host_arch", "host_flags", "tags"):
        if src_report.get(key) != arc_report.get(key):
            return False
    if not _bundle_rows_match(source["test_results"], archived["test_results"]):
        return False
    if not _bundle_rows_match(source["build_artifacts"], archived["build_artifacts"]):
        return False
    return True


def _relative_files(root):
    out = {}
    for dirpath, _dirs, filenames in os.walk(root):
        for fname in filenames:
            full = os.path.join(dirpath, fname)
            rel = os.path.relpath(full, root)
            out[rel] = os.path.getsize(full)
    return out


def _dirs_match(src_dir, dst_dir):
    return _relative_files(src_dir) == _relative_files(dst_dir)


def archive_reports(report_ids, report_db, archive_db=archive_db,
                     report_dir=None, archive_dir=None):
    """Archive each report_id (dir + rows), removing nothing unless the archive copy reads back identical.
    Returns {"archived": [ids], "failed": [{"report_id", "reason"}]}
    """
    archive_dir = archive_dir or storagepaths.path("testlistrun_archives")
    os.makedirs(archive_dir, exist_ok=True)
    archived, failed = [], []

    for report_id in report_ids:
        dst_dir = None
        verified = False
        try:
            bundle = report_db.get_report_bundle(report_id)
            if bundle is None:
                failed.append({"report_id": report_id, "reason": "report not found"})
                continue

            rel_dir = os.path.dirname(bundle["report"]["path"] or "") or "."
            root = report_dir or storagepaths.path("testlistruns")
            src_dir = os.path.normpath((report_dir and os.path.join(report_dir, rel_dir))
                                       or storagepaths.run_dir(rel_dir))
            dst_dir = os.path.normpath(os.path.join(archive_dir, rel_dir))

            archive_db.write_bundle(bundle)
            readback = archive_db.read_bundle(report_id)
            if not _bundles_match(bundle, readback):
                failed.append({"report_id": report_id, "reason": "archive.db verify failed"})
                continue

            if os.path.isdir(src_dir) and rel_dir != "." and src_dir != os.path.normpath(root):
                if os.path.exists(dst_dir):
                    shutil.rmtree(dst_dir)
                os.makedirs(os.path.dirname(dst_dir), exist_ok=True)
                shutil.move(src_dir, dst_dir)
                if not os.path.isdir(dst_dir):
                    failed.append({"report_id": report_id, "reason": "report directory move failed"})
                    continue

            verified = True
            report_db.delete_report(report_id)
            archived.append(report_id)
        except Exception as e:
            if not verified and dst_dir and os.path.isdir(dst_dir):
                shutil.rmtree(dst_dir, ignore_errors=True)
            failed.append({"report_id": report_id, "reason": str(e)})

    return {"archived": archived, "failed": failed}
