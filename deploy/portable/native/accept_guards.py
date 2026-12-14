"""Synthetic tests for disposable restricted CI only. No SDK, real recordings or weights."""

import json
import os
import runpy
import shutil
import subprocess
from pathlib import Path

from ear_instance import installed

PROFILE = installed()
BUNDLE = Path("/opt/ear-next" if PROFILE.slot else "/opt/ear")
PYTHON = BUNDLE / "python/bin/python3.12"

DEVICE_TEST = """
import os, runpy, socket
from pathlib import Path
os.umask(0o077)
root=Path('/state/data/devices')
for folder in (root,root/'state',root/'materials',root/'rpc',root/'control',root.parent/'identity'):
    folder.mkdir(mode=0o700,parents=True,exist_ok=True)
secret=root/'control/worker.json'
secret.write_bytes(b'synthetic')
guard=runpy.run_path('/device_guard.py')
guard['filesystem']()
guard['network_worker_filter']()
from ear_device_exchange.registry import Registry
from ear_device_exchange.worker import _listener
from ear_device_exchange.materials import device_inbox
Registry(root/'state')
device_inbox(root/'materials','samplea')
with _listener(root/'rpc/device.sock') as server:
    with socket.socket(socket.AF_UNIX) as client:
        client.connect(str(root/'rpc/device.sock'))
        with server.accept()[0] as accepted:
            accepted.sendall(b'OK')
            assert client.recv(2)==b'OK'
for action in (lambda:secret.write_bytes(b'bad'), lambda:os.truncate(secret,0),
               lambda:os.open(secret,os.O_RDONLY|os.O_TRUNC),lambda:secret.chmod(0o666),
               lambda:os.kill(os.getpid(),0),os.fork):
    try: action()
    except PermissionError: pass
    else: raise AssertionError('device confinement')
assert secret.read_bytes()==b'synthetic'
"""

MODEL = """
import os, socket, sys, threading
from pathlib import Path
assert FIRST<=os.getuid()<LAST and sys.argv[2]=='cpu-cpu-cpu'
assert not Path('/dev').exists() and not Path('/state').exists()
if os.uname().machine == 'aarch64':
    assert list(Path('/proc').iterdir()) == [Path('/proc/cpuinfo')]
    assert {str(p) for p in Path('/sys').rglob('*') if p.is_file()} == {
        '/sys/devices/system/cpu/possible', '/sys/devices/system/cpu/present'}
    for p in ('/proc/cpuinfo','/sys/devices/system/cpu/possible'):
        try: Path(p).write_text('changed')
        except PermissionError: pass
        else: raise AssertionError('mutable CPU metadata')
else:
    assert not Path('/proc').exists() and not Path('/sys').exists()
for call in (socket.socket, os.fork, lambda: Path('/recognize.py').write_text('changed')):
    try: call()
    except PermissionError: pass
    else: raise AssertionError('inference confinement')
t=threading.Thread(target=lambda:Path('ok').write_bytes(b'ok'))
t.start();t.join();assert Path('ok').read_bytes()==b'ok'
assert sys.argv[3]=='--ear-stage'
if REAL_CPU and sys.argv[4]=='speech':
    import runpy
    runtime = runpy.run_path('/runtime.py')
    runtime['configure']()
    import torch
    assert torch.version.cuda is None
    torch.set_num_threads(2)
    assert torch.seed() != torch.seed()
    assert runtime['portable_quantization'](torch)
    net = torch.nn.Sequential(torch.nn.Linear(16, 4)).eval()
    model = torch.ao.quantization.quantize_dynamic(net, {torch.nn.Linear}, dtype=torch.qint8)
    assert torch.isfinite(model(torch.ones(1, 16))).all()
print(sys.argv[4])
"""


def main():
    assert os.environ.get("EAR_DISPOSABLE_CONTAINER") == "yes" and not Path("/var/lib/ear").exists()
    device = Path(f"/opt/test-device-{PROFILE.slot}")
    shutil.copytree(BUNDLE / "rootfs", device)
    for name in ("ear-instance.txt", "ear_instance.py"):
        rel = Path("python/lib/python3.12") / name
        shutil.copyfile(BUNDLE / rel, device / rel)
    shutil.copyfile("/tests/device_guard.py", device / "device_guard.py")
    (device / "device_guard.py").chmod(0o444)
    shutil.copy2(BUNDLE / "python/lib/libseccomp.so.2", device / "python/lib/libseccomp.so.2")
    (device / "state").chmod(0o755)
    (device / "state/data").mkdir(mode=0o700)
    os.chown(device / "state/data", PROFILE.user, PROFILE.user)

    def jail():
        os.chroot(device)
        os.chdir("/")
        os.setgroups([])
        os.setgid(PROFILE.device_group)
        os.setuid(PROFILE.user)

    subprocess.run(
        ["/python/bin/python3.12", "-IB", "-c", DEVICE_TEST], preexec_fn=jail, check=True
    )
    print("device registry, inbox, RPC and write restrictions passed", flush=True)
    runtime = runpy.run_path("/tests/runtime/build_runtime.py")
    root = BUNDLE / "runtimes/recording_upload"
    root.parent.mkdir()
    jail_root = BUNDLE / "recording-jail"
    runtime["interpreter"](jail_root)
    real_cpu = bool(PROFILE.slot) and os.uname().machine == "aarch64"
    if real_cpu:
        shutil.copytree("/tests/packages", jail_root / "packages")
        shutil.copyfile("/tests/runtime/recognize.py", jail_root / "runtime.py")
        (jail_root / "models").mkdir()
        (jail_root / "models/class_labels_indices.csv").touch()
    (jail_root / "recognize.py").write_text(
        f"FIRST={PROFILE.tasks.start}\nLAST={PROFILE.tasks.stop}\nREAL_CPU={real_cpu}\n" + MODEL
    )
    (jail_root / "bin").mkdir()
    for tool in ("ffmpeg", "ffprobe"):
        subprocess.run(
            ["gcc", "-static", "-xc", "-", "-o", jail_root / "bin" / tool],
            input=b"int main(void){return 0;}",
            check=True,
        )
    runtime["seal"](BUNDLE, root, cuda=False, restricted=True)
    assert json.loads((BUNDLE / "module-grants.json").read_bytes())["version"] == 2


if __name__ == "__main__":
    main()
