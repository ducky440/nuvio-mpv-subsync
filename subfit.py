#!/usr/bin/env python3
"""Fit subtitles to a (streamed) video by sampling a few windows of it.

Reads a JSON job on stdin, or from the file given as argument (deleted after reading): {url, duration, subs:[paths], out, mode:auto|subs|audio, sub_index, headers}
Prints a JSON result: {ok, file, source, method, offsets, score} or {ok:false, error}
"""
import array, bisect, hashlib, json, os, re, subprocess, sys, time, unicodedata
import urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

BIN = 0.05            # seconds per bin
MAXSHIFT = 60.0       # largest offset searched
WIN = 75.0            # seconds sampled per window
QUICK = 50.0          # seconds sampled around the playback position first
CUE = re.compile(r'(?:(\d+):)?(\d+):(\d+)[.,](\d+)\s*-->\s*(?:(\d+):)?(\d+):(\d+)[.,](\d+)[^\n]*\n(.*?)(?=\n\s*\n|\Z)', re.S)


WINDOWS = os.name == 'nt'
HERE = os.path.dirname(os.path.abspath(__file__))


def parse(path, lang=''):
    raw = open(path, 'rb').read()
    for enc in ('utf-8-sig', CODEPAGE.get(lang, 'cp1252')):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            text = raw.decode('latin-1')
    t = lambda h, m, s, f: int(h or 0) * 3600 + int(m) * 60 + int(s) + int(f.ljust(3, '0')[:3]) / 1000
    cues = []
    for g in CUE.findall(text.replace('\r', '')):
        a, b, body = t(*g[:4]), t(*g[4:8]), g[8].strip()
        if body and 0 < b - a < 15 and 'OpenSubtitles v3+' not in body:
            cues.append((a, b, body))
    return sorted(cues)


def run(cmd, timeout):
    own = os.path.join(HERE, 'ffmpeg', cmd[0] + '.exe')     # the copy the Windows installer downloads
    if WINDOWS and os.path.exists(own):
        cmd = [own, *cmd[1:]]
    try:
        return subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=timeout,
                              creationflags=subprocess.CREATE_NO_WINDOW if WINDOWS else 0).stdout
    except subprocess.TimeoutExpired:
        return b''


def sub_window(job, start):
    """Speech mask from the embedded subtitle, or None."""
    out = run(['ffprobe', '-v', 'error', *job['net'], '-select_streams', str(job['sub_index']),
               '-read_intervals', f'{start}%+{WIN}', '-show_entries', 'packet=pts_time,duration_time,size',
               '-of', 'csv=p=0', job['url']], 60).decode()
    sig, n = [0.0] * int(WIN / BIN), 0
    lines = [line.split(',') for line in out.splitlines()]
    if job.get('sub_image'):
        # PGS has no durations: a picture stays until the next packet, and a tiny packet only clears the screen
        lines = [x for x in lines if len(x) > 2 and x[0] != 'N/A' and x[2].isdigit()]
        ends = [x[0] for x in lines[1:]] + [start + WIN]
        lines = [(x[0], float(e) - float(x[0])) for x, e in zip(lines, ends) if int(x[2]) >= 100]
    for x in lines:
        try:
            a, d = float(x[0]), float(x[1])
        except (ValueError, IndexError):
            continue
        i, j = max(0, int((a - start) / BIN)), min(len(sig), int((a + min(d, 10) - start) / BIN))
        if i < j:
            n += 1
            sig[i:j] = [1.0] * (j - i)
    return sig if n >= 4 else None


def audio_window(job, start, win=WIN):
    """Loudness of the speech band; the centre channel is used when there is one."""
    pan = 'pan=mono|c0=FC,' if job.get('center') else ''
    out = run(['ffmpeg', '-nostdin', '-v', 'error', *job['net'], '-ss', str(start), '-i', job['url'], '-t', str(win),
               '-map', '0:%d' % job['audio_index'] if job.get('audio_index') is not None else '0:a:0', '-af', pan + 'highpass=f=250,lowpass=f=3400', '-ac', '1',
               '-ar', '8000', '-f', 's16le', '-'], 60)
    pcm = array.array('h'); pcm.frombytes(out[:len(out) // 2 * 2])
    step = int(8000 * BIN)
    lev = [sum(map(abs, pcm[i:i + step])) / step + 1 for i in range(0, len(pcm) - step, step)]
    if len(lev) < win / BIN * 0.6:
        return None
    s = sorted(lev); lo, hi = s[len(s) // 5], s[len(s) * 9 // 10]
    if hi < lo * 2:
        return None
    from math import log
    span = log(hi / lo)
    return [min(1.0, max(0.0, log(x / lo) / span)) for x in lev]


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
    with open(NUVIO + name, encoding='latin-1') as fh:
        for line in fh.read().splitlines():
            m = re.match(r'((?:\\.|[^=\\])*)=(.*)', line)
            if m and line[:1] != '#':
                d[un(m[1])] = un(m[2])
    return d


def fetch(url, timeout=12):
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(8 << 20)


def video_id(url, title):
    """(type, id) of what Nuvio is playing."""
    entries = []
    for k, v in props('nuvio_watch_progress.properties').items():
        if k.startswith('watch_progress_'):
            entries += json.loads(v, strict=False).get('entries', [])
    for e in entries:
        if e.get('lastSourceUrl') == url:
            return e['contentType'], e['videoId']
    m = re.match(r'(.*?) - S(\d+)E(\d+)(?: - |$)', title)
    name, kind = (m[1], 'series') if m else (title, 'movie')
    meta = next((e['parentMetaId'] for e in entries if e.get('title') == name and e.get('contentType') == kind
                 and str(e.get('parentMetaId')).startswith('tt')), None)
    if not meta:
        q = urllib.parse.quote(name)
        for x in json.loads(fetch(f'https://v3-cinemeta.strem.io/catalog/{kind}/top/search={q}.json')).get('metas', []):
            if x.get('name', '').casefold() == name.casefold():
                meta = x['id']
                break
    if not meta:
        return None
    return kind, f'{meta}:{int(m[2])}:{int(m[3])}' if m else meta


def candidates(kind, vid, filename, size, lang, folder):
    """Download every subtitle in `lang` that the installed addons offer."""
    want = LANGS.get(lang, (lang,))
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
        except Exception:
            return []

    def grab(item):
        i, url = item
        try:
            p = f'{folder}/cand{i}.sub'
            with open(p, 'wb') as fh:
                fh.write(fetch(url, 20))
            return p
        except Exception:
            return None

    with ThreadPoolExecutor(8) as ex:
        found = [x for l in ex.map(listing, bases) for x in l
                 if str(x.get('lang', '')).lower().split('-')[0] in want and x.get('url')]
        urls = list(dict.fromkeys(x['url'] for x in found))[:16]
        return [p for p in ex.map(grab, enumerate(urls)) if p]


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
    job['own'] = next((s['index'] for s in refs if s['codec_name'] in TEXT and lang(s) in LANGS.get(job['lang'], (job['lang'],))), None)
    refs.sort(key=lambda s: (s['codec_name'] == IMAGE, lang(s) not in LANGS['en']))
    job['sub_index'] = refs[0]['index'] if refs else None
    job['sub_image'] = bool(refs) and refs[0]['codec_name'] == IMAGE
    audio = [s for s in st if s['codec_type'] == 'audio']
    job['center'] = bool(audio) and re.match(r'[5-7]\.1', audio[0].get('channel_layout', '')) is not None


def prepare(job):
    """Fill in everything mpv does not know. Returns a final answer, or None to go on."""
    job['lang'] = next((v for k, v in props('nuvio_player_settings.properties').items()
                        if k.startswith('preferred_subtitle_language')), 'en').lower().split('-')[0]
    name = urllib.parse.unquote(urllib.parse.urlparse(job['url']).path.rsplit('/', 1)[-1])
    os.makedirs(CACHE, mode=0o700, exist_ok=True)
    for f in os.scandir(CACHE):
        if f.is_file() and time.time() - f.stat().st_mtime > 60 * 86400:
            os.unlink(f.path)
    key = hashlib.sha256(f"{job['title']}|{name}|{job['lang']}".encode()).hexdigest()[:24]
    job['out'] = CACHE + key + '.srt'
    side = job['out'][:-4] + '.json'
    if os.path.exists(job['out']) and os.path.exists(side) and not job.get('force'):
        return {'ok': True, 'turns': json.load(open(side)), 'file': job['out'], 'method': 'cache', 'lang': job['lang']}
    probe(job)
    if job['own'] is not None:
        return {'ok': True, 'embedded': job['own'], 'lang': job['lang']}
    at = max(0, min(job.get('pos', 0) - 5, job['duration'] - QUICK))
    with ThreadPoolExecutor(2) as ex:
        page = job['url']
        job['url'] = direct(job)
        near = ex.submit(audio_window, job, at, QUICK)
        found = video_id(page, job['title'])
        # Nuvio can forward subtitles as links; candidates() downloads those from the same addons
        job['subs'] = [p for p in job.get('subs', []) if os.path.exists(p)]
        if found:
            job['subs'] += candidates(*found, name, job['size'], job['lang'], job['tmp'])
        if job.get('quick'):
            quick(job, near.result(), at)
    return None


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
    best = None
    for p in job['subs']:
        c = parse(p, job.get('lang', ''))
        if len(c) < max(30, job['duration'] / 60 * 3):
            continue
        cv = curve(sig, at, c, [x[0] for x in c])
        k = max(range(len(cv)), key=cv.__getitem__)
        rest = max(cv[:max(0, k - 20)] + cv[k + 21:] or [0])
        if cv[k] >= 0.3 and cv[k] - rest >= 0.06 and (best is None or cv[k] > best[0]):
            best = (cv[k], k * BIN - MAXSHIFT, c)
    if best:
        with open(job['quick'] + '.part', 'w', encoding='utf-8') as fh:
            for i, (a, b, body) in enumerate(best[2]):
                if a + best[1] >= 0:
                    fh.write(f'{i + 1}\n{stamp(a + best[1])} --> {stamp(b + best[1])}\n{body}\n\n')
        os.replace(job['quick'] + '.part', job['quick'])


def stamp(x):
    ms = round(x * 1000)
    return '%02d:%02d:%02d,%03d' % (ms // 3600000, ms // 60000 % 60, ms // 1000 % 60, ms % 1000)


def switch(cues, starts, sigs, a, oa, b, ob):
    """The cue where the offset changes from oa to ob: the split that matches the speech best."""
    end = b + WIN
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
        options.append((total, seg[n + 1][0] if n + 1 < len(seg) else c[0] + 0.001))
    return max(options)[1]


def heard(job, off, cues, starts):
    """Does the speech in the video agree with the offsets taken from the embedded subtitle?"""
    ts = sorted(off)
    pick = sorted({ts[len(ts) * i // 8] for i in (1, 3, 5, 7)})
    with ThreadPoolExecutor(4) as ex:
        sigs = list(ex.map(lambda t: audio_window(job, t), pick))
    votes = []
    for t, sig in zip(pick, sigs):
        if sig:
            cv = curve(sig, t, cues, starts)
            k = round((off[t][0] + MAXSHIFT) / BIN)
            if max(cv) > 0.2:
                votes.append(max(cv[max(0, k - 10):k + 11]) >= max(cv) - 0.08)
    return not votes or sum(votes) * 2 >= len(votes)


def main(job):
    job['net'] = ['-headers', job['headers']] if job.get('headers') else []
    if 'title' in job:
        done = prepare(job)
        if done:
            return done
    subs, seen = [], set()
    for p in job['subs']:
        try:
            c = parse(p, job.get('lang', ''))
        except OSError:
            continue
        mark = tuple(round(x[0], 1) for x in c)
        if len(c) >= max(30, job['duration'] / 60 * 3) and mark not in seen:
            seen.add(mark)
            subs.append((p, c, [x[0] for x in c]))
    if not subs:
        return {'ok': False, 'error': 'no usable subtitle'}
    dur = job['duration']
    count = max(6, min(14, round(dur / 330)))
    points = [round(dur * (0.03 + 0.90 * i / (count - 1)), 2) for i in range(count)]
    modes = ['subs', 'audio'] if job.get('mode', 'auto') == 'auto' else [job['mode']]
    if job.get('sub_index') is None:
        modes = [m for m in modes if m != 'subs']
    for mode in modes:
        sample = sub_window if mode == 'subs' else audio_window
        floor, base, slope = (0.42, 0.10, 0.04) if mode == 'subs' else (0.22, 0.10, 0.04)
        with ThreadPoolExecutor(8) as ex:
            sigs = dict(zip(points, ex.map(lambda t: sample(job, t), points)))
        good = [t for t in points if sigs[t]]
        if len(good) < max(3, count // 2):
            continue
        ranked = []
        for p, c, s in subs:
            cv = [curve(sigs[t], t, c, s) for t in good]
            path = viterbi(cv, base, slope)
            sc = [cv[i][k] for i, k in enumerate(path)]
            ranked.append((sum(sc) / len(sc), p, c, s, path, sc))
        ranked.sort(key=lambda r: -r[0])
        score, p, cues, starts, path, sc = ranked[0]
        if score < floor:
            continue
        # add windows where the offset jumps, then solve again
        for _ in range(3):
            mids = [round((a + b) / 2, 2) for a, b, i, j in zip(good, good[1:], path, path[1:])
                    if abs(i - j) * BIN > 0.3 and b - a > WIN]
            mids = [t for t in mids if t not in sigs]
            if not mids:
                break
            with ThreadPoolExecutor(8) as ex:
                sigs.update(zip(mids, ex.map(lambda t: sample(job, t), mids)))
            good = sorted(t for t in sigs if sigs[t])
            cv = [curve(sigs[t], t, cues, starts) for t in good]
            path = viterbi(cv, base, slope)
            sc = [cv[i][k] for i, k in enumerate(path)]
        off = {t: (k * BIN - MAXSHIFT, q) for t, k, q in zip(good, path, sc)}
        if mode == 'subs' and 'audio' in modes and not heard(job, off, cues, starts):
            continue            # the embedded subtitle itself is out of sync
        ts = sorted(off)
        # between two windows with different offsets, switch at the longest silence
        cuts = []
        for a, b in zip(ts, ts[1:]):
            if abs(off[a][0] - off[b][0]) > 0.3:
                cuts.append(switch(cues, starts, sigs, a, off[a][0], b, off[b][0]))
            else:
                cuts.append((a + b + WIN) / 2 - off[a][0])
        f = stamp
        with open(job['out'] + '.part', 'w', encoding='utf-8') as fh:
            n = 0
            for a, b, body in cues:
                o = off[ts[bisect.bisect_right(cuts, a)]][0]
                if a + o >= 0:
                    n += 1
                    fh.write(f'{n}\n{f(a + o)} --> {f(b + o)}\n{body}\n\n')
        turns = [round(c + off[t][0], 2) for c, t, u in zip(cuts, ts, ts[1:]) if abs(off[t][0] - off[u][0]) > 0.3]
        with open(job['out'][:-4] + '.json', 'w') as fh:
            json.dump(turns, fh)
        os.replace(job['out'] + '.part', job['out'])
        return {'ok': True, 'file': job['out'], 'turns': turns, 'source': p, 'method': mode, 'lang': job.get('lang', ''), 'score': round(score, 2),
                'offsets': [[round(t), round(off[t][0], 2), round(off[t][1], 2)] for t in ts],
                'ranking': [[r[1].rsplit('/', 1)[-1], round(r[0], 2)] for r in ranked]}
    return {'ok': False, 'error': 'no confident match'}


if __name__ == '__main__':
    import tempfile
    if len(sys.argv) > 1:
        with open(sys.argv[1], 'rb') as fh:
            data = fh.read()
        os.unlink(sys.argv[1])
    else:
        data = sys.stdin.buffer.read()
    with tempfile.TemporaryDirectory(prefix='subfit-') as tmp:
        real = json.loads(data)        # always UTF-8, whatever the system code page is
        real['tmp'] = tmp
        try:
            res = main(real)
        except Exception as e:
            res = {'ok': False, 'error': type(e).__name__}
    sys.stdout.buffer.write(json.dumps(res, ensure_ascii=False).encode() + b'\n')
