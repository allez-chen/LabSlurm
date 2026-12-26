"""File preflight regressions. No Slurm or CUDA calls."""
import json,os,sys,tempfile,unittest,io,contextlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parent/'source'))
import lab_input_check as checks
import lab_candidate as candidate

class Inputs(unittest.TestCase):
    def test_detection(self):
        cmd=['python','main.py','--offline_bank','inputs/allegro12.pt',
             '--checkpoint=/shared/jobs/test/state.pth','--config','a.yaml',
             '--save','out.pt','--resume','latest','--data','token', '--input','https://invalid/a.pt']
        files,labels=checks.collect(['inputs/allegro12.pt','/a b.txt'],cmd,True)
        self.assertEqual(files,[os.path.join(os.getcwd(),'inputs/allegro12.pt'),
                                 '/a b.txt','/shared/jobs/test/state.pth',os.path.join(os.getcwd(),'a.yaml')])
        self.assertEqual(labels[0],'--input-file #1')
        self.assertNotIn('allegro',str(labels))
        self.assertEqual(checks.collect([],cmd,False),([],[]))
        self.assertEqual(checks.collect([],['sh','-c','run --input secret.pt'],True),([],[]))

    def test_bounded(self):
        for arg in (None,'/tmp', ['relative'], ['/t\x00'], ['/a\n'], ['/'+'x'*16384], ['/a']*33):
            with self.assertRaises(ValueError):
                checks.validate(arg)

    def test_nonregular_empty_file_symlink_and_swap(self):
        with tempfile.TemporaryDirectory() as temp:
            a=Path(temp,'a');a.touch()
            b=Path(temp,'b');b.touch()
            link=Path(temp,'link')
            fifo=Path(temp,'fifo');os.mkfifo(fifo)
            self.assertEqual(checks.probe([temp])[0],'input_type:1')
            self.assertEqual(checks.probe([str(fifo)])[0],'input_type:1')
            self.assertEqual(checks.probe([str(a),str(link)])[0],'input_missing:2')
            link.symlink_to(a)
            code,stamp=checks.probe([str(link)])
            self.assertEqual(code,'ok')
            self.assertEqual(checks.probe([str(link)],True,stamp)[0],'ok')
            link.unlink();link.symlink_to(b)
            self.assertEqual(checks.probe([str(link)],True,stamp)[0],'input_changed')

    def test_candidate_filter(self):
        args=SimpleNamespace(extra_dirs='',output='',dry_run=False,required_files=['/input.pt'],
                             file_labels=['--input-file #1'])
        nodes=['gpua','gpuc']
        out=io.StringIO()
        with patch.object(candidate,'request_check',return_value=SimpleNamespace(
                stdout=json.dumps(dict(zip(nodes,['mps_input:1','paired']))))) as call, contextlib.redirect_stdout(out):
            self.assertEqual(candidate.eligible('bin',nodes,args,[],['python','app.py'],nodes),nodes[1:])
            self.assertEqual(call.call_args.args[1]['files'],args.required_files)
        self.assertIn('--input-file #1',out.getvalue())
        self.assertNotIn('/input.pt',out.getvalue())

    def test_launch(self):
        with tempfile.TemporaryDirectory() as temp,patch.dict(os.environ,{}),patch.object(os,'getresuid',return_value=(932,)*3):
            f=Path(temp,'test.pt')
            f.touch()
            os.environ[checks.DIRECTORIES]=json.dumps([temp])
            checks.launch()
            self.assertNotIn(checks.DIRECTORIES,os.environ)
            os.environ[checks.DIRECTORIES]=json.dumps([str(f)])
            with self.assertRaises(PermissionError):
                checks.launch()
            os.environ[checks.MARKER]=json.dumps([str(f)])
            checks.launch()
            self.assertNotIn(checks.MARKER,os.environ)
            f.unlink()
            os.environ[checks.MARKER]=json.dumps([str(f)])
            with self.assertRaises(PermissionError):
                checks.launch()

    def test_update_preserves_manifest_across_gpu_modes(self):
        from test_plan import dry
        import lab_update
        for mode in ([], ['--no-mps'], ['--exclusive-gpu'], ['--gpus', '2']):
            req = dry('source', '--input-file', '/data/check.pt', '--extra-dirs',
                      '/data/one:/data/two', '--out-dir', '/data/new/%j', *mode)
            body = dict(req, origin=dict(node='gpua', user='test', uid=10012), environment={})
            mps_nodes = ['gpub'] if req['use_mps'] else []
            with patch.object(lab_update.lab_candidate, 'inspect_nodes',
                              return_value={'gpub': 'input_missing:1'}) as inspect:
                self.assertEqual(lab_update.candidates(body, ['gpub'], mps_nodes, False), [])
                data = json.loads(inspect.call_args.args[-1])
                self.assertEqual(data['files'], ['/data/check.pt'])
                self.assertEqual(data['inputs'], ['/data/one', '/data/two'])
                self.assertEqual(data['dirs'], ['/data/new/%j'])
                self.assertTrue(data['input_dirs'])
            body.pop('required_file_count')
            files, extra, typed = checks.manifest(body)
            self.assertFalse(typed)
            self.assertEqual(files + extra, ['/data/check.pt', '/data/one', '/data/two'])
            self.assertEqual(bool(files), req['use_mps'])

    def test_bound_launch_rechecks_required_files_and_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            f=Path(tmp)/'input.pt'
            f.touch()
            req=dict(cmd=['train'], storage_paths=['/fixture/test/input.pt', '/fixture/test'],
                     required_file_count=1)
            def translate(path):
                return path.replace('/fixture/test', tmp)
            data=checks.manifest(req)
            checks.check_launch(data,translate)
            with self.assertRaises(PermissionError):
                checks.check_launch(([],[str(f)],True),str)
            f.unlink()
            with self.assertRaises(PermissionError):
                checks.check_launch(data,translate)
            f.mkdir()
            with self.assertRaises(PermissionError):
                checks.check_launch(data,translate)
            for count in (-1,3,False,None):
                self.assertRaises(ValueError, checks.manifest, dict(req,required_file_count=count))
            self.assertEqual(checks.manifest(dict(cmd=['train'])),([],[],False))

    def test_broker_seals_ordinary_input_count(self):
        import test_plan as harness
        req = harness.dry('source','--no-mps','--input-file','/data/weights.pt')
        sealed=[]
        def seal(key,ctx,value):
            sealed.append(json.loads(value))
            return 'mock'
        with patch.object(harness.stub,'seal',side_effect=seal):
            self.assertEqual(harness.broker('source',req)[0],0)
            self.assertEqual(sealed[0]['required_file_count'],1)
            self.assertEqual(sealed[0]['storage_paths'],['/data/weights.pt'])
            self.assertNotEqual(harness.broker('source',dict(req,required_file_count=2))[0],0)
            self.assertEqual(len(sealed),1)

    def test_envelope(self):
        from test_plan import dry,broker
        req=dry('source','--input-file','/shared/jobs/demo/inputs/allegro12.pt')
        self.assertTrue(any(a.startswith(checks.MARKER+'=') for a in req['cmd']))
        import lab_storage_gate as gate
        with patch.object(gate, 'unavailable',return_value=False) as check:
            self.assertEqual(broker('source',req)[0],0)
            check.assert_called_once_with([gate.ROOTS['/shared']])
        with patch.object(gate, 'unavailable',return_value=True):
            with self.assertRaises(gate.drain.SubmissionDenied):
                broker('source',req)
        req=dry('source','--no-mps')
        self.assertFalse(any(a.startswith(checks.MARKER+'=') for a in req['cmd']))

if __name__=='__main__':unittest.main()
