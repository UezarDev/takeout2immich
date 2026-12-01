"""Tests: build small synthetic Takeout zips, prep them, and upload to a fake Immich server."""
import contextlib
import importlib.util
import io
import json
import shutil
import sys
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import takeout2immich as t2i  # noqa: E402


def sidecar(title, ts, lat=0.0, **extra):
    d = {'title': title, 'photoTakenTime': {'timestamp': str(ts)},
         'geoData': {'latitude': lat, 'longitude': lat}}
    d.update(extra)
    return json.dumps(d)


def make_zip(path, root, files):
    with zipfile.ZipFile(path, 'w') as z:
        for name, data in files.items():
            z.writestr(f'Takeout/{root}/{name}', data)


class SidecarNames(unittest.TestCase):
    def test_targets(self):
        self.assertEqual(t2i.sidecar_target('IMG_1.jpg.supplemental-metadata.json'), 'IMG_1.jpg')
        self.assertEqual(t2i.sidecar_target('IMG_1.jpg.supplemental-metadata(1).json'), 'IMG_1(1).jpg')
        self.assertEqual(t2i.sidecar_target('IMG_1.jpg.suppl.json'), 'IMG_1.jpg')
        self.assertIsNone(t2i.sidecar_target('metadata.json'))
        self.assertIsNone(t2i.sidecar_target('print-subscriptions.json'))

    def test_edited_shares_original(self):
        js = {'a.jpg.supplemental-metadata.json': {'title': 'a.jpg', 'photoTakenTime': {'timestamp': '1'}}}
        got = t2i.match_sidecars(['a.jpg', 'a-edited.jpg', 'a-editado.jpg', 'a-editada.jpg'], js)
        self.assertEqual(set(got), {'a.jpg', 'a-edited.jpg', 'a-editado.jpg', 'a-editada.jpg'})


def fake_thumbhash(nibbles, l_dc=32, l_scale=20, lx=5):
    """A portrait, opaque thumbhash with the given AC nibbles (0-15), enough to drive the luminance decoder."""
    import base64
    h24 = l_dc | 31 << 6 | 31 << 12 | l_scale << 18
    h16 = lx | 32 << 3 | 32 << 9
    data = [h24 & 255, h24 >> 8 & 255, h24 >> 16, h16 & 255, h16 >> 8]
    nib = list(nibbles) + [7] * (80 - len(nibbles))
    data += [nib[i] | nib[i + 1] << 4 for i in range(0, len(nib), 2)]
    return base64.b64encode(bytes(data)).decode()


def asset(i, name, th, w=3000, h=4000, size=5_000_000, taken='2025-01-24T20:07:34.000Z', kind='IMAGE', **extra):
    a = {'id': i, 'originalFileName': name, 'thumbhash': th, 'width': w, 'height': h, 'type': kind,
         'localDateTime': taken, 'visibility': 'timeline', 'exifInfo': {'fileSizeInByte': size}}
    a.update(extra)
    return a


class VisualDuplicates(unittest.TestCase):
    A = [3, 12, 1, 14, 5, 9, 0, 15, 2, 11, 6, 13, 4, 10, 8, 1, 15, 3, 12, 0]
    B = [12, 3, 14, 1, 9, 5, 15, 0, 11, 2, 13, 6, 10, 4, 1, 8, 3, 15, 0, 12]

    def test_base_name(self):
        for n in ('IMG_1.jpg', 'IMG_1+1.jpg', 'img_1(1).JPG', 'IMG_1-editada.jpg', 'IMG_1(2)-edited.jpg',
                  'IMG_1~1a2b3c4d.jpg'):
            self.assertEqual(t2i.base_name(n), 'img_1', n)

    def test_hash_distance(self):
        d = lambda x, y: bin(t2i.dhash(t2i.thumbhash_luma(fake_thumbhash(x)))
                             ^ t2i.dhash(t2i.thumbhash_luma(fake_thumbhash(y)))).count('1')
        near = list(self.A)
        near[19] = 1  # one high-frequency coefficient one step off: a re-compressed copy
        self.assertEqual(d(self.A, self.A), 0)
        self.assertLessEqual(d(self.A, near), 6)
        self.assertGreater(d(self.A, self.B), 12)

    def test_groups(self):
        a, b = fake_thumbhash(self.A), fake_thumbhash(self.B)
        assets = [
            asset('orig', '20250124_200734.jpg', a, size=6_700_000),
            asset('copy', '20250124_200734+1.jpg', a, size=4_600_000),          # same photo, re-compressed
            asset('other', '20250124_200735.jpg', b, taken='2025-01-24T20:07:35.000Z'),  # different photo
            asset('burst', '20250124_200734(1).jpg', b),                         # same name, different look
            asset('small', 'IMG-20140214-WA0013.jpg', a, w=450, h=600, taken='2014-02-14T10:00:00.000Z'),
            asset('big', 'IMG-20140214-WA0013-editada.jpg', a, w=900, h=1200, taken='2026-11-24T09:37:56.000Z'),
            asset('wide', 'IMG-20140214-WA0013(1).jpg', a, w=1200, h=600),      # other aspect ratio
            asset('live', 'x.mov', a, kind='VIDEO', visibility='hidden'),
        ]
        groups = {tuple(x['id'] for x in g): t2i.duplicate_kind(g) for g in t2i.find_visual_duplicates(assets)}
        self.assertEqual(groups, {('orig', 'copy'): 'recompressed', ('big', 'small'): 'edited'})

    def test_dupes_is_read_only_by_default(self):
        th = fake_thumbhash(self.A)
        server = FakeImmich(search=[asset('x', 'a.jpg', th, size=2), asset('y', 'a+1.jpg', th, size=1)])
        key = self.tmp_key()
        report = Path(key).with_name('report.json')
        with contextlib.redirect_stdout(io.StringIO()):
            t2i.main(['dupes', '--server', server.url, '--key-file', key, '--report', str(report)])
        self.assertEqual(server.writes, [])
        groups = json.loads(report.read_text('utf-8'))
        self.assertEqual([[x['id'] for x in g['assets']] for g in groups], [['x', 'y']])
        with contextlib.redirect_stdout(io.StringIO()):
            t2i.main(['dupes', '--server', server.url, '--key-file', key, '--stack'])
        server.stop()
        self.assertEqual(server.writes, [('/api/stacks', {'assetIds': ['x', 'y']})])

    @unittest.skipUnless(importlib.util.find_spec('PIL'), 'Pillow not installed')
    def test_verify_drops_pairs_whose_thumbnails_differ(self):
        from PIL import Image

        def png(draw):
            img = Image.new('L', (96, 128))
            img.putdata([draw(x, y) for y in range(128) for x in range(96)])
            buf = io.BytesIO()
            img.save(buf, 'PNG')
            return buf.getvalue()
        gradient = png(lambda x, y: (x * 2 + y) % 256)
        th = fake_thumbhash(self.A)
        server = FakeImmich(search=[asset('x', 'a.jpg', th, size=3), asset('y', 'a+1.jpg', th, size=2),
                                    asset('z', 'a(1).jpg', th, size=1)],
                            thumbs={'x': gradient, 'y': gradient,
                                    'z': png(lambda x, y: 255 * ((x // 12 + y // 12) % 2))})
        report = Path(self.tmp_key()).with_name('report.json')
        with contextlib.redirect_stdout(io.StringIO()):
            t2i.main(['dupes', '--server', server.url, '--key-file', str(report.with_name('key')),
                      '--verify', '--report', str(report)])
        server.stop()
        groups = json.loads(report.read_text('utf-8'))
        self.assertEqual([[x['id'] for x in g['assets']] for g in groups], [['x', 'y']])

    def tmp_key(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d)
        (d / 'key').write_text('test-key')
        return str(d / 'key')


class Pipeline(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        # account 1: English layout
        make_zip(self.tmp / 'a.zip', 'Google Photos', {
            'Photos from 2022/one.jpg': b'ONE',
            'Photos from 2022/one.jpg.supplemental-metadata.json': sidecar('one.jpg', 1650000000, 10.5, favorited=True),
            'Photos from 2022/shared.jpg': b'SHARED',
            'Photos from 2022/shared.jpg.supplemental-metadata.json': sidecar('shared.jpg', 1650000100),
            'Trip/metadata.json': json.dumps({'title': 'Trip'}),
            'Trip/shared.jpg': b'SHARED',
            'Trip/shared.jpg.supplemental-metadata.json': sidecar('shared.jpg', 1650000100),
            'Locked Folder/secret.mp4': b'SECRET',
            'Locked Folder/secret.mp4.supplemental-metadata.json': sidecar('secret.mp4', 1700000000),
            'Trash/gone.jpg': b'GONE',
        })
        # account 2: Spanish layout, with a cross-account duplicate and an archived file
        make_zip(self.tmp / 'b.zip', 'Google Fotos', {
            'Fotos del 2022/shared.jpg': b'SHARED',
            'Fotos del 2022/shared.jpg.supplemental-metadata.json': sidecar('shared.jpg', 1650000100),
            'Fotos del 2023/two(1).jpg': b'TWO',
            'Fotos del 2023/two.jpg.supplemental-metadata(1).json': sidecar('two.jpg', 1680000000),
            'Archivo/old.jpg': b'OLD',
            'Archivo/old.jpg.supplemental-metadata.json': sidecar('old.jpg', 1600000000, archived=True),
            'Favs/metadatos.json': json.dumps({'title': 'Favs'}),
            'Favs/two(1).jpg': b'TWO',
        })
        self.out = self.tmp / 'out'
        with contextlib.redirect_stdout(io.StringIO()):
            t2i.main(['prep', str(self.tmp / 'a.zip'), str(self.tmp / 'b.zip'), '--out', str(self.out)])
        self.assets = {e['name']: e for e in json.loads((self.out / 'manifest.json').read_text('utf-8'))['assets']}

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_prep_dedupes_and_sorts(self):
        self.assertEqual(sorted(self.assets), ['gone.jpg', 'old.jpg', 'one.jpg', 'secret.mp4', 'shared.jpg', 'two(1).jpg'])
        self.assertEqual(len(self.assets['shared.jpg']['sources']), 3)
        self.assertEqual(self.assets['shared.jpg']['albums'], ['Trip'])
        self.assertEqual(self.assets['two(1).jpg']['albums'], ['Favs'])
        self.assertEqual(self.assets['secret.mp4']['kind'], 'locked')
        self.assertEqual(self.assets['gone.jpg']['kind'], 'trash')
        self.assertTrue(self.assets['old.jpg']['archived'])
        self.assertEqual(self.assets['old.jpg']['albums'], [])  # "Archivo" is not an album
        self.assertTrue(self.assets['one.jpg']['favorite'])
        self.assertEqual(self.assets['one.jpg']['lat'], 10.5)
        self.assertEqual(self.assets['two(1).jpg']['taken'], 1680000000)  # matched via the (1) sidecar
        for e in self.assets.values():
            self.assertTrue((self.out / e['path']).is_file(), e['path'])
        self.assertFalse((self.out / 'library' / '.pool').exists())

    @unittest.skipUnless(shutil.which('curl'), 'curl not installed')
    def test_upload_against_fake_immich(self):
        server = FakeImmich()
        key = self.tmp / 'key'
        key.write_text('test-key')
        args = ['upload', str(self.out), '--server', server.url, '--key-file', str(key)]
        with contextlib.redirect_stdout(io.StringIO()):
            t2i.main(args)
            t2i.main(args)  # second run is a no-op
        server.stop()
        uploads = server.uploads
        self.assertEqual(len(uploads), 5)  # trash skipped, each unique file once
        vis = {u['filename']: u['visibility'] for u in uploads}
        self.assertEqual(vis['secret.mp4'], 'locked')
        self.assertEqual(vis['old.jpg'], 'archive')
        self.assertEqual(vis['one.jpg'], 'timeline')
        self.assertEqual(sorted(server.albums), ['Favs', 'Trip'])
        self.assertTrue(all(u['key'] == 'test-key' for u in uploads))


class FakeImmich:
    def __init__(self, search=(), thumbs=None):
        self.uploads, self.albums, self.writes = [], {}, []
        self.search, self.thumbs = list(search), thumbs or {}
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, obj):
                body = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if '/thumbnail' in self.path:
                    body = outer.thumbs[self.path.split('/')[3]]
                    self.send_response(200)
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.reply({'name': 'tester'} if self.path == '/api/users/me' else [])

            def do_POST(self):
                body = self.rfile.read(int(self.headers['Content-Length']))
                if self.path == '/api/assets':
                    fields = parse_multipart(body, self.headers['Content-Type'])
                    fields['key'] = self.headers['x-api-key']
                    outer.uploads.append(fields)
                    self.reply({'id': f'id{len(outer.uploads)}', 'status': 'created'})
                elif self.path == '/api/albums':
                    name = json.loads(body)['albumName']
                    outer.albums[name] = []
                    self.reply({'id': name})
                elif self.path == '/api/search/metadata':
                    vis = json.loads(body)['visibility']
                    items = [a for a in outer.search if a['visibility'] == vis]
                    self.reply({'assets': {'items': items, 'nextPage': None}})
                else:
                    outer.writes.append((self.path, json.loads(body)))
                    self.reply({'id': 'stack1'})

            def do_PUT(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                if self.path.startswith('/api/albums/'):
                    outer.albums[self.path.split('/')[3]].extend(body['ids'])
                self.reply([])

        self.httpd = ThreadingHTTPServer(('127.0.0.1', 0), H)
        self.url = f'http://127.0.0.1:{self.httpd.server_address[1]}'
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        self.httpd.shutdown()


def parse_multipart(body, ctype):
    boundary = ctype.split('boundary=')[1].encode()
    fields = {}
    for part in body.split(b'--' + boundary):
        head, _, value = part.partition(b'\r\n\r\n')
        head = head.decode(errors='replace')
        if 'name="' not in head:
            continue
        name = head.split('name="')[1].split('"')[0]
        if 'filename="' in head:
            fields['filename'] = head.split('filename="')[1].split('"')[0]
        else:
            fields[name] = value.rstrip(b'\r\n').decode()
    return fields


if __name__ == '__main__':
    unittest.main()
