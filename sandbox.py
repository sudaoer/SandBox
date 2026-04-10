import docker
import logging
import pexpect


_client = docker.from_env()
logger = logging.getLogger(__name__)


class Sandbox:
    def __init__(self, image_name: str):
        self.client = _client
        self.image_name = image_name
        # 从镜像创建容器
        self.container = self.client.containers.run(
            image_name,
            detach=True,
            auto_remove=False,
            command="sleep infinity",
            mem_limit="1g",
            network="bridge",
            user="sandbox",
            working_dir="/home/sandbox",
            read_only=False,
        )
        assert self.container.id is not None
        self.bash_shell = self.Shell(self.container.id)
        print(f"Sandbox created with container ID: {self.container.id}")

    class Shell:
        def __init__(self, container_id: str):

            self._logger = logging.getLogger(__name__)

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
            self.child.expect(self.PROMPT)  # type: ignore
            result = self.child.before  # type: ignore

            self._logger.debug(f"Command: {command}\nResult: {result}")
            return result.strip()  # type: ignore

    def run_command(self, command: str) -> str:
        return self.bash_shell.send_command(command)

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

    def write_file(self, file_path: str, content: str):
        import base64

        base64_content = base64.b64encode(content.encode()).decode()
        # 在容器内执行python命令将base64内容写入文件
        command = f"""python3 -c "
import base64
content = base64.b64decode('{base64_content}').decode('utf-8')
with open('{file_path}', 'w') as f:
    f.write(content)
" """
        return self.exec_command(command, as_root=False, raw_command=True)[0] == 0

    def kill(self):
        self.container.kill()
        self.container.remove()

    def short_id(self):
        return self.container.short_id
