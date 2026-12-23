# FLP 构建平台

一个基于 Flask 的轻量构建平台，用于给 [fmpm](https://codeberg.org/flmp/fmpm) 生态构建、暂存和上传 `.flp` 软件包。

平台把“构建机器”“源机器”“软件包定义”“构建记录”“源上传”统一管理起来：添加构建机器后，选择软件包并分配机器，平台会立刻通过 SSH 连接到机器的 `~/flpbuild`，创建临时目录，上传 `pkgbuilder.py` 和参数，在远端执行 PREPARE / BUILD，最后把生成的 `.flp` 拉回平台。

## 功能

- **单密码登录**：首次访问时设置密码（至少 8 位），不需要用户名；之后通过密码登录。密码使用 Werkzeug 哈希保存。
- **构建机器管理**：通过 SSH 执行命令，文件传输支持 SFTP 优先、失败自动回退到 SSH cat 管道（可配置 `auto` / `sftp` / `cat`）；支持密码或私钥认证，可配置 Python 最低版本、需要的 Python 模块和系统命令。每台构建机器可设置“最大同时构建数量”（最小 1，留空表示无上限）；达到上限后新构建保持“排队中”，按创建顺序等待前面的构建结束后自动启动。
- **源机器管理**：**只使用 SFTP，不执行任何远程命令**。需要手动配置远端目录、源名称和用于签名索引的 PGP 私钥。源机器列表可以点击“查看软件包”，通过 SFTP 读取各架构的 `Packages.xz` 并列出源上的软件包，也可以删除索引中的指定软件包并重新签名索引。
- **软件包定义**：配置名称、版本、架构、依赖、冲突、SOURCE、PREPARE、BUILD、`prevent_file`、`triggers` 触发器声明、`EXCLUDE` 打包排除列表、SRCDIR、DISTDIR，以及生命周期脚本和 `trigger` 触发器脚本。
- **全局 PKGMETA 设置**：导航栏“全局 PKGMETA”可以维护全局 `EXCLUDE` 规则和四组全局阶段命令（分别插入到 `PREPARE` 前、`PREPARE` 后、`BUILD` 前、`BUILD` 后）；创建构建时，全局 EXCLUDE 会与软件包自身的 `EXCLUDE` 合并，全局阶段命令会插入软件包对应命令序列中。
- **PKGMETA 导入/导出**：添加或编辑软件包时，可以上传 pkgbuilder 使用的 `PKGMETA` 自动填充表单；也可以把已有软件包定义下载为 `PKGMETA`，其中包含生命周期脚本、`trigger` 脚本、`prevent_file` 和 `TRIGGERS` 声明。解析时不会执行 Python 代码。详细格式见 [pkgmeta.md](pkgmeta.md)。
- **立即构建**：把定义分配给构建机器后，平台立即在远端执行：
  - 检查 `python3` 版本以及配置的模块/命令
  - 创建 `~/flpbuild/<包名>_<随机串>/`
  - 上传内置的 `pkgbuilder.py` 和 `spec.json`
  - 在远端执行构建
  - 成功后把 `.flp` 拉回平台
  - 默认删除远端临时目录；如果构建时勾选“构建完成后不删除产物”，则保留远端目录
- **构建记录与进度**：实时轮询构建状态、进度条和日志；完整构建日志可以下载为 `.log.gz`；记录可以手动删除，删除时同时清理平台产物和日志。
- **取消与重试**：运行中的构建可以取消（平台会通过 SSH 在远端临时目录创建 `CANCEL` 文件，`pkgbuilder.py` 轮询后终止当前进程组），已完成/失败/取消的构建可以重试。
- **源上传与 metadata 签名**：构建成功的 `.flp` 通过 SFTP 上传到源机器的 `源根目录/packages/<源名称>/<架构>/`，平台更新该架构的 `Packages.xz`，再更新源根目录的 `metadata`（架构列表和各 `Packages.xz` 的 SHA-256），并用源机器配置的 PGP 私钥签名 metadata。`Packages.xz` 本身不再单独签名。源机器上不需要运行任何程序。每台源机器同一时间最多运行 1 个上传任务，其余上传任务保持“排队中”，前一个任务结束后自动启动下一个。
- **30 天保留**：平台拉回的构建产物默认保留 30 天，过期后自动删除文件；构建记录保留并标记“产物已过期清理”。
- **离线界面**：页面和样式自包含，不加载外部 CDN。

## 快速开始

要求 Python 3.10+，以及 `python3-venv`。

```sh
cd flpbuild-platform
./run.sh
```

或者手动：

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python app.py
```

默认监听 `[::]:5000`，使用 **IPv4 + IPv6 双栈**（`IPV6_V6ONLY=0`），同时接受 IPv4 和 IPv6 连接。首次打开页面会跳转到“设置登录密码”。

监听地址可以通过 `FLPBUILD_HOST` 调整：

```sh
# 仅 IPv4 本机
FLPBUILD_HOST=127.0.0.1 python app.py
# 仅 IPv6 本机
FLPBUILD_HOST=::1 python app.py
# 仅 IPv4 所有网卡
FLPBUILD_HOST=0.0.0.0 python app.py
# 默认：IPv4 + IPv6 双栈所有网卡
FLPBUILD_HOST=:: python app.py
```

如果系统没有启用 IPv6，平台会自动回退到 IPv4 `0.0.0.0` 并在启动日志中提示。

## 使用流程

1. 首次访问，设置至少 8 位的登录密码。
2. 打开“机器”，添加一台**构建机器**。
   - 需要能 SSH 登录，远端有 `python3`。
   - 如果使用 `git+` 源码，远端还需要 `git`。
   - 负载优先使用 zstd 压缩：远端有 `zstd` 命令或 Python `zstandard` 模块时会生成 `data.tar.zst`；否则自动回退到 xz/bz2/gz。
   - `remote_dir` 默认 `~/flpbuild`。
   - 可填写 Python 最低版本、Python 模块（例如 `requests`）和系统命令（例如 `git`、`make`），每次构建前都会检查。
   - 可填写最大同时构建数量；留空表示无上限，填写时最小为 1。达到上限后新的构建会排队，构建完成时平台自动调度下一个排队任务。
   - 点击“测试连接 / 环境 / 传输检查”可以立即验证 SSH 执行、Python 环境和文件传输。
3. 添加一个**软件包定义**。
   - 可以直接上传 `PKGMETA` 自动填充表单，也可以手动填写。
   - 软件包详情页可以点击“下载 PKGMETA”，导出文件包含生命周期脚本、`trigger` 脚本、`prevent_file` 和 `TRIGGERS` 声明。
   - `SOURCE` 每行一个，支持 `git+URL`、`http(s)://...`、构建机器上的本地路径。下载的 tar/zip 会自动解压到 `SRCDIR`，解压后原始压缩包仍保留在 `SRCDIR` 中。
   - `PREPARE` 在工作目录执行，`BUILD` 在 `SRCDIR`（默认 `src`）执行。
   - 构建产物放入 `DISTDIR`（默认 `dist`），会被打包成 `data.tar.*`：优先使用 zstd（`data.tar.zst`），不可用时依次回退到 xz（`data.tar.xz`）、bz2（`data.tar.bz2`）、gz（`data.tar.gz`）。产物是 fmpm v1 `.flp`：根目录包含 `package.json`（`meta_version: 1`，使用 `architecture`/`dependencies`/`breaks`/`triggers` 字段）、`data.tar.*`、生命周期钩子、`trigger` 脚本和 `prevent_file`。
   - 可以填写 `prevent_file` 列表（每行一个路径），这些文件在 `fmpm remove` 时保留、在 `fmpm purge` 时删除，常用于配置文件。
   - 可以填写 `triggers` 列表（每行一个）：以 `/` 开头的是文件/目录触发器，其余是手动触发器。对应的处理逻辑写在 `trigger` 脚本中，脚本会收到命中的触发器名称作为参数；`triggers` 会写入 `.flp` 内 `package.json` 的 `triggers` 数组，`trigger` 脚本放在包根目录。
   - 可以填写 `EXCLUDE` 列表（每行一个相对 `DISTDIR` 的路径或 glob），命中的文件和目录不会被打进 `data.tar.*`。全局 PKGMETA 设置中的排除规则会与此列表合并。
   - 全局 PKGMETA 页面还可以配置四组全局命令，在创建构建时分别插入到 `PREPARE` 前、`PREPARE` 后、`BUILD` 前、`BUILD` 后。它们分别属于对应的 PREPARE/BUILD 阶段，共用该阶段的持久 shell，因此前面的 `export`、`cd` 会影响后续命令。
4. 在软件包详情页选择构建机器并点击“开始构建”。
   - 默认构建成功后删除构建机器上的临时目录。
   - 勾选“构建完成后不删除产物”可在构建机器上保留 `~/flpbuild/<包名>_<随机串>/`。
5. 在构建详情页查看进度和日志；可以下载完整构建日志（`.log.gz`），也可以取消、重试或删除记录。
6. 添加**源机器**：
   - 配置远端目录（默认 `~/flp-source`）、源名称（例如 `main`）和 PGP 私钥。
   - 源机器只通过 SFTP 访问；测试连接时也不会执行远程 shell 命令。
   - 在源机器列表点击“查看软件包”，可以查看该源上各架构索引里的包、索引/签名状态、文件是否存在以及索引外的 `.flp` 文件。点击软件包名称可以查看它在 `Packages.xz` 中对应的原始 JSON（格式化显示）。
   - 在“查看软件包”页面可以删除某个索引条目：平台会通过 SFTP 更新 `Packages.xz`、更新并用 PGP 私钥重新签名 `metadata`，并删除对应的 `.flp` 文件。如果该架构的最后一个软件包被删除，还会从 metadata 移除该架构并删除 `Packages.xz`。
   - 要新增或修改源上的软件包，不要直接编辑索引，而是从构建详情页上传新的 `.flp`；上传流程会合并索引并更新、签名 metadata。
7. 在构建详情页选择源机器上传。平台会：
   - 同一台源机器同一时间只执行一个上传任务，其他上传任务按创建顺序排队等待
   - 上传 `.flp` 到 `源根目录/packages/<源名称>/<架构>/`
   - 读取/合并 `Packages.xz`（保留同名其他版本）
   - 更新 `metadata` 中的架构列表和 `Packages.xz` 的 SHA-256
   - 用 PGP 私钥签名 metadata
   - 上传 `Packages.xz`，并删除旧的 `Packages.xz.sig`（如果存在）

## PREPARE / BUILD 的 shell 与内置变量

平台没有单独的“环境变量”输入框。需要在构建中设置环境变量的，可以直接在 PREPARE/BUILD 命令里用 `export`、`cd` 等 shell 操作。

**阶段隔离：**

- `PREPARE` 阶段的所有命令在同一个持久 shell 中执行，因此前一行 `export` 的变量、`cd` 的目录、`set` 选项等会对后续 PREPARE 命令行生效。
- `BUILD` 阶段会启动一个全新的 shell，不会继承 `PREPARE` 中设置的变量、环境或当前目录。
- 每个阶段的初始环境为：构建机器的 SSH 环境 + 平台内置变量。
- 内置变量由平台设置，优先级高于 SSH 环境中的同名变量。

**平台内置变量：**

| 变量 | 内容 |
| --- | --- |
| `BUILD_DIR` | 远端临时构建根目录，例如 `~/flpbuild/hello_ab12cd34` 的展开路径 |
| `SRC_DIR` | `BUILD_DIR/SRCDIR` |
| `DIST_DIR` | `BUILD_DIR/DISTDIR` |
| `PACKAGE_NAME` | 软件包名称 |
| `PACKAGE_VERSION` | 版本 |
| `PACKAGE_ARCH` | 架构 |

示例：

```sh
# PREPARE
export CFLAGS="-O2 -g"
export PREP_ONLY=1
cd "$SRC_DIR"

# BUILD
test -z "${PREP_ONLY:-}"   # PREPARE 中 export 的变量不会带到这里
mkdir -p "$DIST_DIR/usr/bin"
make
cp hello "$DIST_DIR/usr/bin/"
```

注意：构建 shell 是持久、非交互的，命令不应等待标准输入（例如无参数的 `read`），否则可能干扰后续命令的读取。

## PKGMETA 扩展字段

平台导出的 `PKGMETA` 除 pkgbuilder 常用字段外，还会包含以下平台扩展字段：

```text
PRE_INSTALL = "..."
POST_INSTALL = "..."
PRE_REMOVE = "..."
POST_REMOVE = "..."
PRE_PURGE = "..."
POST_PURGE = "..."
PRE_UPGRADE = "..."
POST_UPGRADE = "..."
PREVENT_FILE = ["/etc/pkg/a.conf", "/etc/pkg/b.conf"]
```

把该 `PKGMETA` 再上传到平台的“从 PKGMETA 填充”时，生命周期脚本和 `prevent_file` 列表也会被解析并填回表单。官方 pkgbuilder 会忽略这些额外变量，因此不会破坏其 `PKGMETA` 解析。

## 目录结构

```text
flpbuild-platform/
├── app.py                 # Flask 路由、登录、表单处理
├── builder_worker.py      # 构建、取消、源上传后台线程
├── config.py              # 路径与环境变量
├── crypto.py              # 凭据加密（Fernet）
├── db.py                  # SQLite 数据访问与迁移
├── ssh_utils.py           # SSH/SFTP、环境检查
├── source_repo.py         # Packages.xz 条目、压缩和 PGP 签名
├── source_metadata.py     # 源根目录 metadata 的读取、生成和签名
├── source_view.py         # 通过 SFTP 读取源上的 Packages.xz
├── source_ops.py          # 通过 SFTP 删除源软件包并更新签名 metadata
├── transfer.py            # 构建机器文件传输（SFTP / SSH cat 管道）
├── retention.py           # 30 天产物清理
├── remote/pkgbuilder.py   # 由平台上传到构建机器执行的构建脚本
├── templates/             # 页面模板
├── static/style.css       # 样式
├── instance/              # 运行时数据库、密钥、产物、日志（git 忽略）
└── tests/                 # 测试
```

运行时数据默认位于 `instance/`：

- `instance/platform.db`：SQLite 数据库
- `instance/artifacts/<build_id>/`：拉回的 `.flp`
- `instance/logs/build_<id>.log`：构建日志
- `instance/flask_secret.key`、`instance/fernet.key`：会话密钥和凭据加密密钥

## 配置项

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `FLPBUILD_HOST` | `::` | 监听地址；`::` 为 IPv4/IPv6 双栈，`0.0.0.0` 为仅 IPv4 |
| `FLPBUILD_PORT` | `5000` | 监听端口 |
| `FLPBUILD_DEBUG` | 未设置 | 设为 `1` 开启 Flask debug |
| `FLPBUILD_INSTANCE` | `./instance` | 运行时实例目录 |
| `FLPBUILD_RETENTION_DAYS` | `30` | 平台侧构建产物保留天数 |
| `FLPBUILD_TIMEZONE` | `Asia/Shanghai` | 页面时间显示时区 |
| `FLPBUILD_COMMAND_TIMEOUT` | `3600` | 远端单条构建命令超时秒数 |

## 构建环境依赖检查

构建机器可以配置：

- `python_min_version`：最低 Python 版本，默认 `3.10`
- `python_modules`：需要的 Python 模块，逗号或换行分隔，例如 `requests,tqdm`
- `system_commands`：需要的系统命令，逗号或换行分隔，例如 `git,make`

平台会在以下时机检查：

- 点击“测试连接 / 环境检查”
- 每次构建开始前（失败则构建直接失败，日志中会记录缺失项）

平台每次构建都会上传随项目附带的 [`remote/pkgbuilder.py`](remote/pkgbuilder.py)（只依赖 Python 标准库），不要求构建机器预装 pkgbuilder。

## 源格式与 metadata

源根目录结构：

```text
源根目录/
├── metadata
└── packages/
    └── <源名称>/
        ├── x86_64/
        │   ├── Packages.xz
        │   └── <包名>_<版本>.flp
        └── i386/
            └── Packages.xz
```

`metadata` 位于 `packages/` 同级，内容为一段 JSON 加上尾部的 PGP ASCII-armored 签名：

```json
{"repos":{"main":["x86_64"],"<源名称>":["<架构>"]},"sha256s":{"packages/<源名称>/<架构>/Packages.xz":"<sha256>"}}
```

平台写入时会使用规范化 JSON（`sort_keys`、紧凑分隔符），对这段 JSON 的字节做 PGP 签名，然后把签名附在文件尾部。`repos` 记录每个源名称对应的架构列表，`sha256s` 记录压缩后的 `Packages.xz` 文件内容的 SHA-256；保留未来添加其他文件条目的能力。

行为：

- 如果源根目录还没有 `metadata`，在源机器测试、上传或删除时会自动创建；已有 `Packages.xz` 会被扫描并写入 metadata。
- 上传新架构的软件包时，自动把架构加入 `repos[源名称]`。
- 每次上传或删除后，更新对应 `Packages.xz` 的 SHA-256，并重新签名 metadata。
- 删除某个架构的最后一个软件包时，从 `repos[源名称]` 移除该架构和对应 SHA-256，并删除该架构的 `Packages.xz`；如果该源名称已经没有架构，同时从 `repos` 中删除该源名称键。
- `Packages.xz` 不再生成/更新 `Packages.xz.sig`；如果旧签名文件存在，更新时会删除。
- 旧的 `{"architectures":[...]}` metadata 在读取时会迁移为 `repos` 结构，并在下一次上传/删除时按新结构写回。

## 构建机器文件传输方式

构建机器可以配置三种文件传输方式：

| 模式 | 行为 |
| --- | --- |
| `auto`（默认） | 优先使用 SFTP；如果 SFTP 子系统不可用或传输失败，自动回退到 SSH cat 管道 |
| `sftp` | 只使用 SFTP，失败时不回退 |
| `cat` | 只使用 SSH cat 管道，不尝试 SFTP |

cat 管道不依赖 SFTP 子系统，只需要构建机器允许 SSH 执行命令且远端有 `cat`。上传时执行 `cat > 文件`，下载时执行 `cat < 文件`，文件内容通过 SSH 通道的 stdin/stdout 以二进制方式传输。

这对 Dropbear 构建机器很有用：Dropbear 通常支持 SSH exec 和可选的 SCP，但 SFTP 需要额外的外部 `sftp-server`。如果 Dropbear 没有启用 SFTP，可以把构建机器设置为 `auto` 或 `cat`。

注意：

- **源机器仍然只使用 SFTP**，不支持 cat 管道；源机器不能运行任何远程程序。
- 构建机器的“测试连接 / 环境 / 传输检查”会实际上传并下载一个小的二进制测试文件，验证当前传输方式是否可用。
- cat 管道不保留文件权限和时间戳，也不支持 SFTP 的文件列表等操作；对构建所需的 `spec.json`、`pkgbuilder.py` 和 `.flp` 足够。

## 安全说明

- 平台只有单密码登录，没有用户名、多用户或权限隔离；首次访问会要求设置密码。
- 密码使用 Werkzeug 哈希存入 SQLite。
- 机器密码、SSH 私钥、PGP 私钥和口令使用本机 `instance/fernet.key` 对称加密后存入 SQLite；持有服务器文件权限的人仍然可以解密。
- SSH 主机密钥使用 `AutoAddPolicy`，不校验 known_hosts。
- 软件包定义里的 PREPARE/BUILD 命令会在构建机器上以该 SSH 用户身份直接执行。
- 源机器只通过 SFTP 上传文件，平台使用本地 PGP 私钥签名 metadata；但源机器上的文件仍可被拥有 SFTP 权限的人修改。
- 默认监听 `::`（所有网卡、双栈）。如果只希望本机访问，请设置 `FLPBUILD_HOST=127.0.0.1` 或 `FLPBUILD_HOST=::1`；平台仍建议放在受信任的内网或带认证的反向代理后，不要直接暴露到公网。

## 测试

```sh
. .venv/bin/activate
python -m unittest discover -s tests -v
```

测试覆盖：登录/首次设置密码、表单校验、PKGMETA 解析/下载、`prevent_file`、`EXCLUDE` 全局设置与打包排除、四组全局阶段命令合并、构建并发上限与排队、源上传单机排队、data 负载 zstd → xz → bz2 → gz 压缩回退、源软件包查看、原始 JSON 查看与删除、metadata 生成/签名/架构维护、数据库读写、构建规格生成、阶段隔离与内置变量、完整日志 gzip 下载、取消/重试/删除、环境检查字段、`Packages.xz` 条目与 PGP 签名、pkgbuilder 本地打包和取消标记等。

## 当前限制

- 构建和源上传任务由平台进程内的线程执行；平台重启时正在运行的任务会被标记为失败，不会自动恢复；仍在排队的构建和源上传任务会在平台启动后继续调度。
- 当前 fmpm 解压器支持 zstd、gzip 和 xz，尚未实现 bzip2。平台按 zstd → xz → bz2 → gz 回退；只有在 zstd 和 xz 都不可用时才会生成 `data.tar.bz2`，这种负载需要支持 bzip2 的 fmpm 版本才能安装。
- 没有管理员重置密码页面；忘记密码需要手动修改/删除数据库中的 `password_hash` 设置。
- 源上传的索引合并假设 `Packages.xz` 合法且可由当前平台读取；索引损坏时上传会失败以保护现有源。
- 已选择保留在构建机器上的产物，删除构建记录时不会自动清理远端目录。
- 没有构建日志分页/搜索；日志保存在 `instance/logs/`。
- `PKGMETA` 导入只解析字面量赋值（字符串、列表、字典等）；如果 `PKGMETA` 中使用了函数调用、变量拼接、导入等动态写法，这些字段不会被解析，需要手动填写。
- PREPARE/BUILD 是持久、非交互 shell；命令不应读取标准输入。
