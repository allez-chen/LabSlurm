"""Offline queue and native placement tests. No Slurm daemon or GPU required."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
SRC = HERE / 'source'
sys.path.insert(0, str(SRC))
from lab_gpu_admit import apply_contexts
import lab_gpu_admit
import lab_plan

with patch.dict(sys.modules, lab_billing_identity=types.SimpleNamespace()):
    import lab_pending as pending

NOW = 1900000000


class Whole(unittest.TestCase):
    def setUp(self):
        self.job = dict(id='42', start=NOW-1800, priority=500, width=0,
                        nodes=['gpub'], reason='Resources', expected=NOW+5000)
        self.live = {}
        self.devices = {}
        self.alloc = {}
        for n in ('gpub', 'gpua'):
            self.devices[n] = dict(node=n, guard=dict(node=n, timestamp=NOW, clear=True, gpu_ok=True),
                                   storage=dict(node=n, timestamp=NOW, disks={
                                       k: dict(level='ok') for k in ('system','data','shared')}),
                                   probe_ok=True, apps_query_ok=True, timestamp=NOW,
                                   data_timestamp=NOW, gpus=[])
            for i, minutes in enumerate((60, 20)):
                j = str(len(self.live)+1)
                self.live[j] = dict(start=NOW-300, st='R', limit=str(minutes),
                                    node=n, key=j, mps=1)
                self.devices[n]['gpus'].append(dict(index=1-i, slurm_idx=i,
                    slurm_pids=[dict(job_id=j)], legacy_pids=[]))
                self.alloc[n, i] = dict(user_jobs=[dict(id=j)], used_shards=3)

    def choose(self, jobs=None, holds=(), disabled=(), profiles=None):
        return pending.whole_targets([self.job] if jobs is None else jobs, NOW, self.live,
                                     self.devices, self.alloc, holds, disabled, profiles or {})

    @staticmethod
    def grant(until, index=1):
        return dict(node='gpub', index=index, until=until, shards=2)

    def test_same_second_samples_keep_reservations(self):
        packet = self.devices['gpub']
        for field in ('timestamp', 'data_timestamp'):
            for delta, expected in ((-25.01, False), (-25, True), (0.95, True),
                                    (3, True), (3.1, False), (float('nan'), False)):
                packet[field] = NOW + delta
                self.assertEqual('gpub' in self.choose(), expected, (field, delta))
            packet[field] = NOW + 0.8
        packet['apps_query_ok'] = False
        self.assertNotIn('gpub', self.choose())

    def test_confidence_changes_whole_and_shard_targets(self):
        for slot in self.alloc.values():
            slot['user_jobs'][0]['shards'] = 3
        forecasts = {j: dict(start=v['start'], node=v['node'], eta=NOW+500,
                             prob=[1.0]*6, low_confidence=False) for j,v in self.live.items()}
        forecasts['1']['eta'] = NOW+400
        def targets():
            cards = pending.card_inventory(NOW, self.live, self.devices, self.alloc, [],
                                           set(), {}, 4, forecasts)
            whole = pending.choose_whole([self.job], NOW, cards)['gpub']
            width = cards['gpub', 0]['capacity']-1
            shard = dict(self.job, width=width, start=NOW-7300)
            part = pending.shard_targets([shard], NOW, cards, {})['42']
            return whole['index'], part['index']
        self.assertEqual(targets(), (0,0))
        forecasts['1']['low_confidence'] = True
        self.assertEqual(targets(), (1,1))
        self.assertEqual(forecasts['1']['eta'], NOW+400)

    def test_confidence_limits_and_fallback(self):
        job = dict(self.live['1'],limit='240')
        raw = dict(start=job['start'],node=job['node'],eta=NOW+2100,
                   prob=[.2,.6,.8,1,1,1],low_confidence=True)
        eta, prob = pending.ranking_estimate(job,raw,{},NOW)
        self.assertEqual(eta,NOW+3000)
        self.assertEqual(prob,[.1,.3,.8,1,1,1])
        fallback = dict(raw, has_progress=True, method='node')
        self.assertEqual(pending.ranking_estimate(job,fallback,{},NOW), (eta,prob))
        live = dict(raw, method='progress')
        ranked, curve = pending.ranking_estimate(job,live,{},NOW)
        self.assertEqual(ranked,NOW+2550)
        self.assertEqual(curve,[p*.75 for p in raw['prob'][:2]] + raw['prob'][2:])
        self.assertEqual(pending.ranking_estimate(job,dict(live,low_confidence=False),{},NOW),
                         (raw['eta'],raw['prob']))
        self.assertEqual(pending.ranking_estimate(job,dict(live,eta=NOW+101),{},NOW)[0],NOW+127)
        self.assertEqual(pending.ranking_estimate(job,dict(raw,low_confidence=False),{},NOW),
                         (raw['eta'],raw['prob']))
        for change in (dict(capped=True),dict(node='other'),dict(start=NOW),dict(eta=NOW)):
            self.assertEqual(pending.ranking_estimate(job,dict(raw,**change),{},NOW),
                             (NOW+14100,None))
        self.assertIsNone(pending.ranking_estimate(dict(job,st='ST'),raw,{},NOW)[0])

    def test_hold_and_drain_overlap(self):
        # A 5-minute retry hold ends before the incumbent's 15 minutes.
        g = self.grant(NOW + 300)
        target = self.choose(holds=[g])['gpub']
        self.assertEqual((target['index'], target['phase']), (1, 2))
        self.assertEqual(target['retry_until'], NOW+300)
        self.assertEqual(target['eta'], NOW+900)
        self.assertFalse(self.choose(jobs=[], holds=[g]))
        self.assertEqual(g, self.grant(NOW+300))

    def test_last_expiry_and_release(self):
        self.live['2']['limit'] = '6'
        holds = [self.grant(NOW+400), self.grant(NOW+150), self.grant(NOW-1)]
        for group in (holds, reversed(holds)):
            target = self.choose(holds=group)['gpub']
            self.assertEqual(target['eta'], NOW+400)
        self.live['1']['limit'] = '8'
        self.assertEqual(self.choose(holds=holds)['gpub']['index'], 0)
        expired = self.choose(holds=[self.grant(NOW)])['gpub']
        self.assertEqual((expired['index'], expired['retry_until']), (1, 0))

    def test_empty_held_card_and_redeemed_retry(self):
        del self.alloc['gpub', 1]
        self.devices['gpub']['gpus'][1]['slurm_pids'] = []
        target = self.choose(holds=[self.grant(NOW+100)])['gpub']
        self.assertEqual((target['index'],target['eta']), (1,NOW+100))
        self.live['3'] = dict(self.live['1'], limit='120')
        self.alloc['gpub', 1] = dict(user_jobs=[dict(id='3')],used_shards=2)
        self.assertEqual(self.choose()['gpub']['index'], 0)

    def test_legacy_hold_still_excludes_card(self):
        self.alloc['gpub', 1]['hold_jids'] = ['77']
        self.assertEqual(self.choose(holds=[self.grant(NOW+120)])['gpub']['index'], 0)

    def test_tied_deadlines_prefer_fewer_jobs_then_fewer_shards(self):
        self.live['1']['limit'] = self.live['2']['limit']
        self.alloc['gpub', 1]['used_shards'] = 7
        self.assertEqual(self.choose()['gpub']['index'], 0)
        self.live['5'] = dict(self.live['1'])
        self.alloc['gpub', 0]['user_jobs'].append(dict(id='5'))
        self.assertEqual(self.choose()['gpub']['index'], 1)

    def test_joint_release_and_unified_priority(self):
        cards = pending.card_inventory(NOW,self.live,self.devices,self.alloc,[],set(),{},4)
        # The first node has the earliest single card but loses on the second.
        for key, delay in [(('gpua',0),0),(('gpua',1),500),(('gpub',0),300),(('gpub',1),100)]:
            cards[key]['release'] = NOW + delay
        gang = dict(self.job,gpus=2,nodes=['gpua','gpub'],start=NOW-9000)
        shard = dict(gang,id='43',width=4,gpus=1,nodes=['gpub'],priority=10)
        groups, aged = pending.joint_targets([shard,gang],NOW,cards)
        self.assertEqual(list(groups),['gpub'])
        self.assertEqual(groups['gpub']['eta'],NOW+300)
        self.assertEqual(groups['gpub']['indices'],[1,0])
        self.assertEqual(groups['gpub']['devices'],[0,1])
        self.assertFalse(aged)
        groups,aged = pending.joint_targets([gang,dict(shard,priority=901)],NOW,cards)
        self.assertEqual(list(groups),['gpua'])
        self.assertEqual(aged['43']['node'],'gpub')
        # No partial group reservation across different nodes.
        partial = {k:v for k,v in cards.items() if k[1]==0}
        self.assertEqual(pending.joint_targets([gang],NOW,partial),({},{}))
        self.assertEqual(pending.joint_targets([gang],NOW,cards,accruing=set()),({},{}))

    def test_quarantined_cards_do_not_reserve(self):
        for node, packet in self.devices.items():
            for g in packet['gpus']:
                g['uuid'] = node + str(g['slurm_idx'])
        with patch('lab_ram.gpu_holds', return_value={'gpub1'}):
            self.assertEqual(self.choose()['gpub']['index'], 0)
            self.assertEqual(self.choose([dict(self.job, gpus=2)]), {})
        with patch('lab_ram.gpu_holds', side_effect=ValueError):
            self.assertEqual(self.choose(), {})

    def test_misses_require_a_fresh_release_and_an_actual_competing_start(self):
        n = 'gpub'
        w = dict(self.job, start=NOW-7200, billing_owner='a', gpus=1)
        key = '42.' + str(w['start'])
        j = dict(w, id='53', billing_owner='b', priority=600, width=3, tag='LAB_MPS=1;')
        new = dict(submitted=w['start'], st='PD', cpus=8, req=38)
        other = dict(node=n, st='R', start=NOW+2)
        prior = {('42', w['start']):(n,[1])}
        age = {('42', w['start']),('53', j['start'])}
        for g in self.devices[n]['gpus']:
            g['uuid'] = 'gpu'+str(g['slurm_idx'])
        busy = {(n,1):dict(user_jobs=[dict(id='53',shards=3)], used_shards=3)}
        def observe(t, old, alloc, resources=(8,38912), head=w, holds=(), live=other):
            packet = self.devices[n]
            packet['timestamp'] = packet['data_timestamp'] = t + 0.75
            return pending.whole_chances(t, [head], age, prior, old, {'42':new, '53':live},
                                         alloc, {n:resources}, {n:packet}, holds, set())
        self.assertEqual(observe(NOW,{}, {},head=dict(w, start=NOW-7199)), {})
        idle = observe(NOW, {}, {})
        self.assertIn('watch',idle[key])
        self.assertNotIn('watch',observe(NOW, {}, {}, (7,38912))[key])
        self.assertNotIn('watch',observe(NOW, {}, {}, (8,38911))[key])
        self.assertEqual(observe(NOW+12,idle, {})[key]['misses'],0)
        self.assertEqual(observe(NOW+12,idle,busy,holds=[self.grant(NOW+90)])[key]['misses'],0)
        self.assertEqual(observe(NOW+12,idle,busy,live=dict(other,start=NOW-1))[key]['misses'],0)
        self.assertEqual(observe(NOW+36,idle,busy)[key]['misses'],0)
        self.assertEqual(observe(NOW+12,idle,busy,head=dict(w,reason='BeginTime')), {})
        with patch('lab_ram.gpu_holds', return_value={'gpu1'}):
            self.assertEqual(observe(NOW+12,idle,busy)[key]['misses'],0)
        first = observe(NOW+12, idle, busy)
        self.assertEqual(first[key]['misses'],1)
        self.assertEqual(observe(NOW+24, first, busy)[key]['misses'],1)
        again = observe(NOW+24, first, {})
        second = observe(NOW+36, again, busy,live=dict(other,start=NOW+30))
        self.assertEqual(second[key]['misses'],2)
        ready = observe(NOW+48, second, {})
        cards = pending.card_inventory(NOW+48,self.live,self.devices,self.alloc,[],set(),{},4)
        cards[n,1].update(used=0,count=0,release=NOW+48,modes=set(),ready=[NOW+48]*cards[n,1]['capacity'])
        cards[n,0]['ready']=[NOW+600]*cards[n,0]['capacity']
        def choose(state, jobs=(j,w), pool=cards):
            return pending.joint_targets(jobs,NOW+48,pool,previous=prior,accruing=age,chances=state)
        self.assertEqual(choose(first)[1]['53']['index'],1)
        whole, shard = choose(ready)
        self.assertEqual(whole[n]['index'],1)
        self.assertEqual(whole[n]['protected_until'],NOW+83)
        self.assertEqual(shard['53']['index'],0)
        self.assertEqual(choose(ready,pool={})[0][n]['index'],1)
        self.assertEqual(observe(NOW+84,ready,{})[key]['misses'],0)
        self.assertNotIn('protected_until',choose(observe(NOW+48,second,{},(1,8000)))[0][n])
        self.assertEqual(choose(ready, jobs=(j,))[0],{})
        self.assertEqual(choose(ready, jobs=(j,dict(w,billing_owner='b')))[0],{})
        self.assertNotIn('protected_until',choose(ready, jobs=(j,dict(w,reason='BeginTime')))[0][n])

    def test_idle_alternative_preserves_old_whole_target(self):
        cards = pending.card_inventory(NOW,self.live,self.devices,self.alloc,[],set(),{},4)
        for card in cards.values():
            card.update(used=0,count=0,release=NOW,modes=set(),ready=[NOW]*card['capacity'])
        shard = dict(self.job,id='50',priority=600,width=3,start=NOW-7200)
        old = {('42', self.job['start']):('gpub', [1])}
        whole, aged = pending.joint_targets([shard,self.job], NOW,cards,previous=old)
        self.assertEqual(whole['gpub']['index'],1)
        self.assertEqual(aged['50']['index'],0)

    def test_reuse_cpu_ram_from_live_node_query(self):
        raw = 'NodeName=gpub CPUAlloc=12 CPUEfctv=32 RealMemory=120000 AllocMem=79872 State=MIXED+PLANNED'
        free = {}
        with patch.object(pending.lab_drain,'_run',return_value=types.SimpleNamespace(
                returncode=0, stdout=raw)) as call:
            pending.lab_drain.read_nodes(free=free)
            self.assertEqual(free, {'gpub': (20,40128)})
            call.assert_called_once()

    def test_group_wire_and_no_collisions(self):
        cards = pending.card_inventory(NOW,self.live,self.devices,self.alloc,[],set(),{},4)
        gang = dict(self.job,gpus=2)
        groups, _ = pending.joint_targets([gang],NOW,cards)
        with tempfile.TemporaryDirectory() as d, patch.object(pending,'ROOT',Path(d)), \
                patch.object(lab_plan,'HOME',Path(d)):
            pending.publish_whole(groups,NOW)
            self.assertEqual(Path(d,'whole.gpub').read_text(),f'v2 {NOW}\n42 {NOW-1800} 2 3\n')
            self.assertEqual(lab_plan.fence_indices(groups['gpub'], True),{0,1})
            pending.publish_whole({},NOW+1)
            self.assertEqual(Path(d,'whole.gpub').read_text().strip(),'none')
        singles = [dict(self.job, id=str(j)) for j in (42,43,44)]
        groups,_ = pending.joint_targets(singles,NOW,cards)
        self.assertEqual(len(groups['gpub']['others']),1)
        self.assertEqual(lab_plan.fence_indices(groups['gpub'], True),{0,1})
        groups,_ = pending.joint_targets([dict(j,billing_owner='one') for j in singles],NOW,cards)
        self.assertFalse(groups['gpub'].get('others'))

    def test_stable_whole_and_audit(self):
        import sqlite3
        cards=pending.card_inventory(NOW,self.live,self.devices,self.alloc,[],set(),{},4)
        cards['gpub',0]['release']=NOW+610
        cards['gpub',1]['release']=NOW+590
        old={('42',self.job['start']):('gpub',[0])}
        groups,_=pending.joint_targets([self.job],NOW,cards,previous=old)
        self.assertEqual(groups['gpub']['index'],0)
        cards['gpub',1]['release']=NOW
        fresh,_=pending.joint_targets([self.job],NOW,cards,previous=old)
        self.assertEqual(fresh['gpub']['index'],1)
        with tempfile.TemporaryDirectory() as d,patch.object(lab_plan,'HOME',Path(d)),patch.object(
                pending.subprocess,'run',return_value=types.SimpleNamespace(returncode=0,stdout='',stderr='')):
            for i,x in enumerate((groups,groups,fresh,{})):
                pending.audit_plan(NOW+i,[self.job] if x else [],x,{},set(),cards)
            from contextlib import closing
            with closing(sqlite3.connect(Path(d)/'placement.sqlite3')) as db:
                self.assertEqual(db.execute('select reason from changes order by t').fetchall(),
                                 [('new',),('reselect',),('left_queue',)])

    def test_group_retry_not_split(self):
        import lab_job_events as je
        rec=f'G 18 {NOW-40} gpub 0 0 0 u_guest guest 1 2 {NOW+1500} 0 5'
        with patch.object(Path,'read_text',return_value=rec):
            grant=je.gpu_retries(NOW)['18']
            self.assertEqual(grant['indices'],[0,2])
            self.assertFalse(je.gpu_retries(NOW+600))
            self.assertIn('2 张整卡',je.gpu_note(dict(grant,deadline=0)))
        with patch.object(Path,'read_text',return_value=rec[:-1]+'1'):
            self.assertFalse(je.gpu_retries(NOW))

    def test_stages_and_release(self):
        self.assertEqual(self.choose()['gpub']['index'], 1)
        self.assertEqual(self.choose()['gpub']['physical'], 0)
        for age, stage in [(0, 1), (1, 1), (599, 1), (600, 1), (1799, 1), (1800, 2), (3600, 2)]:
            self.job['start'] = NOW-age
            self.assertEqual(self.choose().get('gpub', {}).get('phase', 0), stage)
        self.assertFalse(self.choose([]))
        self.assertEqual(self.choose([dict(self.job, reason='Priority', start=NOW)])['gpub']['phase'], 1)
        self.assertFalse(self.choose([dict(self.job, reason='Dependency')]))
        self.assertFalse(self.choose([dict(self.job, width=2)]))
        self.assertFalse(self.choose(disabled={'gpub'}))
        self.assertFalse(pending.pressure([self.job], 4, NOW))

    def test_one_device_and_eligible_priority(self):
        self.job['nodes'].append('gpua')
        self.assertEqual(len(self.choose()), 1)
        higher = dict(self.job, id='41', priority=900, nodes=['gpub'])
        out = self.choose([self.job, higher])
        self.assertEqual((out['gpub']['id'], out['gpua']['id']), ('41', '42'))
        other = self.choose(holds=[self.grant(NOW+500)])
        self.assertEqual(len(other), 1)
        self.assertEqual(next(iter(other.values()))['index'], 1)

    def test_slowest_occupant_and_predictions(self):
        profiles = {'1.gpub.1': dict(seconds=600, grade='high')}
        self.assertEqual(self.choose(profiles=profiles)['gpub']['index'], 0)
        profiles['1.gpub.1']['grade'] = 'shadow'
        self.assertEqual(self.choose(profiles=profiles)['gpub']['index'], 1)
        self.live['5'] = dict(self.live['2'], limit='120')
        self.alloc['gpub', 1]['user_jobs'].append(dict(id='5'))
        self.assertEqual(self.choose()['gpub']['index'], 0)

    def test_ineligible_and_missing_samples(self):
        self.assertEqual(self.choose(holds=[self.grant(NOW+500)])['gpub']['index'], 1)
        state = self.devices['gpub']
        state['gpus'][1]['legacy_pids'] = [dict(pid=123)]
        self.assertEqual(self.choose()['gpub']['index'], 0)
        state['gpus'][0]['slurm_pids'] = [dict(job_id='99')]
        self.assertFalse(self.choose())
        state['timestamp'] -= 60
        self.assertFalse(self.choose())

    def test_no_stale_claim_on_cancel(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(pending, 'ROOT', Path(tmp)), \
                patch.object(lab_plan, 'HOME', Path(tmp)):
            pending.publish_whole(self.choose(), NOW)
            path = Path(tmp, 'whole.gpub')
            self.assertEqual(path.read_text().split(), ['v1', str(NOW), '42', str(NOW-1800), '1'])
            pending.publish_whole({}, NOW+1)
            self.assertEqual(path.read_text().strip(), 'none')

    def test_foreign_process_lease_revocation(self):
        g = dict(uuid='card', util_gpu=0, legacy_pids=[dict(pid=99,user='sample',mem_mib=500,type='C')],legacy_proof={})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'lease.json'
            path.write_text(json.dumps(dict(pid=99,start=123)))
            with patch.object(lab_gpu_admit, 'LEASE', path), patch.object(
                    lab_gpu_admit, 'eligible_contexts', side_effect=[{'card'}, set()]):
                apply_contexts([g], {'card':dict(ok=True,poll=100,empty=True,seen={})},100)
                self.assertTrue(g['verified_idle_context'])
                apply_contexts([g], {})
                self.assertNotIn('verified_idle_context', g)

    def test_placement_hint_skips_protected_slot_until_expiry(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(lab_plan, 'HOME', Path(tmp)), \
                patch.object(lab_plan, 'STATE', Path(tmp)):
            Path(tmp, 'whole.json').write_text(json.dumps(dict(
                ts=NOW, nodes={'gpub': dict(index=0, phase=2)})))
            Path(tmp, 'gpub.slots').write_text(
                f'v1 {NOW+3} {NOW+3} 1\n0 0 0 0 95000 12 300 1 0 0 0 0 0 0 97887 0 0 0 0 0 0 0 1 -1 0\n')
            self.assertEqual(lab_plan.read_fit('gpub', 2, 4, True, NOW+4), 0)
            Path(tmp, 'whole.json').unlink()
            self.assertEqual(lab_plan.read_fit('gpub', 2, 4, True, NOW+4), 3)

    def test_only_accruing_owner_heads_reserve(self):
        cards = pending.card_inventory(NOW,self.live,self.devices,self.alloc,[],set(),{},4)
        x = dict(self.job, owner='userA', billing_owner='u_a', start=NOW-9000, width=3)
        y = dict(x, id='43', owner='linked', nodes=['gpua'], start=NOW-8000, priority=600)
        z = dict(x, id='44', billing_owner='u_b', owner='userB')
        rows = [x,y,z]
        age = {(r['id'],r['start']) for r in (x,z)}
        out = pending.shard_targets(rows,NOW,cards,{},accruing=age)
        self.assertEqual(set(out), {'42','44'})
        # Duplicate age slots cannot create multiple reservations per owner.
        self.assertEqual(set(pending.shard_targets(rows,NOW,cards,{})), {'43','44'})
        self.assertFalse(pending.shard_targets(rows,NOW,cards,{},accruing=set()))
        self.assertFalse(pending.shard_targets([x,y],NOW,cards,{},accruing={('42',NOW-9001)}))
        self.assertFalse(pending.shard_targets([x,y],NOW,cards,{'gpub':{'id':'42'}},accruing=age))
        self.assertFalse(pending.shard_targets([dict(x,nodes=[]),y],NOW,cards,{},accruing=age))
        # Promotion keeps the submission clock even if the age slot just changed.
        with patch.object(pending.subprocess,'check_output',return_value=(
                '43 2030-03-17T00:00:00 2030-03-17T02:10:00\n42 2030-03-17T00:00:00 N/A\n')):
            start = pending.epoch('2030-03-17T00:00:00')
            now = start + 7800
            selected = pending.accruing_jobs(now)
            self.assertEqual(selected, {('43',start)})
            self.assertEqual(list(pending.shard_targets([dict(y,start=start)],now,cards,{},
                                                        accruing=selected)), ['43'])

    def test_static_signed_job_is_loan_only_and_pinned(self):
        import hashlib, hmac
        job = dict(self.job, width=2, tag='LAB_OWNER=x;LAB_MPS=1;LAB_VRAM=8;LAB_AUTO=1;')
        body = b'gAAAAfixture'
        mac = hmac.new(b'key',body,hashlib.sha256).hexdigest().encode()
        script = b'#!/usr/bin/env bash\nexec /usr/libexec/lab-dispatch-suid '+body+b' '+mac+b'\n\0'
        with tempfile.TemporaryDirectory() as tmp, patch.object(pending,'SPOOL',Path(tmp)), patch.object(
                pending.lab_edit,'admin',return_value='(null)'):
            p = Path(tmp)/'hash.2/job.42/script'
            p.parent.mkdir(parents=True)
            p.write_bytes(script)
            self.assertIsNone(pending.read_plan(job,b'key'))
            self.assertEqual(pending.loan_plan(job,b'key')['widths'],{'gpub':2})
            with patch.object(pending.lab_edit, 'admin', return_value='lv-expired'):
                self.assertEqual(pending.loan_plan(job,b'key')['widths'],{'gpub':2})
                self.assertIsNone(pending.loan_plan(job,b'wrong'))
            marker = f"lv-expired:42:{job['start']}:{NOW}"
            with patch.object(pending.lab_edit,'admin',return_value=marker):
                with patch.object(pending.time,'time',return_value=NOW-1):
                    self.assertIsNone(pending.loan_plan(job,b'key'))
                with patch.object(pending.time,'time',return_value=NOW):
                    self.assertEqual(pending.loan_plan(job,b'key')['widths'],{'gpub':2})
            self.assertIsNone(pending.loan_plan(job,b'wrong'))
            self.assertIsNone(pending.loan_plan(dict(job,width=3),b'key'))
            self.assertIsNone(pending.loan_plan(dict(job,reason='Dependency'),b'key'))
            p.write_bytes(script.replace(b'\nexec ',b'\n# lab-placement-v1 invalid\nexec '))
            self.assertIsNone(pending.loan_plan(job,b'key'))

    def test_reoffer_does_not_override_racing_admin(self):
        job = dict(self.job, owner='x', tag='comment', loan_marker='lv-expired')
        with patch.object(pending, 'query', return_value=[job]), patch.object(
                pending.lab_edit, 'admin', return_value='maintenance'), patch.object(
                    pending.subprocess, 'run') as rpc:
            self.assertEqual(pending._amend(job, ['Gres=shard:1'], b'key', {}, 0), 'changed')
            rpc.assert_not_called()

    def test_equal_shares_wait_atomically(self):
        import lab_efficiency as efficiency
        cards = pending.card_inventory(NOW,self.live,self.devices,self.alloc,[],set(),{},4)
        row = dict(self.job, gpus=2, tag='LAB_MPS=0;', nodes=['gpua','gpub'],
                   width=2, start=NOW-7200)
        for (node, i), c in cards.items():
            c['ready'] = [NOW] + [NOW + (3600 if node=='gpub' else 30)]*(c['capacity']-1)
        def reserve(job, pool=cards):
            return pending.joint_targets([job],NOW,pool,accruing={(job['id'],job['start'])})[1]
        self.assertFalse(reserve(dict(row,start=NOW-7199)))
        self.assertFalse(reserve(dict(row,tag='LAB_MPS=1;')))
        self.assertFalse(reserve(row,{k:v for k,v in cards.items() if k[1]==0}))
        targets=reserve(row)
        chosen=targets['42']
        self.assertEqual(chosen['node'],'gpua')
        self.assertEqual(chosen['eta'],NOW+30)
        self.assertEqual(set(chosen['indices']),{0,1})
        self.assertEqual(set(chosen['devices']),{0,1})
        self.assertFalse(efficiency.permits(NOW,{},targets,cards))
        self.assertNotIn('until',chosen)
        with tempfile.TemporaryDirectory() as tmp, patch.object(pending,'ROOT',Path(tmp)), \
                patch.object(lab_plan,'HOME',Path(tmp)):
            pending.publish_shards(targets,NOW)
            self.assertEqual(Path(tmp,'aged.gpua').read_text().splitlines()[1:],
                             [f"G 42 {NOW-7200} 3 2"])
            self.assertEqual(len(Path(tmp,'aged.gpub').read_text().splitlines()),1)
        blocked = {'gpua':dict(index=0, phase=2)}
        self.assertFalse(pending.shard_targets([dict(row,nodes=['gpua'])],NOW,cards,blocked))
        cards['gpua',0]['physical']=cards['gpua',1]['physical']
        self.assertFalse(reserve(dict(row,nodes=['gpua'])))

    def test_lifecycle_retention(self):
        import sqlite3
        from contextlib import closing
        def event(kind, us):
            msg='select/cons_tres: lab_choose: ' + kind
            return json.dumps(dict(MESSAGE=msg,__REALTIME_TIMESTAMP=str(us)))
        def query(args,**kwargs):
            ts=NOW*1000000
            critical='lab-allocated job=42 node=gpua mask=3 submit=9'
            noisy='lab-placement job=51 node=gpua reject=ram_admission'
            events=([event(critical,ts-1),event(critical,ts)] if 'lab-allocated' in args[-1]
                    else [event(noisy,ts+i) for i in range(3000)])
            return types.SimpleNamespace(returncode=0,stdout='\n'.join(events),stderr='')
        with tempfile.TemporaryDirectory() as tmp,patch.object(lab_plan,'HOME',Path(tmp)), \
                patch.object(pending.subprocess,'run',side_effect=query):
            pending.audit_plan(NOW,[],{},{},set(),{})
            pending.audit_plan(NOW+60,[],{},{},set(),{})
            with closing(sqlite3.connect(Path(tmp)/'placement.sqlite3')) as db:
                self.assertEqual(db.execute('select count(*) from lifecycle').fetchone()[0],2)
                self.assertEqual(db.execute('select count(*) from events').fetchone()[0],3)
            pending.audit_plan(NOW+31*86400,[],{},{},set(),{})
            with closing(sqlite3.connect(Path(tmp)/'placement.sqlite3')) as db:
                self.assertEqual(db.execute('select count(*) from lifecycle').fetchone()[0],0)

    def test_shard_wait_threshold_and_packing(self):
        cards = pending.card_inventory(NOW,self.live,self.devices,self.alloc,[],set(),{},4)
        cards = {k:v for k,v in cards.items() if k[0]=='gpua'}
        x = dict(self.job, start=NOW-7200, width=4, nodes=['gpua'])
        self.assertFalse(pending.shard_targets([dict(x,start=NOW-7199)],NOW,cards,{}))
        self.assertFalse(pending.shard_targets([dict(x,reason='Dependency')],NOW,cards,{}))
        y = dict(x, id='43',width=1)
        z = dict(x, id='44',width=4)
        rows = pending.shard_targets([z,y,x], NOW, cards, {})
        self.assertEqual(list(rows), ['42','43','44'])
        self.assertEqual(rows['42']['index'],rows['43']['index'])
        self.assertNotEqual(rows['42']['index'],rows['44']['index'])
        with tempfile.TemporaryDirectory() as tmp, patch.object(pending,'ROOT',Path(tmp)), \
                patch.object(lab_plan,'HOME',Path(tmp)):
            pending.publish_shards(rows,NOW)
            self.assertEqual(len(Path(tmp,'aged.gpua').read_text().splitlines()),4)
            pending.publish_shards({},NOW+1)
            self.assertEqual(len(Path(tmp,'aged.gpua').read_text().splitlines()),1)

    def test_shard_wait_on_one_node_and_load(self):
        cards = pending.card_inventory(NOW,self.live,self.devices,self.alloc,[],set(),{},4)
        x = dict(self.job, start=NOW-9000,width=3,nodes=['gpua','gpub'])
        def ready(node,width,unit,mps,now,index):
            return int(node=='gpua' and index==0)
        rows = pending.shard_targets([x],NOW,cards,{},fit=ready)
        self.assertEqual(len(rows),1)
        self.assertEqual((rows['42']['node'],rows['42']['index']),('gpua',0))
        whole = {'gpua':dict(index=0,phase=2)}
        y = pending.shard_targets([x],NOW,cards,whole,fit=ready)['42']
        self.assertNotEqual((y['node'],y['index']),('gpua',0))

    def test_shard_wait_no_split_or_double_booking(self):
        cards = pending.card_inventory(NOW,self.live,self.devices,self.alloc,[],set(),{},4)
        k = ('gpua',0)
        card = cards[k]
        x = dict(self.job,start=NOW-9000,nodes=['gpua'],width=6)
        y = dict(x,id='11',priority=1,width=3)
        rows = pending.shard_targets([y,x],NOW,{k:card},{})
        self.assertEqual(list(rows), ['42'])
        self.assertGreater(rows['42']['eta'], NOW)
        self.assertFalse(pending.shard_targets([x],NOW,{k:card},{'gpua':dict(index=0,phase=2)}))

    def test_second_whole_request_and_spaced_reason(self):
        cards = pending.card_inventory(NOW,self.live,self.devices,self.alloc,[],set(),{},4)
        first = dict(self.job,start=NOW-8000)
        second = dict(first,id='43')
        whole = pending.choose_whole([first,second],NOW,cards)
        aged = pending.shard_targets([first,second],NOW,cards,whole)
        self.assertEqual(list(aged), ['43'])
        self.assertNotEqual(aged['43']['index'],whole['gpub']['index'])
        self.assertEqual(aged['43']['width'],24)
        reason = 'Nodes required for job are DOWN, DRAINED or reserved for jobs in higher priority partitions'
        text = '7|931|PD|u_guest|2026-10-03T00:00:00|pro6000|gres/shard:3|1|1:00|N/A|' + reason + '|x'
        fake = types.SimpleNamespace(dispatch_owner=lambda _: 'guest', accounts=lambda x:[x])
        with patch.object(pending,'identity',fake):
            parsed, = pending.pending(text)
        self.assertIn(parsed['reason'],pending.RESOURCE_REASONS)

    def test_shard_partial_release(self):
        self.live['9'] = dict(self.live['3'],limit='10')
        self.alloc['gpua',0] = dict(user_jobs=[dict(id='3',shards=4),dict(id='9',shards=3)],
                                     used_shards=7)
        cards = pending.card_inventory(NOW,self.live,self.devices,self.alloc,[],set(),{},4)
        self.assertEqual(cards['gpua',0]['ready'][3], NOW+300)
        self.assertEqual(cards['gpua',0]['ready'][4], NOW+3300)

    def test_capped_placement_uses_owned_gres_index_only(self):
        import lab_efficiency as eff
        row = dict(self.job, start=NOW-7201, width=2, billing_owner='u_demo',
                   nodes=['gpub','gpua'], tag='LAB_MPS=1;')
        cards = pending.card_inventory(NOW,self.live,self.devices,self.alloc,[],set(),{},4)
        used = {'u_demo': {('gpub',0), ('other',0), ('other',1), ('other',2)}}
        shares = {'u_demo': {('gpub',0)}}
        allowed = list(eff.reservation_candidates([row], cards, used, shares))
        self.assertEqual(allowed[0]['nodes'], ['gpub'])
        self.assertEqual(allowed[0]['reuse_only']['gpub'], (0,))
        self.assertFalse(allowed[0]['reuse_only']['gpua'])
        # Unowned slot 1 is earlier and preferred without the quota mask.
        fit = lambda *a, index: 3 if index == 1 else 1
        self.assertEqual(pending.shard_targets([row],NOW,cards,{},fit=fit)['42']['index'],1)
        grant = pending.joint_targets(allowed, NOW, cards, fit=fit)[1]['42']
        self.assertEqual((grant['node'],grant['index'],grant['physical']),('gpub',0,1))
        for variant in (dict(row,width=0),dict(row,gpus=2,tag='LAB_MPS=0;')):
            masked = list(eff.reservation_candidates([variant],cards,used,shares))
            self.assertEqual(masked[0]['nodes'],[])
            self.assertEqual(pending.joint_targets(masked,NOW,cards),({},{}))

    def test_quota_slot_hints_never_include_an_unowned_empty_card(self):
        rows = [f'v1 {NOW} {NOW} 2'] + [
            f'{i} 0 0 0 30000 10 300 0 1 10 0 0 0 0 32000 0 {i} 1 0 0 0 0 1 -1 0'
            for i in (0,1)]
        def fit(ids, count=1):
            return lab_plan.read_fit('gpua',2,4,1,NOW,context=(lambda n:rows,{},{}),
                                     allowed_indices=ids,count_needed=count)
        self.assertEqual(fit((),1),0)
        self.assertEqual(fit((1,),2),0)
        self.assertEqual(fit(None,2),3)

    def test_vram_advisory(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(lab_plan, 'STATE', Path(tmp)):
            for n, hw in lab_plan.HARDWARE.items():
                for ext, result in [(0, 3), (1, 0), (2, 3), (-1, 0)]:
                    Path(tmp, n+'.slots').write_text(
                        f'v1 {NOW} {NOW} 1\n0 0 0 0 95000 12 300 1 0 0 0 0 0 0 97887 0 0 0 0 0 0 0 1 -1 {ext}\n')
                    self.assertEqual(lab_plan.read_fit(n, hw[0]//4, 4, False, NOW), result)


class Native(unittest.TestCase):
    def test_native_accounts_and_live_slot_masks(self):
        # Feed the actual limit.h walk with synthetic GRES bitmaps. Every job
        # has the same dispatch UID. Only scheduling accounts can authorize reuse.
        code = r"""
#define _POSIX_C_SOURCE 200809L
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <assert.h>
typedef unsigned bitstr_t;
typedef struct { char *name; } node_record_t;
typedef struct { void *data[16]; int n; } list_t;
typedef struct { list_t *s; int pos; } list_itr_t;
typedef struct { char *gres_name; void *gres_data; } gres_state_t;
typedef struct { int node_cnt; bitstr_t **gres_bit_alloc; uint64_t gres_per_node; } gres_job_state_t;
typedef struct { char *account,*comment,*admin_comment; bitstr_t *node_bitmap;
    list_t *gres_list_alloc,*gres_list_req; int state; time_t start_time; unsigned job_id; } job_record_t;
static list_t jobs, *job_list=&jobs;
static struct { list_t *active; } *lab_frame;
static list_itr_t *list_iterator_create(list_t *s){
    list_itr_t *i=calloc(1,sizeof(*i));i->s=s;return i;
}
static void *list_next(list_itr_t *it){
    return it->pos < it->s->n ? it->s->data[it->pos++] : NULL;
}
#define list_iterator_destroy free
#define list_create(d) calloc(1,sizeof(list_t))
#define list_append(s,x) ((s)->data[(s)->n++]=(x))
#define bit_size(b) 32
#define bit_test(b,i) ((*(b)) & (1U<<(i)))
/* Slurm 25.11 stores flags above the base state. */
#define IS_JOB_RUNNING(x) (((x)->state&0xff)==1)
#define IS_JOB_COMPLETING(x) ((x)->state&(1<<15))
#define IS_JOB_SUSPENDED(x) (((x)->state&0xff)==2)
#define IS_JOB_CONFIGURING(x) ((x)->state&(1<<14))
#define IS_NODE_DOWN(x) false
#define IS_NODE_DRAIN(x) false
#define IS_NODE_NO_RESPOND(x) false
#define IS_NODE_FAIL(x) false
#define IS_NODE_IDLE(x) true
#define IS_NODE_MIXED(x) true
#define IS_NODE_ALLOCATED(x) false
#define LAB_DIR ""
#define lab_reserved_mask(x) 0U
#define lab_loan_width(s) ((s)!=NULL)
#define lab_option(s,k,d) (d)
static node_record_t nodes[]={{"a"},{"b"},{"c"}};
static node_record_t *next_node(int *i){return *i<3?&nodes[*i]:NULL;}
static node_record_t *next_node_bitmap(bitstr_t *bits,int *i){
    while(*i<3 && !bit_test(bits,*i))(*i)++;
    return next_node(i);
}
static unsigned idle;
static int lab_read(const char *p,char *dest,size_t cap){
    if(strcmp(p,"c.slots"))return 0;
    long now=time(NULL);
    int n=snprintf(dest,cap,"v1 %ld %ld %u\n",now,now,idle);
    for(unsigned i=0;i<idle;i++)
        n+=snprintf(dest+n,cap-n,"%u 0 0 0 30000 10 300 0 0\n",i);
    return n;
}
#include "limit.h"
int main(void) {
    job_record_t req={.account="u_demo"}, live[6]={0};
    bitstr_t hosts[]={1,1,2,2,1,1}, bits[]={1,2,1,4,4,1};
    bitstr_t *gpu[6];gres_state_t gs[6];gres_job_state_t gd[6];list_t alloc[6]={0};
    for(int i=0;i<6;i++){
        live[i]=(job_record_t){.account="u_demo",.state=1,.node_bitmap=hosts+i,
                               .gres_list_alloc=alloc+i,.job_id=100+i};
        gpu[i]=bits+i;gd[i]=(gres_job_state_t){1,gpu+i,1};
        gs[i]=(gres_state_t){"shard",gd+i};list_append(&alloc[i],gs+i);
        list_append(job_list,live+i);
    }
    live[4].account="u_other";
    idle=1;
    assert(lab_allowed_cards(&req,"a")==3);
    assert(lab_allowed_cards(&req,"b")==5);
    assert(!lab_allowed_cards(&req,"c"));
    assert(!lab_allowed_cards_for(&req,"a",1,false));
    assert(!lab_allowed_cards_for(&req,"a",3,true));
    assert(lab_allowed_cards_for(&req,"a",2,true)==3);
    live[1].account="lab"; live[1].comment="LAB_OWNER=Demo;LAB_TARGET=auto;";
    assert(lab_allowed_cards(&req,"a")==3);
    req.account="lab";req.comment="LAB_OWNER=demo;LAB_TARGET=auto;";
    assert(lab_allowed_cards(&req,"a")==3);
    int transitional[]={2,1<<14,1|(1<<14),1|(1<<15)};
    for(int k=0;k<4;k++){
        live[1].state=transitional[k];
        assert(lab_allowed_cards(&req,"a")==1);
    }
    live[1].state=1;gs[1].gres_name="gpu";
    assert(lab_allowed_cards(&req,"a")==1);
    gs[1].gres_name="shard";live[1].admin_comment="loan";
    assert(lab_allowed_cards(&req,"a")==1);
    live[1].admin_comment=NULL;idle=2;
    assert(lab_allowed_cards(&req,"c")==~0U);
    live[4].account="u_demo";
    assert(lab_allowed_cards(&req,"a")==7);
    assert(!lab_allowed_cards_for(&req,"a",1,false));
    gd[2].gres_bit_alloc=NULL;
    assert(!lab_allowed_cards(&req,"a"));
    return 0;
}
"""
        headers = HERE / 'render/build-input/slurm/cons_tres'
        with tempfile.TemporaryDirectory() as d:
            binary = Path(d) / 'quota'
            subprocess.run(['cc','-std=c11','-Werror=implicit-function-declaration','-I',str(headers),
                            '-x','c','-','-o',binary], input=code, text=True, check=True)
            subprocess.run([binary],check=True,timeout=10,cwd=d)

    def test_real_picker(self):
        # Compile the rendered picker with synthetic Slurm records and a memory-only feed.
        headers = HERE / 'render/build-input/slurm/cons_tres'
        text = (headers / 'lab_dispatch.h').read_text()
        retry = (headers / 'retry.h').read_text()
        parts = [
            retry[:retry.index('static bool lab_grant_path')],
            retry[retry.index('static int lab_pick_grant'):retry.index('/* Personal retries carry')],
            FAKE_LEDGER,
            text[text.index('static unsigned lab_loan_width'):text.index('static int lab_read')],
            text[text.index('#define LAB_SLICE_GIB'):text.index('#include "limit.h"')],
            text[text.index('#include "ram_floor.h"'):text.index('static bool lab_active')],
            text[text.index('static bool lab_ram_admit'):text.index('static bool lab_filter_inner')],
        ]
        with tempfile.TemporaryDirectory() as tmp:
            program = Path(tmp) / 'simulate.c'
            program.write_text(STUB + '\n'.join(parts) + CASES)
            binary = Path(tmp) / 'simulate'
            subprocess.run(['cc', '-std=c11', '-Wall', '-Werror=implicit-function-declaration',
                            '-I', str(headers), str(program), '-o', str(binary)], check=True)
            subprocess.run([binary], check=True, timeout=10, cwd=tmp)


STUB = r'''
#define _POSIX_C_SOURCE 200809L
#include <stdlib.h>
#include <assert.h>
#include <stdio.h>
#include <string.h>
#include <stdbool.h>
#include <stdint.h>
#include <time.h>
#define LAB_DIR "mock/"
#define LAB_MODE_FILE "mock/mode"
static char mode_file[24];
enum {WAIT_RESOURCES,WAIT_PRIORITY,WAIT_NO_REASON,WAIT_TIME,WAIT_NODE_NOT_AVAIL};
typedef struct {long begin_time, submit_time; uint64_t pn_min_memory;} meta;
#define NO_VAL16 65534
typedef struct {uint16_t over_time_limit;} part;
static struct {uint16_t over_time_limit, kill_wait;} slurm_conf={0,30};
typedef struct {unsigned job_id,priority,user_id,state_reason,time_limit; meta *details;
                char *comment; bool pending; part *part_ptr; char *name,*account,*user_name,*extra; int restart_cnt; char *admin_comment; long start_time;} job_record_t;
typedef struct {int topo_cnt; uint64_t *topo_gres_cnt_alloc,*topo_gres_cnt_avail; int *gres_bit_alloc;} gres_node_state_t;
typedef struct {uint64_t gres_per_node;} gres_job_state_t;
typedef struct {void *gres_data;} gres;
typedef struct {gres *gres_state_node,*gres_state_job;} sock_gres_t;
static job_record_t owner, waiter, anchor;
static char slots[1024], fence[128], aged[256], signal_record[256], fills[320];
static char ram[128];
#define MEM_PER_CPU (UINT64_C(1)<<63)
#define NO_VAL64 (UINT64_MAX-1)
static int held, second, entire;
static int lab_read(const char *p,char *out,size_t n) {
    if(strstr(p,"/run/lab-admission/"))return snprintf(out,n,"%s",ram);
    char *s=strstr(p,"mock/mode")?mode_file:strstr(p,"fill.")?fills:strstr(p,"eff-")?signal_record:strstr(p,"aged.")?aged:strstr(p,"whole.")?fence:strstr(p,".slots")?slots:"";
    return snprintf(out,n,"%s",s);
}
static job_record_t *find_job_record(unsigned id){return id==anchor.job_id?&anchor:id==owner.job_id?&owner:id==waiter.job_id?&waiter:NULL;}
static unsigned shared_mask=~0U, whole_mask=~0U;
#define lab_allowed_cards(j,n) shared_mask
#define lab_allowed_cards_for(j,n,d,shared) ((shared) ? shared_mask : whole_mask)
#define NO_VAL 0xfffffffeU
static unsigned fake_demand=1;
#define lab_shared_request(j,d,w) ((d)==fake_demand && (w)==2)
#define lab_whole_request(j,d) ((d)==fake_demand)
#define IS_JOB_RUNNING(x) (!(x)->pending)
#define IS_JOB_PENDING(x) ((x)->pending)
#define IS_JOB_COMPLETING(x) false
#define lab_present(a,b) true
#define lab_match(a,b,c,d,e) false
#define bit_size(b) 32
#define bit_test(b,i) false
#define info(...) ((void)0)
'''

FAKE_LEDGER = r'''
static int lab_load_grants(retry_grant *r) {
    if (!held && !entire) return 0;
    r[0]=(retry_grant){.job=3,.end=time(NULL)-120,.index=0,.units=held,
        .mps=1,.node="gpub",.account="u_guest",.owner="guest",.label=lab_digest("retry",256)};
    if (!second) return 1;
    r[1]=r[0];r[1].job=4;r[1].units=second;r[1].label=1;
    return 2;
}
'''

CASES = r'''
int main(void) {
    assert(lab_mode()==-1);
    strcpy(mode_file,"enforce\n");assert(lab_mode()==1);
    strcpy(mode_file,"enforceX");assert(lab_mode()==-1);
    strcpy(mode_file,"off\n");assert(lab_mode()==0);
    strcpy(mode_file,"off extra");assert(lab_mode()==-1);
    long now=time(NULL);
    meta a={0,now-1900,1024}, b={0,now-60,1024};
    owner=(job_record_t){42,500,931,WAIT_RESOURCES,60,&a,"LAB_VRAM=96;LAB_AUTO=1;LAB_MPS=0;",true};
    job_record_t job={17,200,931,WAIT_RESOURCES,10,&b,"LAB_VRAM=4;LAB_AUTO=1;LAB_MPS=1;",true};
    job_record_t cpu=job;
    cpu.comment="LAB_OWNER=demo;LAB_CPU_ONLY=1;LAB_MPS=0;LAB_RAM=E2;";
    assert(!lab_cpu_admit(&cpu,"gpub",0));
    strcpy(mode_file,"enforce\n");
    assert(!lab_cpu_admit(&cpu,"gpub",0));
    snprintf(ram,sizeof(ram),"v1 %ld 2048 1024",now);
    assert(lab_cpu_admit(&cpu,"gpub",2048));
    assert(!lab_cpu_admit(&cpu,"gpub",2049));
    snprintf(ram,sizeof(ram),"v1 %ld 2048 1024",now-55);
    assert(!lab_cpu_admit(&cpu,"gpub",1024));
    assert(lab_cpu_admit(&job,"gpub",1024));
    uint64_t allocated[]={0,1}, capacity[]={24,24};
    gres_node_state_t ns={2,allocated,capacity,NULL};
    gres_job_state_t js={1};
    gres gs={&ns}, req={&js};sock_gres_t sg={&gs,&req};
    /* Original 0+2 grant cannot be split into two claims or mixed with 1. */
    retry_grant group_hold={.mask=5,.job=8,.index=0,.end=now-80,.label=999,.account="u_a",.owner="a",.node="gpub"};
    retry_grant who={.job=17,.label=999,.account="u_a",.owner="a"};
    assert(lab_pick_grant(&group_hold,1,&who,&job,"gpub",0)==-1);
    assert(lab_group(&group_hold,1,&who,&job,"gpub",1)==-1);
    assert(lab_group(&group_hold,1,&who,&job,"gpub",2)==0);
    assert(lab_group_fit(7,5)==5);
    assert(lab_group_fit(3,5)==2);
    assert(lab_group_fit(10,5)==10);
    group_hold.end=now-700;
    assert(lab_group(&group_hold,1,&who,&job,"gpub",2)==-1);
    #define pick(j,whole) lab_choose(&sg,j,"gpub",whole,0,NULL)
    #define feed(count,unused,external) snprintf(slots,sizeof(slots), \
      "v1 %ld %ld %d\n0 0 0 0 %d 10 300 0 1 10 0 0 1 2 97887 0 0 1 0 100000 90000 0 1 -1 %d\n" \
      "1 1 1 1 2000 70 300 25 1 70 25 1 1 2 97887 0 1 1 1 100000 90000 0 1 25 0\n", \
      now,now,count,unused,external)
    #define guard() snprintf(fence,sizeof(fence),"v1 %ld 42 %ld 0",now,a.submit_time)
    /* The unowned idle card is normally preferred. At the cap, only
     * the shared slot may pass; normal capacity and load checks still apply. */
    feed(2,95000,0);
    shared_mask=2;whole_mask=0;
    assert(pick(&job,false)==1);
    assert(pick(&owner,true)==-1);
    allocated[1]=23;
    assert(pick(&job,false)==-1);
    allocated[1]=1;
    shared_mask=0;
    assert(pick(&job,false)==-1);
    shared_mask=whole_mask=~0U;
    /* Two protected slots: all-or-nothing, owner bypass, bounded backfill. */
    unsigned eligible=0;
    fake_demand=2;
    js.gres_per_node=2;
    allocated[1]=0;
    snprintf(slots,sizeof(slots),
      "v1 %ld %ld 2\n0 0 0 0 95000 10 300 0 1 10 0 0 1 2 97887 0 1 1 0 100000 90000 0 1 -1 0\n"
      "1 0 0 0 95000 10 300 0 1 10 0 0 1 2 97887 0 0 1 0 100000 90000 0 1 -1 0\n",now,now);
    snprintf(fence,sizeof(fence),"v2 %ld\n42 %ld 2 3\n",now,a.submit_time);
    assert(lab_choose(&sg,&owner,"gpub",true,0,&eligible)>=0 && eligible==3);
    assert(lab_choose(&sg,&job,"gpub",true,0,&eligible)<0 && !eligible);
    js.gres_per_node=1;
    assert(pick(&job,false)==-1);
    anchor.job_id=77;anchor.start_time=now-600;
    snprintf(fills,sizeof(fills),"v1 %ld\n42 %ld 3 0 17 %ld 1 77 %ld 1 %ld\n",
             now,a.submit_time,b.submit_time,anchor.start_time,now+3600);
    assert(pick(&job,false)==0);
    anchor.pending=true;assert(pick(&job,false)==-1);
    anchor.pending=false;anchor.start_time++;assert(pick(&job,false)==-1);
    anchor.start_time--;job.time_limit=60;assert(pick(&job,false)==-1);
    job.time_limit=10;fills[0]=0;
    job.comment="LAB_VRAM=7;LAB_GPUS=2;LAB_MPS=0;LAB_AUTO=1;";
    js.gres_per_node=4;owner.pending=false;
    assert(lab_choose(&sg,&job,"gpub",false,0,&eligible)>=0 && eligible==3);
    capacity[1]=1;assert(lab_choose(&sg,&job,"gpub",false,0,&eligible)<0);
    capacity[1]=24;js.gres_per_node=3;assert(lab_choose(&sg,&job,"gpub",false,0,&eligible)<0);
    owner.pending=true;js.gres_per_node=1;
    job.comment="LAB_VRAM=4;LAB_AUTO=1;LAB_MPS=1;";
    a.begin_time=now+4600;
    assert(pick(&job,false)==-1);
    owner.state_reason=WAIT_TIME;
    job.time_limit=60;
    assert(pick(&job,false)>=0);
    assert(pick(&job,true)>=0);
    a.begin_time=now+4000;
    assert(pick(&job,false)<0);
    a.begin_time=0;owner.state_reason=WAIT_RESOURCES;
    fake_demand=1;
    assert(pick(&job,false)>=0);
    fake_demand=2;
    snprintf(fence,sizeof(fence),"v2 %ld\n42 %ld 2 1\n",now,a.submit_time);
    assert(pick(&job,false)>=0);
    fake_demand=1;job.time_limit=10;allocated[1]=1;fence[0]=0;
    feed(1,95000,0);
    assert(pick(&owner,true)==0);
    feed(1,95000,1); assert(pick(&owner,true)==-1);
    feed(1,95000,2); assert(pick(&owner,true)==0);
    feed(1,5000,1); assert(pick(&job,false)==-1);
    feed(1,5000,0); assert(pick(&job,false)==0);
    char tag[160];
    snprintf(tag,sizeof(tag),"lv1:17:%ld:gpub:0:3:777:%ld",b.submit_time,now+15);
    job.admin_comment=tag;
    job.comment="LAB_VRAM=12;LAB_AUTO=1;LAB_MPS=1;";
    js.gres_per_node=2;allocated[0]=22;
    snprintf(slots,sizeof(slots),
      "v1 %ld %ld 1\n0 22 1 1 17000 118 300 45 777 118 45 1 1 2 97887 0 0 1 1 100000 90000 0 1 45 0\n",now,now);
    assert(pick(&job,false)==0);
    job.admin_comment=NULL;assert(pick(&job,false)==-1);
    tag[2]='2';job.admin_comment=tag;
    assert(pick(&job,false)==-1); /* wrong physical grant */
    js.gres_per_node=1;allocated[0]=23;
    snprintf(slots,sizeof(slots),
      "v1 %ld %ld 1\n0 23 1 1 16384 118 300 45 777 118 45 1 1 2 97887 0 0 1 1 100000 90000 0 1 45 0\n",now,now);
    assert(pick(&job,false)==0);
    memcpy(strstr(slots,"16384"),"16383",5);
    assert(pick(&job,false)==-1); /* must leave 4 GiB */
    memcpy(strstr(slots,"16383"),"16384",5);
    tag[2]='3';assert(pick(&job,false)==-1);
    tag[2]='1';js.gres_per_node=2;allocated[0]=22;
    memcpy(strstr(slots,"23 1 1"),"22 1 1",6);
    job.admin_comment=tag;job.restart_cnt=1;assert(pick(&job,false)==-1);job.restart_cnt=0;
    snprintf(tag,sizeof(tag),"lv1:17:%ld:gpub:0:3:778:%ld",b.submit_time,now+15);
    assert(pick(&job,false)==-1);
    snprintf(tag,sizeof(tag),"lv1:17:%ld:gpub:0:3:777:%ld",b.submit_time,now-1);
    assert(pick(&job,false)==-1);
    job.admin_comment=NULL;job.comment="LAB_VRAM=4;LAB_AUTO=1;LAB_MPS=1;";
    js.gres_per_node=1;allocated[0]=0;feed(1,5000,0);
    held=1;assert(pick(&owner,true)==-1);
    held=0;feed(2,95000,0);
    assert(pick(&job,false)==0);
    job.priority=900; /* A small job ahead of the whole request. */
    a.submit_time=now;guard();assert(pick(&job,false)==1);
    /* Prefer a fuller compatible card outside the prospective drain.
     * Simulate another card as the target so both are equally off-target. */
    snprintf(fence,sizeof(fence),"v1 %ld 42 %ld 2",now,a.submit_time);
    snprintf(slots,sizeof(slots),
      "v1 %ld %ld 3\n0 3 1 1 91000 118 300 45 1 118 45 1 1 2 97887 0 0 1 1 100000 90000 0 1 45 0\n"
      "1 13 2 1 61000 119 300 58 1 119 58 1 1 2 97887 0 1 1 1 100000 90000 0 1 58 0\n"
      "2 0 0 -1 0 0 300 0\n",now,now);
    allocated[0]=3;allocated[1]=13;assert(pick(&job,false)==1);
    allocated[0]=0;allocated[1]=1;feed(2,95000,0);
    a.submit_time=now-601;guard();assert(pick(&job,false)==1);
    a.submit_time=now-1801;guard();assert(pick(&job,false)==1);
    feed(1,95000,0);
    assert(pick(&job,false)==-1);
    assert(pick(&owner,true)==0);
    /* A hold still blocks the whole job and unmatched additions.
     * Use the real identity, expiry and matching functions from retry.h. */
    held=2;
    assert(pick(&owner,true)==-1);
    assert(pick(&job,false)==-1);
    job.account="u_guest"; job.name="retry";
    job.comment="LAB_OWNER=other;LAB_MPS=1;LAB_VRAM=4;LAB_AUTO=1;";
    assert(pick(&job,false)==-1);
    job.comment="LAB_OWNER=guest;LAB_MPS=1;LAB_VRAM=4;LAB_AUTO=1;";
    job.time_limit=1440;
    assert(pick(&job,false)==0);
    feed(2,95000,0);assert(pick(&job,false)==0);
    feed(1,95000,0);
    job.name="different";assert(pick(&job,false)==-1);job.name="retry";
    job.restart_cnt=1;assert(pick(&job,false)==-1);job.restart_cnt=0;
    b.submit_time=now-180;assert(pick(&job,false)==-1);b.submit_time=now-60;
    js.gres_per_node=3;assert(pick(&job,false)==-1);
    js.gres_per_node=2;assert(pick(&job,false)==0);
    second=23;assert(pick(&job,false)==-1);second=0;
    js.gres_per_node=1;
    assert(pick(&job,true)==-1);
    held=0;entire=1;assert(pick(&job,true)==0);entire=0;
    assert(pick(&job,false)==-1);
    assert(pick(&owner,true)==0);
    job.time_limit=10;
    owner.pending=false;assert(pick(&job,false)==0);
    owner.pending=true;a.submit_time++;assert(pick(&job,false)==0);
    guard();a.begin_time=now+3600;assert(pick(&job,false)==-1);
    owner.state_reason=WAIT_TIME;assert(pick(&job,false)==0);
    slurm_conf.over_time_limit=5;assert(pick(&job,false)==-1);
    slurm_conf.over_time_limit=0;
    job.time_limit=31;assert(pick(&job,false)==0);
    job.time_limit=49;assert(pick(&job,false)==-1);
    job.time_limit=NO_VAL;assert(pick(&job,false)==-1);
    job.time_limit=0;assert(pick(&job,false)==-1);
    job.time_limit=10;a.begin_time=now+620;assert(pick(&job,false)==-1);
    a.begin_time=0;snprintf(fence,sizeof(fence),"v1 %ld 42 %ld 0",now-40,a.submit_time);
    assert(pick(&job,false)==0);
    /* Four out of eight reserved: four remain usable, five do not. */
    capacity[0]=8;waiter=job;waiter.job_id=55;
    meta c={0,now-7201,1024};waiter.details=&c;
    snprintf(aged,sizeof(aged),"v1 %ld\n55 %ld 0 4\n",now,c.submit_time);
    js.gres_per_node=4;assert(pick(&job,false)==0);
    js.gres_per_node=5;assert(pick(&job,false)==-1);
    js.gres_per_node=1;assert(pick(&owner,true)==-1);
    js.gres_per_node=4;assert(pick(&waiter,false)==0);
    waiter.pending=false;js.gres_per_node=5;assert(pick(&job,false)==0);
    waiter.pending=true;c.submit_time--;assert(pick(&job,false)==0);
    c.submit_time=now-7199;
    snprintf(aged,sizeof(aged),"v1 %ld\n55 %ld 0 4\n",now,c.submit_time);
    assert(pick(&job,false)==0);
    c.submit_time=now-7400;b.submit_time=now-7300;
    snprintf(aged,sizeof(aged),"v1 %ld\n55 %ld 0 4\n17 %ld 0 4\n",now,c.submit_time,b.submit_time);
    assert(pick(&job,false)==-1);
    js.gres_per_node=4;assert(pick(&job,false)==0);
    assert(pick(&waiter,false)==0);
    /* Cancellable, hard-limited MPS filler, never a second implicit loan. */
    assert(!lab_busy_fit(1,90,24,1,170,300));
    assert(lab_busy_fit(2,90,24,1,170,300));
    assert(lab_busy_fit(2,95,24,1,170,300));
    assert(lab_busy_fit(2,97,39,1,239,300));
    assert(!lab_busy_fit(2,98,24,1,170,300));
    assert(!lab_busy_fit(2,97,40,1,170,300));
    assert(!lab_busy_fit(2,97,24,1,240,300));
    assert(!lab_busy_fit(2,97,24,2,170,300));
    c.submit_time=now-8100;
    snprintf(aged,sizeof(aged),"v1 %ld\n55 %ld 0 4 %ld\n",now,c.submit_time,now+1100);
    allocated[0]=5;js.gres_per_node=2;
    job.time_limit=5;
    job.comment="LAB_VRAM=8;LAB_MPS=1;LAB_AUTO=1;";
    snprintf(slots,sizeof(slots),
      "v1 %ld %ld 1\n0 5 1 1 17000 118 300 45 777 118 45 1 1 2 97887 0 0 1 1 100000 90000 0 1 45 0\n",now,now);
    assert(pick(&job,false)==0);
    job.time_limit=7;assert(pick(&job,false)==-1);
    job.time_limit=5;allocated[0]=4;
    memcpy(strstr(slots,"0 5 1 1"),"0 4 1 1",7);
    assert(pick(&job,false)==-1);
    /* Multi-device reservation is one validated unit. */
    fake_demand=2;
    snprintf(aged,sizeof(aged),"v1 %ld\nG 55 %ld 3 2\n",now,c.submit_time);
    lab_aged_t ag=lab_aged_shares("gpub",now,&job);
    assert(ag.held[0]==2 && ag.held[1]==2 && !ag.loan_until[0]);
    ag=lab_aged_shares("gpub",now,&waiter);
    assert(ag.mine[0]==2 && ag.mine[1]==2);
    fake_demand=1;
    ag=lab_aged_shares("gpub",now,&job);
    assert(!ag.held[0] && !ag.held[1]);
    unsigned skipped=0;
    assert(lab_should_log(&job,"other",1,"same",now,&skipped));
    for(int i=0;i<1000;i++)assert(!lab_should_log(&job,"other",1,"same",now+59,&skipped));
    assert(lab_should_log(&job,"other",1,"same",now+60,&skipped) && skipped==1000);
    assert(lab_should_log(&job,"other",-1,"changed",now+61,&skipped) && skipped==0);
    assert(lab_should_log(&job,"other",-1,"second",now+61,&skipped));
    for(int i=0;i<58;i++)
        assert(!lab_should_log(&job,"other",-1,i%2?"second":"changed",now+61,&skipped));
    assert(lab_should_log(&job,"other",-2,"changed",now+61,&skipped) && skipped==58);
    assert(lab_should_log(&job,"other",0,"chosen",now+61,&skipped));
    assert(lab_should_log(&job,"other",-1,"changed",now+61,&skipped));
    job.details->submit_time++;
    assert(lab_should_log(&job,"other",-1,"changed",now+61,&skipped));
    job.details->submit_time--;
    assert(lab_should_log(&job,"other",-1,"changed",now+60,&skipped));
    /* A returning cohort must not authorize arbitrary mode changes. */
    aged[0]=0;
    memcpy(strstr(slots,"1 100000"),"6 100000",8);
    assert(pick(&job,false)==0);
    job.comment="LAB_VRAM=8;LAB_MPS=0;LAB_AUTO=1;";
    assert(pick(&job,false)==-1);
    job.comment="LAB_VRAM=8;LAB_MPS=1;LAB_AUTO=1;LAB_KEY=0123456789abcdef0123456789abcdef;";
    memcpy(strstr(slots,"6 100000"),"1 100000",8);
    memcpy(strstr(slots,"45 0\n"),"85 0\n",5);
    assert(pick(&job,false)==0);
    memcpy(strstr(slots,"1 100000"),"4 100000",8);
    memcpy(strstr(slots,"85 0\n"),"97 0\n",5);
    assert(pick(&job,false)==-1);
    snprintf(signal_record,sizeof(signal_record),"%ld %ld 0123456789abcdef0123456789abcdef 777:2:27 0:0:0 0:0:0 0:0:0\n",now,b.submit_time);
    assert(pick(&job,false)==0);
    memcpy(strstr(slots,"97 0\n"),"98 0\n",5);
    assert(pick(&job,false)==-1);
    memcpy(strstr(slots,"98 0\n"),"97 0\n",5);
    b.submit_time--;
    assert(pick(&job,false)==-1);
    return 0;
}
'''
