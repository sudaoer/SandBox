from __future__ import annotations

# pyright: strict

import copy
import gzip
import io
import posixpath
import tarfile
from collections.abc import Iterable, Mapping
from pathlib import Path, PurePosixPath
from typing import IO, Protocol

DEFAULT_ARCHIVE_ROOT = "/__sandbox_archive_root__"
DEFAULT_SANDBOX_UID = 1000
DEFAULT_SANDBOX_GID = 1000
DEFAULT_SANDBOX_USER = "sandbox"


class ArchiveContainer(Protocol):
    def get_archive(self, path: str) -> tuple[Iterable[bytes], object]: ...

    def put_archive(self, path: str, data: bytes) -> bool: ...


class SandboxCommandOps(Protocol):
    def test_path(self, path: str) -> str: ...

    def exec_command(
        self,
        command: str | list[str],
        as_root: bool = False,
        raw_command: bool = False,
    ) -> tuple[int, str, str]: ...


def require_absolute_sandbox_path(path: str) -> None:
    if not path.startswith("/"):
        raise ValueError(f"Sandbox path must be absolute: {path}")


def normalize_read_only_mounts(
    read_only_mounts: Mapping[str | Path, str] | None,
) -> dict[str, dict[str, str]] | None:
    if read_only_mounts is None:
        return None

    volumes: dict[str, dict[str, str]] = {}
    sandbox_targets: set[str] = set()
    for host_dir, sandbox_dir in read_only_mounts.items():
        resolved_host_dir = Path(host_dir).expanduser().resolve(strict=False)
        if not resolved_host_dir.exists():
            raise FileNotFoundError(
                f"Host mount directory does not exist: {resolved_host_dir}"
            )
        if not resolved_host_dir.is_dir():
            raise NotADirectoryError(
                f"Host mount path is not a directory: {resolved_host_dir}"
            )

        normalized_sandbox_dir = posixpath.normpath(sandbox_dir)
        require_absolute_sandbox_path(normalized_sandbox_dir)
        if normalized_sandbox_dir in sandbox_targets:
            raise ValueError(
                f"Sandbox mount target is duplicated: {normalized_sandbox_dir}"
            )
        sandbox_targets.add(normalized_sandbox_dir)

        resolved_host_dir_str = str(resolved_host_dir)
        if resolved_host_dir_str in volumes:
            raise ValueError(
                f"Host mount directory is duplicated: {resolved_host_dir_str}"
            )
        volumes[resolved_host_dir_str] = {
            "bind": normalized_sandbox_dir,
            "mode": "ro",
        }

    return volumes or None


def archive_stream_to_bytes(archive_stream: Iterable[bytes]) -> bytes:
    return b"".join(archive_stream)


def get_archive_bytes(container: ArchiveContainer, sandbox_path: str) -> bytes:
    archive_stream, _ = container.get_archive(sandbox_path)
    return archive_stream_to_bytes(archive_stream)


def ensure_directory_exists_in_sandbox(
    sandbox: SandboxCommandOps,
    sandbox_dir: str,
) -> None:
    require_absolute_sandbox_path(sandbox_dir)
    path_type = sandbox.test_path(sandbox_dir)
    if path_type == "file":
        raise NotADirectoryError(f"Sandbox path is not a directory: {sandbox_dir}")
    if path_type == "directory":
        return

    exit_code, stdout, stderr = sandbox.exec_command(
        ["mkdir", "-p", sandbox_dir],
        as_root=True,
        raw_command=True,
    )
    if exit_code != 0:
        raise RuntimeError(
            f"Failed to create sandbox directory '{sandbox_dir}': {stderr or stdout}"
        )


def sanitize_archive_member_name(member_name: str) -> str | None:
    if not member_name:
        raise ValueError("Archive member path must not be empty.")
    if PurePosixPath(member_name).is_absolute():
        raise ValueError(f"Archive member path must be relative: {member_name}")

    parts = PurePosixPath(member_name).parts
    if any(part == ".." for part in parts):
        raise ValueError(f"Archive member path must not contain '..': {member_name}")

    normalized_parts = [part for part in parts if part not in ("", ".")]
    if not normalized_parts:
        return None
    return posixpath.join(*normalized_parts)


def sanitize_archive_link_target(
    member_name: str,
    link_target: str,
    *,
    is_symlink: bool,
    archive_root: str = DEFAULT_ARCHIVE_ROOT,
) -> str:
    if not link_target:
        raise ValueError(
            f"Archive link target must not be empty for member '{member_name}'."
        )
    if PurePosixPath(link_target).is_absolute():
        raise ValueError(
            f"Archive link target must be relative: {member_name} -> {link_target}"
        )

    normalized_link_target = posixpath.normpath(link_target)
    link_base_dir = posixpath.dirname(member_name) if is_symlink else ""
    resolved_target = posixpath.normpath(
        posixpath.join(archive_root, link_base_dir, normalized_link_target)
    )
    if posixpath.commonpath([resolved_target, archive_root]) != archive_root:
        raise ValueError(
            "Archive link target escapes extraction root: "
            f"{member_name} -> {link_target}"
        )
    return normalized_link_target


def prepare_import_member(member: tarfile.TarInfo) -> tarfile.TarInfo | None:
    normalized_name = sanitize_archive_member_name(member.name)
    if normalized_name is None:
        return None
    if not (member.isfile() or member.isdir() or member.issym() or member.islnk()):
        raise ValueError(f"Unsupported archive member type for '{member.name}'.")

    normalized_member = copy.copy(member)
    normalized_member.name = normalized_name
    normalized_member.uid = DEFAULT_SANDBOX_UID
    normalized_member.gid = DEFAULT_SANDBOX_GID
    normalized_member.uname = DEFAULT_SANDBOX_USER
    normalized_member.gname = DEFAULT_SANDBOX_USER
    if member.issym() or member.islnk():
        normalized_member.linkname = sanitize_archive_link_target(
            normalized_name,
            member.linkname,
            is_symlink=member.issym(),
        )
    return normalized_member


def build_put_archive_payload(host_tar_path: str | Path) -> bytes:
    archive_path = Path(host_tar_path)
    tar_buffer = io.BytesIO()
    with tarfile.open(archive_path, mode="r:*") as source_tar:
        with tarfile.open(fileobj=tar_buffer, mode="w") as output_tar:
            for member in source_tar.getmembers():
                normalized_member = prepare_import_member(member)
                if normalized_member is None:
                    continue

                fileobj: IO[bytes] | None = None
                if member.isfile():
                    fileobj = source_tar.extractfile(member)
                    if fileobj is None:
                        raise FileNotFoundError(
                            f"Failed to read archive member: {member.name}"
                        )

                try:
                    output_tar.addfile(normalized_member, fileobj=fileobj)
                finally:
                    if fileobj is not None:
                        fileobj.close()
    return tar_buffer.getvalue()


def write_bytes_to_host(target_path: str | Path, data: bytes) -> None:
    resolved_target_path = Path(target_path)
    resolved_target_path.parent.mkdir(parents=True, exist_ok=True)
    with resolved_target_path.open("wb") as fh:
        fh.write(data)


def extract_tar_to_sandbox(
    container: ArchiveContainer,
    sandbox: SandboxCommandOps,
    host_tar_path: str | Path,
    sandbox_dir: str,
) -> None:
    ensure_directory_exists_in_sandbox(sandbox, sandbox_dir)
    archive_bytes = build_put_archive_payload(host_tar_path)
    success = container.put_archive(sandbox_dir, archive_bytes)
    if not success:
        raise RuntimeError(f"Failed to extract archive into sandbox: {sandbox_dir}")


def copy_file_from_sandbox(
    container: ArchiveContainer,
    sandbox: SandboxCommandOps,
    sandbox_path: str,
    target_path: str | Path,
) -> None:
    if sandbox.test_path(sandbox_path) != "file":
        raise FileNotFoundError(f"Sandbox file not found: {sandbox_path}")

    archive_bytes = get_archive_bytes(container, sandbox_path)
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:*") as tar:
        members = [member for member in tar.getmembers() if member.isfile()]
        if not members:
            raise FileNotFoundError(f"No file found in archive for {sandbox_path}")
        extracted = tar.extractfile(members[0])
        if extracted is None:
            raise FileNotFoundError(f"Failed to extract {sandbox_path}")
        try:
            write_bytes_to_host(target_path, extracted.read())
        finally:
            extracted.close()


def copy_directory_as_tar_from_sandbox(
    container: ArchiveContainer,
    sandbox: SandboxCommandOps,
    sandbox_dir: str,
    target_path: str | Path,
) -> None:
    require_absolute_sandbox_path(sandbox_dir)
    path_type = sandbox.test_path(sandbox_dir)
    if path_type == "not exist":
        raise FileNotFoundError(f"Sandbox directory not found: {sandbox_dir}")
    if path_type != "directory":
        raise NotADirectoryError(f"Sandbox path is not a directory: {sandbox_dir}")

    archive_bytes = get_archive_bytes(container, sandbox_dir)
    write_bytes_to_host(target_path, archive_bytes)


def copy_directory_as_tar_gz_from_sandbox(
    container: ArchiveContainer,
    sandbox: SandboxCommandOps,
    sandbox_dir: str,
    target_path: str | Path,
) -> None:
    require_absolute_sandbox_path(sandbox_dir)
    path_type = sandbox.test_path(sandbox_dir)
    if path_type == "not exist":
        raise FileNotFoundError(f"Sandbox directory not found: {sandbox_dir}")
    if path_type != "directory":
        raise NotADirectoryError(f"Sandbox path is not a directory: {sandbox_dir}")
    archive_stream, _ = container.get_archive(sandbox_dir)
    resolved_target_path = Path(target_path)
    resolved_target_path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(resolved_target_path, "wb") as gz:
        for chunk in archive_stream:
            gz.write(chunk)
