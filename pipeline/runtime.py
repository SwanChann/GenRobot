"""Run the pinned vendor image with its OCI environment and a disposable writable layer."""
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent
REGISTRY = "imagepublic.genrobotai.com/genrobot/"
IMAGES = json.loads((HERE / "images.json").read_text())


def image_command(step, mounts, args, *, entrypoint=True, env=None, uid=0, gid=0, gpu=False):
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
    if gpu:
        driver_dir = Path("/usr/lib/x86_64-linux-gnu")
        for device in ("nvidia0", "nvidiactl", "nvidia-uvm"):
            path = Path("/dev") / device
            if not path.exists():
                raise RuntimeError(f"缺少 GPU 设备 {path}")
            cmd.extend(["--dev-bind", str(path), str(path)])
        driver_mount = "/usr/local/nvidia/lib64"
        for pattern in ("libcuda.so*", "libnvcuvid.so*", "libnvidia-ml.so*", "libnvidia-ptxjitcompiler.so*",
                        "libnvidia-gpucomp.so*", "libnvidia-nvvm*.so*", "libnvidia-fatbinaryloader.so*",
                        "libnvidia-encode.so*"):
            for lib in driver_dir.glob(pattern):
                if lib.is_file():
                    cmd.extend(["--ro-bind", str(lib.resolve()), f"{driver_mount}/{lib.name}"])
        if Path("/usr/bin/nvidia-smi").is_file():
            cmd.extend(["--ro-bind", "/usr/bin/nvidia-smi", "/usr/bin/nvidia-smi"])
        variables["LD_LIBRARY_PATH"] = ":".join(filter(None, (driver_mount, variables.get("LD_LIBRARY_PATH"))))
    for key, value in variables.items():
        cmd.extend(["--setenv", key, value])
    for src, dest, mode in mounts:
        cmd.extend([{"ro": "--ro-bind", "rw": "--bind"}[mode], str(src), str(dest)])
    if entrypoint:
        cmd.extend(process["args"])
    return cmd + list(args)
