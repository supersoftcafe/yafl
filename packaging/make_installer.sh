#!/bin/sh
# make_installer.sh — the self-installing script is a shell header with the
# archive appended after it (installer-header.sh ends in the marker line and
# an exit, so the shell never parses the payload); this puts the two together
# and makes the result executable. The payload must start on its own line, so
# a header that does not end in a newline gets one first — without it the
# marker line runs into the archive and the script cannot find its payload.
#
# The version (#228) is read from VERSION_FILE (yafllib/version.cmake writes
# it at build time): it fills the header's @YAFL_VERSION@, for the script's
# --version and help, and names the script, yafl-<version>-linux-<arch>.sh in
# OUTPUT_DIR, so two builds never share a name. Every commit is a new
# version, so the script an earlier build left for the same architecture is
# removed first.
#
#   make_installer.sh HEADER PAYLOAD VERSION_FILE OUTPUT_DIR ARCH
set -e
version=$(cat "$3")
if [ -z "$version" ]; then
    echo "make_installer.sh: $3 holds no version" >&2
    exit 1
fi
output="$4/yafl-$version-linux-$5.sh"
rm -f "$4"/yafl-*-linux-"$5".sh
# The version is digits, dots, letters and +: nothing sed's replacement would
# read as special.
sed "s/@YAFL_VERSION@/$version/" "$1" > "$output"
# tail -c 1 prints the header's last byte; command substitution strips a
# trailing newline, so a non-empty result means the file ends without one.
if [ -n "$(tail -c 1 "$1")" ]; then
    printf '\n' >> "$output"
fi
cat "$2" >> "$output"
chmod +x "$output"
echo "$output"
