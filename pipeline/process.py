"""Batch postprocessing of GenRobot raw device recordings."""
import argparse
from collections import Counter
import csv
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from mcap.reader import make_reader
from mcap_protobuf.decoder import DecoderFactory
from server.job.delivery_pipeline.main import discover_groups

from runtime import HERE, PROJECT, IMAGES, REGISTRY, image_command

STEPS = ("qc", "merge", "vio", "vio_check")
ROLES = {("DAS-EGO", "master"), ("DAS-F", "sub_left"), ("DAS-F", "sub_right")}
EGO_POSE = "/robot0/vio/eef_pose"


def write_json(path, obj):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n")
    tmp.replace(path)


def inventory(path):
    counts = Counter()
    first = last = None
    with path.open("rb") as stream:
        reader = make_reader(stream, validate_crcs=True)
        for _, channel, msg in reader.iter_messages(log_time_order=False):
            counts[channel.topic] += 1
            first = msg.log_time if first is None else min(first, msg.log_time)
            last = msg.log_time if last is None else max(last, msg.log_time)
    if first is None:
        raise ValueError(f"{path.name} 没有消息")
    return {"file": path.name, "duration_s": (last - first) / 1e9, "topics": dict(sorted(counts.items()))}


def verify_output(path, full):
    report = inventory(path)
    required = [EGO_POSE, "/robot0/vio/relative_eef_pose", "/robot0/sensor/imu"]
    required += [f"/robot0/sensor/camera{i}/compressed" for i in range(6)]
    if full:
        for robot in (1, 2):
            required += [f"/robot{robot}/sensor/{sensor}" for sensor in
                         ("imu", "camera0/compressed", "magnetic_encoder")]
    missing = set(required) - report["topics"].keys()
    if missing:
        raise ValueError(f"产物缺少非空 topic {sorted(missing)}")
    trajectory = path.parent / "ego_trajectory.csv"
    with path.open("rb") as stream, trajectory.with_suffix(".tmp").open("w", newline="") as dest:
        writer = csv.writer(dest)
        writer.writerow(["timestamp_ns", "frame_id", "x_m", "y_m", "z_m", "qx", "qy", "qz", "qw"])
        reader = make_reader(stream, decoder_factories=[DecoderFactory()])
        count = 0
        for _, _, _, msg in reader.iter_decoded_messages(topics=[EGO_POSE]):
            pos, quat = msg.pose.position, msg.pose.orientation
            values = [pos.x, pos.y, pos.z, quat.x, quat.y, quat.z, quat.w]
            if not all(map(math.isfinite, values)):
                raise ValueError("Ego 轨迹含有非有限数值")
            writer.writerow([msg.header.timestamp, msg.frame_id, *values])
            count += 1
    if count != report["topics"][EGO_POSE]:
        raise ValueError("位姿解码数与 MCAP 消息数不一致")
    trajectory.with_suffix(".tmp").replace(trajectory)
    return report


def run_ego(source, folder):
    dest = folder / "ego"
    dest.mkdir()
    input_path = "/input/" + source.name
    cmd = image_command(
        "ego", [(source, input_path, "ro"), (dest, "/out", "rw")],
        ["/app/scripts/pipeline.sh", "--input-dir", input_path, "--output-dir", "/out"],
        entrypoint=False, env={"VIO_VERSION": "v0.2.32"},
    )
    with (folder / "ego.log").open("w") as log:
        subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, check=True)
    if json.loads((dest / "result.json").read_text())["code"] != "success":
        raise ValueError("Ego SLAM 失败，见 ego/result.json")

    product = dest / (source.stem + "_ego_vio.mcap")
    checker = folder / "checker"
    checker.mkdir()
    # These are the same checker flags as genimage's pipeline_checker.sh.
    launch = (
        'source /opt/ros/humble/setup.bash && '
        'export PYTHONPATH="/app/scripts:/app/checker:/app/checker/classes:${PYTHONPATH:-}" && '
        'exec python3 /app/checker/process_mcap.py --input-dir "$1" --output-dir /out --device v3 -s -j -t'
    )
    selected = "/input/" + product.name
    cmd = image_command("vio", [(product, selected, "ro"), (checker, "/out", "rw")],
                        ["/bin/bash", "-c", launch, "checker", selected], entrypoint=False)
    with (folder / "checker.log").open("w") as log:
        rc = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT).returncode
    result = json.loads((checker / (product.stem + "_result.json")).read_text())
    if rc or result.get("code") != "success":
        raise ValueError(f"Ego checker 未通过 (rc={rc})，见 checker/ 下的结果")
    return product


def run_full(files, source_dir, folder):
    dest = folder / "full"
    config = folder / "config.json"
    write_json(config, {"inputs": [{"file_path": str(f)} for f in files],
                        "input_dir": str(source_dir), "output_dir": str(dest)})
    env = os.environ.copy()
    env["PATH"] = str(HERE / "bin") + os.pathsep + env["PATH"]
    for step in STEPS:
        env[f"ALGO_{step.upper()}_IMAGE"] = REGISTRY + IMAGES[step][0]
    cli = PROJECT / ".venv/bin/delivery-pipeline"
    with (folder / "delivery.log").open("w") as log:
        rc = subprocess.run([cli, "--config", config, "--steps", ",".join(STEPS), "--network", "none"],
                            env=env, stdout=log, stderr=subprocess.STDOUT).returncode
    status = json.loads((dest / "result.json").read_text())
    if rc or status.get("overall") != "success":
        raise ValueError(f"三设备处理失败，步骤 {status.get('failed_at')}，见 full/result.json 和 delivery.log")
    return dest / "merged_output_ego_vio.mcap"


def process_group(group, source_dir, run_dir):
    folder = run_dir / group.uuid
    folder.mkdir()
    roles = [(item.platform, item.biz_role) for item in group.items]
    missing = sorted(role for _, role in ROLES - set(roles))
    files = [Path(item.path) for item in group.items]
    report = {"uuid": group.uuid, "inputs": [p.name for p in files], "missing_roles": missing}
    try:
        if len(set(roles)) != len(roles) or set(roles) - ROLES:
            raise ValueError(f"设备角色重复或不匹配 {roles}")
        times = {t for f in files for t in re.findall(r"_(\d{14})_", f.name)}
        if len(times) > 1:
            raise ValueError(f"同组文件的录制时间不一致 {sorted(times)}")
        write_json(folder / "input_topics.json", [inventory(p) for p in files])
        if not missing:
            product = run_full(files, source_dir, folder)
            status = "full_pass"
        elif ("DAS-EGO", "master") in roles:
            ego = files[roles.index(("DAS-EGO", "master"))]
            product = run_ego(ego, folder)
            status = "ego_only_pass"
        else:
            report["status"] = "missing_ego"
            return report
        output = verify_output(product, full=not missing)
        write_json(folder / "output_topics.json", output)
        report.update(status=status, mcap=str(product.relative_to(run_dir)),
                      ego_pose_count=output["topics"][EGO_POSE])
    except Exception as error:
        report.update(status="failed", error=str(error))
    return report


def main():
    parser = argparse.ArgumentParser(description="按采集组处理原始 MCAP；三文件齐全时自动运行双 Finger + Ego 流程")
    parser.add_argument("input_dir", type=Path, help="同一层级存放原始 MCAP 的目录")
    parser.add_argument("--output-root", type=Path, help="批次目录的父目录，默认 processed_data/<输入目录名>")
    parser.add_argument("--with-finger-pose", action="store_true", help="对通过三设备检查的组继续估计双夹爪轨迹")
    args = parser.parse_args()
    source = args.input_dir.resolve()
    if not source.is_dir():
        parser.error(f"找不到输入目录 {source}")
    output = (args.output_root or PROJECT / "processed_data" / source.name).resolve()
    if output.is_relative_to(source):
        parser.error("输出目录必须在原始数据目录之外")
    groups = discover_groups(str(source))
    if not groups:
        parser.error("未找到带设备角色和组 UUID 的原始 MCAP")
    output.mkdir(parents=True, exist_ok=True)
    run = Path(tempfile.mkdtemp(prefix=datetime.now().strftime("%Y%m%d-%H%M%S-"), dir=output))
    matched = {Path(i.path).name for g in groups for i in g.items}
    skipped = sorted(p.name for p in source.glob("*.mcap") if p.name not in matched)
    summary = {"input_dir": str(source), "images": {s: IMAGES[s] for s in ("ego", *STEPS)},
               "unmatched_files": skipped, "groups": []}
    print(run, flush=True)
    for group in groups:
        print(f"处理 {group.uuid}", flush=True)
        result = process_group(group, source, run)
        summary["groups"].append(result)
        write_json(run / "summary.json", summary)
        if args.with_finger_pose and result["status"] == "full_pass":
            from finger_trajectory import run_group
            result["finger_trajectory"] = run_group(run, result)
            write_json(run / "summary.json", summary)
        print(result["status"], result.get("error", ""), "缺件", result["missing_roles"], flush=True)
    statuses = {g["status"] for g in summary["groups"]}
    if "failed" in statuses or any(g.get("finger_trajectory", {}).get("status") == "failed" for g in summary["groups"]):
        return 1
    return 2 if skipped or statuses != {"full_pass"} else 0


if __name__ == "__main__":
    sys.exit(main())
