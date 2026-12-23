# PKGMETA 格式

`PKGMETA` 是 FLP 构建平台使用的软件包构建配置，也是官方 [pkgbuilder](https://codeberg.org/flmp/pkgbuilder) 使用的格式。

平台支持：

- 在“添加/编辑软件包”页面上传 PKGMETA，自动填充表单；
- 在软件包详情页点击“下载 PKGMETA”，导出当前软件包定义。

平台解析 PKGMETA 时只读取**字面量赋值**，不会执行其中的 Python 代码；官方 pkgbuilder 则会直接 `exec` PKGMETA，因此不要把不可信的 PKGMETA 交给官方 pkgbuilder 执行。

## 最小示例

```python
NAME = "hello"
VERSION = "1.0.0"
ARCH = "x86_64"
DESCRIPTION = "Hello package"
LICENSE = "MIT"
BUILDER = "tzdtwsj"
HOMEPAGE = "https://example.com/hello"

DEPEND = {}
BREAK = {}

SOURCE = [
    "https://example.com/hello-1.0.0.tar.xz",
]

PREPARE = [
    "cd \"$SRC_DIR/hello-1.0.0\"",
]

BUILD = [
    "cd \"$SRC_DIR/hello-1.0.0\" && make",
    "mkdir -p \"$DIST_DIR/usr/bin\"",
    "cp hello \"$DIST_DIR/usr/bin/\"",
]

SRCDIR = "src"
DISTDIR = "dist"
```

## 字段说明

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `NAME` | 字符串 | 软件包名称。平台表单要求以字母或数字开头，只包含字母、数字以及 `+ . _ -`。 |
| `VERSION` | 字符串 | 版本号。平台表单要求以字母或数字开头，只包含字母、数字以及 `+ . _ ! -`。 |
| `ARCH` | 字符串 | 架构，例如 `x86_64`。 |
| `DESCRIPTION` | 字符串 | 软件包描述，可省略。 |
| `LICENSE` | 字符串 | 许可证，可省略。 |
| `BUILDER` | 字符串 | 构建者，可省略。 |
| `HOMEPAGE` | 字符串 | 软件包主页，可省略。 |
| `DEPEND` | 字典 | 依赖的软件包及版本约束，例如 `{"libfoo": ">=1.0.0"}`。 |
| `BREAK` | 字典 | 与哪些软件包不兼容，例如 `{"oldpkg": "<2.0.0"}`。 |
| `SOURCE` | 列表 | 源码来源。支持 `git+URL`、`http(s)://`、构建机器上的本地路径；tar/zip 会自动解压到 `SRCDIR`，并保留原始压缩包。 |
| `PREPARE` | 列表 | 准备命令，在构建临时根目录执行。 |
| `BUILD` | 列表 | 构建命令，在 `SRCDIR` 执行。 |
| `SRCDIR` | 字符串 | 源码目录名，默认 `src`。 |
| `DISTDIR` | 字符串 | 安装产物目录名，默认 `dist`。 |
| `PREVENT_FILE` | 列表 | 卸载时保留、purge 时删除的文件路径列表，常用于配置文件。 |
| `TRIGGERS` | 列表 | 触发器声明。以 `/` 开头的是文件/目录触发器，其余是手动触发器；写入 `.flp` 中 `package.json` 的 `triggers` 数组。 |
| `EXCLUDE` | 列表 | 打包时排除的文件/目录，路径或 glob 相对于 `DISTDIR`。命中的内容不会进入 `data.tar.*`。 |

空字符串、空字典、空列表可以简化写法：

```python
DEPEND = {}
BREAK = {}
PREPARE = []
BUILD = []
PREVENT_FILE = []
TRIGGERS = []
EXCLUDE = []
```

## EXCLUDE：排除打包的文件

`EXCLUDE` 是相对 `DISTDIR` 的路径或 glob 列表，命中 `DISTDIR` 下的文件/目录时不会被打进 `data.tar.*`：

```python
EXCLUDE = [
    "**/__pycache__",
    "*.pyc",
    "usr/share/doc",
]
```

- `*` 匹配单级路径中的任意字符，`?` 匹配单个字符，`**` 匹配多级路径；
- 以 `/` 开头或包含 `./` 的值会按相对 `DISTDIR` 的路径规范化；
- 匹配到目录时，该目录及其全部内容都会被排除；
- 排除只影响打包，不会删除 `DISTDIR` 中的文件。

平台“全局 PKGMETA”页面还可以配置一组全局 EXCLUDE 规则，这些规则会与每个软件包自己的 `EXCLUDE` 取并集后应用到新创建的构建。导出 PKGMETA 时只包含软件包自身的 `EXCLUDE`。

该页面还可以配置四组全局阶段命令，创建构建时分别插入到软件包的 `PREPARE` 前、`PREPARE` 后、`BUILD` 前、`BUILD` 后。它们不写入软件包的 PKGMETA 导出内容，只影响之后新创建的构建。

## 生命周期脚本

平台和官方 pkgbuilder 都使用 `pre_install`、`post_install`、`pre_remove`、`post_remove`、`pre_purge`、`post_purge`、`pre_upgrade`、`post_upgrade` 这些脚本名。

在 PKGMETA 中，平台使用对应的大写变量保存脚本内容：

```python
PRE_INSTALL = ""
POST_INSTALL = """#!/bin/sh
echo "hello installed"
"""
PRE_REMOVE = ""
POST_REMOVE = ""
PRE_PURGE = ""
POST_PURGE = ""
PRE_UPGRADE = ""
POST_UPGRADE = ""
TRIGGER = ""
```

这些变量会映射到平台表单中的生命周期脚本，最终作为同名文件放进 `.flp` 包，由 fmpm 在对应时机执行。`TRIGGER` 会被写成包根目录的 `trigger` 脚本，接收命中的触发器名称作为参数；它不是生命周期钩子。建议脚本带 `#!/bin/sh` shebang。

注意：`PREVENT_FILE` 不是脚本，它是路径列表：

```python
PREVENT_FILE = [
    "/etc/hello/hello.conf",
    "/etc/hello/extra.conf",
]
```

这些路径会被写入 `.flp` 中的 `prevent_file` 文件：`fmpm remove` 会保留它们，`fmpm purge` 会删除它们。

官方 pkgbuilder 不读取这些 `PRE_*`、`TRIGGER`、`PREVENT_FILE`、`TRIGGERS` 和 `EXCLUDE` 扩展变量；它在打包时从当前目录读取同名钩子文件、`trigger`、`prevent_file`，并自行生成 `package.json`。平台导出的 PKGMETA 包含这些扩展字段，便于重新导入平台。

## 命令执行与环境

`SOURCE` 获取完成后，平台会依次执行：

```text
SOURCE → 解压/复制到 SRCDIR
PREPARE（工作目录：临时构建根目录）
BUILD（工作目录：SRCDIR）
按 zstd → xz → bz2 → gz 的优先级压缩 DISTDIR 为 data.tar.*
生成 package.json、钩子文件和 prevent_file
生成 .flp
```

每个阶段使用独立 shell：

- `PREPARE` 的所有命令共用一个持久 shell，前一条命令里的 `export`、`cd`、`set` 等对后续 PREPARE 命令有效；
- `BUILD` 启动新的 shell，不会继承 `PREPARE` 中设置的变量或目录。

内置环境变量：

| 变量 | 内容 |
| --- | --- |
| `BUILD_DIR` | 临时构建根目录 |
| `SRC_DIR` | `BUILD_DIR/<SRCDIR>` |
| `DIST_DIR` | `BUILD_DIR/<DISTDIR>` |
| `PACKAGE_NAME` | 软件包名称 |
| `PACKAGE_VERSION` | 版本 |
| `PACKAGE_ARCH` | 架构 |

PKGMETA 没有单独的环境变量字段；需要在命令中设置环境变量时，直接在 PREPARE/BUILD 中使用 `export`，或写成单条命令内的 `VAR=value command`。

## 解析规则与限制

平台的 PKGMETA 解析器使用 `ast` 解析，支持：

- 普通赋值，例如 `NAME = "hello"`；
- 带类型注解的赋值，例如 `NAME: str = "hello"`；
- 字符串、列表、字典、整数、布尔值、`None` 等字面量；
- `#` 注释。

不支持：

- 函数调用、变量引用、字符串拼接、条件表达式、f-string 等动态表达式；
- 导入语句、函数定义、循环等可执行代码；
- 把路径值写成未加引号的变量，例如 `SOURCE = [url]`。

对于不支持的动态表达式，平台会给出解析错误，需要手动填写表单。未知的自定义变量会被忽略，不会执行。

## 平台导出

在软件包详情页点击“下载 PKGMETA”后，平台会导出：

- 标准字段：`NAME`、`VERSION`、`ARCH`、`DESCRIPTION`、`LICENSE`、`BUILDER`、`HOMEPAGE`、`DEPEND`、`BREAK`、`SOURCE`、`PREPARE`、`BUILD`、`SRCDIR`、`DISTDIR`；
- 平台扩展字段：8 个生命周期脚本变量、`TRIGGER`、`PREVENT_FILE`、`TRIGGERS` 和 `EXCLUDE`。

导出的文件可以再次上传到平台的“从 PKGMETA 填充”中，脚本、`trigger` 和 `prevent_file`、触发器声明也会一起回填。

完整示例可参考 [examples/glibc.PKGMETA](examples/glibc.PKGMETA)。
