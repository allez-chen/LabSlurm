import ast, math, time, tempfile, unittest, sys, json
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace
src=Path(__file__).resolve().parent/'source'
sys.path.insert(0,str(src))
import lab_plan as plan
import lab_auto as auto
from lab_auto import signature
def legacy_blocked(g):return g.get('legacy',False)
WINDOW=300
MAX_AGE=25
WARMUP=120
for item in ast.parse((src/'lab-dispatch-feed.py').read_text()).body:
    if isinstance(item,ast.FunctionDef) and item.name in ('card','admission','qualify','summarize','reading','external_mode'):
        exec(compile(ast.Module(body=[item],type_ignores=[]),'feed','exec'))

class Test(unittest.TestCase):
    def sample(self,procs,ids=('5','6'),**opts):
        gpu=dict(slurm_idx=0,slurm_pids=[dict(job_id=j,pid=1,type=t) for j,t in procs],
                 mem_total_mib=32000,mem_used_mib=3000,power_w=70,power_limit_w=300,util_gpu=35)
        slot=dict(used_shards=len(ids),user_jobs=[dict(id=j) for j in ids],**opts)
        return card(gpu,slot,False)[3]
    def test_modes(self):
        self.assertEqual(self.sample([('5','C'),('6','M+C')]),3)
        self.assertEqual(self.sample([('5','M+C'),('5','M+C+G'),('6','C+G')]),3)
        self.assertEqual(self.sample([('5','M+C'),('6','M+C+G')]),1)
        self.assertEqual(self.sample([('5','C'),('6','C+G')]),2)
        self.assertEqual(self.sample([],()),0)
    def test_unverified(self):
        self.assertEqual(self.sample([('5','C'),('5','M+C')],('5',)),-1)
        self.assertEqual(self.sample([('5','C')]),-1)
        self.assertEqual(self.sample([('5','M+C'),('6','??')]),-1)
        self.assertEqual(self.sample([('5','C'),('6','M+C')],exclusive=True),-1)
        self.assertEqual(self.sample([('5','C'),('6','M+C')],hold_jids=[3]),-1)
    def test_foreign_headroom(self):
        g = dict(slurm_idx=0, slurm_pids=[], mem_total_mib=97887, mem_used_mib=700,
                 power_w=10, power_limit_w=300, util_gpu=0)
        self.assertEqual(external_mode(g), -1)
        g['legacy_pids'] = []
        self.assertEqual(external_mode(g), 0)
        g['legacy_pids'] = [dict(pid=1)]
        self.assertEqual(external_mode(g), 1)
        self.assertEqual(card(g, {}, False)[3], -1)
        g.update(mem_free_mib=96549, verified_idle_context=True)
        self.assertEqual(external_mode(g), 2)
        self.assertEqual(card(g, {}, False)[4], 96549)
        g['legacy_pids'].append(dict(pid=2))
        self.assertEqual(external_mode(g), 1)

    def test_mixed_load(self):
        g=dict(slurm_idx=0,uuid="x",util_gpu=50,mem_total_mib=32000,mem_used_mib=6000)
        d=dict(gpus=[g],host_metrics=dict(cpu_pct=42, interval_s=15),mem_avail_gib=110,mem_total_gib=120)
        r=(0,4,2,3,26000,80,300,50,33,60,50)
        old={}
        for i in range(21):
            t=i*15
            d['host_metrics']['sampled_at']=t
            rows,old=qualify(d,[r],t,t,old,(1024,8,{}))
            self.assertEqual(next(iter(old.values()))['status'],2 if i<8 else 1)
            self.assertEqual(rows[0][-1],int(i==20))
        self.assertEqual(admission([[i*15,10,80,70,30] for i in range(21)])[0],4)
    def test_time_weighted_mixed_threshold(self):
        row = (0, 4, 2, 1, 26000, 80, 300, 35, 33, 60, 50)
        g = dict(slurm_idx=0, uuid='x', mem_total_mib=32000, mem_used_mib=6000)
        d = dict(gpus=[g], host_metrics=dict(cpu_pct=42, interval_s=15),
                 mem_avail_gib=110, mem_total_gib=120)
        for value, expected in ((50, 50), (50.01, 51), (79, 79)):
            old = {}
            g['util_gpu'] = value
            for t in range(0, 121, 15):
                d['host_metrics']['sampled_at'] = t
                _, old = qualify(d, [row], t, t, old, (1024, 8, {}))
                slot = next(iter(old.values()))
                self.assertEqual(slot['mixed_gpu'], -1 if t < 120 else expected)
            self.assertEqual(slot['status'], 1)

    def test_pending_homogeneous_preference_expires(self):
        import lab_pending
        a, b = 'gpua', 'gpub'
        item = dict(prefer='', wait=0, widths={a:3,b:3}, unit=4, whole=False, mps=True)
        job = dict(priority=5, start=100, width=3, nodes=[a,b])
        def fit(node, *args):
            return plan.MIXED_FIT if node == a else 1
        self.assertEqual(lab_pending.next_spec(job,item,219,{},set(),{},fit),
                         ['Partition='+plan.PART[b]])
        self.assertIsNone(lab_pending.next_spec(job,item,220,{},set(),{},fit))
        self.assertIsNone(lab_pending.next_spec(job,item,110,{},{b},{},fit))

    def test_fit(self):
        with tempfile.TemporaryDirectory() as root,patch.object(plan,'STATE',Path(root)):
            def fit(mode,default=1,load=1,mps=True,avg=20,external=0,free=26000):
                (Path(root)/'gpua.slots').write_text(f'v1 101 100 1\n0 2 2 {mode} {free} 100 300 20 32 100 20 0 10 15 32000 0 0 1 {load} 128000 89000 0 {default} {avg} {external}\n')
                return plan.read_fit('gpua',2,4,mps,102)
            self.assertEqual(fit(1),1)
            self.assertEqual(fit(2),plan.MIXED_FIT)
            self.assertEqual(fit(1,mps=False),plan.MIXED_FIT)
            self.assertEqual(fit(3),plan.MIXED_FIT)
            self.assertEqual(fit(2,default=0),0)
            self.assertEqual(fit(3,load=2),0)
            self.assertEqual(fit(3,load=4),0)
            self.assertEqual(fit(-1),0)
            self.assertEqual(fit(2,avg=50),plan.MIXED_FIT)
            self.assertEqual(fit(2,avg=51),0)
            self.assertEqual(fit(1,mps=False,avg=51),0)
            self.assertEqual(fit(3,avg=51),0)
            self.assertEqual(fit(2,avg='',external=''),0)
            self.assertEqual(fit(1,external=''),0)
            self.assertEqual(fit(1,free=4096),1)
            self.assertEqual(fit(1,external=1,free=4096),0)
            self.assertEqual(fit(1,external=2,free=10240),1)
            self.assertEqual(fit(1,avg=79),1)
            self.assertEqual(fit(2,mps=False,avg=79),1)
    def test_widen(self):
        a,b='gpua','gpub'
        q=dict(prefer='',wait=0,widths={a:3,b:3},unit=4,whole=False,mps=True)
        f=lambda site,*rest: plan.MIXED_FIT if site==a else 1
        self.assertEqual(plan.first_pass([a,b],q,100,f),[b])
        self.assertEqual(plan.first_pass([a],q,100,f),[a])
        self.assertEqual(plan.select(q,100,1,current=3,fit=f),([a,b],3))
        q['widths'][b]=5
        self.assertEqual(plan.select(q,100,1,current=3,fit=f,pressure={b:1}),([b],5))
        self.assertEqual(plan.select(q,100,1,current=3,fit=f,disabled={b}),([a],3))
        q.update(prefer=a,wait=120)
        self.assertEqual(plan.select(q,100,1,current=3,fit=f),([a],3))
if __name__=='__main__':unittest.main()


class SmartRoutes(unittest.TestCase):
    def test_finish_choice_releases_and_respects_preference(self):
        a,b='gpua','gpub'
        item=dict(prefer='',wait=0,widths={a:3,b:3},unit=4,whole=False,mps=True)
        estimates={a:dict(source='exact',grade='high',seconds=500),
                   b:dict(source='repeat',grade='medium',seconds=1050)}
        def choice(elapsed,targets=(a,b)):
            return plan.select(item,3000,elapsed,estimates=estimates,
                               fit=lambda n,*args: 2 if n in targets else 0)[0]
        self.assertEqual(choice(119),[a])
        self.assertEqual(choice(120),[a,b])
        self.assertEqual(choice(90,(b,)),[a,b])
        item.update(prefer=b,wait=100)
        self.assertEqual(choice(99),[b])
        self.assertEqual(choice(100),[a,b])
        item.update(prefer='',wait=0)
        estimates[b]['source']='family'
        self.assertEqual(choice(0),[a,b])

    def test_pair_specific_fit(self):
        import lab_pending
        with tempfile.TemporaryDirectory() as d,patch.object(plan,'STATE',Path(d)),patch.object(lab_pending,'ROOT',Path(d)):
            p=Path(d)/'eff-42.gpua'
            key='f'*32
            item=dict(mps=True,widths={'gpua':2},profile=key)
            job=dict(id='42',start=100,tag=';LAB_AUTO=1;LAB_KEY='+key+';')
            p.write_text('190 100 '+key+' 876:2:30 0:0:0 0:0:0 0:0:0\n')
            pairs=lab_pending.pair_signals(job,item,200,{p})['gpua']
            self.assertFalse(lab_pending.pair_signals(job,item,221,{p}))
            self.assertFalse(lab_pending.pair_signals(dict(job,start=98),item,200,{p}))
            (Path(d)/'gpua.slots').write_text('v1 199 191 1\n0 2 1 1 24000 110 300 100 876 110 97 0 2 20 32000 0 0 1 7 80000 70000 10000 1 97 0\n')
            check=plan.tick_fit()
            self.assertEqual(check('gpua',2,4,True,200,pairs=pairs),.5)
            self.assertEqual(check('gpua',2,4,True,200,pairs=((0,888),)),0)
            self.assertEqual(check('gpua',2,4,True,200),0)

    def test_wait_estimates_cannot_shrink_without_reliable_release(self):
        import lab_pending
        item = dict(mps=True,whole=False,prefer='',wait=0,widths={'gpua':3,'gpub':3},unit=4)
        history={n:dict(source='exact',grade='high',seconds=s)
                 for n,s in [('gpua',500),('gpub',700)]}
        cards={('gpua',i):dict(ready=[5000]*8,reliable=True)
               for i in range(plan.NODE_GPUS['gpua'])}
        def choice():
            est=lab_pending.finish_estimates(item,history,cards,3000)
            return plan.select(item,3000,30,estimates=est,
                               fit=lambda n,*args: 0 if n=='gpua' else 3)[0]
        self.assertEqual(choice(),['gpub'])
        cards['gpua',0]['reliable']=False
        self.assertEqual(choice(),['gpua','gpub'])
        self.assertNotIn('wait_seconds',history['gpua'])
        self.assertIsNone(lab_pending.next_spec(
            dict(priority=1,start=2950,tag='a;LAB_MODE=pin;'),item,3000,{},set(),history))
