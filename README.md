# GenRobot 数据后处理

将同一次录制的 1 台 DAS Ego 和 2 台 DAS Finger 的原始 MCAP 合成一个可回放的 MCAP，并导出 Ego 在世界坐标系下的轨迹 CSV。运行 `visualize.sh` 可将同组的头戴、左手和右手画面同步导出为带录音的 MP4。合并包中，`robot0` 是 Ego，`robot1` 是左手，`robot2` 是右手。左右手产出相机、IMU 和磁编码器数据。通过三设备质检后，可用本地 NVIDIA GPU 估计双夹爪的 6D 轨迹。[官方 Ego-Finger 数据说明](https://docs.genrobot.ai/zh/guides/das-ego-finger-data-introduction)

## 安装与运行

本项目实测环境为 Ubuntu 26.04 x86_64、Python 3.12 和 Bubblewrap 0.11.1。准备 `git`、`uv`、`apt-get`、`dpkg-deb`、`flock`、`rg` 以及支持 `--tmp-overlay` 的 `bwrap`。主机需允许当前用户创建用户命名空间。MP4 预览的中文标签使用 `fonts-noto-cjk` 提供的 Noto Sans CJK 字体。首次安装需联网，本机的镜像、OCI 缓存及工具共占约 16 GiB，采集数据和运行产物另计。

```bash
git clone https://github.com/SwanChann/GenRobot.git
cd GenRobot
./setup.sh
```

从 Ego SD 卡拷贝主包，通过 Type-C 从左右 Finger 分别导出对应录制。把三份文件放在同一层目录，保留设备生成的文件名。以下是一组完整输入的命名示例，其中 `<设备ID>` 代表各设备自己的 ID。一次可以放入多组。每组三份文件的录制时间和末尾八位组 UUID 应一致。[设备导出说明](https://docs.genrobot.ai/zh/products/das-finger#sec4-4-1)

```text
record_data/20261207/
├── DAS-Ego_20261207154541_master_center_<设备ID>_b87eae43.mcap
├── DAS-Finger_20261207154541_sub_left_<设备ID>_b87eae43.mcap
└── DAS-Finger_20261207154541_sub_right_<设备ID>_b87eae43.mcap
```

从项目根目录运行。已经安装的本机可以直接执行这条命令。

```bash
./postprocess.sh record_data/20261207
```

程序打印本次批次目录，默认位于 `processed_data/20261207/`。使用 `--output-root <目录>` 可指定另一个输出位置。每次运行创建新批次，算法以只读方式访问原始输入。安装后的处理可离线运行。

## 三设备流程

| 步骤 | 处理内容 |
|---|---|
| 分组 | 依照文件名识别组 UUID 和设备角色，检查角色重复及录制时间冲突，统计各输入 topic 的消息数。 |
| `qc` | 官方工具检查原始包质量，包括各设备的录制时长。本次使用的配置接受 8 至 3600 秒。任一设备失败，该组在此停止。 |
| `merge` | 合并同一组的 Ego、左 Finger 和右 Finger 数据，保留各设备的 topic。 |
| `vio` | 用视觉和惯性测量估计 Ego 轨迹，并将位姿写回 MCAP。 |
| `vio_check` 与本地回读 | 官方工具检查 Ego 轨迹。本地再读取最终 MCAP，检查六路 Ego 相机、Ego IMU、两类 Ego 位姿和左右手传感器 topic，逐条解码世界系位姿并写出 CSV。 |

完整组使用官方 `delivery-pipeline 1.0.4` 与四个按步骤命名的 `genimage:<步骤>-v1.0.5` 镜像，项目内的 Bubblewrap 适配器负责启动算法。只有 Ego 或缺一侧 Finger 时，程序处理 Ego 主包，生成单独的 Ego 结果并记录缺件。该分支使用 `ego_slam-integrated:v0.2.32` 计算轨迹，再调用 `genimage:vio-v1.0.5` 内的 Ego checker。缺 Ego 时只记录缺件。[上游编排工具](https://github.com/genrobot-ai/das-ego-stack/tree/2c5cf8c64d582ab036b61effbe9704f2172dd104) · [项目镜像版本和摘要](pipeline/images.json)

## 读取结果与排错

先打开批次根目录的 `summary.json`。每组独立处理，同一批次可以同时有通过和失败的组。

| 文件（相对于批次目录） | 用途 |
|---|---|
| `<UUID>/full/merged_output_ego_vio.mcap` | 三设备合并包，可用 GenRobot Monitor 打开本地文件回放。 |
| `<UUID>/full/ego_trajectory.csv` | 每条记录对应一个 `/robot0/vio/eef_pose`。消息头时间戳单位为纳秒，位置单位为米，四元数顺序为 `qx,qy,qz,qw`。与相机或编码器关联时使用时间戳。 |
| `<UUID>/full/result.json` | 查看官方各步状态。失败时查 `failed_at` 和对应步骤的 `error_msg`，完整日志在 `<UUID>/delivery.log`。 |
| `<UUID>/input_topics.json`、`<UUID>/output_topics.json` | 查看各设备输入和通过验收的输出时长、topic 和消息数。 |
| `<UUID>/ego/`、`<UUID>/checker/` | 缺 Finger 时的 Ego 单包产物、轨迹 CSV 和 checker 报告。 |

退出码 `0` 表示所有组完成三设备处理。退出码 `1` 表示至少一组执行或产物检查失败，其他组的成功产物仍可使用。退出码 `2` 可表示缺件、文件无法识别或参数有误。补齐文件后重新运行同一条命令即可。[GenRobot Monitor](https://monitor.genrobot.com/#/index)

## 获取左右夹爪轨迹

首次运行 `./setup.sh --with-finger-pose` 安装官方离线 Pose6D 镜像及轨迹导出依赖。镜像压缩后约 16 GB，需要可运行 CUDA 的 NVIDIA GPU。已处理过的批次可以直接使用合并 MCAP，不用重跑 Ego VIO。

```bash
batch=processed_data/20261207/20261207-162011-wdm6avc8
./finger_trajectory.sh "$batch" --group b87eae43
```

新采集可直接运行 `./postprocess.sh record_data/20261207 --with-finger-pose`。程序只对三设备质检通过的组执行 GPU 推理。固定版本为官方离线镜像 `pose6d-v2.2.8-20261028192357-offline1`，使用其中的 Python/CUDA 入口 `runtime.cli` 和随镜像分发的模型。本机 Intel Core 7 245HX 和 RTX 5060 Laptop（8 GB）已实测。算法在禁用网络的环境中读取合并包的六路 Ego 图像、标定、Ego 位姿和手部 IMU。[官方 Finger 坐标系定义](https://docs.genrobot.ai/zh/products/das-finger)

每次运行的输出保存在 `<批次>/<UUID>/finger_trajectory/run-*/`。先查看该目录的 `result.json`，确认 `status` 为 `success` 并比较每只手的有效样本数和配对数。

| 文件 | 内容 |
|---|---|
| `vendor/recording_infer_result.mcap` | 含原观测和推理轨迹。该版本用 `/robot1/finger/eef_pose`、`/robot2/finger/eef_pose` 保存滤波后的左右 Finger 世界系位姿。 |
| `left_trajectory.csv`、`right_trajectory.csv` | `world_*` 为世界系位姿，`ego_*` 为对应时刻的 Ego 设备系位姿。位置单位为米，四元数按 `qx,qy,qz,qw` 排列。两列纳秒时间戳分别来自 Ego 和手部位姿消息。 |
| `vendor/result.json`、`inference.log` | 官方推理统计、GPU 诊断和错误信息。本机原生 C++ 入口要求 AVX-512，项目使用镜像自带的 Python 入口。TensorRT 还会提示预编译引擎与笔记本 GPU 型号有差异。 |

CSV 仅使用官方标记 `pose_valid=true` 的手部位姿。以 Ego 位姿时间为基准，取 5 ms 以内最近的一条手部估计，每条估计至多使用一次。程序计算 `T_ego_hand = inverse(T_world_ego) × T_world_hand`，并检查时间戳、坐标系和四元数。超出窗口的帧跳过，原始推理时轴保留在 MCAP 中。本步骤执行本地回读校验，未运行独立的官方 `pose6d_check`。

## 导出三视角 MP4

运行 `./setup.sh` 安装预览依赖；已有旧环境也可以重跑。将后处理命令打印的**批次目录**传给 `visualize.sh`。下面以实采批次为例，目录内有 `summary.json`。

```bash
batch=processed_data/20261207/20261207-162011-wdm6avc8
./visualize.sh "$batch"
```

每组生成一段 30 fps 的 H.264 MP4。画面从左到右是 Ego 中央相机 2、左 Finger 相机 0 和右 Finger 相机 0。程序按设备消息头时间戳选取最近帧，截取三路可解码画面和 Ego 录音的共同时间段，并将 PCM 录音编码为 AAC。

| 批次内的组状态 | 视频来源 | 文件（相对于批次目录） |
|---|---|---|
| `full_pass` | 从通过验收的合并包取画面和录音。原始 Finger 文件可用时，可利用裁切点之前的帧解码开头；仅有合并包时从可解码帧开始。 | `<UUID>/<UUID>_merged_paired.mp4` |
| 三份原始文件齐全，官方流程停在 `qc` | 直接对齐三个原始包，画面标明“原始采集预览 · QC 未通过”。该组沿用原来的质检结论。 | `<UUID>/<UUID>_raw_paired.mp4` |

若只需预览一组，追加 `--group b87eae43`。原始数据搬迁后用 `--raw-dir <目录>` 指定新位置。用 `--output-root <目录>` 可将 MP4 写到其他位置，并保留按 UUID 分组的目录结构。每段视频在完整解码校验后才写入目标路径，重跑会替换同名 MP4。缺少设备或导出失败的组会打印原因，命令继续处理其余组，并以非零状态退出。

## 实采验证

2026-12-07 批次共六份原始 MCAP，两组均识别到 Ego、左 Finger 和右 Finger。

| 组 UUID | 官方流程结果 | 产物回读或失败依据 |
|---|---|---|
| `b87eae43` | 四步通过 | 合并包跨度 13.222 秒，CSV 有 382 个 Ego 位姿。两手相机各 381 帧，磁编码器各 636 条，左、右 IMU 分别为 2543、2544 条。 |
| `7f301a33` | `qc` 拒绝，未生成三设备合并包 | 官方 QC 报告的 Ego、左手、右手时长分别为 5.7、6.2、6.2 秒，均低于 8 秒下限。 |

用上述两组复跑 MP4 导出，合并包预览为 381 帧（12.70 秒），短录制的原始预览为 170 帧（5.67 秒）。两段均通过视频帧数和音频采样数回读校验。

长录制 `b87eae43` 的 Pose6D 输出在每侧有 383 条标记有效的估计。Ego 中央相机开头有两条相同帧序号的消息，间隔 264 ns。按 382 个 Ego 位姿配对后，两侧 CSV 各 382 行，覆盖 12.7004 秒，手部估计与 Ego 位姿的消息头时间戳最大差 376 ns。
