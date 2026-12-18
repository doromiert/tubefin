#!/bin/sh
set -eu

repository_root=$(CDPATH='' cd -- "$(dirname -- "$0")/../.." && pwd)
output_directory=${1:-"$repository_root/dist"}
version=$(python3 -c "import sys; sys.path.insert(0, '$repository_root/src'); from tubefin import __version__; print(__version__)")

mkdir -p "$output_directory"
work_directory=$(mktemp -d)
appdir="$work_directory/AppDir"
trap 'rm -rf "$work_directory"' EXIT INT TERM

# 1. Structure the AppDir according to Freedesktop layout
mkdir -p "$appdir/usr/lib/tubefin" \
         "$appdir/usr/bin" \
         "$appdir/usr/share/applications" \
         "$appdir/usr/share/icons/hicolor/scalable/apps"

cp -a "$repository_root/src/tubefin" "$appdir/usr/lib/tubefin/"
find "$appdir/usr/lib/tubefin" -type d -name __pycache__ -prune -exec rm -rf {} +

# 2. Vendor python dependencies directly into the AppDir
python3 -m pip install \
  --target="$appdir/usr/lib/tubefin" \
  --break-system-packages \
  --no-cache-dir \
  websocket-client python-mpv yt-dlp PyNaCl

# 3. Install desktop file and icons properly
install -Dm644 "$repository_root/data/com.neg-zero.Tubefin.desktop" "$appdir/usr/share/applications/com.neg-zero.Tubefin.desktop"
install -Dm644 "$repository_root/data/com.neg-zero.Tubefin.svg" "$appdir/usr/share/icons/hicolor/scalable/apps/com.neg-zero.Tubefin.svg"
install -Dm644 "$repository_root/data/com.neg-zero.Tubefin-symbolic.svg" "$appdir/usr/share/icons/hicolor/symbolic/apps/com.neg-zero.Tubefin-symbolic.svg"

# AppImage root requirements for desktop icon integration
cp "$repository_root/data/com.neg-zero.Tubefin.svg" "$appdir/com.neg-zero.Tubefin.svg"
cp "$repository_root/data/com.neg-zero.Tubefin.desktop" "$appdir/com.neg-zero.Tubefin.desktop"
ln -s com.neg-zero.Tubefin.svg "$appdir/.DirIcon"

# 4. Launcher entrypoint (export XDG_DATA_DIRS so GTK/libadwaita finds the icon path inside AppDir)
cat << 'EOF' > "$appdir/AppRun"
#!/bin/sh
HERE="$(dirname "$(readlink -f "${0}")")"
export PYTHONPATH="$HERE/usr/lib/tubefin:$PYTHONPATH"
export XDG_DATA_DIRS="$HERE/usr/share:${XDG_DATA_DIRS:-/usr/local/share:/usr/share}"
exec python3 -m tubefin "$@"
EOF
chmod +x "$appdir/AppRun"

# 5. Fetch appimagetool and bundle
wget -q https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-x86_64.AppImage -O "$work_directory/appimagetool"
chmod +x "$work_directory/appimagetool"

ARCH=x86_64 VERSION="$version" "$work_directory/appimagetool" "$appdir" "$output_directory/TubeFin-$version-x86_64.AppImage"
