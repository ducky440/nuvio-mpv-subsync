# Installs (or with -Uninstall removes) the subtitle sync for the mpv that Nuvio opens on Windows.
# -Update gets the newest version from GitHub; -ScriptOnly installs the script without any questions.
# Needs no administrator rights. Safe to run again.
param([switch]$Uninstall, [switch]$Update, [switch]$ScriptOnly)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
Add-Type -AssemblyName System.IO.Compression.FileSystem

$root = Split-Path $PSScriptRoot -Parent
$turkish = (Get-UICulture).Name -like 'tr*'
$nuvioDir = Join-Path $env:APPDATA 'Nuvio'
$cacheDir = Join-Path $env:LOCALAPPDATA 'nuvio-subfit'
$ownMpvDir = Join-Path (Join-Path $env:LOCALAPPDATA 'Programs') 'mpv'
$languages = 'ar bg cs da de el en es fa fi fr he hi hr hu id it ja ko nl no pl pt ro ru sk sr sv th tr uk vi zh'.Split(' ')

# Fixed versions with their SHA256, so a changed download is refused.
$downloads = @{
    mpv = @{
        Url  = 'https://github.com/mpv-player/mpv/releases/download/v0.42.0/mpv-v0.42.0-x86_64-w64-mingw32-full.zip'
        Hash = 'c7d4ff6a67dd33659f71d81efa56335fea2213c7522fd67235f3abf0d9ea1dbd'; Size = 66
    }
    python = @{
        Url  = 'https://www.python.org/ftp/python/3.14.11/python-3.14.11-embed-amd64.zip'
        Hash = '52b9775fe08eb7344068fb2ea161482cd78fdccbbe921603271cd60aaaec5964'; Size = 12
    }
    ffmpeg = @{
        Url  = 'https://github.com/GyanD/codexffmpeg/releases/download/9.1/ffmpeg-9.1-essentials_build.zip'
        Hash = 'b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd'; Size = 119
    }
}

function T($tr, $en) { if ($turkish) { $tr } else { $en } }
function Say($text, $color = 'Gray') { Write-Host $text -ForegroundColor $color }

function Ask($question) {
    while ($true) {
        $answer = "$(Read-Host "$question $(T '[E/H]' '[Y/N]')")".Trim()
        if ($answer -match '^(e|evet|y|yes)$') { return $true }
        if ($answer -match '^(h|hay.r|n|no)$') { return $false }
    }
}

# Downloads a zip, checks it and unpacks the files whose path matches $pattern into $target.
function Get-Package($name, $target, $pattern = '.') {
    $package = $downloads[$name]
    Say (T "$name indiriliyor (~$($package.Size) MB)..." "Downloading $name (~$($package.Size) MB)...")
    $zip = Join-Path ([IO.Path]::GetTempPath()) "nuvio-subsync-$name-$PID.zip"
    $stage = "$target.new"        # unpacked here first, so an interrupted run leaves nothing half done
    try {
        (New-Object Net.WebClient).DownloadFile($package.Url, $zip)
        if ((Get-FileHash $zip -Algorithm SHA256).Hash -ne $package.Hash) {
            throw (T "$name dosyası beklenenden farklı, kurulmadı." "The $name download is not the expected file; it was not installed.")
        }
        if (Test-Path -LiteralPath $stage) { Remove-Item -LiteralPath $stage -Recurse -Force }
        New-Item -ItemType Directory -Force $stage, $target | Out-Null
        $archive = [IO.Compression.ZipFile]::OpenRead($zip)
        try {
            foreach ($entry in $archive.Entries) {
                if ($entry.Name -and $entry.FullName -match $pattern) {
                    [IO.Compression.ZipFileExtensions]::ExtractToFile($entry, (Join-Path $stage $entry.Name), $true)
                }
            }
        } finally { $archive.Dispose() }
        Get-ChildItem -LiteralPath $stage | Move-Item -Destination $target -Force
        Remove-Item -LiteralPath $stage -Recurse -Force
    } finally {
        if (Test-Path -LiteralPath $zip) { Remove-Item -LiteralPath $zip -Force }
    }
}

# Looks in the same places, in the same order, as Nuvio does.
function Find-Mpv {
    $places = @()
    foreach ($base in $env:ProgramFiles, ${env:ProgramFiles(x86)}, $env:ProgramW6432) {
        if ($base) { $places += Join-Path $base 'mpv/mpv.exe' }
    }
    $places += Join-Path $ownMpvDir 'mpv.exe'
    if ($env:USERPROFILE) { $places += Join-Path $env:USERPROFILE 'scoop/apps/mpv/current/mpv.exe' }
    foreach ($folder in "$env:PATH".Split([IO.Path]::PathSeparator)) {
        $folder = $folder.Trim().Trim('"')
        if ($folder -and [IO.Path]::IsPathRooted($folder)) { $places += [IO.Path]::Combine($folder, 'mpv.exe') }
    }
    foreach ($place in $places) { if (Test-Path -LiteralPath $place -PathType Leaf) { return $place } }
}

function Get-MpvConfigDir($mpv) {
    if ($env:MPV_HOME) { return $env:MPV_HOME }
    if ($mpv) {
        $portable = Join-Path (Split-Path $mpv -Parent) 'portable_config'
        if (Test-Path -LiteralPath $portable -PathType Container) { return $portable }
    }
    Join-Path $env:APPDATA 'mpv'
}

# Nuvio keeps its settings in Java .properties files.
$latin1 = [Text.Encoding]::GetEncoding(28591)

function Read-Properties($file) {
    $values = @{}
    if (-not (Test-Path -LiteralPath $file)) { return $values }
    foreach ($line in [IO.File]::ReadAllLines($file, $latin1)) {
        if ($line -match '^((?:\\.|[^=\\#])(?:\\.|[^=\\])*)=(.*)$') {
            $key, $value = foreach ($part in $Matches[1], $Matches[2]) {
                [regex]::Replace($part, '\\(u[0-9a-fA-F]{4}|.)', [Text.RegularExpressions.MatchEvaluator] {
                    param($m)
                    $c = $m.Groups[1].Value
                    if ($c.Length -eq 5) { [string][char][Convert]::ToInt32($c.Substring(1), 16) }
                    elseif ($c -ceq 'n') { "`n" } elseif ($c -ceq 't') { "`t" } elseif ($c -ceq 'r') { "`r" }
                    else { $c }
                })
            }
            $values[$key] = $value
        }
    }
    $values
}

# Changes only the given keys; every other line stays byte for byte the same. Keeps a backup.
function Set-Properties($file, $changes) {
    $lines = New-Object Collections.Generic.List[string]
    if (Test-Path -LiteralPath $file) {
        $backup = "$file.backup-$(Get-Date -Format 'yyyyMMdd-HHmmss')"
        Copy-Item -LiteralPath $file $backup
        Say (T "Yedek: $backup" "Backup: $backup")
        foreach ($line in [IO.File]::ReadAllLines($file, $latin1)) {
            if (-not $changes.ContainsKey(($line -split '=', 2)[0])) { $lines.Add($line) }
        }
    }
    foreach ($key in $changes.Keys) { $lines.Add("$key=$($changes[$key])") }
    $pending = "$file.new"
    [IO.File]::WriteAllLines($pending, $lines, $latin1)
    Move-Item -LiteralPath $pending $file -Force
}

function Wait-NuvioClosed {
    while (Get-Process -Name 'Nuvio' -ErrorAction SilentlyContinue) {
        Read-Host (T 'Nuvio açık. Tamamen kapat, sonra Enter''a bas' 'Nuvio is running. Close it completely, then press Enter') | Out-Null
    }
}

function Select-Profile {
    $payload = (Read-Properties (Join-Path $nuvioDir 'nuvio_profiles.properties'))['profiles']
    if (-not $payload) { return 1 }
    $stored = $payload | ConvertFrom-Json
    $profiles = @($stored.profiles | Where-Object { $_ })
    if ($profiles.Count -eq 0) { return 1 }
    # Nuvio leaves out nothing it knows, but 1 is its default for both fields
    $index = { param($p) if ($p.profile_index) { [int]$p.profile_index } else { 1 } }
    if ($profiles.Count -eq 1) { return (& $index $profiles[0]) }
    Say (T 'Nuvio profilleri:' 'Nuvio profiles:')
    $ids = foreach ($p in $profiles) { $i = & $index $p; Say "  $i) $($p.name)"; "$i" }
    while ($true) {
        $answer = "$(Read-Host (T 'Hangi profile uygulansın? (numara)' 'Which profile should be set up? (number)'))".Trim()
        if ($ids -contains $answer) { return [int]$answer }
    }
}

function Select-Language {
    $default = (Get-UICulture).TwoLetterISOLanguageName
    if ($default -in 'nb', 'nn') { $default = 'no' }
    if ($languages -notcontains $default) { $default = 'en' }
    Say (T 'Nuvio''da altyazı dili seçili değil. Kullanılabilir diller:' 'No subtitle language is set in Nuvio. Available languages:')
    Say "  $($languages -join ' ')"
    while ($true) {
        $answer = "$(Read-Host (T "Altyazı dili (boş bırakırsan: $default)" "Subtitle language (empty: $default)"))".Trim().ToLowerInvariant()
        if (-not $answer) { return $default }
        if ($languages -contains $answer) { return $answer }
    }
}

function Set-Nuvio {
    if (-not (Test-Path -LiteralPath $nuvioDir -PathType Container)) {
        Say (T 'Nuvio ayarları bulunamadı. Nuvio''yu kurup en az bir kez aç, sonra install.bat''ı yeniden çalıştır:' `
               'Nuvio''s settings were not found. Install Nuvio, open it at least once, then run install.bat again:') Yellow
        Say '  https://github.com/NuvioMedia/NuvioDesktop/releases'
        return $false
    }
    Wait-NuvioClosed
    $file = Join-Path $nuvioDir 'nuvio_player_settings.properties'
    $id = Select-Profile
    $current = Read-Properties $file
    $changes = @{ "desktop_external_player_enabled_$id" = 'true'; "desktop_external_player_id_$id" = 'mpv' }
    $language = "$($current["preferred_subtitle_language_$id"])".ToLowerInvariant().Split('-')[0]
    if ($languages -notcontains $language) { $changes["preferred_subtitle_language_$id"] = Select-Language }
    Wait-NuvioClosed
    Set-Properties $file $changes
    Say (T 'Nuvio ayarlandı: harici oynatıcı açık, oynatıcı mpv.' 'Nuvio is set up: external player on, player mpv.') Green
    $true
}

function Show-ManualSteps($mpv) {
    if (-not $mpv) { $mpv = Join-Path $ownMpvDir 'mpv.exe' }
    Say ''
    Say (T 'Nuvio''da elle yapılacaklar (oynatma ayarları):' 'To do by hand in Nuvio (playback settings):') Cyan
    Say (T '  1. "External Player" (harici oynatıcı) seçeneğini aç.' '  1. Turn on "External Player".')
    Say (T '  2. "External Player App" altında mpv''yi seç. Listede yoksa "Choose custom player..." ile şunu göster:' `
           '  2. Under "External Player App" pick mpv. If it is not listed, use "Choose custom player..." and select:')
    Say "     $mpv"
    Say (T '  3. Tercih ettiğin altyazı dilini seç.' '  3. Set your preferred subtitle language.')
    Say (T '  4. Nuvio''yu kapatıp yeniden aç.' '  4. Close Nuvio and open it again.')
}

function Install-Script($mpv) {
    $target = Join-Path (Join-Path (Get-MpvConfigDir $mpv) 'scripts') 'nuvio-subsync'
    New-Item -ItemType Directory -Force $target | Out-Null
    $python = Join-Path $target 'python'
    if (-not (Test-Path -LiteralPath (Join-Path $python 'python.exe'))) { Get-Package 'python' $python }
    $ffmpeg = Join-Path $target 'ffmpeg'
    $have = (Get-Command 'ffmpeg.exe' -ErrorAction SilentlyContinue) -and (Get-Command 'ffprobe.exe' -ErrorAction SilentlyContinue)
    if (-not $have -and -not (Test-Path -LiteralPath (Join-Path $ffmpeg 'ffprobe.exe'))) {
        Get-Package 'ffmpeg' $ffmpeg '/bin/(ffmpeg|ffprobe)\.exe$'
    }
    Copy-Item -LiteralPath (Join-Path $root 'subfit.py') (Join-Path $target 'subfit.py') -Force
    Copy-Item -LiteralPath (Join-Path $root 'speech.rnnn') (Join-Path $target 'speech.rnnn') -Force
    # last, so mpv never loads a half-finished install
    Copy-Item -LiteralPath (Join-Path $root 'subfit.lua') (Join-Path $target 'main.lua') -Force
    Say (T "Eklenti kuruldu: $target" "Script installed: $target") Green
}

function Install-All {
    if (-not [Environment]::Is64BitOperatingSystem) { throw (T '64 bit Windows gerekli.' '64-bit Windows is required.') }
    Say (T 'NOT: Windows sürümü yeni; şimdilik yalnızca bir Windows 11 bilgisayarda denendi.' `
           'NOTE: the Windows version is new; so far it has been tried on one Windows 11 computer.') Yellow
    $auto = Ask (T 'Nuvio ve mpv ayarları otomatik yapılsın mı?' 'Set up Nuvio and mpv automatically?')

    $mpv = Find-Mpv
    if ($mpv) {
        Say (T "mpv bulundu: $mpv" "Found mpv: $mpv")
        $version = ''
        try { $version = & $mpv --no-config --version | Out-String } catch { }
        if ($version -match 'mpv v?(\d+\.\d+)' -and [version]$Matches[1] -lt [version]'0.38') {
            throw (T "Bu mpv çok eski ($($Matches[1])). 0.38 ya da daha yenisine güncelle, sonra yeniden dene." `
                     "This mpv is too old ($($Matches[1])). Update it to 0.38 or newer, then try again.")
        }
    } elseif ($auto -or (Ask (T 'mpv bulunamadı. İndirilsin mi?' 'mpv was not found. Download it?'))) {
        Get-Package 'mpv' $ownMpvDir
        $mpv = Join-Path $ownMpvDir 'mpv.exe'
        Say (T "mpv kuruldu: $mpv" "mpv installed: $mpv") Green
    }
    Install-Script $mpv

    $done = $false
    if ($auto) {
        try { $done = Set-Nuvio }
        catch { Say (T "Nuvio ayarlanamadı: $($_.Exception.Message)" "Could not set up Nuvio: $($_.Exception.Message)") Yellow }
    }
    if (-not $done) { Show-ManualSteps $mpv }
    Say ''
    Say (T 'Kurulum bitti. Nuvio''yu açıp bir video başlat.' 'Installation finished. Open Nuvio and play something.') Green
}

function Update-Script {
    $work = Join-Path ([IO.Path]::GetTempPath()) "nuvio-subsync-update-$PID"
    try {
        New-Item -ItemType Directory -Force $work | Out-Null
        Say (T 'Son sürüm indiriliyor...' 'Downloading the newest version...')
        $zip = Join-Path $work 'new.zip'
        (New-Object Net.WebClient).DownloadFile('https://github.com/ducky440/nuvio-mpv-subsync/archive/refs/heads/main.zip', $zip)
        [IO.Compression.ZipFile]::ExtractToDirectory($zip, $work)
        $setup = Join-Path $work 'nuvio-mpv-subsync-main/windows/setup.ps1'
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $setup -ScriptOnly
        if ($LASTEXITCODE) { throw (T 'Güncelleme kurulamadı.' 'The update could not be installed.') }
        Say (T 'Güncellendi. Açık mpv pencerelerini kapatıp yeniden aç.' 'Updated. Close and reopen any mpv window.') Green
    } finally {
        if (Test-Path -LiteralPath $work) { Remove-Item -LiteralPath $work -Recurse -Force }
    }
}

function Uninstall-All {
    $target = Join-Path (Join-Path (Get-MpvConfigDir (Find-Mpv)) 'scripts') 'nuvio-subsync'
    foreach ($folder in $target, $cacheDir) {
        if (Test-Path -LiteralPath $folder) {
            Remove-Item -LiteralPath $folder -Recurse -Force
            Say (T "Silindi: $folder" "Removed: $folder")
        }
    }
    $file = Join-Path $nuvioDir 'nuvio_player_settings.properties'
    $on = (Read-Properties $file).GetEnumerator() | Where-Object { $_.Key -like 'desktop_external_player_enabled_*' -and $_.Value -eq 'true' }
    if ($on -and (Ask (T 'Nuvio kendi oynatıcısına dönsün mü?' 'Switch Nuvio back to its own player?'))) {
        Wait-NuvioClosed
        $changes = @{}
        foreach ($entry in $on) { $changes[$entry.Key] = 'false' }
        Set-Properties $file $changes
    }
    Say (T 'Kaldırma bitti. mpv silinmedi.' 'Uninstalled. mpv itself was not removed.') Green
    if (Test-Path -LiteralPath (Join-Path $ownMpvDir 'mpv.exe')) {
        Say (T "mpv'yi de istemiyorsan bu klasörü silebilirsin: $ownMpvDir" "If you do not want mpv either, delete this folder: $ownMpvDir")
    }
}

try {
    if ($Uninstall) { Uninstall-All }
    elseif ($Update) { Update-Script }
    elseif ($ScriptOnly) { Install-Script (Find-Mpv) }
    else { Install-All }
} catch {
    Say "$(T 'HATA' 'ERROR'): $($_.Exception.Message)" Red
    exit 1
}
