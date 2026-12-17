"""Exercise only local mock files, fake tools and an unprivileged C function."""

from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent
if not (ROOT / 'src').is_dir():
    ROOT = ROOT.parent
COMMANDS = ROOT / 'src/commands'
SAMPLE = 'GPU-' + '-'.join('a' * size for size in (8, 4, 4, 4, 12))


class MockMPS(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.env = dict(
            PATH=str(self.work) + ':/usr/bin:/bin',
            HOME=str(self.work),
            USER='fixture',
            SLURM_JOB_ID='200',
            SLURM_SHARDS_ON_NODE='2',
            GPU=SAMPLE,
            SLURM_GPUS_ON_NODE='1',
            WORK=str(self.work),
            LAB_ACL_LAYOUT='2',
        )
        self.put('sleep', 'exit 0')
        self.put('mock-squeue', 'echo "(null)"')
        self.put(
            'nvidia-smi',
            '''
        if [[ $* == *index,uuid* ]]; then echo "0,$GPU"; exit; fi
        case "${MODE:-ok}" in
          failed) exit 1;;
          empty) exit 0;;
          multiple) echo "$GPU, 32000"; echo "$GPU, 32000";;
          malformed) echo "$GPU, N/A";;
          *) echo "$GPU, 32000";;
        esac''',
        )
        self.put(
            'nvidia-cuda-mps-control',
            '''
        read -r cmd
        if [[ "$cmd" == quit ]]; then
          echo quit >> "$WORK/quit"
          case "$QUIT" in
             fail) exit 1;;
             ok) unlink "$CUDA_MPS_PIPE_DIRECTORY/control";;
          esac
        fi
        exit 0''',
        )
        self.put(
            'mock-python',
            '''
        if [[ "$2" == */lab-mps-git.py ]]; then
           echo "$CUDA_MPS_PINNED_DEVICE_MEM_LIMIT $3" > "$WORK/launched"
        fi''',
        )
        self.put('payload', 'touch "$WORK/fallback"')
        self.mount = self.work / 'storage'
        (self.mount / '.labmps_cache').mkdir(parents=True)
        self.pipe = self.work / ('mps-shared-' + SAMPLE[4:16])
        self.pipe.mkdir()
        self.ctrl = socket.socket(socket.AF_UNIX)
        self.addCleanup(self.ctrl.close)
        self.ctrl.bind(str(self.pipe / 'control'))
        (self.work / 'socket-list').write_text(
            'Num Ref Proto Flags Type St Inode Path\n' f'0 1 0 0 1 1 0 {self.pipe}/control\n'
        )

    def put(self, name, content):
        path = self.work / name
        path.write_text('#!/bin/bash\n' + content + '\n')
        path.chmod(0o700)

    def simulate(self, filename, arg, **overrides):
        content = (COMMANDS / filename).read_text()
        # Fence every path used by the fixtures under this temporary directory.
        content = (
            content.replace('/var/tmp/', '/tmp/')
            .replace('/usr/bin/nvidia-smi', 'nvidia-smi')
            .replace('/usr/bin/python3', 'mock-python')
            .replace('/opt/lab-slurm/25.11.9/bin/squeue', 'mock-squeue')
            .replace('/tmp/', str(self.work) + '/')
            .replace('/proc/self/cgroup', str(self.work / 'member'))
            .replace('/proc/net/unix', str(self.work / 'socket-list'))
            .replace('@@LOCAL_USER_ROOT@@', str(self.mount))
        )
        result = subprocess.run(
            ['/bin/bash', '-c', content, 'test', arg],
            cwd=self.work,
            env=dict(self.env, **overrides),
            capture_output=True,
            text=True,
            timeout=4,
        )
        self.assertFalse((self.work / 'fallback').exists())
        return result

    def inner(self, **overrides):
        return self.simulate('lab-shared-mps-inner.in', 'payload', **overrides)

    def test_shared_launch_checks(self):
        for mode in ('failed', 'empty', 'malformed', 'multiple'):
            with self.subTest(mode=mode):
                self.assertEqual(self.inner(MODE=mode).returncode, 75)
        for width in ('', '0', '8', 'NaN'):
            with self.subTest(width=width):
                self.assertEqual(self.inner(SLURM_SHARDS_ON_NODE=width).returncode, 2)
        self.assertFalse((self.work / 'launched').exists())

    def test_no_direct_fallback(self):
        (self.pipe / 'control').unlink()
        result = self.inner(LAB_MPS_ALLOW_FALLBACK='1')
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertFalse((self.work / 'launched').exists())

    def test_borrowed_cap_requires_exact_privileged_marker(self):
        self.put('mock-squeue', 'echo "$MARKER"')
        member = self.work / 'member'
        member.write_text('0::/slurm/job_200/step_batch/user')
        for count, cap, expected in [(1,8,8), (2,12,12), (1,12,4), (2,8,4), (3,12,4)]:
            mark = f'lv{count}:200:1700000000:gpua:0:3:123:1700000090'
            if count == 1 and cap == 8:
                mark = mark.replace(':0:3:',':0:2:')
            res = self.inner(MARKER=mark, SLURMD_NODENAME='gpua',
                             SLURM_SHARDS_ON_NODE='1', LAB_MPS_MEM_LIMIT=f'{cap}G')
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual((self.work/'launched').read_text().split()[0],f'0={expected}G')
        member.write_text('0::/slurm/job_201/step_batch/user')
        res = self.inner(MARKER='lv2:200:1700000000:gpua:0:3:123:1700000090',
                         SLURMD_NODENAME='gpua', SLURM_SHARDS_ON_NODE='1', LAB_MPS_MEM_LIMIT='12G')
        self.assertEqual(res.returncode,75)

    def test_shard_cap_and_custom_cache(self):
        result = self.inner(LAB_MPS_MEM_LIMIT='16G')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            (self.work / 'launched').read_text().strip(), f'0=8G {self.mount}/.labmps_cache/fixture'
        )
        result = self.inner(SLURM_SHARDS_ON_NODE='', LAB_MPS_MEM_LIMIT='4096M')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.work / 'launched').read_text().startswith("0=4096M "))

    def test_stop_requires_lock(self):
        self.put('flock', 'exit 1')
        result = self.simulate('lab-mps-daemons.sh', 'stop', QUIT='ok')
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((self.pipe / 'control').is_socket())
        self.assertFalse((self.work / 'quit').exists())

    def test_ensure_preserves_bound_socket_on_health_timeout(self):
        self.put('nvidia-cuda-mps-control', 'exit 1')
        result = self.simulate('lab-mps-daemons.sh', 'ensure')
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((self.pipe / 'control').is_socket())

    def test_stop_confirmation(self):
        for flag in ('fail', 'pending'):
            result = self.simulate('lab-mps-daemons.sh', 'stop', QUIT=flag)
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue((self.pipe / 'control').is_socket())
        self.assertEqual(self.simulate('lab-mps-daemons.sh', 'stop', QUIT='ok').returncode, 0)
        self.assertFalse((self.pipe / 'control').exists())


class Membership(unittest.TestCase):
    @unittest.skipUnless(shutil.which('cc'), 'requires a C compiler')
    def test_group_expansion(self):
        source = (ROOT / 'src/native/lab-mps-suid.c.in').read_text()
        start = source.index('long group_limit = sysconf')
        end = source.index('setup_acls_as_caller(caller_uid,', start)
        # Only compile the group list assembly, never invoke setgroups or change credentials.
        body = source[start:end]
        self.assertNotIn('setgroups(', body)
        code = (
            '''
        #include <limits.h>
        #include <stdio.h>
        #include <stdlib.h>
        #include <sys/types.h>
        #define sysconf(k) 128L
        static int need,with_mps;
        static int getgrouplist(const char *n,gid_t group,gid_t *out,int *size){
            if(*size<need){*size=need;return -1;}
            *size=need;
            for(int i=0;i<need;++i)out[i]=group+i;
            if(with_mps)out[need-1]=500;
            return need;
        }
        static int resolve(void){
            const char *caller_name="fixture";
            gid_t caller_gid=100,mps_gid=500;
        '''
            + body
            + '''
            int ok=(ngroups==need+!with_mps && groups[ngroups-1]==500);
            free(groups);
            return ok ? 0 : 2;
        }
        int main(){
            need=100;if(resolve()!=0)return 3;
            need=128;if(resolve()!=1)return 4;
            with_mps=1;if(resolve()!=0)return 5;
            need=129;if(resolve()!=1)return 6;
            return 0;
        }'''
        )
        with tempfile.TemporaryDirectory() as td:
            exe = Path(td) / 'groups'
            subprocess.run(
                ['cc', '-std=c11', '-x', 'c', '-o', exe, '-'],
                input=code,
                text=True,
                check=True,
                capture_output=True,
            )
            subprocess.run([exe], check=True, capture_output=True)


if __name__ == '__main__':
    unittest.main()
