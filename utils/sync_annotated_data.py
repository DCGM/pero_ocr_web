#!/usr/bin/env python3
"""Sync annotated PAGE XMLs and images from a PERO OCR web instance.

First run (no state file in --output-dir and no --since):
  Queries every page with at least one row in `annotations`, downloads its
  annotated PAGE XML and image, and writes `sync_state.json` with the DB
  watermark (`max(annotations.created_date)` in UTC).

Subsequent runs (state file exists):
  Reads `last_annotation_created_date` from `sync_state.json`, subtracts
  `--overlap-minutes` (default 60), queries only pages touched in `annotations`
  since that timestamp, updates changed PAGE XMLs in place (preserving mtime
  when content is unchanged), and downloads any missing images.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import logging
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Optional

import requests
from lxml import etree

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from client_helper import join_url, log_in

LOG = logging.getLogger("sync_annotated_data")

STATE_FILENAME = "sync_state.json"
DEFAULT_ROUTES = {
    "authentification": "/auth/login",
    "login_page": "/document/documents",
    "annotated_lines": "/document/get_annotated_page_xml_lines",
    "all_lines": "/document/get_page_xml_lines",
    "download_images": "/document/get_image",
}

REMOTE_PSQL_DRIVER = """
import os, re, subprocess, sys
app_dir = os.path.expanduser(sys.argv[1])
sql = sys.stdin.read()
cfg = open(os.path.join(app_dir, "config.py"), encoding="utf-8").read()
m = re.search(r"^database_url\\s*=\\s*['\\\"]([^'\\\"]+)", cfg, re.M)
if not m:
    raise SystemExit("database_url not found in config.py")
url = m.group(1).replace("postgres://", "postgresql://", 1)
res = subprocess.run(["psql", url, "-v", "ON_ERROR_STOP=1", "-Atq"], input=sql, universal_newlines=True)
sys.exit(res.returncode)
""".strip()


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Full + incremental sync of annotated PAGE XMLs and images from PERO OCR web."
    )
    ap.add_argument("--output-dir", required=True, type=Path, help="Local dataset directory (holds state file and subdirs).")
    ap.add_argument("--images-dir", default="images", help="Images subdirectory (relative to --output-dir or absolute).")
    ap.add_argument("--page-xml-dir", default="page_xml", help="PAGE XML subdirectory (relative to --output-dir or absolute).")

    ap.add_argument("--base-url", default="https://pero-ocr.fit.vutbr.cz/", help="PERO web base URL.")
    ap.add_argument("--login", help="PERO web login email (or env PERO_LOGIN).")
    ap.add_argument("--password", help="PERO web password (or env PERO_PASSWORD).")

    db_group = ap.add_mutually_exclusive_group(required=True)
    db_group.add_argument("--ssh-host", help="SSH host running PERO web & PostgreSQL (e.g. pero@pero-ocr).")
    db_group.add_argument("--db-url", help="Direct PostgreSQL SQLAlchemy/psycopg2 URL.")
    db_group.add_argument("--config-py", type=Path, help="Local pero_ocr_web/config.py containing database_url.")
    db_group.add_argument("--page-ids-file", type=Path, help="Skip DB query and sync the page UUIDs listed in this file.")

    ap.add_argument(
        "--remote-app-dir",
        default="~/pero/pero_ocr_web",
        help="Path to pero_ocr_web on --ssh-host (used to read database_url from config.py).",
    )
    ap.add_argument(
        "--since",
        help="Override incremental cutoff UTC timestamp (e.g. '2026-03-01 00:00:00'). "
        "Useful when bootstrapping an existing snapshot without sync_state.json.",
    )
    ap.add_argument(
        "--full",
        action="store_true",
        help="Force a full sync of all annotated pages, ignoring existing sync_state.json.",
    )
    ap.add_argument(
        "--overlap-minutes",
        type=int,
        default=60,
        help="Safety overlap subtracted from saved watermark on incremental runs (default: 60).",
    )
    ap.add_argument(
        "--extra-document-ids-file",
        type=Path,
        help="Optional file of document UUIDs whose annotated pages are unioned into the sync.",
    )
    ap.add_argument("--workers", type=int, default=4, help="Concurrent download workers (default: 4).")
    ap.add_argument("--timeout", type=float, default=60.0, help="HTTP request timeout in seconds (default: 60).")
    ap.add_argument("--retries", type=int, default=3, help="HTTP retry attempts per page (default: 3).")
    ap.add_argument("--overwrite-images", action="store_true", help="Re-download images even if already present on disk.")
    ap.add_argument("--skip-images", action="store_true", help="Download only PAGE XMLs, not images.")
    ap.add_argument("--all-lines", action="store_true", help="Save all lines of the pages, not only the annotated ones. "
                    "Every line has \"annotated\": true or false in the attribute custom.")
    ap.add_argument("--dry-run", action="store_true", help="Run DB query and report counts without downloading.")
    ap.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    return ap.parse_args()


def resolve_subdir(base: Path, sub: str) -> Path:
    p = Path(sub)
    return p if p.is_absolute() else base / p


def parse_utc_timestamp(ts: str) -> datetime:
    cleaned = ts.strip().replace("T", " ").rstrip("Z")
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
    raise ValueError(f"Unsupported timestamp format: {ts!r}")


def format_utc_timestamp(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S.%f")


def load_state(state_path: Path) -> Optional[dict]:
    if not state_path.is_file():
        return None
    return json.loads(state_path.read_text(encoding="utf-8"))


def save_state(state_path: Path, state: dict) -> None:
    tmp = state_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, state_path)


def extract_db_url_from_config(config_py: Path) -> str:
    import re

    content = config_py.read_text(encoding="utf-8")
    m = re.search(r"^database_url\s*=\s*['\"]([^'\"]+)", content, re.M)
    if not m:
        raise RuntimeError(f"database_url not found in {config_py}")
    return m.group(1).replace("postgres://", "postgresql://", 1)


def run_sql_via_ssh(ssh_host: str, remote_app_dir: str, sql: str) -> list[str]:
    remote_cmd = f"python3 -c {shlex.quote(REMOTE_PSQL_DRIVER)} {shlex.quote(remote_app_dir)}"
    proc = subprocess.run(
        ["ssh", ssh_host, remote_cmd],
        input=sql,
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Remote SQL query failed (rc={proc.returncode}):\n{proc.stderr.strip()}")
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def run_sql_direct(db_url: str, sql: str) -> list[str]:
    from sqlalchemy import create_engine, text

    engine = create_engine(db_url, future=True)
    with engine.connect() as conn:
        rows = conn.execute(text(sql)).fetchall()
    return ["|".join("" if v is None else str(v) for v in row) for row in rows]


def run_sql(args: argparse.Namespace, sql: str) -> list[str]:
    if args.ssh_host:
        return run_sql_via_ssh(args.ssh_host, args.remote_app_dir, sql)
    db_url = args.db_url or extract_db_url_from_config(args.config_py)
    return run_sql_direct(db_url, sql)


def build_page_query(
    since: Optional[str],
    watermark: str,
    extra_doc_ids: list[str],
) -> str:
    clauses = [f"a.created_date <= '{watermark}'"]
    if since is not None:
        clauses.insert(0, f"a.created_date >= '{since}'")
    where_sql = " AND ".join(clauses)

    base_select = (
        "SELECT DISTINCT r.image_id::text\n"
        "FROM annotations a\n"
        "JOIN textlines l ON l.id = a.text_line_id\n"
        "JOIN textregions r ON r.id = l.region_id\n"
        f"WHERE {where_sql}"
    )

    if not extra_doc_ids:
        return base_select + "\nORDER BY 1;"

    quoted_docs = ", ".join(f"'{doc_id}'::uuid" for doc_id in extra_doc_ids)
    extra_select = (
        "SELECT DISTINCT r.image_id::text\n"
        "FROM images i\n"
        "JOIN textregions r ON r.image_id = i.id\n"
        "JOIN textlines l ON l.region_id = r.id\n"
        f"WHERE i.document_id IN ({quoted_docs}) AND l.annotated IS TRUE"
    )
    return f"SELECT image_id FROM (\n{base_select}\nUNION\n{extra_select}\n) u\nORDER BY 1;"


def load_uuids(path: Path) -> list[str]:
    out = []
    seen = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        val = line.strip()
        if val and val not in seen:
            seen.add(val)
            out.append(val)
    return out


def fetch_page_ids_from_db(
    args: argparse.Namespace,
    since: Optional[str],
    extra_doc_ids: list[str],
) -> tuple[list[str], str]:
    LOG.info("Querying DB watermark (max annotations.created_date)...")
    wm_rows = run_sql(args, "SELECT COALESCE(MAX(created_date)::text, '') FROM annotations;")
    if not wm_rows or not wm_rows[0]:
        raise RuntimeError("annotations table appears empty (no created_date watermark found).")
    watermark = wm_rows[0]
    LOG.info("DB watermark: %s UTC", watermark)

    if since is None:
        LOG.info("Querying all annotated page IDs up to %s UTC...", watermark)
    else:
        LOG.info("Querying annotated page IDs changed between %s and %s UTC...", since, watermark)

    t0 = time.monotonic()
    sql = build_page_query(since=since, watermark=watermark, extra_doc_ids=extra_doc_ids)
    page_ids = run_sql(args, sql)
    LOG.info("DB query returned %d distinct page IDs in %.1fs.", len(page_ids), time.monotonic() - t0)
    return page_ids, watermark


def without_export_time(xml: bytes) -> bytes:
    """The server writes the time of the download to every PAGE XML, so unchanged pages differ in it."""
    return re.sub(rb"<(Created|LastChange)>[^<]*</\1>", b"", xml, count=2)


def mark_annotated_lines(full: bytes, annotated: bytes) -> bytes:
    """The full PAGE XML, in which "annotated" in the attribute custom of every line says whether the line is also in the annotated PAGE XML."""
    root = etree.fromstring(full)
    annotated = {line.get("id") for line in etree.fromstring(annotated).iter("{*}TextLine")}
    lines = list(root.iter("{*}TextLine"))
    missing = annotated - {line.get("id") for line in lines}
    if missing:
        raise ValueError(f"Annotated lines are not in the full PAGE XML: {sorted(missing)}")
    for line in lines:
        custom = json.loads(line.get("custom") or "{}")
        custom["annotated"] = line.get("id") in annotated
        line.set("custom", json.dumps(custom))
    return etree.tostring(root, encoding="utf-8", xml_declaration=True)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with tmp.open("wb") as f:
            f.write(data)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


class WorkerClient:
    def __init__(self, base_url: str, login: str, password: str, timeout: float, retries: int):
        self.base_url = base_url
        self.login = login
        self.password = password
        self.timeout = timeout
        self.retries = retries
        self.local = threading.local()

    def _new_session(self) -> requests.Session:
        s = requests.Session()
        ok = log_in(
            s,
            login=self.login,
            password=self.password,
            base_usr=self.base_url,
            authentification=DEFAULT_ROUTES["authentification"],
            login_page=DEFAULT_ROUTES["login_page"],
        )
        if not ok:
            raise RuntimeError(f"Failed to log in to {self.base_url}")
        return s

    def session(self) -> requests.Session:
        s = getattr(self.local, "session", None)
        if s is None:
            s = self._new_session()
            self.local.session = s
        return s

    def reset_session(self) -> requests.Session:
        old = getattr(self.local, "session", None)
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        s = self._new_session()
        self.local.session = s
        return s

    def get_with_retry(self, url: str, headers: Optional[dict] = None) -> requests.Response:
        last_err: Optional[Exception] = None
        for attempt in range(1, self.retries + 1):
            try:
                s = self.session()
                r = s.get(url, headers=headers, timeout=self.timeout)
                if r.status_code in (401, 403) or "/auth/login" in r.url:
                    LOG.warning("Session expired on %s; re-authenticating (attempt %d/%d)", url, attempt, self.retries)
                    self.reset_session()
                    continue
                if r.status_code == 200:
                    return r
                if r.status_code >= 500 and attempt < self.retries:
                    time.sleep(min(2.0 * attempt, 10.0))
                    continue
                return r
            except requests.RequestException as exc:
                last_err = exc
                if attempt < self.retries:
                    time.sleep(min(2.0 * attempt, 10.0))
                    self.reset_session()
        raise RuntimeError(f"GET {url} failed after {self.retries} attempts: {last_err}")


def sync_one_page(
    client: WorkerClient,
    page_uuid: str,
    xml_dir: Path,
    img_dir: Path,
    *,
    skip_images: bool,
    overwrite_images: bool,
    all_lines: bool = False,
) -> tuple[str, str, Optional[str]]:
    """Sync one page. Returns (xml_status, img_status, error_message)."""
    xml_url = join_url(client.base_url, DEFAULT_ROUTES["annotated_lines"], page_uuid)
    r_xml = client.get_with_retry(xml_url, headers={"active_ignoring": "true"})
    if r_xml.status_code != 200:
        return "failed", "skipped", f"XML HTTP {r_xml.status_code}"

    xml_bytes = r_xml.content
    if all_lines:
        r_all = client.get_with_retry(join_url(client.base_url, DEFAULT_ROUTES["all_lines"], page_uuid))
        if r_all.status_code != 200:
            return "failed", "skipped", f"XML with all lines HTTP {r_all.status_code}"
        xml_bytes = mark_annotated_lines(r_all.content, xml_bytes)
    xml_path = xml_dir / f"{page_uuid}.xml"
    if xml_path.is_file():
        if without_export_time(xml_bytes) == without_export_time(xml_path.read_bytes()):
            xml_status = "unchanged"
        else:
            atomic_write_bytes(xml_path, xml_bytes)
            xml_status = "updated"
    else:
        atomic_write_bytes(xml_path, xml_bytes)
        xml_status = "new"

    if skip_images:
        return xml_status, "skipped", None

    img_path = img_dir / f"{page_uuid}.jpg"
    if img_path.is_file() and img_path.stat().st_size > 0 and not overwrite_images:
        return xml_status, "existing", None

    img_url = join_url(client.base_url, DEFAULT_ROUTES["download_images"], page_uuid)
    r_img = client.get_with_retry(img_url)
    if r_img.status_code == 404:  # the server has lost the image, the page cannot be used and trying again does not help
        xml_path.unlink()
        return "no_image", "missing", None
    if r_img.status_code != 200:
        return xml_status, "failed", f"IMAGE HTTP {r_img.status_code}"

    atomic_write_bytes(img_path, r_img.content)
    return xml_status, "downloaded", None


def main() -> int:
    args = parse_args()
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s | %(levelname)-7s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    output_dir = args.output_dir.expanduser().resolve()
    xml_dir = resolve_subdir(output_dir, args.page_xml_dir)
    img_dir = resolve_subdir(output_dir, args.images_dir)
    state_path = output_dir / STATE_FILENAME

    prev_state = load_state(state_path)
    since: Optional[str] = None
    mode = "full"

    if args.page_ids_file:
        mode = "page_ids_file"
    elif args.full:
        mode = "full"
    elif args.since:
        since = format_utc_timestamp(parse_utc_timestamp(args.since))
        mode = "incremental (explicit --since)"
    elif prev_state and prev_state.get("last_annotation_created_date"):
        prev_dt = parse_utc_timestamp(prev_state["last_annotation_created_date"])
        cutoff_dt = prev_dt - timedelta(minutes=args.overlap_minutes)
        since = format_utc_timestamp(cutoff_dt)
        mode = f"incremental (state minus {args.overlap_minutes}m overlap)"

    LOG.info("Sync mode: %s | output=%s", mode, output_dir)
    LOG.info("  XML dir:    %s", xml_dir)
    LOG.info("  Images dir: %s", img_dir)

    extra_doc_ids = load_uuids(args.extra_document_ids_file) if args.extra_document_ids_file else []
    if extra_doc_ids:
        LOG.info("Loaded %d extra document IDs from %s", len(extra_doc_ids), args.extra_document_ids_file)

    watermark: Optional[str] = None
    if args.page_ids_file:
        page_ids = load_uuids(args.page_ids_file)
        LOG.info("Loaded %d page IDs from %s", len(page_ids), args.page_ids_file)
    else:
        page_ids, watermark = fetch_page_ids_from_db(args, since=since, extra_doc_ids=extra_doc_ids)

    xml_names = set(os.listdir(xml_dir)) if xml_dir.is_dir() else set()
    img_names = set(os.listdir(img_dir)) if img_dir.is_dir() else set()
    existing_xml = sum(1 for pid in page_ids if f"{pid}.xml" in xml_names)
    existing_img = sum(1 for pid in page_ids if f"{pid}.jpg" in img_names)
    LOG.info(
        "Plan: %d pages total | XML: %d new, %d existing to check | Images: %d missing, %d already on disk",
        len(page_ids),
        len(page_ids) - existing_xml,
        existing_xml,
        len(page_ids) - existing_img,
        existing_img,
    )

    if args.dry_run:
        LOG.info("Dry run complete; exiting without downloading.")
        return 0

    login = args.login or os.environ.get("PERO_LOGIN")
    password = args.password or os.environ.get("PERO_PASSWORD")
    if not login or not password:
        raise SystemExit("Provide --login/--password or set PERO_LOGIN/PERO_PASSWORD.")

    output_dir.mkdir(parents=True, exist_ok=True)
    xml_dir.mkdir(parents=True, exist_ok=True)
    if not args.skip_images:
        img_dir.mkdir(parents=True, exist_ok=True)

    # Save target list for traceability
    run_ts = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H-%M-%S")
    list_path = output_dir / f"sync_pages.{run_ts}.txt"
    list_path.write_text("\n".join(page_ids) + ("\n" if page_ids else ""), encoding="utf-8")

    client = WorkerClient(
        base_url=args.base_url,
        login=login,
        password=password,
        timeout=args.timeout,
        retries=args.retries,
    )
    # Fail fast if credentials are wrong before launching worker pool.
    client.session()

    counts = {
        "xml_new": 0,
        "xml_updated": 0,
        "xml_unchanged": 0,
        "xml_failed": 0,
        "xml_no_image": 0,
        "img_downloaded": 0,
        "img_existing": 0,
        "img_skipped": 0,
        "img_failed": 0,
        "img_missing": 0,
    }
    failed_pages: list[tuple[str, str]] = []
    t0 = time.monotonic()

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {
            pool.submit(
                sync_one_page,
                client,
                pid,
                xml_dir,
                img_dir,
                skip_images=args.skip_images,
                overwrite_images=args.overwrite_images,
                all_lines=args.all_lines,
            ): pid
            for pid in page_ids
        }
        done = 0
        for fut in concurrent.futures.as_completed(futures):
            pid = futures[fut]
            done += 1
            try:
                xml_st, img_st, err = fut.result()
            except Exception as exc:
                xml_st, img_st, err = "failed", "skipped", str(exc)

            counts[f"xml_{xml_st}"] += 1
            counts[f"img_{img_st}"] += 1
            if img_st == "missing":
                LOG.warning("Page %s left out: its image is not on the server (HTTP 404)", pid)
            if err is not None:
                failed_pages.append((pid, err))
                LOG.warning("Page %s failed: %s", pid, err)

            if done % 500 == 0 or done == len(page_ids):
                elapsed = max(time.monotonic() - t0, 1e-6)
                LOG.info(
                    "Progress: %d/%d (%.1f pages/s) | XML new=%d upd=%d same=%d fail=%d | IMG dl=%d exist=%d fail=%d",
                    done,
                    len(page_ids),
                    done / elapsed,
                    counts["xml_new"],
                    counts["xml_updated"],
                    counts["xml_unchanged"],
                    counts["xml_failed"],
                    counts["img_downloaded"],
                    counts["img_existing"],
                    counts["img_failed"],
                )

    if counts["img_missing"]:
        LOG.warning("Left out %d pages whose image is not on the server.", counts["img_missing"])

    if failed_pages:
        fail_path = output_dir / f"sync_failed.{run_ts}.txt"
        fail_path.write_text(
            "\n".join(f"{pid}\t{err}" for pid, err in failed_pages) + "\n",
            encoding="utf-8",
        )
        LOG.error(
            "Finished with %d failed pages (saved to %s). NOT advancing %s so next run will retry.",
            len(failed_pages),
            fail_path,
            state_path,
        )
        return 1

    if watermark is not None:
        new_state = {
            "last_annotation_created_date": watermark,
            "last_sync_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
            "last_mode": mode,
            "last_since_utc": since,
            "last_pages_checked": len(page_ids),
            "last_counts": counts,
        }
        save_state(state_path, new_state)
        LOG.info("Saved updated watermark (%s UTC) to %s", watermark, state_path)

    LOG.info("Sync completed cleanly in %.1fs.", time.monotonic() - t0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
