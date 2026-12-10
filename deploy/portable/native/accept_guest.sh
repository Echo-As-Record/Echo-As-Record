#!/bin/sh
# CI only. Run a normal kernel with loopback only, not a privileged container or
# an altered host security policy. Pass only the public bundle and test tools.
set -eu
: "${EAR_PORTABLE_NATIVE_ARCHIVE:?}" "${EAR_PORTABLE_CHROME:?}"
test -c /dev/kvm
work=$(mktemp -d "${RUNNER_TEMP:-/var/tmp}/ear-guest.XXXXXXXX")
mkdir "$work/context" "$work/inputs" "$work/inputs/source"
docker build -f deploy/portable/native/Dockerfile.acceptance --iidfile "$work/id" "$work/context"
# Do not expose the checkout, host Python, credentials or runtime state to the VM.
cp "$EAR_PORTABLE_NATIVE_ARCHIVE" "$work/inputs/ear.tar.gz"
cp -L "$(command -v node)" "$work/inputs/node"
cp -RL "$(dirname "$EAR_PORTABLE_CHROME")" "$work/inputs/browser"
for file in deploy/portable/accept_browser.py deploy/portable/offline_probe.py \
    deploy/portable/native/guest_acceptance.sh modules/core/storage/tests/managed_account_flow_browser.js \
    tests/portable_browser_acceptance.py tests/test_portable_native_release.py; do
    install -D -m 0444 "$file" "$work/inputs/source/$file"
done
chmod -R a+rX "$work/inputs"
read -r image < "$work/id" || test -n "$image"
timeout 300 docker run --rm --network none --cap-drop ALL --security-opt=no-new-privileges \
  --device=/dev/kvm --group-add "$(stat -c %g /dev/kvm)" \
  --mount "type=bind,src=$work/inputs,dst=/inputs,readonly" \
  --entrypoint /bin/sh "$image" -ec '
    set -- /boot/vmlinuz-*
    test "$#" -eq 1
    exec virtme-run --mods auto --kimg "$1" --force-9p --memory 3584M --cpus 2 \
      --overlay-rwdir /tmp --user guest --script-sh "sh /inputs/source/deploy/portable/native/guest_acceptance.sh"
  '
