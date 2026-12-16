# 部署与运维说明

本文档说明 LabSlurm 的节点拓扑扩展规范、暂存树部署边界、凭据隔离要求、作业编号与通知协议，以及基于 GitHub Release 的局域网签名分发流程。

---

## 集群拓扑与节点扩展

站点配置文件由 [`tools/topology.py`](../tools/topology.py) 校验，并由 [`tools/resources.py`](../tools/resources.py) 根据 [`config/hardware.json`](../config/hardware.json) 生成 Slurm、GRES、提交与计费参数、启动器节点映射以及 Web 面板字段。每个逻辑节点独占一个 Slurm 分区；即使复用同型号硬件档案，也必须为新节点指定唯一的分区名。

### 基础槽位与新增节点角色

| 槽位（`slot`） | 角色定位 | 存储池与主机名约束 |
| --- | --- | --- |
| `head` | 主控制器与存储池 1 | 承载主共享池（`p_5090`），`data_mount` 必须为 `/data`，且 `hostname` 必须与 Slurm 节点名一致 |
| `standby` | 备用控制器与存储池 2 | 承载备控共享池（`p_pro6000`），`data_mount` 必须为 `/data` |
| `worker` | 共享存储池节点 3 | 承载第三共享池（`p_ada`），默认使用 `data_mount` 作为用户根目录 |
| `edge` | 独立计算节点模板 | 不加入主控高可用，不承载 `/shared` 共享池；`hostname` 必须与节点名一致 |
| `compute5+` | 横向扩展计算节点 | 沿用 `edge` 角色文件布局，不加入主控或共享池，可自由命名 `slot`（如 `compute5`） |

### 配置校验边界

| 校验项 | 允许范围 / 规则 | 备注 |
| --- | --- | --- |
| 节点数量 | `4` 至 `32` 台（4 个基础槽位 + 最多 28 台扩展节点） | 已通过 4 机与 5 机示例校验；上限仅作配置校验边界 |
| 单机 GPU | `1` 至 `4` 张同规格 GPU；显存支持 `32` / `48` / `96` GiB | 按 `4 GiB` 划分 MPS 分片 |
| 单机 CPU | 最多 `64` 个逻辑 CPU（`sockets * cores_per_socket * threads_per_core <= 64`） | `hardware.json` 校验限制 |
| 网络网段 | 管理网（`LAN`）为 `/24`，代理网（`PROXY_NET`）为 `/16`，二者不可重叠 | 邮件主机示例使用不可解析保留域名（如 `.invalid`） |

### 添加扩展计算节点示例

向站点配置 `nodes` 数组追加第 5 台计算节点时，可参考以下 JSON 对象（示例地址采用 RFC 5737 保留网段）：

```json
{
  "slot": "compute5",
  "name": "gpue",
  "hostname": "hoste",
  "ip": "192.0.2.15",
  "profile": "pro6000",
  "partition": "extra_gpu",
  "data_mount": "/srv/training",
  "operator": "operatore"
}
```

### 扩展部署关键约束

- **用户目录根路径（`user_root`）**：新增计算节点的 `user_root` 默认与 `data_mount` 相同；`edge` 槽位默认为 `/data`。如需按用户子挂载独立统计用量，请将子挂载的直接父目录设为 `user_root`。挂载点与用户根目录承担不同权限校验，找不到指定挂载点时不得回退使用其他用户的数据盘。
- **MPS 显存计划兼容性**：旧配置格式的 MPS 显存计划保留前四个基础槽位位置；新增扩展节点后，混合宽度计划将自动切换为按节点名匹配的格式。升级扩展节点时需同步验证控制端、客户端与执行端版本，切勿假设旧版启动器能够解析新计划格式。

---

## 暂存树渲染与部署边界

- **非特权渲染边界**：[`config/layout.json`](../config/layout.json) 记录全部安装源路径与目标权限模式。[`tools/lab.py`](../tools/lab.py) 仅向仓库外私有目录输出暂存树与 `manifest.json`，**不会**直接写入系统目录、执行安装脚本、授予 SUID 位、安装 `LD_PRELOAD` 钩子或启动任何 systemd 服务。符号链接仅以元数据形式记录在清单中，**切勿**将暂存树整目录直接覆盖到生产系统根目录。
- **目标宿主机前置条件**：控制器与计算节点须预先具备匹配的 Slurm 25.11.9 安装、MUNGE、SlurmDBD（MariaDB）、共享存储挂载、服务账号以及受限 SSH 管理员命令通道；节点账号管理工具依赖 `shadow-utils` 与 ACL 工具（可用 `python3 -B tools/dependencies.py runtime` 和 `gpu` 辅助自检）。
- **权限与安全复查**：主备交接依赖已有的 Slurm 持久化状态与网络配置；SUID 包装器（`lab-submit-broker`、`lab-dispatch-suid`、`lab-mps-suid`）、文件所属组、目录 ACL 与 `liblab_cuda_hook.so`（`LD_PRELOAD`）必须在与生产隔离的测试环境中独立复查。

---

## 凭据与运行态隔离

站点私密材料严禁进入模板变量、Git 提交、命令行参数或运行日志。外部私有文件与运行态边界统一定义于 [`config/external.json`](../config/external.json)：

| 凭据 / 状态类别 | 典型路径 | 管理与隔离要求 |
| --- | --- | --- |
| 认证与调度签名密钥 | `/etc/munge/munge.key`、`/etc/slurm/dispatch_hmac.key` | 按角色单独生成并最小读权限分发，各组件密钥不可复用 |
| 节点管理与数据库凭据 | `/etc/slurm/cluster_admin_ed25519`、`/etc/slurm/cluster_known_hosts`、`/etc/slurm/slurmdbd.conf` | 使用独立站点数据库账号配置 `slurmdbd`，示例模板不含真实口令 |
| 邮件发件与镜像密钥 | `/etc/lab-slurm-email/secret`、`/etc/lab-slurm-email/mirror` | 通过 systemd `LoadCredential` 注入；邮件后端需自行部署，仓库不打包任何账号或服务商凭据 |
| 账号绑定与运行态账本 | `/etc/slurm/user_bindings.json`、`/etc/slurm/billing_aliases.json`、`/etc/slurm/lab-reviewed-failures.json`、`/var/lib/slurm` | 保存在外部私有路径；部署前核对各节点真实 UID/主附加组、目录 ACL 与绑定归属 |

> [!CAUTION]
> 虽然 [`tools/package.py`](../tools/package.py) 通过文件类型黑名单、允许清单和模式扫描降低了误提交风险，但它无法穷举所有形式的凭据。**首次公开仓库或推送分支前务必人工复查 Git 历史、已暂存文件、外部依赖许可及构建输出**；若发现凭据意外进入 Git，请优先撤销并轮换对应密钥。

---

## 作业编号循环与邮件通知协议

### Slurm `1–9999` 作业号循环处理

当前集成针对 **Slurm 25.11.9**。该版本本地作业号分配函数在候选号达到 `10000` 时会回绕至 `1`，跳过仍被占用或尚未清理作业文件的编号。因此：
- 历史查询需结合提交时间区分同号记录（如 `sacct -D -j <JobID> -o JobID,Submit,Start,End,State`），计费采样按实际启动时间区分不同实例；
- 主备状态同步仅在快照时间戳严格前进且序列号跨越半个编号空间时才接受回绕下降；离线超过半个编号周期的备控节点需先人工核对再恢复同步；
- 升级 Slurm 主/次版本时须重新核查作业号边界与结构兼容。

### 个人邮件与 HTTPS Webhook 格式

个人邮件通知会附带经过验证的 Slurm 作业名辅助识别；若名称无法查证或同一时刻匹配多条记录，则仅展示作业编号；邮箱验证码不附带作业名称。外部 HTTPS 接收端需兼容以下两类 JSON 事件载荷，并在验证签名和字段后去除控制字符再生成纯文本标题与正文：

- **单条事件** `data` 示例：`["42", 1760000000, "gpua", "baseline"]`（末尾作业名称字段可省略）
- **批量事件**每条记录前缀事件类型：`["done", "42", 1760000000, "gpua", "baseline"]`

---

## 局域网签名分发与版本更新

日常开发可直接向 GitHub 推送代码。需要让生产集群跟进新版本时，请在 `main` 分支选定通过完整测试的提交并手动创建正式 Release（例如 `v0.4.1`）。普通 `push`、仅创建 Git 标签、Draft Release 或 Pre-release 均**不会**触发集群升级；请勿移动或复用已发布的版本标签。

### 版本显示

每个节点单独记录安装成功的 Release 标签。部署工具完成健康检查后将版本写入私有策略，并在 `/etc/slurm/lab-release-version` 原子发布一行公开版本号。回退时同步恢复。网页、API 和 CUDA 提示只读这一个公开值，缺少有效版本时显示 `dev`。终端包装器、使用文档和 AI 规则由同一标签生成。客户端此前安装的规则副本需重新运行安装脚本才会更新。

手动部署时先核实目标标签与检出提交，设置 `release=$(git describe --tags --exact-match HEAD)`，用 `python3 -B tools/lab.py render --site "$site" --release "$release" --out "$work/stage"` 生成对应文件。安装基线与渲染版本须相同。未指定标签时仅生成开发版。仅修改服务器代码而未升级正式 Release 时保留已安装的标签。

### 分发与安全机制

1. **单点外网轮询**：仅主分发机（`head`）访问 GitHub API，每 15 分钟查询一次 Latest Release，严格校验仓库名称、发布者数字账号 ID、语义化版本号递增以及对应提交是否为 `main` 分支祖先。
2. **Ed25519 局域网签名**：分发机先在本机安装、验证并运行健康检查，通过后用本地私钥签署升级包，写入 `/shared/tools/lab-release/current.json`；其他节点仅从共享目录读取包、校验公钥签名后按本机模板变量与权限安装（局域网传输签名不能替代对上游代码本身的人工审核）。
3. **自动更新边界与回滚**：兼容脚本、文档与 Web 面板支持自动同步（Web 服务会自动重启并等待健康检查通过，其他常驻进程于下次重启加载，**不会**自动重启 `slurmctld`、`slurmd` 或 MPS 守护进程）。若 `config/layout.json`、`config/hardware.json`、原生 C/C++ 源码、systemd 单元、控制器交接逻辑、关键权限程序或更新器自身变更，需由维护人员按基准单独审核更新。各节点发现漂移、校验失败或版本回退时拒绝覆盖，写入前自动备份并在失败或断电后自动回滚。发布期间允许节点间存在短暂混合版本。

### 初始安装步骤

请先在隔离环境试运行。要求所有节点具备 Python 3.8+ 与支持 Ed25519 的 `cryptography` 库，控制器具备 `curl` 与主备健康状态输出；`/shared/tools/lab-release` 仅允许分发机 `root` 写入，其余节点只读。

1. 在分发机创建仅 `root` 可读写的 `/var/lib/lab-release`，生成 32 字节随机 Ed25519 私钥 `signing.key` 并导出原始公钥十六进制值（私钥严禁放入共享目录），同时创建 `/shared/tools/lab-release`。
2. 在可信本地检出执行策略生成（输出目录须位于仓库之外且按节点私密分发）：

```bash
python3 -B tools/release_setup.py \
  --site "$site" \
  --repo OWNER/REPO \
  --owner <GitHub数字账号ID> \
  --floor "$release" \
  --public <公钥十六进制> \
  --out "$work/plans"
```

3. 将 [`tools/release_agent.py`](../tools/release_agent.py) 安装到各节点的 `/usr/local/libexec/lab-release-agent.py`，将各节点对应的 JSON 安装为 `/var/lib/lab-release/policy.json`（目录权限 `0700`，文件权限 `0600`）。完成可信部署后立即固定父目录 inode 与基准摘要（严禁由下载包重新生成信任策略）：

```sh
python3 -IB - <<'PY'
import runpy, json
a = runpy.run_path('/usr/local/libexec/lab-release-agent.py')
p = a['ROOT'] / 'policy.json'
policy = json.loads(p.read_bytes())
a['pin'](policy)
a['atomic'](p, a['canonical'](policy))
a['publish_version'](policy)
PY
```

4. 将 [`tools/lab-release.service`](../tools/lab-release.service) 与 [`tools/lab-release.timer`](../tools/lab-release.timer) 安装至 `/etc/systemd/system/`，执行 `systemctl daemon-reload && systemctl enable --now lab-release.timer`（可按需为接收端定时器配置错峰 drop-in）。
5. 通过 `systemctl list-timers lab-release.timer` 与 `journalctl -u lab-release.service` 检查状态。执行手动维护前，先创建 `/var/lib/lab-release/paused` 暂停自动更新并确认更新进程已退出。

---

## 上线前验收清单

在将配置推向生产集群前，请在隔离测试环境逐项确认：

- [ ] 已使用 `python3 -B tools/lab.py check --site "$site"` 校验自定义站点拓扑与节点槽位
- [ ] 已按照目标控制器真实 ABI 重新编译 `select_cons_tres.so` 及 7 个原生程序，并通过 `SHA256SUMS` 校验
- [ ] 已在隔离节点实测 MUNGE 认证、SlurmDBD 记账、主备 HA 同步及故障接管/回切流程
- [ ] 已验证各节点真实 UID/GID、用户绑定（`/etc/slurm/user_bindings.json`）、共享存储 ACL 与跨用户 NVIDIA MPS 显存隔离
- [ ] 已验证磁盘水位保护（告警/停派阈值）、弹性 CPU/RAM 扩容边界及故障后原卡预留与重试补偿
- [ ] 如接入 Web 对外访问或个人通知，已核验反向代理 HTTPS、会话 Cookie 策略及独立外部邮件接收端签名验证
- [ ] 已人工审阅 Git 提交历史、暂存文件及允许清单，确认无任何密钥、真实内网地址或私有路径泄漏

## 高频日志暂存

这是一个新增安装路径的版本，首次安装需走维护审核。先在各计算节点安装 `/usr/libexec/lab-fast-logs/` 下的两个模块，再更新提交和执行节点的 `lab_route.py`、`lab_output.py`。以生成清单中的权限安装，组件及其父目录应由 root 持有，禁止普通账号写入。不要将此目录添加到系统全局 Python 路径。

默认输出路由在切换到目标用户后，仅为作业设置 Python 启动钩子。MPS 任务在最终身份下创建自己的暂存目录。新文件须位于 `/shared/users` 或 `/shared_pools` 下。仅在 `/var/tmp` 对应可识别的非旋转块设备且开始暂存时可用空间至少为 20 GiB 时启用。这个门槛不预留空间，运行中的日志仍会增长；请监控系统盘并为长任务保留余量。

- TensorBoard 使用 Python EventFileWriter，新事件文件留在本地，原目录保留同名文件用于增量接收。W&B 通过 Settings.to_proto 将新建的 `run-*.wandb` 事务流交给本地写入，保留 run.dir、latest-run、模型和附件路径。显式恢复、复用旧文件、非共享路径、未知写入器和 Python 隔离模式继续走原逻辑。普通 stdout 和 stderr 不属于此功能。
- 组件依赖 Python 启动机制及对应 SDK 接口。已用 PyTorch SummaryWriter、TensorBoard 2.20 和离线 W&B 0.27.2、0.28.0 验证。自定义启动器清除所有环境变量或禁用 site 时可能不生效。单次关闭用 `LAB_FAST_LOGS=0`，关闭整套自动输出路由用 `--no-local-output`。
- 每个写入进程在执行节点建立随机私有目录。每 30 秒尝试同步新增字节，失败后重试。正常 Python 退出时等待后台线程最多 30 秒，完成落盘和内容比对后删除本地副本。网络故障、磁盘耗尽或强制终止可能留下未同步部分。断电且本地磁盘损坏时无法保证找回尾部记录。本机制不提供检查点备份。
- 故障恢复需在原节点、原写入身份下进行。确认作业及所有写入进程已经结束，检查日志中的 `[lab-log]` 路径，不要只按可能重复的作业编号选择目录。MPS 作业请由维护人员核验归属后处理，不要把共享服务账号权限授予用户。恢复工具拒绝 root 直接运行，不接管被替换的远端文件。先备份异常目录，保持目标挂载和身份不变，再执行下面的命令。

```sh
/usr/bin/python3 -ISB /usr/libexec/lab-fast-logs/lab_log_cache.py --recover /var/tmp/lab-log-JOB-RANDOM
```

若目标已被替换、前缀发生变化或校验失败，请保留两端副本进行人工核对。部署前可先运行一次短作业，在共享端验证曲线可读、检查点路径不变、作业结束后无未同步记录。

## 整卡排队与严格回填

单卡的标称容量决定分片总数。新作业和失败重试占用同一份额度。只有 Slurm 作业时，不再用驱动剩余量二次扣减；显存实际峰值仍应留出工作余量。未纳管的计算进程仍触发存量检查。只有原有例外名单已核对进程身份、设备、活动和显存上限的空闲上下文才允许保留在空卡上。未确认的外部进程阻止独占。外部占用下的分片共享必须满足实测空闲量、申请分片、其他重试份额及 2 GiB 余量。缺失必要的进程信息时暂停对应派发。

控制器每次读取队列时，按优先级和提交时间为符合条件的单 GPU 请求选择节点与卡。能立即运行的优先。否则优先选择预计更早满足需求的卡，时间相同时比较 30 分钟、1、2、4、8、24 小时内释放足够分片的概率，权重依次为 30、25、20、12、8、5。同一作业一次释放全部分片，不同作业按独立事件近似，失败预留按到期时间扣除。优先合并从首次观测开始，满 30 分钟才禁止继续占用目标卡。每个节点同时最多设置一个 30 分钟整卡保护目标，每个请求只选择一个节点。整卡作业取消、启动、挂起或换号时，原生插件会重新核实其状态和提交时间。决策文件有效期为 35 秒。失效后仅取消留卡限制，现有作业、账号配额和失败保护不变。

控制器每 5 分钟汇总近 30 天的记账记录，按已运行时长计算条件生存曲线。在跑和超时样本按右删失处理。精确指纹和同名组至少需要 3 次更长的完成记录，其他分组至少 6 次，逐级放宽到资源池。样本不足时沿用原估计或硬时限。相同性能指纹有稳定的独跑和共享历史时，才用实测倍率调整独跑基线。可选进度优先，按最近 5、15、30 分钟有效速率的中位数推算，超过 120 秒未更新就回退。只用这些估计选择留卡目标。私有诊断见 `/var/lib/lab-auto/forecast.json`。

在获授权的单次运行目录上执行 `python3 tools/progress_audit.py RUN_DIR` 可离线检查结构化进度。工具只在同一目录配对配置与指标，每份文件最多取末尾 2.5 MB。目标冲突、运行标识不一致或没有递增计数时跳过。输出的 `can_estimate` 表示日志有估时依据，不会写入调度器。

批作业可每 30 至 60 秒运行一次 `/opt/lab-slurm/bin/lab-progress CURRENT TOTAL`，传入已完成步数和总步数。首次安装需在计算节点启用 `lab-progress.socket`。服务按需启动，校验本机进程所属的 Slurm 批作业，只接收两个计数，不读取训练日志。

失败重试预留不会把整张卡从候选列表剔除。每张卡的预计释放时刻取运行作业最晚预计结束时间和同卡所有有效预留最晚到期时间中的较晚者。时间相同优先选择任务少、已用分片比例低的卡。存量进程保护占位仍会排除整张卡。重试成功后，调度器会根据新作业重算目标。排队页展示同卡预留的到期时间，不能将此时间当作整卡作业的启动承诺。

原生插件在整卡保护检查前验证重试资格。重试仍受身份、时限、原预留额度、其他作业预留、设备兼容性与负载约束。保护目标取消后，未过期的原始重试预留仍有效。反过来，单独的重试预留到期也不会解除仍然生效的整卡保护。

### 剩余时间对照验证

可选的 `eta-probe.timer` 每分钟在执行节点核对批作业 cgroup、账号绑定和标准输出文件归属。子进程降为作业用户后校验同一设备和 inode，读取末尾最多 128 KiB。支持明确的轮次或步数分数，以及经作业标识核对的同一运行目录下的更新计数和目标。日志正文、路径不上传。只通过现有加密采样通道传输作业标识、时间、计数单位、当前值与总量。采样过期、目标改变或同卡成员改变时停止沿用旧速度。

`eta-shadow.timer` 在当前主控独立比较历史预测、生产预测、日志速度和加权融合。它先模拟同卡作业退出，再按实际分片预留计划模拟后续加入。只有资源足够、未受整卡保护且有对应时间估计时才模拟加入。按同机型、模式和组合的实测时长比修正变化之后的剩余工作，组合证据不足时尝试有独跑对照的相同并发数。两者都不足时标为未验证。结果不会改写生产预测和排队顺序。

主控私有目录 `/var/lib/lab-eta-shadow` 中的 `samples.json` 按作业编号和启动时间记录，最后出现 30 天后清理。`report.json` 仅比较正常完成作业在相同时间的预测，先在单个作业内平均，再对作业等权汇总。单独统计同卡退出和预期加入实际改变预测的子集。主备不合并试验数据。不会自动切换模型。

试验工具不随常规发布自动启用。四机需使用匹配的 `lab_ram.py` 和 `tools/eta_probe.py`、`tools/progress_audit.py`，主备另需 `tools/eta_shadow.py`。脚本装到 root 管理的 `/opt/lab-slurm/eta`，采样目录 `/run/lab-eta-probe` 属于 root 和 slurm 主组，权限 0750。试验时将相应工具目录下的服务与定时器装入 `/run/systemd/system`，重载 systemd 后启动定时器。重启会停止该节点试验，生产调度保持原有逻辑。

### 等待满两小时的作业

控制器将 Slurm 的空格、下划线、括号和可选 REBOOTING 说明统一为 NodeResources。排队审计、选卡、拥堵估算和网页共同使用这套分类。节点是否真的可用仍由实时状态判断。JobHeld、依赖未满足、未来开始时间和未识别的原因不占用两小时预留。

从提交时间起满 7200 秒、当前因资源或优先级等待的受管作业，按优先级从高到低、提交时间从早到晚和编号排序。先保留已有的整卡保护目标，再按每个请求在单卡上预留所需分片。其他长等的整卡请求需要另一张卡的全部分片。无法同时兑现的申请继续排队，不叠加超额承诺。原有运行作业不会被抢占。

每轮按可用负载、分片释放时间和模式重新匹配。控制器的 /run/lab-auto/aged.<节点> 保存有序的份额，/var/lib/lab-auto/aged.json 用于解释选卡。原生插件复核作业编号、提交时间、等待状态、账号限额和 35 秒时效。未取得预留的普通作业只能使用未受保护的剩余容量。有效的失败重试有权优先兑现原份额。用户撤销或作业启动后，不再重复扣除其排队预留。

整卡排队时，同模式的已用卡合并加分从 6000 调至 8000，非目标卡另加 4500，按已分配分片比例再加 0～2400。记录中的分数只在通过所有准入检查后比较。两小时预留、原卡重试和异模式末选的约束仍然优先。

### 严格回填与部署

回填只采信 Slurm 作业明确的 BeginTime 下界。短任务必须有不超过 30 分钟的硬时限，另留 90 秒清理及 600 秒失败保护余量。允许超时运行、清理时间过长、时限不明或只知道预计结束时间时不回填。不自动修改任何作业的时限。普通立即提交的整卡请求通常没有这样的空档。

部署需要维护审核。先安装 lab_wait_reason.py 并确认控制器可以导入，再更新节点探针及上下文校验，再更新控制器采样、等待策略和提交端，确认所有 .slots 行的第 25 列有效后，最后滚动切换原生插件。该列 0 表示无外部计算进程，1 表示存在外部进程，2 表示已有授权的空闲上下文。检查 /var/lib/lab-auto/whole.json 和调度日志，注意 Slurm 索引与物理序号可能不同。回滚时先退插件。升级与回滚均无需清除作业状态。

### 跨节点版本核对

打包和渲染会拒绝未登记的多来源安装路径。所有角色共用 `src/policy/lab_billing_identity.py`。调整角色差异时须复核 `tools/lab.py` 中的 `ROLE_SOURCES` 并运行 `python3 tools/verify.py` 和 `python3 tools/test.py`。发布代理在正常轮询时核对账号模块来源，并逐项校验自动更新目标的权限与内容摘要，发现漂移时停止本次更新并在 `journalctl -u lab-release.service` 记录错误。维护时应核对受信任的构建结果和本机发布策略，避免直接把未知文件的摘要写入策略。
