"""Offline MPS evidence replay; no GPU, training files or live Slurm."""
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent / 'source'))
import lab_xid as xid
import lab_failure_feed as feed
import lab_job_events as events

T = 1700000000
NODE = events.NODES[0]


def incident(source='3220', victim='3347', card='private-device', t=T, node=NODE):
    def roles(role):
        return {(node, t, 'xid_' + role + ':31'), (node, t, xid.tag(card, t*10**6, role))}
    return {source: roles('fatal'), victim: roles('impact')}


def row(job, **changes):
    values = dict(j=int(job), node=NODE, st='FAILED', exit='0:6', reason='None', failed='',
                  owner='demo', acct='u_demo', uid='1001', start=T-490, sub=T-500,
                  end=T+4, restarts=0, profile='work1', family='name1')
    values.update(changes)
    return values


def recovery():
    # Fixture for the controller's site-specific account alias registry.
    if 'lab_billing_identity' not in sys.modules:
        with patch.object(Path, 'read_text', return_value='{"billing_aliases":{}}'):
            __import__('lab_billing_identity')
    import lab_recovery
    return lab_recovery


class Xid31Tests(unittest.TestCase):
    def test_node_to_credit(self):
        stamp = time.strftime('[%Y-%m-%d %H:%M:%S', time.localtime(T))
        lines = [stamp+'.925 Server 77] Client {PID: 11, Context: 2} encountered a fatal GPU error.',
                 stamp+'.926 Server 77] Client {PID: 22, Context ID: 1} on device 0 to be torn down']
        before = {'hist': [[T-11, {'card': [[11,'3220',True],[22,'3347',True],[33,'9',True]]}]]}
        kernel = [dict(MESSAGE='NVRM: Xid (PCI:0000:01:00): 31, pid=11, name=python',
                       __REALTIME_TIMESTAMP=T*1000000+926017)]
        with patch.object(feed,'mps_tail',return_value=lines):
            snap = feed.update(before, {}, kernel, {'0000:01:00':'card'}, T+6)
        signals = {}
        for j,t,k in snap['events'] + snap['links']:
            signals.setdefault(j,set()).add((NODE,t,k))
        self.assertNotIn('card',json.dumps(snap['links']))
        proof = events.confirmed(signals)
        self.assertTrue(events.machine(row(3347),proof))
        self.assertFalse(events.machine(row(3220, exit='1:0'),proof))
        self.assertFalse(events.machine(row(9),proof))
        self.assertFalse(events.mps_fault(row(3347),proof))

    def test_ambiguous_untrusted_or_unrelated(self):
        for node,when,kind in [(NODE,T,'lab-cancel'),(NODE,T,'xid_pid:31'),(NODE,T,'xid_fatal:31'),
                               (NODE,T+3,'host_oom:1'),(NODE,T+4,'diag:1:cuda_oom')]:
            s=incident()
            s['3347'].add((node,when,kind))
            self.assertFalse(events.machine(row(3347),events.confirmed(s)))
        for other in [incident(card='b'),incident(t=T-1),incident(node=events.NODES[1])]:
            s=incident()
            s['3220']=other['3220']
            self.assertFalse(events.machine(row(3347),events.confirmed(s)))
        self.assertFalse(events.machine(row(3347),events.confirmed({'3347':incident()['3347']})))
        s=incident()
        s['10']=s['3220']
        self.assertFalse(events.machine(row(3347),events.confirmed(s)))
        legacy={'3347':{(NODE,T,'xid_impact:31')},'3220':{(NODE,T,'xid_fatal:31')}}
        self.assertFalse(events.machine(row(3347),events.confirmed(legacy)))

    def test_terminal_and_attempt_boundaries(self):
        proof=events.confirmed(incident())
        for changes in [dict(st='TIMEOUT'),dict(st='CANCELLED'),dict(st='OUT_OF_MEMORY'),
                        dict(reason='OutOfMemory'),dict(start=T+1),dict(end=T+31),dict(end=T-1),
                        dict(node=events.NODES[1]),dict(start=0)]:
            self.assertFalse(events.machine(row(3347, **changes),proof))
        self.assertTrue(events.machine(row(3347,end=T+30),proof))

    def test_credit_once_without_preemption(self):
        rec = recovery()
        proof=events.confirmed(incident())
        state={}
        rows=[row(3347),row(3220)]
        self.assertEqual(rec.reconcile(state,rows,{},T+10,T-900,proof),[])
        self.assertEqual(len(state['events']),1)
        self.assertIsNone(rec.eligible(state,'other','u_other',T+12,{},proof,T-900))
        credit=rec.eligible(state,'demo','u_demo',T+12,{},proof,T-900)
        self.assertEqual(credit['job'],3347)
        self.assertIn('--nice=-20000',rec.flags(credit,T+12,[NODE],{}))
        new=row(4000,st='PENDING',sub=T+605,start=0,end=0)
        queue={4000:dict(acct='u_demo',uid='1001',sub=T+605,hold=False,nice=0,st='PD',priority=100)}
        for _ in range(2):
            ops=rec.reconcile(state,rows+[new],queue,T+610,T-900,proof)
            self.assertTrue(all(j['new']==4000 for j,_ in ops))
        self.assertEqual(credit['new'],4000)
        self.assertIsNone(rec.eligible(state,'demo','u_demo',T+620,{},proof,T-900))
        self.assertEqual(len(state['events']),1)

    def test_private_history_and_repeat(self):
        rec = recovery()
        s=incident()
        s.update(incident('4001','4002','other',T+100,events.NODES[1]))
        rows=[row(3220),row(3347,profile='victim'),row(4001,node=events.NODES[1],end=T+102),
              row(4002,node=events.NODES[1],end=T+104,profile='other')]
        with tempfile.TemporaryDirectory() as d, patch.object(rec,'ROOT',Path(d)):
            for _ in range(2):
                rec.update_xid_history(rows,s,T+110)
            p=Path(d)/'xid31.json'
            data=json.loads(p.read_text())
            self.assertEqual(len(data),4)
            self.assertFalse(p.stat().st_mode & 0o077)
            for private in ['private-device','u_demo','demo','PID:','python','/home/']:
                self.assertNotIn(private,p.read_text())
            result=xid.report(data,'3220')
            self.assertEqual(len(result['incidents']),1)
            same=result['related']['profile'][0]
            self.assertEqual(len(same['first_report_cards']),2)
            self.assertEqual(same['first_reports'],['3220','4001'])
            self.assertEqual(result['related']['card'][0]['impacted'],['3347'])
            rec.update_xid_history(rows,s,T+xid.RETENTION+101)
            self.assertEqual(json.loads(p.read_text()),[])

    def test_unmatched_pid_and_peer_are_observations_only(self):
        s={'3079':[(NODE,T,'xid_pid:31')], '3285':[(NODE,T,'xid_peer:31')]}
        rows=[row(3079),row(3285)]
        self.assertEqual(len(list(xid.observations(rows,s,events.NODES))),2)
        self.assertFalse(xid.impact_proofs(s,events.NODES))
        self.assertFalse(list(xid.observations(rows+rows,s,events.NODES)))

    def test_submit_before_timer_fresh_failure_only(self):
        rec = recovery()
        proof=events.confirmed(incident())
        hold={'3347':dict(owner='demo',account='u_demo',node=NODE,end=T+4)}
        for status in ['CANCELLED','FAILED']:
            with tempfile.TemporaryDirectory() as d:
                root=Path(d)
                (root/'start').write_text(str(T-3600))
                with patch.object(rec,'ROOT',root), patch.object(rec,'PROOF',root/'proof'), patch.object(rec,'START',root/'start'), \
                        patch.object(rec,'primary',return_value=True),patch.object(rec.time,'time',return_value=T+6), \
                        patch.object(rec,'confirmed',return_value=proof),patch.object(rec,'gpu_retries',return_value=hold), \
                        patch.object(rec,'getq',return_value={}),patch.object(rec,'recent_rows',return_value=[row(3347,st=status)]), \
                        patch.object(rec.subprocess,'run') as run:
                    run.return_value=rec.subprocess.CompletedProcess([],0,'Submitted batch job 5001','')
                    rec.submit(['sbatch','--arg'],'script','demo','u_demo',[NODE],{})
                    opts=run.call_args.args[0]
                    self.assertEqual('--nice=-20000' in opts,status=='FAILED')
                    self.assertEqual(run.call_count,1)
                    if status=='FAILED':
                        self.assertIn('--extra=lab-recovery-3347-'+str(T+4),opts)
                        rec.submit(['sbatch','--arg'],'script','demo','u_demo',[NODE],{})
                        self.assertEqual(run.call_args.args[0],['sbatch','--arg'])

    def test_sibling_pid_not_compensated_and_same_second_independent_events(self):
        s=incident()
        s['3220'] |= s['3347']
        self.assertFalse(events.machine(row(3220),events.confirmed(s)))
        s=incident()
        s.update(incident('31','32','second-device'))
        proof=events.confirmed(s)
        for job in ['3347','32']:
            self.assertTrue(events.machine(row(job),proof))
        for job in ['3220','31']:
            self.assertFalse(events.machine(row(job),proof))
        self.assertFalse(events.machine(row(3347,st='CANCELLED'),proof))

    def test_history_is_not_evidence(self):
        rows = [row(3220),row(3347)]
        data = xid.merge([],xid.observations(rows,incident(),events.NODES),T+5)
        with patch.object(xid,'LIMIT',1):
            self.assertEqual(len(xid.merge(data,[],T+5)),1)
        self.assertFalse(events.machine(row(3347),events.confirmed({})))
        self.assertNotIn('impact31',json.dumps(xid.report(data)))

    def test_real_retry_grant_with_auto_cpu(self):
        """Pass a real broker ticket and proof file to the compiled Slurm predicate."""
        import re
        import subprocess
        import lab_cpu as cpu
        import lab_cpu_agent as agent
        rec = recovery()
        raw=(Path(__file__).parent/'render/build-input/slurm/cons_tres/retry.h').read_text()
        uid=re.search(r'j->user_id==([0-9]+)',raw)[1]
        old=row(3347,uid=uid)
        state={}
        proof=events.confirmed(incident())
        rec.reconcile(state,[row(3220),old],{},T+8,T-900,proof)
        e=next(iter(state['events'].values()))
        marker=cpu.tag(b'test','u_demo','f'*32,'a'*32,2,True)
        sb=['/opt/slurm/sbatch','-N','1','-J','new_name','--extra='+marker,'--qos=q_demo',
            '--comment=LAB_OWNER=demo;LAB_TARGET=auto;LAB_MPS=1;LAB_VRAM=12;LAB_AUTO=1;LAB_KEY='+'f'*32+';']
        args=rec.recovery_command(sb,rec.flags(e,T+9,[NODE],{}))
        extra,=[arg[8:] for arg in args if arg.startswith('--extra=')]
        line=' '.join(args)
        self.assertEqual(agent.trailing_marker(line),marker)
        self.assertEqual(cpu.verify(agent._RECOVERY_EXTRA.fullmatch(extra)[1],b'test','u_demo','f'*32,2),
                         (True,'a'*32))
        self.assertEqual(args[-1],sb[-1])
        r=rec.parse('|'.join(['5029','u_demo','_labdispatch',uid,'PENDING','2026-12-24T21:01:03',
            'Unknown','Unknown','0','','','Priority','0:0','gres/shard=3','new_name',line]))
        self.assertEqual(r['ticket'],'3347.'+str(T+4))
        program=r"""
#define _POSIX_C_SOURCE 200809L
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <stdio.h>
#include <stdbool.h>
typedef struct {long submit_time;} meta;
typedef struct {unsigned job_id,user_id; char *account,*comment,*user_name,*name,*extra;
                int restart_cnt;meta *details;} job_record_t;
static int lab_read(const char *path,char *buf,size_t len){
    if(strcmp(path,"/run/lab-mps-credit/confirmed")) return 0;
    FILE *f=fopen("confirmed","r"); if(!f)return 0;
    size_t n=fread(buf,1,len-1,f);buf[n]=0;fclose(f);return n;
}
""" + raw[:raw.index('static unsigned lab_mask')] + r"""
int main(int argc,char **argv){
    retry_grant before={.job=3347,.end=1700000004,.account="u_demo",.owner="demo"};
    snprintf(before.node,sizeof(before.node),"%s",argv[1]);
    meta details={.submit_time=1700000009};
    job_record_t job={.job_id=5029,.user_id=atoi(argv[2]),.account=argv[3],
                      .name="new_name",.comment=argv[4],.extra=argv[5],.details=&details};
    retry_grant who={0};
    return lab_identity(&job,&who) && lab_matches(&before,&who,&job) ? 0 : 1;
}
"""
        with tempfile.TemporaryDirectory() as tmp,patch.object(rec,'PROOF',Path(tmp)/'confirmed'):
            p=Path(tmp)/'test.c'
            p.write_text(program)
            subprocess.run(['cc','-std=c11','-Werror=implicit-function-declaration',str(p),'-o',tmp+'/test'],check=True)
            def accepts(key=extra,account='u_demo',node=NODE,client=uid):
                return subprocess.run([tmp+'/test',node,client,account,args[-1][10:],key],cwd=tmp).returncode==0
            self.assertFalse(accepts())
            rec.publish_grants(state,T+8)
            self.assertEqual(rec.PROOF.read_text(),f"3347|{NODE}|{T+4}\n")
            self.assertTrue(accepts())
            self.assertFalse(accepts(extra+'x'))
            self.assertFalse(accepts(extra.replace('3347','3220')))
            self.assertFalse(accepts(account='u_other'))
            self.assertFalse(accepts(client='1034'))
            self.assertFalse(accepts(node=events.NODES[1]))
            rec.publish_grants(state,T+4+rec.DELAY)
            self.assertFalse(accepts())

    def test_late_evidence_skips_old_queue_and_only_boosts_first_new_job(self):
        rec = recovery()
        pending = [row(3300,st='PENDING',sub=T-2,start=0,end=0),
                   row(3351,st='PENDING',sub=T+7,start=0,end=0),
                   row(3352,st='PENDING',sub=T+8,start=0,end=0)]
        queue = {r['j']:dict(acct=r['acct'],uid=r['uid'],sub=r['sub'],hold=False,
                             nice=0,st='PD',priority=1) for r in pending}
        rows = [row(3220),row(3347)] + pending
        state = {}
        self.assertEqual(rec.reconcile(state,rows,queue,T+9,T-3600,set()),[])
        proof=events.confirmed(incident())
        ops=rec.reconcile(state,rows,queue,T+13,T-3600,proof)
        self.assertEqual([(item['new'],item['phase'],nice) for item,nice in ops],[(3351,'early',rec.BOOST)])
        queue[3351]['nice']=rec.BOOST
        self.assertFalse(rec.reconcile(state,rows,queue,T+16,T-3600,proof))
        self.assertIsNone(rec.eligible(state,'demo','u_demo',T+605,{},proof,T-3600))

    def test_recovery_on_standby_uses_existing_ticket(self):
        rec = recovery()
        first=row(3351,sub=T+11,start=0,end=0,st='PENDING',ticket=f'3347.{T+4}')
        other=row(3352,sub=T+12,start=0,end=0,st='PENDING')
        state={}
        rec.reconcile(state,[other,first,row(3347)],{},T+15,T-100,events.confirmed(incident()))
        self.assertEqual(state['events'][first['ticket']]['new'],3351)
        self.assertIsNone(rec.eligible(state,'demo','u_demo',T+22,{},set(),T-100))
