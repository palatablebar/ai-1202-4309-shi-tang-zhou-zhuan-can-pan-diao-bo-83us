"""续查「还有呢」：同一申请的下一批洗消站。

覆盖任务叙述中的四条业务约束：
* 词典更新后旧叫法可能失效、改名站仍要进入当前排序；
* 续查范围锁定原申请片区，新释义不得把外片区候选带入；
* 未重报盘数时沿用原申请 facts，容量不足宁可留空；
* 已推荐过的站沿 follows 链累积排除，且不占用后续 limit 名额。
"""
import os
from unittest.mock import patch

from trayloop.capacity_vintages.service import head
from trayloop.desk import Desk, principal
from trayloop.domain import ROUTE
from trayloop.http_api import dispatch
from trayloop.primitives import Problem, RequestFrame
from trayloop.sanitation_updates.service import snapshot
from trayloop.station_postings.service import retrieve
from trayloop.tray_request.service import prepare
from tests import Workspace


AT = 1796176800
ORIGINAL_FACTS = {'needed': 130, 'reading_age': 600,
                  'consistent_schema': 'wash-v2', 'minimum_time': 12}
OLD_TERM = '北环老叫法'
ALIASES_V1 = [{'term': OLD_TERM, 'target': '北环 餐盘 洗消', 'priority': 9}]
ALIASES_V2 = [{'term': OLD_TERM, 'target': '智慧 洗消', 'priority': 9}]


def station(key, group, label, tags, rate, *, ready=100, queue=0, revision=1,
            unit='pieces_hour', inspection_until=None):
    return {
        'key': key, 'revision': revision, 'label': label,
        'body': '园区洗消排班记录，按班次折算可用周转量。',
        'market': 'canteen', 'group': group,
        'opens': AT - 3600, 'closes': AT + 86400 * 30,
        'audience': ['reader', 'reviewer'], 'tags': tags,
        'fields': {'fallback': 60, 'inspection_until': inspection_until or AT + 7200,
                   'minutes': 60, 'queue': queue, 'rate': float(rate),
                   'ready': ready, 'unit': unit},
    }


INITIAL_ROWS = [
    station('north-alpha', 'north', '北环一号洗消线', ['北环', '餐盘', '洗消'], 360, ready=100),
    station('north-beta', 'north', '北环二号老洗消台', ['北环', '老洗消', '餐盘'], 300, ready=80, queue=10),
    station('north-gamma', 'north', '北环三号洗消站', ['北环', '餐盘', '洗消'], 240, ready=50),
    station('north-delta', 'north', '北环四号洗消台', ['北环', '洗消'], 180, ready=40),
    station('north-short', 'north', '北环五号小洗消台', ['北环', '洗消'], 60, ready=0),
    station('south-kappa', 'south', '南环备用洗消台', ['南环', '餐盘', '洗消'], 60, ready=0),
]

RENAME_DELTA = [
    # 原片区内改名站：同 key、新修订、新名称与新标签
    station('north-beta', 'north', '北环智慧洗消中心', ['北环', '智慧', '洗消'],
            300, ready=80, queue=10, revision=2),
    # 外片区站借新释义升级产能，是“直接用新释义会搜到别的片区”的诱饵
    station('south-kappa', 'south', '南环智慧洗消中心', ['南环', '智慧', '洗消'],
            600, ready=0, revision=2),
    # 原片区新增可用站
    station('north-epsilon', 'north', '北环六号智慧洗消线', ['北环', '智慧', '洗消'],
            420, ready=60),
]


class TestContinuationBatch(Workspace):
    def install_initial_world(self):
        staged = self.desk.stage({'batch': 'cont-initial', 'rows': INITIAL_ROWS})
        self.assertEqual(staged['accepted'], 6, staged['quarantine'])
        self.edition_one = self.desk.release(
            {'batch': 'cont-initial', 'expected': 0, 'aliases': ALIASES_V1, 'at': AT})
        return self.edition_one

    def publish_rename_update(self):
        self.desk.stage({'batch': 'cont-rename', 'rows': RENAME_DELTA})
        self.edition_two = self.desk.release(
            {'batch': 'cont-rename', 'expected': self.edition_one['edition'],
             'aliases': ALIASES_V2, 'at': AT + 100})
        return self.edition_two

    def original(self, request='app-001', limit=1):
        return self.desk.lookup({'at': AT, 'request': request, 'query': OLD_TERM,
                                 'facts': ORIGINAL_FACTS, 'limit': limit}, self.reader)

    def follow(self, parent, request, *, query='还有呢', limit=2, facts=None, at=AT + 100):
        message = {'at': at, 'request': request, 'query': query, 'follows': parent, 'limit': limit}
        if facts is not None:
            message['facts'] = facts
        return self.desk.lookup(message, self.reader)

    def test_chain_returns_next_batches_and_history_never_takes_slots(self):
        self.install_initial_world()
        first = self.original()
        self.assertEqual([row['key'] for row in first['rows']], ['north-alpha'])
        self.assertNotIn('continuation', first)

        self.publish_rename_update()
        batch_one = self.follow('app-001', 'app-002')  # 故意不重报 facts
        self.assertEqual([row['key'] for row in batch_one['rows']],
                         ['north-epsilon', 'north-beta'])
        self.assertTrue(all(row['group'] == 'north' for row in batch_one['rows']))
        renamed = next(row for row in batch_one['rows'] if row['key'] == 'north-beta')
        self.assertEqual(renamed['revision'], 2)
        self.assertEqual(renamed['label'], '北环智慧洗消中心')
        self.assertEqual(batch_one['query']['effective'], '智慧 洗消')
        cont = batch_one['continuation']
        self.assertEqual(cont['kind'], 'next_batch')
        self.assertEqual(cont['batch'], 1)
        self.assertEqual(cont['scope_groups'], ['north'])
        self.assertEqual(cont['skipped_keys'], ['north-alpha'])
        self.assertTrue(cont['inherited_facts'])
        # 原申请盘数贯穿核算
        self.assertEqual(batch_one['business_checks']['warehouse_release']['requested_quantity'], 130)

        batch_two = self.follow('app-002', 'app-003', limit=2)
        self.assertEqual([row['key'] for row in batch_two['rows']],
                         ['north-gamma', 'north-delta'])
        self.assertEqual(batch_two['continuation']['batch'], 2)
        self.assertEqual(set(batch_two['continuation']['skipped_keys']),
                         {'north-alpha', 'north-epsilon', 'north-beta'})

        # 原片区剩余候选均产能不足 -> 宁可留空，不用已推荐/外片区站凑数
        batch_three = self.follow('app-003', 'app-004', limit=5)
        self.assertEqual(batch_three['rows'], [])
        self.assertEqual(batch_three['status'], 'insufficient_evidence')
        self.assertEqual(batch_three['filters'].get('CAPACITY_SHORT'), 1)
        self.assertEqual(batch_three['metrics']['rendered'], 0)
        self.assertEqual(set(batch_three['continuation']['skipped_keys']),
                         {'north-alpha', 'north-beta', 'north-delta',
                          'north-epsilon', 'north-gamma'})

    def test_broad_new_dictionary_definition_does_not_cross_district_scope(self):
        self.install_initial_world()
        self.original()
        self.publish_rename_update()
        batch_one = self.follow('app-001', 'app-002', limit=5)
        keys = {row['key'] for row in batch_one['rows']}
        self.assertNotIn('south-kappa', keys)
        self.assertEqual(keys, {'north-beta', 'north-epsilon', 'north-gamma', 'north-delta'})

        # 反证：若不锁定原片区，当前词典的宽释义确实会把南环诱饵召回
        with self.desk.store.transaction() as conn:
            catalog = head(conn)
            frame = RequestFrame.read(
                {'at': AT + 100, 'request': 'probe', 'query': '还有呢',
                 'follows': 'app-001', 'facts': ORIGINAL_FACTS}, self.reader)
            terms = prepare(frame, catalog, {'edition': 1, 'question': OLD_TERM})
            live = snapshot(conn, catalog, AT + 100)
            unscoped = retrieve(terms, catalog, frame, live)
        self.assertIn('south-kappa', {hit.row['key'] for hit in unscoped.hits})

    def test_followup_uses_original_counts_but_accepts_reported_override(self):
        rows = [
            station('cap-ok', 'north', '北环充足洗消站', ['北环', '洗消'], 500, ready=0),
            station('cap-low', 'north', '北环紧俏洗消台', ['北环', '洗消'], 50, ready=0),
        ]
        self.desk.stage({'batch': 'count-feed', 'rows': rows})
        self.desk.release({'batch': 'count-feed', 'expected': 0,
                           'aliases': [{'term': '北环洗消', 'target': '北环 洗消', 'priority': 5}],
                           'at': AT})
        first = self.desk.lookup({'at': AT, 'request': 'count-root', 'query': '北环洗消',
                                  'facts': ORIGINAL_FACTS, 'limit': 5}, self.reader)
        self.assertEqual([row['key'] for row in first['rows']], ['cap-ok'])

        # 不重报盘数：cap-low 按原申请 130 核算为产能不足
        inherited = self.follow('count-root', 'count-next', query='还有呢', limit=5)
        self.assertEqual(inherited['rows'], [])
        self.assertEqual(inherited['filters'].get('CAPACITY_SHORT'), 1)
        self.assertEqual(inherited['business_checks']['warehouse_release']['requested_quantity'], 130)

        # 重报更小盘数时，其余 facts 仍沿用原申请，cap-low 可进入下一批
        reported = self.follow('count-root', 'count-re-report', limit=5, facts={'needed': 40})
        self.assertEqual([row['key'] for row in reported['rows']], ['cap-low'])
        self.assertEqual(reported['business_checks']['warehouse_release']['requested_quantity'], 40)

    def test_followup_requires_verified_owner_and_chain_ownership(self):
        self.install_initial_world()
        self.original()
        anonymous = principal('reader', 'anonymous')
        with self.assertRaisesRegex(Problem, 'CONVERSATION_REQUIRES_IDENTITY'):
            self.desk.lookup({'at': AT, 'request': 'anon-next', 'query': '还有呢',
                              'follows': 'app-001', 'limit': 2}, anonymous)
        other = principal('reader', 'other-dispatcher')
        with self.assertRaisesRegex(Problem, 'UNKNOWN_PREVIOUS_REQUEST'):
            self.desk.lookup({'at': AT, 'request': 'other-next', 'query': '还有呢',
                              'follows': 'app-001', 'limit': 2}, other)

    def test_followup_replay_is_stable_and_stored_chain_survives_restart(self):
        self.install_initial_world()
        self.original()
        self.publish_rename_update()
        message = {'at': AT + 100, 'request': 'app-002', 'query': '还有呢',
                   'follows': 'app-001', 'limit': 2}
        once = self.desk.lookup(message, self.reader)
        twice = self.desk.lookup(message, self.reader)
        self.assertEqual(twice, once)
        restarted = Desk(self.path)
        after_restart = restarted.lookup(
            {'at': AT + 100, 'request': 'app-003', 'query': '还有呢',
             'follows': 'app-002', 'limit': 2}, self.reader)
        self.assertEqual([row['key'] for row in after_restart['rows']],
                         ['north-gamma', 'north-delta'])

    def test_http_followup_carries_next_batch_contract(self):
        self.install_initial_world()
        token_env = {'SERVICE_READER_TOKEN': 'reader-secret'}
        with patch.dict(os.environ, token_env):
            r0 = {'at': AT, 'request': 'http-root', 'query': OLD_TERM,
                  'facts': ORIGINAL_FACTS, 'limit': 1}
            status, answer = dispatch(self.desk, 'POST', ROUTE, r0, 'Bearer reader-secret')
            self.assertEqual(status, 200)
            self.assertEqual([row['key'] for row in answer['rows']], ['north-alpha'])
            self.publish_rename_update()
            follow = {'at': AT + 100, 'request': 'http-next', 'query': '还有呢',
                      'follows': 'http-root', 'limit': 2}
            status, answer = dispatch(self.desk, 'POST', ROUTE, follow, 'Bearer reader-secret')
            self.assertEqual(status, 200)
            self.assertEqual([row['key'] for row in answer['rows']],
                             ['north-epsilon', 'north-beta'])
            self.assertEqual(answer['continuation']['scope_groups'], ['north'])
