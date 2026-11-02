"""Remove layout (text regions and text lines) from deleted documents and reset them to the NEW state.

Only documents marked as deleted are considered. Layout is removed page by page: a page is kept untouched
when it contains any annotated (manually corrected) text line, i.e. a text line with the `annotated` flag
set or with any row in the `annotations` table. All other pages lose all their text regions and text lines.

A document whose layout was removed completely is set to the NEW state. A document that still has
annotated pages keeps its state; its line counters are recomputed from the remaining lines.
Documents with an active (pending / in-progress) request are skipped.

By default the script performs a dry run: it only writes the CSV report and prints a summary.
The database is modified only when --execute is given. Each document is processed in its own
transaction, so the script can be interrupted and run again safely.

Usage (from the repository root):
    python utils/clean_deleted_documents_layout.py --csv report.csv
    python utils/clean_deleted_documents_layout.py --csv report.csv --execute
"""

import argparse
import csv
import datetime
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import create_engine, func, select, delete, update, or_, exists
from sqlalchemy.orm import sessionmaker

from app.db.model import (Document, DocumentState, Image, TextRegion, TextLine, Annotation, Request,
                          RequestState)
from app.db.user import User


ACTIVE_REQUEST_STATES = (RequestState.PENDING, RequestState.IN_PROGRESS, RequestState.IN_PROGRESS_INTERRUPTED)
CHUNK_SIZE = 500

CSV_COLUMNS = [
    'document_id', 'document_name', 'state', 'new_state', 'action',
    'user_id', 'user_email', 'user_name',
    'created_date', 'first_request_date', 'last_request_date', 'last_annotation_date',
    'pages', 'pages_deleted', 'pages_with_layout', 'annotated_pages',
    'textregions', 'textlines', 'annotated_textlines', 'annotations', 'active_requests',
    'cleaned_pages', 'deleted_textregions', 'deleted_textlines',
]

# Possible values of the 'action' column (dry run / --execute).
ACTION_CLEAN = ('clean', 'cleaned')                        # whole layout removed, state -> NEW
ACTION_PARTIAL = ('partial_clean', 'partially_cleaned')    # non-annotated pages removed, annotated pages kept
ACTION_NOTHING = 'nothing_to_do'                           # no layout and already NEW
ACTION_SKIP_ANNOTATED = 'skipped_all_annotated'            # every page with layout has annotations
ACTION_SKIP_ACTIVE_REQUEST = 'skipped_active_request'
ACTION_ERROR = 'error'


def parseargs():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--database-url', type=str, default=None,
                        help="SQLAlchemy database URL. Defaults to database_url from config.py.")
    parser.add_argument('--csv', type=str, default=None,
                        help="Output CSV path. Default: clean_deleted_documents_<timestamp>.csv")
    parser.add_argument('--execute', action='store_true',
                        help="Actually modify the database. Without it, only a dry run is performed.")
    parser.add_argument('--document-id', type=str, action='append', default=None,
                        help="Restrict processing to this document (can be repeated).")
    parser.add_argument('--limit', type=int, default=None, help="Process at most this many deleted documents.")
    return parser.parse_args()


def get_database_url(args):
    if args.database_url:
        return args.database_url
    from config import database_url
    return database_url


def fmt_date(value):
    return value.isoformat(sep=' ', timespec='seconds') if value else ''


def chunks(items, size=CHUNK_SIZE):
    items = list(items)
    for i in range(0, len(items), size):
        yield items[i:i + size]


def collect_stats(session, document):
    """Per-page statistics of the document. Returns (document stats dict, set of page ids to clean)."""
    doc_id = document.id
    stats = {}

    pages = session.execute(select(Image.id, Image.deleted).where(Image.document_id == doc_id)).all()
    stats['pages'] = sum(1 for _, deleted in pages if not deleted)
    stats['pages_deleted'] = sum(1 for _, deleted in pages if deleted)

    regions_per_page = dict(session.execute(
        select(TextRegion.image_id, func.count(TextRegion.id))
        .join(Image, Image.id == TextRegion.image_id)
        .where(Image.document_id == doc_id)
        .group_by(TextRegion.image_id)).all())

    lines_per_page = {}
    annotated_lines_per_page = {}
    for image_id, lines, annotated_lines in session.execute(
            select(TextRegion.image_id, func.count(TextLine.id),
                   func.count(TextLine.id).filter(TextLine.annotated == True))
            .join(TextRegion, TextRegion.id == TextLine.region_id)
            .join(Image, Image.id == TextRegion.image_id)
            .where(Image.document_id == doc_id)
            .group_by(TextRegion.image_id)).all():
        lines_per_page[image_id] = lines or 0
        annotated_lines_per_page[image_id] = annotated_lines or 0

    annotations_per_page = {}
    last_annotation_date = None
    for image_id, annotations, last_date in session.execute(
            select(TextRegion.image_id, func.count(Annotation.id), func.max(Annotation.created_date))
            .join(TextLine, TextLine.id == Annotation.text_line_id)
            .join(TextRegion, TextRegion.id == TextLine.region_id)
            .join(Image, Image.id == TextRegion.image_id)
            .where(Image.document_id == doc_id)
            .group_by(TextRegion.image_id)).all():
        annotations_per_page[image_id] = annotations or 0
        if last_date is not None and (last_annotation_date is None or last_date > last_annotation_date):
            last_annotation_date = last_date

    layout_pages = set(regions_per_page) | set(lines_per_page)
    annotated_pages = {p for p in layout_pages
                       if annotated_lines_per_page.get(p, 0) > 0 or annotations_per_page.get(p, 0) > 0}
    clean_pages = layout_pages - annotated_pages

    stats['pages_with_layout'] = len(layout_pages)
    stats['annotated_pages'] = len(annotated_pages)
    stats['textregions'] = sum(regions_per_page.values())
    stats['textlines'] = sum(lines_per_page.values())
    stats['annotated_textlines'] = sum(annotated_lines_per_page.values())
    stats['annotations'] = sum(annotations_per_page.values())
    stats['last_annotation_date'] = last_annotation_date
    stats['clean_textregions'] = sum(regions_per_page.get(p, 0) for p in clean_pages)
    stats['clean_textlines'] = sum(lines_per_page.get(p, 0) for p in clean_pages)

    first_request, last_request, active_requests = session.execute(
        select(func.min(Request.created_date), func.max(Request.created_date),
               func.count(Request.id).filter(Request.state.in_(ACTIVE_REQUEST_STATES)))
        .where(Request.document_id == doc_id)).one()
    stats['first_request_date'] = first_request
    stats['last_request_date'] = last_request
    stats['active_requests'] = active_requests or 0

    return stats, clean_pages


def decide_action(document, stats, clean_pages, execute):
    if stats['active_requests'] > 0:
        return ACTION_SKIP_ACTIVE_REQUEST
    if stats['annotated_pages'] > 0:
        return ACTION_PARTIAL[execute] if clean_pages else ACTION_SKIP_ANNOTATED
    if stats['pages_with_layout'] == 0 and document.state == DocumentState.NEW:
        return ACTION_NOTHING
    return ACTION_CLEAN[execute]


def clean_document(session, document, clean_pages):
    """Delete layout of the given pages, update document counters and state. Caller commits."""
    doc_id = document.id
    deleted_regions = deleted_lines = 0

    # Lock the document row and re-check that it is still deleted (it was selected earlier, outside this transaction).
    still_deleted = session.execute(
        select(Document.deleted).where(Document.id == doc_id).with_for_update()).scalar()
    if still_deleted is not True:
        raise RuntimeError('Document is no longer marked as deleted, refusing to clean it.')

    has_annotation = exists().where(Annotation.text_line_id == TextLine.id)
    is_annotated = or_(TextLine.annotated == True, has_annotation)

    for page_ids in chunks(clean_pages):
        region_ids = select(TextRegion.id).where(TextRegion.image_id.in_(page_ids))

        # Safety net: never delete annotated lines, even if something changed since the stats were taken.
        annotated = session.execute(
            select(func.count(TextLine.id)).where(TextLine.region_id.in_(region_ids), is_annotated)).scalar()
        if annotated:
            raise RuntimeError('Pages gained annotations since the check, refusing to clean the document.')

        # The delete itself also excludes annotated lines. If any were left, deleting their region below fails
        # on the textlines_region_id_fkey constraint and the whole document is rolled back.
        deleted_lines += session.execute(
            delete(TextLine).where(TextLine.region_id.in_(region_ids), ~is_annotated)
            .execution_options(synchronize_session=False)).rowcount
        deleted_regions += session.execute(
            delete(TextRegion).where(TextRegion.image_id.in_(page_ids))
            .execution_options(synchronize_session=False)).rowcount

    # There is no DELETE trigger maintaining the counters, so recompute them from the remaining lines.
    remaining_lines = (select(TextLine.id)
                       .join(TextRegion, TextRegion.id == TextLine.region_id)
                       .join(Image, Image.id == TextRegion.image_id)
                       .where(Image.document_id == doc_id))
    line_count = session.execute(
        select(func.count()).select_from(remaining_lines.where(TextLine.deleted == False).subquery())).scalar()
    annotated_line_count = session.execute(
        select(func.count()).select_from(
            remaining_lines.where(TextLine.deleted == False, TextLine.annotated == True).subquery())).scalar()
    remaining_regions = session.execute(
        select(func.count(TextRegion.id))
        .join(Image, Image.id == TextRegion.image_id)
        .where(Image.document_id == doc_id)).scalar()

    values = dict(line_count=line_count, annotated_line_count=annotated_line_count)
    if remaining_regions == 0:
        values['state'] = DocumentState.NEW
    session.execute(update(Document).where(Document.id == doc_id).values(**values)
                    .execution_options(synchronize_session=False))

    return deleted_regions, deleted_lines


def main():
    args = parseargs()

    database_url = get_database_url(args)
    engine = create_engine(database_url)
    Session = sessionmaker(bind=engine, autoflush=False)
    session = Session()

    csv_path = args.csv or 'clean_deleted_documents_{}.csv'.format(datetime.datetime.now().strftime('%Y%m%d_%H%M%S'))
    mode = 'EXECUTE' if args.execute else 'DRY RUN'
    print('Mode: {}'.format(mode))
    #print('Database: {}'.format(str(engine.url.render_as_string(hide_password=True)))
    print('CSV: {}'.format(csv_path))

    query = (select(Document.id)
             .where(Document.deleted == True)
             .order_by(Document.created_date, Document.id))
    if args.document_id:
        query = query.where(Document.id.in_(args.document_id))
    if args.limit:
        query = query.limit(args.limit)
    document_ids = session.execute(query).scalars().all()
    print('Deleted documents to inspect: {}'.format(len(document_ids)))
    session.rollback()

    totals = {
        'documents': 0, 'pages': 0, 'textlines': 0, 'annotations': 0, 'annotated_pages': 0,
        'cleaned_documents': 0, 'cleaned_pages': 0, 'deleted_textregions': 0, 'deleted_textlines': 0,
    }
    action_counts = {}
    start_time = time.time()
    cleaning_actions = ACTION_CLEAN + ACTION_PARTIAL

    with open(csv_path, 'w', newline='', encoding='utf-8') as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        csv_file.flush()

        for i, doc_id in enumerate(document_ids, start=1):
            document = session.get(Document, doc_id)
            user = session.get(User, document.user_id) if document.user_id is not None else None
            original_state = document.state.name if document.state else ''
            stats, clean_pages = collect_stats(session, document)
            action = decide_action(document, stats, clean_pages, args.execute)

            new_state = original_state
            cleaned_pages = deleted_regions = deleted_lines = 0
            error = None
            if action in cleaning_actions:
                cleaned_pages = len(clean_pages)
                if action in ACTION_CLEAN:
                    new_state = DocumentState.NEW.name
                if args.execute:
                    try:
                        deleted_regions, deleted_lines = clean_document(session, document, clean_pages)
                        session.commit()
                    except Exception as e:
                        session.rollback()
                        action = ACTION_ERROR
                        error = e
                        new_state = original_state
                        cleaned_pages = deleted_regions = deleted_lines = 0
                else:
                    deleted_regions = stats['clean_textregions']
                    deleted_lines = stats['clean_textlines']

            row = {
                'document_id': str(document.id),
                'document_name': document.name,
                'state': original_state,
                'new_state': new_state,
                'action': action,
                'user_id': document.user_id,
                'user_email': user.email if user else '',
                'user_name': '{} {}'.format(user.first_name or '', user.last_name or '').strip() if user else '',
                'created_date': fmt_date(document.created_date),
                'first_request_date': fmt_date(stats['first_request_date']),
                'last_request_date': fmt_date(stats['last_request_date']),
                'last_annotation_date': fmt_date(stats['last_annotation_date']),
                'pages': stats['pages'],
                'pages_deleted': stats['pages_deleted'],
                'pages_with_layout': stats['pages_with_layout'],
                'annotated_pages': stats['annotated_pages'],
                'textregions': stats['textregions'],
                'textlines': stats['textlines'],
                'annotated_textlines': stats['annotated_textlines'],
                'annotations': stats['annotations'],
                'active_requests': stats['active_requests'],
                'cleaned_pages': cleaned_pages,
                'deleted_textregions': deleted_regions,
                'deleted_textlines': deleted_lines,
            }
            writer.writerow(row)
            csv_file.flush()

            # Release objects so memory does not grow over thousands of documents.
            if not args.execute:
                session.rollback()
            session.expunge_all()

            totals['documents'] += 1
            totals['pages'] += stats['pages']
            totals['textlines'] += stats['textlines']
            totals['annotations'] += stats['annotations']
            totals['annotated_pages'] += stats['annotated_pages']
            if action in cleaning_actions:
                totals['cleaned_documents'] += 1
                totals['cleaned_pages'] += cleaned_pages
                totals['deleted_textregions'] += deleted_regions
                totals['deleted_textlines'] += deleted_lines
            action_counts[action] = action_counts.get(action, 0) + 1

            if error is not None:
                print('ERROR {}: {}'.format(doc_id, error), file=sys.stderr)
            if i % 50 == 0 or i == len(document_ids):
                print('[{}/{}] {:.0f}s  cleaned docs: {}  deleted lines: {}'.format(
                    i, len(document_ids), time.time() - start_time,
                    totals['cleaned_documents'], totals['deleted_textlines']), flush=True)

    session.close()

    would = '' if args.execute else '(would be) '
    print()
    print('==== Report ({}) ===='.format(mode))
    print('Deleted documents inspected:   {}'.format(totals['documents']))
    for action in sorted(action_counts):
        print('  {:<27} {}'.format(action + ':', action_counts[action]))
    print('Pages in inspected documents:  {}'.format(totals['pages']))
    print('Pages kept (annotated):        {}'.format(totals['annotated_pages']))
    print('Textlines in inspected docs:   {}'.format(totals['textlines']))
    print('Annotations in inspected docs: {}'.format(totals['annotations']))
    print('{}Cleaned documents: {}'.format(would, totals['cleaned_documents']))
    print('{}Cleaned pages:     {}'.format(would, totals['cleaned_pages']))
    print('{}Deleted regions:   {}'.format(would, totals['deleted_textregions']))
    print('{}Deleted textlines: {}'.format(would, totals['deleted_textlines']))
    print('CSV written to: {}'.format(csv_path))
    if not args.execute:
        print('Dry run only - database was not modified. Use --execute to apply.')
    return 1 if action_counts.get(ACTION_ERROR) else 0


if __name__ == '__main__':
    sys.exit(main())
