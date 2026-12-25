#!/bin/sh
# Installs the subtitle sync for the mpv that Nuvio (Flatpak) opens. Safe to run again.
set -e
here=$(cd "$(dirname "$0")" && pwd)
app=com.nuvio.media.desktop
conf="$HOME/.config/mpv/nuvio.conf"
dest="$HOME/.config/mpv/nuvio"
wrapper="$HOME/.var/app/$app/data/host-player/mpv"

for c in mpv ffmpeg ffprobe python3 flatpak; do
    command -v "$c" >/dev/null || { echo "Missing program: $c" >&2; exit 1; }
done

mkdir -p "$dest" "$(dirname "$wrapper")"
cp "$here/subfit.py" "$here/speech.rnnn" "$here/subfit.lua" "$dest/"
touch "$conf"
grep -qxF "script=$dest/subfit.lua" "$conf" || printf '\n# Subtitle sync\nscript=%s/subfit.lua\n' "$dest" >> "$conf"

if [ ! -e "$wrapper" ]; then
    cat > "$wrapper" <<EOF
#!/bin/sh
# Runs the host's mpv from Nuvio's Flatpak sandbox.
exec flatpak-spawn --host --watch-bus $(command -v mpv) --include=$conf "\$@"
EOF
    chmod +x "$wrapper"
fi
flatpak override --user --filesystem=/tmp --talk-name=org.freedesktop.Flatpak "$app"

echo "Version $(python3 -I "$dest/subfit.py" --version) installed. Restart Nuvio and choose this file as the custom player:"
echo "  $wrapper"
