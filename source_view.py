import hashlib
import posixpath
import stat

import source_metadata
import source_repo
import ssh_utils


def _listdir_attrs(sftp, path):
    try:
        return sftp.listdir_attr(path)
    except FileNotFoundError:
        return None
    except IOError as e:
        if getattr(e, "errno", None) == 2:
            return None
        raise


def _is_dir(attr):
    return stat.S_ISDIR(getattr(attr, "st_mode", 0) or 0)


def read_source_tree(sftp, source_root, source_name, metadata=None):
    package_root = posixpath.join(source_root, "packages", source_name)
    attrs = _listdir_attrs(sftp, package_root)
    directory_architectures = []
    if attrs is not None:
        for attr in attrs:
            if _is_dir(attr):
                directory_architectures.append(attr.filename)
    if metadata is not None:
        architectures = sorted(
            set(str(item) for item in metadata.get("repos", {}).get(source_name, []))
        )
    else:
        architectures = sorted(directory_architectures)

    architectures_result = []
    for architecture in architectures:
        arch_path = posixpath.join(package_root, architecture)
        index_raw = ssh_utils.sftp_read_bytes(
            sftp, posixpath.join(arch_path, "Packages.xz")
        )
        entries = []
        index_error = None
        if index_raw is not None:
            try:
                decoded = source_repo.decode_index(index_raw)
                entries = [entry for entry in decoded if isinstance(entry, dict)]
            except Exception as e:
                index_error = str(e)
        index_sha256 = hashlib.sha256(index_raw).hexdigest() if index_raw is not None else None
        metadata_sha256 = None
        sha256_ok = None
        if metadata is not None:
            metadata_sha256 = metadata.get("sha256s", {}).get(
                source_metadata.index_rel_path(source_name, architecture)
            )
            if index_sha256 is not None and metadata_sha256 is not None:
                sha256_ok = index_sha256 == metadata_sha256
        file_attrs = _listdir_attrs(sftp, arch_path) or []
        package_files = {
            item.filename: getattr(item, "st_size", None)
            for item in file_attrs
            if item.filename.endswith(".flp")
        }
        referenced = set()
        for entry in entries:
            expected_name = str(entry.get("name", "")) + "_" + str(entry.get("version", "")) + ".flp"
            referenced.add(expected_name)
            entry["_file_name"] = expected_name
            entry["_file_present"] = expected_name in package_files
        entries.sort(key=lambda item: (str(item.get("name", "")), str(item.get("version", ""))))
        orphans = sorted(name for name in package_files if name not in referenced)
        architectures_result.append({
            "architecture": architecture,
            "path": arch_path,
            "index_present": index_raw is not None,
            "index_error": index_error,
            "index_sha256": index_sha256,
            "metadata_sha256": metadata_sha256,
            "sha256_ok": sha256_ok,
            "packages": entries,
            "package_count": len(entries),
            "orphan_files": orphans,
            "file_count": len(package_files),
        })
    return {
        "source_root": source_root,
        "source_name": source_name,
        "package_root": package_root,
        "metadata": metadata,
        "architectures": architectures_result,
    }


def load_source_tree(machine):
    source_name = (machine.get("source_name") or "main").strip()
    with ssh_utils.sftp_client(machine) as sftp:
        source_root = ssh_utils.sftp_expand_path(
            sftp, machine.get("remote_dir") or "~/flp-source"
        )
        metadata = None
        metadata_present = False
        metadata_error = None
        raw = ssh_utils.sftp_read_bytes(
            sftp, source_metadata.metadata_path(source_root)
        )
        if raw is not None:
            metadata_present = True
            try:
                metadata, _ = source_metadata.decode_metadata(raw)
                source_metadata.normalize_metadata(metadata, source_name)
            except Exception as e:
                metadata_error = str(e)
        tree = read_source_tree(sftp, source_root, source_name, metadata)
        tree["metadata_present"] = metadata_present
        tree["metadata_error"] = metadata_error
        return tree


def load_package_entry(machine, architecture, package_name, package_version):
    """读取索引中某个软件包的原始条目（不附加页面辅助字段）。"""
    source_name = (machine.get("source_name") or "main").strip()
    with ssh_utils.sftp_client(machine) as sftp:
        root = ssh_utils.sftp_expand_path(
            sftp, machine.get("remote_dir") or "~/flp-source"
        )
        index_path = posixpath.join(
            root, "packages", source_name, architecture, "Packages.xz"
        )
        raw = ssh_utils.sftp_read_bytes(sftp, index_path)
        if raw is None:
            raise ValueError("源上没有找到 Packages.xz 索引: " + index_path)
        entries = source_repo.decode_index(raw)
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if (
                entry.get("name") == package_name
                and entry.get("version") == package_version
            ):
                return entry
        raise ValueError("索引中没有找到该软件包: " + package_name + " " + package_version)
