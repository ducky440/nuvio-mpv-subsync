-- Finds subtitles in Nuvio's preferred language, times them to the playing video and selects them.
-- Linux: loaded only from nuvio.conf. Windows: installed as an mpv script, active only when Nuvio opened mpv.
-- Alt+s runs it again.
-- y: press when a line starts, then pick that line; the subtitle moves to match.
local utils = require 'mp.utils'
local input = require 'mp.input'
local windows = mp.get_property('platform') == 'windows'
-- Nuvio on Windows gives every mpv it opens a pipe with this name
if windows and not mp.get_property('input-ipc-server', ''):match('^\\\\.\\pipe\\mpv%-%x+%-%x+%-') then return end
local dir = mp.get_script_directory() or (debug.getinfo(1, 'S').source:match('^@(.*)[/\\]') or '.')
local python = windows and dir .. '/python/python.exe' or 'python3'
local running, timer
local manual           -- {at, delay}: the user has set the timing by hand
local turns = {}       -- where the automatic offset changes; a correction ends there
local auto_file        -- the automatically timed subtitle
local span             -- {from, to, delay}: a correction on top of the automatic timing
local quick
local runs = 0
if windows then
    quick = ('%s\\subfit-%d.srt'):format(os.getenv('TEMP') or '.', mp.get_property_number('pid', 0))
else
    quick = os.tmpname()
end
os.remove(quick)

local function drop_quick()
    if timer then timer:kill(); timer = nil end
    for _, t in ipairs(mp.get_property_native('track-list')) do
        if t.type == 'sub' and t['external-filename'] == quick then mp.commandv('sub-remove', t.id) end
    end
    os.remove(quick)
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

local function capture()
    local at = mp.get_property_number('time-pos')
    local track = mp.get_property_native('current-tracks/sub')
    if not at then return end
    if not track or not track.external then
        mp.osd_message('Select an external subtitle first (j)', 4)
        return
    end
    local path = track['external-filename']:gsub('^file://', '')
    local cues = read_cues(path)
    if #cues == 0 then mp.osd_message('Could not read the lines of this subtitle', 4) return end
    local delay, best, items = mp.get_property_number('sub-delay', 0), 1, {}
    for i, c in ipairs(cues) do
        if math.abs(c.t + delay - at) < math.abs(cues[best].t + delay - at) then best = i end
        items[i] = ('%d:%02d  %s'):format(math.floor(c.t / 60), math.floor(c.t % 60), c.text)
    end
    local paused = mp.get_property_native('pause')
    mp.set_property_native('pause', true)
    input.select({
        prompt = 'Line you heard:', items = items, default_item = best,
        submit = function(i)
            local d = at - cues[i].t
            mp.set_property_number('sub-delay', d)
            if auto_file and path == auto_file then
                -- only this stretch was wrong; the automatic timing goes on after it
                span = { from = -1, to = math.huge, delay = d }
                for _, x in ipairs(turns) do
                    if x <= at then span.from = x elseif span.to == math.huge then span.to = x end
                end
            else
                manual = { at = at, delay = d, path = path }
            end
            mp.osd_message(('Subtitle adjusted (%+.1f s)'):format(at - cues[i].t), 3)
        end,
        closed = function() mp.set_property_native('pause', paused) end,
    })
end

mp.add_periodic_timer(0.3, function()
    if not span then return end
    local t = mp.get_property_number('time-pos')
    local track = mp.get_property_native('current-tracks/sub')
    if not t or not track or track['external-filename'] ~= auto_file then return end
    local want = (t >= span.from and t < span.to) and span.delay or 0
    if span.applied ~= want then
        span.applied = want
        mp.set_property_number('sub-delay', want)
    end
end)

local function fit(force)
    local url = mp.get_property('path', '')
    if not url:match('^https?://') then return end
    if running then mp.abort_async_command(running) end
    drop_quick()
    manual, span, auto_file, turns = nil, nil, nil, {}
    local subs = {}
    for _, t in ipairs(mp.get_property_native('track-list')) do
        if t.type == 'sub' and t.external and not (t.title or ''):match('^Synced') then
            subs[#subs + 1] = t['external-filename']
        end
    end
    local job = { quick = quick, pos = mp.get_property_number('time-pos') or mp.get_property_number('start', 0),
        duration = mp.get_property_number('duration'), size = mp.get_property_number('file-size'),
        tracks = mp.get_property_native('track-list'), url = url, title = mp.get_property('media-title', ''), force = force }
    if #subs > 0 then job.subs = subs end
    mp.osd_message('Syncing subtitles…', 4)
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
    local id
    id = mp.command_native_async({
        name = 'subprocess', playback_only = true, capture_stdout = true, capture_stderr = true,
        args = args, stdin_data = data,
    }, function(ok, res)
        if job_file then os.remove(job_file) end
        if running == id then running = nil end
        if not ok or not res or res.killed_by_us or mp.get_property('path') ~= url then return end
        local r = utils.parse_json(res.stdout or '') or {}
        local had_quick = utils.file_info(quick) ~= nil
        if manual and r.ok and r.file then
            -- switch to the full timing only if it agrees with what the user picked
            local auto, all, hit = read_cues(r.file), 0, 0
            for _, m in ipairs(read_cues(manual.path)) do
                if math.abs(m.t + manual.delay - manual.at) < 45 then
                    all = all + 1
                    for _, c in ipairs(auto) do
                        if math.abs(c.t - m.t - manual.delay) < 0.4 then hit = hit + 1 break end
                    end
                end
            end
            if hit < all * 0.6 then
                if timer then timer:kill(); timer = nil end
                mp.commandv('sub-add', r.file, 'auto', 'Synced', r.lang or '')
                return
            end
        elseif manual and not r.embedded then
            if timer then timer:kill(); timer = nil end
            return
        end
        if r.file then auto_file, turns = r.file, r.turns or {} end
        if r.ok then drop_quick() elseif timer then timer:kill(); timer = nil end
        if r.embedded then
            select_embedded(r.embedded)
            mp.osd_message("Selected the video's own subtitle", 4)
        elseif r.ok then
            mp.set_property_number('sub-delay', 0)
            mp.commandv('sub-add', r.file, 'select', 'Synced', r.lang or '')
            if not had_quick then mp.osd_message('Synced subtitle ready', 4) end
        else
            mp.msg.warn('subfit: ' .. (r.error or 'failed ' .. (res.stderr or '')))
            if not had_quick then mp.osd_message('No confident match, subtitle left as it was', 6) end
        end
    end)
    running = id
    timer = mp.add_periodic_timer(0.5, function()
        if utils.file_info(quick) then
            timer:kill(); timer = nil
            if manual then return end
            mp.set_property_number('sub-delay', 0)
            mp.commandv('sub-add', quick, 'select', 'Synced (quick)', '')
            mp.osd_message('Subtitle timed to this scene', 3)
        end
    end)
end

mp.register_event('file-loaded', function() fit(false) end)
mp.add_key_binding('y', 'subfit-capture', capture)
mp.add_key_binding('Alt+s', 'subfit', function() fit(true) end)
mp.register_event('shutdown', function() os.remove(quick) end)
