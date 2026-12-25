"""Drives a real mpv (without a window) through a sync, the keys and a reopening.
Usage: python3 tests/mpv_run.py AUDIO SUBTITLE [OTHER_TRANSLATION]"""
import http.server, json, os, subprocess, sys, tempfile, threading
sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_subfit import ROOT, Server, srt, subfit

DRIVER = r'''
local step, t0 = 0, mp.get_time()
local function say(s) print('STEP ' .. s) end
local function sub() return mp.get_property_native('current-tracks/sub') or {} end
local plan = {
  function() if (sub()['external-filename'] or ''):match('%.srt$') and not (sub().title or ''):match('hızlı') then
      say('synced: ' .. sub().title .. ' ' .. sub()['external-filename']) mp.command('keypress Alt+y') return true end end,
  function() if (sub()['external-filename'] or ''):match('%.2%.srt$') or os.getenv('ONE') then say('next: ' .. (sub()['external-filename'] or '')) return true end end,
  function() mp.set_property_native('pause', true) mp.commandv('seek', os.getenv('AT'), 'absolute+exact') return true end,
  function() if not mp.get_property_native('seeking') then mp.command('keypress y') return true end end,
  function() mp.command('keypress ENTER') return true end,
  function() if (sub()['external-filename'] or ''):match('manual') then say('corrected: ' .. sub()['external-filename'] .. ' delay ' .. mp.get_property('sub-delay')) mp.command('quit') return true end end,
}
if os.getenv('AGAIN') then plan = { function() if sub()['external-filename'] then
  say('reopened after ' .. string.format('%.1f', mp.get_time() - t0) .. 's: ' .. sub()['external-filename']) mp.command('quit') return true end end } end
mp.add_periodic_timer(1, function()
  if mp.get_time() - t0 > 90 then say('TIMEOUT at step ' .. (step + 1)) mp.command('quit 3') end
  if plan[step + 1] and plan[step + 1]() then step = step + 1 end
end)
'''

with tempfile.TemporaryDirectory() as home:
    nuvio = home + '/.var/app/com.nuvio.media.desktop/config/nuvio/'
    os.makedirs(nuvio)
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Server)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    web = f'http://127.0.0.1:{server.server_port}'
    cues, other = subfit.parse(sys.argv[2]), subfit.parse((sys.argv + sys.argv[-1:])[3])
    ext = os.path.splitext(sys.argv[1])[1]
    with open(sys.argv[1], 'rb') as fh:
        Server.files = {'/v' + ext: fh.read(), '/addon/manifest.json': b'{"resources":["subtitles"]}',
                        '/a.srt': srt(cues, lambda x: x + 6).encode(), '/b.srt': srt(other, lambda x: x / subfit.PAL).encode()}
    Server.files['/addon/subtitles/series/tt1:1:2/'] = json.dumps(
        {'subtitles': [{'lang': 'tur', 'url': web + x} for x in ('/a.srt', '/b.srt')]}).encode()
    for name, text in {'nuvio_player_settings': 'preferred_subtitle_language_1=tr',
                       'nuvio_addons': f'installed_addon_urls_1=["{web}/addon/manifest.json"]',
                       'nuvio_watch_progress': 'watch_progress_1=' + json.dumps({'entries': [
                           {'lastSourceUrl': f'{web}/v{ext}', 'contentType': 'series', 'videoId': 'tt1:1:2'}]})}.items():
        with open(nuvio + name + '.properties', 'w') as fh:
            fh.write(text + '\n')
    with open(home + '/driver.lua', 'w') as fh:
        fh.write(DRIVER)
    code = 0
    for extra in ({}, {'AGAIN': '1'}):
        out = subprocess.run(['mpv', '--no-config', '--vo=null', '--ao=null', '--script=' + ROOT + '/subfit.lua', '--script=' + home + '/driver.lua',
                              '--force-media-title=Show - S1E2 - Name', f'{web}/v{ext}'], env={**os.environ, 'HOME': home, 'AT': str(other[len(other) // 3][0]), **extra},
                             capture_output=True, text=True)
        code = code or out.returncode
        print('\n'.join(x for x in out.stdout.splitlines() + out.stderr.splitlines() if 'STEP' in x or 'subfit' in x or 'rror' in x))
    cache = home + '/.cache/nuvio-subfit/'
    for name in sorted(os.listdir(cache)):
        if name.endswith('.srt'):
            got = subfit.parse(cache + name)
            truth = min((cues, other), key=lambda c: abs(len(c) - len(got)) + (c[9][2] != got[9][2]) * 99)
            print(name[25:], 'largest error %.2f s' % max(abs(x[0] - y[0]) for x, y in zip(got, truth)))
    with open(cache + 'subfit.log', encoding='utf-8') as fh:
        print(fh.read())
    sys.exit(code)
