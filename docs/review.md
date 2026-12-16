# V0.4 测试说明

这里列出离线测试覆盖的功能和仍需在目标集群验证的部分。

| 范围 | 当前处理 | 验证依据 |
|---|---|---|
| 账号操作 | 集中校验身份、目标账号、绑定版本和并发写入。新建密码哈希通过标准输入交付，删除旧迁移入口。 | test_enrollment、test_links |
| 网页 | 统一校验表单、请求长度、来源和会话。普通浏览器使用 HttpOnly Cookie，禁用 Cookie 时仅限当前标签页保留会话。 | test_web_policy、test_web_session |
| 文件与磁盘 | 区分存储挂载点和用户根路径。扫描助手直接返回时间戳，避免二次查询。同一设备中不将其他账号目录算在当前账号名下。 | test_disk_walk |
| MPS | 无法确认共享模式或额度时，启动失败并说明原因。控制服务未确认退出时保留原套接字。 | test_mps_runtime、test_topology |
| 主备快照 | 主备共用打包逻辑，检查文件类型、完整性、数量、体积和版本。 | test_snapshot |
| 源码发布 | 比对允许清单与 Git 规则，排除外部状态、链接、凭据和构建产物。 | test_packaging、test_distribution |

## 复查

- `python3 -B tools/verify.py --lint` 检查清单、本地模块与服务依赖，要求 Pyflakes 和 Cppcheck。静态分析只覆盖所渲染的源文件，不能代替独立安全审计。
- `python3 -B tools/test.py` 使用隔离夹具。需要管理员权限的临时 ACL 测试在普通用户下自动跳过。
- `node tests/test_web_session.cjs` 使用 Playwright 和 Chromium 验证 Cookie 和无 Cookie 两条浏览器路径。需要提前安装测试依赖并设置 CHROMIUM_PATH。
- 当前仍依赖受信网络。登录使用实际系统账号，HTTP 传输不提供保密性。对外使用前需要部署可信 HTTPS、限制反向代理的来源和内部路由，复查会话 Cookie 策略。禁用 Cookie 的浏览器兼容路径依赖 JavaScript 可读的标签页存储。
- 真实驱动、设备编号、SUID 所有权、ACL、服务隔离、Slurm 故障切换、压力与并发行为应在隔离节点验收。磁盘扫描助手和调用者要配套升级。不要用离线测试结果推断线上不存在风险。
