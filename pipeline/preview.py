"""Render synchronized Ego and dual Finger MP4s from a postprocess.sh batch."""
import argparse
from contextlib import ExitStack, closing
from fractions import Fraction
from itertools import chain
import json
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory

import av
from PIL import Image, ImageDraw, ImageFont
from mcap.reader import make_reader
from mcap_protobuf.decoder import DecoderFactory
from server.job.delivery_pipeline.main import discover_groups

NS = 1_000_000_000
FPS = 30
WIDTH, HEIGHT = 624, 508
PANEL_X = (12, 648, 1284)
FINGER_TOPIC = "/robot0/sensor/camera0/compressed"


def messages(path, topic):
    with path.open("rb") as stream:
        reader = make_reader(stream, validate_crcs=True, decoder_factories=[DecoderFactory()])
        for _, _, _, message in reader.iter_decoded_messages(topics=[topic]):
            yield message


def decoded_camera(path, topic, raw_prefix):
    decoder = av.CodecContext.create("h264", "r")
    decoder.thread_count = 2
    started = False

    def decode(message, timestamp):
        nonlocal started
        if message.format.lower() != "h264":
            raise ValueError(f"{topic} 使用不支持的编码 {message.format}")
        packet = av.Packet(message.data)
        packet.pts = packet.dts = timestamp
        packet.time_base = Fraction(1, NS)
        try:
            frames = decoder.decode(packet)
        except av.InvalidDataError:
            if started:
                raise
            return []  # A recording can begin between IDR frames.
        started = started or bool(frames)
        return frames

    with closing(messages(path, topic)) as stream:
        first = next(stream, None)
        if first is None:
            raise ValueError(f"{path.name} 缺少 {topic}")
        if raw_prefix:
            # A trimmed Finger stream can begin mid-GOP. Prime the decoder from
            # the matching raw stream and exclude those frames from the preview.
            with closing(messages(raw_prefix, FINGER_TOPIC)) as prefix:
                for message in prefix:
                    if message.header.sequence_num == first.header.sequence_num:
                        break
                    decode(message, None)
                else:
                    raise ValueError(f"{raw_prefix.name} 找不到合并包的起始帧")
        for message in chain((first,), stream):
            for frame in decode(message, message.header.timestamp):
                if frame.pts is not None:
                    yield frame.pts, frame.to_image(width=WIDTH, height=HEIGHT)
        if started:
            for frame in decoder.decode(None):
                if frame.pts is not None:
                    yield frame.pts, frame.to_image(width=WIDTH, height=HEIGHT)


class Camera:
    def __init__(self, frames, topic):
        self.frames = frames
        self.topic = topic
        self.current = next(frames, None)
        if self.current is None:
            raise ValueError(f"{topic} 没有可解码的 H.264 帧")
        self.following = next(frames, None)

    def nearest(self, timestamp):
        while self.following and abs(self.following[0] - timestamp) <= abs(self.current[0] - timestamp):
            self.current = self.following
            self.following = next(self.frames, None)
        if self.following is None and timestamp > self.current[0] + NS // (2 * FPS):
            return None
        if abs(self.current[0] - timestamp) > NS // FPS:
            raise ValueError(f"{self.topic} 在 {timestamp} ns 附近缺帧")
        return self.current[1]


class Audio:
    """Place timestamped PCM chunks on the playback clock, one video frame at a time."""
    def __init__(self, chunks):
        self.chunks = chunks
        self.chunk = next(chunks, None)
        if self.chunk is None:
            raise ValueError("缺少 /robot0/sensor/audio")
        self.start_ns = self.chunk.header.timestamp
        self.rate = self.chunk.config.sample_rate
        self.channels = self.chunk.config.channels
        if self.channels not in (1, 2) or self.rate <= 0:
            raise ValueError("不支持该录音的采样率或声道数")
        self.layout = "mono" if self.channels == 1 else "stereo"
        self.stride = self.channels * 2

    def read(self, origin, start, end):
        pcm = bytearray((end - start) * self.stride)
        while self.chunk is not None:
            config = self.chunk.config
            if (config.format, config.bit_depth, config.sample_rate, config.channels) != (
                "PCM_16", 16, self.rate, self.channels
            ):
                raise ValueError("需要采样率和声道数固定的 PCM_16 录音")
            data = self.chunk.audio_data
            if len(data) % self.stride:
                raise ValueError("PCM 音频块长度与声道数不符")
            offset = round(Fraction((self.chunk.header.timestamp - origin) * self.rate, NS))
            limit = offset + len(data) // self.stride
            if offset >= end:
                break
            lo, hi = max(offset, start), min(limit, end)
            if lo < hi:
                dest = slice((lo - start) * self.stride, (hi - start) * self.stride)
                src = slice((lo - offset) * self.stride, (hi - offset) * self.stride)
                pcm[dest] = data[src]
            if limit > end:
                break
            self.chunk = next(self.chunks, None)
            if self.chunk is None and limit <= start:
                return None
        return pcm


def render(path, cameras, audio, caption):
    font_name = "NotoSansCJK-Regular.ttc"
    try:
        title = ImageFont.truetype(font_name, 24)
        small = ImageFont.truetype(font_name, 20)
    except OSError as error:
        raise ValueError("找不到中文字体 Noto Sans CJK，请安装 fonts-noto-cjk") from error
    base = Image.new("RGB", (1920, 604), "#162027")
    draw = ImageDraw.Draw(base)
    for x, label in zip(PANEL_X, ("Ego  ·  头戴中央相机 2", "左手 Finger", "右手 Finger")):
        draw.text((x + 3, 6), label, fill="#f4f7f8", font=title)
    draw.text((15, 565), caption, fill="#d3dfe3", font=small)
    start = max(audio.start_ns, *(camera.current[0] for camera in cameras))
    count = samples = 0
    with av.open(str(path), "w", options={"movflags": "+faststart"}) as movie:
        video = movie.add_stream("libx264", rate=FPS)
        video.width, video.height = base.size
        video.pix_fmt = "yuv420p"
        video.options = {"crf": "19", "preset": "veryfast", "threads": "4"}
        sound = movie.add_stream("aac", rate=audio.rate)
        sound.layout = audio.layout
        sound.bit_rate = 80_000
        while audio.chunk is not None:
            timestamp = start + count * NS // FPS
            images = [camera.nearest(timestamp) for camera in cameras]
            if any(image is None for image in images):
                break
            end = round(Fraction((count + 1) * audio.rate, FPS))
            pcm = audio.read(start, samples, end)
            if pcm is None:
                break
            canvas = base.copy()
            for x, image in zip(PANEL_X, images):
                canvas.paste(image, (x, 48))
            ImageDraw.Draw(canvas).text((1905, 565), f"{count/FPS:05.2f} s",
                                        font=small, fill="#d3dfe3", anchor="rt")
            frame = av.VideoFrame.from_image(canvas)
            frame.pts, frame.time_base = count, Fraction(1, FPS)
            movie.mux(video.encode(frame))
            chunk = av.AudioFrame(format="s16", layout=audio.layout, samples=end - samples)
            chunk.planes[0].update(bytes(pcm))
            chunk.sample_rate = audio.rate
            chunk.pts, chunk.time_base = samples, Fraction(1, audio.rate)
            movie.mux(sound.encode(chunk))
            count += 1
            samples = end
        if not count:
            raise ValueError("三路图像与录音没有共同的可播放时间段")
        movie.mux(video.encode(None))
        movie.mux(sound.encode(None))
    return count, samples


def verify(path, expected_frames, expected_samples):
    with av.open(str(path)) as movie:
        video, = movie.streams.video
        audio, = movie.streams.audio
        if (video.codec_context.name, audio.codec_context.name) != ("h264", "aac"):
            raise ValueError("MP4 音视频编码不符")
        frames = samples = 0
        for frame in movie.decode():
            if isinstance(frame, av.VideoFrame):
                frames += 1
            else:
                samples += frame.samples
        if frames != expected_frames or not expected_samples <= samples < expected_samples + 1024:
            raise ValueError(f"MP4 回读失败：视频 {frames} 帧，音频 {samples} 个采样")


def export_group(batch, record, items, output_root):
    group = record["uuid"]
    if not re.fullmatch(r"[0-9a-f]{8}", group):
        raise ValueError("无效的组 UUID")
    group_dir = batch / group
    inputs = record["inputs"]
    files = {item.biz_role: Path(item.path) for item in items if Path(item.path).name in inputs}
    merged = record["status"] == "full_pass"
    if merged:
        source = group_dir / "full/merged_output_ego_vio.mcap"
        mode, caption = "merged", "三设备合并预览"
    else:
        result_path = group_dir / "full/result.json"
        if record.get("missing_roles") or record["status"] != "failed" or not result_path.is_file():
            raise ValueError("这组没有可用的三设备处理结果")
        if json.loads(result_path.read_text()).get("failed_at") != "qc":
            raise ValueError("这组在 QC 之后处理失败，请检查 full/result.json")
        if len(inputs) != 3 or set(files) != {"master", "sub_left", "sub_right"}:
            raise ValueError("找不到批次记录中的三份原始文件，请核对 --raw-dir")
        source = files["master"]
        mode, caption = "raw", "原始采集预览 · QC 未通过"

    dest = output_root / group / f"{group}_{mode}_paired.mp4"
    dest.parent.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        def camera(path, topic, prefix=None):
            frames = stack.enter_context(closing(decoded_camera(path, topic, prefix)))
            return Camera(frames, topic)

        cameras = [camera(source, "/robot0/sensor/camera2/compressed")]
        for robot, role in enumerate(("sub_left", "sub_right"), 1):
            if merged:
                cameras.append(camera(source, f"/robot{robot}/sensor/camera0/compressed", files.get(role)))
            else:
                cameras.append(camera(files[role], FINGER_TOPIC))
        audio = Audio(stack.enter_context(closing(messages(source, "/robot0/sensor/audio"))))
        with TemporaryDirectory(dir=dest.parent) as temp:
            movie = Path(temp) / "preview.mp4"
            count, samples = render(movie, cameras, audio, f"{group}   ·   {caption}")
            verify(movie, count, samples)
            movie.replace(dest)
    print(f"{dest}  {count} 帧  {count / FPS:.2f} 秒", flush=True)


def main():
    parser = argparse.ArgumentParser(description="按批次导出 Ego、左手和右手同步 MP4")
    parser.add_argument("batch", type=Path, help="postprocess.sh 生成的含 summary.json 的目录")
    parser.add_argument("--group", help="仅导出指定组 UUID，默认处理整个批次")
    parser.add_argument("--raw-dir", type=Path, help="原始 MCAP 移动后的位置，默认读批次记录")
    parser.add_argument("--output-root", type=Path, help="输出父目录，默认写入原批次对应组目录")
    args = parser.parse_args()
    try:
        summary = json.loads((args.batch / "summary.json").read_text())
        records = [r for r in summary["groups"] if args.group is None or r["uuid"] == args.group]
        raw_dir = args.raw_dir or Path(summary["input_dir"])
        if args.raw_dir and not raw_dir.is_dir():
            parser.error(f"原始 MCAP 目录不存在：{raw_dir}")
        groups = discover_groups(str(raw_dir)) if raw_dir.is_dir() else []
    except (OSError, ValueError, KeyError) as error:
        parser.error(str(error))
    if not records:
        parser.error("批次中没有匹配的组")
    items = {g.uuid: g.items for g in groups}
    failed = False
    for record in records:
        try:
            export_group(args.batch, record, items.get(record["uuid"], []), args.output_root or args.batch)
        except (OSError, ValueError, KeyError, av.FFmpegError) as error:
            print(f"{record['uuid']} 导出失败：{error}", file=sys.stderr)
            failed = True
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
