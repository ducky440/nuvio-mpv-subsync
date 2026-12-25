#!/usr/bin/env python3
"""Fit subtitles to a (streamed) video by sampling a few windows of it.

Reads a JSON job on stdin, or from the file given as argument (deleted after reading): {url, duration, subs:[paths], base, mode:auto|subs|audio, sub_index, headers}
Prints a JSON result: {ok, items:[{file, lang, turns, score, level, method}], base} or {ok:false, error, base}
"""
import array, bisect, hashlib, io, json, os, re, subprocess, sys, time, traceback, zipfile, zlib
import urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from math import log2

VERSION = '1.1.0'
BIN = 0.05            # seconds per bin
MAXSHIFT = 60.0       # largest offset searched
SHORT = 40.0          # seconds sampled per window at first
WIN = 75.0            # seconds sampled where the short window is not clear enough
QUICK = 50.0          # seconds sampled around the playback position first
PAL = 25 / (24000 / 1001)
SPEEDS = (1.0, PAL, 1 / PAL)                                      # frame rate mix-ups that shift by minutes
FINE = (*SPEEDS, 1.001, 1 / 1.001, 25 / 24, 24 / 25)              # tried on the best subtitle only
CHOICES = 5           # synced subtitles kept for the "next subtitle" key
CUE = re.compile(r'(?:(\d+):)?(\d+):(\d+)[.,](\d+)\s*-->\s*(?:(\d+):)?(\d+):(\d+)[.,](\d+)[^\n]*\n(.*?)(?=\n\s*\n|\Z)', re.S)


WINDOWS = os.name == 'nt'
HERE = os.path.dirname(os.path.abspath(__file__))


AD_SITE = re.compile(r'opensubtitles|osdb\.link|addic7ed|subscene|podnapisi|yts\.|yify|turkcealtyazi|altyazi\.org|planetdp', re.I)
AD_LINK = re.compile(r'https?://|www\.|\b[\w-]+\.(?:com|net|org|tv|link|info|xyz)\b', re.I)
CREDIT = re.compile(r'çevir|ceviri|translat|sync|senkron|correct|düzenle|traduc|traduz|übersetz', re.I)
NOTE = re.compile(r'\[[^\]]*\]|\([^)]*\)|^[ \t]*-?[ \t]*[A-ZÇĞİÖŞÜ][A-ZÇĞİÖŞÜ .\'0-9]+:[ \t]*|[♪♫#]+', re.M)


def decode(raw, lang):
    if raw[:2] in (b'\xff\xfe', b'\xfe\xff'):
        text = raw.decode('utf-16', 'replace')
    else:
        for enc in ('utf-8-sig', CODEPAGE.get(lang, 'cp1252')):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                text = raw.decode('latin-1')
    text = text.replace('\r', '')
    if len(re.findall('[ÃÄÅ][\x80-\xbf\u0152-\u2122]', text)) >= 5:       # UTF-8 that was read as Western European
        def again(line):
            try:
                return line.encode('cp1252').decode('utf-8')
            except UnicodeError:
                return line
        text = '\n'.join(map(again, text.split('\n')))
    if lang == 'tr' and sum(map(text.count, 'ýþðÝÞÐ')) > max(4, sum(map(text.count, 'ışğİŞĞ'))):
        text = text.translate(str.maketrans('ýþðÝÞÐ', 'ışğİŞĞ'))             # Turkish read as Western European
    return text


def read_ass(text):
    order, out = ['Layer', 'Start', 'End', 'Style', 'Name', 'MarginL', 'MarginR', 'MarginV', 'Effect', 'Text'], []
    events = False
    for line in text.split('\n'):
        if line.startswith('['):
            events = line.strip().lower() == '[events]'
        elif events and line.startswith('Format:'):
            order = [x.strip() for x in line[7:].split(',')]
        elif events and line.startswith('Dialogue:'):
            f = dict(zip(order, line[9:].split(',', len(order) - 1)))
            times = [re.match(r'\s*(\d+):(\d+):(\d+)[.:](\d+)', f.get(k, '')) for k in ('Start', 'End')]
            if all(times) and not re.search(r'\\p[1-9]', f.get('Text', '')):       # \p draws shapes
                body = re.sub(r'\{[^}]*\}', '', f.get('Text', '')).replace('\\N', '\n').replace('\\n', '\n').replace('\\h', ' ')
                out.append((*times[0].groups(), *times[1].groups(), body))
    return out


def parse(path, lang=''):
    with open(path, 'rb') as fh:
        text = decode(fh.read(), lang)
    t = lambda h, m, s, f: int(h or 0) * 3600 + int(m) * 60 + int(s) + int(f.ljust(3, '0')[:3]) / 1000
    cues = []
    for g in read_ass(text) if '[Events]' in text else CUE.findall(text):
        a, b, body = t(*g[:4]), t(*g[4:8]), re.sub(r'\n\s*\n', '\n', g[8].strip())
        if body and 0 < b - a < 15:
            cues.append((a, b, body))
    cues.sort()
    # adverts go; a line that also names the translator stays. Plain links are only adverts at the ends.
    return [c for i, c in enumerate(cues) if CREDIT.search(c[2]) or not (
        AD_SITE.search(c[2]) or (i < 5 or i >= len(cues) - 5) and AD_LINK.search(c[2]))]


def write_srt(path, cues, job):
    """Write (start, end, text) cues in one step, so a reader never sees half a file."""
    with open(path + '.part', 'w', encoding='utf-8') as fh:
        n = 0
        for a, b, body in cues:
            if job.get('remove_sdh'):
                body = '\n'.join(x.strip() for x in NOTE.sub('', body).split('\n') if re.search(r'\w', x))
            if a >= 0 and body:
                n += 1
                fh.write(f'{n}\n{stamp(a)} --> {stamp(b)}\n{body}\n\n')
    os.replace(path + '.part', path)


def log(text):
    """Notes for troubleshooting. Links can contain private keys, so they are never written."""
    try:
        path = CACHE + 'subfit.log'
        if os.path.exists(path) and os.path.getsize(path) > 200_000:
            os.replace(path, path + '.old')
        with open(path, 'a', encoding='utf-8') as fh:
            fh.write(time.strftime('%Y-%m-%d %H:%M:%S ') + re.sub(r'\w+://\S+', '<link>', text) + '\n')
    except OSError:
        pass


def run(cmd, timeout):
    own = os.path.join(HERE, 'ffmpeg', cmd[0] + '.exe')     # the copy the Windows installer downloads
    if WINDOWS and os.path.exists(own):
        cmd = [own, *cmd[1:]]
    try:
        return subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=timeout, cwd=HERE,
                              creationflags=subprocess.CREATE_NO_WINDOW if WINDOWS else 0).stdout
    except subprocess.TimeoutExpired:
        return b''


def packets(job, start, win):
    """(start, duration) of the embedded subtitle's lines in a window."""
    out = run(['ffprobe', '-v', 'error', *job['net'], '-select_streams', str(job['sub_index']),
               '-read_intervals', f'{start}%+{win}', '-show_entries', 'packet=pts_time,duration_time,size',
               '-of', 'csv=p=0', job['url']], 60).decode()
    lines = [line.split(',') for line in out.splitlines()]
    if job.get('sub_image'):
        # PGS has no durations: a picture stays until the next packet, and a tiny packet only clears the screen
        lines = [x for x in lines if len(x) > 2 and x[0] != 'N/A' and x[2].isdigit()]
        ends = [x[0] for x in lines[1:]] + [start + win]
        lines = [(x[0], float(e) - float(x[0])) for x, e in zip(lines, ends) if int(x[2]) >= 100]
    res = []
    for x in lines:
        try:
            a, d = float(x[0]), float(x[1])
            if start - 10 < a < start + win:        # ffprobe can return lines from outside the window
                res.append((a, d))
        except (ValueError, IndexError):
            continue
    return res


def sub_window(job, start, win=WIN):
    """Speech mask from the embedded subtitle."""
    sig = [0.0] * int(win / BIN)
    for a, d in packets(job, start, win):
        i, j = max(0, int((a - start) / BIN)), min(len(sig), int((a + min(d, 10) - start) / BIN))
        if i < j:
            sig[i:j] = [1.0] * (j - i)
    return sig


def sub_signal(raw):
    return raw if sum(1 for a, b in zip([0.0] + raw, raw) if b > a) >= 3 else None


def audio_window(job, start, win=WIN):
    """Loudness of the speech band; the centre channel is used when there is one."""
    pan = 'pan=mono|c0=FC,' if job.get('center') else 'aformat=channel_layouts=mono,'
    if 'denoise' not in job:
        job['denoise'] = os.path.exists(os.path.join(HERE, 'speech.rnnn')) and b'AVOptions' in run(['ffmpeg', '-hide_banner', '-h', 'filter=arnndn'], 10)
    if job['denoise']:          # removes music and effects; the bare name avoids escaping a Windows path (see cwd in run)
        pan += 'aresample=48000,arnndn=m=speech.rnnn,'
    out = run(['ffmpeg', '-nostdin', '-v', 'error', *job['net'], '-ss', str(start), '-i', job['url'], '-t', str(win),
               '-map', '0:%d' % job['audio_index'] if job.get('audio_index') is not None else '0:a:0', '-af', pan + 'highpass=f=250,lowpass=f=3400', '-ac', '1',
               '-ar', '8000', '-f', 's16le', '-'], 60)
    pcm = array.array('h'); pcm.frombytes(out[:len(out) // 2 * 2])
    step = int(8000 * BIN)
    lev = [sum(map(abs, pcm[i:i + step])) / step + 1 for i in range(0, len(pcm) - step + 1, step)]
    return lev if len(lev) >= win / BIN * 0.6 else []


def audio_signal(lev):
    if not lev:
        return None
    s = sorted(lev); lo, hi = s[len(s) // 5], s[len(s) * 9 // 10]
    if hi < lo * 2:
        return None
    span = log2(hi / lo)
    return [min(1.0, max(0.0, log2(x / lo) / span)) for x in lev]


def curve(sig, start, cues, starts):
    """Pearson correlation of the speech signal and the cue mask for each shift."""
    n, m = len(sig), int(MAXSHIFT / BIN)
    pre = [0.0]
    for x in sig:
        pre.append(pre[-1] + x)
    mean = pre[-1] / n
    var = sum((x - mean) ** 2 for x in sig) / n
    near = cues[max(0, bisect.bisect_left(starts, start - MAXSHIFT - 15)):bisect.bisect_right(starts, start + n * BIN + MAXSHIFT)]
    spans, last = [], -10 ** 9
    for a, b, _ in near:
        i, j = max(last, round((a - start) / BIN)), round((b - start) / BIN)
        if j > i:
            spans.append((i, j)); last = j
    res = []
    for k in range(-m, m + 1):          # corrected time = cue time + k*BIN
        on = tot = 0
        for i, j in spans:
            i, j = max(0, i + k), min(n, j + k)
            if i < j:
                on += j - i; tot += pre[j] - pre[i]
        p = on / n
        res.append((tot / n - p * mean) / (var * p * (1 - p)) ** .5 if 0.05 < p < 0.97 and var > 0 else 0.0)
    return res


def viterbi(curves, base, slope):
    """Best offset per window. A change costs base + slope per second; tiny drift is free."""
    n = len(curves[0])
    mid = n // 2
    best = [x - 0.002 * abs(k - mid) * BIN for k, x in enumerate(curves[0])]
    back, st = [], slope * BIN
    for c in curves[1:]:
        # distance transform: cheapest jump into every offset
        jv, jp = [x - base for x in best], list(range(n))
        for k in range(1, n):
            if jv[k - 1] - st > jv[k]:
                jv[k], jp[k] = jv[k - 1] - st, jp[k - 1]
        for k in range(n - 2, -1, -1):
            if jv[k + 1] - st > jv[k]:
                jv[k], jp[k] = jv[k + 1] - st, jp[k + 1]
        prev, new = [], []
        for k, x in enumerate(c):
            near = max(range(max(0, k - 3), min(n, k + 4)), key=lambda i: best[i] - 0.004 * abs(i - k))
            if best[near] >= jv[k]:
                prev.append(near); new.append(best[near] + x)
            else:
                prev.append(jp[k]); new.append(jv[k] + x)
        back.append(prev); best = new
    k = max(range(n), key=best.__getitem__)
    path = [k]
    for prev in reversed(back):
        k = prev[k]; path.append(k)
    return path[::-1]


if WINDOWS:
    NUVIO = os.path.join(os.environ.get('APPDATA', ''), 'Nuvio', '')
    CACHE = os.path.join(os.environ.get('LOCALAPPDATA', ''), 'nuvio-subfit', '')
else:
    NUVIO = os.path.expanduser('~/.var/app/com.nuvio.media.desktop/config/nuvio/')
    CACHE = os.path.expanduser('~/.cache/nuvio-subfit/')
TEXT = {'subrip', 'ass', 'ssa', 'webvtt', 'mov_text', 'text'}
IMAGE = 'hdmv_pgs_subtitle'     # cannot be read, but its timing is as good a reference as text
LANGS = {k: tuple(v.split()) for k, v in {
    'ar': 'ar ara arabic', 'bg': 'bg bul bulgarian', 'cs': 'cs cze ces czech', 'da': 'da dan danish',
    'de': 'de ger deu german', 'el': 'el gre ell greek', 'en': 'en eng english', 'es': 'es spa spl spanish',
    'fa': 'fa per fas persian', 'fi': 'fi fin finnish', 'fr': 'fr fre fra french', 'he': 'he heb hebrew',
    'hi': 'hi hin hindi', 'hr': 'hr hrv scr croatian', 'hu': 'hu hun hungarian', 'id': 'id ind indonesian',
    'it': 'it ita italian', 'ja': 'ja jpn japanese', 'ko': 'ko kor korean', 'nl': 'nl dut nld dutch',
    'no': 'no nor nb nob norwegian', 'pl': 'pl pol polish', 'pt': 'pt por pob pb portuguese',
    'ro': 'ro rum ron romanian', 'ru': 'ru rus russian', 'sk': 'sk slo slk slovak', 'sr': 'sr srp scc serbian',
    'sv': 'sv swe swedish', 'th': 'th tha thai', 'tr': 'tr tur turkish', 'uk': 'uk ukr ukrainian',
    'vi': 'vi vie vietnamese', 'zh': 'zh chi zho zht chinese'}.items()}
# legacy encodings to try when a file is not UTF-8
CODEPAGE = {'ar': 'cp1256', 'fa': 'cp1256', 'bg': 'cp1251', 'ru': 'cp1251', 'uk': 'cp1251', 'el': 'cp1253',
            'he': 'cp1255', 'tr': 'cp1254', 'cs': 'cp1250', 'hr': 'cp1250', 'hu': 'cp1250', 'pl': 'cp1250',
            'ro': 'cp1250', 'sk': 'cp1250', 'sr': 'cp1250', 'th': 'cp874', 'vi': 'cp1258', 'ja': 'cp932',
            'ko': 'cp949', 'zh': 'gb18030'}


def props(name):
    def un(v):
        return re.sub(r'\\(u[0-9a-fA-F]{4}|.)', lambda m: chr(int(m[1][1:], 16)) if len(m[1]) == 5
                      else {'n': '\n', 't': '\t', 'r': '\r'}.get(m[1], m[1]), v, flags=re.S)
    d = {}
    try:
        with open(NUVIO + name, encoding='latin-1') as fh:
            lines = fh.read().splitlines()
    except OSError:
        return d
    for line in lines:
        m = re.match(r'((?:\\.|[^=\\])*)=(.*)', line)
        if m and line[:1] != '#':
            d[un(m[1])] = un(m[2])
    return d


def fetch(url, timeout=12):
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    for last in (False, True):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read(8 << 20)
        except OSError as e:            # a second try, unless the server clearly said no
            if last or 400 <= getattr(e, 'code', 0) < 500:
                raise
            time.sleep(1)


def video_id(url, title):
    """(type, id) of what Nuvio is playing."""
    entries = []
    for k, v in props('nuvio_watch_progress.properties').items():
        if k.startswith('watch_progress_'):
            try:
                entries += json.loads(v, strict=False).get('entries', [])
            except ValueError:
                log('watch progress could not be read')
    for e in entries:
        if e.get('lastSourceUrl') == url:
            return e['contentType'], e['videoId']
    m = re.match(r'(.*?) - S(\d+)E(\d+)(?: - |$)', title)
    name, kind = (m[1], 'series') if m else (title, 'movie')
    meta = next((e['parentMetaId'] for e in entries if e.get('title') == name and e.get('contentType') == kind
                 and str(e.get('parentMetaId')).startswith('tt')), None)
    if not meta:
        q = urllib.parse.quote(name)
        try:
            metas = json.loads(fetch(f'https://v3-cinemeta.strem.io/catalog/{kind}/top/search={q}.json')).get('metas', [])
        except (OSError, ValueError) as e:
            log(f'title lookup failed: {type(e).__name__}')
            metas = []
        for x in metas:
            if x.get('name', '').casefold() == name.casefold():
                meta = x['id']
                break
    if not meta:
        return None
    return kind, f'{meta}:{int(m[2])}:{int(m[3])}' if m else meta


def offers(kind, vid, filename, size):
    """Every subtitle the installed addons offer, as (language, link)."""
    raw = ' '.join(v for k, v in props('nuvio_addons.properties').items() if k.startswith('installed_addon_urls'))
    bases = list(dict.fromkeys(u[:-len('/manifest.json')] for u in re.findall(r'https?://[^\s"\\,\]]+', raw)
                               if u.endswith('/manifest.json')))
    extra = urllib.parse.urlencode({'filename': filename, 'videoSize': size}, quote_via=urllib.parse.quote)

    def listing(base):
        try:
            man = json.loads(fetch(base + '/manifest.json'))
            if not any((r if isinstance(r, str) else r.get('name')) == 'subtitles' for r in man.get('resources', [])):
                return []
            return json.loads(fetch(f'{base}/subtitles/{kind}/{vid}/{extra}.json', 20)).get('subtitles') or []
        except Exception as e:
            log(f'an addon did not answer: {type(e).__name__}')
            return []

    with ThreadPoolExecutor(8) as ex:
        return [(str(x.get('lang', '')), x['url']) for l in ex.map(listing, bases) for x in l if x.get('url')]


def unpack(data, title):
    """The subtitle inside a gz or zip file; anything else is returned as it is."""
    if data[:2] == b'\x1f\x8b':
        return zlib.decompressobj(31).decompress(data, 8 << 20)
    if data[:4] == b'PK\x03\x04':
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            files = [f for f in z.infolist() if re.search(r'\.(srt|ass|ssa|vtt|sub)$', f.filename, re.I) and f.file_size <= 8 << 20]
            m = re.search(r'S(\d+)E(\d+)', title)
            if m and len(files) > 1:        # a season pack
                this = re.compile(r'(?<!\d)0*%d\s*[xe.]+\s*0*%d(?!\d)' % (int(m[1]), int(m[2])), re.I)
                files = [f for f in files if this.search(f.filename)]
            return z.read(max(files, key=lambda f: f.file_size)) if files else b''
    return data


def speaks(tag, lang):
    return tag.lower().split('-')[0] in LANGS.get(lang, (lang,))


def collect(job, lang, offered):
    """Paths of the subtitles in `lang`: those Nuvio forwarded, then those of the addons."""
    mine = [x['path'] for x in job['given'] if speaks(x['lang'], lang) or not x['lang'] and lang == job['langs'][0]]
    links = [p for p in mine if re.match('https?://', p)] + [u for tag, u in offered if speaks(tag, lang)]

    def grab(item):
        i, url = item
        try:
            p = f"{job['tmp']}/{lang}{i}.sub"
            data = unpack(fetch(url, 20), job['title'])
            with open(p, 'wb') as fh:
                fh.write(data)
            return p
        except Exception as e:
            log(f'a subtitle could not be downloaded: {type(e).__name__}')
            return None

    with ThreadPoolExecutor(8) as ex:
        got = [p for p in ex.map(grab, enumerate(list(dict.fromkeys(links))[:16])) if p]
    return [p for p in mine if os.path.exists(p)] + got


def load(job):
    """Parse the collected subtitles; broken, too short and duplicate ones are dropped."""
    job['cues'], seen = [], set()
    for p in job['subs']:
        try:
            c = parse(p, job.get('lang', ''))
        except OSError:
            continue
        mark = tuple(round(x[0], 1) for x in c)
        if len(c) >= max(30, job['duration'] / 60 * 3) and mark not in seen:
            seen.add(mark)
            job['cues'].append(c)
    return job['cues']


def probe(job):
    if job.get('tracks') and job.get('duration') and job.get('size'):
        st = [{'index': t.get('ff-index'), 'codec_type': {'sub': 'subtitle'}.get(t['type'], t['type']),
               'codec_name': t.get('codec', ''), 'channel_layout': t.get('demux-channels', ''),
               'disposition': {'forced': t.get('forced')}, 'selected': t.get('selected'),
               'tags': {'language': t.get('lang') or '', 'title': t.get('title') or ''}}
              for t in job['tracks'] if not t.get('external')]
        st.sort(key=lambda x: not x['selected'])
        job['audio_index'] = next((x['index'] for x in st if x['codec_type'] == 'audio'), None)
        return streams(job, st)
    out = run(['ffprobe', '-v', 'error', *job['net'], '-show_entries',
               'format=duration,size:stream=index,codec_type,codec_name,channel_layout:stream_tags=language,title:'
               'stream_disposition=forced', '-of', 'json', job['url']], 60)
    info = json.loads(out or b'{}')
    st = info.get('streams', [])
    job['duration'] = float(info['format']['duration'])
    job['size'] = int(info['format'].get('size', 0))
    streams(job, st)


def streams(job, st):
    refs = [s for s in st if s['codec_type'] == 'subtitle' and s['codec_name'] in (*TEXT, IMAGE)
            and not s.get('disposition', {}).get('forced')
            and 'forced' not in s.get('tags', {}).get('title', '').lower()]
    lang = lambda s: s.get('tags', {}).get('language', '').lower()
    job['own'] = {l: next((s['index'] for s in refs if s['codec_name'] in TEXT and speaks(lang(s), l)), None) for l in job['langs']}
    refs.sort(key=lambda s: (s['codec_name'] == IMAGE, lang(s) not in LANGS['en']))
    job['sub_index'] = refs[0]['index'] if refs else None
    job['sub_image'] = bool(refs) and refs[0]['codec_name'] == IMAGE
    audio = [s for s in st if s['codec_type'] == 'audio']
    job['center'] = bool(audio) and re.match(r'[5-7]\.1', audio[0].get('channel_layout', '')) is not None


def languages():
    """The preferred subtitle language in Nuvio, then the second one if it is set."""
    p = props('nuvio_player_settings.properties')
    pick = [next((v for k, v in p.items() if k.startswith(name)), '').lower().split('-')[0]
            for name in ('preferred_subtitle_language', 'secondary_preferred_subtitle_language')]
    first = pick[0] or 'en'
    return [first] + [x for x in pick[1:] if x in LANGS and first in LANGS and x != first]


def read_state(job):
    try:
        with open(job['base'] + '.json', encoding='utf-8') as fh:
            state = json.load(fh)
        if state['v'] == 2 and all(os.path.exists(x['file']) for x in state.get('items', [])):
            return state
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def write_state(job, res):
    with open(job['base'] + '.json.part', 'w', encoding='utf-8') as fh:
        json.dump({'v': 2, **res}, fh, ensure_ascii=False)
    os.replace(job['base'] + '.json.part', job['base'] + '.json')


def prepare(job):
    """Fill in everything mpv does not know. Returns a final answer, or None to go on."""
    job['langs'] = languages()
    job['lang'] = job['langs'][0]
    name = urllib.parse.unquote(urllib.parse.urlparse(job['url']).path.rsplit('/', 1)[-1])
    for f in os.scandir(CACHE):
        if f.is_file() and time.time() - f.stat().st_mtime > 60 * 86400:
            os.unlink(f.path)
    key = '|'.join((job['title'], name, *job['langs'], 'sdh' if job.get('remove_sdh') else ''))
    job['base'] = CACHE + hashlib.sha256(key.encode()).hexdigest()[:24]
    mine = [f.path for f in os.scandir(CACHE) if f.name.startswith(os.path.basename(job['base']))]
    if job.get('force'):
        for p in mine:
            os.unlink(p)
    else:
        for p in mine:
            os.utime(p)
        if os.path.exists(job['base'] + '.manual.srt'):
            try:
                with open(job['base'] + '.manual.json', encoding='utf-8') as fh:
                    mine = json.load(fh)
                return {'ok': True, 'method': 'manual', 'items': [mine] + (read_state(job) or {}).get('items', [])}
            except (OSError, ValueError):
                pass
        state = read_state(job)
        if state:
            return {**state, 'method': 'cache'}
    probe(job)
    job['url'], page = direct(job), job['url']
    own = job['own'][job['lang']]
    if own is not None:
        with open(job['quick'] + '.own', 'w') as fh:        # shown at once, checked meanwhile
            fh.write(str(own))
        if embedded_fits(job, own):
            res = {'ok': True, 'embedded': own}
            write_state(job, res)
            return res
        log('the embedded subtitle looks incomplete or out of sync')
    at = max(0, min(job.get('pos', 0) - 5, job['duration'] - QUICK))
    with ThreadPoolExecutor(1) as ex:
        near = ex.submit(audio_window, job, at, QUICK)
        found = video_id(page, job['title'])
        offered = offers(*found, name, job['size']) if found else []
        job['given'] = [x if isinstance(x, dict) else {'path': x, 'lang': ''} for x in job.get('subs') or []]
        for job['lang'] in job['langs']:
            job['subs'] = collect(job, job['lang'], offered)
            log(f"{job['lang']}: {len(job['subs'])} subtitles, {len(load(job))} usable")
            if job['cues'] or own is not None:
                break
            if job['lang'] != job['langs'][0] and job['own'][job['lang']] is not None:
                return {'ok': True, 'embedded': job['own'][job['lang']]}
        if job.get('quick') and own is None:
            quick(job, audio_signal(near.result()), at)
    return None


def embedded_fits(job, index):
    """Is the embedded subtitle in the right language complete and in time with the speech?"""
    ref = {**job, 'sub_index': index, 'sub_image': False}
    points = [round(job['duration'] * x, 2) for x in (0.25, 0.5, 0.75)]
    with ThreadPoolExecutor(6) as ex:
        audio = ex.map(lambda t: audio_signal(audio_window(job, t, SHORT)), points)
        lines = list(ex.map(lambda t: packets(ref, t, SHORT), points))
        audio = list(audio)
    if sum(map(len, lines)) < 4:
        return False                    # only signs or songs
    late = 0
    for t, sig, found in zip(points, audio, lines):
        if sig and len(found) >= 5:
            cues = [(a, a + d, '') for a, d in found]
            cv = curve(sig, t, cues, [a for a, _ in found])
            mid = len(cv) // 2          # only small shifts: the lines around the window are not known
            near, wide = max(cv[mid - 8:mid + 9]), max(cv[mid - 200:mid + 201])
            late += wide > 0.4 and wide - near > 0.2
    return late < 2


def direct(job):
    """Follow the redirect once instead of for every sample."""
    try:
        head = dict(l.split(': ', 1) for l in job.get('headers', '').split('\r\n') if ': ' in l)
        req = urllib.request.Request(job['url'], headers={'User-Agent': 'Mozilla/5.0', **head, 'Range': 'bytes=0-1'})
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.geturl()
    except Exception:
        return job['url']


def quick(job, sig, at):
    """One offset that is right around the playback position, for use until the full fit is ready."""
    if not sig:
        return
    for speeds in SPEEDS[:1], SPEEDS[1:]:
        best = None
        for cues in job['cues']:
            for speed in speeds:
                c = scaled(cues, speed)
                cv = curve(sig, at, c, [x[0] for x in c])
                k = max(range(len(cv)), key=cv.__getitem__)
                rest = max(cv[:max(0, k - 20)] + cv[k + 21:] or [0])
                if cv[k] >= 0.3 and cv[k] - rest >= 0.06 and (best is None or cv[k] > best[0]):
                    best = (cv[k], k * BIN - MAXSHIFT, c)
        if best:
            write_srt(job['quick'], [(a + best[1], b + best[1], body) for a, b, body in best[2]], job)
            return


def scaled(cues, speed):
    return cues if speed == 1 else [(a * speed, b * speed, body) for a, b, body in cues]


def stamp(x):
    ms = round(x * 1000)
    return '%02d:%02d:%02d,%03d' % (ms // 3600000, ms // 60000 % 60, ms // 1000 % 60, ms % 1000)


def switch(cues, starts, sigs, a, oa, b, ob):
    """The cue where the offset changes from oa to ob: the split that matches the speech best."""
    end = b + len(sigs[b]) * BIN
    line = [None] * (round((end - a) / BIN) + 1)
    for t in (b, a):
        base = round((t - a) / BIN)
        mean = sum(sigs[t]) / len(sigs[t])
        for i, x in enumerate(sigs[t]):
            if base + i < len(line):
                line[base + i] = x - mean
    pre = [0.0]
    for x in line:
        pre.append(pre[-1] + (x or 0.0))

    def gain(cue, o):
        i, j = (min(len(line), max(0, round((x + o - a) / BIN))) for x in cue[:2])
        return pre[j] - pre[i]
    seg = cues[bisect.bisect_left(starts, a - max(oa, ob)):bisect.bisect_right(starts, end - min(oa, ob))]
    if not seg:
        return (a + end) / 2 - oa
    total = sum(gain(c, ob) for c in seg)
    options = [(total, seg[0][0])]
    for n, c in enumerate(seg):
        total += gain(c, oa) - gain(c, ob)
        # lines on both sides of the split must not end up on top of each other
        clash = max(0.0, c[1] + oa - seg[n + 1][0] - ob) / BIN if n + 1 < len(seg) else 0.0
        options.append((total - clash, seg[n + 1][0] if n + 1 < len(seg) else c[0] + 0.001))
    return max(options)[1]


def heard(job, off, cues, starts):
    """Does the speech in the video agree with the offsets taken from the embedded subtitle?"""
    ts = sorted(off)
    pick = sorted({ts[len(ts) * i // 6] for i in (1, 3, 5)})
    with ThreadPoolExecutor(3) as ex:
        sigs = list(ex.map(lambda t: audio_signal(audio_window(job, t, SHORT)), pick))
    votes = []
    for t, sig in zip(pick, sigs):
        if sig:
            cv = curve(sig, t, cues, starts)
            k = round((off[t][0] + MAXSHIFT) / BIN)
            if max(cv) > 0.2:
                votes.append(max(cv[max(0, k - 10):k + 11]) >= max(cv) - 0.08)
    return not votes or sum(votes) * 2 >= len(votes)


class Fit:
    """One subtitle at one speed, matched against the sampled windows."""

    def __init__(self, cues, speed, sigs, pins=(), base=0.10, slope=0.04):
        """pins: (time in the video, offset) pairs the user has confirmed."""
        self.raw, self.speed, self.cues = cues, speed, scaled(cues, speed)
        self.starts = [x[0] for x in self.cues]
        self.ts = sorted(t for t in sigs if sigs[t])
        cv = [curve(sigs[t], t, self.cues, self.starts) for t in self.ts]
        plain = cv
        for at, o in pins:
            i = max(0, bisect.bisect_right(self.ts, at) - 1)
            k = round((o + MAXSHIFT) / BIN)
            cv = cv[:i] + [[x + (2 if abs(n - k) <= 3 else 0) for n, x in enumerate(cv[i])]] + cv[i + 1:]
        self.path = viterbi(cv, base, slope)
        # neighbours that differ by a hair share one offset: the one that suits all of them best
        i = 0
        while i < len(cv):
            j = i + 1
            while j < len(cv) and abs(self.path[j] - self.path[j - 1]) * BIN <= 0.3:
                j += 1
            low, high = min(self.path[i:j]), max(self.path[i:j])
            if (high - low) * BIN <= 0.4:
                self.path[i:j] = [max(range(low, high + 1), key=lambda k: sum(c[k] for c in cv[i:j]))] * (j - i)
            i = j
        self.each = [plain[i][k] for i, k in enumerate(self.path)]
        self.score = sum(self.each) / len(self.each)
        self.off = {t: (k * BIN - MAXSHIFT, q) for t, k, q in zip(self.ts, self.path, self.each)}

    def output(self, sigs):
        """The timed cues, and the times in the video where the offset changes."""
        ts, off, cuts = self.ts, self.off, []
        for a, b in zip(ts, ts[1:]):
            if abs(off[a][0] - off[b][0]) > 0.3:
                cuts.append(switch(self.cues, self.starts, sigs, a, off[a][0], b, off[b][0]))
            else:
                cuts.append((a + b + len(sigs[b]) * BIN) / 2 - off[a][0])
        out = []
        for a, b, body in self.cues:
            o = off[ts[bisect.bisect_right(cuts, a)]][0]
            out.append((a + o, b + o, body))
        return out, [round(c + off[t][0], 2) for c, t, u in zip(cuts, ts, ts[1:]) if abs(off[t][0] - off[u][0]) > 0.3]


def alike(a, b):
    """Is it the same translation, only timed differently?"""
    a, b = ({re.sub(r'\W+', '', x[2]).casefold() for x in c} for c in (a, b))
    return len(a & b) > 0.7 * min(len(a), len(b))


class Signals:
    """What was sampled from the video so far."""

    def __init__(self, job, mode, saved=None):
        self.job, self.raw, self.sigs = job, {}, {float(t): x for t, x in (saved or {}).items()}
        self.sample, self.signal = (sub_window, sub_signal) if mode == 'subs' else (audio_window, audio_signal)

    def read(self, ts, start, win):
        with ThreadPoolExecutor(8) as ex:
            for t, x in zip(ts, ex.map(lambda t: self.sample(self.job, t + start, win), ts)):
                self.raw[t] = self.raw.get(t, []) + x
                self.sigs[t] = self.signal(self.raw[t])

    def refine(self, fit, make):
        """Add windows where the offset jumps, then solve again."""
        for _ in range(4):
            mids = [round((a + b) / 2, 2) for a, b, i, j in zip(fit.ts, fit.ts[1:], fit.path, fit.path[1:])
                    if abs(i - j) * BIN > 0.3 and b - a > len(self.sigs[a]) * BIN + 5]
            mids = [t for t in mids if t not in self.sigs]
            if not mids:
                break
            self.read(mids, 0, WIN)
            fit = make()
        return fit

    def save(self):
        """Kept so that a correction by hand needs no second download."""
        with open(self.job['base'] + '.signal.json', 'w') as fh:
            json.dump({t: x and [round(v, 2) for v in x] for t, x in self.sigs.items()}, fh)


def sample_points(dur):
    count = max(6, min(14, round(dur / 330)))
    return [round(dur * (0.03 + 0.90 * i / (count - 1)), 2) for i in range(count)]


def solve(job, mode):
    """The matching subtitles, best first, with the signals they were matched against."""
    # Measured with subtitles of other episodes: they reach 0.39 on short windows and 0.26 on long ones.
    floor, sure = (0.42, 0.65) if mode == 'subs' else (0.27, 0.5)
    dur = job['duration']
    points = sample_points(dur)
    found = Signals(job, mode)
    raw, sigs, read = found.raw, found.sigs, found.read

    def rank():
        """Each subtitle at its best speed."""
        fits = []
        for c in job['cues']:
            tries = [Fit(c, 1.0, sigs)]
            if tries[0].score < sure:
                tries += [Fit(c, s, sigs) for s in SPEEDS[1:]]
            fits.append(max(tries, key=lambda f: f.score - bar(f)))
        return sorted(fits, key=lambda f: bar(f) - f.score)

    def bar(f):
        """The score a subtitle needs; more tries and shorter windows make chance matches likelier."""
        return sure if any(len(raw[t]) * BIN < min(WIN, dur - t) * 0.6 for t in f.ts) else floor + 0.05 * (f.speed != 1)

    enough = max(3, len(points) // 2)
    read(points, 0, SHORT)
    fits = rank() if sum(map(bool, sigs.values())) >= enough else []
    # longer windows only where the short ones leave a doubt
    weak = points if not fits or fits[0].score < sure else [t for t in points if fits[0].off.get(t, (0, 0))[1] < floor]
    if weak:
        read(weak, SHORT, WIN - SHORT)
        fits = rank() if sum(map(bool, sigs.values())) >= enough else []
    if any(sigs.values()):
        found.save()
    if not fits or fits[0].score < bar(fits[0]):
        return [], sigs
    best = max([fits[0]] + [Fit(fits[0].raw, s, sigs) for s in FINE if s != fits[0].speed],
               key=lambda f: f.score + 0.02 * (f.speed == fits[0].speed))
    best = found.refine(best, lambda: Fit(best.raw, best.speed, sigs))
    found.save()
    if mode == 'subs' and job.get('mode', 'auto') == 'auto' and not heard(job, best.off, best.cues, best.starts):
        log('the embedded subtitle disagrees with the speech')
        return [], sigs
    picked = [best]
    for f in fits[1:]:
        if len(picked) < CHOICES and f.score >= bar(f) and not any(alike(f.raw, p.raw) for p in picked):
            f = Fit(f.raw, f.speed, sigs)
            if f.score >= bar(f):
                picked.append(f)
    return picked, sigs


def correct(job):
    """The user pointed at a line and the moment it is spoken: time the whole subtitle again around that."""
    pin = job['pin']                    # {file, at, cue, before: earlier pins, synced: is it a file made here}
    cues = parse(pin['file'], job.get('lang', ''))
    try:
        with open(job['base'] + '.signal.json') as fh:
            saved = json.load(fh)
    except (OSError, ValueError):
        saved = {}
    probe(job)
    job['url'] = direct(job)
    found = Signals(job, 'audio', saved)
    if not any(found.sigs.values()):
        found.read(sample_points(job['duration']), 0, WIN)
    near = round(max(0, min(pin['at'] - WIN / 2, job['duration'] - WIN)), 2)
    if not any(found.sigs[t] and t + 5 <= pin['at'] <= t + len(found.sigs[t]) * BIN - 5 for t in found.sigs):
        found.read([near], 0, WIN)
    if not any(found.sigs.values()):
        return {'ok': False, 'error': 'nothing to compare with'}

    def make(speed):
        # after this shift the line the user picked needs no offset at all
        move = pin['at'] - pin['cue'] * speed
        moved = [(a + move / speed, b + move / speed, body) for a, b, body in cues]
        return Fit(moved, speed, found.sigs, [(pin['at'], 0.0)] + [(at, -move) for at in pin.get('before', [])])
    best = max((make(s) for s in (SPEEDS[:1] if pin.get('synced') else SPEEDS)), key=lambda f: f.score - 0.05 * (f.speed != 1))
    best = found.refine(best, lambda: make(best.speed))
    found.save()
    out, turns = best.output(found.sigs)
    file = job['base'] + '.manual.srt'
    write_srt(file, out, job)
    item = {'file': file, 'lang': job.get('lang', ''), 'turns': turns, 'score': round(best.score, 2), 'method': 'manual',
            'level': 'high' if best.score >= 0.45 else 'fair' if best.score >= 0.3 else 'low', 'pins': pin.get('before', []) + [pin['at']]}
    with open(job['base'] + '.manual.json', 'w', encoding='utf-8') as fh:
        json.dump(item, fh, ensure_ascii=False)
    log(f'timed again around a picked line: score {best.score:.2f}, offsets {[(round(t), round(o, 2)) for t, (o, _) in best.off.items()]}')
    return {'ok': True, 'items': [item]}


def main(job):
    job['net'] = ['-headers', job['headers']] if job.get('headers') else []
    if job.get('pin'):
        job['langs'] = languages()
        return correct(job)
    if 'title' in job:
        done = prepare(job)
        if done:
            return done
    else:
        load(job)
    own = (job.get('own') or {}).get(job.get('lang'))
    spare = {'ok': True, 'embedded': own} if own is not None else None       # better than nothing
    if not job['cues']:
        return spare or {'ok': False, 'error': 'no usable subtitle'}
    modes = ['subs', 'audio'] if job.get('mode', 'auto') == 'auto' else [job['mode']]
    if job.get('sub_index') is None or job.get('sub_index') == own:
        modes = [m for m in modes if m != 'subs']
    for mode in modes:
        fits, sigs = solve(job, mode)
        if not fits:
            continue
        items = []
        for n, f in enumerate(fits, 1):
            cues, turns = f.output(sigs)
            file = f"{job['base']}.{n}.srt"
            write_srt(file, cues, job)
            high, fair = (0.65, 0.5) if mode == 'subs' else (0.45, 0.3)
            items.append({'file': file, 'lang': job.get('lang', ''), 'turns': turns, 'score': round(f.score, 2), 'method': mode,
                          'level': 'high' if f.score >= high else 'fair' if f.score >= fair else 'low'})
        res = {'ok': True, 'items': items}
        write_state(job, res)
        best = fits[0]
        log(f'synced by {mode}: score {best.score:.2f}, speed {best.speed:.4f}, {len(items)} kept, '
            f'offsets {[(round(t), round(o, 2), round(q, 2)) for t, (o, q) in best.off.items()]}')
        return res
    return spare or {'ok': False, 'error': 'no confident match'}


if __name__ == '__main__':
    import tempfile
    if sys.argv[1:] == ['--version']:
        sys.exit(print(VERSION))
    if len(sys.argv) > 1:
        with open(sys.argv[1], 'rb') as fh:
            data = fh.read()
        os.unlink(sys.argv[1])
    else:
        data = sys.stdin.buffer.read()
    os.makedirs(CACHE, mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='subfit-') as tmp:
        real = json.loads(data)        # always UTF-8, whatever the system code page is
        real['tmp'] = tmp
        try:
            res = main(real)
        except Exception as e:
            log(traceback.format_exc())
            res = {'ok': False, 'error': type(e).__name__}
        if not res['ok']:
            log(f"no result: {res['error']}")
        if real.get('base'):
            res['base'] = real['base']
    sys.stdout.buffer.write(json.dumps(res, ensure_ascii=False).encode() + b'\n')
