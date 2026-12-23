# `recipe.toml` 设计说明与 FMPM v2 兼容对接指南

这份文档是写给 `tzdtwsj/fmpm` 和 `tzdtwsj/flpbuild-platform` 作者的快速对接说明：把 `recipe.toml` 的每一个段、每一个字段、和旧版 `PKGMETA` 的对应关系，以及它最终产出的 `.flp` v2 包和静态仓库格式一次讲清楚。

---

## 1. 一句话理解 `recipe.toml`

`recipe.toml` 就是 **v1 `PKGMETA` 的纯声明式 TOML 版**：
- 用标准 TOML 替代 Python 语法（解析器无需 `exec` 或写手搓 Python 赋值解析器，不存在执行任意代码的风险）。
- 把原来混在一起的 `BUILD` 拆成 `prepare` / `configure` / `compile` / `check` / `install` 五个阶段，并自带 5 种常见构建系统预设。
- 原生支持 **multilib 多架构覆盖**（`[arch.<arch>]`）和 **拆包**（`[split.<name>]`）。
- 打包时固定只写 `$PKGDIR`（相当于 v1 的 `$DIST_DIR`），不直接碰宿主机 `/`。

---

## 2. 和旧版 `PKGMETA` 逐项对照

| 旧 `PKGMETA` | 新 `recipe.toml` | 变化与说明 |
| --- | --- | --- |
| `NAME` | `[package].name` | 必填；禁止空格、制表符、`/`、`:` |
| `VERSION` | `[package].version` | 必填 |
| — | `[package].release` | 新增：同版本重新打包的修订号，默认 `1` |
| `ARCH` | `[package].arch` | 可选，省略时默认宿主机架构（`x86_64` / `i386` / `aarch64`） |
| `DESCRIPTION` | `[package].description` | 可选 |
| `HOMEPAGE` | `[package].homepage` | 可选 |
| `LICENSE`（字符串） | `[package].licenses`（数组） | 支持多许可证，旧值按 `,` 拆分 |
| `BUILDER` | `[package].builder` | 可选 |
| `DEPEND`（dict） | `[depends].run`（数组） | 运行时依赖，元素为 `"glibc>=2.41"` 这种字符串 |
| `BREAK`（dict） | `[depends].conflicts`（数组） | 冲突约束，语法同上 |
| `SOURCE`（list） | `[[sources]]`（对象数组） | 每个源可带 `sha256`、`ref`、`filename`、`no_extract`、`skip_verify` |
| `PREPARE`（list） | `[build].prepare`（多行字符串） | 用 `\n` 拼接的 shell 脚本 |
| `BUILD`（list） | `[build].compile`（多行字符串） | 推荐拆成 `configure` / `compile` / `install` |
| `prevent_file` | `[package].backup` | 升级时保护的用户配置文件路径列表 |
| `post_install` 等钩子 | `post_commit` | v2 精简为事务提交后的 `post_commit`（常用系统动作改由声明式 `triggers/*.toml` 统一触发） |

---

## 3. 最简 `recipe.toml` 示例（5 秒看懂）

一个普通 autotools 库只要写这么点就够了：

```toml
[package]
name = "zlib"
version = "1.3.2"
release = 1
description = "Compression library implementing the deflate method"
homepage = "https://zlib.net"
licenses = ["Zlib"]

[[sources]]
url = "https://zlib.net/zlib-1.3.2.tar.xz"
sha256 = "d7a0654783a4da529d1bb793b7ad9c3318020af77667bcae35f95d3e426e8e18"

[depends]
run = ["glibc>=2.41"]

[build]
system = "autotools"
```

因为写了 `system = "autotools"`，`pkgbuilder` 会自动补全构建命令：
- `configure`：`./configure --prefix=/usr --libdir=$LIBDIR`
- `compile`：`make -j$JOBS`
- `install`：`make DESTDIR=$PKGDIR install`

---

## 4. `recipe.toml` 全部字段详解

### 4.1 `[package]` — 包基本元数据

| 字段 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `name` | string | **必填** | 包名，不能含空格、`\t`、`/`、`:` |
| `version` | string | **必填** | 上游版本号 |
| `release` | int | `1` | 打包修订号（`<= 0` 自动归一化为 `1`） |
| `arch` | string | 宿主机架构 | 目标架构（`x86_64` / `i386` / `aarch64`） |
| `description` | string | `""` | 一句话描述 |
| `homepage` | string | `""` | 上游主页 URL |
| `licenses` | `[]string` | `[]` | SPDX 许可证列表 |
| `tags` | `[]string` | `[]` | 分类标签（如 `["libs"]`、`["devel"]`） |
| `builder` | string | `""` | 打包者标识 |
| `essential` | bool | `false` | 核心系统包标记（防误删，如 `glibc`） |
| `multi_arch` | string | `"none"` | `"none"` / `"same"`（可同时装 x86_64 和 i386）/ `"foreign"`（任意架构依赖通用） |
| `impact` | string | `"none"` | 升级影响等级：`"none"` / `"session"` / `"reboot"` / `"critical_runtime"`（触发离线 `@sre` 更新） |
| `backup` | `[]string` | `[]` | 升级时保留的配置文件路径（等价于 v1 `prevent_file`） |
| `notices` | `[]string` | `[]` | 安装/升级后向用户打印的提示信息 |

### 4.2 `[[sources]]` — 源码与校验

```toml
[[sources]]
url = "https://example.com/foo-1.0.tar.xz"   # 必填；支持 http(s):// 和 git+https://
sha256 = "<64位十六进制>"                      # HTTP/HTTPS 默认必填
ref = ""                                       # git+ 源的 tag/branch/commit
filename = ""                                  # 可选：自定义下载后文件名
no_extract = false                             # true 表示只下载不解压（如补丁文件）
skip_verify = false                            # HTTP/HTTPS 无 sha256 时必须显式置 true
```

### 4.3 `[depends]` 与 `[[depends.opt]]` — 依赖关系

```toml
[depends]
build = ["cmake", "ninja"]        # 仅构建期需要，不会写入最终 .FLP/meta.json
run = ["glibc>=2.41", "zlib"]     # 运行时依赖
provides = ["libz.so.1"]          # 虚拟提供 / SONAME（可由 auto_elf_deps 自动补全）
conflicts = ["zlib-ng<2.2"]       # 冲突包（等价于 v1 BREAK）
replaces = ["old-zlib"]           # 升级替代关系

[[depends.opt]]
pkg = "minizip"
reason = "用于处理 zip 归档"
```

### 4.4 `[build]` — 构建系统与环境变量

| 字段 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `system` | string | `"custom"` | `"autotools"` / `"cmake"` / `"meson"` / `"go"` / `"cargo"` / `"custom"` |
| `out_of_tree` | bool | `false` | `autotools` 下为 `true` 时使用 `$SRCDIR/configure` |
| `subdir` | string | `""` | 解压后进入的子目录 |
| `strip` | bool | `true` | 是否 strip 二进制调试符号 |
| `strip_non_lib` | bool | `false` | 显式开启后，只保留库文件并裁掉非库文件（常用于 `i386` multilib） |
| `auto_elf_deps` | bool | `true` | 是否自动扫描 ELF `DT_NEEDED` / `.gnu.version_r` 补充依赖 |
| `libdir` | string | `"/usr/lib"` | 当 `arch == "i386"` 且未显式覆盖时自动切为 `"/usr/lib32"` |
| `env` | map | `{}` | 注入构建阶段的额外环境变量 |
| `prepare` | string | `""` | 打补丁、预处理命令 |
| `configure` | string | 按 `system` 预设 | 覆盖预设 configure 命令 |
| `compile` | string | 按 `system` 预设 | 覆盖预设编译命令 |
| `check` | string | `""` | 可选测试命令 |
| `install` | string | 按 `system` 预设 | 覆盖预设安装命令（必须装到 `$PKGDIR`） |

**5 种内置 `system` 预设命令**：

| `system` | `configure` | `compile` | `install` |
| --- | --- | --- | --- |
| `autotools` | `./configure`（或 `$SRCDIR/configure`）`--prefix=/usr --libdir=$LIBDIR` | `make -j$JOBS` | `make DESTDIR=$PKGDIR install` |
| `cmake` | `cmake -S $SRCDIR -B $BUILDDIR -DCMAKE_INSTALL_PREFIX=/usr -DCMAKE_INSTALL_LIBDIR=${LIBDIR#/usr/} -DCMAKE_BUILD_TYPE=Release` | `cmake --build $BUILDDIR -j$JOBS` | `DESTDIR=$PKGDIR cmake --install $BUILDDIR` |
| `meson` | `meson setup $BUILDDIR $SRCDIR --prefix=/usr --libdir=$LIBDIR --buildtype=release` | `ninja -C $BUILDDIR -j$JOBS` | `DESTDIR=$PKGDIR ninja -C $BUILDDIR install` |
| `go` | *(空)* | `go build -trimpath -o $BUILDDIR/$PKGNAME .` | `install -Dm755 $BUILDDIR/$PKGNAME $PKGDIR/usr/bin/$PKGNAME` |
| `cargo` | *(空)* | `cargo build --release --locked` | `install -Dm755 target/release/$PKGNAME $PKGDIR/usr/bin/$PKGNAME` |
| `custom` | *(空)* | *(空)* | *(空)* |

### 4.5 `[arch.<arch>]` — 多架构覆盖（multilib）

同一个配方可以同时编 `x86_64` 和 `i386`，只需覆盖有差异的字段：

```toml
[arch.i386]
libdir = "/usr/lib32"
strip_non_lib = true
env = { CC = "gcc -m32", CXX = "g++ -m32" }
# 还可覆盖 prepare / configure / compile / install
```

### 4.6 `[split.<name>]` — 拆分子包

把编译产物按 glob 拆出开发包 / 文档包等（子包名不能等于主包 `package.name`）：

```toml
[split.zlib-dev]
description = "Development files for zlib"
files = ["usr/include/**", "usr/lib/pkgconfig/**"]   # 必填
tags = ["devel"]
depends = ["zlib"]
# 也可单独覆盖：essential / multi_arch / impact / auto_elf_deps /
# opt / provides / conflicts / replaces / backup / notices / post_commit
```

### 4.7 顶层 `post_commit`

可选的多行 shell 字符串，事务提交后执行，打包后写入 `.FLP/post_commit`（权限 `0755`）。

---

## 5. `recipe.toml` 怎么变成 `.flp` v2 包？

```text
recipe.toml
   │  (构建 + 安装到 $PKGDIR)
   ▼
<name>-<version>-<release>-<arch>.flp   （PAX tar + zstd 压缩）
   ├── 1. .FLP/meta.json      （必选，0644，meta_version = 2）
   ├── 2. .FLP/files.tsv      （必选，0644，8 列 Tab 分隔清单）
   ├── 3. .FLP/post_commit    （可选，0755）
   └── 4. usr/... etc/...     （按相对路径字典序排列的 rootfs 文件）
```

**为什么头部顺序必须固定？**
这样 `fmpm` 和 `fmpm-repo` 只需要读 tar 的前 3 个条目就能拿到完整元数据和文件清单（含每个文件的 SHA-256），**不需要把整个包解压一遍**。

- **`.FLP/files.tsv` 格式**（8 列 `\t` 分隔，路径带前导 `/`）：
  ```text
  /usr/bin/hello	reg	0755	0	0	18	<sha256>	-
  /usr/bin/hello-link	lnk	0755	0	0	0	-	usr/bin/hello
  /usr/bin/hello-sym	sym	0777	0	0	0	-	hello
  /usr/bin	dir	0755	0	0	0	-	-
  ```
- **注意一个很容易踩的坑**：Python 的 `".FLP/meta.json".lstrip("./")` 会把 `.FLP` 开头的点一起剥掉变成 `"FLP/meta.json"`！剥前缀必须用 `while name.startswith("./"): name = name[2:]` 或 `removeprefix("./")`。

---

## 6. v2 静态仓库目录布局

```text
<mirror>/
└── {channel}/                           # 如 stable
    └── {repo}/                          # 如 core
        └── {arch}/                      # 如 x86_64
            ├── Release.json             # 入口清单（最后原子替换）
            ├── Release.json.sig         # OpenPGP 分离签名
            ├── by-hash/
            │   ├── packages.<sha16>.json.zst
            │   └── commands.<sha16>.json.zst
            └── pool/
                └── z/zlib/zlib-1.3.2-1-x86_64.flp
```

- `Release.json` 的 `files` 字段键名固定是 `"packages"` 和 `"commands"`（不是 `"packages.json.zst"`）。
- 客户端配置文件：`/etc/fmpm/repos.d/<name>.toml`（与旧的 `/etc/fmpm/sources.list` 可以共存，按 `name` 去重、按 `priority` 降序）。
- 同步发布顺序：`pool/` → `by-hash/` → `Release.json.sig` → **最后**原子替换 `Release.json`。

---

## 7. 给两个仓库准备的兼容补丁概要

为了方便作者直接合并，两个仓库的 v2 双模兼容补丁都已经写好并保留了全部 v1 功能：

- **`tzdtwsj/fmpm`**（`tzdtwsj-fmpm-v2-compat.patch`，已通过 `gofmt -e` 语法校验）：
  - `internal/flp/reader.go`：自动探测 `.FLP/meta.json` 读 v2 包头与 `files.tsv`，否则回退 v1 `package.json` + `data.tar.*`
  - `internal/tx/engine.go`：v2 包直接从外层 `tar.Reader` 释放 rootfs，跳过 `.FLP/*` 保留条目
  - `internal/config/config.go`：同时加载 `sources.list`（v1）和 `/etc/fmpm/repos.d/*.toml`（v2）+ `mirrors/*.toml`
  - `internal/repo/sync.go`：`SyncRepo` 与 `PackageURL` 按 `format` / `channel` 自动走 v2 `Release.json` + `by-hash` 或 v1 `metadata` + `Packages.xz`
- **`tzdtwsj/flpbuild-platform`**（`tzdtwsj-flpbuild-platform-v2-compat.patch` + 新增 `source_metadata_v2.py`，已通过 `py_compile` 与打包/解包端到端测试）：
  - `remote/pkgbuilder.py`：`spec.format == "v2"` 时调用 `_pack_v2_flp()` 输出标准 `.flp` v2 包（保留硬链接去重、符号链接、权限位、`files.tsv`、`post_commit`）
  - `source_metadata_v2.py`：提供 v2 `read_flp_v2_header()`、`extract_commands_from_tsv()`、`build_release_bundle()` 和 `publish_v2_release_sftp()` 原子发布助手
