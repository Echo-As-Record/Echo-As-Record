#!/bin/bash
# Run from a reviewed, root-owned directory directly below /root, in a root login.
# Never source a profile, execute a host-user script, restore grants, or replace a unit.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C
umask 077
# Explicit first-enrollment operator input, never inferred from a table, environment or site JSON.
if (( $# != 0 )); then
    [[ $# == 2 && $1 == --replace-ear-c32-clean && $2 =~ ^[0-9a-f]{64}$ ]] || {
        printf 'usage: bash ./enroll.sh [--replace-ear-c32-clean REVIEWED_SHA256]\n' >&2; exit 2;
    }
    for receipt in /run/ear-fresh-network/active.json /etc/ear-fresh-network.json; do
        [[ ! -e $receipt && ! -L $receipt ]] || { printf 'replacement requires a first enrollment\n' >&2; exit 1; }
    done
fi
[[ $(id -u) == 0 && ! -v SUDO_USER && $PWD == /root/* && ${PWD%/*} == /root ]]
[[ $(realpath -e -- "$PWD") == "$PWD" && $(stat -c '%u:%g:%a' .) == 0:0:700 ]]
for file in enroll.sh enrollment_paths.py fresh-network fresh-network.service settings.json http.socket http.service; do
    [[ -f $file && ! -L $file && $(stat -c '%u:%g:%h' "$file") == 0:0:1 ]]
    (( (8#$(stat -c %a "$file") & 022) == 0 ))
done
# Only consume typed public settings. No control path/secret/commands from an account.
settings=$(/usr/bin/python3 -I - <<'PY'
import json, pathlib, pwd, re
x=json.loads(pathlib.Path('settings.json').read_text()); home=pathlib.Path(pwd.getpwuid(1000).pw_dir)
p=pathlib.Path(x['state']); assert p.parent==home and re.fullmatch('[a-z][a-z0-9-]{1,48}',p.name)
assert p==p.resolve(strict=True) and re.fullmatch('/[A-Za-z0-9_./-]+',str(p))
assert re.fullmatch('ear-[0-9a-f]{12}',x['name']) and re.fullmatch('[a-f0-9]{64}',x['selector'])
ports=x['reserved_ports']; assert ports and all(type(n) is int and 1<=n<=65535 for n in ports)
print(str(p),x['name'],x['selector'],','.join(map(str,ports)))
PY
)
read -r state name selector ports <<<"$settings"
ctl=/usr/local/libexec/ear-fresh-network
runtime=/run/ear-fresh-network
unit=/etc/systemd/system
# Never overwrite even an existing deployment with a different binary or unit.
put() {
    local src=$1 dst=$2 mode=$3
    [[ $(realpath -e -- "${dst%/*}") == "${dst%/*}" ]]
    if [[ -e $dst || -L $dst ]]; then
        [[ -f $dst && ! -L $dst && $(stat -c '%u:%g:%a:%h' "$dst") == "0:0:$mode:1" ]]
        cmp --silent "$src" "$dst"
    else
        install -o root -g root -m "$mode" "$src" "$dst"
    fi
}
# Validate all destination ancestors before the first write or privileged exec there.
limit=$(/usr/bin/python3 -IB ./enrollment_paths.py "$name")
check_unit() {
    local u=$1 load rc=0 fragment drops
    load=$(systemctl show --property=LoadState --value "$u") || rc=$?
    if [[ ! -e $unit/$u ]]; then
        [[ ( $rc == 0 || $rc == 4 ) && $load == not-found ]]
    else
        [[ $rc == 0 && $load == loaded ]]
        fragment=$(systemctl show --property=FragmentPath --value "$u")
        [[ $fragment == "$unit/$u" ]]
    fi
    rc=0; drops=$(systemctl show --property=DropInPaths --value "$u") || rc=$?
    [[ -z $drops && ( $rc == 0 || ( $load == not-found && $rc == 4 ) ) ]]
}
for u in ear-fresh-network.service "$name-web.socket" "$name-web.service"; do check_unit "$u"; done
[[ -d /usr/local/libexec ]] || install -d -m 0755 /usr/local/libexec
[[ -d $runtime ]] || install -d -m 0700 "$runtime"
put fresh-network "$ctl" 755
put fresh-network.service "$unit/ear-fresh-network.service" 644
put http.socket "$unit/$name-web.socket" 644
put http.service "$unit/$name-web.service" 644
account=$(id -nu 1000); [[ $account =~ ^[a-z_][a-z0-9_-]*$ ]]
sudoers=$(mktemp -- "$PWD/network.sudoers.XXXXXXXX")
printf '%s ALL=(root) NOPASSWD: NOSETENV: %s set-local *, %s gate *\n' "$account" "$ctl" "$ctl" > "$sudoers"
visudo -cf "$sudoers" >/dev/null
systemctl daemon-reload
for u in ear-fresh-network.service "$name-web.socket" "$name-web.service"; do check_unit "$u"; done
if (( $# != 0 )); then
    # No fallback if either receipt appears after the preliminary check, the old table is
    # missing, or the SHA differs. The controller checks again under its root-owned lock.
    "$ctl" install "$state" "$state/mapped-release/rootfs" "$ports" "$limit" "$@"
elif [[ ! -e $runtime/active.json ]]; then
    if [[ -e /etc/ear-fresh-network.json ]]; then
        "$ctl" verify-enrollment "$state" "$state/mapped-release/rootfs" "$ports" "$limit"
        "$ctl" restore
    else "$ctl" install "$state" "$state/mapped-release/rootfs" "$ports" "$limit"; fi
fi
# Fail closed if an old table conflicts, if lanes already exist, or if selection drifted.
"$ctl" verify-enrollment "$state" "$state/mapped-release/rootfs" "$ports" "$limit"
"$ctl" gate "$selector" -
if [[ ! -e /etc/ear-fresh-network.json ]]; then "$ctl" seal-boot; fi
put "$sudoers" /etc/sudoers.d/ear-fresh-network 440
systemctl enable ear-fresh-network.service
systemctl enable --now "$name-web.socket"
printf 'Private Web: /run/%s-web.sock (UID 1000). Network gate: empty. No account workers started.\n' "$name"
