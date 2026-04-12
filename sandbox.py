import docker
import logging
import os
import pexpect
import socket
import time
from docker.models.containers import Container  # 为了类型提示
from urllib.parse import urlparse
from typing import Optional

logger = logging.getLogger(__name__)


def handle_ANSI_and_else_format(text: str) -> str:
    # 对于给定的输入（从标准输出读到的字符串），处理ANSI和其他控制符，返回清洗后的文本，让清洗后的文本看起来就和cat命令的输出一样
    lines: list[str] = []

    cursor_line = 0
    cursor_col = 0

    for c in text:
        if c == "\n":
            lines.append("")
            cursor_line += 1
            cursor_col = 0
        elif c == "\r":
            cursor_col = 0
        elif c == "\b":
            if cursor_col > 0:
                cursor_col -= 1
                lines[cursor_line] = (
                    lines[cursor_line][:cursor_col]
                    + lines[cursor_line][cursor_col + 1 :]
                )
        else:
            if cursor_line >= len(lines):
                lines.append("")
            if cursor_col > len(lines[cursor_line]):
                lines[cursor_line] += " " * (cursor_col - len(lines[cursor_line]))
            lines[cursor_line] = (
                lines[cursor_line][:cursor_col] + c + lines[cursor_line][cursor_col:]
            )
            cursor_col += 1
    res = "\n".join(lines)
    import re

    # 处理ANSI转义序列
    ansi_escape = re.compile(r"\x1B[@-_][0-?]*[ -/]*[@-~]")
    res = ansi_escape.sub("", res)

    return res


class Sandbox:
    _logger = logging.getLogger(__name__)
    _client = None
    _playwright_mcp_container_port = 8931
    _default_playwright_mcp_host_port_start = 8931
    _default_proxy_url = "http://host.docker.internal:7890"
    _default_no_proxy = "127.0.0.1,localhost"

    def __init__(
        self,
        image_name: str,
        proxy_url: Optional[str] = None,
        no_proxy: Optional[str] = None,
        playwright_mcp_host_port_start: Optional[int] = None,
    ):
        self.client = self._get_client()
        self.image_name = image_name
        self.proxy_url = proxy_url
        if self.proxy_url is None:
            self.proxy_url = os.environ.get(
                "SANDBOX_PROXY_URL", self._default_proxy_url
            )
        self.no_proxy = no_proxy
        if self.no_proxy is None:
            self.no_proxy = os.environ.get("SANDBOX_NO_PROXY", self._default_no_proxy)
        if playwright_mcp_host_port_start is None:
            port_start_str = os.environ.get("SANDBOX_PLAYWRIGHT_MCP_PORT_START")
            if port_start_str is not None:
                playwright_mcp_host_port_start = int(port_start_str)
            else:
                playwright_mcp_host_port_start = (
                    self._default_playwright_mcp_host_port_start
                )
        self.playwright_mcp_host_port = self._find_available_host_port(
            port_start=playwright_mcp_host_port_start
        )

        environment = {
            "NO_PROXY": self.no_proxy,
            "no_proxy": self.no_proxy,
            "PLAYWRIGHT_MCP_PORT": str(self._playwright_mcp_container_port),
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

        # 从镜像创建容器
        self.container: Container = self.client.containers.run(  # type: ignore
            image_name,
            detach=True,
            auto_remove=False,
            mem_limit="1g",
            network="bridge",
            user="sandbox",
            working_dir="/home/sandbox",
            read_only=False,
            ports={
                f"{self._playwright_mcp_container_port}/tcp": (
                    "127.0.0.1",
                    self.playwright_mcp_host_port,
                ),
            },  # type: ignore
            environment=environment,
            extra_hosts=extra_hosts or None,
        )
        assert type(self.container) == Container  # type: ignore
        assert self.container.id is not None
        self.playwright_mcp_url = self._resolve_playwright_mcp_url()
        self._wait_for_playwright_mcp()
        self.bash_shell = self.Shell(self.container.id)
        print(
            "Sandbox created with container ID: "
            f"{self.container.id}, Playwright MCP: {self.playwright_mcp_url}"
        )

    @classmethod
    def _get_client(cls):
        if cls._client is None:
            cls._client = docker.from_env()
        return cls._client

    @classmethod
    def _find_available_host_port(
        cls, port_start: int, host: str = "127.0.0.1", max_attempts: int = 100
    ) -> int:
        for port in range(port_start, port_start + max_attempts):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    sock.bind((host, port))
                except OSError:
                    continue
                return port
        raise RuntimeError(
            f"No available host port found in range {port_start}-{port_start + max_attempts - 1}."
        )

    def _resolve_playwright_mcp_url(self) -> str:
        self.container.reload()
        port_info = (
            self.container.attrs.get("NetworkSettings", {})
            .get("Ports", {})
            .get(f"{self._playwright_mcp_container_port}/tcp")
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
                f"docker exec -it {self.container_id} /bin/bash -i", encoding="utf-8"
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

            self._logger.debug(f"Command: {command}\nResult: {result}")
            # 过滤ansi格式控制符
            result = handle_ANSI_and_else_format(result)  # type: ignore
            return result.strip()  # type: ignore

    def run_command(self, command: str) -> str:
        return self.bash_shell.send_command(command)

    def get_workdir(self) -> str:
        return self.run_command("pwd")

    def set_workdir(self, path: str) -> str:
        if self.test_path(path) != "directory":
            return f"Error: Path '{path}' is not a directory."
        self.run_command(f"cd {path}")
        return f"Working directory changed to '{path}'."

    def exec_command(
        self, command: str, as_root: bool = False, raw_command: bool = False
    ) -> tuple[int, str, str]:
        # 在容器内执行命令
        exec_log = self.container.exec_run(
            cmd=f"/bin/bash -c '{command}'" if not raw_command else command,
            user="root" if as_root else "sandbox",
            demux=True,
            privileged=as_root,
        )
        stdout, stderr = exec_log.output
        stdout = stdout.decode() if stdout else ""
        stderr = stderr.decode() if stderr else ""

        return (
            exec_log.exit_code,
            stdout,
            stderr,
        )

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

    def list_directory(self, dir_path: str) -> str:
        path_type = self.test_path(dir_path)
        if path_type == "not exist":
            return "Error: Directory does not exist."
        elif path_type == "file":
            return "Error: Path is a file, not a directory."
        else:
            exit_code, stdout, stderr = self.exec_command(
                f'ls -A -p "{dir_path}" | cat', as_root=True
            )
            if exit_code != 0:
                return f"Error listing directory: {stderr}"
            return stdout

    def write_file(self, file_path: str, content: str):
        import base64

        base64_content = base64.b64encode(content.encode()).decode()
        # 在容器内执行python命令将base64内容写入文件
        command = f"""python3 -c "
try:
    import base64
    content = base64.b64decode('{base64_content}').decode('utf-8')
    with open('{file_path}', 'w') as f:
        f.write(content)
        print('\\n__SUCCESS__')
except Exception as e:
    print('\\n__ERROR__ ' + str(e))" """
        res = self.run_command(
            command
        )  # 因为需要在bash的pwd下写文件，所以不能用exec_command，否则路径会出问题
        # 选取有__SUCCESS__或者__ERROR__的行
        for line in res.splitlines():
            if "__SUCCESS__" in line or "__ERROR__" in line:
                return line
        return "Failed to write file."

    def kill(self):
        self.container.kill()
        self.container.remove()

    def short_id(self):
        return self.container.short_id

    def get_playwright_mcp_url(self) -> str:
        return self.playwright_mcp_url
