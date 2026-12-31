<div align="center">

# LabSlurm

**面向共享 GPU 实验室的 Slurm 调度扩展、多用户 MPS 显存共享、跨机提交流程与全栈集群面板**

[![Slurm](https://img.shields.io/badge/Slurm-25.11.9-2B5B84?style=flat-square)](https://github.com/SchedMD/slurm/tree/slurm-25-11-9-1)
[![Version](https://img.shields.io/github/v/release/allez-chen/LabSlurm?style=flat-square)](https://github.com/allez-chen/LabSlurm/releases/latest)
[![Python](https://img.shields.io/badge/Python-3.11.4%2B-3776AB?style=flat-square&logo=python&logoColor=white)](THIRD_PARTY_NOTICES.md)
[![Platform](https://img.shields.io/badge/OS-Linux%20(systemd)-334155?style=flat-square&logo=linux&logoColor=white)](docs/operations.md)
[![License](https://img.shields.io/badge/License-Apache--2.0%20%2F%20GPL--2.0--or--later-10B981?style=flat-square)](LICENSE.md)

</div>

LabSlurm 面向多机型、无统一 NIS/LDAP、由多台物理服务器通过局域网与共享存储拼装而成的科研 GPU 集群。它将**选卡调度、NVIDIA MPS 跨用户共享、单机多卡 DDP/FSDP 并行、受管交互式调试终端 `lab-shell`、异构账号映射、目录 ACL 预检、弹性 CPU/内存、Fair-Share 多维折算计费、主备高可用与集群 Web 面板**深度集成进 **Slurm 25.11.9**，让用户只需进入共享目录执行一次 `lab-submit` 或 `lab-shell`，即可完成跨机训练提交、在线调试排障与用量审计。

<details>
<summary>目录</summary>

- [界面预览](#界面预览)
- [核心特性](#核心特性)
- [系统架构](#系统架构)
- [快速使用](#快速使用)
- [在本机试用配置生成器](#在本机试用配置生成器)
- [适配自有集群](#适配自有集群)
- [集群版本更新](#集群版本更新)
- [项目结构与文档索引](#项目结构与文档索引)
- [测试与验证](#测试与验证)
- [许可协议](#许可协议)

</details>

---

## 界面预览

以下截图基于 [`config/site.example.json`](config/site.example.json)（四台异构节点 `gpua` / `gpub` / `gpuc` / `gpud` 与 RFC 5737 示例地址）及合成运行态数据，调用真实 [`server.py.in`](src/dashboard/server.py.in) 渲染生成。

### 1. 集群总览（`/`）

直观呈现所有计算节点的实时健康状态、CPU 弹性配额、双轨主机内存（已提交 vs 实际驻留）、系统盘/数据盘余量，以及逐卡 GPU 的运行模式（`MPS 已开启`、`整卡独占`、`C+G`、`空闲可分配`、`存量保护`）、分片余量、显存占用、带宽与功耗。

![LabSlurm 集群总览面板](docs/images/dashboard-overview.png)

### 2. 作业队列与排障诊断（`/jobs`）

统一展示全集群运行中（`R`）与排队中（`PD`）作业；点击排队原因可展开控制器逐卡拒绝诊断，点击存储摘要可查看作业提交来源与跨机文件引用；底部按结束时间倒序展示近期完成、OOM 与取消审计记录。

![LabSlurm 作业队列与逐卡排队原因诊断](docs/images/jobs-queue.png)

### 3. 个人用卡统计与折算权重（`/account`）

登录后可查看个人 **Fair-Share 公平分**、实时排队优先级排名、近 7 天等效标准卡时（以单张 RTX 5090 = 1.0 折算）、各异构机型分片/CPU/RAM 折算表与完整历史任务流水。

![LabSlurm 个人用卡统计与算力折算权重](docs/images/account-billing.png)

### 4. 磁盘用量与多池存储分析（`/account/disk`）

联合展示 `/shared` 三存储池（`p_5090` / `p_ada` / `p_pro6000`）总余量、各节点系统盘/数据盘健康水位、个人跨机目录占用拆解，并附带可直接复制的只读排查与迁移优化提示词。

![LabSlurm 磁盘用量与联合存储池分析](docs/images/disk-usage.png)

<!--
================================================================================
预留实机截图位（可选）：如后续在真实集群部署后需补充终端/驱动/邮件截图，请按以下规范脱敏并启用：

1. docs/images/cli-preflight.png
   建议内容：在终端运行 `lab-submit --dry-run` 与 `--preflight-only` 的输出截图（展示候选节点过滤、分片折算、预估卡时与 ACL 检查）。
   脱敏要求：遮盖或替换真实用户名、主机名与业务路径。

2. docs/images/nvidia-smi-mps.png
   建议内容：多用户在同一张 GPU 上通过 NVIDIA MPS 共享运行时的 `nvidia-smi` 输出截图（展示 `C+M` 进程类型与显存上限隔离）。
   脱敏要求：务必遮盖真实 GPU-UUID 与主机名。

3. docs/images/mail-notice.png
   建议内容：作业完成、策略 OOM 或低活跃告警的个人邮件通知截图。
   脱敏要求：遮盖真实收发件人邮箱地址与内部域名。

启用步骤：
  (1) 将不超过 2 MiB 的 .png 文件放入 docs/images/
  (2) 将相对路径追加至 docs/images/MANIFEST.txt
  (3) 运行 `python3 -B tools/package.py --print-gitignore > .gitignore`
  (4) 取消下方对应 Markdown 注释即可在 GitHub 首页展示
================================================================================

### 5. 命令行预检与资源折算
![lab-submit 预检输出](docs/images/cli-preflight.png)

### 6. 多用户 MPS 同卡共享实测
![nvidia-smi MPS 共享状态](docs/images/nvidia-smi-mps.png)

### 7. 作业事件邮件通知
![作业状态邮件通知](docs/images/mail-notice.png)
-->

---

## 核心特性

**新任务不会自动排在所有等待作业之后。** 调度器综合公平份额、有效等待分、QoS 和当前资源条件，并允许符合条件的任务回填。请按目标分区、账号和单卡资源判断竞争情况，参阅[排队查询示例](docs/README_SLURM.md.in)。

2027-01-01 · v0.8.11 新增 `lab-submit --cpu-only`，纯 CPU 评估和预处理不占显存分片。增加作业疑似停滞提醒、近 24 小时 NFS 写入异常记录，修正 GPU 采样时间精度、输出路由诊断、CPU Auto 退避和选卡日志去重。[运行说明](docs/operations.md)

2026-12-30 · v0.8.10 将跨页提醒集中到导航栏下方，容量提醒只使用实测可用空间。

2026-12-30 · v0.8.9 统一磁盘进度条、全站横幅和调度保护。按配置物理 GPU 数量设置本地盘阈值，按实际挂载总容量设置共享盘阈值。严重警告继续允许派发，只有达到停派条件才触发磁盘排空。

2026-12-30 · v0.8.8 修正自动挂载目录下的 NFS 写入计数。优先核对真实文件系统和导出，合并同一设备的路径别名。缺失或过期的读数会提示复核。

2026-12-30 · v0.8.7 修复系统占位识别、主机内存校验、账本缺样、主备复制、预借恢复、监测和版本核验。新增分代检查点发布、挂载策略预览及磁盘增长预警。[升级验收](docs/operations.md) · [高可用改造方案](docs/recovery-plan.md)

2026-12-28 · v0.8.6 物理卡配额限制新增用卡。达到门槛后，允许在同一调度账号已分配的共享卡上继续申请分片，并按实际资源和负载复核。

2026-12-26 · v0.8.5 修复大于 128 MiB 的正常计费账本无法通过计划交接预检的问题。分块处理快照，主备停控前先核验压缩体积与传输预算。

2026-12-26 · v0.8.4 维护更新。整卡队首等待满 2 小时且确认两次错失已释放目标后，下一次可用时优先留卡。修正 WAL 计费账本交接、暂存日志恢复、跨机输入核验、含冒号输出和标准输入提交。隔离记账查询异常，统一故障卡过滤，显存峰值缺失时不自动优先重排。

2026-12-26 · v0.8.3 更新用户手册和 AI 提示词。默认用 Auto，偏好节点用 `--prefer NODE --prefer-wait 5m`，明确限制才用 `--strict NODE` 或 `-w NODE`。排队总数无法预测新作业等待时间，单看 GPU-Util 也无法判断共享收益。每次集群任务前读取当前部署的 `/llms.txt` 并核对 `/api/status`。

2026-12-25 · v0.8.2 恢复未启动作业在显存预借授权过期后的再次评估资格。原队列和显存保护门槛保持不变。

2026-12-25 · v0.8.1 维护版保留本地未绑定用户原有的日志路径，修复可选共享目录导致的启动失败。同模式 GPU 共享常规门槛调整为 90%，高负载上限为 98%。

- **逐卡智能选卡、跨用户 MPS 共享与单机多卡并行**
  - 支持单卡 `4 GiB` 分片共享与 `--gpus 1..16` 单机多卡等宽共享或整卡并行（DDP / FSDP），兼容单节点 `1..16` 卡、单卡 `8..192 GiB`（最高 `48` 分片）及最高 `256` 核异构服务器拓扑。
  - 队列中一旦出现整卡申请，优先让兼容作业同卡共享；整卡作业满 30 分钟后优先留出一张卡，分片作业满 2 小时后按申请片数在同一卡上预留。通过 Slurm `select/cons_tres` 扩展插件（[`slurm/cons-tres.patch`](slurm/cons-tres.patch)）实时评估 4 GiB 显存分片、CPU/GPU 5 分钟平均利用率、主机内存余量与同卡并跑预测。
  - 共享 MPS 不复制个人凭据或转发平台令牌。非 MPS 作业可显式使用 `--forward-ml-auth`。非 Slurm 任务使用整卡保护占位。
  - 按调度账号去重统计已分配的物理卡，同卡分片只计一张。启动前单机已占 3 张时，不能在该机新增物理卡。全集群已占 4 张时，不能新增物理卡。至少有 2 张合格空卡时只放宽全集群限制。达到门槛后，分片作业仍可复用本账号在该节点上正在共享的卡。多卡作业所需的每张卡都必须符合条件。显存、负载、内存、故障隔离和重试保护照常检查，不能用整卡申请复用已占用的卡。未达到门槛时，一项多卡作业可以一次跨过门槛。按实际分配卡数计费，不中断在跑任务。
- **受管交互式 GPU 调试终端（`lab-shell`）**
  - 提供单次最长 `2 小时`（默认 `1 小时`）的交互式调试终端（[`src/commands/lab-shell.in`](src/commands/lab-shell.in)），通过 Fernet 双向认证加密局域网 PTY 桥接流并同步窗口大小，在退出、断连、`Ctrl-C` 或键盘无输入超时（默认 `1800s`）时自动释放 GPU，杜绝僵尸交互会话长期占卡。
- **跨机统一提交、多池存储路由与孤儿缓存自愈**
  - 允许同一个人在不同节点拥有不同系统用户名与 UID（通过 `/etc/slurm/user_bindings.json` 映射）；提交前自动校验候选节点路径可读性与共享池 ACL（支持超 4 万条目大目录顶层动态赋权及 `.safetensors` / `.onnx` / `.parquet` / `.arrow` 等现代模型数据后缀）。
  - 主备控制器统一运行 HA 感知的 v2 存储池均衡器（[`lab-pool-balancer.py.in`](src/commands/lab-pool-balancer.py.in)）；计算节点守护进程（`lab-storage-guard`）支持预警、严重警告和空间不足自动停派，并在降权至属主 UID 后自动恢复/清理超 2 小时已结束作业的孤儿日志暂存与临时编译缓存。
- **弹性 CPU / 内存、冷启动保护与 Fair-Share 多维计费**
  - `--cpus auto`（兼容 `srun` 多步及多任务 cgroup 层级）与 `--mem auto` 基于历史指纹自动学习，运行中动态借核/归还及 1 GiB 阶梯扩容；紧急内存回收为冷启动自动内存任务提供 `16 GiB` 保护基线与 `SIGTERM` 优雅刷盘宽限窗口。
  - 计费引擎采用 **MAX_TRES 主导资源计费**（`max(GPU, CPU, RAM)`，多卡共享按总分片、独占按卡数折算），24 小时半衰期滚动衰减，并按时段叠加**同卡共享折扣**与**机型池闲时折扣**。
- **全栈 Web 集群面板与主备高可用**
  - 内置无外部前端框架依赖的集群面板（[`src/dashboard`](src/dashboard)），支持集群总览、逐卡排队原因诊断、个人账单、磁盘扫描、邮件提醒及 `/llms.txt` AI 代理提示词下发。
  - 主备控制器每 15 秒双向同步状态快照（[`src/ha`](src/ha)）；在主控 `slurmdbd` 离线切换期间，支持自动优雅降级至共享账户 `lab` 并保留 `LAB_OWNER` 严格鉴权，排队令牌支持 30 天长周期与 `lab-update` 自动续期。
- **单机轮询 + 局域网签名分发**
  - 支持仅由主控节点访问 GitHub Latest Release，并通过 **Ed25519 签名包**经共享存储安全同步到局域网内全部节点（[`tools/release_agent.py`](tools/release_agent.py)），支持故障自动回滚。

---

## 系统架构

```mermaid
flowchart LR
    subgraph User["用户入口"]
        CLI["lab-submit / lab-shell · 预检 / 提交 / 交互调试"]
        WEB["Web 集群面板 · 监控 / 账单 / 诊断 / llms.txt"]
    end

    subgraph Control["控制平面 (head + standby)"]
        CTLD["slurmctld + select/cons_tres"]
        DBD["slurmdbd · Fair-Share 记账"]
        HA["HA 双向同步 · v2 存储池均衡器"]
        REL["LAN 发布中心 · GitHub Release 轮询与签名"]
    end

    subgraph Compute["计算节点 (worker / edge / extra)"]
        SLURMD["slurmd + cgroup / prolog"]
        MPS["lab-shared-mps · 显存硬隔离与凭证隔离"]
        PROBE["GPU / CPU / RAM 实时遥测与弹性守护"]
        GUARD["磁盘水位保护与孤儿日志/缓存回收"]
    end

    subgraph Storage["存储平面"]
        SHARED["/shared · 3 池联合共享存储"]
        LOCAL["节点本地数据盘与用户根目录"]
    end

    CLI --> CTLD
    WEB --> CTLD
    WEB --> DBD
    CTLD <--> HA
    REL --> Compute
    CTLD --> SLURMD
    SLURMD --> MPS
    PROBE --> CTLD
    PROBE --> WEB
    GUARD --> CTLD
    MPS <--> SHARED
    MPS <--> LOCAL
```

---

## 快速使用

在已部署 LabSlurm 的集群上，进入共享项目目录（如 `/shared/users/<user>/projects/<repo>`），推荐使用共享环境中的 Python 绝对路径提交作业：

```bash
# 1. 只读预检：检查候选节点、路径可读性、MPS 计划与预估卡时（不改 ACL、不提交）
lab-submit --dry-run --vram 16 --type C -- /shared/users/<user>/envs/<env>/bin/python train.py

# 2. 权限预检（可选）：准备目标节点共享目录 ACL 与输出父目录，确认通过但不提交
lab-submit --preflight-only --vram 16 --type C -- /shared/users/<user>/envs/<env>/bin/python train.py

# 3. 正式提交单卡共享训练：去掉 --dry-run / --preflight-only
lab-submit --vram 16 --type C -J my-train -- /shared/users/<user>/envs/<env>/bin/python train.py

# 4. 单机多卡 DDP / FSDP 训练（--vram 为每卡预算，默认等宽共享，MPS 关闭。需独占时加 --exclusive-gpu）
lab-submit --vram 48 --gpus 4 --type C -J ddp-train -- /shared/users/<user>/envs/<env>/bin/python -m torch.distributed.run --nproc_per_node=4 train.py

# 5. 短时交互式 GPU 调试会话（硬顶 2 小时，断连 / Ctrl-C / 键盘空闲 30 分钟自动释放 GPU）
lab-shell --vram 8 --time 01:00:00
```

### 主动上报训练进度

在 `lab-submit` 提交的 Python 训练循环中导入 `from lab_slurm import progress`，每次更新后由全局 rank 0 调用 `progress(step + 1, total_steps)`。接口每 45 秒最多异步发送一次。调度器只接收计数，不需要读取训练日志。[接入说明](docs/operations.md#主动上报训练进度)

### 高频训练日志

一次迭代可能产生几百条 TensorBoard 标量。逐条写到 NFS 时，训练线程会在日志队列满后等磁盘。启用高频日志组件后，`lab-submit` 启动的 Python 作业先把新建的 TensorBoard 事件文件和 W&B 运行日志写入本机 SSD，每 30 秒增量同步到原共享路径，并在收到 `SIGTERM` / `SIGHUP` 或正常退出时强制执行尾部落盘；异常中断遗留的孤儿暂存目录还会由节点守护进程自动降权恢复。模型、优化器和检查点仍按训练代码指定的路径直接保存。

无需改训练脚本。要让某次作业直接写回原路径，可使用 `LAB_FAST_LOGS=0 lab-submit ...`。详见[安装与恢复](docs/operations.md#高频日志暂存)。

### `lab-submit` 与 `lab-shell` 常用参数速查

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--vram GiB` | `12`（`lab-shell` 为 `8`） | 每张 GPU 的申请显存预算（含余量整数，按 4 GiB 分片向上取整，上限 `192` GiB） |
| `--gpus N` | `1` | 单节点申请物理 GPU 张数（`1..16`；`N >= 2` 时默认等宽共享，按每卡向上取整，关闭 MPS，显存预算不设进程硬上限） |
| `--compute` | `auto` | 算力档位：`auto` / `light` / `normal` / `heavy`；`heavy` 按显存与算力需求取大值 |
| `--cpus` | `auto`（`lab-shell` 为 `4`） | 逻辑 CPU 数：`auto`（冷启动 2 核，运行时动态借核/归还）或固定整数（最高 `256`） |
| `--mem` | `auto` | 主机内存预留：`auto`（冷启动 `4G`，`--strict-mem` 下为 `12G`）或显式值（支持最多 +20% 弹性扩容） |
| `--strict-mem` | 关闭 | 严格内存硬上限，禁止弹性超出申请量 |
| `--type` | `C` | `C`（纯 CUDA / 无渲染计算，单卡默认启用 MPS）；`CG`（GUI / 相机 / RTX 渲染，关闭 MPS） |
| `--exclusive-gpu` | 关闭 | 独占物理卡并关闭 MPS，`--vram` 保留单卡任务实际预算 |
| `--no-mps` | 关闭 | 即使为单卡 `--type C` 也关闭共享 MPS 封装 |
| `--prefer NODE` | 无 | 优先等待指定节点；配合 `--prefer-wait`（默认 `5m`）超时后自动放宽至合格节点 |
| `--strict` / `-w NODE` | 无 | 强制限定在单个节点运行 |
| `--input-file PATH` | 无 | 可重复指定；在候选节点校验脚本间接依赖的数据或权重可读性（不授予 ACL） |
| `--extra-dirs PATHS` | 无 | 冒号分隔的额外只读遍历目录，自动为 MPS 服务账号授予读取/遍历 ACL |
| `--out-dir DIR` | 无 | 可重复指定；声明 `/shared/users/...` 输出父目录以启用本地存储池优先路由 |
| `-o`, `--output PATH` | 自动生成 | 日志路径；默认 `slurm-%j-<ns>.out`，避免循环作业号覆盖旧日志 |
| `-J`, `--name NAME` | `lab-job` / `lab-shell` | Slurm 作业名 |
| `--time LIMIT` | `7-00:00:00`（`lab-shell` 为 `01:00:00`） | 最长运行时长；`lab-submit` 传 `auto` 保持 7 天硬上限，`lab-shell` 硬顶 `02:00:00` |
| `--idle-timeout SEC` | `1800`（仅 `lab-shell`） | 连续无键盘输入达到指定秒数（`60..7200`）后自动取消交互会话并归还 GPU |
| `--dry-run` | 关闭 | 仅做只读候选评估与费率估算，不修改 ACL、不提交 |
| `--preflight-only` | 关闭 | 校验路径并准备 MPS 共享 ACL，确认通过但不提交 |
| `--no-local-output` | 关闭 | 关闭自动日志与本地存储池输出路由 |

---

## 在本机试用配置生成器

在任意 Linux 环境准备 **Python 3.11.4+**。在仓库根目录运行以下命令，即可离线校验 [`config/site.example.json`](config/site.example.json) 并渲染出各节点所需的配置文件树（不修改宿主机账号、不写入系统目录、不启动服务）：

```bash
python3 -B tools/lab.py check
work=$(mktemp -d)
python3 -B tools/lab.py render --out "$work/stage"
ls -la "$work/stage"
```

输出目录说明：
- `manifest.json`：完整记录所有角色的目标路径、文件权限（`mode`）、SHA-256 摘要与软链接清单。
- `head/`、`standby/`、`worker/`、`edge/`：各角色对应的私有暂存文件树，可直接对照审阅。
- `build-input/`：保留在构建机上的原生 C/C++ 与 Slurm 插件输入源码，不会下发至运行时节点目录。

---

## 适配自有集群

请勿将真实集群的站点配置、密钥或运行态数据放入 Git 仓库。将示例配置复制到仓库外目录后按需编辑并校验：

```bash
install -d -m 700 "$HOME/.config/lab-slurm"
site="$HOME/.config/lab-slurm/site.json"
test -e "$site" || install -m 600 config/site.example.json "$site"

# 编辑站点文件后执行配置与拓扑校验
python3 -B tools/lab.py check --site "$site"
```

- 旧版扁平格式站点配置可通过 `python3 -B tools/lab.py convert-site --site "$old_site" --out "$site"` 无损迁移为 `schema: 2` 拓扑格式。
- 新增节点扩展规范、凭据隔离矩阵与上线前检查清单见 [部署说明](docs/operations.md)；Slurm 补丁与原生程序编译步骤见 [依赖与构建说明](THIRD_PARTY_NOTICES.md)。

> [!IMPORTANT]
> 配置生成器仅输出私有暂存树与清单元数据，**不会**自动写入系统路径、授予 SUID 权限或配置密钥。生产环境中的 Slurm 插件（`select_cons_tres.so`）与 `lab-ctl-probe` 必须严格按照目标控制器的实际编译选项（MUNGE、cgroups、accounting、NVML 等 ABI）重新编译，切勿直接将离线验证构建产物用于生产控制器。

---

## 集群版本更新

日常开发可直接推送代码到 GitHub。准备让已部署集群跟进版本时，在 `main` 分支选择通过验证的提交并手动发布正式 GitHub Release（例如 `v0.7.0`）；草稿、预发布版或仅推送标签不会触发集群更新。

启用[局域网签名分发与版本更新](docs/operations.md#局域网签名分发与版本更新)后：
- 仅分发机（`head`）需要访问 GitHub，每 15 分钟轮询 Latest Release，核对仓库、发布者数字 ID、版本号与 `main` 分支祖先关系；
- 分发机先在本地自检并应用更新，再使用私钥做 **Ed25519** 签名，通过 `/shared/tools/lab-release/current.json` 分发公开源码快照；
- 各节点校验签名与本地策略基线，自动更新脚本、文档、提示词与 Web 面板，遇到版本倒退、文件漂移或健康检查失败时自动原子回滚；涉及系统服务、原生源码、硬件拓扑或关键权限组件的变更则由维护人员按基准人工审核升级。

---

## 项目结构与文档索引

```text
LabSlurm/
├── config/          # 硬件档案 (hardware.json)、部署清单 (layout.json)、站点与外部文件边界示例
├── docs/            # 运维部署 (operations.md)、测试审查 (review.md)、用户手册与 AI 提示词模板
├── slurm/           # Slurm 25.11.9 select/cons_tres 补丁与选卡头文件
├── src/
│   ├── commands/    # lab-submit、lab-shell、lab-update、lab-cancel、MPS 封装与 v2 存储池均衡器
│   ├── dashboard/   # Web 面板服务、实时队列诊断、个人统计、通知 UI 与 /llms.txt 导出
│   ├── dispatch/    # 提交代理 (broker)、路径/输出预检、跨机路由、凭证白名单与 ACL 授权
│   ├── guards/      # 作业审计、共享安全门禁、磁盘水位守护与孤儿日志/缓存回收
│   ├── ha/          # 主备状态同步、控制器健康探针与重排空交接
│   ├── mail/        # 个人邮件路由、订阅设置与独立发件镜像
│   ├── native/      # broker / suid 包装器、精确 cgroup CUDA hook、快速磁盘扫描器与控制器探针
│   ├── policy/      # CPU/RAM 弹性学习、槽位归因显存借用、Fair-Share MAX_TRES 计费与事件归因
│   ├── telemetry/   # GPU/CPU/DRAM 采样探针、多步 cgroup CPU 代理与冷启动保护弹性守护
│   └── wrappers/    # sbatch / salloc / squeue / scancel / scontrol / nvidia-smi 包装器
├── systemd/         # 控制器与计算节点服务单元及 drop-in 配置
├── tests/           # 300 项离线单元测试、打包边界测试与 Web 会话浏览器测试
├── tools/           # 配置渲染 (lab.py)、一致性校验 (verify.py)、源码打包 (package.py) 与 LAN 更新器
└── variants/        # 最小化角色差异覆盖（如计算节点轻量转发 broker 与特定 systemd drop-in）
```

| 关注方向 | 推荐入口 |
| --- | --- |
| 添加计算节点、凭据隔离、LAN 分发与上线检查 | [部署说明](docs/operations.md) |
| 构建 Slurm 补丁、7 个原生二进制与外部依赖检查 | [依赖与构建说明](THIRD_PARTY_NOTICES.md) |
| 离线测试矩阵、静态分析与生产验收边界 | [测试说明](docs/review.md) |
| 调度选卡、计费规则与用户命令行实现 | [`slurm/cons_tres`](slurm/cons_tres) · [`src/policy`](src/policy) · [`src/commands`](src/commands) |
| Web 面板、实时采样探针与主备高可用 | [`src/dashboard`](src/dashboard) · [`src/telemetry`](src/telemetry) · [`src/ha`](src/ha) |
| 安装路径映射、外部私有文件边界与硬件规格 | [`config/layout.json`](config/layout.json) · [`config/external.json`](config/external.json) · [`config/hardware.json`](config/hardware.json) |

---

## 测试与验证

```bash
# 1. 校验示例配置与全角色文件渲染映射
python3 -B tools/lab.py check

# 2. 运行离线单元测试套件（全部使用隔离临时沙盒与合成数据）
python3 -B tools/test.py

# 3. 校验白名单一致性、模块依赖与 systemd 服务引用（加 --lint 可启用 Pyflakes 与 Cppcheck）
python3 -B tools/verify.py

# 4. 生成不含文档截图与私有状态的确定性纯源码归档包
out=$(mktemp -d)
python3 -B tools/package.py --out "$out/labslurm-src.tar.gz"
```

更多测试说明（含 root 权限 ACL 测试条件及 Playwright 浏览器会话测试）请参见 [测试说明](docs/review.md)。

---

## 许可协议

LabSlurm 采用双许可模式管理不同模块：
- **独立原创组件**（调度外围命令、Web 面板、遥测与策略服务、打包及分发工具等）基于 **Apache License 2.0** 许可。
- **Slurm 集成组件**（[`slurm/cons-tres.patch`](slurm/cons-tres.patch)、[`slurm/cons_tres/`](slurm/cons_tres) 选卡头文件与 [`src/native/controller_probe.c.in`](src/native/controller_probe.c.in)）基于 **GPL-2.0-or-later** 及对应上游例外条款发布。

完整许可文本与组件归属清单见 [LICENSE.md](LICENSE.md) 与 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
