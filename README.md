# LabSlurm

实验室有几台不同型号的 GPU 服务器。有人要独占一张卡跑训练，有人只需要几 GiB 显存做验证。以前开跑前，大家得逐台登录，看哪里有空卡，再确认那台机器能不能访问数据和环境。

LabSlurm 把这些检查放进了 Slurm 的提交流程。用户在共享目录里提交作业，调度器根据 GPU、主机内存和当前负载选择节点。排队原因、显存分配和个人用量可以在同一个网页上查看。

这个仓库提供 **Slurm 25.11.9** 的扩展、配置模板和离线构建工具。示例站点有四台机器，实际节点和挂载点由你自己的配置决定。

## 提交一次训练

在已经部署好 LabSlurm 的集群上，进入共享项目目录，先预览资源申请。

```bash
lab-submit --dry-run --vram 16 --type C -- python train.py
```

确认路径、运行环境和资源申请后，去掉 `--dry-run` 即可提交。`--vram 16` 表示申请 16 GiB 显存，包含你为 CUDA 上下文和训练峰值预留的空间。主机内存单独计算。

- **选卡与共享**　作业可以独占 GPU，也可以通过 NVIDIA MPS 与其他作业共享。选卡时还会检查 CPU、内存、显存和近期负载。
- **跨机运行**　提交前检查目标节点的账号绑定和目录权限。同一个人在不同机器上可以有不同的 UID。
- **查看结果**　网页展示队列、资源用量、磁盘空间和作业记录。用户可以订阅邮件提醒。
- **维护集群**　支持节点排空、磁盘保护和主备状态同步。磁盘空间不足时可以停止接收新作业，让正在运行的训练继续写入。

## 在本机试用配置生成器

在 Linux 上准备 Python 3.11.4 或更高版本。从仓库根目录运行以下命令即可检查示例配置并生成各节点的文件。这个过程不会安装服务或修改系统账号。

```bash
python3 -B tools/lab.py check
work=$(mktemp -d)
python3 -B tools/lab.py render --out "$work/stage"
ls "$work/stage"
```

先看生成的 `manifest.json`，里面列出了每台机器需要的文件、权限和软链接。各节点的目录可以直接对照阅读。`build-input/` 留在构建机上，存放编译原生程序和调度插件所需的源码。

## 换成自己的集群

把示例复制到仓库外，按实际情况填写节点、分区和挂载点。

```bash
install -d -m 700 "$HOME/.config/lab-slurm"
site="$HOME/.config/lab-slurm/site.json"
test -e "$site" || install -m 600 config/site.example.json "$site"
# 编辑站点文件后检查配置
python3 -B tools/lab.py check --site "$site"
```

真实配置会出现在生成的文件中。请将生成目录、密钥、账号绑定和作业记录保留在私有环境中。旧版站点文件可以通过 `tools/lab.py convert-site` 转换。

| 想了解什么 | 从哪里开始 |
| --- | --- |
| 如何添加节点、准备依赖和验证部署 | [部署说明](docs/operations.md) |
| 如何构建原生程序和 Slurm 插件 | [依赖与构建步骤](THIRD_PARTY_NOTICES.md) |
| 选卡、计费和提交逻辑 | [调度插件](slurm/cons_tres) · [策略](src/policy) · [命令](src/commands) |
| 网页、监控和主备同步 | [面板](src/dashboard) · [采样](src/telemetry) · [主备](src/ha) |
| 配置里有哪些文件和外部依赖 | [安装清单](config/layout.json) · [外部配置](config/external.json) |

## 测试

```bash
python3 -B tools/test.py
python3 -B tools/verify.py
```

测试使用合成数据。部分测试还需要 C/C++ 编译器、Node.js 和 ACL 工具，详见[测试说明](docs/review.md)。上线前请在隔离节点验证认证、记账、存储和 GPU 共享。离线构建关闭了部分 Slurm 功能，生产插件需要按目标控制器的 ABI 重新编译。

## 许可

独立自研部分采用 Apache-2.0。Slurm 补丁和相关组件适用 GPL-2.0-or-later 及相应上游条款，具体范围见 [LICENSE.md](LICENSE.md)。

## 怎么更新集群

日常开发可以直接推送到 GitHub。要让集群跟进某个版本时，再手动发布正式 Release。启用[局域网更新服务](docs/operations.md#由一台机器分发正式版本)后，一台服务器每 15 分钟检查一次 GitHub，其他服务器从共享目录获取签名包。涉及 Slurm 插件、系统配置等变更的版本需要安排维护。
