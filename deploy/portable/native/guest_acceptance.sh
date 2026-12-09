#!/bin/sh
# Run INSIDE the disposable, networkless Linux guest, never on the machine under test.
set -eu
umask 077
test "$(id -u)" -ne 0
test "$(ls /sys/class/net)" = lo
export HOME=/tmp/home PATH=/inputs:/usr/local/bin:/usr/bin:/bin
mkdir -m 700 "$HOME"
export EAR_PORTABLE_CHROME=/inputs/browser/chrome-headless-shell
export EAR_PORTABLE_NATIVE_ARCHIVE=/inputs/ear.tar.gz
cd /inputs/source
# Only test dependencies are supplied by the VM. The release starts with empty PATH.
tar -xzf "$EAR_PORTABLE_NATIVE_ARCHIVE" -C /tmp
b=/tmp/ear-portable
PYTHONPATH="$b/python/lib/python3.12/site-packages" python -Bm pytest -p no:cacheprovider --tb=short -q -s \
  tests/test_portable_native_release.py --basetemp="$(mktemp -d /tmp/ear.XXXXXX)"
# Tighten the same guest further: read-only bundle, no site Python, no external network.
# Use the guest's static shell: its dynamic dash may require a newer libc than
# the release's minimum-runtime rootfs. Do not inject guest libraries into it.
printf 'portable:x:%s:%s::/tmp:/bin/sh\n' "$(id -u)" "$(id -g)" > /tmp/passwd
"$b/bwrap" --unshare-user --unshare-net --unshare-pid --unshare-ipc --die-with-parent \
  --ro-bind "$b/rootfs/lib" /lib --ro-bind "$b/rootfs/lib64" /lib64 \
  --ro-bind /usr/bin/busybox /bin/sh --ro-bind /tmp/passwd /etc/passwd \
  --ro-bind "$b" /bundle --ro-bind "$PWD/deploy/portable/offline_probe.py" /probe.py \
  --proc /proc --dev /dev --tmpfs /tmp --chmod 0700 /tmp --chdir /tmp \
  -- /bundle/python/bin/python3.12 -IB /probe.py
