# GenRobot 数据后处理

将同一次录制的 1 台 DAS Ego 和 2 台 DAS Finger 的原始 MCAP 合成一个可回放的 MCAP，并导出 Ego 在世界坐标系下的轨迹 CSV。合并包中，`robot0` 是 Ego，`robot1` 是左手，`robot2` 是右手。左右手产出相机、IMU 和磁编码器数据。手部 6D 位姿推理需要独立流程。[官方 Ego-Finger 数据说明](https://docs.genrobot.ai/zh/guides/das-ego-finger-data-introduction)

## 安装与运行

本项目实测环境为 Ubuntu 26.04 x86_64、Python 3.12 和 Bubblewrap 0.11.1。准备 `git`、`uv`、`apt-get`、`dpkg-deb`、`flock`、`rg` 以及支持 `--tmp-overlay` 的 `bwrap`。主机需允许当前用户创建用户命名空间。首次安装需联网，本机的镜像、OCI 缓存及工具共占约 16 GiB，采集数据和运行产物另计。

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

## 实采验证

2026-12-07 批次共六份原始 MCAP，两组均识别到 Ego、左 Finger 和右 Finger。

| 组 UUID | 官方流程结果 | 产物回读或失败依据 |
|---|---|---|
| `b87eae43` | 四步通过 | 合并包跨度 13.222 秒，CSV 有 382 个 Ego 位姿。两手相机各 381 帧，磁编码器各 636 条，左、右 IMU 分别为 2543、2544 条。 |
| `7f301a33` | `qc` 拒绝，未生成三设备合并包 | 官方 QC 报告的 Ego、左手、右手时长分别为 5.7、6.2、6.2 秒，均低于 8 秒下限。 |
