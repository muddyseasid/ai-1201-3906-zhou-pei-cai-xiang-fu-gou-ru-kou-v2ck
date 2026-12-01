"""Cursor-stable page walk over renewal recall ranking candidates.

The renewal entry exposes the recall ranking one screen at a time.  A walk is
opened with an empty cursor (first screen).  Its ranking *backbone* — the
ordered fusion keys and scores produced by ``renewal_recall`` at that moment —
is frozen as page context.  Every later page scans that backbone forward with a
monotonic position and re-adjudicates each scanned box against the **current**
catalog read (content rows plus live freezes and validity windows).

The resulting invariants are:

* frozen (``hold blocked``) or discontinued (removed / no longer sellable)
  boxes are never served on a later page;
* invalid boxes are skipped and the page quota is filled by later sellable
  candidates, so every page carries up to ``limit`` boxes;
* each backbone position is scanned once and served keys are never repeated
  across pages;
* a walk ends with an empty terminal page / ``next_cursor`` absent once the
  backbone is exhausted;
* re-presenting the cursor that fetched a page replays the exact stored page
  (same items, same next cursor), even if the catalog moved afterwards;
* cursors are bound to the canonical request context and to the catalog
  generation lineage, so a cursor cannot be cross-used with another request or
  another walk generation.

The module is standard-library only and persists walk sessions and page
receipts in a SQLite book next to the other ledgers.
"""

from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
import json
import secrets
import sqlite3
import time
from typing import Mapping

from ..box_composition.service import adjudicate
from ..model import Conflict, ContractError, encoded, fingerprint
from .service import retrieve

TOKEN_PREFIX = 'hlp1.'


def context_fingerprint(request) -> str:
    """Fingerprint the ranking context that a cursor is allowed to continue.

    The transport cursor and the idempotency ticket are deliberately excluded:
    pages of one walk share the query, clock, audience and page quota.
    """
    payload = {
        'query': request.query,
        'at': request.at,
        'region': request.region,
        'actor': request.actor,
        'roles': sorted(request.roles),
        'facets': dict(sorted(request.facets.items())),
        'limit': request.limit,
    }
    return fingerprint(payload)


def generation_of(snapshot) -> tuple:
    return snapshot.epoch, snapshot.version, snapshot.digest


@dataclass(frozen=True)
class Backbone:
    """Frozen recall ordering for one walk."""

    keys: tuple
    scores: Mapping
    generation: tuple
    context_hash: str
    denials: Mapping = field(default_factory=dict)

    @property
    def epoch(self):
        return self.generation[0]

    @property
    def version(self):
        return self.generation[1]

    @property
    def digest(self):
        return self.generation[2]


def rank_backbone(snapshot, request) -> Backbone:
    """Build the frozen recall backbone from the current sellable set.

    The first-screen ranking is computed over exactly the rows the entry would
    admit (region / role / validity / live hold / kit rules), reusing the same
    adjudication as the full route decision.
    """
    eligible, _status, denials = adjudicate(snapshot, request)
    view = replace(snapshot, rows=eligible)
    hits = retrieve(view, request)
    keys = tuple(hit.key for hit in hits)
    scores = {hit.key: round(hit.relevance, 12) for hit in hits}
    return Backbone(keys=keys, scores=scores,
                   generation=generation_of(snapshot),
                   context_hash=context_fingerprint(request),
                   denials=denials)


@dataclass(frozen=True)
class PageResolution:
    items: tuple
    start: int          # first backbone index scanned for this page
    next_start: int     # exclusive scan position for the following page
    exhausted: bool
    skipped: Mapping    # key -> reason observed while scanning this page


def status_for_key(snapshot, request, key) -> str | None:
    """Current sellability reason for one backbone key (``None`` = sellable)."""
    if key not in snapshot.rows:
        return 'REMOVED'
    _eligible, status, _denials = adjudicate(snapshot, request)
    return status.get(key)


def resolve_page(backbone: Backbone, start: int, limit: int,
                 snapshot, request) -> PageResolution:
    """Adjudicate one page from ``start`` with the current catalog state.

    Scanning is monotonic: every backbone index is examined at most once across
    a walk.  Sellable keys fill the quota; invalid keys are recorded and the
    scan continues so the quota is backfilled from later candidates.
    """
    if start < 0 or start > len(backbone.keys):
        raise ContractError('CURSOR_POSITION_INVALID')
    _eligible, statuses, _denials = adjudicate(snapshot, request)
    items, skipped = [], {}
    index = start
    while index < len(backbone.keys) and len(items) < limit:
        key = backbone.keys[index]
        reason = statuses.get(key)
        if key not in snapshot.rows:
            reason = 'REMOVED'
        if reason is None:
            row = snapshot.rows[key]
            items.append({
                'key': key,
                'title': row['title'],
                'score': backbone.scores.get(key, 0.0),
                'revision': row['revision'],
                'group': row['group'],
                'source': 'fusion',
                'page_position': len(items) + 1,
            })
        else:
            skipped[key] = reason
        index += 1
    exhausted = index >= len(backbone.keys)
    return PageResolution(tuple(items), start, index, exhausted, skipped)


# ---------------------------------------------------------------------------
# Durable cursor / page ledger
# ---------------------------------------------------------------------------

SCHEMA = '''
CREATE TABLE IF NOT EXISTS page_sessions (
    sid TEXT PRIMARY KEY,
    context_hash TEXT NOT NULL,
    page_limit INTEGER NOT NULL,
    anchor_epoch INTEGER NOT NULL,
    anchor_version INTEGER NOT NULL,
    anchor_digest TEXT NOT NULL,
    backbone TEXT NOT NULL,
    scores TEXT NOT NULL,
    request_id TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    last_page INTEGER NOT NULL DEFAULT 1,
    chain_epoch INTEGER NOT NULL,
    chain_version INTEGER NOT NULL,
    chain_digest TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS page_cursors (
    token TEXT PRIMARY KEY,
    sid TEXT NOT NULL,
    page_no INTEGER NOT NULL,
    start_index INTEGER NOT NULL,
    context_hash TEXT NOT NULL,
    anchor_epoch INTEGER NOT NULL,
    anchor_version INTEGER NOT NULL,
    anchor_digest TEXT NOT NULL,
    created_at REAL NOT NULL,
    rotated INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS page_results (
    token TEXT PRIMARY KEY,
    sid TEXT NOT NULL,
    page_no INTEGER NOT NULL,
    payload TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    version INTEGER NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS page_session_cursors ON page_cursors(sid);
'''


class PageBook:
    """SQLite ledger for walk sessions, chain cursors and stored pages."""

    def __init__(self, filename):
        self.path = Path(filename)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as builder:
            builder.execute('PRAGMA journal_mode=WAL')
            builder.executescript(SCHEMA)

    @contextmanager
    def access(self, *, write=False):
        db = sqlite3.connect(self.path, timeout=6, isolation_level=None)
        try:
            db.execute('PRAGMA foreign_keys=ON')
            if write:
                db.execute('BEGIN IMMEDIATE')
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _now():
        return time.time()

    @staticmethod
    def new_id(prefix):
        return f'{prefix}_{secrets.token_hex(12)}'

    def find_first_page(self, request_id, context_hash, epoch):
        if not request_id:
            return None
        token = f'first:{request_id}:{epoch}'
        with self.access() as db:
            row = db.execute(
                '''SELECT p.payload, s.context_hash FROM page_results p
                   JOIN page_sessions s ON s.sid = p.sid
                   WHERE p.token = ? AND p.page_no = 1''',
                (token,)).fetchone()
        if row is None:
            return None
        payload, stored_hash = row
        if stored_hash != context_hash:
            raise Conflict('REUSED_REQUEST_ID')
        return json.loads(payload)

    def open_session(self, request, snapshot, backbone: Backbone):
        sid = self.new_id('ps')
        first_token = (f'first:{request.request_id}:{snapshot.epoch}'
                       if request.request_id else f'first:{sid}')
        with self.access(write=True) as db:
            db.execute(
                '''INSERT INTO page_sessions(sid,context_hash,page_limit,
                   anchor_epoch,anchor_version,anchor_digest,backbone,scores,
                   request_id,created_at,last_page,chain_epoch,chain_version,chain_digest)
                   VALUES (?,?,?,?,?,?,?,?,?,?,1,?,?,?)''',
                (sid, backbone.context_hash, request.limit,
                 backbone.epoch, backbone.version, backbone.digest,
                 encoded(list(backbone.keys)), encoded(dict(backbone.scores)),
                 request.request_id, self._now(),
                 snapshot.epoch, snapshot.version, snapshot.digest))
        return sid, first_token

    def store_first_page(self, token, sid, payload, snapshot):
        with self.access(write=True) as db:
            db.execute(
                '''INSERT OR REPLACE INTO page_results(token,sid,page_no,payload,
                   epoch,version,created_at) VALUES (?,?,1,?,?,?,?)''',
                (token, sid, encoded(payload), snapshot.epoch,
                 snapshot.version, self._now()))

    def load_session(self, sid):
        with self.access() as db:
            row = db.execute(
                '''SELECT sid,context_hash,page_limit,anchor_epoch,anchor_version,
                          anchor_digest,backbone,scores,request_id,last_page,
                          chain_epoch,chain_version,chain_digest
                   FROM page_sessions WHERE sid=?''', (sid,)).fetchone()
        if row is None:
            return None
        (sid, ctx, limit, e, v, d, backbone_json, scores_json,
         request_id, last_page, ce, cv, cd) = row
        keys = tuple(json.loads(backbone_json))
        scores = {k: float(x) for k, x in json.loads(scores_json).items()}
        backbone = Backbone(keys, scores, (e, v, d), ctx)
        return {'sid': sid, 'context_hash': ctx, 'limit': limit,
                'anchor': (e, v, d), 'backbone': backbone,
                'request_id': request_id, 'last_page': last_page,
                'chain': (ce, cv, cd)}

    def issue_cursor(self, sid, page_no, start, request, snapshot):
        token = TOKEN_PREFIX + self.new_id('pc')
        with self.access(write=True) as db:
            db.execute(
                '''INSERT INTO page_cursors(token,sid,page_no,start_index,
                   context_hash,anchor_epoch,anchor_version,anchor_digest,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?)''',
                (token, sid, page_no, start, context_fingerprint(request),
                 snapshot.epoch, snapshot.version, snapshot.digest, self._now()))
            db.execute('UPDATE page_sessions SET last_page=? WHERE sid=?',
                       (page_no - 1, sid))
        return token

    def get_cursor(self, token):
        with self.access() as db:
            row = db.execute(
                '''SELECT token,sid,page_no,start_index,context_hash,
                          anchor_epoch,anchor_version,anchor_digest,rotated
                   FROM page_cursors WHERE token=?''', (token,)).fetchone()
        if row is None:
            return None
        (token, sid, page_no, start, ctx, e, v, d, rotated) = row
        return {'token': token, 'sid': sid, 'page': page_no, 'start': start,
                'context_hash': ctx, 'generation': (e, v, d), 'rotated': bool(rotated)}

    def get_page_result(self, token):
        with self.access() as db:
            row = db.execute('SELECT payload FROM page_results WHERE token=?',
                             (token,)).fetchone()
        return json.loads(row[0]) if row else None

    def store_page_result(self, token, sid, page_no, payload, snapshot):
        with self.access(write=True) as db:
            db.execute(
                '''INSERT OR REPLACE INTO page_results(token,sid,page_no,payload,
                   epoch,version,created_at) VALUES (?,?,?,?,?,?,?)''',
                (token, sid, page_no, encoded(payload), snapshot.epoch,
                 snapshot.version, self._now()))
            db.execute('UPDATE page_cursors SET rotated=1 WHERE token=?', (token,))
            db.execute(
                '''UPDATE page_sessions SET chain_epoch=?,chain_version=?,chain_digest=?
                   WHERE sid=?''',
                (snapshot.epoch, snapshot.version, snapshot.digest, sid))


def decode_cursor_token(raw):
    """Structural validation for a cursor presented directly to the engine."""
    if not isinstance(raw, str) or not raw.startswith(TOKEN_PREFIX):
        raise ContractError('INVALID_CURSOR')
    body = raw[len(TOKEN_PREFIX):]
    if len(body) > 48:  # prefix + pc_ + 24 hex is ~31 chars
        raise ContractError('INVALID_CURSOR')
    return raw


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

def _page_body(*, page_no, resolution, request, snapshot, session, cursor=None,
               next_cursor='', generation_changed=False):
    items = list(resolution.items) if resolution is not None else []
    has_more = bool(next_cursor)
    skipped = dict(resolution.skipped) if resolution is not None else {}
    return {
        'status': 'ready' if items else 'no_match',
        'page': page_no,
        'page_size': request.limit,
        'items': items,
        'keys': [item['key'] for item in items],
        'next_cursor': next_cursor,
        'cursor': next_cursor,
        'has_more': has_more,
        'replayed': False,
        'total_candidates': len(session['backbone'].keys),
        'generation_changed': generation_changed,
        'page_context': {
            'session': session['sid'],
            'backbone_size': len(session['backbone'].keys),
            'scan_start': resolution.start if resolution else None,
            'scan_next': resolution.next_start if resolution else None,
            'exhausted': resolution.exhausted if resolution else True,
            'skipped': skipped,
            'skip_count': len(skipped),
        },
        'generation': {'epoch': snapshot.epoch, 'version': snapshot.version,
                       'digest': snapshot.digest},
        'cursor_generation': {'epoch': cursor['generation'][0],
                              'version': cursor['generation'][1],
                              'digest': cursor['generation'][2]} if cursor else
                              {'epoch': session['anchor'][0],
                               'version': session['anchor'][1],
                               'digest': session['anchor'][2]},
    }


class RenewalPager:
    """Stateless-over-ledger orchestrator used by :class:`~harvestlane.flow.Desk`."""

    def __init__(self, book: PageBook):
        self.book = book

    def first_page(self, request, snapshot):
        """Resolve and persist page 1 for a cursor-less first-screen request."""
        context_hash = context_fingerprint(request)
        replayed = self.book.find_first_page(
            request.request_id, context_hash, snapshot.epoch)
        if replayed is not None:
            return replayed
        backbone = rank_backbone(snapshot, request)
        sid, first_token = self.book.open_session(request, snapshot, backbone)
        session = self.book.load_session(sid)
        resolution = resolve_page(backbone, 0, request.limit, snapshot, request)
        next_cursor = ''
        if not resolution.exhausted:
            next_cursor = self.book.issue_cursor(
                sid, page_no=2, start=resolution.next_start,
                request=request, snapshot=snapshot)
        body = _page_body(page_no=1, resolution=resolution, request=request,
                          snapshot=snapshot, session=session,
                          next_cursor=next_cursor)
        self.book.store_first_page(first_token, sid, body, snapshot)
        return body

    def next_page(self, request, snapshot, *, strict_generation=False):
        """Continue (or replay) the walk named by ``request.cursor``.

        In the default live-adjudication mode a valid chain cursor survives
        catalog drift: the page is re-adjudicated against the current sellable
        state and the next cursor is re-anchored to the current generation.
        With ``strict_generation=True`` any generation drift rejects the old
        cursor with ``CURSOR_GENERATION_EXPIRED`` so callers that pin a walk to
        one catalog generation can restart from the first screen.
        """
        raw = request.cursor
        decode_cursor_token(raw)
        claim = self.book.get_cursor(raw)
        if claim is None:
            raise Conflict('CURSOR_UNKNOWN')
        context_hash = context_fingerprint(request)
        if claim['context_hash'] != context_hash:
            raise Conflict('CURSOR_REQUEST_MISMATCH')
        session = self.book.load_session(claim['sid'])
        if session is None:
            raise Conflict('CURSOR_UNKNOWN')
        stored = self.book.get_page_result(raw)
        if stored is not None:
            # Exact retry of the same page request: the stored verdict (items
            # and the following cursor) is returned unchanged.
            return stored
        current_generation = generation_of(snapshot)
        generation_changed = current_generation != claim['generation']
        if strict_generation and generation_changed:
            raise Conflict('CURSOR_GENERATION_EXPIRED')
        if generation_changed and claim['rotated']:
            # A rotated handle without a stored page cannot be a fresh advance.
            raise Conflict('CURSOR_GENERATION_EXPIRED')
        backbone = session['backbone']
        resolution = resolve_page(backbone, claim['start'], request.limit,
                                  snapshot, request)
        next_cursor = ''
        if not resolution.exhausted:
            next_cursor = self.book.issue_cursor(
                session['sid'], page_no=claim['page'] + 1,
                start=resolution.next_start, request=request, snapshot=snapshot)
        body = _page_body(page_no=claim['page'], resolution=resolution,
                          request=request, snapshot=snapshot, session=session,
                          cursor=claim, next_cursor=next_cursor,
                          generation_changed=generation_changed)
        self.book.store_page_result(raw, session['sid'], claim['page'], body,
                                    snapshot)
        return body

    def page(self, incoming_request, snapshot, *, strict_generation=False):
        if incoming_request.cursor:
            return self.next_page(incoming_request, snapshot,
                                  strict_generation=strict_generation)
        return self.first_page(incoming_request, snapshot)


def assert_generation(current, claim_generation):
    """Strict cursor generation fence (used by callers that pin a walk)."""
    if tuple(current) != tuple(claim_generation):
        raise Conflict('CURSOR_GENERATION_EXPIRED')


#: Short aliases for callers that prefer the noun form.
Paginator = RenewalPager
Pagination = RenewalPager
PageSession = RenewalPager
PageWalker = RenewalPager
CursorPaginator = RenewalPager
CursorPager = RenewalPager


def paginate(desk, incoming, *, strict_generation=False):
    """Convenience entry point: parse ``incoming`` and serve one page.

    ``desk`` is a :class:`~harvestlane.flow.Desk`; this mirrors
    ``Desk.renewal_pages`` for direct module-level use.
    """
    return desk.renewal_pages(incoming, strict_generation=strict_generation)
