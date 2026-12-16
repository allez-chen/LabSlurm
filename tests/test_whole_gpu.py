"""Offline queue and native placement tests. No Slurm daemon or GPU required."""
import json
import os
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
            self.devices[n] = dict(probe_ok=True, apps_query_ok=True, timestamp=NOW,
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
        self.assertEqual(self.choose(holds={('gpub', 1)})['gpua']['index'], 1)

    def test_slowest_occupant_and_predictions(self):
        profiles = {'1.gpub.1': dict(seconds=600, grade='high')}
        self.assertEqual(self.choose(profiles=profiles)['gpub']['index'], 0)
        profiles['1.gpub.1']['grade'] = 'shadow'
        self.assertEqual(self.choose(profiles=profiles)['gpub']['index'], 1)
        self.live['5'] = dict(self.live['2'], limit='120')
        self.alloc['gpub', 1]['user_jobs'].append(dict(id='5'))
        self.assertEqual(self.choose()['gpub']['index'], 0)

    def test_ineligible_and_missing_samples(self):
        self.assertEqual(self.choose(holds={('gpub',1)})['gpub']['index'], 0)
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
        g = dict(uuid='card', legacy_pids=[dict(pid=99)], legacy_proof={})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'lease.json'
            path.write_text(json.dumps(dict(pid=99)))
            with patch.object(lab_gpu_admit, 'LEASE', path), patch.object(
                    lab_gpu_admit, 'eligible_contexts', side_effect=[{'card'}, set()]):
                apply_contexts([g], {})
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

    def test_vram_advisory(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(lab_plan, 'STATE', Path(tmp)):
            for n, hw in lab_plan.HARDWARE.items():
                for ext, result in [(0, 3), (1, 0), (2, 3), (-1, 0)]:
                    Path(tmp, n+'.slots').write_text(
                        f'v1 {NOW} {NOW} 1\n0 0 0 0 95000 12 300 1 0 0 0 0 0 0 97887 0 0 0 0 0 0 0 1 -1 {ext}\n')
                    self.assertEqual(lab_plan.read_fit(n, hw[0]//4, 4, False, NOW), result)


class Native(unittest.TestCase):
    def test_real_picker(self):
        # Compile the rendered picker with synthetic Slurm records and a memory-only feed.
        headers = HERE / 'render/build-input/slurm/cons_tres'
        text = (headers / 'lab_dispatch.h').read_text()
        parts = [
            text[text.index('static int lab_option'):text.index('static int lab_read')],
            text[text.index('#define LAB_SLICE_GIB'):text.index('#include "limit.h"')],
            text[text.index('#include "ram_floor.h"'):text.index('static bool lab_active')],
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
#define LAB_RETRY_SECONDS 600
#define LAB_RETRIES 2
enum {WAIT_RESOURCES,WAIT_PRIORITY,WAIT_NO_REASON,WAIT_TIME,WAIT_NODE_NOT_AVAIL};
typedef struct {long begin_time, submit_time; uint64_t pn_min_memory;} meta;
#define NO_VAL16 65534
typedef struct {uint16_t over_time_limit;} part;
static struct {uint16_t over_time_limit, kill_wait;} slurm_conf={0,30};
typedef struct {unsigned job_id,priority,user_id,state_reason,time_limit; meta *details;
                char *comment; bool pending; part *part_ptr;} job_record_t;
typedef struct {int topo_cnt; uint64_t *topo_gres_cnt_alloc,*topo_gres_cnt_avail; int *gres_bit_alloc;} gres_node_state_t;
typedef struct {uint64_t gres_per_node;} gres_job_state_t;
typedef struct {void *gres_data;} gres;
typedef struct {gres *gres_state_node,*gres_state_job;} sock_gres_t;
typedef struct {int index,units,mps; char *node; unsigned job;} retry_grant;
static job_record_t owner;
static char slots[1024], fence[128];
static int held;
static int lab_read(const char *p,char *out,size_t n) {
    char *s=strstr(p,"whole.")?fence:strstr(p,".slots")?slots:"";
    return snprintf(out,n,"%s",s);
}
static int lab_load_grants(retry_grant *r) {
    r[0]=(retry_grant){0,held,1,"gpub",3};return held?1:0;
}
static job_record_t *find_job_record(unsigned id){return id==owner.job_id?&owner:NULL;}
#define lab_allowed_cards(j,n) (~0U)
#define IS_JOB_PENDING(x) ((x)->pending)
#define IS_JOB_COMPLETING(x) false
#define lab_present(a,b) true
#define lab_identity(a,b) false
#define lab_match(a,b,c,d,e) false
#define lab_pick_grant(a,b,c,d,e,f) ((void)(c),-1)
#define bit_size(b) 32
#define bit_test(b,i) false
#define info(...) ((void)0)
'''

CASES = r'''
int main(void) {
    long now=time(NULL);
    meta a={0,now-1900,1024}, b={0,now-60,1024};
    owner=(job_record_t){42,500,931,WAIT_RESOURCES,60,&a,"LAB_VRAM=96;LAB_AUTO=1;LAB_MPS=0;",true};
    job_record_t job={17,200,931,WAIT_RESOURCES,10,&b,"LAB_VRAM=4;LAB_AUTO=1;LAB_MPS=1;",true};
    uint64_t allocated[]={0,1}, capacity[]={24,24};
    gres_node_state_t ns={2,allocated,capacity,NULL};
    gres_job_state_t js={1};
    gres gs={&ns}, req={&js};sock_gres_t sg={&gs,&req};
    #define pick(j,whole) lab_choose(&sg,j,"gpub",whole,0)
    #define feed(count,unused,external) snprintf(slots,sizeof(slots), \
      "v1 %ld %ld %d\n0 0 0 0 %d 10 300 0 1 10 0 0 1 2 97887 0 0 1 0 100000 90000 0 1 -1 %d\n" \
      "1 1 1 1 2000 70 300 25 1 70 25 1 1 2 97887 0 1 1 1 100000 90000 0 1 25 0\n", \
      now,now,count,unused,external)
    #define guard() snprintf(fence,sizeof(fence),"v1 %ld 42 %ld 0",now,a.submit_time)
    feed(1,95000,0);
    assert(pick(&owner,true)==0);
    feed(1,95000,1); assert(pick(&owner,true)==-1);
    feed(1,95000,2); assert(pick(&owner,true)==0);
    feed(1,5000,1); assert(pick(&job,false)==-1);
    feed(1,5000,0); assert(pick(&job,false)==0);
    held=1;assert(pick(&owner,true)==-1);
    held=0;feed(2,95000,0);
    assert(pick(&job,false)==0);
    job.priority=900; /* A small job ahead of the whole request. */
    a.submit_time=now;guard();assert(pick(&job,false)==1);
    a.submit_time=now-601;guard();assert(pick(&job,false)==1);
    a.submit_time=now-1801;guard();assert(pick(&job,false)==1);
    feed(1,95000,0);
    assert(pick(&job,false)==-1);
    assert(pick(&owner,true)==0);
    owner.pending=false;assert(pick(&job,false)==0);
    owner.pending=true;a.submit_time++;assert(pick(&job,false)==0);
    guard();a.begin_time=now+3600;assert(pick(&job,false)==-1);
    owner.state_reason=WAIT_TIME;assert(pick(&job,false)==0);
    slurm_conf.over_time_limit=5;assert(pick(&job,false)==-1);
    slurm_conf.over_time_limit=0;
    job.time_limit=31;assert(pick(&job,false)==-1);
    job.time_limit=0;assert(pick(&job,false)==-1);
    job.time_limit=10;a.begin_time=now+620;assert(pick(&job,false)==-1);
    a.begin_time=0;snprintf(fence,sizeof(fence),"v1 %ld 42 %ld 0",now-40,a.submit_time);
    assert(pick(&job,false)==0);
    return 0;
}
'''
