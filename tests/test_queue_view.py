"""Offline queue, status, and per-user preference regressions for the deployed dashboard."""

import ast
import contextlib
import html
import io
from pathlib import Path
import re
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, quote, urlencode, urlparse

BASE = Path(__file__).resolve().parent
sys.path[:0] = [str(BASE / 'source')]
import lab_job_events as events
import lab_queue_view as views
import lab_web_policy as web_policy

NOW = 1_797_280_000
A, B = 'gpua', 'gpub'


def job(number, state='R', user='ada', priority=1, submitted='2023-12-15T00:01:00', **overrides):
    item = dict(
        id=str(number),
        user=user,
        name='training',
        state=state,
        priority=priority,
        submitted=submitted,
        node=A,
        time='00:00:10',
        partition='gpu-all',
        tres='gres/shard=2',
    )
    return dict(item, **overrides)


def result(number, age, state='COMPLETED', owner='ada'):
    end = NOW - age
    return dict(
        j=str(number),
        st=state,
        owner=owner,
        node=A,
        sub=end - 80,
        start=end - 70,
        end=end,
        prior=0,
        elapsed=70,
        exit='0:0',
        machine=False,
        cancel='',
        reason='None',
        failed='None',
        restart=0,
    )


def snapshot(rows):
    return dict(error=False, rows={row['j']: row for row in rows}, events={}, ledger={})


def ended_ids(body):
    return re.findall(r'<td class="mono num">#([0-9]+)</td>', body)


def label(name, *unused):
    return name


class Queue(unittest.TestCase):
    def setUp(self):
        block = patch.object(events, 'gpu_retries', return_value={})
        block.start()
        self.addCleanup(block.stop)

    def test_estimate_scope_freshness_and_rounding(self):
        entry = dict(start=NOW-100, node=A, eta=NOW+3782, capped=False, low_confidence=False)
        with tempfile.TemporaryDirectory() as folder, patch.object(views, 'FORECAST_FILE', Path(folder)/'forecast'):
            self.assertEqual(views.forecasts(NOW), {})
            views.FORECAST_FILE.write_text(views.json.dumps(dict(ts=NOW, jobs={'1': entry})))
            self.assertEqual(views.forecasts(NOW+61), {})
            self.assertEqual(views.forecasts(NOW-1), {})
            data = views.forecasts(NOW)
            show = lambda: views.remaining(job(1), NOW-100, NOW, data)
            self.assertIn('1 小时 3 分钟', show())
            self.assertNotIn('高偏差', show())
            data['1'].update(low_confidence=True, eta=NOW+15)
            self.assertIn('不足 1 分钟', show())
            self.assertIn('高偏差', show())
            for method,weak,label in [('progress',False,''), ('progress',True,'中偏差'),
                                      ('pool',True,'高偏差'), ('exact',False,'')]:
                data['1'] = dict(entry, method=method, has_progress=True, low_confidence=weak)
                if label:
                    self.assertIn(label, show())
                else:
                    self.assertNotIn('偏差', show())
            data['1'] = dict(entry, paused=True)
            self.assertIn('进度已暂停更新', show())
            self.assertNotIn('小时', show())
            data['1']['start'] -= 1
            self.assertIn('暂无估计', show())
            for bad in [dict(start=NOW-200), dict(node=B), dict(eta=NOW), dict(capped=True)]:
                data['1'] = dict(entry, **bad)
                self.assertIn('暂无估计', show())

    def test_sections(self):
        codes = ['ST','S','R','PD','CF','CG','UNKNOWN']
        rows = {}
        for code in codes:
            rows.setdefault(views.section(code), []).append('<tr></tr>')
        html = views.panels(rows)
        self.assertEqual(html.count('<thead>'), 6)
        self.assertLess(html.index('queue-paused'), html.index('queue-running'))
        self.assertNotIn('queue-paused', views.panels({'pending': ['<tr></tr>']}))

    def test_active_order_no_truncation(self):
        running = [job(i) for i in range(63, 2, -1)]
        rows = running + [
            job(70, 'PD'),
            job(80, 'CF'),
            job(90, 'CG'),
            job(99, 'S'),
            job(103, 'ST'),
            job(104, 'PD', system_hold=True, name='legacy-gpu-hold-104'),
        ]
        ordered, positions = views.queue(rows, set())
        self.assertEqual(
            [j['id'] for j in ordered],
            ['103', '99', '90'] + [str(j) for j in range(3, 64)] + ['80', '70'],
        )
        self.assertEqual(positions, {'70': 1})
        self.assertEqual(rows[0]['id'], '63')

    def test_tie_breakers_global_rank_before_filtering(self):
        rows = [
            job(88, 'PD', user='beta', priority=9),
            job(110, 'PD', priority=5),
            job(20, 'PD', user='node-login', priority=5),
            job(91, 'PD', user='beta', priority=5, submitted='2023-12-15T00:00:01'),
            job(50, 'PD', user='beta', priority=2),
            job(55, 'R'),
            job(9, 'PD', system_hold=True, name='legacy-gpu-hold-9', priority=100),
        ]
        owned, ranks = views.queue(rows, {'ada', 'node-login'})
        self.assertEqual([j['id'] for j in owned], ['55', '20', '110'])
        self.assertEqual(ranks, {'88': 1, '91': 2, '20': 3, '110': 4, '50': 5})
        self.assertIn('第 3 位', views.position(owned[1], ranks))
        self.assertIn('共 5 个', views.position(owned[2], ranks))
        self.assertIn('第 3 位', views.summary(owned, ranks))
        self.assertIn('第 4 位', views.summary([owned[2]], ranks))
        self.assertEqual(views.position(owned[0], ranks), '')
        self.assertEqual(views.summary(owned[:1], ranks), '')

    def test_recent_public_limit_uses_finished_time_not_personal_ttl(self):
        rows = [
            result(i, 90000 + i, ('FAILED', 'CANCELLED', 'COMPLETED')[i % 3]) for i in range(30, 0, -1)
        ]
        rows += [result(57, 0), result(58, 0), result(59, -20), result(60, 0, 'PENDING')]
        body = events.recent(snapshot(rows), [job(1)], label, set(), NOW, limit=views.RECENT_LIMIT)
        self.assertEqual(ended_ids(body), ['58', '57'] + list(map(str, range(2, 10))))
        self.assertIn('最近 10 条', body)
        self.assertEqual(ended_ids(events.recent(snapshot([]), [], label, set(), NOW, limit=10)), [])

    def test_recent_private_boundaries_no_public_count_cap(self):
        rows = [result(j, 100) for j in range(25, 51)]
        for i, (st, seconds) in enumerate(
            (('COMPLETED', 300), ('CANCELLED', 1800), ('FAILED', 86400), ('OUT_OF_MEMORY', 86400))
        ):
            rows.extend([result(i * 2 + 1, seconds - 1, st), result(i * 2 + 2, seconds, st)])
        rows.append(result(70, 20, owner='beta'))
        ids = ended_ids(events.recent(snapshot(rows), [], label, {'ada'}, NOW))
        self.assertEqual(ids, list(map(str, range(50, 24, -1))) + ['1', '3', '7', '5'])


class Preferences(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.object(views, 'ROOT', self.root / 'primary'))
        stack.enter_context(patch.object(events, 'gpu_retries', return_value={}))
        self.binding = {
            'ada': {
                A: dict(user='ada', uid=1010, gid=1011),
                B: dict(user='node-login', uid=1022, gid=1023),
            },
            'beta': {A: dict(user='beta', uid=1013, gid=1014)},
        }
        self.api = dict(NODES=[A, B], load_bindings=lambda: dict(users=self.binding))
        self.first = dict(
            primary_user='ada',
            login_user='ada',
            login_node=A,
            uid=1010,
            gid=1011,
            csrf='token-alpha',
            is_personal=True,
        )
        self.second = dict(
            self.first, login_user='node-login', login_node=B, uid=1022, gid=1023, csrf='fresh-token'
        )
        self.other = dict(
            self.first, primary_user='beta', login_user='beta', uid=1013, gid=1014, csrf='other-token'
        )
        self.form = dict(view='all', page='/jobs', csrf=self.first['csrf'])

    def test_cluster_default_guest_personal_and_admin(self):
        for s in (None, {}, dict(self.first, is_personal=False)):
            self.assertFalse(views.mine(s, {}, self.api))
            self.assertNotIn('method="post"', views.switch('/', s, '', False, label))
        self.assertFalse(views.mine(self.first, {}, self.api))
        self.assertFalse(views.ROOT.exists())

    def test_cross_login_and_new_unified_uid(self):
        self.assertEqual(views.save(self.first, dict(self.form, view='mine'), self.api), 200)
        self.assertTrue(views.mine(self.second, {}, self.api))
        self.assertFalse(views.mine(self.other, {}, self.api))
        self.binding['ada'][B].update(uid=10013, gid=10013)
        unified = dict(self.second, uid=10013, gid=10013)
        self.assertTrue(views.mine(unified, {}, self.api))
        self.assertEqual(
            views.save(self.second, dict(self.form, csrf=self.second['csrf']), self.api), 403
        )
        saved = (views.ROOT / 'views.json').read_text()
        for text in ('ada', 'node-login', 'token-alpha', 'fresh-token'):
            self.assertNotIn('"' + text + '"', saved)
        self.assertFalse((views.ROOT / 'views.json').stat().st_mode & 0o077)

    def test_deep_links_are_read_only(self):
        views.save(self.first, dict(self.form, view='mine'), self.api)
        self.assertFalse(views.mine(self.first, {'user': ['beta']}, self.api))
        self.assertFalse(views.mine(self.first, {'mine': ['0']}, self.api))
        self.assertTrue(views.mine(self.first, {}, self.api))
        views.save(self.first, self.form, self.api)
        previous = views.snapshot()
        self.assertTrue(views.mine(self.first, {'mine': ['1']}, self.api))
        self.assertFalse(views.mine(self.first, {'user': ['beta']}, self.api))
        self.assertFalse(views.mine(self.first, {}, self.api))
        self.assertEqual(previous, views.snapshot())

    def test_bad_csrf_scope_and_redirect(self):
        for session in (
            None,
            self.other,
            self.second,
            dict(self.first, is_personal=False),
            dict(self.first, uid=1001),
            dict(self.first, gid=2000),
        ):
            self.assertEqual(views.save(session, self.form, self.api), 403)
        for token in ('', 'invalid', '其他'):
            self.assertEqual(views.save(self.first, dict(self.form, csrf=token), self.api), 403)
        for kwargs in (dict(page='//external.test'), dict(page='/register'), dict(view='other')):
            self.assertEqual(views.save(self.first, dict(self.form, **kwargs), self.api), 400)
        self.assertFalse(views.ROOT.exists())

    def test_ha_both_directions_and_out_of_order(self):
        views.save(self.first, self.form, self.api)
        primary = views.snapshot()
        with patch.object(views, 'ROOT', self.root / 'standby'):
            views.sync(primary)
            self.assertFalse(views.mine(self.second, {}, self.api))
            views.save(self.second, dict(page='/', csrf=self.second['csrf'], view='mine'), self.api)
            standby = views.snapshot()
            views.sync(primary)
            self.assertEqual(standby, views.snapshot())
        views.sync(standby)
        self.assertTrue(views.mine(self.first, {}, self.api))
        self.assertEqual(standby, views.snapshot())
        for value in (
            None,
            {},
            [],
            {'bad': [1, 'mine']},
            {'2' * 64: [True, 'all']},
            {'1' * 64: [10**22, 'all']},
            {'1' * 64: [1, 'user=beta']},
        ):
            views.sync(value)
        self.assertEqual(standby, views.snapshot())

    def renderers(self, branch, session):
        # Compile only the actual render and HTTP methods. No imports of live
        # server startup code, system settings, data collectors or email.
        tree = ast.parse((BASE / branch / 'server.py').read_text())
        functions = [
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef)
            and node.name in {'render_jobs_page', 'render_dashboard', 'format_drain_reason'}
        ]
        handler = next(c for c in tree.body if isinstance(c, ast.ClassDef) and c.name == 'Handler')
        functions.extend(
            m
            for m in handler.body
            if isinstance(m, ast.FunctionDef) and m.name in ('do_GET', 'do_POST', '_read_post_form')
        )
        jobs = [job(i) for i in range(1, 26)] + [
            job(100, 'PD', user='beta', priority=80),
            job(101, 'PD', priority=25),
        ]
        snap = snapshot([result(i, 800) for i in range(301, 333)] + [result(400, 3, 'FAILED')])
        module = dict(
            self.api,
            re=re,
            html=html,
            quote=quote,
            urlparse=urlparse,
            parse_qs=parse_qs,
            time=SimpleNamespace(time=lambda: NOW),
            je=events,
            views=views,
            web_policy=web_policy,
            expand_user_aliases=lambda u: (u, {u}, set()),
            lab_profile=SimpleNamespace(Labels=lambda _: label),
            VALID_USER_RE=re.compile(r'^[\w-]+$'),
            storage_view=SimpleNamespace(
                reports=lambda _: {}, node_note=lambda *_: '', job_note=lambda *_: ''
            ),
            lab_idle=SimpleNamespace(alerts=lambda: {}, badge=lambda *_: ''),
            lab_notice_jobs=SimpleNamespace(snapshot=lambda _: snap),
            render_nav=lambda *a, **k: '',
            COMMON_CSS='',
            COMMON_JS='',
            NODE_LABELS={},
            render_host_metrics=lambda *_: '',
            HOST_METRICS_CSS='',
            TABLE_SCROLL_JS='',
            lab_email=SimpleNamespace(ROUTE='/account/email'),
            get_web_session=lambda *a, **k: session,
            ALLOWED_WEB_HOSTS={'test.invalid'},
            collect_status=lambda: dict(jobs=jobs, nodes={}, slurm_nodes={}, timestamp=NOW),
        )
        exec(compile(ast.Module(body=functions, type_ignores=[]), branch, 'exec'), module)
        return module

    def request(self, module, url, form=None, origin='http://test.invalid'):
        raw = urlencode(form or {}).encode()
        result = SimpleNamespace()

        def send(code, data, *_):
            result.status = code
            result.body = data.decode()

        h = SimpleNamespace(
            path=url,
            headers={'Content-Length': str(len(raw)), 'Origin': origin},
            rfile=io.BytesIO(raw),
            client_address=('127.0.0.1', 0),
            _send=send,
            _redirect_post=lambda path: send(303, path.encode()),
            _redirect_login=lambda *a, **k: send(302, b'login'),
        )
        h._read_post_form = lambda: module['_read_post_form'](h)
        module['do_GET' if form is None else 'do_POST'](h)
        return result

    def test_web_routes_and_switches(self):
        for branch in ('source',):
            with self.subTest(branch=branch), patch.object(views, 'ROOT', self.root / branch):
                module = self.renderers(branch, self.first)
                post = '/account/queue-view'
                self.assertIn(
                    'class="seg-btn active" name="view" type="submit" value="all">全集群视图',
                    self.request(module, '/').body,
                )
                initial = self.request(module, '/jobs').body
                self.assertIn(
                    'class="seg-btn active" name="view" type="submit" value="all">全集群队列', initial
                )
                self.assertEqual(len(ended_ids(initial)), 10)
                running = initial.split('id="queue-running">')[1].split('</section>')[0]
                pending = initial.split('id="queue-pending">')[1].split('</section>')[0]
                self.assertIn('预计剩余时间', running)
                self.assertNotIn('排队', running)
                self.assertIn('累计排队', pending)
                self.assertNotIn('预计剩余时间', pending)
                self.assertEqual(running.count('id="job-'), 25)
                self.assertEqual(pending.count('id="job-'), 2)
                self.assertFalse(views.snapshot())
                self.request(module, post, dict(self.form, page='/', view='mine'))
                personal = self.request(module, '/jobs').body
                self.assertEqual(len(re.findall('<tr id="job-', personal)), 26)
                self.assertIn('全队列第 2 位 / 共 2 个', personal)
                self.assertEqual(ended_ids(personal), ['400'] + list(map(str, range(332, 323, -1))))
                self.assertIn('最近 10 条', personal)
                self.assertNotIn('失败显示 24 小时', personal)
                self.assertIn('排队第 2 位', self.request(module, '/').body)
                self.assertEqual(
                    self.request(module, post, self.form, 'http://other.invalid').status, 403
                )
                self.assertEqual(self.request(module, post, dict(self.form, csrf='bad')).status, 403)
                reply = self.request(module, post, dict(self.form, page='/'))
                self.assertEqual((reply.status, reply.body), (303, '/'))
                public = self.request(module, '/jobs').body
                self.assertEqual(len(re.findall('<tr id="job-', public)), 27)
                self.assertEqual(len(ended_ids(public)), 10)
                self.assertNotIn('全队列第', public)
                self.assertIn('value="all">全集群视图', self.request(module, '/').body)
                other = self.request(module, '/jobs?user=beta').body
                self.assertEqual(ended_ids(other), [])
                self.assertIn('id="job-100"', other)
                self.assertNotIn('id="job-101"', other)
                self.assertEqual(len(ended_ids(self.request(module, '/jobs').body)), 10)
                self.request(module, post, dict(self.form, view='mine'))
                self.assertIn('排队第 2 位', self.request(module, '/').body)
                guest = self.renderers(branch, None)
                self.assertEqual(self.request(guest, '/jobs?mine=1').status, 302)
                self.assertEqual(len(ended_ids(self.request(guest, '/jobs').body)), 10)


if __name__ == '__main__':
    unittest.main()
