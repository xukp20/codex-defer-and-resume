import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
import uuid


SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "defer-and-resume" / "scripts"


class BackgroundOnlyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.env = dict(os.environ, CODEX_DEFER_RUNTIME=self.temp.name, CODEX_THREAD_ID='test-background-only')

    def tearDown(self):
        # Cancel unfinished workers before removing their isolated task state.
        for p in Path(self.temp.name).rglob('metadata.json'):
            task = p.parent
            if not (task / 'result.json').exists():
                self.cli('cancel', '--task-dir', str(task))
        self.temp.cleanup()

    def cli(self, *args):
        r = subprocess.run([sys.executable, str(SCRIPTS / 'defer.py'), *args], capture_output=True, text=True, env=self.env, timeout=5, check=True)
        return json.loads(r.stdout)

    def start(self, code, no_hook=True, timeout=None):
        args = ['start', '--name', 'isolated-test']
        if no_hook:
            args.append('--no-hook')
        if timeout is not None:
            args.extend(['--timeout', str(timeout)])
        args.extend(['--', sys.executable, '-c', code])
        return Path(self.cli(*args)['task_dir'])

    def result(self, task):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if (task / 'result.json').exists():
                return json.loads((task / 'result.json').read_text())
            time.sleep(0.02)
        self.fail('worker did not finish')

    def test_no_hook_returns_while_worker_runs_and_stays_silent_after_completion(self):
        task = self.start("import time; time.sleep(0.6); print('finished')")
        self.assertFalse((task / 'result.json').exists())
        self.assertEqual(self.result(task)['exit_code'], 0)
        self.assertIn('finished', (task / 'output.log').read_text())
        self.assertNotIn('notification', self.cli('status', '--task-dir', str(task)))

    @unittest.skipUnless(os.name == 'posix', 'test uses a local executable')
    def test_default_start_returns_before_completion_and_resumes_owner(self):
        self.fake_queue()
        task = self.start("import time; time.sleep(0.5); print('done')", no_hook=False)
        self.assertFalse((task / 'result.json').exists())
        self.assertEqual(self.notification(task)['state'], 'accepted')
        args = json.loads((Path(self.temp.name) / 'sent').read_text())
        self.assertEqual(args[args.index('--mode') + 1], 'queue')
        self.assertEqual(args[args.index('--thread') + 1], self.env['CODEX_THREAD_ID'])
        request = self.notification(task)['request_id']
        self.assertIn('inbox --request-id ' + request, args[args.index('--message') + 1])
        self.assertEqual(self.cli('inbox', '--request-id', request)[0]['result'], str(task / 'result.json'))
        self.assertEqual(self.cli('inspect', '--task-dir', str(task))['notify']['state'], 'accepted')

    def test_missing_transport_cannot_silently_lose_wake(self):
        self.env.update(CODEX_THREAD_ID=str(uuid.uuid4()), PATH=self.temp.name)
        with self.assertRaises(subprocess.CalledProcessError):
            self.start("print('no')", no_hook=False)
        self.assertFalse(list(Path(self.temp.name).rglob('metadata.json')))

    def test_background_timeout_and_cancel_preserve_result_handling(self):
        task = self.start('import time; time.sleep(10)', timeout=0.1)
        self.assertEqual(self.result(task)['exit_code'], 124)
        task = self.start('import time; time.sleep(10)')
        self.cli('cancel', '--task-dir', str(task))
        self.assertEqual(self.result(task)['exit_code'], 130)

    def fake_queue(self):
        # Use an isolated executable path. Never send live messages from tests.
        self.env.update(CODEX_THREAD_ID=str(uuid.uuid4()), PATH=self.temp.name)
        executable = Path(self.temp.name) / 'hmux'
        executable.write_text(f'#!{sys.executable}\n' + """
import json, os, sys
args = sys.argv
from pathlib import Path
root = Path(os.environ['PATH'])
owner = args[args.index('--thread') + 1]
request = lambda row: row[row.index('--request-id') + 1]
if 'list' in args:
    if 'FAIL_LIST' in os.environ:
        sys.exit(1)
    rows = [json.loads(line) for line in (root / 'sent').read_text().splitlines()]
    print(json.dumps(dict(threadId=owner, data=[
        dict(clientUserMessageId=request(row), queuedSubmissionId='sub-' + request(row),
             preview=row[row.index('--message') + 1][:120])
        for row in rows if not (root / request(row)).exists()])))
else:
    with (root / 'sent').open('a') as out:
        print(json.dumps(args), file=out)
    print(json.dumps(dict(accepted='FAIL_SEND' not in os.environ,
        queuedSubmissionId='sub-' + request(args), requestId=request(args), threadId=owner)))
""")
        executable.chmod(0o700)

    def notification(self, task):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            path = task / 'notify.json'
            if path.exists():
                receipt = json.loads(path.read_text())
                if receipt['state'] != 'sending':
                    return receipt
            time.sleep(0.04)
        self.fail('no notification receipt')

    @unittest.skipUnless(os.name == 'posix', 'test uses a local executable')
    def test_notify_batches_current_thread_and_skips_cancelled(self):
        self.fake_queue()
        def timer(seconds):
            return Path(self.cli('start', '--notify', '--name', 'private-name', '--after', str(seconds))['task_dir'])
        cancelled = timer(30)
        self.cli('cancel', '--task-dir', str(cancelled))
        first, second = timer(0.2), timer(0.2)
        a, b = self.notification(first), self.notification(second)
        self.assertEqual(a['state'], 'accepted')
        self.assertEqual(a['request_id'], b['request_id'])
        args = json.loads((Path(self.temp.name) / 'sent').read_text())
        self.assertEqual(args[args.index('--mode') + 1], 'queue')
        self.assertEqual(args[args.index('--thread') + 1], self.env['CODEX_THREAD_ID'])
        msg = args[args.index('--message') + 1]
        results = self.cli('inbox', '--request-id', a['request_id'])
        self.assertEqual({row['result'] for row in results}, {str(t / 'result.json') for t in (first, second)})
        self.assertNotIn(cancelled.name, msg)
        self.assertNotIn('private-name', msg)
        self.assertEqual(self.result(cancelled)['exit_code'], 130)

    @unittest.skipUnless(os.name == 'posix', 'test uses a local executable')
    def test_staggered_failure_timeout_and_next_wake(self):
        self.fake_queue()
        first = self.start("print('finished')", no_hook=False)
        request = self.notification(first)['request_id']
        # Only start these after the first message has been accepted.
        failed = self.start('raise SystemExit(8)', no_hook=False)
        late = self.start('import time; time.sleep(10)', no_hook=False, timeout=0.1)
        for task in (failed, late):
            receipt = self.notification(task)
            self.assertTrue(receipt['joined'])
            self.assertEqual(receipt['request_id'], request)
        sent = Path(self.temp.name) / 'sent'
        self.assertEqual(len(sent.read_text().splitlines()), 1)
        batch = self.cli('inbox', '--request-id', request)
        self.assertEqual(sorted(r['exit_code'] for r in batch), [0, 8, 124])
        self.assertEqual(sum(r['timed_out'] for r in batch), 1)
        self.cli('ack', '--task-dir', str(first))
        self.assertEqual(len(self.cli('inbox', '--request-id', request)), 2)

        # The fake queue still shows the original message. A sealed batch
        # must not absorb anything arriving after the reader took it.
        next_task = self.start('pass', no_hook=False)
        next_id = self.notification(next_task)['request_id']
        self.assertNotEqual(next_id, request)
        self.assertEqual(len(sent.read_text().splitlines()), 2)
        self.assertEqual(len(self.cli('inbox', '--request-id', request)), 2)
        self.assertEqual(len(self.cli('inbox', '--request-id', next_id)), 1)

    @unittest.skipUnless(os.name == 'posix', 'test uses a local executable')
    def test_departed_wake_or_failed_lookup_cannot_swallow_new_work(self):
        self.fake_queue()
        one = self.notification(self.start('pass', no_hook=False))['request_id']
        (Path(self.temp.name) / one).touch()
        two = self.notification(self.start('pass', no_hook=False))['request_id']
        self.env['FAIL_LIST'] = '1'
        three = self.notification(self.start('pass', no_hook=False))['request_id']
        self.assertEqual(len({one, two, three}), 3)
        for key in (one, two, three):
            self.assertEqual(len(self.cli('inbox', '--request-id', key)), 1)

    @unittest.skipUnless(os.name == 'posix', 'test uses a local executable')
    def test_timer_timeout_notifies_once_without_rearming(self):
        self.fake_queue()
        task = Path(self.cli('start', '--notify', '--name', 'late', '--after', '30',
                             '--timeout', '0.1')['task_dir'])
        with self.assertRaises(subprocess.CalledProcessError):
            self.cli('arm', '--task-dir', str(task))
        self.assertEqual(self.notification(task)['state'], 'accepted')
        status = self.cli('status', '--task-dir', str(task))
        self.assertEqual(status['exit_code'], 124)
        self.assertEqual(status['notification']['state'], 'accepted')
        self.assertEqual(len((Path(self.temp.name) / 'sent').read_text().splitlines()), 1)

    @unittest.skipUnless(os.name == 'posix', 'test uses a local executable')
    def test_unconfirmed_queue_does_not_overwrite_result_or_resend(self):
        self.fake_queue()
        self.env['FAIL_SEND'] = '1'
        task = Path(self.cli('start', '--notify', '--name', 'failed', '--', sys.executable,
                             '-c', 'print("private-output"); raise SystemExit(7)')['task_dir'])
        self.assertEqual(self.notification(task)['state'], 'unconfirmed')
        self.assertEqual(self.result(task)['exit_code'], 7)
        args = json.loads((Path(self.temp.name) / 'sent').read_text())
        self.assertNotIn('private-output', str(args))


if __name__ == '__main__':
    unittest.main()
