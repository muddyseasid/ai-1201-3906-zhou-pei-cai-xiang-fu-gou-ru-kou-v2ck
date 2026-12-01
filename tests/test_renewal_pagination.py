"""Behavioral regression for cursor-stable recall pagination.

Covers the 续配逐页召回 contract: frozen ranking backbone, live sellability
adjudication across pages, quota backfill, no cross-page repeats, terminal
empty page, exact page retry, and generation/request-bound cursors.
"""

import json
import threading
from urllib.error import HTTPError
from urllib.request import Request as Call, urlopen

from harvestlane.http_api import Server
from harvestlane.model import Conflict, ContractError, Request
from harvestlane.renewal_recall.pagination import (
    PageBook, RenewalPager, assert_generation, context_fingerprint,
    rank_backbone,
)
from tests.fixture import Base, QUERY


def components():
    return [
        {'kind': 'base', 'quantity': 2, 'window': [11000, 14700]},
        {'kind': 'guide', 'quantity': 1, 'window': [11700, 15400]},
    ]


def box(i, *, key=None, revision=1, group='weekly', title=None,
        blocked_window=None, tags=None, facets=None, extra_attributes=None):
    attributes = {'components': components()}
    if extra_attributes:
        attributes.update(extra_attributes)
    record = {
        'key': key or f'box-{i:02d}',
        'revision': revision,
        'title': title or f'蔬菜周箱候选第{i:02d}号续配入口',
        'body': '',
        'region': 'central',
        'group': group,
        'roles': [],
        'tags': tags or ['蔬菜周箱', '续配'],
        'facets': facets or {'route': 'board/near', 'class': '续配'},
        'starts': 11000,
        'ends': blocked_window or 16000,
        'attributes': attributes,
    }
    return record


PAGE_POLICY = {
    'aliases': {'周配送': '蔬菜周箱'},
    'selection': {'weights': {'weekly': 3}, 'max_per_group': 30},
    'guard': {'required_components': {'all': ['base', 'guide']},
              'prohibited': ['recalled']},
    'signal': {'experiments': []},
    'operation': {'closed_days': []},
}

PAGE_QUERY = {'query': '周配送', 'at': 12000, 'region': 'central',
              'actor': 'pager-tester', 'roles': [],
              'facets': {'class': '续配'}}


class TestRenewalPagination(Base):
    def publish_boxes(self, count=10, *, expected_epoch=0, records=None,
                      policy=None):
        payload = {'expected_epoch': expected_epoch, 'operator': 'pager-test',
                   'records': records or [box(i) for i in range(count)],
                   'policy': policy or PAGE_POLICY}
        return self.desk.catalog.promote(payload)

    def backbone(self, query=None):
        snapshot = self.desk.catalog.read()
        return rank_backbone(snapshot, Request.parse(query or PAGE_QUERY))

    def walk(self, query=None, *, limit=None, strict=False, mutate=None):
        """Walk every page; ``mutate(page_no, response)`` may change catalog."""
        request = dict(query or PAGE_QUERY)
        if limit is not None:
            request['limit'] = limit
        pages = [self.desk.renewal_pages(request)]
        seen = list(pages[0]['keys'])
        cursor = pages[0]['next_cursor']
        while cursor:
            if mutate is not None:
                mutate(len(pages), pages[-1])
            page = self.desk.renewal_pages(dict(request, cursor=cursor),
                                           strict_generation=strict)
            pages.append(page)
            seen.extend(page['keys'])
            cursor = page['next_cursor']
        return pages, seen

    # -- first screen / backbone -------------------------------------------

    def test_first_page_is_quota_sized_and_carries_cursor(self):
        self.publish_boxes(10)
        backbone = self.backbone()
        first = self.desk.renewal_pages({**PAGE_QUERY, 'limit': 3})
        self.assertEqual(first['status'], 'ready')
        self.assertEqual([item['key'] for item in first['items']],
                         list(backbone.keys[:3]))
        self.assertEqual(first['page'], 1)
        self.assertEqual(first['page_size'], 3)
        self.assertEqual(len(first['items']), 3)
        self.assertTrue(first['has_more'])
        self.assertTrue(first['next_cursor'].startswith('hlp1.'))
        self.assertEqual(first['page_context']['backbone_size'], 10)
        self.assertEqual(first['generation'],
                         {'epoch': 1, 'version': 1,
                          'digest': self.desk.catalog.read().digest})
        self.assertEqual(first['total_candidates'], 10)

    def test_walk_follows_frozen_backbone_without_duplicates(self):
        self.publish_boxes(10)
        backbone = self.backbone()
        pages, seen = self.walk(PAGE_QUERY, limit=3)
        self.assertEqual([p['page'] for p in pages], [1, 2, 3, 4])
        self.assertEqual([len(p['items']) for p in pages], [3, 3, 3, 1])
        self.assertEqual(seen, list(backbone.keys))
        self.assertEqual(len(seen), len(set(seen)))
        last = pages[-1]
        self.assertFalse(last['has_more'])
        self.assertEqual(last['next_cursor'], '')
        self.assertTrue(last['page_context']['exhausted'])

    def test_sample_registry_pages_through_sellable_recall(self):
        self.publish()
        backbone = self.backbone(QUERY)
        self.assertEqual(set(backbone.keys), {'first', 'backup', 'unrelated'})
        pages, seen = self.walk(QUERY, limit=2)
        self.assertEqual(seen, list(backbone.keys))
        self.assertEqual(len(seen), len(set(seen)))
        self.assertEqual(pages[0]['items'][0]['key'], backbone.keys[0])

    # -- live adjudication across pages ------------------------------------

    def test_frozen_box_is_removed_and_quota_backfilled(self):
        self.publish_boxes(10)
        backbone = self.backbone()
        first = self.desk.renewal_pages({**PAGE_QUERY, 'limit': 3})
        frozen = backbone.keys[3]  # first candidate of page 2
        hold = self.desk.catalog.hold(
            {'expected_epoch': 1, 'key': frozen, 'revision': 1,
             'blocked': True, 'reason': '班次冻结', 'operator': 'desk'})
        self.assertEqual(hold['epoch'], 2)
        second = self.desk.renewal_pages(
            {**PAGE_QUERY, 'limit': 3, 'cursor': first['next_cursor']})
        self.assertNotIn(frozen, second['keys'])
        self.assertEqual(second['page_context']['skipped'][frozen], 'LIVE_HOLD')
        self.assertEqual(second['keys'],
                         [backbone.keys[4], backbone.keys[5], backbone.keys[6]])
        self.assertEqual(len(second['items']), 3)  # quota filled
        self.assertFalse(set(first['keys']) & set(second['keys']))
        self.assertTrue(second['generation_changed'])
        # The frozen box never resurfaces on any later page.
        cursor = second['next_cursor']
        served = list(first['keys']) + list(second['keys'])
        while cursor:
            page = self.desk.renewal_pages({**PAGE_QUERY, 'limit': 3,
                                            'cursor': cursor})
            served.extend(page['keys'])
            cursor = page['next_cursor']
        self.assertNotIn(frozen, served)
        self.assertEqual(len(served), len(set(served)))
        self.assertEqual(len(served), 9)  # 10 backbone minus the frozen one

    def test_discontinued_box_removed_by_release_is_backfilled(self):
        self.publish_boxes(10)
        backbone = self.backbone()
        first = self.desk.renewal_pages({**PAGE_QUERY, 'limit': 3})
        stopped = backbone.keys[3]
        release = self.desk.catalog.promote(
            {'expected_epoch': 1, 'operator': 'evening',
             'remove': [{'key': stopped, 'revision': 2}]})
        self.assertEqual((release['epoch'], release['version']), (2, 2))
        second = self.desk.renewal_pages(
            {**PAGE_QUERY, 'limit': 3, 'cursor': first['next_cursor']})
        self.assertNotIn(stopped, second['keys'])
        self.assertEqual(second['page_context']['skipped'][stopped], 'REMOVED')
        self.assertEqual(second['keys'],
                         [backbone.keys[4], backbone.keys[5], backbone.keys[6]])
        self.assertEqual(len(second['items']), 3)

    def test_expired_window_box_is_skipped_on_later_page(self):
        self.publish_boxes(10)
        backbone = self.backbone()
        first = self.desk.renewal_pages({**PAGE_QUERY, 'limit': 3})
        expired = backbone.keys[3]
        # Roll the box's validity window closed before the request clock by
        # publishing a full revised row with a later revision.
        revised = box(3, key=expired, revision=2, blocked_window=11900)
        self.desk.catalog.promote(
            {'expected_epoch': 1, 'records': [revised], 'policy': PAGE_POLICY})
        second = self.desk.renewal_pages(
            {**PAGE_QUERY, 'limit': 3, 'cursor': first['next_cursor']})
        self.assertNotIn(expired, second['keys'])
        self.assertEqual(second['page_context']['skipped'][expired],
                         'OUTSIDE_VALIDITY')
        self.assertEqual(len(second['items']), 3)

    def test_invalid_tail_ends_when_no_sellable_candidate_remains(self):
        # Six candidates, page size 2: page 1 takes the first two; the whole
        # remaining tail is frozen before page 2, so the terminal page is empty.
        self.publish_boxes(6)
        backbone = self.backbone()
        req = {**PAGE_QUERY, 'limit': 2}
        first = self.desk.renewal_pages(req)
        self.assertEqual(first['keys'], list(backbone.keys[:2]))
        for key in backbone.keys[2:]:
            self.desk.catalog.hold(
                {'expected_epoch': self.desk.catalog.read().epoch,
                 'key': key, 'revision': 1, 'blocked': True, 'reason': 'freeze'})
        terminal = self.desk.renewal_pages(
            dict(req, cursor=first['next_cursor']))
        self.assertEqual(terminal['status'], 'no_match')
        self.assertEqual(terminal['items'], [])
        self.assertEqual(terminal['keys'], [])
        self.assertFalse(terminal['has_more'])
        self.assertEqual(terminal['next_cursor'], '')
        self.assertTrue(terminal['page_context']['exhausted'])

    # -- retry idempotency --------------------------------------------------

    def test_same_page_retry_returns_original_result(self):
        self.publish_boxes(10)
        first = self.desk.renewal_pages({**PAGE_QUERY, 'limit': 3})
        request = {**PAGE_QUERY, 'limit': 3, 'cursor': first['next_cursor']}
        second = self.desk.renewal_pages(request)
        retry = self.desk.renewal_pages(dict(request))
        self.assertEqual(retry, second)
        self.assertEqual(retry['keys'], second['keys'])
        self.assertEqual(retry['next_cursor'], second['next_cursor'])
        self.assertFalse(retry['replayed'])  # stored verdict is unchanged

        # Even after the catalog moves, replaying the same page handle returns
        # the page that was originally served.
        self.desk.catalog.hold(
            {'expected_epoch': self.desk.catalog.read().epoch,
             'key': second['keys'][0], 'revision': 1, 'blocked': True,
             'reason': 'after page served'})
        replay_after_move = self.desk.renewal_pages(dict(request))
        self.assertEqual(replay_after_move, second)
        self.assertIn(second['keys'][0], replay_after_move['keys'])

    def test_first_page_request_id_is_idempotent(self):
        self.publish_boxes(6)
        request = {**PAGE_QUERY, 'limit': 2, 'request_id': 'walk-ticket-1'}
        first = self.desk.renewal_pages(request)
        again = self.desk.renewal_pages(dict(request))
        self.assertEqual(again, first)
        with self.assertRaisesRegex(Conflict, 'REUSED_REQUEST_ID'):
            self.desk.renewal_pages({**request, 'limit': 3})

    # -- cursor generation / cross-use -------------------------------------

    def test_strict_cursor_fence_rejects_old_generation(self):
        self.publish_boxes(10)
        first = self.desk.renewal_pages({**PAGE_QUERY, 'limit': 3})
        cursor = first['next_cursor']
        self.desk.catalog.hold(
            {'expected_epoch': 1, 'key': 'box-03', 'revision': 1,
             'blocked': True, 'reason': 'generation moved'})
        with self.assertRaisesRegex(Conflict, 'CURSOR_GENERATION_EXPIRED'):
            self.desk.renewal_pages(
                {**PAGE_QUERY, 'limit': 3, 'cursor': cursor},
                strict_generation=True)
        with self.assertRaisesRegex(Conflict, 'CURSOR_GENERATION_EXPIRED'):
            assert_generation((9, 9, 'x'), (1, 1, first['generation']['digest']))

    def test_cursor_cannot_be_cross_used_with_other_context(self):
        self.publish_boxes(10)
        first = self.desk.renewal_pages({**PAGE_QUERY, 'limit': 3})
        cursor = first['next_cursor']
        with self.assertRaisesRegex(Conflict, 'CURSOR_REQUEST_MISMATCH'):
            self.desk.renewal_pages(
                {**PAGE_QUERY, 'limit': 2, 'cursor': cursor})
        with self.assertRaisesRegex(Conflict, 'CURSOR_REQUEST_MISMATCH'):
            self.desk.renewal_pages(
                {**PAGE_QUERY, 'query': '别的查询', 'limit': 3,
                 'cursor': cursor})
        with self.assertRaisesRegex(Conflict, 'CURSOR_REQUEST_MISMATCH'):
            self.desk.renewal_pages(
                {**PAGE_QUERY, 'facets': {'class': '其他'}, 'limit': 3,
                 'cursor': cursor})

    def test_malformed_and_unknown_cursors_are_rejected(self):
        self.publish_boxes(4)
        with self.assertRaisesRegex(ContractError, 'INVALID_CURSOR'):
            self.desk.renewal_pages({**PAGE_QUERY, 'cursor': 'not-a-cursor'})
        with self.assertRaisesRegex(Conflict, 'CURSOR_UNKNOWN'):
            self.desk.renewal_pages(
                {**PAGE_QUERY, 'cursor': 'hlp1.pc_0123456789abcdef01234567'})

    # -- durability ---------------------------------------------------------

    def test_walk_and_replay_survive_process_restart(self):
        self.publish_boxes(10)
        first = self.desk.renewal_pages({**PAGE_QUERY, 'limit': 3})
        second_request = {**PAGE_QUERY, 'limit': 3,
                          'cursor': first['next_cursor']}
        second = self.desk.renewal_pages(second_request)

        reopened = self.restart()
        replayed = reopened.renewal_pages(dict(second_request))
        self.assertEqual(replayed, second)

        third = reopened.renewal_pages(
            {**PAGE_QUERY, 'limit': 3, 'cursor': second['next_cursor']})
        self.assertEqual(third['keys'], ['box-06', 'box-07', 'box-08'])
        self.assertTrue((self.home / 'page_book.sqlite3').exists())

    def test_page_book_is_wal_durable_like_other_ledgers(self):
        import sqlite3
        self.publish_boxes(3)
        self.desk.renewal_pages({**PAGE_QUERY, 'limit': 2})
        with sqlite3.connect(self.home / 'page_book.sqlite3') as handle:
            self.assertEqual(handle.execute('PRAGMA journal_mode').fetchone(),
                             ('wal',))
            self.assertGreaterEqual(
                handle.execute('SELECT COUNT(*) FROM page_sessions').fetchone()[0],
                1)

    # -- empty / edge -------------------------------------------------------

    def test_empty_catalog_returns_deterministic_terminal_page(self):
        page = self.desk.renewal_pages({**PAGE_QUERY, 'limit': 5})
        self.assertEqual(page['status'], 'no_match')
        self.assertEqual(page['items'], [])
        self.assertEqual(page['keys'], [])
        self.assertEqual(page['next_cursor'], '')
        self.assertFalse(page['has_more'])

    def test_empty_query_is_distinct_from_dirty_state(self):
        self.publish_boxes(6)
        page = self.desk.renewal_pages({'query': '', 'at': 12000, 'limit': 5})
        self.assertEqual(page['status'], 'no_match')
        self.assertEqual(page['items'], [])

    def test_legacy_route_renewal_without_cursor_is_unchanged(self):
        self.publish()
        verdict = self.desk.find(QUERY)
        self.assertTrue(verdict['items'])
        self.assertNotIn('next_cursor', verdict)
        # A cursor-bearing call on the same entry enters the paging walk.
        backbone = self.backbone(QUERY)
        first_page = self.desk.renewal_pages({**QUERY, 'limit': 2})
        self.assertEqual(first_page['keys'], list(backbone.keys[:2]))
        self.assertTrue(first_page['next_cursor'])
        via_find = self.desk.find({**QUERY, 'limit': 2,
                                   'cursor': first_page['next_cursor']})
        self.assertEqual(via_find['page'], 2)
        self.assertEqual(via_find['keys'], list(backbone.keys[2:]))

    # -- HTTP surface -------------------------------------------------------

    def test_http_pages_endpoint_and_cursor_retry(self):
        self.publish_boxes(8)
        with Server(('127.0.0.1', 0), self.home) as server:
            runner = threading.Thread(target=server.serve_forever,
                                     kwargs={'poll_interval': .02})
            runner.start()
            try:
                base = f'http://127.0.0.1:{server.server_port}'

                def post(path, payload):
                    req = Call(base + path, data=json.dumps(payload).encode(),
                               headers={'Content-Type': 'application/json'})
                    with urlopen(req, timeout=3) as res:
                        self.assertEqual(res.status, 200)
                        return json.load(res)

                first = post('/route-renewal/pages', {**PAGE_QUERY, 'limit': 2})
                self.assertEqual(len(first['items']), 2)
                second = post('/route-renewal/pages',
                              {**PAGE_QUERY, 'limit': 2,
                               'cursor': first['next_cursor']})
                self.assertEqual(len(second['items']), 2)
                retry = post('/route-renewal/pages',
                             {**PAGE_QUERY, 'limit': 2,
                              'cursor': first['next_cursor']})
                self.assertEqual(retry['keys'], second['keys'])
                # The main entry accepts the reserved cursor field too.
                via_route = post('/route-renewal',
                                 {**PAGE_QUERY, 'limit': 2,
                                  'cursor': second['next_cursor']})
                self.assertEqual(via_route['page'], 3)
                self.assertTrue(via_route['next_cursor'] or
                                via_route['status'] == 'no_match')
            finally:
                server.shutdown()
                runner.join(timeout=3)

    def test_first_page_ticket_rebinds_after_generation_change(self):
        self.publish_boxes(6)
        request = {**PAGE_QUERY, 'limit': 2, 'request_id': 'walk-ticket-gen'}
        first = self.desk.renewal_pages(request)
        self.assertEqual(first['page'], 1)
        # A catalog generation move (live freeze) advances the activation
        # generation; the same first-page ticket opens a fresh walk instead of
        # replaying the pre-change first screen.
        self.desk.catalog.hold(
            {'expected_epoch': 1, 'key': 'box-00', 'revision': 1,
             'blocked': True, 'reason': 'new generation'})
        reopened_first = self.desk.renewal_pages(dict(request))
        self.assertEqual(reopened_first['page'], 1)
        self.assertNotIn('box-00', reopened_first['keys'])
        self.assertEqual(reopened_first['generation']['epoch'], 2)

    def test_http_cursor_errors_map_to_422_and_409(self):
        self.publish_boxes(4)
        with Server(('127.0.0.1', 0), self.home) as server:
            runner = threading.Thread(target=server.serve_forever,
                                     kwargs={'poll_interval': .02})
            runner.start()
            try:
                base = f'http://127.0.0.1:{server.server_port}'

                def post_raw(payload):
                    req = Call(base + '/route-renewal/pages',
                               data=json.dumps(payload).encode(),
                               headers={'Content-Type': 'application/json'})
                    try:
                        with urlopen(req, timeout=3) as res:
                            return res.status, json.load(res)
                    except HTTPError as error:
                        body = json.loads(error.read())
                        error.close()
                        return error.code, body

                code, body = post_raw({**PAGE_QUERY, 'cursor': 'garbage'})
                self.assertEqual(code, 422)
                self.assertIn('INVALID_CURSOR', body['error'])
                code, body = post_raw(
                    {**PAGE_QUERY, 'cursor': 'hlp1.pc_0123456789abcdef01234567'})
                self.assertEqual(code, 409)
                self.assertIn('CURSOR_UNKNOWN', body['error'])
            finally:
                server.shutdown()
                runner.join(timeout=3)


class TestPagerPrimitives(Base):
    def test_context_fingerprint_binds_quota_and_audience(self):
        base = Request.parse(PAGE_QUERY)
        self.assertEqual(context_fingerprint(base),
                         context_fingerprint(Request.parse(dict(PAGE_QUERY))))
        self.assertNotEqual(context_fingerprint(base),
                            context_fingerprint(
                                Request.parse({**PAGE_QUERY, 'limit': 2})))
        self.assertNotEqual(context_fingerprint(base),
                            context_fingerprint(
                                Request.parse({**PAGE_QUERY, 'actor': 'other'})))

    def test_book_rejects_unknown_token(self):
        book = PageBook(self.home / 'nested' / 'page_book.sqlite3')
        self.assertIsNone(book.get_cursor('hlp1.pc_missing'))
        pager = RenewalPager(book)
        with self.assertRaisesRegex(Conflict, 'CURSOR_UNKNOWN'):
            pager.next_page(Request.parse({**PAGE_QUERY,
                                           'cursor': 'hlp1.pc_missing'}),
                            self.desk.catalog.read())
