#!/bin/sh
# make_installer.sh — the self-installing script is a shell header with the
# archive appended after it (installer-header.sh ends in the marker line and
# an exit, so the shell never parses the payload); this puts the two together
# and makes the result executable. The payload must start on its own line, so
# a header that does not end in a newline gets one first — without it the
# marker line runs into the archive and the script cannot find its payload.
#
#   make_installer.sh HEADER PAYLOAD OUTPUT
set -e
# tail -c 1 prints the header's last byte; command substitution strips a
# trailing newline, so a non-empty result means the file ends without one.
if [ -n "$(tail -c 1 "$1")" ]; then
    { cat "$1"; printf '\n'; } > "$3"
else
    cat "$1" > "$3"
fi
cat "$2" >> "$3"
chmod +x "$3"