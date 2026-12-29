#!/usr/bin/env python3
"""Save who annotated what and when: the documents of the images, their owners, and all annotations.

The database is only read. The output is the same as of backend/tools/dump_annotation_info.py in pero_web_2, so the files of
both applications can be used together. Tab-separated files with a header in --output-dir:

    images.tsv                image_id, document_id, name, image_md5. Only the images from --images which are in the database.
                              image_md5 is empty when the database has another kind of hash (old images).
    documents.tsv             document_id, owner_id, collaborator_ids, created, name. The documents of these images.
    line_annotations.tsv      line_id, image_id, user_id, time (UTC), changed_characters, characters, for_training. One row for every
                              annotation of the whole database in the order of time, a line can have more of them.
                              for_training is t or f as set in the editor.
    users_private.tsv         user_id, email, name, institution. Personal data, only the owner of the file can read it. The
                              other files have only the ids of the users.

Run it on the server with --config-py config.py, or from another computer with --ssh-host pero@pero-ocr. The password of the
database is read from config.py on the server and stays there.
"""
import argparse
import logging
import os
import re
import shlex
import subprocess
import tempfile
from pathlib import Path
from typing import Iterable, Iterator

UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
IDS_IN_QUERY = 10000
ANNOTATIONS_IN_QUERY = 50000

PSQL = r"""URL=$(python3 -c '
import re, sys
url = re.search(r"^database_url\s*=\s*[\x27\"]([^\x27\"]+)", open(sys.argv[1]).read(), re.M).group(1)
print(url.replace("postgres://", "postgresql://", 1))' {config}) &&
PGOPTIONS="-c default_transaction_read_only=on" psql "$URL" -v ON_ERROR_STOP=1 -Atq -f -"""

logger = logging.getLogger("dump_annotation_info")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--ssh-host", help="Server with the PERO web and its database. Without it psql runs here.")
    parser.add_argument("--config-py", default="pero/pero_ocr_web/config.py",
                        help="Configuration with database_url, on --ssh-host relative to the home directory.")
    parser.add_argument("--images", required=True, type=Path, help="File with image ids, one on a line.")
    parser.add_argument("--output-dir", required=True, type=Path)
    return parser.parse_args()


class Database:
    def __init__(self, ssh_host: str | None, config_py: str):
        script = PSQL.format(config=shlex.quote(config_py))
        self.command = ["ssh", ssh_host, script] if ssh_host else ["bash", "-c", script]

    def rows(self, queries: Iterable[str]) -> Iterator[list[str]]:
        """Rows of all queries as texts, empty instead of null. The queries run one after another in one session."""
        sql = "".join(f"copy ({query}) to stdout;\n" for query in queries)
        with tempfile.TemporaryFile("w+", encoding="utf-8") as f:
            f.write(sql)
            f.seek(0)
            process = subprocess.Popen(self.command, stdin=f, stdout=subprocess.PIPE, encoding="utf-8")
        for row in process.stdout:
            yield ["" if value == "\\N" else value.replace("\\\\", "\\") for value in row.rstrip("\n").split("\t")]
        if process.wait():
            raise RuntimeError("psql failed, see the message above")


def in_ids(ids: Iterable[str]) -> Iterator[str]:
    ids = sorted(ids)
    for start in range(0, len(ids), IDS_IN_QUERY):
        yield "= any('{" + ",".join(ids[start:start + IDS_IN_QUERY]) + "}'::uuid[])"


def one_line(column: str) -> str:
    return rf"regexp_replace(coalesce({column}, ''), '\s+', ' ', 'g')"


def annotation_queries(db: Database) -> Iterator[str]:
    """Days are joined to batches. Lines annotated at the same time are near each other in the tables, which is much faster
    for the database than all annotations at once."""
    days = [(day, int(count)) for day, count in db.rows(
        ["select created_date::date, count(*) from annotations where deleted is not true group by 1 order by 1"])]
    start, total = "-infinity", 0
    for day, count in days:
        if total and total + count > ANNOTATIONS_IN_QUERY:
            yield annotation_query(start, day)
            start, total = day, 0
        total += count
    yield annotation_query(start, "infinity")


def annotation_query(start: str, end: str) -> str:
    return f"""select a.text_line_id, r.image_id, a.user_id, to_char(a.created_date, 'YYYY-MM-DD HH24:MI:SS.MS'),
        a.character_change_count, a.character_count, l.for_training
        from annotations a join textlines l on l.id = a.text_line_id join textregions r on r.id = l.region_id
        where a.deleted is not true and a.created_date >= '{start}' and a.created_date < '{end}'
        order by a.created_date, a.id"""


def save(path: Path, header: str, rows: Iterable[list[str]], private: bool = False) -> Iterator[list[str]]:
    """Save the rows and pass them on. The file is replaced only when it is complete."""
    temporary = path.with_name(path.name + ".tmp")
    temporary.unlink(missing_ok=True)
    count = 0
    with open(os.open(temporary, os.O_WRONLY | os.O_CREAT, 0o600 if private else 0o644), "w", encoding="utf-8", newline="\n") as f:
        f.write("\t".join(header.split()) + "\n")
        for row in rows:
            f.write("\t".join(row) + "\n")
            count += 1
            yield row
    temporary.replace(path)
    logger.info("%s: %d", path.name, count)


def main() -> None:
    args = parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    image_ids = set(args.images.read_text().split())
    wrong = [image_id for image_id in image_ids if not UUID.fullmatch(image_id)]
    if wrong:
        raise SystemExit(f"Not image ids: {wrong[:3]}")
    args.output_dir.mkdir(parents=True, exist_ok=True)
    db = Database(args.ssh_host, args.config_py)

    document_ids, user_ids = set(), set()
    for _, document_id, *_ in save(args.output_dir / "images.tsv", "image_id document_id name image_md5", db.rows(
            f"""select id, document_id, {one_line('filename')}, case when imagehash ~ '^[0-9a-f]{{32}}$' then imagehash else '' end
                from images where id {ids} order by id""" for ids in in_ids(image_ids))):
        document_ids.add(document_id)
    for _, owner_id, collaborator_ids, *_ in save(
            args.output_dir / "documents.tsv", "document_id owner_id collaborator_ids created name", db.rows(
                f"""select d.id, d.user_id, (select string_agg(c.user_id::text, ',' order by c.user_id::text)
                    from userdocuments c where c.document_id = d.id and c.user_id <> d.user_id),
                    d.created_date::date, {one_line('d.name')} from documents d where d.id {ids} order by d.id"""
                for ids in in_ids(document_ids))):
        user_ids.update([owner_id, *collaborator_ids.split(",")])
    for row in save(args.output_dir / "line_annotations.tsv",
                    "line_id image_id user_id time changed_characters characters for_training", db.rows(annotation_queries(db))):
        user_ids.add(row[2])
    for _ in save(args.output_dir / "users_private.tsv", "user_id email name institution", (row for row in db.rows([
            f"""select id, {one_line('email')}, {one_line("concat_ws(' ', first_name, last_name)")}, {one_line('institution')}
                from users order by id"""]) if row[0] in user_ids), private=True):
        pass


if __name__ == "__main__":
    main()
