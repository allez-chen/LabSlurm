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
        for gpu,expected in ((80,1),(89.99,1),(90,4),(97.99,4),(98,4),(100,4)):
            self.assertEqual(admission([[i*15,10,gpu,70,30] for i in range(21)])[0],expected)
        self.assertEqual(admission([[i*15,80,85,70,30] for i in range(21)])[0],3)

    def test_all_occupancies_use_raw_mean_and_keep_mixed_ceiling(self):
        for n in (1,2,3,4):
            for value,status,expected in [(50.01,1,51),(85,1,85),(89.99,1,90),(90,4,90),
                                          (95,4,95),(97.99,4,97),(98,4,98),(100,4,100)]:
                g=dict(slurm_idx=0,uuid='x',util_gpu=value,mem_total_mib=32000,mem_used_mib=6000)
                d=dict(gpus=[g],host_metrics=dict(cpu_pct=30,interval_s=15),
                       mem_avail_gib=100,mem_total_gib=120)
                row=(0,4,n,1,26000,80,300,round(value),33,60,50)
                old={}
                for t in range(1000,1301,15):
                    d['host_metrics']['sampled_at']=t
                    rows,old=qualify(d,[row],t,t,old,(1024,8,{}))
                v=next(iter(old.values()))
                self.assertEqual((v['status'],v['mixed_gpu'],rows[0][-1]),
                                 (status,expected,int(status==1)),(value,n))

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
