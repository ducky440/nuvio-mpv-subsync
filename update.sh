#!/bin/sh
# Gets the newest version from GitHub and installs it.
set -e
cd "$(dirname "$0")"
git pull --ff-only
./install.sh
