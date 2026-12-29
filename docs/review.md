# 测试与代码审查说明

本文档汇总 LabSlurm 的离线测试覆盖矩阵、本地验证命令，以及上线前必须在隔离真实集群完成的安全与运行态验收边界。

---

## 离线测试覆盖矩阵

| 验证范围 | 核心测试内容与实现边界 | 对应测试模块 |
| --- | --- | --- |
| 账号注册与跨机绑定 | 集中校验登录身份、目标账号、绑定版本与并发锁写入；新建密码口令哈希通过标准输入（stdin）安全传递，移除旧迁移入口 | [`test_enrollment.py`](../tests/test_enrollment.py)、[`test_links.py`](../tests/test_links.py) |
| Web 安全策略、会话与隐藏运维台 | 统一校验表单字段、请求体长度、Same-Site Origin/Referer 来源与 CSRF；校验隐藏入口 `/admin` 的管理员会话门禁、主导航隐藏性、系统占位保护与审计落盘 | [`test_web_policy.py`](../tests/test_web_policy.py)、[`test_web_session.cjs`](../tests/test_web_session.cjs)、[`test_audit_fixes.py`](../tests/test_audit_fixes.py) |
| 文件权限、MPS ACL 与孤儿清理 | 严格区分数据挂载点与用户根路径；校验 POSIX ACL 边界、MPS 禁止转发个人令牌，非 MPS 显式授权、大目录动态赋权、现代模型数据后缀识别、`SIGTERM` 增量刷盘及尾部恢复及非活跃孤儿暂存/缓存降权回收 | [`test_bound_access.py`](../tests/test_bound_access.py)、[`test_disk_walk.py`](../tests/test_disk_walk.py)、[`test_input_check.py`](../tests/test_input_check.py)、[`test_output_check.py`](../tests/test_output_check.py)、[`test_log_cache.py`](../tests/test_log_cache.py)、[`test_resilience.py`](../tests/test_resilience.py)、[`test_audit_fixes.py`](../tests/test_audit_fixes.py) |
| MPS 运行时、多卡与异构拓扑 | 验证精确系统级 Slurm cgroup 校验与原子初始化、4–32 节点扩展、`1..16` 卡 / `8..192 GiB` 显存 / `256` 核异构规格、`--gpus 2..16` 单机多卡整卡计划及 `lab-shell` Fernet 双向认证 PTY 帧传输 | [`test_mps_runtime.py`](../tests/test_mps_runtime.py)、[`test_topology.py`](../tests/test_topology.py)、[`test_plan.py`](../tests/test_plan.py)、[`test_whole_gpu.py`](../tests/test_whole_gpu.py)、[`test_audit_fixes.py`](../tests/test_audit_fixes.py) |
| 排队诊断、弹性保护、借用与计费 | 验证多步/多任务 cgroup 自动 CPU 借核/归还、冷启动自动内存 `16 GiB` 保护评分、卡槽位 `slot` 归因与优雅信号显存借用回收、`slurmdbd` 离线 `lab` 账户降级、30 天排队令牌及 `1–9999` 循环作业号消歧 | [`test_cpu_auto.py`](../tests/test_cpu_auto.py)、[`test_vram_loan.py`](../tests/test_vram_loan.py)、[`test_update.py`](../tests/test_update.py)、[`test_wait_reasons.py`](../tests/test_wait_reasons.py)、[`test_queue_view.py`](../tests/test_queue_view.py)、[`test_retry_view.py`](../tests/test_retry_view.py)、[`test_direct_warning.py`](../tests/test_direct_warning.py)、[`test_mixed.py`](../tests/test_mixed.py)、[`test_release.py`](../tests/test_release.py)、[`test_audit_fixes.py`](../tests/test_audit_fixes.py) |
| 主备 HA 快照、存储均衡与 LAN 更新 | 主备控制器共用状态打包、v2 存储池均衡器主备统一渲染与定时器校验；测试 GitHub Release 策略校验、分叉合并基线迁移、Ed25519 验签与故障回滚 | [`test_snapshot.py`](../tests/test_snapshot.py)、[`test_release_agent.py`](../tests/test_release_agent.py)、[`test_audit_fixes.py`](../tests/test_audit_fixes.py) |
| 邮件路由、打包与安全边界 | 校验个人邮件事件路由、允许清单与 `.gitignore` 一致性、文档截图白名单隔离（排除出纯源码归档），过滤外部运行态、硬链/软链、凭据与私有路径 | [`test_mail_routes.py`](../tests/test_mail_routes.py)、[`test_packaging.py`](../tests/test_packaging.py)、[`test_distribution.py`](../tests/test_distribution.py) |

---

## 本地验证命令

在仓库根目录依次执行以下离线检查命令：

```bash
# 1. 校验示例拓扑与全角色文件渲染清单
python3 -B tools/lab.py check

# 2. 在隔离临时渲染目录运行 Python 单元测试套件
python3 -B tools/test.py

# 3. 校验源码白名单、Python 模块依赖与 systemd 服务单元引用
python3 -B tools/verify.py

# 4. 启用静态分析（需预先安装 Pyflakes 与 Cppcheck）
python3 -B tools/verify.py --lint

# 5. 验证纯源码打包输出（确认不含私有文件与 .png 截图）
out=$(mktemp -d)
python3 -B tools/package.py --out "$out/labslurm-src.tar.gz"
```

### 浏览器会话端到端验证

验证 Cookie 与无 Cookie 两条浏览器登录路径（需预先安装 Node.js Playwright 测试依赖并指定 Chromium 路径）：

```bash
CHROMIUM_PATH=/usr/bin/google-chrome node tests/test_web_session.cjs
```

> [!NOTE]
> `tools/test.py` 使用完全隔离的临时夹具；在普通非特权用户下运行时，涉及真实 POSIX ACL 授权的临时测试会自动按预期跳过。`tools/verify.py --lint` 仅静态覆盖当前渲染出的 Python 与原生源码，不能替代独立的安全代码审计。

---

## 安全与生产验收边界

- **受信局域网与传输安全**：当前 Web 面板假设运行在受信实验室内网，用户认证直接对接节点系统账号，原生 HTTP 服务不提供传输层加密（`lab-shell` 局域网 PTY 桥接使用一次性 Fernet 票据独立加密认证）。如需将 Web 面板跨网段或公网暴露，部署前**必须**前置可信 HTTPS 反向代理、限制代理源地址与内部管理路由，并独立复核会话 Cookie 策略（注意无 Cookie 浏览器兼容路径依赖页面脚本可读的标签页存储）。
- **不可由离线测试替代的实机项**：真实 NVIDIA 驱动与 NVML 行为、物理 GPU 设备序号映射、SUID 包装器属主与权限位、共享存储 ACL、systemd 服务沙盒隔离、Slurm 主备故障切换以及高并发压测，均必须在与生产隔离的测试集群上完成验收；升级 `lab-disk-walk` 时需与调用侧同步升级。切勿仅凭离线单元测试结果推断生产环境无运行风险。

## v0.8.7 的独立回归

运行 `python3 -B tools/test.py --isolated --shuffle 8730` 逐模块启动独立解释器。运行 `python3 -B tools/test.py --shuffle 1230` 在共享进程下改变加载顺序。可以在命令末尾指定模块名。测试只在临时沙箱改写别名配置路径，不依赖生产账号。

新增的 test_incident_fixes、test_accounting_gaps、test_runtime_fixes、test_storage_integrity 和 test_service_fixes 覆盖受管占位、主机内存、缺样补齐、进程代次、预借恢复、磁盘与 NFS、审计分批、CPU 回退和主备报文。真实故障演练边界见[恢复方案](recovery-plan.md)。
