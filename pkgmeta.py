import ast
import json


SCRIPT_HOOKS = [
    "pre_install", "post_install", "pre_remove", "post_remove",
    "pre_purge", "post_purge", "pre_upgrade", "post_upgrade", "trigger",
]

FIELD_SPEC = {
    "NAME": ("name", "str"),
    "VERSION": ("version", "str"),
    "ARCH": ("arch", "str"),
    "DESCRIPTION": ("description", "str"),
    "LICENSE": ("license", "str"),
    "BUILDER": ("builder", "str"),
    "HOMEPAGE": ("homepage", "str"),
    "DEPEND": ("depends_json", "dict"),
    "BREAK": ("breaks_json", "dict"),
    "SOURCE": ("sources_text", "list"),
    "PREPARE": ("prepare_text", "list"),
    "BUILD": ("build_text", "list"),
    "SRCDIR": ("src_dir", "str"),
    "DISTDIR": ("dist_dir", "str"),
    "PREVENT_FILE": ("prevent_file_text", "list"),
    "TRIGGERS": ("triggers_text", "list"),
    "EXCLUDE": ("exclude_text", "list"),
}
for _hook in SCRIPT_HOOKS:
    FIELD_SPEC[_hook.upper()] = ("hook_" + _hook, "str")


def _literal_value(node, field_name, line):
    try:
        return ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError) as e:
        raise ValueError(
            f"PKGMETA 第 {line} 行的 {field_name} 不是可安全解析的字面量: {e}"
        )


def _check_type(value, expected, field_name):
    if expected == "str" and not isinstance(value, str):
        raise ValueError(f"PKGMETA 字段 {field_name} 必须是字符串")
    if expected == "dict" and not isinstance(value, dict):
        raise ValueError(f"PKGMETA 字段 {field_name} 必须是字典")
    if expected == "list" and not isinstance(value, (list, tuple)):
        raise ValueError(f"PKGMETA 字段 {field_name} 必须是列表")


def parse_pkgmeta(text):
    """安全解析 PKGMETA 中的简单字面量赋值，不执行其中任何代码。"""
    try:
        tree = ast.parse(text, filename="PKGMETA", mode="exec")
    except SyntaxError as e:
        raise ValueError(f"PKGMETA 语法错误（第 {e.lineno} 行）: {e.msg}")

    parsed = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = node.targets
            value_node = node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
            value_node = node.value
        else:
            continue
        for target in targets:
            if not isinstance(target, ast.Name):
                continue
            key = target.id.upper()
            if key not in FIELD_SPEC:
                continue
            field_name, expected = FIELD_SPEC[key]
            value = _literal_value(value_node, target.id, node.lineno)
            _check_type(value, expected, target.id)
            parsed[key] = value

    if not parsed:
        raise ValueError("PKGMETA 中没有找到支持的字段（NAME/VERSION/ARCH/...）")

    result = {}
    for key, value in parsed.items():
        field_name, expected = FIELD_SPEC[key]
        if expected == "dict":
            result[field_name] = json.dumps(value, ensure_ascii=False)
        elif expected == "list":
            result[field_name] = "\n".join(str(item) for item in value)
        else:
            result[field_name] = value
    return result


def _split_lines(text):
    return [line.strip() for line in (text or "").splitlines() if line.strip()]


def generate_pkgmeta(package, hooks=None):
    """把软件包定义导出为可重新导入的 PKGMETA（包含钩子脚本和 prevent_file）。"""
    hooks = hooks or {}
    try:
        dependencies = json.loads(package.get("depends_json") or "{}")
    except json.JSONDecodeError:
        dependencies = {}
    try:
        breaks = json.loads(package.get("breaks_json") or "{}")
    except json.JSONDecodeError:
        breaks = {}
    if not isinstance(dependencies, dict):
        dependencies = {}
    if not isinstance(breaks, dict):
        breaks = {}

    def literal(value):
        return json.dumps(value, ensure_ascii=False, indent=4)

    lines = []
    lines.append("NAME = " + json.dumps(package["name"], ensure_ascii=False))
    lines.append("VERSION = " + json.dumps(package["version"], ensure_ascii=False))
    lines.append("ARCH = " + json.dumps(package["arch"], ensure_ascii=False))
    lines.append("DESCRIPTION = " + json.dumps(package.get("description") or "", ensure_ascii=False))
    lines.append("LICENSE = " + json.dumps(package.get("license") or "", ensure_ascii=False))
    lines.append("BUILDER = " + json.dumps(package.get("builder") or "", ensure_ascii=False))
    lines.append("HOMEPAGE = " + json.dumps(package.get("homepage") or "", ensure_ascii=False))
    lines.append("DEPEND = " + literal(dependencies))
    lines.append("BREAK = " + literal(breaks))
    lines.append("SOURCE = " + literal(_split_lines(package.get("sources_text"))))
    lines.append("PREPARE = " + literal(_split_lines(package.get("prepare_text"))))
    lines.append("BUILD = " + literal(_split_lines(package.get("build_text"))))
    lines.append("SRCDIR = " + json.dumps(package.get("src_dir") or "src", ensure_ascii=False))
    lines.append("DISTDIR = " + json.dumps(package.get("dist_dir") or "dist", ensure_ascii=False))
    for hook_name in SCRIPT_HOOKS:
        lines.append(
            hook_name.upper() + " = "
            + json.dumps(hooks.get(hook_name) or "", ensure_ascii=False, indent=4)
        )
    lines.append(
        "PREVENT_FILE = " + literal(_split_lines(package.get("prevent_file_text")))
    )
    lines.append(
        "TRIGGERS = " + literal(_split_lines(package.get("triggers_text")))
    )
    lines.append(
        "EXCLUDE = " + literal(_split_lines(package.get("exclude_text")))
    )
    return "\n".join(lines) + "\n"
