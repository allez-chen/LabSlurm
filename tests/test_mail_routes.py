"""Route job events in a temporary outbox. Never read live subscriptions or send mail."""
import contextlib, datetime, json, os, runpy, sqlite3, sys, tempfile, time, types, unittest
from pathlib import Path
from unittest.mock import patch

src = Path(__file__).resolve().parent / 'source'


def module(name):
    m = types.ModuleType(name)
    exec(compile((src/(name+'.py')).read_text(),name,'exec'),m.__dict__)
    return m


class Routing(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        work = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.callback(os.chdir,os.getcwd())
        os.chdir(work)
        with patch.object(Path,'read_text',return_value='{"billing_aliases":{"alt":"main"}}'):
            code = (src/'lab_billing_identity.py').read_bytes()
            ids = types.ModuleType('billing_id')
            exec(code,ids.__dict__)
        subs = module('subscriptions')
        with patch.dict(sys.modules,lab_billing_identity=ids,subscriptions=subs):
            self.web = module('lab_email')
            self.idle = module('lab_idle')
        w = self.web
        w.DB = work/'fixture.db'
        w.KEYS = work/'missing'
        w.JOB_ROUTES = work/'rules'
        self.head, self.node = w.NODES[:2]
        self.b = {'main':{self.head:dict(user='main',uid=1004)}}
        self.u = {self.head:{'main':1004},self.node:{'alt':1004,'other':1007}}
        w.identities = lambda:(self.b,self.u)
        self.now = int(time.time())
        self.rule = dict(to='main',source_uids={self.node:1004},target_uid=1004,since=self.now-300)
        w.JOB_ROUTES.write_text(json.dumps({'alt':self.rule}))
        self.source = w.identity(self.node,1004,'alt',self.b,self.u)
        self.dest = w.identity(self.head,1004,'main',self.b,self.u)
        self.assertNotEqual(self.source,self.dest)
        self.conn = sqlite3.connect(w.DB)
        stack.callback(self.conn.close)
        subs.init(self.conn)
        self.tag='LAB_OWNER=alt;LAB_TARGET=alt;LAB_MODE=pin;LAB_MPS=1;LAB_VRAM=44;LAB_AUTO=1;LAB_KEY='+'a'*32+';'
        self.uid = '931'

    def test_get_never_advances_replica_clock(self):
        owner = 'b'*64
        self.conn.execute('insert into codes values(?,?,?,?,?,?)',
                          (owner,'test@example.invalid','unused',1,self.now-601,'oom'))
        self.conn.commit()
        mark = self.conn.total_changes
        self.conn.execute('PRAGMA query_only=ON')
        r = module('subscriptions').api(self.conn,dict(owner=owner,op='get'),self.now)
        self.assertEqual(r['pending'],'')
        self.assertEqual(mark,self.conn.total_changes)

    def subscribe(self, modes, offset=400):
        self.conn.execute('insert or replace into subscriptions values(?,?,?,?)',
                          (self.dest,'test@example.invalid',modes,self.now-offset))
        self.conn.commit()

    def poll(self):
        stamp=lambda delta:datetime.datetime.fromtimestamp(self.now-delta).isoformat()
        states=['COMPLETED','FAILED','TIMEOUT','OUT_OF_MEMORY','CANCELLED']
        lines=[f'{j}|{self.uid}|u_main|{self.node}|{state}|{stamp(210)}|{stamp(90)}|sbatch --comment={self.tag}'
               for j,state in enumerate(states,1)]
        with patch.object(self.web.subprocess,'check_output',return_value='\n'.join(lines)):
            self.web.poll()

    def notify(self):
        begin=self.now-4000
        r=dict(key=[self.node,begin,1,self.uid,'u_main',[1]],ts=self.now,since=self.now-1900)
        row=(self.node,begin,self.uid,'u_main',self.tag)
        with patch.object(self.idle,'alerts',return_value={'7':r}),patch.object(self.idle,'running',return_value={'7':row}):
            self.idle.notify(self.web,self.conn)

    def out(self):
        return self.conn.execute('select owner,kind from notices').fetchall()

    def test_all_kinds_once(self):
        self.subscribe('start done error timeout oom cancel idle')
        for _ in range(2):
            self.poll()
            self.notify()
        self.assertEqual({k for k,_ in self.out()},{self.dest})
        self.assertEqual({e for _,e in self.out()},set(self.web.subscriptions.EVENTS))
        self.assertEqual(len(self.out()),11)
        self.assertEqual(self.web.identity(self.node,1004,'alt',self.b,self.u),self.source)

    def test_preferences_and_missing(self):
        self.poll()
        self.notify()
        self.assertFalse(self.out())
        self.subscribe('done')
        self.poll()
        self.notify()
        self.assertEqual(self.out(),[(self.dest,'done')])

    def test_no_replay(self):
        self.subscribe('start idle done',10)
        self.poll()
        self.notify()
        self.assertFalse(self.out())
        self.subscribe('start idle done')
        self.rule['since']=self.now-10
        self.web.JOB_ROUTES.write_text(json.dumps({'alt':self.rule}))
        self.poll()
        self.notify()
        self.assertFalse(self.out())

    def test_identity_and_unlink(self):
        w=self.web
        def route():
            return w.job_recipient('alt',self.source,self.node,'u_main',self.b,self.u,w.job_routes())[0]
        self.assertEqual(route(),self.dest)
        with patch.dict(self.u[self.node],alt=1042):
            self.assertIsNone(route())
        with patch.dict(self.u[self.head],main=2001):
            self.assertIsNone(route())
        with patch.dict(w.billing_id.ALIASES,clear=True):
            self.assertIsNone(route())
        w.JOB_ROUTES.unlink()
        self.assertEqual(route(),self.source)


class JobNames(unittest.TestCase):
    def setUp(self):
        with patch.object(sys, 'path', list(sys.path)), patch.dict(
            sys.modules, lab_email=types.ModuleType('lab_email'),
            subscriptions=types.ModuleType('subscriptions')
        ):
            self.enrich = runpy.run_path(str(src / 'sender.py'))['_job_names']
        self.ts = int(time.time())
        fmt = lambda t: datetime.datetime.fromtimestamp(t).isoformat()
        self.line = f'17|{fmt(self.ts-100)}|{fmt(self.ts)}|gpu|训练 A|seed=2'
        self.event = ['17', self.ts, 'gpu']

    def test_exact_attempt(self):
        with patch('subprocess.check_output', return_value=self.line):
            for kind in ('done', 'oom', 'cancel', 'timeout', 'error'):
                self.assertEqual(self.enrich(kind, self.event)[-1], '训练 A|seed=2')
            self.assertEqual(self.enrich('start', self.event), self.event)
            for kind, offset in [('start', 100), ('idle', 10)]:
                self.assertEqual(self.enrich(kind, ['17', self.ts-offset, 'gpu'])[-1], '训练 A|seed=2')
            self.assertEqual(self.enrich('done', ['17', self.ts, 'other']), ['17', self.ts, 'other'])

    def test_fallback_and_code(self):
        with patch('subprocess.check_output', side_effect=OSError) as query:
            self.assertEqual(self.enrich('code', '123456'), '123456')
            query.assert_not_called()
            self.assertEqual(self.enrich('done', self.event), self.event)
        with patch('subprocess.check_output', return_value=self.line + '\n' + self.line):
            self.assertEqual(self.enrich('done', self.event), self.event)

    def test_large_batch(self):
        with patch('subprocess.check_output', return_value=self.line + '测'*120):
            items = self.enrich('batch', [['done', *self.event]]*200)
        self.assertEqual(len(items), 200)
        self.assertTrue(all(row[-1].startswith('训练') for row in items))
        self.assertLess(len(json.dumps(items, ensure_ascii=False).encode()), 32768)


class MailWindow(unittest.TestCase):
    def test_batch_three_minutes_after_last_notice(self):
        sub = module('subscriptions')
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        sub.init(db)
        db.execute("INSERT INTO subscriptions VALUES('1','test@example.org','done',0)")
        for j, ts in [(1,100000),(2,100060)]:
            db.execute("INSERT INTO notices(ticket,owner,kind,data,created) VALUES(?, '1', 'done', ?, ?)",
                       (str(j), json.dumps([j,ts,'gpua']),ts))
        sent = []
        for now in (100239,100240,100260):
            sub.deliver(db,lambda *args: sent.append(args),now)
            self.assertEqual(len(sent),int(now >= 100240))
        self.assertEqual(sent[0][2], 'batch')
        self.assertEqual(len(sent[0][-1]), 2)
