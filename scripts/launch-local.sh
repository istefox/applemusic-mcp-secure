#!/bin/sh
# Start the installed Apple Music server or one of its commands.
#
# scripts/install_local.py copies this file into the installation and writes the absolute
# path of that installation below. A client runs the copy, by its absolute path. It finds
# nothing through PATH, HOME or the working directory, downloads nothing, and prints only
# to standard error: standard output belongs to the MCP protocol.

root=@ROOT@

fail() {
    printf 'applemusic-mcp-secure: %s\n' "$1" >&2
    exit 2
}

IFS= read -r name 2>/dev/null <"$root/current" || fail 'nothing is installed. See docs/local-install.md.'
case $name in
'' | *[!0-9a-f-]*) fail 'the installation is damaged. See docs/local-install.md.' ;;
esac
python=$root/generations/$name/venv/bin/python
[ -x "$python" ] || fail 'the installation is damaged. See docs/local-install.md.'

# An empty folder that nobody else can write: nothing in it can be imported or read.
cd "$root/run" || fail 'the installation is damaged. See docs/local-install.md.'
exec "$python" -I -m applemusic_mcp "$@"
