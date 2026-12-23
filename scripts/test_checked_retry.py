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

    def simulate_failure(self):
        self.begin(self.code)
        self.book.pause(self.code, cli.Decision('unavailable', 'HTTP 404'))

    def test_unresolved_conflicts(self):
        self.simulate_failure()
        for dest, content in [(self.dst, 'changed'), (self.root / 'alt.gif', self.digest)]:
            code = self.book.confirmation(dest, content)
            with self.assertRaises(Stop):
                self.book.begin(dest, 'model', content, 16, code)
        with self.assertRaises(Stop):
            self.begin(self.code)

    def test_new_code_each_time(self):
        self.simulate_failure()
        seen = {self.code}
        for _ in range(2):
            self.book.resolve(self.code)
            self.assertFalse(self.book.pending())
            with self.assertRaises(Stop):
                self.begin(self.code)
            self.code = self.book.confirmation(self.dst, self.digest)
            self.assertNotIn(self.code, seen)
            seen.add(self.code)
            self.simulate_failure()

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
        self.simulate_failure()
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

    def settings(self, *flags):
        with patch.object(sys, 'argv', ['image_client.py','generate','--prompt','海边',*flags]):
            args = cli.options()
            cli.clarify(args)
            return args

    def test_size_aliases_flat_json(self):
        for label, pixels in [('1K','1024x1024'),('2K','2048x2048'),('4K','3840x2160')]:
            for flags in [('--resolution',label),('--image_size',pixels),
                          ('--size',label,'--resolution',pixels,'--image-size',label)]:
                a = self.settings(*flags)
                body = json.loads(cli.build(a)[1])
                self.assertEqual(body['size'], pixels)
                self.assertEqual(set(body) & {'size','resolution','image_size'}, {'size'})
                self.assertIs(type(body['n']), int)
                self.assertEqual(body['n'], 1)
                self.assertTrue(all(type(v) in (str,int) for v in body.values()))

    def test_custom_pixels_preserved(self):
        for pixels in ('1184x864','1088x1920','1536x1024','2368x1728','1200x640'):
            a = self.settings('--size', pixels.replace('x','×'))
            a.prompt = '手机壁纸，方形头像'
            self.assertEqual(json.loads(cli.build(a)[1])['size'], pixels)
            self.assertEqual(a.output_size, pixels)
        a = self.settings()
        a.prompt = '参考图尺寸为2368×1728，输出 1184 × 864'
        self.assertEqual(json.loads(cli.build(a)[1])['size'], '1184x864')

    def test_non_aligned_or_outside_limits(self):
        for pixels in ('1080x1920','1200x628','1360x765','4096x2048','2048x256','512x512'):
            with self.subTest(pixels=pixels), self.assertRaises(Stop):
                cli.build(self.settings('--size',pixels))
        with self.assertRaises(Stop):
            self.settings('--size','auto','--resolution','1K')

    def test_server_auto(self):
        for flags in [('--format','gif'),('--format','gif','--size','auto'),('--size','auto')]:
            a = self.settings(*flags)
            body = json.loads(cli.build(a)[1])
            self.assertEqual(body['size'], 'auto')
            if a.format == 'gif':
                self.assertEqual((body['frame_count'],body['frame_duration_ms']),(9,200))
        a = self.settings('--format','gif','--size','auto')
        a.prompt = '按原图比例绘制'
        self.assertEqual(json.loads(cli.build(a)[1])['size'],'auto')

    def test_gif_budget(self):
        a = self.settings('--format','gif','--num-frames','16','--gif-max-pixels','4091904')
        a.prompt = '绘本 37:27'
        data = json.loads(cli.build(a)[1])
        self.assertEqual(data['size'],'592x432')
        self.assertNotIn('gif_max_pixels',data)
        a.size = '592x432'
        cli.build(a)
        a.n = 2
        with self.assertRaises(Stop): cli.build(a)
        for size in ('1184x864','auto'):
            a.n, a.size = 1, size
            with self.assertRaises(Stop): cli.build(a)
        with self.assertRaises(Stop): cli.build(self.settings('--gif-max-pixels','1'))

    def test_gif_timing(self):
        for value,expected in [(20,20),(144,140),(145,150),(2000,2000)]:
            a = self.settings('--format','gif','--frame-duration',str(value))
            self.assertEqual(json.loads(cli.build(a)[1])['frame_duration_ms'],expected)
        for key,val in [('--num-frames','1'),('--num-frames','17'),('--frame-duration','19'),('--frame-duration','2001')]:
            with self.assertRaises(Stop): self.settings('--format','gif',key,val)

    def test_channel_count(self):
        a = self.settings()
        a.n = 10
        self.assertEqual(cli.build_image_params(a,a.model,a.format,channel='openai')['n'],10)
        a.n = 11
        with self.assertRaises(Stop): cli.build_image_params(a,a.model,a.format,channel='openai')

    def test_fetch_single_wrong_delay(self):
        self.book.begin(self.dst,'model',self.digest,3,self.code,size='128x128',delay_ms=140)
        self.book.attach(self.code,'https://example.org/test.gif')
        self.book.pause(self.code,Stop('offline'))
        blob = io.BytesIO()
        frames = [Image.new('RGB',(128,128),c) for c in ('red','green','blue')]
        frames[0].save(blob,format='GIF',save_all=True,append_images=frames[1:],duration=[140,160,140],loop=0)
        args = ['image_client.py','fetch',self.code,'--output-dir',str(self.root),'--prefix','sample']
        with patch.object(sys,'argv',args), patch.object(cli,'restrict_umask'), patch.object(cli,'download',return_value=blob.getvalue()), patch.object(cli,'call') as send, contextlib.redirect_stdout(io.StringIO()) as output:
            cli.main()
            send.assert_not_called()
        result = json.loads(output.getvalue())
        self.assertEqual(result['status'],'different_result')
        self.assertEqual(result['differences'],['frame_duration_ms'])
        self.assertEqual(result['mismatched_frames'],[2])
        self.assertEqual(self.dst.read_bytes(),blob.getvalue())

    def test_size_only_mismatch(self):
        self.book.begin(self.dst,'model',self.digest,2,self.code,size='1024x1024',delay_ms=140)
        blob = io.BytesIO()
        frames = [Image.new('RGB',(128,128),c) for c in ('red','blue')]
        frames[0].save(blob,format='GIF',save_all=True,append_images=frames[1:],duration=140,loop=0)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            cli.complete(self.book,self.code,self.dst,blob.getvalue())
        result = json.loads(output.getvalue())
        self.assertEqual(result['differences'],['size'])
        self.assertEqual(result['status'],'different_result')

    def test_previous_schema(self):
        import sqlite3, time
        with tempfile.TemporaryDirectory() as old, patch.object(delivery,'STORE',Path(old)):
            db = sqlite3.connect(Path(old)/'receipts.db')
            with db:
                db.execute('CREATE TABLE orders (id TEXT PRIMARY KEY, target TEXT, created INTEGER, model TEXT, fmt TEXT, rid TEXT, url TEXT, digest TEXT, frames INTEGER, state TEXT, tries INTEGER DEFAULT 0)')
                db.execute('INSERT INTO orders (id,created,frames,state) VALUES (?,?,?,?)',('old',int(time.time()),16,'ready'))
            db.close()
            migrated = delivery.Receipts()
            try:
                self.assertEqual(migrated.expected('old'),(16,None,None))
            finally:
                migrated.db.close()

    def test_adapt_reference_and_ratio(self):
        ref = self.root / 'book.png'
        Image.new('RGB', (2368,1728), 'blue').save(ref)
        for prompt, expected in [('让绘本动起来','1184x864'),('按原尺寸重画','2368x1728'),('改成16:9横屏','1280x720'),('改成正方形','1024x1024')]:
            with patch.object(sys, 'argv', ['image_client.py','edit','--image',str(ref),'--prompt',prompt]):
                a = cli.options()
                cli.clarify(a)
                _,body,_,_ = cli.build(a)
                self.assertEqual(a.output_size, expected)
                self.assertIn(b'name="size"\r\n\r\n'+expected.encode()+b'\r\n', body)

    def test_scene_ratio(self):
        for prompt, ratio in [('手机壁纸',(9,16)),('绘本插画',(4,3)),('头像',(1,1)),('海报',(3,4)),('视频封面',(16,9)),('绘本 37:27',(37,27))]:
            for tier in ('1K','2K','4K'):
                a = self.settings('--size',tier)
                a.prompt = prompt
                w,h = map(int, json.loads(cli.build(a)[1])['size'].split('x'))
                self.assertEqual(w*ratio[1], h*ratio[0], (prompt,tier,w,h))

    def test_invalid_settings(self):
        for flags in [('--size','0x864'),('--size','invalid'),('--size','2K','--resolution','1K'),
                      ('--size=1K','--size','1K'),('--n','1','--n=1'),('--image_size=4K','--image-size=4K')]:
            with self.subTest(flags=flags), self.assertRaises(Stop):
                self.settings(*flags)
        for fields in [[('n',1),('n',1)],[('svg',{'model':'nested'})],[('svg[model]','nested')]]:
            with self.assertRaises(Stop):
                cli.build_multipart(fields, [])

    def test_count_range_on_wire(self):
        a = self.settings()
        for n in (0,-1,129,True,1.5,'1'):
            a.n = n
            with self.assertRaises(Stop):
                cli.build_image_params(a, a.model, a.format)
        for n in (1,128):
            a.n = n
            self.assertEqual(cli.build_image_params(a, a.model, a.format)['n'], n)

    def test_flat_gif_fields(self):
        from email.parser import BytesParser
        from email.policy import default
        ref = self.root / 'test.png'
        Image.new('RGB', (128,128), 'blue').save(ref)
        with patch.object(sys, 'argv', ['image_client.py','edit','--image',str(ref),'--prompt','挖沙动图',
                                       '--size','1K','--format','gif','--num-frames','16','--frame-duration','140']):
            a = cli.options()
            cli.clarify(a)
            _, body, mime, _ = cli.build(a)
        msg = BytesParser(policy=default).parsebytes(('Content-Type: '+mime+'\r\n\r\n').encode()+body)
        fields = [(p.get_param('name',header='content-disposition'),p.get_payload(decode=True).decode('utf-8'))
                  for p in msg.iter_parts() if not p.get_filename()]
        self.assertEqual(len(fields),len(dict(fields)))
        self.assertEqual(dict(fields),dict(model=a.model,prompt=a.prompt,size='1024x1024',n='1',
                                           output_format='gif',frame_count='16',frame_duration_ms='140'))

    def test_cli_edit_gif(self):
        ref = self.root / 'source.png'
        Image.new('RGB', (128,128), 'red').save(ref)
        args = ['edit', '--prompt', '小铲子轻轻挖沙', '--image', str(ref), '--prefix', 'sample',
                '--output-dir', str(self.root), '--format', 'gif', '--num-frames', '16',
                '--frame-duration', '140', '--size', '128x128']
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
