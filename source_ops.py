import hashlib
import posixpath

import crypto
import source_metadata
import source_repo
import ssh_utils


def delete_package(machine, architecture, package_name, package_version):
    """通过 SFTP 删除源上的一个软件包，并更新/签名 metadata。"""
    source_name = (machine.get("source_name") or "main").strip()
    with ssh_utils.sftp_client(machine) as sftp:
        root = ssh_utils.sftp_expand_path(
            sftp, machine.get("remote_dir") or "~/flp-source"
        )
        package_dir = posixpath.join(root, "packages", source_name, architecture)
        index_path = posixpath.join(package_dir, "Packages.xz")
        metadata, _ = source_metadata.load_or_build_metadata(sftp, root, source_name)
        raw = ssh_utils.sftp_read_bytes(sftp, index_path)
        if raw is None:
            raise ValueError("源上没有找到 Packages.xz 索引: " + index_path)
        entries = [
            entry for entry in source_repo.decode_index(raw) if isinstance(entry, dict)
        ]
        remaining = [
            entry for entry in entries
            if not (
                entry.get("name") == package_name
                and entry.get("version") == package_version
            )
        ]
        if len(remaining) == len(entries):
            raise ValueError("索引中没有找到该软件包: " + package_name + " " + package_version)

        key_text = crypto.decrypt_secret(machine.get("pgp_key_enc"))
        if not key_text:
            raise RuntimeError("源机器没有配置 PGP 私钥，无法重新签名 metadata")
        passphrase = crypto.decrypt_secret(machine.get("pgp_passphrase_enc"))
        index_rel = source_metadata.index_rel_path(source_name, architecture)
        artifact_name = package_name + "_" + package_version + ".flp"
        artifact_path = posixpath.join(package_dir, artifact_name)
        file_removed = True
        file_error = None
        architecture_removed = False

        if remaining:
            compressed = source_repo.encode_index(remaining)
            index_tmp = index_path + ".tmp"
            ssh_utils.sftp_write_bytes(sftp, index_tmp, compressed)
            ssh_utils.sftp_replace(sftp, index_tmp, index_path)
            metadata["repos"].setdefault(source_name, [])
            metadata["repos"][source_name] = sorted(
                set(str(item) for item in metadata["repos"][source_name])
                | {architecture}
            )
            metadata["sha256s"][index_rel] = hashlib.sha256(compressed).hexdigest()
            source_metadata.write_metadata(sftp, root, metadata, key_text, passphrase)
        else:
            metadata["repos"].setdefault(source_name, [])
            remaining_arches = sorted(
                str(item) for item in metadata["repos"][source_name]
                if str(item) != architecture
            )
            if remaining_arches:
                metadata["repos"][source_name] = remaining_arches
            else:
                metadata["repos"].pop(source_name, None)
            metadata["sha256s"].pop(index_rel, None)
            source_metadata.write_metadata(sftp, root, metadata, key_text, passphrase)
            ssh_utils.sftp_remove_if_exists(sftp, index_path)
            architecture_removed = True

        ssh_utils.sftp_remove_if_exists(sftp, index_path + ".sig")
        try:
            sftp.remove(artifact_path)
        except FileNotFoundError:
            file_removed = False
        except IOError as e:
            if getattr(e, "errno", None) == 2:
                file_removed = False
            else:
                file_error = str(e)

        if not remaining:
            try:
                sftp.rmdir(package_dir)
            except IOError:
                pass

        return {
            "index_path": index_path,
            "metadata_path": source_metadata.metadata_path(root),
            "remaining": len(remaining),
            "removed_entries": len(entries) - len(remaining),
            "file_removed": file_removed,
            "file_error": file_error,
            "artifact_path": artifact_path,
            "architecture_removed": architecture_removed,
        }


def ensure_metadata(machine):
    return source_metadata.ensure_metadata(machine)
