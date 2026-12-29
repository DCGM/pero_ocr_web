#!/usr/bin/env python3
"""Save the history of the annotations of chosen lines: who changed a line, when, and its text before and after.

The database is only read. The output is the same as of backend/tools/dump_annotation_history.py in pero_web_2. What is saved is given by files with ids, one on a line:

    --documents    all lines of the documents
    --images       all lines of the images
    --lines        only these lines

They can be combined and the finest choice wins: from a document of which some images are given only these images are saved, and from
an image (or its document) of which some lines are given only these lines. Other documents and images are saved whole.

One row of the output is one annotation: document_id, image_id, line_id, user_id, time (UTC), text_before, text_after. The rows of a line are
together, in the order of time. A line which nobody has annotated has no row. A tab or a line break in a text is saved as a space.
Ids which are not in the database are only counted in the log.
"""
import argparse
import logging
from pathlib import Path
from typing import Iterator

from dump_annotation_info import UUID, Database, in_ids, save

IDS_OF_IMAGES_IN_QUERY = 1000  # an image has many lines

logger = logging.getLogger("dump_annotation_history")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--ssh-host", help="Server with the PERO web and its database. Without it psql runs here.")
    parser.add_argument("--config-py", default="pero/pero_ocr_web/config.py",
                        help="Configuration with database_url, on --ssh-host relative to the home directory.")
    for name in ("documents", "images", "lines"):
        parser.add_argument(f"--{name}", type=Path, help=f"File with ids of {name}, one on a line.")
    parser.add_argument("--output", required=True, type=Path, help="Tab-separated file with a header.")
    args = parser.parse_args()
    if not (args.documents or args.images or args.lines):
        parser.error("give at least one of --documents, --images and --lines")
    return args


def read_ids(path: Path | None) -> set[str]:
    ids = set(path.read_text().split()) if path else set()
    wrong = [value for value in ids if not UUID.fullmatch(value)]
    if wrong:
        raise SystemExit(f"Not ids: {wrong[:3]}")
    return ids


def choose(db: Database, document_ids: set[str], image_ids: set[str], line_ids: set[str]) -> tuple[set[str], set[str]]:
    """The images to save whole and the single lines, without what is given more finely."""
    image_id_of = dict(db.rows(f"""select l.id, r.image_id from textlines l join textregions r on r.id = l.region_id
        where l.id {ids}""" for ids in in_ids(line_ids)))
    known = image_ids | set(image_id_of.values())
    document_id_of = dict(db.rows(f"select id, document_id from images where id {ids}" for ids in in_ids(known)))
    whole = document_ids - set(document_id_of.values())
    image_ids_of_whole = dict(db.rows(f"select id, document_id from images where document_id {ids}" for ids in in_ids(whole)))
    for name, ids, found in (("lines", line_ids, image_id_of), ("images", image_ids, document_id_of),
                             ("documents", whole, set(image_ids_of_whole.values()))):
        if missing := ids - set(found):
            logger.warning("%d %s are not in the database or are empty, e.g. %s", len(missing), name, min(missing))
    return (image_ids & document_id_of.keys()) - set(image_id_of.values()) | image_ids_of_whole.keys(), set(image_id_of)


def queries(image_ids: set[str], line_ids: set[str]) -> Iterator[str]:
    sorted_image_ids = sorted(image_ids)
    chosen = [f"r.image_id {ids}" for start in range(0, len(sorted_image_ids), IDS_OF_IMAGES_IN_QUERY)
              for ids in in_ids(sorted_image_ids[start:start + IDS_OF_IMAGES_IN_QUERY])] + [f"l.id {ids}" for ids in in_ids(line_ids)]
    for condition in chosen:
        yield rf"""select i.document_id, i.id, l.id, a.user_id, to_char(a.created_date, 'YYYY-MM-DD HH24:MI:SS.MS'),
            regexp_replace(a.text_original, '[\t\n\r]', ' ', 'g'), regexp_replace(a.text_edited, '[\t\n\r]', ' ', 'g')
            from textregions r join textlines l on l.region_id = r.id join images i on i.id = r.image_id
            join annotations a on a.text_line_id = l.id
            where {condition} and a.deleted is not true order by i.document_id, i.id, l.id, a.created_date, a.id"""


def main() -> None:
    args = parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    given = [read_ids(path) for path in (args.documents, args.images, args.lines)]
    db = Database(args.ssh_host, args.config_py)
    image_ids, line_ids = choose(db, *given)
    logger.info("%d whole images and %d single lines", len(image_ids), len(line_ids))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    for _ in save(args.output, "document_id image_id line_id user_id time text_before text_after", db.rows(queries(image_ids, line_ids))):
        pass


if __name__ == "__main__":
    main()
