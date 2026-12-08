"""Run the offline Finger pose estimator on a previously accepted three-device recording."""
import argparse
import csv
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from mcap.reader import make_reader
from mcap_protobuf.decoder import DecoderFactory

from process import EGO_POSE, write_json
from runtime import IMAGES, PROJECT, image_command

HAND_TOPICS = {"left": "/robot1/finger/eef_pose", "right": "/robot2/finger/eef_pose"}


def infer(source, attempt):
    bundle = PROJECT / ".runtime/pose6d"
    if not (bundle / ".source-digest").is_file() or (bundle / ".source-digest").read_text().strip() != IMAGES["pose6d"][1]:
        raise RuntimeError("请在项目根目录运行 ./setup.sh --with-finger-pose 安装指定版本的官方离线镜像")
    vendor = attempt / "vendor"
    vendor.mkdir()
    # The native entrypoint in this image needs AVX-512. Its shipped Python
    # runtime uses the same embedded Pose6D engines and works on this host.
    cmd = image_command(
        "pose6d", [(source, "/input/recording.mcap", "ro"), (vendor, "/output", "rw")],
        ["python3", "-u", "-m", "runtime.cli", "--input-dir", "/input", "--output-dir", "/output",
         "--model-dir", "/models/pose", "--algorithm", "pose6d"],
        entrypoint=False, gpu=True, env={"PYTHONPATH": "/app", "OMP_NUM_THREADS": "4"},
    )
    with (attempt / "inference.log").open("w") as log:
        rc = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT).returncode
    if rc:
        raise RuntimeError(f"pose6d 返回 {rc}，详见 inference.log")
    result = json.loads((vendor / "result.json").read_text())
    if result.get("code") != "success":
        raise ValueError("官方 pose6d 运行失败，详见 vendor/result.json")
    pose_file = vendor / "recording_infer_result.mcap"
    if not pose_file.is_file():
        raise ValueError("pose6d 未生成 recording_infer_result.mcap")
    return pose_file


def read_track(path, topic, *, hand=False):
    import numpy as np
    from scipy.spatial.transform import Rotation

    times, positions, quaternions = [], [], []
    total = 0
    with path.open("rb") as stream:
        reader = make_reader(stream, validate_crcs=True, decoder_factories=[DecoderFactory()])
        for _, _, _, msg in reader.iter_decoded_messages(topics=[topic]):
            total += 1
            if hand and not msg.pose_valid:
                continue
            if msg.frame_id != "world":
                raise ValueError(f"{topic} 坐标系异常 {msg.frame_id}")
            pos, quat = msg.pose.position, msg.pose.orientation
            times.append(msg.header.timestamp)
            positions.append((pos.x, pos.y, pos.z))
            quaternions.append((quat.x, quat.y, quat.z, quat.w))
    if not times:
        raise ValueError(f"MCAP 缺少有效轨迹 {topic}")
    ts, xyz, q = np.array(times, dtype=np.int64), np.array(positions), np.array(quaternions)
    if np.any(ts <= 0) or np.any(np.diff(ts) <= 0):
        raise ValueError(f"{topic} 轨迹时间戳无效或乱序")
    if not np.isfinite(xyz).all() or not np.isfinite(q).all() or np.any(abs(np.linalg.norm(q, axis=1) - 1) > 0.01):
        raise ValueError(f"{topic} 包含无效位姿")
    return ts, xyz, Rotation.from_quat(q), total


def match_hand(ego_t, hand_t):
    """Return one-to-one nearest pairs; discard a second use of the same hand sample."""
    import numpy as np

    hi = np.searchsorted(hand_t, ego_t).clip(0, len(hand_t) - 1)
    lo = (hi - 1).clip(0)
    hand = np.where(abs(hand_t[lo] - ego_t) <= abs(hand_t[hi] - ego_t), lo, hi)
    delta = abs(hand_t[hand] - ego_t)
    ego = np.flatnonzero(delta <= 5_000_000)
    # Smallest residual wins if two nearby Ego samples select one hand sample.
    by_error = ego[np.argsort(delta[ego], kind="stable")]
    _, first = np.unique(hand[by_error], return_index=True)
    ego = np.sort(by_error[first])
    return ego, hand[ego]


def export_tracks(source, pose_file, attempt):
    import numpy as np

    ego_t, ego_xyz, ego_rot, _ = read_track(source, EGO_POSE)
    columns = ["x_m", "y_m", "z_m", "qx", "qy", "qz", "qw"]
    tracks = {}
    for hand, topic in HAND_TOPICS.items():
        ts, xyz, rot, total = read_track(pose_file, topic, hand=True)
        ei, hi = match_hand(ego_t, ts)
        if not len(ei):
            raise ValueError(f"{hand} 轨迹与 Ego 时间轴无有效重叠")
        inverse_head = ego_rot[ei].inv()
        local = np.column_stack((inverse_head.apply(xyz[hi] - ego_xyz[ei]), (inverse_head * rot[hi]).as_quat()))
        world = np.column_stack((xyz[hi], rot[hi].as_quat()))
        with (attempt / f"{hand}_trajectory.csv").open("w", newline="") as out:
            writer = csv.writer(out)
            writer.writerow(["ego_timestamp_ns", "hand_timestamp_ns"] +
                            [f"world_{v}" for v in columns] + [f"ego_{v}" for v in columns])
            for t, ht, global_pose, local_pose in zip(ego_t[ei], ts[hi], world, local):
                writer.writerow([int(t), int(ht), *global_pose, *local_pose])
        tracks[hand] = {"topic": topic, "inference_samples": total, "valid_samples": len(ts),
                        "ego_samples": len(ego_t), "matched_samples": len(ei),
                        "max_pair_delta_ns": int(abs(ego_t[ei] - ts[hi]).max()),
                        "first_ego_timestamp_ns": int(ego_t[ei[0]]), "last_ego_timestamp_ns": int(ego_t[ei[-1]])}
    return tracks


def run_group(batch, group):
    group_id = group["uuid"]
    root = batch / group_id / "finger_trajectory"
    root.mkdir(parents=True, exist_ok=True)
    attempt = Path(tempfile.mkdtemp(prefix="run-", dir=root))
    report = {"group": group_id, "source": group["mcap"], "image": IMAGES["pose6d"]}
    print(f"{group_id} → {attempt}", flush=True)
    try:
        source = batch / group["mcap"]
        pose_file = infer(source, attempt)
        report["tracks"] = export_tracks(source, pose_file, attempt)
        report.update(status="success", mcap=str(pose_file.relative_to(attempt)))
    except (OSError, ValueError, RuntimeError, ImportError, KeyError) as exc:
        report.update(status="failed", error=str(exc))
    write_json(attempt / "result.json", report)
    print(report.get("error") or report["tracks"], flush=True)
    return {"status": report["status"], "report": str((attempt / "result.json").relative_to(batch))}


def main():
    parser = argparse.ArgumentParser(description="从通过三设备后处理的 MCAP 本地估计左右 Finger 6D 轨迹")
    parser.add_argument("batch", type=Path, help="postprocess.sh 生成的批次目录")
    parser.add_argument("--group", help="只处理指定的组 UUID")
    args = parser.parse_args()
    batch = args.batch.resolve()
    groups = json.loads((batch / "summary.json").read_text())["groups"]
    selected = [g for g in groups if not args.group or g["uuid"] == args.group]
    accepted = [g for g in selected if g["status"] == "full_pass"]
    for group in selected:
        if group["status"] != "full_pass":
            print(f"跳过 {group['uuid']}（{group['status']}）")
    if not accepted:
        parser.error("没有匹配且通过三设备质检的组")
    results = [run_group(batch, group) for group in accepted]
    return int(any(result["status"] != "success" for result in results))


if __name__ == "__main__":
    sys.exit(main())
