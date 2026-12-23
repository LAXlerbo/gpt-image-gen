"""Offline regression tests: no account, network, or real receipt store."""
import base64
import concurrent.futures
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from PIL import Image
import delivery
import image_client as cli
from wire import Stop


class CheckedRetry(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        store = patch.object(delivery, 'STORE', self.root / 'local')
        store.start()
        self.addCleanup(store.stop)
        self.book = delivery.Receipts()
        self.addCleanup(self.book.db.close)
        self.dst = self.root / 'sample.gif'
        self.digest = 'test-content'
        self.code = self.book.confirmation(self.dst, self.digest)

    def begin(self, code):
        return self.book.begin(self.dst, 'model', self.digest, 16, code)

    def fail(self):
        self.begin(self.code)
        self.book.pause(self.code, cli.Decision('unavailable', 'HTTP 404'))

    def test_unresolved_conflicts(self):
        self.fail()
        for dest, content in [(self.dst, 'changed'), (self.root / 'alt.gif', self.digest)]:
            code = self.book.confirmation(dest, content)
            with self.assertRaises(Stop):
                self.book.begin(dest, 'model', content, 16, code)
        with self.assertRaises(Stop):
            self.begin(self.code)

    def test_new_code_each_time(self):
        self.fail()
        seen = {self.code}
        for _ in range(2):
            self.book.resolve(self.code)
            self.assertFalse(self.book.pending())
            with self.assertRaises(Stop):
                self.begin(self.code)
            self.code = self.book.confirmation(self.dst, self.digest)
            self.assertNotIn(self.code, seen)
            seen.add(self.code)
            self.fail()

    def test_success_cannot_reopen(self):
        self.begin(self.code)
        self.book.finish(self.code, 'delivered')
        for legacy in (True, False):
            with self.assertRaises(Stop):
                self.book.resolve(self.code, legacy_failed=legacy)
        with self.assertRaises(Stop):
            self.book.confirmation(self.dst, self.digest)

    def test_wrong_result_not_retryable(self):
        self.begin(self.code)
        self.book.finish(self.code, 'different_result')
        self.book.resolve(self.code)
        self.assertFalse(self.book.pending())
        with self.assertRaises(Stop):
            self.book.confirmation(self.dst, self.digest)

    def test_active_and_fetching(self):
        self.begin(self.code)
        with self.assertRaises(Stop):
            self.book.resolve(self.code)
        self.book.attach(self.code, 'https://example.org/test.gif')
        self.book.pause(self.code, Stop('offline'))
        self.book.claim(self.code)
        with self.assertRaises(Stop):
            self.book.resolve(self.code)
        self.book.pause(self.code, Stop('offline'))
        self.book.resolve(self.code)
        with self.assertRaises(Stop):
            self.book.get(self.code)
        with self.assertRaises(Stop):
            self.book.claim(self.code)

    def test_legacy_attestation_only(self):
        self.begin(self.code)
        self.book.finish(self.code, 'delivered')
        # Recreate the previous schema in this temporary fixture only.
        with self.book.db:
            self.book.db.execute('DROP TABLE legacy_receipts')
        migrated = delivery.Receipts()
        self.addCleanup(migrated.db.close)
        with self.assertRaises(Stop):
            migrated.resolve(self.code)
        with self.assertRaises(Stop):
            migrated.confirmation(self.dst, self.digest)
        migrated.resolve(self.code, legacy_failed=True)
        with self.assertRaises(Stop):
            migrated.resolve(self.code, legacy_failed=True)
        new = migrated.confirmation(self.dst, self.digest)
        self.assertNotEqual(new, self.code)
        self.begin(new)

    def test_two_clients(self):
        self.fail()
        self.book.resolve(self.code)
        barrier = threading.Barrier(2, timeout=5)
        def submit(_):
            book = delivery.Receipts()
            try:
                code = book.confirmation(self.dst, self.digest)
                barrier.wait()
                book.begin(self.dst, 'model', self.digest, 16, code)
                return True
            except Stop:
                return False
            finally:
                book.db.close()
        with concurrent.futures.ThreadPoolExecutor(2) as executor:
            self.assertEqual(sum(executor.map(submit, range(2))), 1)
        self.assertEqual(len(self.book.pending()), 1)

    def test_cli_edit_gif(self):
        ref = self.root / 'source.png'
        Image.new('RGB', (128,128), 'red').save(ref)
        args = ['edit', '--prompt', '小铲子轻轻挖沙', '--image', str(ref), '--prefix', 'sample',
                '--output-dir', str(self.root), '--format', 'gif', '--num-frames', '16',
                '--frame-duration', '140', '--size', '1184x864']
        def run(*argv):
            output = io.StringIO()
            with patch.object(sys, 'argv', ['image_client.py', *argv]), contextlib.redirect_stdout(output):
                cli.main()
            return json.loads(output.getvalue())
        blob = io.BytesIO()
        frames = [Image.new('RGB',(128,128),(k*15,30,60)) for k in range(16)]
        frames[0].save(blob, format='GIF', save_all=True, append_images=frames[1:], duration=140, loop=0)
        with patch.object(cli,'key',return_value='offline') as key, patch.object(cli,'call') as call, patch.object(cli,'Receipts',return_value=self.book), patch.object(cli,'restrict_umask'):
            old = run(*args)['confirm']
            key.assert_not_called()
            call.side_effect = cli.Decision('unavailable','HTTP 404')
            with self.assertRaises(SystemExit):
                run(*args, '--submit', '--confirm', old)
            self.assertEqual(run('resolve',old,'--checked')['status'], 'closed')
            fresh = run(*args)['confirm']
            self.assertNotEqual(fresh, old)
            with self.assertRaises(Stop):
                run(*args, '--submit','--confirm',old)
            self.assertEqual(call.call_count, 1)
            call.side_effect = None
            call.return_value = [{'b64_json':base64.b64encode(blob.getvalue()).decode()}]
            answer = run(*args, '--submit', '--confirm', fresh)
            self.assertEqual(answer['status'], 'delivered')
            self.assertEqual(self.dst.read_bytes(), blob.getvalue())
            self.assertEqual(call.call_count, 2)


if __name__ == '__main__':
    unittest.main(verbosity=2)
