#!/bin/sh
# devulTest's first install on a fresh Ubuntu machine (207): the tools it needs, its source at a
# release tag, then `devultest host install`, which does the rest and says what is left by hand.
# Run as root:  sh bootstrap.sh v0.9.25
set -eu
TAG="${1:?usage: bootstrap.sh vX.Y.Z}"
apt-get install -y git python3 python3-venv
mkdir -p /opt/devultest
[ -d /opt/devultest/src/.git ] || git clone --quiet https://github.com/turuko/devulTest.git /opt/devultest/src
git -C /opt/devultest/src fetch --quiet --tags
git -C /opt/devultest/src -c advice.detachedHead=false checkout --quiet "$TAG"
echo "$TAG is commit $(git -C /opt/devultest/src rev-parse --short HEAD) - compare it with GitHub's"
python3 -I -c 'import sys; sys.path.insert(0, "/opt/devultest/src/python"); from devultest.cli import main; sys.exit(main(["host", "install"]))'
