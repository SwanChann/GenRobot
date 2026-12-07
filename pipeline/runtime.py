"""Run the pinned vendor image with its OCI environment and a disposable writable layer."""
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent
REGISTRY = "imagepublic.genrobotai.com/genrobot/"
IMAGES = json.loads((HERE / "images.json").read_text())


def image_command(step, mounts, args, *, entrypoint=True, env=None, uid=0, gid=0):
    bundle = PROJECT / ".runtime" / step
    process = json.loads((bundle / "config.json").read_text())["process"]
    variables = dict(item.split("=", 1) for item in process["env"])
    variables.update(env or {})
    cmd = [
        "bwrap", "--unshare-all", "--die-with-parent", "--new-session",
        "--uid", str(uid), "--gid", str(gid), "--clearenv",
        "--overlay-src", str(bundle / "rootfs"), "--tmp-overlay", "/",
        "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/dev/shm",
        "--ro-bind", "/sys", "/sys", "--chdir", process["cwd"],
    ]
    for key, value in variables.items():
        cmd.extend(["--setenv", key, value])
    for src, dest, mode in mounts:
        cmd.extend([{"ro": "--ro-bind", "rw": "--bind"}[mode], str(src), str(dest)])
    if entrypoint:
        cmd.extend(process["args"])
    return cmd + list(args)
