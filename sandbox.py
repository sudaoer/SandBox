import base64
import logging
import mimetypes
import os
import re
import shlex
from collections.abc import Mapping
from pathlib import Path
from docker import DockerClient
from ..utils import get_local_ip
from ..ConfigMgr.configMgr import (
    get_proxy_port,
    get_no_proxy,
    get_sandbox_docker_image_prefix,
)
from .archive_utils import (
    DEFAULT_ARCHIVE_ROOT,
    DEFAULT_SANDBOX_GID,
    DEFAULT_SANDBOX_UID,
    DEFAULT_SANDBOX_USER,
    copy_directory_as_tar_from_sandbox as copy_directory_as_tar_from_container,
    copy_directory_as_tar_gz_from_sandbox as copy_directory_as_tar_gz_from_container,
    copy_file_from_sandbox as copy_file_from_container,
    extract_tar_to_sandbox as extract_tar_into_container,
    normalize_read_only_mounts,
)
from .docker_runtime import (
    build_docker_client,
    create_sandbox_container,
    get_default_docker_image_name,
    resolve_playwright_mcp_endpoint,
    wait_for_playwright_mcp,
)
from .shell_session import SandboxShell


class Sandbox:
    _logger = logging.getLogger(__name__)
    _client: DockerClient | None = None
    _PLAYWRIGHT_MCP_CONTAINER_PORT = 8931
    _ARCHIVE_ROOT = DEFAULT_ARCHIVE_ROOT
    _SANDBOX_UID = DEFAULT_SANDBOX_UID
    _SANDBOX_GID = DEFAULT_SANDBOX_GID
    _SANDBOX_USER = DEFAULT_SANDBOX_USER

    @staticmethod
    def _default_proxy_url() -> str | None:
        port = get_proxy_port()
        if port is None:
            return None
        return f"http://{get_local_ip()}:{port}"

    def _get_default_docker_image_name(self) -> str:
        return get_default_docker_image_name(
            self._get_client(),
            self._logger,
            image_prefix=get_sandbox_docker_image_prefix(),
        )

    def __init__(
        self,
        image_name: str | None = None,
        proxy_url: str | None = None,
        no_proxy: str | None = None,
        playwright_mcp_host_port_start: int | None = None,
        start_playwright: bool = True,
        read_only_mounts: Mapping[str | Path, str] | None = None,
    ) -> None:
        _ = playwright_mcp_host_port_start
        docker_volumes = normalize_read_only_mounts(read_only_mounts)
        self.client = self._get_client()
        self.image_name = image_name or self._get_default_docker_image_name()
        self.proxy_url = proxy_url
        if self.proxy_url is None:
            self.proxy_url = os.environ.get("SANDBOX_PROXY_URL")
        if self.proxy_url is None:
            self.proxy_url = self._default_proxy_url()
        self.no_proxy = no_proxy
        if self.no_proxy is None:
            self.no_proxy = os.environ.get("SANDBOX_NO_PROXY")
        if self.no_proxy is None:
            self.no_proxy = get_no_proxy()
        self.playwright_enabled = start_playwright
        self.playwright_mcp_host = "127.0.0.1"
        self.playwright_mcp_host_port: int | None = None
        self.playwright_mcp_url: str | None = None
        self.bash_shell: SandboxShell | None = None
        self._shells: list[SandboxShell] = []

        self.container = create_sandbox_container(
            self.client,
            self.image_name,
            proxy_url=self.proxy_url,
            no_proxy=self.no_proxy,
            playwright_mcp_container_port=self._PLAYWRIGHT_MCP_CONTAINER_PORT,
            volumes=docker_volumes,
            start_playwright=self.playwright_enabled,
        )

        try:
            if self.playwright_enabled:
                self.playwright_mcp_url = self._resolve_playwright_mcp_url()
                self._wait_for_playwright_mcp()
        except Exception:
            try:
                self.container.remove(force=True)
            except Exception:
                self._logger.exception("Failed to clean up sandbox after init failure")
            raise
        playwright_state = self.playwright_mcp_url or "disabled"
        self._logger.info(
            "Sandbox created with container ID: "
            f"{self.container.id}, Playwright MCP: {playwright_state}"
        )

    @classmethod
    def _get_client(cls) -> DockerClient:
        if cls._client is None:
            cls._client = build_docker_client()
        return cls._client

    @classmethod
    def get_shared_client(cls) -> DockerClient:
        return cls._get_client()

    def _resolve_playwright_mcp_url(self) -> str:
        endpoint = resolve_playwright_mcp_endpoint(
            self.container,
            playwright_mcp_container_port=self._PLAYWRIGHT_MCP_CONTAINER_PORT,
        )
        self.playwright_mcp_host = endpoint.host
        self.playwright_mcp_host_port = endpoint.host_port
        return endpoint.url

    def _wait_for_playwright_mcp(self, timeout: float = 30.0) -> None:
        if self.playwright_mcp_host_port is None:
            raise RuntimeError("Playwright MCP host port is not resolved.")
        wait_for_playwright_mcp(
            host=self.playwright_mcp_host,
            host_port=self.playwright_mcp_host_port,
            exec_command=self.exec_command,
            timeout=timeout,
        )

    def _ensure_shell_tracking_state(self) -> list[SandboxShell]:
        if not hasattr(self, "bash_shell"):
            self.bash_shell = None
        if not hasattr(self, "_shells"):
            self._shells = []

        default_shell = self.bash_shell
        if default_shell is not None and default_shell not in self._shells:
            self._shells.append(default_shell)
        return self._shells

    def _unregister_shell(self, shell: SandboxShell) -> None:
        shells = self._ensure_shell_tracking_state()
        if shell in shells:
            shells.remove(shell)
        if self.bash_shell is shell:
            self.bash_shell = None

    def create_shell(self) -> SandboxShell:
        assert self.container.id is not None, "Sandbox container is not initialized."
        shell = SandboxShell(
            self.container.id,
            owner=self,
            unregister_callback=self._unregister_shell,
        )
        shells = self._ensure_shell_tracking_state()
        shells.append(shell)
        return shell

    def get_default_shell(self) -> SandboxShell:
        self._ensure_shell_tracking_state()
        if self.bash_shell is None:
            self.bash_shell = self.create_shell()
        return self.bash_shell

    def list_shells(self) -> tuple[SandboxShell, ...]:
        return tuple(self._ensure_shell_tracking_state())

    def run_command(self, command: str) -> str:
        return self.get_default_shell().send_command(command)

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

        exec_log = self.container.exec_run(
            cmd=resolved_command,
            user="root" if as_root else "sandbox",
            demux=True,
            privileged=as_root,
        )
        stdout, stderr = exec_log.output
        decoded_stdout = stdout.decode("utf-8", errors="replace") if stdout else ""
        decoded_stderr = stderr.decode("utf-8", errors="replace") if stderr else ""
        return (exec_log.exit_code, decoded_stdout, decoded_stderr)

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

    def read_file(
        self,
        file_path: str,
        offset: int,
        lmt: int,
        timeout_s: int | None = None,
    ) -> str:
        path_type = self.test_path(file_path)
        if path_type == "not exist":
            return "Error: File does not exist."
        if path_type == "directory":
            return "Error: Path is a directory, not a file."

        read_command = f"tail -n +{offset} -- {shlex.quote(file_path)} | head -n {lmt}"
        command: str | list[str]
        raw_command = False
        if timeout_s is not None:
            command = [
                "timeout",
                str(timeout_s),
                "bash",
                "-lc",
                read_command,
            ]
            raw_command = True
        else:
            command = read_command

        exit_code, stdout, stderr = self.exec_command(
            command,
            as_root=True,
            raw_command=raw_command,
        )
        if timeout_s is not None and exit_code == 124:
            return f"Error: reading file timed out after {timeout_s}s."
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
        if path_type == "file":
            return "Error: Path is a file, not a directory."

        exit_code, stdout, stderr = self.exec_command(
            f'ls -A -p "{abs_path}" | cat', as_root=True
        )
        if exit_code != 0:
            return f"Error listing directory: {stderr}"
        return stdout

    def write_file(self, abs_path: str, content: str) -> str:
        if not abs_path.startswith("/"):
            return "Error: Path must be absolute."

        base64_content = base64.b64encode(content.encode()).decode()
        exit_code, _, stderr = self.exec_command(
            f'touch "{abs_path}"',
            as_root=False,
            raw_command=True,
        )
        if exit_code != 0:
            return f"Error creating file: {stderr}"

        exit_code, _, stderr = self.exec_command(
            f'echo "{base64_content}" | base64 -d > "{abs_path}"'
        )
        if exit_code != 0:
            return f"Error writing file: {stderr}"
        return f"File '{abs_path}' written successfully."

    def extract_tar_to_sandbox(
        self, host_tar_path: str | Path, sandbox_dir: str
    ) -> None:
        extract_tar_into_container(self.container, self, host_tar_path, sandbox_dir)

    def copy_file_from_sandbox(
        self, sandbox_path: str, target_path: str | Path
    ) -> None:
        copy_file_from_container(self.container, self, sandbox_path, target_path)

    def copy_directory_as_tar_from_sandbox(
        self, sandbox_dir: str, target_path: str | Path
    ) -> None:
        copy_directory_as_tar_from_container(
            self.container,
            self,
            sandbox_dir,
            target_path,
        )

    def copy_directory_as_tar_gz_from_sandbox(
        self, sandbox_dir: str, target_path: str | Path
    ) -> None:
        copy_directory_as_tar_gz_from_container(
            self.container,
            self,
            sandbox_dir,
            target_path,
        )

    def kill(self) -> None:
        for shell in tuple(self.list_shells()):
            try:
                shell.close()
            except Exception:
                self._logger.exception("Failed to close sandbox shell cleanly")
        self.bash_shell = None
        self._ensure_shell_tracking_state().clear()
        self.container.kill()
        self.container.remove()

    def short_id(self) -> str:
        return self.container.short_id

    def get_playwright_mcp_url(self) -> str:
        if self.playwright_mcp_url is None:
            raise RuntimeError("Playwright MCP is disabled for this sandbox.")
        return self.playwright_mcp_url
