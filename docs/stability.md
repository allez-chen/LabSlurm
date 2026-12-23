# LabSlurm 稳定性改动（离线候选）

基线 7844847。以下步骤供维护窗口使用。不要对已有作业的服务器直接加载启动依赖、测试 CUDA 或切换数据库。

## GPU 记录和排空

四机由拓扑渲染各自的卡数。先启动 lab-gpu-recorder.service，核对 /run/lab-gpu-recorder/latest 的卡数、时间、UUID 和 PCI 地址，再启用 lab-xid-drain.timer。每约 5 秒做一次独立 NVML 命令行采样，记录显存用量、利用率、温度、时钟、功耗、限制、风扇、PCIe 速率与宽度以及可读的设备和上游 AER 计数。未暴露的计数不能当作零故障。没有命令行、用户文件或训练内容。

连续三次卡数不符、重复标识或查询失败，或开机已过 120 秒而样本持续缺失至少 30 秒或最新样本超过 30 秒，下次巡检锁存异常。驱动明确要求重启的 Xid 154 独立检测。保留原有排空原因，不杀作业，不自动重启。即使 scontrol 暂时失败，也会再尝试。故障标记在本次启动中保留。手工 RESUME 不能代替故障处理。若确认误报且需原地解除，先暂停巡检、核查所有卡和当前排空原因，仅清理本次误报对应的 inventory 标记；绝不清除真实重启要求，重启巡检并确认稳定后再由管理员决定。

SQLite 记录位于 /var/lib/lab-gpu-recorder/gpu.sqlite，仅 root 可读。保留最近 360 个样本和最多 12 个事件的前 900 秒、后 120 秒样本。同一次开机的同类故障只存首个窗口。使用 SQLite 在线备份或只读查询，不能只复制 WAL 模式中的主文件。时间戳为 Unix 秒。普通记录与事件都保存在节点本地，不保证硬盘物理损坏后的恢复。

## 计算节点启动检查

在各目标系统用兼容的 CUDA 工具链构建 src/native/lab-gpu-burn.cu。例如 CUDA 12.8 及以上支持本例所需的 sm_120。核对目标驱动支持的运行时，优先在相同发行版构建。

    nvcc -O2 -std=c++17 -gencode arch=compute_86,code=sm_86 -gencode arch=compute_89,code=sm_89 -gencode arch=compute_120,code=sm_120 src/native/lab-gpu-burn.cu -o lab-gpu-burn

原子安装到 /opt/lab-slurm/libexec/lab-gpu-burn，root:root 0755。先排空，并确保重启后仍保留 DRAIN。维护时才将 /opt/lab-slurm/etc/lab-gpu-boot.conf 作为 /etc/systemd/system/slurmd.service.d/40-lab-gpu-boot.conf 安装，检查 systemd-analyze verify 和服务顺序后冷启动。不要直接重启活动节点的 slurmd。检查服务在 slurmd 之前运行，控制器、数据库和 NFS 不应依赖此服务。

开机 10 分钟内才能发起首次检查；同一启动通过后不重复跑。已有 slurmstepd 或 CUDA 计算客户端时拒绝施压。逐卡 32 MiB，约 3 秒整数运算，前后完整读回校验。核对 UUID、PCI、温度和内核日志。失败阻止 slurmd 启动，不会自动恢复调度。检查 journalctl -b -u lab-gpu-boot，核对已知 UUID、预期卡数、MPS、共享目录和主备再决定放行。短测不覆盖同时满载、全部显存或毫秒级供电瞬态。回滚时保持排空，只撤销该 drop-in，执行 daemon-reload，并恢复原版本配套文件。

## 存储

检查已声明的共享目录、输出、输入、脚本和可识别的参数路径。候选预检核对节点状态，实际提交、ACL 转发和新作业启动前还检查 NFSv4 RPC NULL。对 GPU 故障排空、明确的重启排空和节点不可达均拒绝新增依赖。普通维护 DRAIN 不自动触发主控交接。未声明的运行时访问、软链接、子进程内部生成的路径、已打开的文件不能仅靠这层保护覆盖。旧排队作业只有从旧签名中可识别的依赖能复核。启动复核失败会退出，不能保证继续排队。RPC 通过只证明服务能响应，不能证明每个挂载都可写。维护时仍需核查跨机引用，避免直接 reboot。

## 记账自动切换（独立维护项）

与原有单库手工 GTID 切换互斥。使用专用 MariaDB Galera 双数据节点加第三机 garbd，保持一个活动 slurmdbd 写入端；两个控制器分别运行本地 HAProxy，优先主库。禁止忽略仲裁或用失联作为强制提升条件。不要把当前单机库直接指向空集群。

1. 在本机执行 python3 -B tools/galera_bundle.py --site SITE --out NEW_DIRECTORY。输出为独立配置，普通更新不会加载。按角色检查主机短名、地址、端口和解析。两个节点的 MariaDB、Galera、mariabackup 版本须兼容。部署 HAProxy 2.8 或已验证支持 external-check 的版本。仲裁进程用专用 garb 账号，禁止同时启用系统自带的第二个仲裁实例。
2. 先完成异机加密备份与隔离恢复。核查全部记账表为 InnoDB、主键、行数、用户权限、自增列及字符集。用相同版本的 slurmdbd 在隔离副本测试初始建表、升级 DDL、记账并发、事务重试和清理。保持其他库不受影响。确认无新增作业、停止写入、排空记账积压，备份单库、Slurm 状态与配置，才可执行正式切换。
3. 两个库分别合并 galera.cnf，仲裁端使用 garbd.cfg。路径 /etc/lab-accounting/，证书使用独立 CA，按角色提供 galera.pem/key、db.pem/key、probe.pem/key 和 dbd.pem/key。数据库证书 SAN 包含本机地址和回环代理地址。按服务账号授予必要只读权限，密钥、probe.cnf 和 SST 凭据不得对其他用户开放。按发行版设置 AppArmor 和专用 wsrep_sst_auth。将 probe.cnf.example 复制成 probe.cnf，给 lab_probe 授予 slurm_acct_db.cluster_table 的 SELECT，限定来源并要求匹配客户端证书。Slurm 账号使用独立凭据及证书。禁止复用生产密码作为测试数据。防火墙限制数据库 3306 仅控制端可达，4567 仅集群成员，4568 和 4444 仅数据节点。
4. 仅首次建立新集群时，在已确认唯一权威数据源上单次引导；按恢复验证方案导入，启动另一数据节点和仲裁。确认两个节点 cluster UUID 相同、Primary、Synced、cluster_size=3，验证 SST/IST 实际可用。全停机时需按最后提交位置人工恢复，不自动引导。
5. 两控制器部署 haproxy.cfg 和可执行 galera_check.py 至 /etc/lab-accounting。使用独立 lab-db-route.service，合并 slurmdbd-ha.conf 到 slurmdbd.service.d。启用前检查 haproxy -c、TLS、HAProxy 日志和真实 SQL 读写。健康检查要求多数成员、状态同步、可写和正确的集群名。主库失效后代理关闭失效会话，新连接转向备库。会话内未提交的事务不能自动平移。两端 slurmdbd.conf.merge 和全节点 slurm.conf.merge 按键替换，保留原有认证、数据库和其他参数。先确认代理已完成健康检查，再依次启动主备记账守护进程，核验单写和主备调度器。
6. 在实验环境验证断主、失去多数票、重连、补记、去重、重新加入和全停机恢复。两数据节点同时丢失或只剩单节点时不得强行引导。主库重新可用后新连接可能回到主库。恢复旧配置前必须停止写入、核对最新位置并同步新增数据，禁止直接覆盖活动数据库。继续保留独立备份。
7. 独立演练使用支持用户命名空间的 Linux。将 mariadb-server、mariadb-server-core、mariadb-client-core、galera-4、galera-arbitrator-4、haproxy 及其依赖用 dpkg-deb -x 提取到临时目录 TREE，系统提供 openssl、rsync、ip、ss。普通用户执行下列命令。只在独立回环网络下创建合成表，演练用同源冷拷贝和 rsync，未测试生产 SST。不要用生产数据目录。

    unshare --map-user=$(id -u) --map-group=$(id -g) --net --keep-caps python3 -B tools/galera_drill.py TREE

参考 https://mariadb.com/docs/galera-cluster/galera-architecture/galera-cluster-deployment-variants/ 和 https://slurm.schedmd.com/accounting.html 。
