-- Finds subtitles in Nuvio's preferred language, times them to the playing video and selects them.
-- Linux: loaded only from nuvio.conf. Windows: installed as an mpv script, active only when Nuvio opened mpv.
-- Alt+s runs it again. Alt+y: the next synced subtitle (another translation).
-- y: press when a line starts, then pick that line; the subtitle moves to match, first here, then in the whole video.
local utils = require 'mp.utils'
local input = require 'mp.input'
local windows = mp.get_property('platform') == 'windows'
-- Nuvio on Windows gives every mpv it opens a pipe with this name
if windows and not mp.get_property('input-ipc-server', ''):match('^\\\\.\\pipe\\mpv%-%x+%-%x+%-') then return end
local dir = mp.get_script_directory() or (debug.getinfo(1, 'S').source:match('^@(.*)[/\\]') or '.')
local python = windows and dir .. '/python/python.exe' or 'python3'
local running, timer
local manual           -- {at, delay, path}: the user has set the timing by hand
local items, current = {}, nil      -- synced subtitles, best first, and the one in use
local base             -- where the results for this video are kept
local ours = {}        -- files made here, so they are not taken for subtitles that came with the video
local span             -- {from, to, delay}: a correction on top of the automatic timing
local quick
local runs = 0
if windows then
    quick = ('%s\\subfit-%d.srt'):format(os.getenv('TEMP') or '.', mp.get_property_number('pid', 0))
else
    quick = os.tmpname()
end
os.remove(quick)
ours[quick] = true
local opts = { remove_sdh = false }     -- script-opts: subfit-remove_sdh=yes
require('mp.options').read_options(opts, 'subfit')

-- messages follow the subtitle language chosen in Nuvio
local texts = {
    ['Select an external subtitle first (j)'] = 'Önce harici bir altyazı seç (j)',
    ['Could not read the lines of this subtitle'] = 'Bu altyazının replikleri okunamadı',
    ['Line you heard:'] = 'Duyduğun replik:',
    ['Subtitle adjusted (%+.1f s)'] = 'Altyazı ayarlandı (%+.1f sn)',
    ['Syncing subtitles…'] = 'Altyazı senkronlanıyor…',
    ["Selected the video's own subtitle"] = 'Videonun kendi altyazısı seçildi',
    ['Synced subtitle ready'] = 'Senkron altyazı hazır',
    ['Your corrected subtitle is ready'] = 'Düzelttiğin altyazı hazır',
    ['confidence'] = 'güven', ['high'] = 'yüksek', ['fair'] = 'orta', ['low'] = 'düşük',
    ['timing changes'] = 'kayma değişimi',
    ['if it is off, press y on a line'] = 'kayıksa bir replikte y\'ye bas',
    ['No confident match, subtitle left as it was'] = 'Altyazı güvenle senkronlanamadı, olduğu gibi bırakıldı',
    ['Subtitle timed to this scene'] = 'Altyazı bu sahneye göre ayarlandı',
    ['Timing the whole video to this line…'] = 'Tüm video bu repliğe göre ayarlanıyor…',
    ['The whole video follows the line you picked'] = 'Tüm video seçtiğin repliğe göre ayarlandı',
    ['Subtitle %d of %d'] = 'Altyazı %d / %d',
    ['There is no other synced subtitle'] = 'Başka senkron altyazı yok',
    ['Synced'] = 'Senkron', ['Synced (quick)'] = 'Senkron (hızlı)',
}
local turkish = false
do
    local folder = windows and (os.getenv('APPDATA') or '') .. '\\Nuvio\\'
        or (os.getenv('HOME') or '') .. '/.var/app/com.nuvio.media.desktop/config/nuvio/'
    local fh = io.open(folder .. 'nuvio_player_settings.properties', 'r')
    if fh then
        for line in fh:lines() do
            local v = line:match('^preferred_subtitle_language[_%d]*=(%a+)')
            if v then turkish = v:lower() == 'tr' break end
        end
        fh:close()
    end
end
local function T(text) return turkish and texts[text] or text end

local function drop_quick()
    if timer then timer:kill(); timer = nil end
    for _, t in ipairs(mp.get_property_native('track-list')) do
        if t.type == 'sub' and t['external-filename'] == quick then mp.commandv('sub-remove', t.id) end
    end
    os.remove(quick)
    os.remove(quick .. '.own')
end

local function select_embedded(index)
    for _, t in ipairs(mp.get_property_native('track-list')) do
        if t.type == 'sub' and not t.external and t['ff-index'] == index then
            mp.set_property_number('sid', t.id)
            return
        end
    end
end

local function read_cues(path)
    local fh = io.open(path, 'r')
    if not fh then return {} end
    local cues, cur = {}, nil
    for line in (fh:read('*a'):gsub('\r', '') .. '\n'):gmatch('(.-)\n') do
        local h, m, sec, ms = line:match('^%s*(%d*):?(%d%d):(%d%d)[.,](%d+)%s*%-%->')
        if m then
            cur = { t = (tonumber(h) or 0) * 3600 + m * 60 + sec + tonumber('0.' .. ms), text = '' }
            cues[#cues + 1] = cur
        elseif line:match('^%s*$') then
            cur = nil
        elseif cur then
            cur.text = cur.text .. (cur.text ~= '' and ' ' or '') .. line
        end
    end
    local out = {}
    for _, c in ipairs(cues) do
        c.text = c.text:gsub('<[^>]*>', ''):gsub('{\\[^}]*}', ''):gsub('&lt;', '<'):gsub('&gt;', '>'):gsub('&amp;', '&')
        if c.text:match('%S') then out[#out + 1] = c end
    end
    table.sort(out, function(a, b) return a.t < b.t end)
    return out
end

local function external(file)
    for _, t in ipairs(mp.get_property_native('track-list')) do
        if t.type == 'sub' and t.external and t['external-filename'] == file then return t end
    end
end

local function forget(file)
    local t = external(file)
    if t then mp.commandv('sub-remove', t.id) end
end

local function show(item, flag)
    ours[item.file] = true
    forget(item.file)          -- the file may have changed since it was loaded
    if flag ~= 'auto' then
        current, span = item, nil
        mp.set_property_number('sub-delay', 0)
    end
    mp.commandv('sub-add', item.file, flag or 'select', T('Synced'), item.lang or '')
end

local function describe(item)
    if item.method == 'manual' then return T('Your corrected subtitle is ready') end
    local text = T('Synced subtitle ready')
    if item.level then text = ('%s\n%s: %s'):format(text, T('confidence'), T(item.level)) end
    if item.turns and #item.turns > 0 then text = ('%s, %d %s'):format(text, #item.turns, T('timing changes')) end
    if item.level == 'low' then text = text .. '\n' .. T('if it is off, press y on a line') end
    return text
end

-- Runs subfit.py; done(result, error text) is not called when the video changed meanwhile.
local function call(job, done)
    local url = mp.get_property('path', '')
    job.url, job.title = url, mp.get_property('media-title', '')
    job.duration, job.size = mp.get_property_number('duration'), mp.get_property_number('file-size')
    job.tracks, job.remove_sdh = mp.get_property_native('track-list'), opts.remove_sdh
    -- what mpv itself sends, for servers that insist on it
    local headers = {}
    local given = {}
    for _, h in ipairs(mp.get_property_native('http-header-fields') or {}) do
        headers[#headers + 1] = h
        given[(h:match('^[^:]+') or ''):lower()] = true
    end
    local agent, referrer = mp.get_property('user-agent', ''), mp.get_property('referrer', '')
    if agent ~= '' and not given['user-agent'] then headers[#headers + 1] = 'User-Agent: ' .. agent end
    if referrer ~= '' and not given['referer'] then headers[#headers + 1] = 'Referer: ' .. referrer end
    for i, h in ipairs(headers) do headers[i] = h:gsub('[\r\n]', '') .. '\r\n' end
    if #headers > 0 then job.headers = table.concat(headers) end

    local args, data, job_file = { python, '-I', dir .. '/subfit.py' }, utils.format_json(job), nil
    if windows then
        -- mpv does not pass stdin_data on Windows, so the job goes through a file that subfit.py deletes
        runs = runs + 1
        job_file = ('%s.%d.json'):format(quick, runs)
        local fh = io.open(job_file, 'wb')
        if not fh then mp.msg.error('subfit: cannot write ' .. job_file) return end
        fh:write(data)
        fh:close()
        args[4], data = job_file, nil
    end
    if running then mp.abort_async_command(running) end
    local id
    id = mp.command_native_async({
        name = 'subprocess', playback_only = true, capture_stdout = true, capture_stderr = true,
        args = args, stdin_data = data,
    }, function(ok, res)
        if job_file then os.remove(job_file) end
        if running == id then running = nil end
        if not ok or not res or res.killed_by_us or mp.get_property('path') ~= url then return end
        local r = utils.parse_json(res.stdout or '') or {}
        if not r.ok then mp.msg.warn('subfit: ' .. (r.error or 'failed ' .. (res.stderr or ''))) end
        base = r.base or base
        done(r)
    end)
    running = id
end

-- The user picked a line: time the whole video around it. Until that is ready the simple shift stays.
local function correct(pick)
    if not base then return end
    local synced = ours[pick.path] and pick.path ~= quick
    call({ base = base, pin = { file = pick.path, at = pick.at, cue = pick.at - pick.delay, synced = synced,
        before = synced and current and current.pins or nil } }, function(r)
        if not r.ok then return end
        local item = r.items[1]
        os.remove(base .. '.pick')
        if items[1] and items[1].method == 'manual' then table.remove(items, 1) end
        table.insert(items, 1, item)
        manual = nil
        show(item)
        drop_quick()
        mp.osd_message(T('The whole video follows the line you picked'), 3)
    end)
end

local function capture()
    local at = mp.get_property_number('time-pos')
    local track = mp.get_property_native('current-tracks/sub')
    if not at then return end
    if not track or not track.external then
        mp.osd_message(T('Select an external subtitle first (j)'), 4)
        return
    end
    local path = track['external-filename']:gsub('^file://', '')
    local cues = read_cues(path)
    if #cues == 0 then mp.osd_message(T('Could not read the lines of this subtitle'), 4) return end
    local delay, best, items = mp.get_property_number('sub-delay', 0), 1, {}
    for i, c in ipairs(cues) do
        if math.abs(c.t + delay - at) < math.abs(cues[best].t + delay - at) then best = i end
        items[i] = ('%d:%02d  %s'):format(math.floor(c.t / 60), math.floor(c.t % 60), c.text)
    end
    local paused = mp.get_property_native('pause')
    mp.set_property_native('pause', true)
    input.select({
        prompt = T('Line you heard:'), items = items, default_item = best,
        submit = function(i)
            local d = at - cues[i].t
            mp.set_property_number('sub-delay', d)
            manual = { at = at, delay = d, path = path }
            if current and path == current.file then
                -- at once only this stretch moves; the rest follows when the new timing is ready
                span = { from = -1, to = math.huge, delay = d }
                for _, x in ipairs(current.turns or {}) do
                    if x <= at then span.from = x elseif span.to == math.huge then span.to = x end
                end
            end
            mp.osd_message(T('Subtitle adjusted (%+.1f s)'):format(d), 3)
            -- while the first sync runs, its result is compared with this pick instead
            if not running or current then
                correct(manual)
                if running then mp.osd_message(T('Subtitle adjusted (%+.1f s)'):format(d) .. '\n' .. T('Timing the whole video to this line…'), 4) end
            end
        end,
        closed = function() mp.set_property_native('pause', paused) end,
    })
end

mp.add_periodic_timer(0.3, function()
    if not span then return end
    local t = mp.get_property_number('time-pos')
    local track = mp.get_property_native('current-tracks/sub')
    if not t or not current or not track or track['external-filename'] ~= current.file then return end
    local want = (t >= span.from and t < span.to) and span.delay or 0
    if span.applied ~= want then
        span.applied = want
        mp.set_property_number('sub-delay', want)
    end
end)

local function next_subtitle()
    if #items == 0 or #items == 1 and current == items[1] then
        mp.osd_message(T('There is no other synced subtitle'), 3)
        return
    end
    local n = 1
    for i, item in ipairs(items) do if item == current then n = i % #items + 1 end end
    manual = nil
    show(items[n])
    if base then            -- opened again next time
        local fh = io.open(base .. '.pick', 'w')
        if fh then fh:write(items[n].file) fh:close() end
    end
    mp.osd_message(T('Subtitle %d of %d'):format(n, #items) .. (items[n].level and '\n' .. T('confidence') .. ': ' .. T(items[n].level) or ''), 3)
end

-- Does the automatic timing agree with the line the user picked meanwhile?
local function agrees(item)
    local auto, all, hit = read_cues(item.file), 0, 0
    for _, m in ipairs(read_cues(manual.path)) do
        if math.abs(m.t + manual.delay - manual.at) < 45 then
            all = all + 1
            for _, c in ipairs(auto) do
                if math.abs(c.t - m.t - manual.delay) < 0.4 then hit = hit + 1 break end
            end
        end
    end
    return hit >= all * 0.6
end

local function fit(force)
    if not mp.get_property('path', ''):match('^https?://') then return end
    drop_quick()
    manual, span, current, items, base = nil, nil, nil, {}, nil
    local subs = {}
    for _, t in ipairs(mp.get_property_native('track-list')) do
        if t.type == 'sub' and t.external and not ours[t['external-filename']] then
            subs[#subs + 1] = { path = t['external-filename'], lang = t.lang or '' }
        end
    end
    local job = { quick = quick, pos = mp.get_property_number('time-pos') or mp.get_property_number('start', 0), force = force }
    if #subs > 0 then job.subs = subs end
    mp.osd_message(T('Syncing subtitles…'), 4)
    call(job, function(r)
        if timer then timer:kill(); timer = nil end
        local had_quick = external(quick) ~= nil
        items = r.items or {}
        if manual and not r.embedded then
            if #items == 0 or not agrees(items[1]) then
                if #items > 0 then show(items[1], 'auto') end
                correct(manual)
                return
            end
            manual = nil
        end
        if r.embedded then
            drop_quick()
            select_embedded(r.embedded)
            mp.osd_message(T("Selected the video's own subtitle"), 4)
        elseif #items > 0 then
            local item, fh = items[1], base and io.open(base .. '.pick', 'r')
            if fh then
                local file = fh:read('*a')
                fh:close()
                for _, x in ipairs(items) do if x.file == file then item = x end end
            end
            show(item)
            drop_quick()
            if not had_quick or item.level == 'low' then mp.osd_message(describe(item), 4) end
        elseif not had_quick then
            mp.osd_message(T('No confident match, subtitle left as it was'), 6)
        end
    end)
    timer = mp.add_periodic_timer(0.5, function()
        local fh = io.open(quick .. '.own', 'r')
        if fh then
            local index = fh:read('*n')
            fh:close()
            if index then
                select_embedded(index)
                os.remove(quick .. '.own')
            end
        end
        if utils.file_info(quick) then
            timer:kill(); timer = nil
            if manual then return end
            mp.set_property_number('sub-delay', 0)
            mp.commandv('sub-add', quick, 'select', T('Synced (quick)'), '')
            mp.osd_message(T('Subtitle timed to this scene'), 3)
        end
    end)
end

mp.register_event('file-loaded', function() fit(false) end)
mp.add_key_binding('y', 'subfit-capture', capture)
mp.add_key_binding('Alt+y', 'subfit-next', next_subtitle)
mp.add_key_binding('Alt+s', 'subfit', function() fit(true) end)
mp.register_event('shutdown', function() os.remove(quick) os.remove(quick .. '.own') end)
