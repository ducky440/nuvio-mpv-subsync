"""Run with: python3 -m unittest discover tests     (needs ffmpeg and ffprobe)"""
import array, gzip, http.server, importlib.util, io, json, os, random, re, subprocess, sys, tempfile, threading, unittest, zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location('subfit', os.path.join(ROOT, 'subfit.py'))
subfit = importlib.util.module_from_spec(spec)
sys.dont_write_bytecode = True
spec.loader.exec_module(subfit)
DUR, RATE = 1500, 8000
PAL = 25 / (24000 / 1001)


def make_cues(seed, words):
    rnd, cues, t = random.Random(seed), [], 8.0
    while t < DUR - 12:
        d = rnd.uniform(1, 4)
        cues.append((t, t + d, f'{words} {len(cues)}'))
        t += d + rnd.choice([.3, .8, 2, 5, 9]) * rnd.uniform(.6, 1.4)
    return cues


def srt(cues, move=lambda x: x):
    return ''.join(f'{i}\n{subfit.stamp(move(a))} --> {subfit.stamp(move(a) + b - a)}\n{x}\n\n' for i, (a, b, x) in enumerate(cues, 1))


class Server(http.server.BaseHTTPRequestHandler):
    files, need = {}, {}

    def do_GET(self):
        path = self.path.split('?')[0]
        body = next((v for k, v in self.files.items() if path.startswith(k)), None)
        want = self.need.get(path)
        if body is None or want and self.headers.get(want[0]) != want[1]:
            return self.send_error(404 if body is None else 403)
        m = re.match(r'bytes=(\d+)-(\d*)', self.headers.get('Range') or '')
        a, b = (int(m[1]), min(int(m[2] or len(body) - 1), len(body) - 1)) if m else (0, len(body) - 1)
        self.send_response(206 if m else 200)
        if m:
            self.send_header('Content-Range', f'bytes {a}-{b}/{len(body)}')
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('Content-Length', str(b - a + 1))
        self.end_headers()
        try:
            self.wfile.write(body[a:b + 1])
        except OSError:
            pass

    def log_message(self, *a):
        pass


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.hold = tempfile.TemporaryDirectory()
        cls.dir = cls.hold.name
        cls.cues = make_cues(4, 'line')
        rnd = random.Random(1)
        noise = [rnd.randint(-9000, 9000) for _ in range(RATE * 5)]
        pcm = array.array('h', [rnd.randint(-60, 60) for _ in range(RATE)]) * DUR
        for a, b, _ in cls.cues:
            i, n = int(a * RATE), int((b - a) * RATE)
            pcm[i:i + n] = array.array('h', noise[:n])
        cls.wav = os.path.join(cls.dir, 'v.wav')
        subprocess.run(['ffmpeg', '-y', '-v', 'error', '-f', 's16le', '-ar', str(RATE), '-ac', '1', '-i', '-', cls.wav],
                       input=pcm.tobytes(), check=True)

    @classmethod
    def tearDownClass(cls):
        cls.hold.cleanup()

    def error(self, path, truth=None):
        """Largest start time error of the lines in a finished subtitle."""
        truth = {x: a for a, _, x in truth or self.cues}
        got = {x: a for a, _, x in subfit.parse(path)}
        self.assertGreater(len(got), len(truth) * .97)
        return max(abs(got[x] - truth[x]) for x in got)


class Sync(Base):
    def fit(self, *subs, **more):
        paths = []
        for i, text in enumerate(subs):
            paths.append(os.path.join(self.dir, f'{self._testMethodName}{i}.srt'))
            with open(paths[-1], 'w', encoding='utf-8') as fh:
                fh.write(text)
        # the test audio is noise, which the speech filter would rightly remove
        return subfit.main({'url': self.wav, 'duration': DUR, 'subs': paths, 'mode': 'audio', 'denoise': False,
                            'base': os.path.join(self.dir, self._testMethodName), **more})

    def check(self, move, limit):
        res = self.fit(srt(self.cues, move))
        self.assertTrue(res['ok'], res)
        self.assertLess(self.error(res['items'][0]['file']), limit)
        return res

    def test_constant(self):
        self.assertEqual(self.check(lambda x: x + 7.3, .1)['items'][0]['level'], 'high')

    def test_jump(self):
        for at in (300, 500, 700, 1100):
            self.assertEqual(len(self.check(lambda x: x + 3 if x < at else x + 15, .15)['items'][0]['turns']), 1)

    def test_pal_speed(self):
        self.check(lambda x: x / PAL, .15)

    def test_ntsc_speed(self):
        self.check(lambda x: x * PAL + 4, .15)

    def test_film_speed(self):
        self.check(lambda x: x / 1.001, .25)

    def test_wrong_episode(self):
        self.assertFalse(self.fit(srt(make_cues(77, 'other')), srt(make_cues(78, 'more')))['ok'])

    def test_choices(self):
        second = [(a, b, x.replace('line', 'satir')) for a, b, x in self.cues]
        res = self.fit(srt(self.cues, lambda x: x + 2), srt(second, lambda x: x - 5),
                       srt(self.cues, lambda x: x + 9), srt(make_cues(77, 'other')))
        self.assertEqual(len(res['items']), 2)      # the third is the first again, the fourth another episode
        for item in res['items']:
            truth = self.cues if 'line' in open(item['file'], encoding='utf-8').read() else second
            self.assertLess(self.error(item['file'], truth), .15)

    def test_picked_line(self):
        """The whole video follows one line picked by hand, also where the timing changes later."""
        for move in (lambda x: x + 100, lambda x: x / PAL, lambda x: x - 4 if x < 700 else x + 5):
            path = os.path.join(self.dir, 'pick.srt')
            with open(path, 'w') as fh:
                fh.write(srt(self.cues, move))
            for f in os.listdir(self.dir):
                if f.startswith('pin'):
                    os.unlink(os.path.join(self.dir, f))
            at = self.cues[40][0]
            job = {'url': self.wav, 'duration': DUR, 'size': 9, 'denoise': False, 'base': os.path.join(self.dir, 'pin'),
                   'tracks': [{'type': 'audio', 'ff-index': 0, 'selected': True}], 'pin': {'file': path, 'at': at, 'cue': move(at)}}
            res = subfit.main(dict(job))
            self.assertLess(self.error(res['items'][0]['file']), .3)
            # a second pick reuses the samples and keeps the first
            again = self.cues[90][0]
            job['pin'] = {'file': res['items'][0]['file'], 'at': again, 'cue': again, 'before': res['items'][0]['pins'], 'synced': True}
            self.assertLess(self.error(subfit.main(job)['items'][0]['file']), .3)

    def test_speech_filter_runs(self):
        self.assertEqual(len(subfit.audio_window({'url': self.wav, 'net': []}, 100, 10)), 200)


class Reading(unittest.TestCase):
    def read(self, data, lang=''):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'x')
            with open(p, 'wb') as fh:
                fh.write(data)
            return [x for _, _, x in subfit.parse(p, lang)]

    LINE = '1\n00:00:0%d,000 --> 00:00:0%d,500\n%s\n\n'

    def test_ass(self):
        text = ('[Script Info]\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n'
                'Dialogue: 0,0:00:01.50,0:00:03.00,D,,0,0,0,,{\\i1}Merhaba,{\\i0}\\Ndünya\n'
                'Dialogue: 0,0:00:04.00,0:00:05.00,D,,0,0,0,,{\\p1}m 0 0 l 9 9\n')
        self.assertEqual(self.read(text.encode()), ['Merhaba,\ndünya'])

    def test_turkish(self):
        good = 'Ağır ağır çıkacaksın bu işi, şimdi dışarı çık'
        text = self.LINE % (1, 1, good)
        for data in (text.encode(), text.encode('cp1254'), text.encode('utf-16'),
                     text.encode('cp1254').decode('cp1252').encode()):
            self.assertEqual(self.read(data, 'tr'), [good])

    def test_double_utf8(self):
        good = 'çöpçü güle güle öldü'
        self.assertEqual(self.read((self.LINE % (1, 1, good)).encode().decode('cp1252').encode(), 'tr'), [good])

    def test_adverts(self):
        text = ''.join(self.LINE % (i, i, x) for i, x in enumerate(
            ['Downloaded from www.OpenSubtitles.org', 'Çeviri: Ayşe - www.ornek.com', 'Merhaba', 'Visit bahis.com'], 1))
        self.assertEqual(self.read(text.encode(), 'tr'), ['Çeviri: Ayşe - www.ornek.com', 'Merhaba'])

    def test_packed(self):
        text = (self.LINE % (1, 1, 'Merhaba')).encode()
        box = io.BytesIO()
        with zipfile.ZipFile(box, 'w') as z:
            z.writestr('Show.S01E01.srt', b'other' * 99)
            z.writestr('Show.S01E02.srt', text)
            z.writestr('readme.txt', 'x' * 9999)
        for data in (text, gzip.compress(text), box.getvalue()):
            self.assertEqual(subfit.unpack(data, 'Show - S1E2 - Name'), text)

    def test_sound_notes(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'x.srt')
            subfit.write_srt(p, [(1, 2, '[kapı gıcırdar]'), (3, 4, 'ALİ: Gel (fısıldar) buraya'), (5, 6, 'Saat 10:30')], {'remove_sdh': True})
            self.assertEqual([re.sub(' +', ' ', x) for _, _, x in subfit.parse(p)], ['Gel buraya', 'Saat 10:30'])


class Whole(Base):
    """The whole run, with a pretend Nuvio, addon and video server."""

    def setUp(self):
        self.home = tempfile.TemporaryDirectory(dir=self.dir)
        self.nuvio, self.cache = os.path.join(self.home.name, 'n', ''), os.path.join(self.home.name, 'c', '')
        os.makedirs(self.nuvio); os.makedirs(self.cache)
        self.old = subfit.NUVIO, subfit.CACHE, subfit.audio_window
        subfit.NUVIO, subfit.CACHE = self.nuvio, self.cache
        window = subfit.audio_window
        subfit.audio_window = lambda job, *a: (job.setdefault('denoise', False), window(job, *a))[1]
        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Server)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.web = f'http://127.0.0.1:{self.server.server_port}'
        self.setting()
        self.write('nuvio_addons.properties', f'installed_addon_urls_1=["{self.web}/addon/manifest.json"]'.replace(':', '\\:'))
        self.write('nuvio_watch_progress.properties', 'watch_progress_1=' + json.dumps({'entries': [
            {'lastSourceUrl': self.web + '/v.wav', 'contentType': 'series', 'videoId': 'tt1:1:2'}]}).replace(':', '\\:'))
        with open(self.wav, 'rb') as fh:
            Server.files = {'/v.wav': fh.read(), '/addon/manifest.json': b'{"resources":["subtitles"]}',
                            '/tr.srt': srt(self.cues, lambda x: x + 6).encode(), '/en.srt': srt(self.cues, lambda x: x - 4).encode()}
        Server.need = {}
        self.offer(tr='/tr.srt', en='/en.srt')

    def tearDown(self):
        subfit.NUVIO, subfit.CACHE, subfit.audio_window = self.old
        self.server.shutdown(); self.server.server_close()
        self.home.cleanup()

    def write(self, name, text):
        with open(self.nuvio + name, 'w') as fh:
            fh.write(text + '\n')

    def setting(self, first='tr', second='en'):
        self.write('nuvio_player_settings.properties', f'preferred_subtitle_language_1={first}\nsecondary_preferred_subtitle_language_1={second}')

    def offer(self, **links):
        Server.files['/addon/subtitles/series/tt1:1:2/'] = json.dumps(
            {'subtitles': [{'lang': k, 'url': self.web + v} for k, v in links.items()]}).encode()

    def play(self, **more):
        self.quick = os.path.join(self.home.name, 'quick')
        with tempfile.TemporaryDirectory(dir=self.dir) as tmp:
            return subfit.main({'url': self.web + '/v.wav', 'title': 'Show - S1E2 - Name', 'duration': DUR, 'size': 9, 'pos': 300,
                                'quick': self.quick, 'tmp': tmp, 'tracks': [{'type': 'audio', 'ff-index': 0, 'selected': True}], **more})

    def test_run_and_cache(self):
        res = self.play()
        self.assertEqual(res['items'][0]['lang'], 'tr')
        self.assertLess(self.error(res['items'][0]['file']), .15)
        self.assertLess(self.error(self.quick), .15)
        self.assertEqual(self.play()['method'], 'cache')
        base = res['items'][0]['file'][:-6]
        with open(base + '.manual.srt', 'w') as fh:
            fh.write('x')
        with open(base + '.manual.json', 'w') as fh:
            json.dump({'file': base + '.manual.srt'}, fh)
        self.assertEqual(self.play()['method'], 'manual')
        self.assertNotIn('method', self.play(force=True))
        self.assertFalse(os.path.exists(base + '.manual.srt'))

    def test_second_language(self):
        self.offer(en='/en.srt')
        self.assertEqual(self.play()['items'][0]['lang'], 'en')
        self.setting(second='')
        self.assertFalse(self.play()['ok'])

    def test_forwarded_link_without_lookup(self):
        self.write('nuvio_watch_progress.properties', 'watch_progress_1=broken')
        self.offer()
        real = subfit.fetch
        def fetch(url, *a):
            if 'cinemeta' in url:
                raise OSError
            return real(url, *a)
        subfit.fetch = fetch
        try:
            res = self.play(subs=[{'path': self.web + '/tr.srt', 'lang': ''}])
        finally:
            subfit.fetch = real
        self.assertTrue(res['ok'], res)

    def test_headers(self):
        Server.need = {'/v.wav': ('X-Key', 'abc')}
        self.assertFalse(self.play()['ok'])
        self.assertTrue(self.play(headers='X-Key: abc\r\n')['ok'])

    def test_log_has_no_links(self):
        subfit.log('failed https://host/secret?key=1 end')
        with open(self.cache + 'subfit.log', encoding='utf-8') as fh:
            self.assertRegex(fh.read(), 'failed <link> end')

    def embedded(self, cues):
        name = os.path.join(self.home.name, 'e')
        with open(name + '.srt', 'w') as fh:
            fh.write(srt(cues))
        subprocess.run(['ffmpeg', '-y', '-v', 'error', '-i', self.wav, '-i', name + '.srt', '-map', '0', '-map', '1', '-c:s', 'srt',
                        '-metadata:s:s:0', 'language=tur', name + '.mkv'], check=True)
        with open(name + '.mkv', 'rb') as fh:
            Server.files['/v.wav'] = fh.read()
        return self.play(tracks=[{'type': 'audio', 'ff-index': 0, 'selected': True},
                                 {'type': 'sub', 'ff-index': 1, 'codec': 'subrip', 'lang': 'tur'}])

    def test_embedded_good(self):
        self.assertEqual(self.embedded(self.cues).get('embedded'), 1)

    def test_embedded_signs_only(self):
        res = self.embedded(self.cues[::60])
        self.assertLess(self.error(res['items'][0]['file']), .15)

    def test_embedded_late(self):
        res = self.embedded([(a + 4, b + 4, x) for a, b, x in self.cues])
        self.assertLess(self.error(res['items'][0]['file']), .15)


if __name__ == '__main__':
    unittest.main()
