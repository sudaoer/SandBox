import docker
import logging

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
            security_opt=["no-new-privileges:true"],
            cap_drop=["ALL"],
            cap_add=["CHOWN", "SETUID", "SETGID"],
            read_only=False,
        )
        print(f"Sandbox created with container ID: {self.container.id}")

    def run_command(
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
        return self.run_command(command, as_root=False, raw_command=True)[0] == 0

    def kill(self):
        self.container.kill()
        self.container.remove()

    def short_id(self):
        return self.container.short_id
