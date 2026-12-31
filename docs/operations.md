# 部署与运维说明

本文档说明 LabSlurm 的节点拓扑扩展规范、暂存树部署边界、凭据隔离要求、作业编号与通知协议，以及基于 GitHub Release 的局域网签名分发流程。

---

## 集群拓扑与节点扩展

站点配置文件由 [`tools/topology.py`](../tools/topology.py) 校验，并由 [`tools/resources.py`](../tools/resources.py) 根据 [`config/hardware.json`](../config/hardware.json) 生成 Slurm、GRES、提交与计费参数、启动器节点映射以及 Web 面板字段。每个逻辑节点独占一个 Slurm 分区；即使复用同型号硬件档案，也必须为新节点指定唯一的分区名。

### 基础槽位与新增节点角色

| 槽位（`slot`） | 角色定位 | 存储池与主机名约束 |
| --- | --- | --- |
| `head` | 主控制器与存储池 1 | 承载主共享池（`p_5090`），`data_mount` 必须为 `/data`，且 `hostname` 必须与 Slurm 节点名一致 |
| `standby` | 备用控制器与存储池 2 | 承载备控共享池（`p_pro6000`），`data_mount` 必须为 `/data`，与 `head` 共享同一套 HA 感知 v2 存储池均衡器与水位巡检定时器 |
| `worker` | 共享存储池节点 3 | 承载第三共享池（`p_ada`），默认使用 `data_mount` 作为用户根目录 |
| `edge` | 独立计算节点模板 | 不加入主控高可用，不承载 `/shared` 共享池；`hostname` 必须与节点名一致 |
| `compute5+` | 横向扩展计算节点 | 沿用 `edge` 角色文件布局，不加入主控或共享池，可自由命名 `slot`（如 `compute5`） |

### 配置校验边界

| 校验项 | 允许范围 / 规则 | 备注 |
| --- | --- | --- |
| 节点数量 | `4` 至 `32` 台（4 个基础槽位 + 最多 28 台扩展节点） | 已通过 4 机与 5 机示例校验；上限仅作配置校验边界 |
| 单机 GPU | `1` 至 `16` 张同规格 GPU；显存支持 `8` 至 `192` GiB（`4 GiB` 整数倍） | 按 `4 GiB` 划分 MPS 分片（单卡最高 `48` 分片） |
| 单机 CPU | 最多 `256` 个逻辑 CPU（`sockets * cores_per_socket * threads_per_core <= 256`） | `hardware.json` 与 `lab_cpu.py.in` 拓扑校验边界 |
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
- **权限与安全复查**：主备交接依赖已有的 Slurm 持久化状态与网络配置；SUID 包装器（`lab-submit-broker`、`lab-dispatch-suid`、`lab-mps-suid`）、文件所属组、目录 ACL 与 `liblab_cuda_hook.so`（`LD_PRELOAD`）必须在与生产隔离的测试环境中独立复查。`liblab_cuda_hook.so` 仅信任 `/system.slice/slurmstepd.scope/job_<id>`、`/system.slice/slurmd.service/job_<id>` 与 `/slurm[/uid_<uid>]/job_<id>` 等系统级根路径并以原子 CAS 同步首次检测，防止普通用户通过自定义 scope 名称绕过拦截。

---

## 凭据与运行态隔离

站点私密材料严禁进入模板变量、Git 提交、命令行参数或运行日志。外部私有文件与运行态边界统一定义于 [`config/external.json`](../config/external.json)：

| 凭据 / 状态类别 | 典型路径 | 管理与隔离要求 |
| --- | --- | --- |
| 认证与调度签名密钥 | `/etc/munge/munge.key`、`/etc/slurm/dispatch_hmac.key` | 按角色单独生成并最小读权限分发，各组件密钥不可复用 |
| 节点管理与数据库凭据 | `/etc/slurm/cluster_admin_ed25519`、`/etc/slurm/cluster_known_hosts`、`/etc/slurm/slurmdbd.conf` | 使用独立站点数据库账号配置 `slurmdbd`，示例模板不含真实口令 |
| 邮件发件与镜像密钥 | `/etc/lab-slurm-email/secret`、`/etc/lab-slurm-email/mirror` | 通过 systemd `LoadCredential` 注入；邮件后端需自行部署，仓库不打包任何账号或服务商凭据 |
| 账号绑定与运行态账本 | `/etc/slurm/user_bindings.json`、`/etc/slurm/billing_aliases.json`、`/etc/slurm/lab-reviewed-failures.json`、`/var/lib/slurm` | 保存在外部私有路径；部署前核对各节点真实 UID/主附加组、目录 ACL 与绑定归属 |
| 科研平台凭据 | HF 与 W&B 环境令牌 | 仅非 MPS 作业可显式使用 `--forward-ml-auth`。不复制用户凭据文件，不向共享 MPS 身份传递平台令牌。 |

> [!CAUTION]
> 虽然 [`tools/package.py`](../tools/package.py) 通过文件类型黑名单、允许清单和模式扫描降低了误提交风险，但它无法穷举所有形式的凭据。**首次公开仓库或推送分支前务必人工复查 Git 历史、已暂存文件、外部依赖许可及构建输出**；若发现凭据意外进入 Git，请优先撤销并轮换对应密钥。

---

## 单机多卡并行、受管交互终端与高可用降级

### 单机多卡整卡并行（`--gpus 1..16`）

- 当 `lab-submit`、`lab-shell` 或 `lab-update` 指定 `--gpus N`（`N >= 2`）时，控制器强制启用单节点整卡独占（`gres/gpu:N`，`MPS=OFF`），禁止跨节点拼卡或分片混跑，`--vram` 保持单张物理 GPU 的申请预算。
- 预检估算费率、`lab_plan.validate` 签名计划、`lab_pending` 队列追踪以及 `lab_billing` 的 `MAX_TRES` GPU 计费项均按实际分配物理卡数 `N` 线性计入。

### 受管交互式调试会话（`lab-shell`）

- 为避免在计算节点开放 `salloc` / `srun` 引发跨机 UID 漂移或产生长期闲置的僵尸会话，[`src/commands/lab-shell.in`](../src/commands/lab-shell.in) 通过正常 `lab-submit` 提交流程申请受管短时作业（硬顶 `02:00:00`，默认 `01:00:00`）。
- 提交端在本地管理网 IP 打开一次性监听套接字并生成 256-bit 随机票据 `LAB_PTY_TICKET`（经加密派发信封传递）；执行端工作进程启动后立即弹出该环境变量，在 `lab/pty/v1` 上下文下建立 Fernet 双向认证加密帧通道，转发 PTY 输入输出与 `SIGWINCH` 终端尺寸变更。
- 无论用户在终端输入 `exit`、按下 `Ctrl-C`、SSH 连接意外中断，还是连续无键盘输入达到 `--idle-timeout`（`60..7200` 秒，默认 `1800` 秒），会话都会自动清理进程组并调用 `lab-cancel` 立即释放 GPU。

### 隐藏式 Web 运维管理控制台（`/admin`）

- 集群面板在 `http://@@VIP@@/admin` 提供不在顶部主导航、登录快捷栏或公开用户文档中展示的隐藏运维入口，响应头默认附带 `X-Robots-Tag: noindex, nofollow`。
- 访问与变更操作要求已通过 SSH 实时核验具备 `root` 或 `sudo` 权限的管理员会话（未登录自动跳转至 `/login?next=%2Fadmin`，普通训练成员访问将被拦截并提示切换管理员身份），所有 `POST` 表单同时强制校验同源 `Origin`/`Referer` 与会话 `CSRF` 令牌。
- 控制台包含五大分栏：**运维总览**（异常风险巡检、systemd 控制平面状态、MPS 显存借用档位、CUDA Hook 裸跑拦截策略、自动更新暂停开关与三池重均衡触发）、**节点与排空**（`RESUME` / `DRAIN` / `UPGRADE-DRAIN` / `REBOOT-DRAIN` 与 Xid 隔离复核清理）、**作业干预**（挂起/放行、紧急提权、延时与带页内二次确认的终止，自动保护 `legacy-gpu-hold-*` 系统占位）、**账号与配额**（离组账号一键冻结/解冻提交 `MaxSubmitJobs=0`、Fair-Share 权重与最大并发上限调整）以及**审计与诊断**（操作流水持久化于 `0600` `/var/lib/slurm/lab_admin_audit.jsonl` 并同步写入 `syslog` `lab-admin-action`）。

### 主备接管、`slurmdbd` 离线降级与长排队令牌

- **统一存储池均衡器**：主控 `head` 与备控 `standby` 部署完全一致的 v2 [`lab-pool-balancer.py.in`](../src/commands/lab-pool-balancer.py.in) 及 `lab-pool-balancer.timer`、`lab-pool-pressure.timer`，根据当前活跃 `slurmctld` 角色自动执行写入路由均衡与压力告警。
- **`slurmdbd` 短暂离线降级**：当主控节点重启导致 `slurmdbd` 短暂不可达、而备控 `slurmctld` 已接管调度时，已缓存在内存 `assoc_mgr` 中的 `u_<user>` 专属账户直接使用；首次提交尚未建账的新用户自动回退至共享账户 `lab`（`--qos=normal`），由 `lab_pending`、`lab_update`、`lab_elastic` 与 `lab_cpu_agent` 依据签名 `LAB_OWNER` 完成一致的所有权校验与计费归属。
- **长排队令牌续期**：派发启动令牌有效期为 `30 天`；若作业在排队期间经 `lab-update` 修改参数，执行端 `lab-dispatch-exec.py` 会结合控制器签发的 `edit1-` AdminComment 记录校验并顺延合法性。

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

日常开发可直接向 GitHub 推送代码。需要让生产集群跟进新版本时，请在 `main` 分支选定通过完整测试的提交并手动创建正式 Release（例如 `v0.7.0`）。普通 `push`、仅创建 Git 标签、Draft Release 或 Pre-release 均**不会**触发集群升级；请勿移动或复用已发布的版本标签。

### 版本显示

每个节点单独记录安装成功的 Release 标签。部署工具完成健康检查后将版本写入私有策略，并在 `/etc/slurm/lab-release-version` 原子发布一行公开版本号。回退时同步恢复。网页、API 和 CUDA 提示只读这一个公开值，缺少有效版本时显示 `dev`。终端包装器、使用文档和 AI 规则由同一标签生成。客户端此前安装的规则副本需重新运行安装脚本才会更新。

手动部署时先核实目标标签与检出提交，设置 `release=$(git describe --tags --exact-match HEAD)`，用 `python3 -B tools/lab.py render --site "$site" --release "$release" --out "$work/stage"` 生成对应文件。安装基线与渲染版本须相同。未指定标签时仅生成开发版。仅修改服务器代码而未升级正式 Release 时保留已安装的标签。

### 分发与安全机制

1. **单点外网轮询**：仅主分发机（`head`）访问 GitHub API，每 15 分钟查询一次 Latest Release，严格校验仓库名称、发布者数字账号 ID、语义化版本号递增以及对应提交是否为 `main` 分支祖先。
2. **Ed25519 局域网签名**：分发机先在本机安装、验证并运行健康检查，通过后用本地私钥签署升级包，写入 `/shared/tools/lab-release/current.json`；其他节点仅从共享目录读取包、校验公钥签名后按本机模板变量与权限安装（局域网传输签名不能替代对上游代码本身的人工审核）。
3. **自动更新边界与回滚**：兼容脚本、文档、AI 提示词与 Web 面板支持自动同步（Web 服务会自动重启并等待健康检查通过，其他常驻进程于下次重启加载，**不会**自动重启 `slurmctld`、`slurmd` 或 MPS 守护进程）。若 `config/layout.json`、`config/hardware.json`、原生 C/C++ 源码、systemd 单元、控制器交接逻辑、关键权限程序或更新器自身变更，需由维护人员按基准单独审核更新。若自动目标与已验签的新版本渲染结果逐字节相同，可直接登记。带版本号的模板也可与同一源码用当前已安装版本号渲染的结果严格匹配，然后更新版本号。其他未知差异、校验失败或版本回退均拒绝覆盖，写入前自动备份并在失败或断电后自动回滚。发布期间允许节点间存在短暂混合版本。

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
- [ ] 已验证磁盘水位保护（告警/停派阈值）、孤儿暂存回收、弹性 CPU/RAM 扩容边界及故障后原卡预留与重试补偿
- [ ] 如接入 Web 对外访问或个人通知，已核验反向代理 HTTPS、会话 Cookie 策略及独立外部邮件接收端签名验证
- [ ] 已人工审阅 Git 提交历史、暂存文件及允许清单，确认无任何密钥、真实内网地址或私有路径泄漏

## 高频日志暂存与孤儿临时目录自动回收

首次安装需走维护审核。先在各计算节点安装 `/usr/libexec/lab-fast-logs/` 下的两个模块，再更新提交和执行节点的 `lab_route.py`、`lab_output.py`。以生成清单中的权限安装，组件及其父目录应由 root 持有，禁止普通账号写入。不要将此目录添加到系统全局 Python 路径。

默认输出路由在切换到目标用户后，仅为作业设置 Python 启动钩子。MPS 任务在最终身份下创建自己的暂存目录。新文件须位于 `/shared/users` 或 `/shared_pools` 下。仅在 `/var/tmp` 对应可识别的非旋转块设备且开始暂存时可用空间至少为 20 GiB 时启用；运行期间若可用空间跌破安全水位则自动停止新建暂存并透传回原路径。

- TensorBoard 使用 Python EventFileWriter，新事件文件留在本地，原目录保留同名文件用于增量接收。W&B 通过 Settings.to_proto 将新建的 `run-*.wandb` 事务流交给本地写入，保留 run.dir、latest-run、模型和附件路径。显式恢复、复用旧文件、非共享路径、未知写入器和 Python 隔离模式继续走原逻辑。普通 stdout 和 stderr 不属于此功能。
- 每个写入进程在执行节点建立随机私有目录，每 30 秒尝试同步新增字节。SIGTERM 和 SIGHUP 请求增量同步，保留原信号处理器。收到信号或存在独立 W&B 写入者时保留暂存文件，等待作业退出后再核对。强杀、断电和存储中断仍可能导致最后一次同步未完成。
- 磁盘采样继续使用 slurm 身份。独立的 lab-orphan-recovery.timer 每约 15 分钟调用受限服务。在本机 cgroup 与 Slurm 队列两处排除活动编号，目录修改时间达到 2 小时才尝试处理。子进程按目录属主初始化组并永久降权，复查 inode、路径与权限。日志按锁、目标 inode、共享端前缀和完整内容核验，成功后才删除暂存源。失败保留并报告，不能将服务退出成功当作全部目录已回收的证明。
- 2026-12-25 MPS 恢复补充。共享 MPS 写入进程保留绑定用户的本地主组。恢复时用作业号、节点、目录出生时间（无法取得时使用 ctime）、记账起止时间和调度器身份匹配唯一一次已结束的 MPS 执行。核验代理记录的属主、本机绑定、UID 和独占主组后，只让恢复子进程使用该主组与 MPS 服务身份。禁止凭目录 GID 或计费别名单独授权。目标须仍在本人存储视图且与原 inode、内容一致。无法核验时保留暂存并报告，不能自动另建目的文件。
- 恢复服务只处理 /var/tmp/lab-log-<job>-*、/tmp/lab-cache-<job>-* 和受管 MPS home-<job>-* 私有目录。首次启用前先核查已积压的目录与活动引用。人工恢复需先验证作业已结束、写入端已退出，并用原节点、原写入身份执行下列命令。


```sh
/usr/bin/python3 -ISB /usr/libexec/lab-fast-logs/lab_log_cache.py --recover /var/tmp/lab-log-JOB-RANDOM
```

若目标已被替换、前缀发生变化或校验失败，请保留两端副本进行人工核对。

## 整卡排队与严格回填

单卡的标称容量决定分片总数。新作业和失败重试占用同一份额度。只有 Slurm 作业时，不再用驱动剩余量二次扣减；显存实际峰值仍应留出工作余量。未纳管的计算进程仍触发存量检查。只有原有例外名单已核对进程身份、设备、活动和显存上限的空闲上下文才允许保留在空卡上。未确认的外部进程阻止独占。外部占用下的分片共享必须满足实测空闲量、申请分片、其他重试份额及 2 GiB 余量。缺失必要的进程信息时暂停对应派发。

控制器每次读取队列时，按优先级和提交时间为符合条件的整卡、多卡和分片请求统一选择节点与卡。能立即运行的优先。否则优先选择预计更早满足需求的卡，时间相同时比较 30 分钟、1、2、4、8、24 小时内释放足够分片的概率，权重依次为 30、25、20、12、8、5。同一作业一次释放全部分片，不同作业按独立事件近似，失败预留按到期时间扣除。优先合并从首次观测开始，满 30 分钟才禁止继续占用目标卡。每个整卡请求只选择一个节点的完整卡组，首先最小化最后一张卡的预计释放时间，再比较其余卡的释放时间及负载。每轮只为可累计等待分的账号队首分配保护，独立指定未来启动时间的请求另行核验。按优先级、提交时间及作业编号依次分配，同节点多个卡组不能重叠。单卡保留原 v1 格式，卡组使用 v2 记录作业号、提交时间、卡数与 Slurm 设备位掩码。整卡作业取消、启动、挂起或换号时，原生插件会重新核实其状态和提交时间。决策文件有效期为 35 秒。失效后仅取消留卡限制，现有作业、账号配额和失败保护不变。

控制器每 5 分钟汇总近 30 天的记账记录，按已运行时长计算条件生存曲线。在跑和超时样本按右删失处理。精确指纹和同名组至少需要 3 次更长的完成记录，其他分组至少 6 次，逐级放宽到资源池。样本不足时沿用原估计或硬时限。相同性能指纹有稳定的独跑和共享历史时，才用实测倍率调整独跑基线。优先使用进度回执，超过 120 秒未更新时调度回退到历史模型。整卡和长等分片留卡优先采用可信预测。置信度充足时直接采用原预测。置信度较低时，实时进度估时采用原预测 75%、保守情景 25%，历史估时各占一半。保守情景延后一个预计剩余时长，最多延后 30 分钟且不超过作业时限。在此之前，排序用的释放概率按原预测的权重折算。网页仍显示原预计时间。失效或仅有硬时限的预测回退到历史画像或时限。排序不改变实际准入、回填和重试规则。私有诊断见 `/var/lib/lab-auto/forecast.json`。

### 主动上报训练进度

在计算节点启用 `lab-progress.socket`，服务按需启动并核对本机批作业 cgroup。新提交的 Python 任务由 `lab-submit` 提供 `/usr/libexec/lab-fast-logs/lab_slurm.py`，普通 CUDA、MPS 和关闭日志暂存的作业使用同一接口。若包装器清除了 `PYTHONPATH`，请在训练入口恢复该目录。使用 Python 隔离模式时可在入口显式添加这个受信任的路径。集群外运行代码可选择仅在存在 `SLURM_JOB_ID` 时导入。

全局 rank 0 在每次更新后调用 `lab_slurm.progress(completed, total)`，使用整个作业的累计值，满足 `0 <= completed <= total <= 10**15` 且总量大于零。返回 True 仅表示已启动异步发送。限频、无效计数、非主进程或没有作业号时返回 False。无需重试或同步等待。非 Python 作业可使用 `/opt/lab-slurm/bin/lab-progress CURRENT TOTAL`。采样不足或过期时沿用历史预测，不扫描训练日志。控制器按作业编号、节点和启动时间独立保存首次观测与最近两小时的有效点。总量变化或进度倒退重建基线，验证和存盘间隔计入耗时。短期采样中断不会清除控制器基线。

按 5、15、30、120 分钟及本轮首次有效回执以来的每单位耗时加权，基础权重为 10%、20%、25%、25%、20%。窗口覆盖不足时按时间比例降权并归一化。至少三个点、跨度至少 60 秒才使用进度估时。速度相差超过三倍时回退。少于六个近期点、跨度不足五分钟、不同窗口速度相差超过 1.5 倍或刚从长间隔恢复时，标为中偏差。

主备各自维护私有 `/var/lib/lab-auto/eta.sqlite3`，每五分钟运行时长区间保留首个有效预测，缺少预测也记入覆盖统计。保留 30 天，仅按相同启动时间的 COMPLETED 作业及记账 End 评价。用只读 SQL 查询 `run_summary` 获取逐作业覆盖和误差，`summary` 按节点、匿名性能指纹、估时来源、置信度和运行时间阶段汇总，`errors` 保存逐点误差。正偏差为高估，末段相对误差容易放大。两台控制器的重叠记录不得简单相加。统计不参与调度。

失败重试预留不会把整张卡从候选列表剔除。每张卡的预计释放时刻取运行作业最晚预计结束时间和同卡所有有效预留最晚到期时间中的较晚者。时间相同优先选择任务少、已用分片比例低的卡。存量进程保护占位仍会排除整张卡。重试成功后，调度器会根据新作业重算目标。排队页展示同卡预留的到期时间，不能将此时间当作整卡作业的启动承诺。

原生插件在整卡保护检查前验证重试资格。重试仍受身份、时限、原预留额度、其他作业预留、设备兼容性与负载约束。保护目标取消后，未过期的原始重试预留仍有效。反过来，单独的重试预留到期也不会解除仍然生效的整卡保护。

### 等待满两小时的作业

控制器将 Slurm 的空格、下划线、括号和可选 REBOOTING 说明统一为 NodeResources。排队审计、选卡、拥堵估算和网页共同使用这套分类。节点是否真的可用仍由实时状态判断。JobHeld、依赖未满足、未来开始时间和未识别的原因不占用两小时预留。

仅当前有有效 AccrueTime 的个人队首参与两小时预留，按绑定后的计费账户去重。以作业号和提交时间核对队首，缺失时本轮不发放两小时预留。队首无法放置时后续任务不能代领。自原提交时间起满 7200 秒、当前因资源或优先级等待的队首作业，按优先级从高到低、提交时间从早到晚和编号排序。先保留已有的整卡保护目标，再按每个请求在单卡上预留所需分片。其他长等的整卡请求需要另一张卡的全部分片。无法同时兑现的申请继续排队，不叠加超额承诺。原有运行作业不会被抢占。

每轮按可用负载、分片释放时间和模式重新匹配。控制器的 `/run/lab-auto/aged.<节点>` 保存有序的份额，`/var/lib/lab-auto/aged.json` 用于解释选卡。原生插件复核作业编号、提交时间、等待状态、账号限额和 35 秒时效。未取得预留的普通作业只能使用未受保护的剩余容量。有效的失败重试有权优先兑现原份额。用户撤销或作业启动后，不再重复扣除其排队预留。

整卡排队时，同模式的已用卡合并加分从 6000 调至 8000，非目标卡另加 4500，按已分配分片比例再加 0～2400。记录中的分数只在通过所有准入检查后比较。两小时预留、原卡重试和异模式末选的约束仍然优先。

### 严格回填与部署

显式 BeginTime 回填须保留 90 秒清理和 600 秒失败保护。v0.7.5 另允许可信 ETA 回填，准入边界见下文。

部署需要维护审核。先安装 `lab_wait_reason.py` 并确认控制器可以导入，再更新节点探针及上下文校验，再更新控制器采样、等待策略和提交端，确认所有 `.slots` 行的第 25 列有效后，最后滚动切换原生插件。该列 0 表示无外部计算进程，1 表示存在外部进程，2 表示已有授权的空闲上下文。检查 `/var/lib/lab-auto/whole.json` 和调度日志，注意 Slurm 索引与物理序号可能不同。回滚时先退插件。升级与回滚均无需清除作业状态。

### 跨节点版本核对

打包和渲染会拒绝未登记的多来源安装路径。所有角色共用 `src/policy/lab_billing_identity.py`，主备控制器共用 `src/commands/lab-pool-balancer.py.in`。调整角色差异时须复核 `tools/lab.py` 中的 `ROLE_SOURCES` 并运行 `python3 tools/verify.py` 和 `python3 tools/test.py`。发布代理在正常轮询时核对账号模块来源，并逐项校验自动更新目标的权限与内容摘要，发现漂移时停止本次更新并在 `journalctl -u lab-release.service` 记录错误。维护时应核对受信任的构建结果和本机发布策略，避免直接把未知文件的摘要写入策略。

### GPU 故障隔离与启动等待

- 内核 Xid 与同一物理卡、同一 MPS 服务的首报和清理记录匹配时，按首报进程和同卡连带退出区分。仅有同卡采样时保留关联提示。首报不能确定故障责任。
- 对列入 `lab_failure_feed.FATAL` 的 Xid，节点采样后通过认证通道向主备发送隔离卡列表。控制器的 `/run/lab-gpu-holds/<节点>.json` 记录状态，单卡及分片选卡跳过这些卡。至少 60 秒且连续 3 次独立检查通过才解除。检查包括驱动恢复要求、温度、不可纠正 ECC 计数（如支持）、显存查询、计算模式和 MPS 控制进程响应。采样有延迟，不主动重置设备。持续隔离时检查节点日志和驱动。
- 作业前 30 分钟内，90 秒窗口至少 3 次、跨度至少 30 秒观察到 NFS 线程等待或 cgroup I/O 压力达到 20% 时，队列显示提示。等待可以与正常计算并存。
- 普通作业以提交用户身份创建默认缓存，MPS 作业在切换到服务身份后创建，保留显式路径和私有权限。新作业默认把生成的编译缓存放到执行节点的私有 `/tmp/lab-cache-*`，显式设置优先。系统临时盘不足 10 GiB 时沿用原路径。已退出超过 2 小时的非活跃作业缓存目录由 `lab-orphan-recovery` 自动降权清理。

### 显存观测、弹性内存冷启动保护与受控超分配

四机的 `lab-vram.service` 以 slurm 身份每秒查询 NVML。按物理卡和 PID 去重后，按作业合计同一时刻的显存。只传最近 60 秒作业聚合量，不读取训练日志。采样无法捕获所有亚秒尖峰。

在主机内存与 CPU 弹性管理侧，`lab_cpu_agent` 支持包含 `step_0` / `step_extern` / `step_interactive`（`srun` 子步）及多任务 `task_0..N` 的分层 cgroup 核集同步；`lab_elastic` 在整机紧急内存压力下采用双层淘汰优先级：处于 `LAB_RAM=E2` 冷启动阶段（初始预留不超过 `4 GiB` 且当前使用不超过 `16 GiB`）的自动内存作业归入受保护层，优先淘汰更重的超预算作业；当整机剩余可用内存不低于 `1.5 GiB` 时，会先向目标步骤发送 `SIGTERM` 等待最多 `2.5 秒` 以便完成缓冲刷盘，超时后再执行 `cgroup.kill` / `SIGKILL`。

控制器在 `/var/lib/lab-auto/` 私有目录中写入以下显存分析文件，仅由当前主控在独立准入检查后发出临时授权：

- `vram-report.json` 记录运行任务的采样峰值、分位数、5/30/120 分钟增长趋势和十分钟趋势外推。历史按任务指纹、节点和 MPS 模式分组。历史上界估计取观测峰值加 10% 或 1 GiB 中较大者，仅供分析。
- `vram-state.json` 保存最近 30 天的已结束任务档案及最多 600 个同卡采样。成功结束且至少运行 5 分钟、首尾缺失各不超过 60 秒、最大间隔不超过 60 秒、覆盖率至少 90% 的记录才计入完整样本。
- `vram-shadow.json` 逐项将候选请求按分片满额叠加到同卡成员不变的实测轨迹，保留 4 GiB 余量。组合独立评估，不叠加多个候选。结果不代表实际可启动、一定安全或计算吞吐会提高。独占卡与失败保留卡跳过，仍须另行检查等待保护、计算负载和其他调度约束。
- `comparison` 在同一轮采样中分别计算每卡最多借 1 片和 2 片的结果。额外作业至少要占用 1 个实体分片。主备均安装新版插件且所有节点更新启动器与保护进程后，在两台控制器将 `/etc/slurm/lab-vram-loans.max-shards` 设为 `2`。缺失、异常或设为 `1` 时只允许新增单片借用。

2026-12-25 · v0.8.2。未启动的授权到期后，控制器恢复完整分片和可验证的原分区，写入 `lv-expired:作业号:提交时间:可再评估时间`。从恢复起冷却 60 秒，允许正常调度。到期后须通过全部签名、资源、状态和风险复核，重新签发授权。旧版 `lv-expired` 可直接参加复核，不批量清除标记。重试、人工保留和其他管理员备注仍禁止预借。冷却通过 Slurm 管理员备注跨主备保留。回退到旧版会使带时间标记的任务暂不能再借用，正常分片调度不受影响。

控制器用 AdminComment 签发 20 秒的单卡授权。标记 `lv1` 或 `lv2` 分别表示借用 1 或 2 片。每卡同时仅允许一个借用任务，须至少分配 1 个实体分片并用完当前可分配份额，原 MPS 上限和计费量不变。当某张物理卡剩余显存降至 `100 MiB` 或更低时，`lab-vram-guard` 严格校验物理 GPU `slot` 归属（避免跨卡误回收），按“是否超出原分片预算、借用片数、实测显存峰值、启动新旧”对候选客户端确定性排序；先执行 MPS `terminate_client`，再由 Slurm 处理退出并复核剩余客户端。超过借用前完整分片额度的作业不自动重排，未超额者恢复完整分片自动优先重排一次。排查用 `journalctl -u lab-vram-guard -u lab-auto-learn`。

### 共享项目的跨机权限

各节点保留原有 UID 和私有主组。共享目录入口由节点本地的私有组控制，存储池只在受保护的账号目录内补齐该账号绑定身份的权限。授权前核对绑定、入口、原始挂载和账号根目录的有效授权。MPS 更新 ACL 掩码时保留其他身份的有效权限，已有默认 ACL 随适用范围更新。候选预检在准备后复查原候选集，仍须通过账号和 MPS 两项检查。不会更改排队作业的签名或复制本机依赖。

维护旧项目时先核对四机绑定内容，并在每台机器上运行 `/usr/bin/python3 -IB /usr/local/libexec/lab-share-guard/audit.py`。在存储所在节点运行可信副本 `python3 -IB tools/repair_bound_acl.py` 仅预览，`--apply` 写入前在本机 `/var/backups/lab-slurm/bound-access` 逐项保存仅 root 可读的权限记录。`--rollback 绝对路径` 只恢复仍匹配设备、inode、归属和修复后 ACL 的条目。备份留在本机，勿提交到版本库。

旧项目根目录按属主已有权限补齐访问，子目录和文件以读取、遍历及已有执行位为限。环境只检查入口和 bin 目录。跳过隐藏项、缓存、软链接、多硬链接文件及非本人归属。指向本机目录的解释器软链接、缺失的输入、未登记账号仍需要单独处理。不要绕过共享入口直接授权裸 UID。

### 手动部署后同步发布策略

每次在正式发布之间手动部署，都要在同一维护窗口核对四机策略。先暂停各节点轮询，保留旧策略并确认无未完成事务。只使用已审核、已推送且干净的主分支检出，核对 GitHub 正式标签、发布者及对应提交。以下命令从可信源生成私有清单，不能在服务器上根据未知文件反推可信摘要。

```bash
git fetch origin main --tags
python3 tools/verify.py
python3 tools/test.py
python3 tools/release_maintain.py export --site "$site" --repo "$repo" --installed "$installed" --tag "$release" --out "$work/approved"
```

未升级正式版时两个版本参数相同。将相应角色的清单和经审核的维护脚本通过管理通道传入仅 root 可读写的目录。先安装经审核的代理，逐机执行 `python3 -IB release_maintain.py check 角色.json`。四机通过后再加 `--apply`，先备后主。该操作检查实装摘要、路径与权限，可更新版本标记和策略，不会从下载包安装新的特权组件。每台保留本机信任密钥与回滚记录。任何不符均应停下核对原始提交。恢复轮询后手动运行一次 `lab-release.service` 并检查结果。后续 Release 必须包含已登记的修复提交。普通 Git 推送不会触发部署。

### 排队资源调整

`lab-update` 通过现有提交代理核对调用者、原提交身份、作业签名和目标机访问权限（支持修改 `--vram`、`--gpus`、`--cpus`、`--mem`、`--time` 与节点偏好）。更新计划使用独立密钥域加密认证，绑定原始签名和作业编号，存放于 Slurm AdminComment。禁止手动覆盖该字段。控制器与执行节点共用校验代码，启动时再次检查账号绑定。控制器按现行 7 天、2000 分上限补偿换分区丢失的等待分。变更权重时需同步检查补偿计算。

审计记录在主控 `journalctl -t lab-broker-action`。更新以单次含 GRES 的 Slurm RPC 限定 PD 状态。读回不符且作业仍可确认时恢复旧参数，若出现并发变化则停止并核查。上线先安装各节点执行端和共用模块，再启用控制器入口。回退前必须确认没有带 `edit1-` 标记的排队作业、重排或启动正在进行。

### v0.7.3 部署与审计

先检查个人 q_ 开头的 QoS 和关联未启用 GrpTRESRunMins、MaxTRESRunMins 等剩余时限配额。个人动态倍率仅用于已消耗的实际用量和 FairShare。剩余时限按未缩放的资源秒数计入、随时间释放、重算及扣除。非个人 QoS 沿用 Slurm 逻辑。未来若启用此类时限配额，需先复核两种单位的兼容性。此变更不追溯改账。

必须在对应系统上从校验过的 Slurm 25.11.9 源码构建。十个构建产物均须通过 SHA256SUMS。主备的 slurmctld、priority_multifactor.so、select_cons_tres.so 必须配套原子替换，先备后主，逐台核对进程和加载的文件，保持 slurmstepd 运行。回滚时恢复同一批次的程序和插件。重试状态的 G 行记录完整的设备掩码，历史单卡记录仍兼容。旧控制器不识别 G 行，回滚前检查是否有未过期的多卡保护。

控制器将预留变更、排队候选、重试、原生选卡、回填判定与实际分配记入私有 `/var/lib/lab-auto/placement.sqlite3`。changes 保存旧目标、新目标、原因和候选信息，events 保存脱敏的调度事件。回填判定不代表最终启动。每分钟采集，限近 30 天、15000 条变化与 150000 条事件，单批最多 3000 条，重复的同批判定合并。只用作诊断。旧保护组仍有效且改选收益不超过预计等待时间的 10%（最低 2 分钟、最高 30 分钟）时保持原组，能马上启动时优先选可启动的组合。

作业结束后按编号、启动时间和账户查询终态，缺少 GPU 样本也保留 24 小时待核对。可在暂停学习定时器、备份历史与 ETA 库后调用 lab-auto-learn.py 中的 reconcile_history 修复已有的正常完工记录。回填只采信已核对的完整样本，不补造内存峰值。Auto 临时触限不等于内存压力。历史低置信度 ETA 按来源和已运行阶段分组，至少 10 个训练样本与后续 24 小时至少 5 个独立验证样本，验证集平均绝对误差改善超过 5% 才采用；每次完成等权，实时进度和高置信度估计保持原样。结果见 eta-calibration.json。

### v0.7.0 deployment

Build against the exact target OS and pinned Slurm version. Verify all eight artifacts with
`sha256sum -c SHA256SUMS` from the build output directory. Before installing, test the
staged ELF daemon with the matching libslurmfull and check its installed library path.
Use the existing manual maintenance process for the controller plugin, privileged helpers,
admin panel, and role consolidation. A GitHub Release alone does not activate these changes.
Reboot drain and cancellation use lab-reboot-drain start/cancel, including the primary
controller handoff. Never substitute a generic node resume for a pending reboot.

### MPS teardown (v0.6.4+)

Build Slurm 25.11.9 on each matching OS with the pinned source and lab.py.
Install root-owned /usr/libexec/lab-mps-exit.py (0644) first. Back up slurmd,
verify dependencies and atomically replace only sbin/slurmd with artifacts/slurmd
(0755). Reload slurmd one node at a time. Verify the running executable hash,
registration and step PIDs before proceeding. Roll back by replacing the binary
from backup and reloading. A documentation-only update cannot activate the hook.

The agent waits for per-client acknowledgments before Slurm timeout, cancellation,
preemption, abort and terminating step signals. No controller-wide lock is used.
Inspect journal tag lab-mps-exit and slurmd errors. On failure or timeout (4 s
plus 1 s kill grace) Slurm proceeds. Never reset the shared server. Direct
signals outside Slurm, kernel OOM and application crashes bypass this barrier.
Root-only local exit snapshots expire on subsequent runs after five minutes.
An Xid 31 within two seconds with matching GPU, server, client and peer job
evidence can qualify a different failed job for the existing one-time credit.
This correlation does not assign blame.

### v0.7.4 故障恢复

控制器可用 `sudo python3 -IB /opt/lab-slurm/bin/lab_xid.py --job 3347` 查询 Xid 31 关联，省略作业号查看全部。执行节点按 GPU 与内核事件生成匿名标识，主备各自从认证遥测与记账数据构建私有 `/var/lib/lab-failure-credit/xid31.json`，最多保留 30 天、4096 条作业观测。按物理卡、同账号训练指纹及同账号同名作业分别分组。同名仅作线索，不能据此认定相同程序。首报（fatal）、连带清理（impact）、仅内核匹配（pid）和同卡观察（peer）分开记录，不自动处罚或限制拼卡。

新补偿仅适用于同次同卡有唯一其他首报作业，且有明确清理记录、30 秒内以 FAILED 结束的连带作业。存在取消、主机内存超限或冲突诊断时不授予此项。旧节点缺少新事件标识时不推断补偿。既有退出清理引发的 60 秒补偿独立保留。上线时先同步各角色的 lab_xid.py、CPU 代理和 lab-failure-credit.service，重载 systemd 并确认补偿定时器正常。为主备构建并滚动加载配套的 select/cons_tres 插件，再启用新补偿提交逻辑。核对 /run/lab-mps-credit/confirmed 的有效期和归属，该文件仅包含有效期内的作业号、节点和结束时间。补偿单与 CPU 签名共用一个 Extra 字段，选卡时仍须校验作业归属、时限和资源兼容性。

四机启用 lab-gpu-recorder.service 和 lab-xid-drain.timer。处理本次启动的驱动重启请求、显卡数量异常和监测中断，保留其他排空原因。详见 [开机负载检查、存储保护与 Galera 仲裁](stability.md)。不会关机、重启或杀作业。管理员在节点页或 lab-reboot-drain status 中核对本机任务和外机引用。普通 DRAIN 不迁移 NFS。直接 sudo reboot 不受限制，会绕过检查。重启后确认驱动、GPU 数量、存储读写和控制器状态，再由管理员核实原排空原因并恢复。

两台控制器各启用 lab-recent-cache.timer，每分钟保存最多 512 条终态摘要，过期 24 小时。只在队列查询失败时用于展示。主机另启用 lab-acct-archive.timer，每 15 分钟将 InnoDB 事务快照经受限 SSH 通道加密传至备机，最近一天保留各次快照，再按天保留至 7 天。两机 /etc/slurm/lab-acct-backup.key 为同一独立 Fernet 密钥，root 0600，另行离线保管。备份成功以主机日志中 standby verified 和备机 /var/lib/lab-acct-archive/ 中对应文件的 SHA-256 一致为准。备份间隔不保证零丢失。

恢复时用 root 在隔离环境执行 /usr/bin/python3 -IB /opt/lab-slurm/bin/lab_acct_archive.py extract 文件.enc 新文件.sql，再导入专用、无网络的新 MariaDB 空库。用 mariadb-check、作业表行数及最近完工记录验证。不得直接覆盖活库。

#### 传统单库手工切换（与 Galera 自动切换方案互斥）

1. 同版本 MariaDB 专用实例，独立 server_id。两端启用 log_bin、log_slave_updates、binlog_format=ROW、gtid_strict_mode=ON，设置日志保留和告警。配置变更前检查容量并验证异机备份。仅在计划窗口停止写入和重启服务。
2. 主机仅对备机专网地址开放数据库复制，使用最小权限复制账户、TLS 证书校验。用一致性全量备份和对应 GTID 初始化只读备机，设置 MASTER_USE_GTID=slave_pos。不得以无复制坐标的日常备份猜测起点。核对主从表和 GTID，重复验证两端 tools/accounting_standby.py inspect。
3. 预置备机 slurmdbd，保持集群名、认证、SlurmUser UID 一致。Slurm 的 DbdBackupHost 不会自行复制 MariaDB。采用单写、人工切换，先停止并禁止两端 slurmdbd 自动启动，暂停其他写入，阻止旧主重启后恢复写权限。旧主执行 python3 tools/accounting_standby.py fence --maintenance --confirm-host 本机数据库主机名，安全传递输出到备机。核对旧主不能写后才可在备机执行 promote --maintenance --confirm-host 备机数据库主机名 --source 刚生成的文件。工具只适用于可联系两端的计划切换，不可在网络分区时强行提升。
4. 更新 slurmdbd 的 StorageHost 和控制器的 AccountingStorageHost 使其指向唯一新主，按角色核验配置后只启动新写端。验证 sacct、sacctmgr、队列及积压补记，切换前失败就保持双端只读直至确认唯一写端。新主开始写入后，回切必须重新同步旧主作为从库，禁止直接回退旧库。

参考 [Slurm 记账](https://slurm.schedmd.com/accounting.html) 和 [MariaDB 复制](https://mariadb.com/docs/server/ha-and-performance/standard-replication)。

### v0.7.5 调度验收

- 两套控制器都需更新采样、推荐和选卡插件。按目标系统重新构建，先备后主，核对进程映射的插件 inode。计算节点不重启 slurmd 或 MPS。保留旧文件和版本策略，回滚时先切回旧插件，再恢复 Python 服务。
- 只在同卡 MPS 进程集合缩小后启用 30 秒复核。至少三个新样本，CPU 均值低于 70%、GPU 均值低于 75%、最近三点低于 90%。混跑、超分配、扩展到第 4 个作业均不走此路径。
- 控制器私有目录 /var/lib/lab-auto/efficiency.json 记录按运行实例去重的进度速率。至少两次可比记录且最大耗时不超过最小值的 1.25 倍，按独占基准折算新增吞吐。缺少进度记录时依次使用完工耗时及任务族，缺少可信匹配时回到常规准入。v0.8.1 高负载准入使用 15% 增益与 10% 最大降速的强匹配档，另须满足带宽和功率余量。评分 30 秒后过期。
- lending.json 按作业号和提交时间保存一次性截止点。借用仅限被现有分片阻塞的队首，有效窗口不滚动续期。若原占用者提前退出，借用者仍可执行到其硬时限，可能延后队首。卡数上限、重试、整卡及内存保护优先。
- 启用 MULTIPLE_SHARING_GRES_PJ 前须配套安装等宽选择插件。多卡共享请求按总分片记账，插件逐卡检查并一次性分配。Slurm 的原生跨卡分片并不自行保证均分。组重试记录的 units 为每卡片数。已有整卡不转换。回滚前先确认没有在排队、运行或处于重试保护的多卡分片请求。
- sharing-decisions.json 展示候选方案，实际启动以 lab-allocated 和 Slurm 记录为准。fill.<node> 的有效期 25 秒。控制器只在受保护多卡组有空卡、另一张卡的阻塞作业仍在运行、预测可信且未被时限截断时允许短作业回填。预测余量取 5 分钟和预计剩余时间的 20% 中的较大值，另扣 690 秒清理及重试时间。预测错误可延后整卡启动，不抢占。

## 2026-12-25 可靠性变更与配套升级

本节适用于本次源码构建。旧版本不会自动拥有以下保护。按整套变更做维护部署，不能单独热替换调度器或先启用消费新字段的提交端。

1. 在隔离集群演练。保存当前版本的配置、二进制、单元、启用状态和待处理作业实例。核实主备角色、状态同步、作业及步骤、跨机存储依赖、记账积压和各卡分配。维护时停止新派发，保留未完成作业、已有挂载和写入。不要因为有备控就断开存储。
2. 按目标 OS 从指定 Slurm 25.11.9 归档重建。全部节点配套更新 lab_drain、GPU 探针、显卡巡检、内存与磁盘采样、存储门禁、执行器及相关服务单元。按角色清单部署新恢复服务与定时器。先验证本机真实权限和历史目录清单，再启用 lab-orphan-recovery.timer。不要把普通磁盘巡检改为 root。
3. lab-elastic 写入独立内存健康样本。lab-storage-guard 只采集磁盘。lab-xid-drain.timer 成为自动排空和解除排空的唯一协调者。先确认三个生产者及 GPU 记录器正常。每台机器检查 /run/lab-xid-drain/health 仅暴露布尔值、节点和时间，采样进程可读，锁存文件不可被其修改。控制器收齐四机或站点全部节点的 guard 和 storage 后再继续。旧节点缺字段会被暂停新增派发。
4. GPU 重启或清单异常优先于磁盘和内存。保留人工维护原因，硬件排空需人工核验恢复。仅在 GPU 采样正常、三项磁盘为 ok 或 warn、RAM 样本不超过 15 秒并连续正常 60 秒时允许自动解除受管排空。磁盘样本限 120 秒，节点健康摘要限 75 秒。缺失或未知会暂停新增派发。信号锁存和状态传播有采样间隔，不能把一次健康读数当作断开许可。
5. 先备控后主控更新 select_cons_tres.so、派发快照、排队规划、仪表盘和审核程序。两端均核对进程映射和 /etc/slurm/lab-dispatch.mode 的属主、权限、精确内容 enforce。缺失、读失败、格式异常均暂停新派发。只有管理员显式写入 off 才停用自定义策略。禁止用 off 排障放行。
6. 两小时多卡分片预留按同一节点的设备位掩码和每卡片数记录，原生插件复核作业号、提交时间、卡数、请求总量与账号配额。组内不提供拆分短借。新提交默认输出根目录含作业号与提交实例后缀，重排同一签名作业沿用后缀。显式续训路径保持原样。最终身份下检查实际文件系统与目标节点，路由完成后再复核，失败时训练不启动。
7. 相同作业实例、节点、候选和原因在 60 秒内合并记录。变化和实际分配仍记录。placement.sqlite3 将分配和重试事件另存于 lifecycle，独立于 events 的上限，每表最多 150000 条，保留最多 30 天。变更表仍限 15000 条。每分钟分别采集关键事件和调度判断，各最多 3000 条。采样上限和 journal 轮转仍可能造成缺口。
8. 验收覆盖真实 UID、两种 cgroup、跨池路径、受管和人工排空、策略文件异常、同号重用及多卡联合等待。对照部署前后的未完成作业、实际 CUDA 进程、记账状态、主备快照及输出可读写性。若异常，保持暂停新派发，停用新恢复定时器，按原清单配套回退插件、服务和客户端。恢复原磁盘与 RAM 保护逻辑并核对旧策略开关，不能丢弃已锁存的故障、暂存日志或新目录。确认健康后逐步放行。

### v0.8.0 升级与核验

2026-12-25。本版涉及原生选卡插件、权限包装器、systemd 单元与发布代理，需要按站点渲染、编译并执行受审维护升级。先记录在跑作业的提交时间、启动时间、设备、stepd 与训练进程。确认所有在队代理作业使用加密 v2 载荷，旧版明文载荷须先自然结束。跨节点显式输出的新参数需要先部署执行端，再启用提交端。

- 先验证备控可用、复制新鲜、活动控制器唯一，确认没有正在进行的主备交接、发布或存储迁移。逐台比对原文件与审核的前一版本、备份并原子替换。优先更新计算节点与备控，最后重载主控，检查进程实际映射的插件及双控心跳。保留所有运行中的训练、MPS 服务及持有作业日志句柄的诊断进程。
- 计费采样使用数组展开后的实际作业号及启动时间。暂停状态沿用既有计费政策。手动 RAM 上限按 MiB 校验，健康主机上的受管 cgroup v2 任务解除额外的 memory.high 限速，保留 memory.max 硬限制。控制器不可用时短时保留经本机身份复核的扩容，停止新增借用，禁止根据过期队列终止作业。
- 迁移失败只清理能验证的未发布副本。隔离的旧源、无法确认归属的缓存和缺少目的文件的日志保留，核对作业实例、目标路径与文件身份后再人工处置。批量 ACL 修复须在维护时段进行，先预览，保留变更日志。
- 发布后核验节点探针、存储路径、计费缺项、调度和主备复制，逐项对比在跑任务。发生异常时先停止后续节点的更新，使用该节点的文件和策略备份恢复，核对服务和任务状态后继续。

### v0.8.1 维护更新

2026-12-25。所有同模式新增任务按 2～5 分钟 GPU 时间加权均值判断。低于 90% 走常规路径。90% 至低于 98% 时仅允许满足强匹配、带宽和功耗条件的 Auto MPS 组合增加至两项或三项。达到 98% 暂停新增。整机 CPU 仍须低于 80%，异模式上限 50%，整卡、重试、分片预留和其他保护继续生效。原生选卡与负载采样必须配套升级，按站点编译并核验主备插件映射。

本机未绑定账号经过目标身份核验后，不试建额外的共享日志目录，保留原始日志与工作目录。已绑定账号的共享存储检查、显式输出目录和最终启动复核不变。执行节点先安装 lab_output.py，再安装 lab-dispatch-exec.py。监测启动阶段标记，原失败任务不自动重新提交。

### v0.8.3 文档和 AI 规则同步

2026-12-26。各节点的 `/home/AGENTS.md` 与 `/install-ai-rule.sh` 下发同一份简版规则。服务器更新不会改写个人电脑的配置。需要更新旧规则时，在个人电脑上检查并重新运行集群提供的安装脚本。Claude Code 与 Codex 的集群规则位于独立标记之间。标记损坏时先核对原文件，避免覆盖其他说明。Gemini 与 Cursor 使用专用规则文件。

在主备分别核对 `/llms.txt` 的版本与 `/api/status` 中的 `platform_version`。在线指南不可用时，读取集群节点的 `/opt/lab-slurm/docs/AGENT_SLURM_GUIDE.md`。版本或状态不一致时先核实生效的规则，不从本地旧提示词推算门槛。此次更新不改变调度、计费或训练进程。

### v0.8.4 交接、恢复、调度与兼容性

2026-12-26。部署前按站点清单校验当前版本、可执行文件和手动管理项，保留原策略及逐项备份。按边缘、计算、备控、主控的顺序同步。先安装输入与日志公共模块、lab_ram 和 lab_drain，再安装调用方与提交入口。常驻显存守护改为只读合并最近帧与已有峰值，无需放宽服务权限。在显存无紧急压力、无进行中的回收时刷新守护进程，主备 Web 分别刷新。调度器原生接口、CPU 资源池和现有作业分配均不变。无需重启 slurmctld、slurmd 或 MPS。

- 计划交接支持计费器 WAL 源库。只读检查保持一致快照，SQLite 备份 API 导出独立副本，传输端仍拒绝携带旁文件的快照。接收端要求已停止双方计费写入并由 SQLite 排他切换。不可直接删除 WAL、覆盖更晚的账本或跳过容量检查。遇到读者未退出应保留原账本、排查后重试。验收需包含双向交接和回切后首笔计费。
- 恢复服务按作业及原因汇总 logs_review、logs_failed、caches_failed。目标缺失或身份不能确认时保留源，返回未完全恢复。核对提交与启动时间、UID 和 GID、原导出、目标 inode 和已有前缀，禁止按作业号直接拼接或丢弃。已确认同一 NFS 后端的空流也可跨设备号变化复核。
- 历史记账查询失败时按 12、24、48、60 秒退避，保留待核对实例，不阻断预留刷新和预借恢复。每轮显存回放只在同卡相同输入之间复用，逐作业复核不变。硬件隔离清单同时用于规划、派发和显存预借。
- 整卡请求满两小时且仍为有效计费队首时，按提交实例保存本控制器观察到的目标释放和后续分片启动。核对 UUID、全组释放、CPU、内存及重试预留。连续观察中断超过 35 秒或换主缺少本地证据时重新计数。两次后，在下一次可用时优先于普通分片预留，最多连续刷新 35 秒，随后恢复正常排序。原有原生预留文件仍以写入时间计算 35 秒有效期。观察 whole.json、选卡审计与实际分配，不回填历史次数。
- 查看代理日志、主备同步时效、队列与作业实例、运行进程、站点提交预检和 Web 版本。失败时停止后续节点，按本机备份恢复本次变更文件、版本与策略，重载受影响的守护或 Web。不要回退活动作业状态或账本。旧包没有完整输入类型时按现有记录逐项复查。

### v0.8.5 大账本计划交接

2026-12-26。v0.8.4 已兼容 WAL，但原有 128 MiB 数据库上限会拒绝较大的正常账本。新版本分块计算摘要、压缩、解压并校验落盘内容。数据库文件和逻辑页上限为 768 MiB，单个 SQLite 旁文件仍限 128 MiB，压缩账本限 96 MiB，最新摘要限 4 MiB。主备计划交接走专用 SSH，消息总长仍限 256 MiB。普通状态同步、计费保留期和 MariaDB 归档策略未变。

两个方向均在停止当前活动控制器前试打包计费快照，预留控制器归档和目录清单的最坏空间，同时计入实际会话、偏好与已隐藏通知。交接目录所在文件系统需预留超过 4 GiB 的可用空间。若超限，保留原数据库和 WAL，先排查账本增长、可用空间及传输预算。主备版本一致后仅在主控运行 lab-reboot-drain check 进行只读业务预检，不会执行排空、停机或角色切换。预检通过不等于断电演练或完整的切换验收。

### v0.8.6 物理卡复用

2026-12-28。按调度账号和节点内 GRES 槽位去重统计物理卡数。单机占用至少 3 张或全集群占用至少 4 张且合格空卡不足 2 张时，只允许在相应范围内复用本账号运行中的分片设备。不能用共享的调度进程 UID 认定同一账号。占用计数仍包括已分配的挂起、启动及收尾实例，它们单独不能提供复用资格。整卡、其他账号的设备、已借出禁止追加的设备及未确认的占用不会产生可复用额度。保留原先多卡作业在未触及门槛时一次跨过门槛的行为，达限时整组均须满足复用条件。

预留规划、回填候选和预借使用同一轮的槽位范围。主控原生选择器在调度锁内按实时分配再次计算，保留分片、内存、负载、同卡兼容性、重试、整卡保护与硬件隔离检查。页面显示 card_limit 时核对调度账号在各节点的具体分片与实时空卡数。仅有空闲显存或显示 Resources 无法确认能否启动。

必须从干净目录为各目标平台重编译 select_cons_tres.so，保留本站 CPU、GPU 和存储配置。更新计算节点文件后，依次刷新备控和主控，核验运行中插件映射与落盘 inode、现有作业、GPU 进程、网页等待原因及新分配。不要清空作业状态或以取消重提代替调度。回退时同时恢复旧插件、配套脚本和版本策略，重新核验主备。

### v0.8.7 运行可靠性与维护升级

2026-12-30。保留同账号共享卡复用、整卡等待 2 小时且确认两次错失、显存借用上限和现有预留策略。集群层面的两项独立改造见[控制器唯一写入和存储恢复方案](recovery-plan.md)。

**升级顺序和回退**

- 这是一次手动维护升级，涉及 Slurm 原生补丁和常驻服务。按目标发行版重新构建 25.11.9，核对动态库、符号、配置和已加载的二进制。验证站点映射后，按边缘机、计算机、备控、主控逐机更新。先装共用模块，再更新调用者。升级备控后确认旧主控发出的快照仍被接收，然后更新主控。不改变自动发布的暂停状态。
- 每机保留原内容、权限、发布策略和回退清单，切换前后核对主备角色、VIP、队列、实际 GPU 进程和步进程、cgroup 用时以及合法终态。不要以 PID 未变作为唯一依据。若失败则停止继续分发，恢复该机受管文件与匹配的服务版本，核对现有训练和最后一次同步。不要回写旧作业、计费库或共享文件。
- CPU 站点行可选字段 `cpu_topology` 需要完整填写。示例为 `{"sockets":20,"cores_per_socket":1,"threads_per_core":1,"reserved_tail":2,"allow_ecores":true}`。Slurm 登记 20 个硬件 CPU 并保留 18–19，提交、规划、额外借核和页面显示可调度的 18 核。只支持尾部连续保留、单线程核心。没有该字段时保留原硬件模型。
- 分类器用 `lab-failure-collector.socket` 和同名 service。首次切换先加载新单元和可执行文件，启动新套接字与服务，验证 `/run/lab-failure-collector/status.json` 的 PID、套接字、启动时摘要、心跳、在途数和已分类数量。旧版 lab-failure-labels 只接续已经持有的描述符，取消其下次开机激活，待在途清空再停旧服务。两代历史标签均按原时效读取。新版本运行 `python3 -IB /usr/local/libexec/lab-release-agent.py --runtime-status` 复核。常驻服务相关脚本变更需要有计划地切换对应的进程，自动更新器不会仅凭磁盘哈希宣布生效。
- 主备常规同步按完整 JSON 报文限制 96 MiB，压缩归档仍为 64 MiB。仅针对来自主机的备端复制请求放宽体积，其他内部接口和提交代理维持原限制。接收端按传输代次与摘要判断重复、冲突或回退。发送端单次等待 12 秒，记录 `/run/lab-ha-last-attempt.json`，失败不覆盖成功的 `/run/lab-ha-last-sync.json`。运维面板超过 45 秒无确认时提示。计划交接的 SSH 和 WAL 限额独立。
- 主控仅汇总 root 和 Slurm 服务账号对分区、节点、任务清单和控制状态的重复查询。相同来源 IP、协议与查询类型首条立即记，持续流量每分钟汇总。非服务用户、单作业查询、提交、修改、取消、重新排队和错误记录均保留。审计按最多 300 秒一批，批量过大再缩短，重叠 5 秒按 journal 游标去重，记录轮转造成的覆盖缺口。
- 本地计费以作业号、启动、账号和节点匹配实例，缺失的起止先记入 unresolved。取得后续原生证据后补齐未覆盖区间。无法证实的折扣、共享和 QoS 用量写为 unpriced，卡时统计不收费，单独展示待核价秒数。历史账单需先只读核对，不自动改写。原生 SlurmDBD 不受回补写入影响。
- 对到期的显存授权，先查原提交时间、原分片、已恢复分区和冷却状态。旧无时间戳标记仍须单独复核。对同卡同成员的重复到期提议退避，最多 300 秒。CPU Auto 扩容持续失败时退避 60–900 秒，线程集合变化时重新验证。归还和移位不继承扩容退避，不强改用户绑核。
- 运行态指标增加 `slurm_lab_queue_valid`、`slurm_lab_gpu_sample_valid` 和样本年龄。无效采样不发布旧忙卡和排队数字。队列诊断把原始余量、独占/不可用、预留和未占用量分列，实际许可仍由原生选卡器判断。
- MPS 终止清理对照 prolog 和原生请求中的启动时间与 SLUID、进程启动计数、cgroup 和当前客户端列表，分卡记录未见目标、查询失败与确认情况。旧作业缺少记录时仍核验进程和 cgroup，不推断出完整的作业代次。通用退出和用户取消分开记录，取消归因以已核实审计为准。事件数据库读取短暂繁忙限次重试，失败记录类型、错误码和上次成功时间。

**共享写入和磁盘预警**

1. `python3 tools/nfs_plan.py --site SITE --node NODE --input ORIGINAL --out CANDIDATE` 只生成候选。输入与输出放在仓库之外。核对服务端和全部共享根、存储池后，只把匹配的可写 NFS soft/softerr 改为 hard，保留 automount 和其余选项。先在隔离环境做写入、断连与恢复试验。hard 可能长期等待，必须同时保证后端可恢复。变更下次挂载配置与实际重新挂载分开验收。
2. 切换前核对设备、导出、活动句柄和待同步数据。备份 fstab，使用 `findmnt --verify --tab-file CANDIDATE` 和对应客户端实挂载复核。维护期间等依赖结束后再切换。失败时先保全已完成的写入，恢复旧配置，复核实际挂载和训练目录。禁止在线强制卸载。
3. NFS WRITE 和 COMMIT 按本机文件系统去重，重挂或计数回绕不视作新增错误。按增量排查写入时间和受影响作业。
4. `/var/lib/lab-orphan-recovery/status.json` 区分待复核日志、无当前绑定的保留缓存、实际读取或恢复失败及积压增长。待复核不自动删除原件。证据冲突、I/O 故障和身份不完整仍返回失败。仅在所有者、目标目录、文件身份和内容都核实后才能人工处理留存项。

### v0.8.8 自动挂载计数修正

2026-12-30。检查 /proc/self/mountstats 时，同一路径可能先有 autofs 记录，后有 NFS 记录。对照 mountinfo 中的路径、文件系统类型和源导出后，再按设备号去重。路径别名只取一份完整统计。采样不主动访问未挂载的池。

检查 /metrics 时，每个样本完整的节点应有 `slurm_lab_nfs_sample_valid` 为 1，并分别有 WRITE、COMMIT 两条 `slurm_lab_nfs_io_errors`。即使历史计数为零也要出现。若计数不全、无活动客户端或样本过期，显示不可用，管理员面板提示复核。累计历史错误与本轮新增分开判断。

从 v0.8.7 更新时先替换四机存储检查模块，等下一轮采样完成，再刷新备控和主控的 Web 服务。核对各机真实 NFS 设备数、终端与网页计数、主备确认和队列。此补丁不改变现有挂载或调度参数，也无需重载 Slurm。

### v0.8.9 磁盘分级与网页显示

2026-12-30。按节点配置的物理 GPU 数 N 计算系统盘 20/10/2 GB × N、数据盘 50/25/5 GB × N 的预警、严重警告和停派线。`/shared` 按 `f_bavail / f_blocks` 低于 10% / 5% / 1% 触发。以挂载总容量为分母，按原始字节严格比较。绝对值使用十进制 GB，页面另外展示 GiB 或 TiB。挂载缺失、容量无效和读数过期继续按不可核实处理。

- 监测器每 30 秒更新。磁盘的 `warn` 和 `critical` 不阻断调度，仅 `block` 触发磁盘排空。硬件、RAM、人工排空及其他准入条件独立生效。保留原有迁移水位与个人目录通知，不发送管理员告警邮件。
- 先更新读取等级的组件，再更新采样器。检查节点状态文件、主备 /api/status、/api/storage-alerts、首页、队列页和磁盘用量页。进度条按分级着色。多条提醒可展开，严重警告及停派默认展开且不受临时忽略影响。去重只比较同一节点上报的设备号，跨机只合并已知的共享入口。
- 仅刷新主备 Web。保持 NFS 挂载、Slurm 和训练进程不变。回退时恢复受管文件、发布策略及版本标记，并复核下一轮磁盘采样及健康状态。不能据单次容量快照手动解除其他排空。

### v0.8.10 网页提醒位置与容量判定

2026-12-30。容量预警只按当前可用空间判定，停止写入增长历史并移除提前预测。实测告警、监测过期与读取异常仍需显示。全页提醒统一位于导航栏与页面标题之间。节点排空、离线、队列异常、磁盘及本人提醒跨页显示。其他页面每 30 秒通过 /api/page-alerts 更新，操作反馈保留在发起操作的页面。主备检查时对照首页、队列、文档和告警接口，确认刷新后已恢复的提醒消失。作业状态和字段校验保留在对应条目旁。

### v0.8.11 作业活动、共享资源与 NFS 诊断

2027-01-01。升级前记录运行实例的作业号、提交和启动时间、节点、作业步、GPU 进程和挂载。核对主备、复制、服务及原生插件哈希。按计算节点、备用控制器、主控制器顺序滚动升级。保留运行作业和 MPS 服务。控制器切换后检查已加载插件的 inode、预留文件、CPU 和内存监测、账本、主备应答与页面。单机校验失败时停止后续更新，按本机备份恢复变更文件、插件、版本与发布策略，重新加载对应服务并验证原作业。

- 纯 CPU 作业由 broker 签发，省略 GPU GRES。保留授权、输入输出、CPU Auto、弹性内存准入、QoS 和 MAX_TRES 计费。启动器降权后核查设备隔离。只有调度账号、空 GRES 和完整 CPU 标记一致时才允许空 GPU 分配表。GPU 请求与进程无法对应时继续暂停共卡，既有作业保持原分配。四机升级完成后再启用新提交流程。
- 联合检测只读取现有进度上报和进程计数。按作业实例、cgroup、GPU 槽以及客户端 PID 和启动时钟关联。单一可核实客户端的主线程达到单核 80%、写入每秒不超过 1 KiB、显存超过 2 GiB 且相对起点变化不超过 64 MiB 时，连续观察 15 分钟。仍有未完成的进度上报且数值未推进时，提示本人复核。采样中断超过 45 秒、身份变化、写入活跃或进度恢复时清除本轮判断。30 分钟沿用已有订阅。该信号不触发取消、重排或资源回收。
- GPU 预留按数据时间和报告时间双重校验，最长 25 秒，最多容忍前偏 3 秒。保留整卡等待 2 小时且确认两次错失后加强保护的条件。CPU Auto 同一实例扩容因线程亲和性未跟随而回滚时，退避 60、120、240、480、900 秒，归还独立处理。原生选卡只合并同一秒重复的同类拒绝，保留不同原因、成功变化、累计略过数及 60 秒心跳。
- NFS 按挂载和设备区分 WRITE、COMMIT 超时及错误。首样本、挂载变化和计数回退建立新基线。每 30 秒采样，本地 `/var/lib/lab-storage-guard/nfs-history.json` 在发生变化时原子更新，保留近 24 小时最多 4096 轮异常。公开页面只显示节点和汇总值。检查 `slurm_lab_nfs_sample_valid`，对照 `slurm_lab_nfs_major_timeouts`、`slurm_lab_nfs_io_errors`、`slurm_lab_nfs_timeouts_24h`、`slurm_lab_nfs_errors_24h` 和 `slurm_lab_nfs_last_incident_seconds`。计数不完整时检查 mountinfo 和 mountstats。告警本身不会重挂或排空。
- 输出路由和共享存储拒绝启动时，核对 `launch:route` 或 `launch:storage` 中的固定错误码。路径解析、挂载、服务端、可用性探测、空间和访问权限分别报告。共享诊断不记录路径、命令或异常正文。保留旧记录的原始分类。
