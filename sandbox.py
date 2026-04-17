import io
import copy
import docker
import logging
import os
import pexpect
import posixpath
import shlex
import socket
import mimetypes
import re
import tarfile
import time
from collections.abc import Iterable, Mapping
#from docker.models.containers import Container  # 为了类型提示
from pathlib import Path, PurePosixPath
from typing import IO, Optional, cast
from urllib.parse import urlparse

from ..utils import get_local_ip
from .terminal_output import handle_terminal_output

_DEFAULT_DOCKER_PREFIX = "sandbox"
_DEFAULT_DOCKER_MAX_POOL_SIZE = 128


def _get_docker_max_pool_size() -> int:
    raw_value = os.environ.get("SANDBOX_DOCKER_MAX_POOL_SIZE")
    if raw_value is None:
        return _DEFAULT_DOCKER_MAX_POOL_SIZE
    try:
        resolved = int(raw_value)
    except ValueError:
        return _DEFAULT_DOCKER_MAX_POOL_SIZE
    return max(1, resolved)


def build_docker_client():
    return docker.from_env(max_pool_size=_get_docker_max_pool_size())


class Sandbox:
    _logger = logging.getLogger(__name__)
    _client = None
    _PLAYWRIGHT_MCP_CONTAINER_PORT = 8931
    _DEFAULT_PROXY_URL = f"http://{get_local_ip()}:7890"
    _DEFAULT_NO_PROXY = "127.0.0.1,localhost"
    _ARCHIVE_ROOT = "/__sandbox_archive_root__"
    _SANDBOX_UID = 1000
    _SANDBOX_GID = 1000
    _SANDBOX_USER = "sandbox"

    def _get_default_docker_image_name(self) -> str:
        # 列出所有以 _DEFAULT_DOCKER_PREFIX 开头的镜像，选择最新的一个（因为命名是有规律的，是sandbox:yymmdd.x格式）
        client = self._get_client()
        images = client.images.list()
        candidate_image_names: list[str] = []
        for image in images:
            for tag in image.tags:
                if tag.startswith(_DEFAULT_DOCKER_PREFIX + ":"):
                    candidate_image_names.append(tag)
        if not candidate_image_names:
            raise RuntimeError(
                f"No Docker images found with prefix '{_DEFAULT_DOCKER_PREFIX}:'. "
                "Please build the sandbox image first."
            )
        candidate_image_names.sort(reverse=True)
        selected_tag = candidate_image_names[0]
        self._logger.info(f"Selected Docker image '{selected_tag}' for sandbox.")
        return selected_tag

    def __init__(
        self,
        image_name: Optional[str] = None,
        proxy_url: Optional[str] = None,
        no_proxy: Optional[str] = None,
        playwright_mcp_host_port_start: Optional[int] = None,
        read_only_mounts: Mapping[str | Path, str] | None = None,
    ):
        docker_volumes = self._normalize_read_only_mounts(read_only_mounts)
        self.client = self._get_client()
        self.image_name = image_name or self._get_default_docker_image_name()
        self.proxy_url = proxy_url
        if self.proxy_url is None:
            self.proxy_url = os.environ.get(
                "SANDBOX_PROXY_URL", self._DEFAULT_PROXY_URL
            )
        self.no_proxy = no_proxy
        if self.no_proxy is None:
            self.no_proxy = os.environ.get("SANDBOX_NO_PROXY", self._DEFAULT_NO_PROXY)
        self.playwright_mcp_host_port = None
        self.bash_shell: Optional["Sandbox.Shell"] = None

        environment = {
            "NO_PROXY": self.no_proxy,
            "no_proxy": self.no_proxy,
            "PLAYWRIGHT_MCP_PORT": str(self._PLAYWRIGHT_MCP_CONTAINER_PORT),
        }
        if self.proxy_url:
            environment.update(
                {
                    "HTTP_PROXY": self.proxy_url,
                    "HTTPS_PROXY": self.proxy_url,
                    "ALL_PROXY": self.proxy_url,
                    "http_proxy": self.proxy_url,
                    "https_proxy": self.proxy_url,
                    "all_proxy": self.proxy_url,
                }
            )

        extra_hosts: dict[str, str] = {}
        proxy_host = urlparse(self.proxy_url).hostname if self.proxy_url else None
        if proxy_host == "host.docker.internal":
            extra_hosts["host.docker.internal"] = "host-gateway"

        published_ports = cast(
            dict[str, int | list[int] | tuple[str, int] | None],
            {
                f"{self._PLAYWRIGHT_MCP_CONTAINER_PORT}/tcp": (
                    "127.0.0.1",
                    None,
                ),
            },
        )

        # 从镜像创建容器
        self.container = self.client.containers.run(
            self.image_name,
            detach=True,
            auto_remove=False,
            mem_limit="2g",
            network="bridge",
            user="sandbox",
            working_dir="/home/sandbox",
            read_only=False,
            ports=published_ports,
            environment=environment,
            extra_hosts=extra_hosts or None,
            volumes=docker_volumes,
        )

        try:
            self.playwright_mcp_url = self._resolve_playwright_mcp_url()
            self._wait_for_playwright_mcp()
        except Exception:
            try:
                self.container.remove(force=True)
            except Exception:
                self._logger.exception("Failed to clean up sandbox after init failure")
            raise
        self._logger.info(
            "Sandbox created with container ID: "
            f"{self.container.id}, Playwright MCP: {self.playwright_mcp_url}"
        )

    @classmethod
    def _get_client(cls):
        if cls._client is None:
            cls._client = build_docker_client()
        return cls._client

    @classmethod
    def get_shared_client(cls):
        return cls._get_client()

    def _resolve_playwright_mcp_url(self) -> str:
        self.container.reload()
        port_info = (
            self.container.attrs.get("NetworkSettings", {})
            .get("Ports", {})
            .get(f"{self._PLAYWRIGHT_MCP_CONTAINER_PORT}/tcp")
        )
        if not port_info:
            raise RuntimeError("Playwright MCP port is not published.")

        host = port_info[0].get("HostIp", "127.0.0.1")
        if host == "0.0.0.0":
            host = "127.0.0.1"
        host_port = port_info[0].get("HostPort")
        if not host_port:
            raise RuntimeError("Playwright MCP host port is missing.")
        self.playwright_mcp_host = host
        self.playwright_mcp_host_port = int(host_port)
        return f"http://{host}:{host_port}/mcp"

    def _wait_for_playwright_mcp(self, timeout: float = 30.0) -> None:
        if self.playwright_mcp_host_port is None:
            raise RuntimeError("Playwright MCP host port is not resolved.")
        deadline = time.time() + timeout
        last_error = ""
        while time.time() < deadline:
            try:
                with socket.create_connection(
                    (self.playwright_mcp_host, self.playwright_mcp_host_port), timeout=2
                ):
                    return
            except OSError as exc:
                last_error = str(exc)
            except Exception as exc:
                last_error = str(exc)
            time.sleep(0.5)

        _, stdout, stderr = self.exec_command(
            "cat /tmp/playwright-mcp.log",
            as_root=True,
        )
        log_output = stderr.strip() or stdout.strip() or "n/a"
        raise RuntimeError(
            "Playwright MCP did not start in time. "
            f"Last probe error: {last_error or 'n/a'}\n"
            f"Playwright MCP log:\n{log_output}"
        )

    class Shell:
        _logger = logging.getLogger(__name__)

        def __init__(self, container_id: str):

            self.PROMPT = "__PROMPT__"  # 设置一个独特的提示符，避免与命令输出混淆

            self.container_id = container_id
            self.container_short_id = container_id[:12]
            self.child = pexpect.spawn(  # type: ignore
                f"docker exec -it {self.container_id} /bin/bash -i",
                encoding="utf-8",
                codec_errors="replace",
            )
            self.child.setecho(False)  # type: ignore
            self.child.sendline("stty -echo")  # type: ignore
            self.child.sendline("bind 'set enable-bracketed-paste off'")  # type: ignore
            self.child.sendline(f'export PS1="{self.PROMPT}"')  # type: ignore

            while True:
                try:
                    self.child.expect(self.PROMPT, timeout=0.1)  # type: ignore
                except pexpect.exceptions.TIMEOUT:
                    break

        def clear_buffer(self):
            try:
                self.child.expect(r".*", timeout=0.01)  # type: ignore
            except pexpect.exceptions.TIMEOUT:
                pass

        def send_command(self, command: str) -> str:
            self.clear_buffer()
            self.child.sendline(command)  # type: ignore
            self.child.expect(self.PROMPT, timeout=300)  # type: ignore
            result = self.child.before  # type: ignore
            if result is None:
                result = ""
            result = cast(str, result)

            self._logger.debug(f"Command: {command}\nResult: {result}")
            # 过滤ansi格式控制符
            result = handle_terminal_output(result)
            return result.strip()

    def run_command(self, command: str) -> str:
        if self.bash_shell is None:
            self.bash_shell = self.Shell(self.container.id)  # type: ignore
        return self.bash_shell.send_command(command)

    def get_workdir(self) -> str:
        return self.run_command("pwd")

    def set_workdir(self, path: str) -> str:
        if self.test_path(path) != "directory":
            return f"Error: Path '{path}' is not a directory."
        self.run_command(f"cd {path}")
        return f"Working directory changed to '{path}'."

    def exec_command(
        self, command: str | list[str], as_root: bool = False, raw_command: bool = False
    ) -> tuple[int, str, str]:
        resolved_command: str | list[str]
        if raw_command:
            resolved_command = command
        elif isinstance(command, str):
            resolved_command = ["/bin/bash", "-lc", command]
        else:
            resolved_command = ["/bin/bash", "-lc", shlex.join(command)]

        # 在容器内执行命令
        exec_log = self.container.exec_run(
            cmd=resolved_command,
            user="root" if as_root else "sandbox",
            demux=True,
            privileged=as_root,
        )
        stdout, stderr = exec_log.output
        stdout = stdout.decode("utf-8", errors="replace") if stdout else ""
        stderr = stderr.decode("utf-8", errors="replace") if stderr else ""

        return (
            exec_log.exit_code,
            stdout,
            stderr,
        )

    @staticmethod
    def _require_absolute_sandbox_path(path: str) -> None:
        if not path.startswith("/"):
            raise ValueError(f"Sandbox path must be absolute: {path}")

    @classmethod
    def _normalize_read_only_mounts(
        cls, read_only_mounts: Mapping[str | Path, str] | None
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
            cls._require_absolute_sandbox_path(normalized_sandbox_dir)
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

    @staticmethod
    def _archive_stream_to_bytes(archive_stream: Iterable[bytes]) -> bytes:
        return b"".join(archive_stream)

    def _get_archive_bytes(self, sandbox_path: str) -> bytes:
        archive_stream, _ = self.container.get_archive(sandbox_path)
        return self._archive_stream_to_bytes(archive_stream)

    def _ensure_directory_exists_in_sandbox(self, sandbox_dir: str) -> None:
        self._require_absolute_sandbox_path(sandbox_dir)
        path_type = self.test_path(sandbox_dir)
        if path_type == "file":
            raise NotADirectoryError(f"Sandbox path is not a directory: {sandbox_dir}")
        if path_type == "directory":
            return

        exit_code, stdout, stderr = self.exec_command(
            ["mkdir", "-p", sandbox_dir],
            as_root=True,
            raw_command=True,
        )
        if exit_code != 0:
            raise RuntimeError(
                f"Failed to create sandbox directory '{sandbox_dir}': "
                f"{stderr or stdout}"
            )

    @classmethod
    def _sanitize_archive_member_name(cls, member_name: str) -> str | None:
        if not member_name:
            raise ValueError("Archive member path must not be empty.")
        if PurePosixPath(member_name).is_absolute():
            raise ValueError(f"Archive member path must be relative: {member_name}")

        parts = PurePosixPath(member_name).parts
        if any(part == ".." for part in parts):
            raise ValueError(
                f"Archive member path must not contain '..': {member_name}"
            )

        normalized_parts = [part for part in parts if part not in ("", ".")]
        if not normalized_parts:
            return None
        return posixpath.join(*normalized_parts)

    @classmethod
    def _sanitize_archive_link_target(
        cls,
        member_name: str,
        link_target: str,
        *,
        is_symlink: bool,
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
            posixpath.join(cls._ARCHIVE_ROOT, link_base_dir, normalized_link_target)
        )
        if (
            posixpath.commonpath([resolved_target, cls._ARCHIVE_ROOT])
            != cls._ARCHIVE_ROOT
        ):
            raise ValueError(
                "Archive link target escapes extraction root: "
                f"{member_name} -> {link_target}"
            )
        return normalized_link_target

    @classmethod
    def _prepare_import_member(cls, member: tarfile.TarInfo) -> tarfile.TarInfo | None:
        normalized_name = cls._sanitize_archive_member_name(member.name)
        if normalized_name is None:
            return None
        if not (member.isfile() or member.isdir() or member.issym() or member.islnk()):
            raise ValueError(f"Unsupported archive member type for '{member.name}'.")

        normalized_member = copy.copy(member)
        normalized_member.name = normalized_name
        normalized_member.uid = cls._SANDBOX_UID
        normalized_member.gid = cls._SANDBOX_GID
        normalized_member.uname = cls._SANDBOX_USER
        normalized_member.gname = cls._SANDBOX_USER
        if member.issym() or member.islnk():
            normalized_member.linkname = cls._sanitize_archive_link_target(
                normalized_name,
                member.linkname,
                is_symlink=member.issym(),
            )
        return normalized_member

    @classmethod
    def _build_put_archive_payload(cls, host_tar_path: str | Path) -> bytes:
        archive_path = Path(host_tar_path)
        tar_buffer = io.BytesIO()
        with tarfile.open(archive_path, mode="r:*") as source_tar:
            with tarfile.open(fileobj=tar_buffer, mode="w") as output_tar:
                for member in source_tar.getmembers():
                    normalized_member = cls._prepare_import_member(member)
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

    def test_path(self, path: str) -> str:
        exit_code, _, _ = self.exec_command(
            f'test -f "{path}"', as_root=True, raw_command=True
        )
        if exit_code == 0:
            return "file"
        exit_code, _, _ = self.exec_command(
            f'test -d "{path}"', as_root=True, raw_command=True
        )
        if exit_code == 0:
            return "directory"
        return "not exist"

    def read_file(self, file_path: str, offset: int, lmt: int) -> str:
        path_type = self.test_path(file_path)
        if path_type == "not exist":
            return "Error: File does not exist."
        elif path_type == "directory":
            return "Error: Path is a directory, not a file."
        else:
            exit_code, stdout, stderr = self.exec_command(
                f'tail -n +{offset} "{file_path}" | head -n {lmt}', as_root=True
            )
            if exit_code != 0:
                return f"Error reading file: {stderr}"
            return stdout

    def get_pdf_page_count(self, abs_path: str) -> int:
        if self.test_path(abs_path) != "file":
            raise ValueError(f"Path '{abs_path}' is not a file or does not exist.")

        exit_code, stdout, stderr = self.exec_command(
            ["pdfinfo", abs_path],
            as_root=True,
            raw_command=True,
        )
        if exit_code != 0:
            raise RuntimeError(f"Error reading PDF metadata: {stderr or stdout}")

        match = re.search(r"^Pages:\s+(\d+)\s*$", stdout, flags=re.MULTILINE)
        if match is None:
            raise RuntimeError("Unable to determine PDF page count.")
        return int(match.group(1))

    def read_pdf(self, file_path: str, start_page: int, end_page: int) -> str:
        path_type = self.test_path(file_path)
        if path_type == "not exist":
            return "Error: File does not exist."
        if path_type == "directory":
            return "Error: Path is a directory, not a file."
        if start_page < 1:
            return "Error: start_page must be greater than or equal to 1."
        if end_page < start_page:
            return "Error: end_page must be greater than or equal to start_page."

        exit_code, stdout, stderr = self.exec_command(
            [
                "pdftotext",
                "-layout",
                "-f",
                str(start_page),
                "-l",
                str(end_page),
                file_path,
                "-",
            ],
            as_root=True,
            raw_command=True,
        )
        if exit_code != 0:
            return f"Error reading PDF: {stderr or stdout}"
        return stdout

    def base64_encode_file(self, abs_path: str) -> str:
        if self.test_path(abs_path) != "file":
            raise ValueError(f"Path '{abs_path}' is not a file or does not exist.")
        exit_code, stdout, stderr = self.exec_command(
            f'base64 -w 0 "{abs_path}"', as_root=True, raw_command=True
        )
        if exit_code != 0:
            raise RuntimeError(f"Error encoding file: {stderr}")
        return stdout.strip()

    def get_file_mime_type(self, abs_path: str) -> str:
        if self.test_path(abs_path) != "file":
            raise ValueError(f"Path '{abs_path}' is not a file or does not exist.")

        exit_code, stdout, stderr = self.exec_command(
            f'file --mime-type -b "{abs_path}"',
            as_root=True,
            raw_command=True,
        )
        if exit_code == 0:
            mime_type = stdout.strip()
            if mime_type:
                return mime_type

        guessed_mime, _ = mimetypes.guess_type(abs_path)
        if guessed_mime:
            return guessed_mime
        if stderr.strip():
            raise RuntimeError(f"Error detecting mime type: {stderr}")
        return "application/octet-stream"

    def get_file_size(self, abs_path: str) -> int:
        if self.test_path(abs_path) != "file":
            raise ValueError(f"Path '{abs_path}' is not a file or does not exist.")
        exit_code, stdout, stderr = self.exec_command(
            f'stat -c%s "{abs_path}"',
            as_root=True,
            raw_command=True,
        )
        if exit_code != 0:
            raise RuntimeError(f"Error getting file size: {stderr}")
        return int(stdout.strip())

    def list_directory(self, abs_path: str) -> str:
        path_type = self.test_path(abs_path)
        if path_type == "not exist":
            return "Error: Directory does not exist."
        elif path_type == "file":
            return "Error: Path is a file, not a directory."
        else:
            exit_code, stdout, stderr = self.exec_command(
                f'ls -A -p "{abs_path}" | cat', as_root=True
            )
            if exit_code != 0:
                return f"Error listing directory: {stderr}"
            return stdout

    def write_file(self, abs_path: str, content: str) -> str:
        if not abs_path.startswith("/"):
            return "Error: Path must be absolute."
        import base64

        base64_content = base64.b64encode(content.encode()).decode()
        # 首先执行touch命令创建一个空文件，以确保路径存在
        command_touch = f'touch "{abs_path}"'
        exit_code, _, stderr = self.exec_command(
            command_touch, as_root=False, raw_command=True
        )
        if exit_code != 0:
            return f"Error creating file: {stderr}"

        # 在容器内执行命令将base64内容写入文件
        command = f'echo "{base64_content}" | base64 -d > "{abs_path}"'
        exit_code, _, stderr = self.exec_command(command)
        if exit_code != 0:
            return f"Error writing file: {stderr}"
        return f"File '{abs_path}' written successfully."

    def extract_tar_to_sandbox(
        self, host_tar_path: str | Path, sandbox_dir: str
    ) -> None:
        self._ensure_directory_exists_in_sandbox(sandbox_dir)
        archive_bytes = self._build_put_archive_payload(host_tar_path)
        success = self.container.put_archive(sandbox_dir, archive_bytes)  # type: ignore
        if not success:
            raise RuntimeError(f"Failed to extract archive into sandbox: {sandbox_dir}")

    def copy_file_from_sandbox(
        self, sandbox_path: str, target_path: str | Path
    ) -> None:
        if self.test_path(sandbox_path) != "file":
            raise FileNotFoundError(f"Sandbox file not found: {sandbox_path}")

        archive_bytes = self._get_archive_bytes(sandbox_path)
        resolved_target_path = Path(target_path)
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:*") as tar:
            members = [member for member in tar.getmembers() if member.isfile()]
            if not members:
                raise FileNotFoundError(f"No file found in archive for {sandbox_path}")
            extracted = tar.extractfile(members[0])
            if extracted is None:
                raise FileNotFoundError(f"Failed to extract {sandbox_path}")
            resolved_target_path.parent.mkdir(parents=True, exist_ok=True)
            with resolved_target_path.open("wb") as fh:
                fh.write(extracted.read())

    def copy_directory_as_tar_from_sandbox(
        self, sandbox_dir: str, target_path: str | Path
    ) -> None:
        self._require_absolute_sandbox_path(sandbox_dir)
        path_type = self.test_path(sandbox_dir)
        if path_type == "not exist":
            raise FileNotFoundError(f"Sandbox directory not found: {sandbox_dir}")
        if path_type != "directory":
            raise NotADirectoryError(f"Sandbox path is not a directory: {sandbox_dir}")

        archive_bytes = self._get_archive_bytes(sandbox_dir)
        resolved_target_path = Path(target_path)
        resolved_target_path.parent.mkdir(parents=True, exist_ok=True)
        with resolved_target_path.open("wb") as fh:
            fh.write(archive_bytes)

    def kill(self):
        if self.bash_shell is not None:
            try:
                self.bash_shell.child.close(force=True)  # type: ignore
            except Exception:
                self._logger.exception("Failed to close sandbox shell cleanly")
            finally:
                self.bash_shell = None
        self.container.kill()
        self.container.remove()

    def short_id(self):
        return self.container.short_id

    def get_playwright_mcp_url(self) -> str:
        return self.playwright_mcp_url
