"""Pure telemetry/replay fixtures. Never access CUDA or the live controller."""
import sys
import unittest
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / 'source'))
import lab_vram as v
import lab_vram_probe as probe


class MemoryTests(unittest.TestCase):
    def test_clients_deduplicated_before_sum(self):
        rows = [(1, 6), (1, 8), (2, 5), (2, 5), (3, 20)]
        self.assertEqual(probe.aggregate([(p, m * probe.MIB) for p, m in rows],
                                         {1: '42', 2: '42'}.get), {'42': [13, 2]})
        with self.assertRaises(ValueError):
            probe.aggregate([(1, 2**64-1)], lambda _: '42')

    def test_trends_and_coverage(self):
        r = dict(start=1)
        for ts in range(1, 7351):
            v.ingest(r, ts, ts+500, 1)
        v.ingest(r, 7350, 99999, 1)
        row = v.finish(r, 7351, 'COMPLETED')
        self.assertEqual(row['peak'], 7850)
        self.assertEqual(row['startup'], 800)
        self.assertEqual(row['samples'], 7350)
        self.assertTrue(row['rising'])
        self.assertEqual(len(row['growth_mib_h']), 3)
        self.assertTrue(row['complete'])
        self.assertFalse(v.finish(r, 7351, 'FAILED')['complete'])
        self.assertFalse(v.finish(dict(r, first=600), 7351, 'COMPLETED')['complete'])
        self.assertFalse(v.finish(dict(r, gap=90), 7351, 'COMPLETED')['complete'])
        self.assertEqual(v.predict([row]*4)['evidence'], 'risk')
        self.assertEqual(v.predict([])['predicted_mib'], None)

    def test_archive_and_oom(self):
        state = {}
        live = {'5': dict(st='R', start=10, acct='u_x', node='n', vram=8, key='h', mps=1)}
        ram = {'n': dict(ts=60, items={'_vram': [[55, {'g': [32000, 7000, {'5': [5000, 2]}]}]],
                                       '_job_events': [['5', 56, 'diag:10:gpu_oom']]})}
        v.advance(state, live, ram, {}, 60)
        v.advance(state, live, ram, {}, 61)
        self.assertEqual(state['active']['5.10']['samples'], 1)
        report = v.advance(state, {}, ram, {'5.10': dict(account='u_x', end=65, state='FAILED')}, 66)
        self.assertEqual(report['archived'], 1)
        self.assertEqual(report['profiles']['h.n.1']['evidence'], 'risk')
        self.assertFalse(report['active'])

    def test_historical_failure_floor(self):
        state = dict(prior_oom={'b': 110, 'c': 108})
        report = v.advance(state, {}, {}, {}, 109)
        self.assertEqual(report['profiles']['b']['evidence'], 'risk')
        self.assertNotIn('c',report['profiles'])

    def test_replay(self):
        self.assertIsNone(v.replay([], 96, 16, 4))
        self.assertEqual(v.replay([76], 96, 16, 4)['unsafe_samples'], 0)
        row = v.replay([76, 77, 81], 96, 16, 4)
        self.assertEqual(row['unsafe_samples'], 2)
        self.assertEqual(row['exceeds_physical'], 1)

    def test_wrong_group_stale_and_protected_cards(self):
        report = dict(active={'3': dict(start=1, clients=1)}, profiles={})
        card = dict(uuid='u', index=1, slurm_idx=2, mem_total_mib=32600, slurm_pids=[dict(type='M')])
        gpu = {'gpua': dict(probe_ok=True, apps_query_ok=True, data_timestamp=400, gpus=[card])}
        queue = [dict(id='8', width=3, priority=1, mps=1, nodes=['gpua'])]
        slot = dict(user_jobs=[dict(id='3')], used_shards=6)
        def run(points):
            return v.shadow(400, report, {'u': points}, queue, gpu, {('gpua', 2): slot})['rows']
        self.assertFalse(run([[310, 12000, ['3']]]))
        self.assertFalse(run([[400, 12000, ['4']]]))
        points = [[399, 12000, ['1']], [400, 12000, ['3']]]
        row = run(points)[0]
        self.assertEqual(row['samples'], 1)
        self.assertIn('resident_risk', row['reasons'])
        self.assertIn('candidate_risk', row['reasons'])
        queue[0]['reuse_only']={'gpua':(1,)}
        self.assertFalse(run(points))
        queue[0]['reuse_only']={'gpua':(2,)}
        self.assertEqual(run(points)[0]['slot'],2)
        slot['hold_jids'] = ['1']
        self.assertFalse(run(points))


class RealLoans(unittest.TestCase):
    def setUp(self):
        import lab_vram_loan as loan
        self.loan = loan
        self.tag = 'lv1:27:1700000000:gpua:0:3:997:1700000130'
        self.jobs = {'27': ('R', 0, self.tag), '31': ('R', 0, '(null)')}
        self.calls = []

    def protect(self, free, jobs=None, peak=12288, measure=None):
        def ctl(uuid, command):
            if command.startswith('terminate_client'):
                self.calls.append(command)
                return []
            return ['5'] if command == 'get_server_list' else ['41', '42']
        sample = measure or (lambda: {'27': [1700000105, 1700000115, peak]})
        with patch.object(self.loan.time, 'time', return_value=1700000116):
            return self.loan.protect('gpua', 'GPU', lambda: free,
                                     lambda pid: {41:'31', 42:'27'}[pid],
                                     lambda: self.jobs if jobs is None else jobs, ctl,
                                     lambda *args: self.calls.append(args), sample)

    def test_only_extra_at_threshold(self):
        self.protect(100*1024**2+1)
        self.protect(0, {'31': self.jobs['31']})
        self.protect(0, {'27': ('R', 1, self.tag)})
        self.protect(0, {'27': ('R', 0, self.tag.replace('gpua','gpub'))})
        self.assertFalse(self.calls)
        self.assertEqual(self.protect(100*1024**2), '27')
        self.assertEqual(self.calls, ['terminate_client 5 42',
                                     ('scontrol','requeuehold','incomplete','27')])

    def test_missing_or_old_peak_never_authorizes_retry(self):
        loan = self.loan
        grant = loan.parse('27', self.tag)
        events = [('27', 1700002000, 'diag:1700000120:gpu_oom')]
        with patch.object(loan, 'tokens', return_value={'27': ('F', 0, self.tag)}), \
                patch.object(loan, 'run') as rpc:
            for peaks in ({}, None, {'27': []}, {'27': [1700000120,1700001939,4096]},
                          {'27': [1700000001,1700001999,4096]}, {'27': [1700000120,1700002004,4096]},
                          {'27': [1700000120,1700001999,0]}, {'27': [1700000120,1700001999,True]}):
                packet = dict(ts=1700002001,items={'_vram_peaks':peaks})
                loan.recover('27','F',0,self.tag,grant,1700002001,events,packet)
                rpc.assert_not_called()
            # A later valid report can still reconcile the same failure.
            packet['items']['_vram_peaks'] = {'27':[1700000120,1700001940,12288]}
            loan.recover('27','F',0,self.tag,grant,1700002100,events,packet)
            rpc.assert_called_once_with('scontrol','requeuehold','27')

    def test_guard_reads_prior_and_merges_without_writes(self):
        import tempfile, json
        loan = self.loan
        now = 1700000116
        def frame(t, value):
            return [t, {'GPU':[32000,21000,{'27':[value,1], '31':[20,1]}]}]
        with tempfile.TemporaryDirectory() as tmp, patch.object(loan,'PEAK_FILE',Path(tmp)/'peak.json'):
            # A telemetry write retains earlier maximum even when both local samples are lower.
            with patch.object(loan.time,'time',return_value=now-10):
                loan.remember([frame(now-20,12289)])
            prior=loan.PEAK_FILE.read_bytes()
            with patch.object(loan,'remember',side_effect=AssertionError('guard cannot write')), \
                    patch.object(loan.os,'replace',side_effect=AssertionError('read-only')):
                book=loan.guard_peaks([frame(now-3,99),frame(now,100)],now)
                self.assertEqual(book['27'],[now-20,now,12289])
                self.assertEqual(loan.guard_peaks([frame(now-3,15000),frame(now,100)],now)['27'][2],15000)
                self.assertEqual(loan.guard_peaks([frame(now-3,99),frame(now,16000)],now)['27'][2],16000)
                self.assertEqual(loan.PEAK_FILE.read_bytes(),prior)
            loan.PEAK_FILE.write_text(json.dumps({'27':[now-20,now-10,12000]}))
            self.assertEqual(self.protect(0,measure=lambda: loan.guard_peaks([frame(now,99)],now)), '27')
            self.assertEqual(self.calls[-1], ('scontrol','requeuehold','incomplete','27'))
            self.assertNotIn('31',loan.guard_peaks([frame(now,99)],now))

    def test_guard_does_not_replace_unknown_or_stale_prior(self):
        import tempfile, json
        loan = self.loan
        now = 1700000116
        frames = [[now, {'GPU':[32000,21000,{'27':[100,1]}]}]]
        with tempfile.TemporaryDirectory() as tmp, patch.object(loan,'PEAK_FILE',Path(tmp)/'peak.json'):
            self.assertEqual(loan.guard_peaks(frames,now),{})
            self.assertFalse(list(Path(tmp).iterdir()))
            for prior in ('bad', '[]', '{}', '{"27":null}',
                          json.dumps({'27':[now-100,now-61,12289]}),
                          json.dumps({'27':[now-100,now+1,12289]})):
                loan.PEAK_FILE.write_text(prior)
                self.assertEqual(loan.guard_peaks(frames,now),{})
            with patch.object(Path,'read_bytes',side_effect=PermissionError):
                self.assertEqual(loan.guard_peaks(frames,now),{})

    def test_pressure_reclaim_without_peak(self):
        def unavailable():
            raise OSError('probe unavailable')
        for measure in (unavailable, lambda: {}, lambda: {'27':[1700000001,1700000010,4096]}):
            self.calls.clear()
            self.assertEqual(self.protect(0, measure=measure), '27')
            self.assertEqual(self.calls, ['terminate_client 5 42', ('scancel','--state=RUNNING','27')])

    def test_token_requires_matching_alloc(self):
        from unittest.mock import patch
        for width, ok in [(2, True), (3, False)]:
            data = f"{'27':14}{'R':8}{'0':8}{'gres/shard:'+str(width):36}{self.tag}"
            with patch.object(self.loan, 'run', return_value=data):
                self.assertEqual(self.loan.tokens()['27'][2] == self.tag, ok)
        self.assertIsNone(self.loan.parse('28', self.tag))

    def test_retry_once_with_full_allocation(self):
        from unittest.mock import patch
        l = self.loan
        grant = l.parse('27', self.tag)
        with patch.object(l, 'tokens', return_value=self.jobs), patch.object(l, 'run') as call:
            self.jobs['27'] = ('F', 0, self.tag)
            for code in ('host_oom:1700000120','diag:1700000120:access','xid_pid:31'):
                l.recover('27', 'F', 0, self.tag, grant, 1700002001, [('27',1700002000,code)])
            call.assert_not_called()
            peaks = {'27':[1700000120,1700001999,12289]}
            packet = dict(ts=1700002001,items={'_vram_peaks':peaks})
            event = [('27',1700002000,'diag:1700000120:gpu_oom')]
            l.recover('27','F',0,self.tag,grant,1700002001,event,packet)
            call.assert_not_called()
            peaks['27'][2]=12288
            l.recover('27','F',0,self.tag,grant,1700002001,event,packet)
            call.assert_called_once_with('scontrol','requeuehold','27')
            self.jobs['27'] = ('PD', 1, self.tag)
            l.recover('27','PD',1,self.tag,grant,1700002010,[])
            self.assertIn('Gres=shard:3',call.call_args_list[-2].args)
            self.assertIn('Nice=-20000',call.call_args_list[-2].args)
            call.assert_called_with('scontrol','release','27')
            call.reset_mock()
            l.recover('27','F',1,self.tag,grant,1700002001,[('27',1700002000,'diag:1700000120:gpu_oom')])
            call.assert_not_called()

    def test_expired_offer_cools_and_never_grants(self):
        from unittest.mock import patch
        l = self.loan
        for prefix in ('lv1', 'lv2'):
            tag = self.tag.replace('lv1', prefix)
            grant = l.parse('27', tag)
            with patch.object(l, 'tokens', return_value={'27': ('PD', 0, tag)}), patch.object(l, 'update') as call:
                l.recover('27', 'PD', 0, tag, grant, grant['until'], [])
                call.assert_not_called()
                now = grant['until'] + 1
                l.recover('27', 'PD', 0, tag, grant, now, [])
                marker = 'lv-expired:27:1700000000:1700000191'
                call.assert_called_once_with('27', 'Gres=shard:3', 'AdminComment=' + marker)
                self.assertIsNone(l.parse('27', marker))
                self.assertFalse(l.loan_ready('27', grant['submit'], marker, now + 59))
                self.assertTrue(l.loan_ready('27', grant['submit'], marker, now + 60))
                self.assertFalse(l.loan_ready('28', grant['submit'], marker, now + 60))
                self.assertFalse(l.loan_ready('27', grant['submit'] + 1, marker, now + 60))

    def test_reoffer_marker_scope(self):
        for t in ('lv-retry:27', 'lv-expired:', 'lv-expired:27', 'lv-expired.extra',
                  self.tag, 'admin', 'lv-expired:27:1700000000:1600000000'):
            self.assertFalse(self.loan.loan_ready('27', 1700000000, t, 1700000555))
        self.assertTrue(self.loan.loan_ready('27', 1700000000, 'lv-expired', 1700000555))

    def test_admit_and_deny(self):
        row = dict(reasons=[],request=12288,reserved=24576,capacity=32607,
                   worst_free=4096,samples=301,members=['31'],node='gpua')
        req = dict(id='27',mps=1,width=3,start=1000,priority=42)
        live = {'27':dict(auto=True,vram=12),'31':dict(st='R',start=200,submitted=150,mps=1,node='gpua')}
        report = dict(active={'31':dict(start=200,observed_since=200,last=1100,complete_runs=2,evidence='limited',clients=1,growth_mib_h={'300':0})})
        self.jobs['27']=('PD',0,'(null)')
        def ok(t=1100, **changes):
            return self.loan.eligible(dict(row,**changes), req, live, report, self.jobs, 100, t)
        self.assertTrue(ok())
        req['reuse_only']={'gpua':(1,)}
        self.assertFalse(ok(slot=0))
        self.assertTrue(ok(slot=1))
        del req['reuse_only']
        self.jobs['27']=('PD',0,'lv-expired')
        self.assertTrue(ok())
        self.assertFalse(ok(worst_free=4095))
        self.jobs['27']=('PD',1,'lv-expired')
        self.assertFalse(ok())
        self.jobs['27']=('PD',0,'(null)')
        self.jobs['31']=('R',0,'lv-expired')
        self.assertTrue(ok())
        self.jobs['31']=('R',0,self.tag)
        self.assertFalse(ok())
        self.jobs['31']=('R',0,'(null)')
        resident=report['active']['31']
        resident['last']=1099
        self.assertFalse(ok(1099))
        resident['last']=1100
        self.assertFalse(ok(worst_free=4095))
        self.assertFalse(ok(reserved=28672))
        self.assertTrue(self.loan.eligible(dict(row,reserved=28672),req,live,report,
                                           self.jobs,100,1100,limit=2))
        self.assertFalse(self.loan.eligible(dict(row,reserved=28672,worst_free=4095),req,
                                            live,report,self.jobs,100,1100,limit=2))
        self.assertFalse(self.loan.eligible(dict(row,reserved=32768),req,live,report,
                                            self.jobs,100,1100,limit=2))
        self.assertFalse(ok(reasons=['candidate_history']))
        for key,val in [('rising',True),('oom',True),('clients',2),('evidence','risk')]:
            r=report['active']['31']
            old=r.get(key)
            r[key]=val
            self.assertFalse(ok())
            r[key]=old
        live['31']['submitted']=99
        self.assertTrue(ok())
        req['start']=90
        self.assertTrue(ok())
        self.assertFalse(ok(t=99))
        req['start']=1090
        self.assertFalse(ok())
        req['start']=90
        live['31']['submitted']=0
        self.assertFalse(ok())

    def test_pressure_above_original_allowance(self):
        self.assertEqual(self.protect(100*1024**2, peak=12289), '27')
        self.assertEqual(self.calls, ['terminate_client 5 42', ('scancel','--state=RUNNING','27')])

    def test_budget_tracks_preloan_shards_and_high_water(self):
        l=self.loan
        for width in (2,3,4,8):
            grant=dict(width=width,submit=100)
            peak=4096*width
            book=l.peak_book([[102,{'gpu':[98000,80000,{'27':[peak,2]}]}]],103,{})
            self.assertFalse(l.over_budget('27',grant,book))
            book=l.peak_book([[105,{'gpu':[98000,80000,{'27':[peak+1,2]}]}],
                              [106,{'gpu':[98000,80000,{'27':[1,1]}]}]],106,book)
            self.assertTrue(l.over_budget('27',grant,book))
            self.assertFalse(l.over_budget('28',grant,book))
            self.assertFalse(l.over_budget('27',dict(grant,submit=200),book))

    def test_stability_tiers(self):
        for count,seconds in ((0,1800),(1,1800),(2,900),(3,900)):
            r=dict(start=2,observed_since=100,complete_runs=count,growth_mib_h={'300':0})
            for diff in (-1,0):
                r['last']=100+seconds+diff
                self.assertEqual(v.stable(r,r['last']),diff==0)
            self.assertFalse(v.stable(r,r['last']+46))
            self.assertFalse(v.stable(dict(r, observed_since=200),r['last']))

    def test_missing_accounting_comment(self):
        import lab_billing as billing
        allocation = {'gres/shard':'2','billing':'25'}
        def billed(start=1700000120, node='gpua'):
            return billing.original_shards(allocation,'27',node,start,'',self.jobs)
        self.assertEqual(billed(),{'gres/shard':'3','billing':'25'})
        self.assertEqual(billed(node='gpub'),allocation)
        self.assertEqual(billed(start=1699999900),allocation)
        self.assertEqual(billed(start=1700000900),allocation)
        self.jobs['27']=('R',1,self.tag)
        self.assertEqual(billed(),allocation)

    def test_shadow_width_requires_physical_grant(self):
        def need(used,request):
            return self.loan.required_shards(dict(capacity=32607,reserved=used*4096,request=request*4096))
        self.assertEqual(need(8,2),0)
        self.assertEqual(need(6,2),0)
        self.assertEqual(need(7,2),1)
        self.assertEqual(need(7,3),2)
        self.assertEqual(need(6,4),2)
        self.assertEqual(need(7,4),3)

    def test_parallel_limits_count_alternatives_without_allocating(self):
        now=2100
        report=dict(active={'31':dict(start=100,observed_since=100,last=now,clients=1,
                     evidence='limited',growth_mib_h={'300':0},projection_mib=11000,current=11000)},
                     profiles={})
        card=dict(uuid='u',index=1,slurm_idx=2,mem_total_mib=32607,slurm_pids=[dict(type='M')])
        gpu={'gpua':dict(probe_ok=True,apps_query_ok=True,data_timestamp=now,gpus=[card])}
        trace={'u':[[t,12000,['31']] for t in range(now-310,now+1)]}
        queue=[dict(id=str(i),width=k,priority=4,nodes=['gpua'],mps=1,key='test')
               for i,k in enumerate((2,3,3,4),start=10)]
        alloc={('gpua',2):dict(user_jobs=[dict(id='31')],used_shards=7)}
        result=v.shadow(now,report,trace,queue,gpu,alloc)
        self.assertEqual(result['comparison']['1']['memory_pass'],1)
        self.assertEqual(result['comparison']['2']['memory_pass'],3)
        self.assertEqual(result['comparison']['2']['distinct_cards'],1)
        self.assertEqual(alloc[('gpua',2)]['used_shards'],7)
        alloc[('gpua',2)]['used_shards']=8
        result=v.shadow(now,report,trace,queue,gpu,alloc)
        self.assertEqual(result['comparison']['2']['feasible_width'],0)

    def test_replay_cache_is_per_card_width_and_tick(self):
        report=dict(active={'31':dict(start=1,clients=1)},profiles={'bad.gpua.1':dict(oom=True)})
        cards=[dict(uuid=u,index=i,slurm_idx=i,mem_total_mib=32607,slurm_pids=[dict(type='M')])
               for i,u in enumerate(('a','b'))]
        gpu={'gpua':dict(probe_ok=True,apps_query_ok=True,data_timestamp=400,gpus=cards)}
        alloc={('gpua',i):dict(user_jobs=[dict(id='31')],used_shards=7) for i in range(2)}
        queue=[dict(id=str(i),width=w,priority=4,nodes=['gpua'],mps=1,key=k)
               for i,(w,k) in enumerate(((2,'good'),(2,'bad'),(3,'good')),start=1)]
        trace={'a':[[400,9000,['31']]],'b':[[400,11000,['31']]]}
        with patch('lab_ram.gpu_holds',return_value=set()) as holds, patch.object(v,'replay',wraps=v.replay) as replay:
            rows=v.shadow(400,report,trace,queue,gpu,alloc)['rows']
            self.assertEqual(replay.call_count,4)
            self.assertEqual([r['peak'] for r in rows],[9000]*3+[11000]*3)
            self.assertNotIn('candidate_oom',rows[0]['reasons'])
            self.assertIn('candidate_oom',rows[1]['reasons'])
            trace['a'][0][1]=10000
            holds.return_value={'b'}
            rows=v.shadow(401,report,trace,queue,gpu,alloc)['rows']
            self.assertEqual(replay.call_count,6)
            self.assertEqual([r['peak'] for r in rows],[10000]*3)
            holds.side_effect=ValueError('bad hold')
            self.assertFalse(v.shadow(401,report,trace,queue,gpu,alloc)['rows'])

    def test_two_shard_recovery_billing_and_identity(self):
        import lab_billing as billing
        from unittest.mock import patch
        loan = self.loan
        tag = self.tag.replace('lv1:', 'lv2:')
        g = loan.parse('27', tag)
        self.assertEqual((g['width'], g['physical'], g['borrowed']), (3,1,2))
        self.assertIsNone(loan.parse('27',tag.replace(':0:3:',':0:2:')))
        self.assertIsNone(loan.parse('27',tag.replace('lv2:', 'lv3:')))
        for width, valid in ((1, True), (2, False)):
            row = f"{'27':14}{'R':8}{'0':8}{'gres/shard:'+str(width):36}{tag}"
            with patch.object(loan,'run',return_value=row):
                self.assertEqual(loan.tokens()['27'][2] == tag, valid)
        allocation = {'gres/shard':'1','billing':'12'}
        billed = billing.original_shards(allocation,'27','gpua',1700000120,'',{'27':('R',0,tag)})
        self.assertEqual(billed,{'gres/shard':'3','billing':'12'})
        self.assertFalse(loan.over_budget('27',g,{'27':[1700000100,1700000120,12288]}))
        self.assertTrue(loan.over_budget('27',g,{'27':[1700000100,1700000120,12289]}))
        with patch.object(loan, 'tokens',return_value={'27':('PD',1,tag)}),patch.object(loan,'run') as call:
            loan.recover('27','PD',1,tag,g,1700000300,[])
            self.assertIn('Gres=shard:3',call.call_args_list[0].args)
            call.assert_called_with('scontrol','release','27')

    def test_limit_rollout(self):
        import tempfile
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as td, patch.object(self.loan,'MAX_SHARDS',Path(td)/'limit'):
            self.assertEqual(self.loan.live_limit(),1)
            for value,want in [('2\n',2),('3',1),('bad',1),('1',1)]:
                self.loan.MAX_SHARDS.write_text(value)
                self.assertEqual(self.loan.live_limit(),want)

    def test_dispatch_two_shard_offer_and_single_limit_fallback(self):
        from types import SimpleNamespace as NS
        from unittest.mock import Mock, patch
        import socket, tempfile
        now = 1700002000
        row = dict(reasons=[], pending='27', request=12288, reserved=28672,
                   capacity=32607, worst_free=4096, samples=301, members=['31'], node='gpua', slot=0)
        req = dict(id='27', mps=1, width=3, start=1700000000, priority=42,
                   reason='Resources', nodes=['gpua'])
        live = {'27':dict(auto=True,vram=12),
                '31':dict(st='R',start=now-1801,submitted=now-1900,mps=1,node='gpua')}
        report = dict(active={'31': dict(start=now-1801, observed_since=now-1801,last=now,
                      complete_runs=0,evidence='limited',clients=1,growth_mib_h={'300':0})})
        self.jobs['27']=('PD',0,'(null)')
        plan=NS(HARDWARE={'gpua':(32,)},PART={'gpua':'pa'},
                read_fit=lambda n,w,*a,**kw:int(w==1))
        pending=NS(ENDPOINTS={socket.gethostname().split('.')[0]:'gpua'},
                   lab_drain=NS(_leader=lambda _:True), plan=plan, queue_order=lambda _:1,
                   loan_plan=lambda *_:dict(whole=False,mps=True,unit=4,widths={'gpua':3},prefer=''),
                   RESOURCE_REASONS={'Resources'},amend=Mock(return_value='updated'))
        l=self.loan
        with tempfile.TemporaryDirectory() as td, patch.object(l,'ENABLE',Path(td)/'since'), \
                patch.object(l,'MAX_SHARDS',Path(td)/'limit'),patch.object(l.time,'time',return_value=now), \
                patch.object(l,'tokens',return_value=self.jobs),patch.object(l,'run',return_value='Nice=0 Requeue=1 Restarts=0'):
            l.ENABLE.write_text('1')
            pending.KEY=l.ENABLE
            args=(now,pending,live,report,{},[req],dict(reserve_mib=4096,rows=[row]))
            l.dispatch(*args)
            pending.amend.assert_not_called()
            l.MAX_SHARDS.write_text('2')
            l.dispatch(*args)
            pending.amend.assert_called_once()
            spec=pending.amend.call_args.args[1]
            self.assertIn('Gres=shard:1',spec)
            token=spec[-1].split('=',1)[1]
            self.assertEqual(l.parse('27',token)['borrowed'],2)
            self.assertEqual(l.parse('27',token)['width'],3)

            for marker, ok in [('lv-expired', True), ('lv-retry:27', False),
                               ('lv-expired:27:1700000000:1700002001', False),
                               ('lv-expired:27:1700000000:1700002000', True)]:
                pending.amend.reset_mock()
                self.jobs['27']=('PD',0,marker)
                l.dispatch(*args)
                self.assertEqual(pending.amend.call_count, int(ok))
                if ok:
                    self.assertEqual(pending.amend.call_args.args[0]['loan_marker'], marker)
