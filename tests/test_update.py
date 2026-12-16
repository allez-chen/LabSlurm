"""All scheduler and ACL operations are synthetic."""
import contextlib, io, sys, unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent/'source'))
import lab_edit as edit
import lab_update as u


class Edit(unittest.TestCase):
    def setUp(self):
        self.key=b'test'
        self.sig='a'*64
        self.tag=('LAB_OWNER=alice;LAB_TARGET=alice;LAB_MODE=pin;LAB_MPS=1;LAB_VRAM=12;'
                  'LAB_AUTO=1;LAB_KEY='+'a'*32+';LAB_RAM=E2;')
        self.row=dict(id='55',uid='931',account='u_alice',cpus='2',mem='4096M',limit='7-00:00:00',
                      parts=u.plan.PART['gpua'],reqnodes='gpua',tag=self.tag,submitted='2026-01-01T01:02:03',
                      qos='q_alice',priority='23',gres='gres/shard:3',nice='0',state='PD',admin='(null)',
                      extra=u.lab_cpu.tag(self.key,'u_alice','a'*32,'b'*32,2,True))
        self.targets={n:dict(uid=1300,user='alice') for n in ('gpua','gpub')}
        self.body=dict(primary_user='alice',targets={'gpua':self.targets['gpua']},
                       cmd=[edit.POOL,'--local-first','--','env','LAB_MPS_MEM_LIMIT=12G',
                            'LAB_ACL_LAYOUT=2',edit.MPS,'python','train.py','--','abc'])
        ctx=contextlib.ExitStack()
        self.addCleanup(ctx.close)
        ctx.enter_context(patch.object(u.identity,'dispatch_owner',return_value='alice',create=True))
        ctx.enter_context(patch.object(u.identity,'accounts',return_value=('u_alice',),create=True))
        ctx.enter_context(patch.object(u,'candidates',side_effect=lambda b,n,*_:n))
        ctx.enter_context(patch.object(u.lab_auto,'load_index',return_value={}))

    def plan(self, *args):
        return u.resource_plan(self.row,edit.parse(['55',*args]),self.body,self.sig,{},self.targets,self.key)[0]

    def test_combined(self):
        r=self.plan('--vram','16','--cpus','4','--mem','12G','--time','2-00:00:00','--auto')
        self.assertEqual((r['gres'],r['cpus'],r['mem'],r['limit']),('gres/shard:4','4','12288M','2880'))
        self.assertEqual(r['reqnodes'],'')
        self.assertEqual(r['submitted'],self.row['submitted'])
        self.assertIn('LAB_RAM=E1;',r['tag'])
        self.assertNotIn('train.py',r['admin'])
        edit.apply_edit(self.body,r['admin'],'55','gpub',self.key,self.sig)
        self.assertFalse(self.body['cpu_auto'])
        self.assertIn('LAB_MPS_MEM_LIMIT=16G',self.body['cmd'])
        self.assertEqual(self.body['cmd'][-4:],['python','train.py','--','abc'])

    def test_preferences(self):
        row=self.plan('--prefer','gpub','--prefer-wait','10m')
        self.assertEqual(row['parts'],u.plan.PART['gpub'])
        self.assertEqual(row['reqnodes'],'')
        self.assertIn('Gres=shard:3',u.spec(row))
        self.assertEqual(self.plan('--strict','gpub')['reqnodes'],'gpub')
        self.assertEqual(self.plan('--mem','auto')['mem'],'4096M')

    def test_reject_changed_identity_and_wrong_job(self):
        token=self.plan('--time','01:00:00')['admin']
        for j,n,key,sig in [('54','gpua',self.key,self.sig),('55','gpub',self.key,self.sig),
                            ('55','gpua',b'bad',self.sig),('55','gpua',self.key,'b'*64)]:
            with self.assertRaises(edit.Refused):
                edit.apply_edit(self.body,token,j,n,key,sig)
        self.assertEqual(self.body['cmd'][-1],'abc')

    def test_reject_nonpending_foreign_and_loan(self):
        for row in [dict(self.row,state='R'),dict(self.row,uid='1009'),
                    dict(self.row,priority='0'),dict(self.row,account='u_eve')]:
            text='|'.join(row[k] for k in u.FIELDS)
            with patch.object(u,'run',return_value=text),self.assertRaises(edit.Refused):
                u.snapshot('55','alice')
        with patch.object(u,'run',return_value='|'.join(self.row[k] for k in u.FIELDS)),self.assertRaises(edit.Refused):
            u.snapshot('55','eve')

    def test_validation(self):
        for args in [['--vram','0'],['--mem','1G,TimeLimit=3'],['--time','7-01:00:00'],
                     ['--cpus','999'],['--strict','gpuc']]:
            with self.assertRaises(edit.Refused):
                self.plan(*args)
        with patch.object(u,'candidates',return_value=[]),self.assertRaises(edit.Refused):
            self.plan('--auto')
        with contextlib.redirect_stderr(io.StringIO()),self.assertRaises(SystemExit):
            edit.parse(['55','--command','foo'])

    def test_readback_rollback_and_race(self):
        after=self.plan('--mem','6G')
        with patch.object(u,'snapshot',return_value=dict(self.row,mem='2048M')),patch.object(u,'run') as rpc:
            with self.assertRaises(edit.Refused):
                u.transact('alice',self.row,after,{})
            rpc.assert_not_called()
        partial=dict(self.row,mem='6144M')
        with patch.object(u,'snapshot',side_effect=[self.row,partial,partial,self.row]),patch.object(u,'run') as rpc:
            audit={}
            with self.assertRaises(edit.Refused):
                u.transact('alice',self.row,after,audit)
            self.assertTrue(audit['rolled_back'])
            self.assertEqual(rpc.call_count,2)
            self.assertIn('MinMemoryNode=4096',rpc.call_args.args)
        with patch.object(u,'snapshot',side_effect=[self.row,after]),patch.object(u,'run') as rpc:
            u.transact('alice',self.row,after,{})
            self.assertEqual(rpc.call_count,1)

    def test_wait_credit_is_bounded_and_noncompounding(self):
        self.assertEqual(edit.age_credit(100, 100, 999),0)
        self.assertEqual(edit.age_credit(0, 700, 900),0)
        self.assertEqual(edit.age_credit(100, 705, 705),2)
        self.assertEqual(edit.age_credit(100, 705, 4000000),0)
        self.assertEqual(edit.age_credit(100, 900000, 900000),2000)
        self.row.update(accrue=100,site=0)
        r=self.plan('--strict','gpub')
        self.assertEqual(edit.decode(self.key,r['admin'],'55')['plan']['age_anchor'],100)
        self.assertEqual(r['site'],2000)

    def test_denied_target_does_not_change_live_job(self):
        with patch.object(u,'candidates',side_effect=lambda b,n,*args:[i for i in n if i!='gpub']):
            with self.assertRaises(edit.Refused):
                self.plan('--strict','gpub')
            self.assertEqual(self.plan('--auto')['parts'],u.plan.PART['gpua'])

    def test_skips_unchanged_fields_and_never_cancels(self):
        after=self.plan('--time','00:15:00')
        with patch.object(u,'snapshot',side_effect=[self.row,after]),patch.object(u,'run') as run:
            u.transact('alice',self.row,after,{})
            args=run.call_args.args
            self.assertIn('Gres=shard:3',args)
            self.assertIn('TimeLimit=15',args)
            self.assertFalse(any(a.startswith('Partition=') for a in args))
            self.assertNotIn('scancel',args)

    def test_refusal_reaches_broker_without_traceback(self):
        logs=[]
        for exc in (edit.Refused('No unique pending job'), ValueError('private')):
            stderr=io.StringIO()
            with patch.object(edit,'lock',return_value=contextlib.nullcontext()), patch.object(
                u,'snapshot',side_effect=exc
            ),contextlib.redirect_stderr(stderr):
                rc=u.handle('gpua','alice',1200,'alice','["55","--mem","6G"]',
                            lambda a,r,c:logs.append((r,c)))
            self.assertEqual(rc,1)
            self.assertIn('[lab-update]',stderr.getvalue())
            self.assertNotIn('private',stderr.getvalue())
            self.assertEqual(logs[-1],('refused',1))
