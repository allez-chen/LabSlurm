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
            os.environ[checks.MARKER]=json.dumps([str(f)])
            checks.launch()
            self.assertNotIn(checks.MARKER,os.environ)
            f.unlink()
            os.environ[checks.MARKER]=json.dumps([str(f)])
            with self.assertRaises(PermissionError):
                checks.launch()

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
