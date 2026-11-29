#!/bin/sh
# Adds PolySSH to the desktop's application menu, from where it can be pinned
# to a panel, dock or taskbar. Run it once from anywhere:
#   sh install-linux-launcher.sh
set -e

# StartupWMClass is the window class Tk gives PolySSH (it capitalises only the
# first letter of the name); it lets a panel match the open window to this launcher.

dir=$(cd "$(dirname "$0")" && pwd)
target="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
mkdir -p "$target"

cat > "$target/polyssh.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=PolySSH
Comment=SSH session manager
Exec=python3 "$dir/PolySSH.py"
Icon=$dir/assets/icon.png
Terminal=false
Categories=Network;
StartupWMClass=Polyssh
EOF

echo "Installed $target/polyssh.desktop"
