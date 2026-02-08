import time
from openai import OpenAI
from sandbox import docker_sandbox_manager
import json
import httpx
import os
import logging
from openai.types.chat.chat_completion_message import ChatCompletionMessage
from typing import Any

IMAGE_NAME = "sandbox:260208.4"
USE_PROXY = True
HTTP_PROXY = "http://127.0.0.1:7890"

_client = httpx.Client(proxy=HTTP_PROXY) if USE_PROXY else None

# 删除root logger的所有handler避免重复输出日志
logging.getLogger().handlers.clear()

# 日志的时间格式设置为HH:MM:SS，日志级别设置为WARNING，日志格式设置为时间-日志级别-消息
logging.basicConfig(
    level=logging.WARNING,
    format="%(asctime)s - %(levelname)s - %(message)s",
    datefmt="%H:%M:%S",
)

logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)
os.makedirs("logs", exist_ok=True)
logger.addHandler(logging.FileHandler(f"logs/agent{time.strftime('%Y%m%d%H%M%S')}.log"))
# 设置logger的格式
formatter = logging.Formatter(
    "%(asctime)s - %(levelname)s - %(message)s", datefmt="%H:%M:%S"
)
for handler in logger.handlers:
    handler.setFormatter(formatter)


def debug(message: str):
    lines = message.splitlines()
    for line in lines:
        if line.strip():  # 只记录非空行
            logger.debug(line)


def info(message: str):
    lines = message.splitlines()
    for line in lines:
        if line.strip():  # 只记录非空行
            logger.info(line)


# 拥有function call能力的agent，能够向沙箱写文件，执行命令，并获取输出结果
class Agent:
    def __init__(
        self, end_point: str = "https://api.deepseek.com", model: str = "deepseek-chat"
    ):
        self.end_point = end_point
        self.model = model
        with open("config.json", "r") as f:
            config = json.load(f)
        self.api_key = None
        for item in config.get("endpoint-apikey-map", []):
            if self.end_point in item.get("endpoint", []):
                self.api_key = item["apikey"]
                break
        if self.api_key is None:
            raise ValueError(f"No API key found for endpoint {self.end_point}")

        self.openai_client = OpenAI(
            api_key=self.api_key, base_url=self.end_point, http_client=_client
        )

        self.sandbox: docker_sandbox_manager.DockerSandbox = (
            docker_sandbox_manager.create_sandbox(IMAGE_NAME)
        )

        self.system_instruction = "你是一个AI智能助手。你有一个沙箱环境，普通用户的用户名为sandbox，沙箱的pwd固定为/home/sandbox。每次执行命令是独立的，环境变量不会保存。可以向沙箱写文件，执行命令，并获取输出结果。请在有需要使用时再用。"
        self.message = None
        self.tools: list[dict[str, str | dict[str, Any]]] = [
            {
                "type": "function",
                "function": {
                    "name": "write_file",
                    "description": "Write one file to the sandbox environment. You should provide the file name and content.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "file_path": {
                                "type": "string",
                                "description": "The path of the file to write in the sandbox environment.",
                            },
                            "content": {
                                "type": "string",
                                "description": "The contents to write to the file.",
                            },
                        },
                        "required": ["file_path", "content"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "run_command",
                    "description": "Run a command as normal user or root in the sandbox environment. The output will be returned. You should provide the command to run. We don't support interactive commands. Every command is independent, the environment will not be changed by previous commands. If you want to run multiple commands and the environment needs to be changed, you can write a shell script and run it.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "command": {
                                "type": "string",
                                "description": "The command to run in the sandbox environment. For example, 'python main.py' will run the main.py file using Python.",
                            },
                            "as_root": {
                                "type": "boolean",
                                "description": "Whether to run the command as root. Default is false, which means to run as normal user.",
                            },
                        },
                        "required": ["command"],
                    },
                },
            },
        ]

    # 先在主机端将文件写到/tmp/docker_sandbox_{sandbox_id}_目录下，然后在沙箱里用命令把文件从/sandbox移动到目标位置，这样可以避免权限问题导致写文件失败
    def write_file(self, file_path: str, content: str) -> str:

        if type(file_path) != str or type(content) != str:
            return f"Error: file_path and content should be strings. Got {type(file_path)} and {type(content)}. No file is written."
        debug(f"Write file at path: {file_path} with content length: {len(content)}")
        filename = os.path.basename(file_path)
        self.sandbox.files.write(filename, content)

        bare_path = os.path.dirname(file_path)
        if bare_path:
            self.run_command(f"mkdir -p {bare_path}")
        self.run_command(f"mv /sandbox/{filename} {file_path}")

        

        return f"File {file_path} written successfully."

    def run_command(self, command: str, as_root: bool = False) -> tuple[str, str]:

        tree_res = self.sandbox.commands.run("tree")
        debug(f"Sandbox file system:\n{tree_res.stdout}")

        debug(f"Run command: \"{command}\" as {'root' if as_root else 'sandbox'}")
        if as_root:
            res = self.sandbox.commands.run(command, _user="root")
        else:
            res = self.sandbox.commands.run(command)
        #debug输出stdout和stderr，如果stdout和stderr都为空则输出"is empty"
        debug_msg = "Command result "
        if res.stdout and res.stdout != "":
            debug_msg += f"stdout:\n{res.stdout}\n"
        if res.stderr and res.stderr != "":
            debug_msg += f"stderr:\n{res.stderr}\n"
        if debug_msg == "Command result ":
            debug_msg += "is empty."
        
        debug(debug_msg)

        tree_res = self.sandbox.commands.run("tree")
        debug(f"Sandbox file system:\n{tree_res.stdout}")

        return (res.stdout, res.stderr)

    def send_message(self, messages) -> ChatCompletionMessage:
        response = self.openai_client.chat.completions.create(
            model=self.model, messages=messages, tools=self.tools, max_tokens=8192
        )
        return response.choices[0].message

    # 处理单次工具调用，返回工具调用的结果
    def handle_tool_calls(self, message: ChatCompletionMessage):
        if not message.tool_calls:
            return None

        if len(message.tool_calls) > 1:
            raise ValueError("Only one tool call is supported at a time.")
        tool = message.tool_calls[0]
        tool_name: str = tool.function.name
        tool_args_str: str = tool.function.arguments

        info(f"ToolCall>\t {tool_name} with arguments {tool_args_str}")
        try:
            tool_args = json.loads(tool_args_str)
        except json.JSONDecodeError as e:
            return f"Error decoding JSON arguments: {e}"
        toolcall_result = ""
        if tool_name == "write_file":
            file_path = tool_args["file_path"]
            content = tool_args["content"]
            toolcall_result = self.write_file(file_path, content)
        elif tool_name == "run_command":
            command = tool_args["command"]
            as_root = tool_args.get("as_root", False)
            output = self.run_command(command, as_root=as_root)
            toolcall_result = f"stdout:\n{output[0]}"
            if toolcall_result.endswith("\n"):
                toolcall_result = toolcall_result[:-1]
            if output[1] and output[1] != "":
                toolcall_result += f"\nstderr:\n{output[1]}"
        else:
            raise ValueError(f"Unknown tool {tool_name}")
        print(f"ToolCall Result>\t {toolcall_result}")
        return toolcall_result

    def chat(self, user_message: str):
        if self.message is None:
            messages = [{"role": "system", "content": self.system_instruction}]
            info(f"System>\t {self.system_instruction}")
        else:
            messages = self.message

        messages.append({"role": "user", "content": user_message})
        info(f"User>\t {user_message}")
        # 发送消息并处理工具调用
        msg = self.send_message(messages)
        info(f"Assistant>\t {msg.content}")
        messages.append(msg)
        while msg.tool_calls:
            toolcall_result = self.handle_tool_calls(msg)
            if toolcall_result is None:
                break
            info(f"Tool>\t {toolcall_result}")
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": msg.tool_calls[0].id,
                    "content": toolcall_result,
                }
            )
            msg = self.send_message(messages)
            info(f"Assistant>\t {msg.content}")
            messages.append(msg)
        self.message = messages
        return msg.content


END_POINT = "https://api.deepseek.com"
MODEL = "deepseek-chat"


def main():
    agent = Agent(end_point=END_POINT, model=MODEL)
    agent.chat(
        "请编写一个解释执行riscv32im bin文件的c++程序，你应当编写多个文件并用make或者cmake进行构建，程序要求读入一个.bin riscv32im裸机程序，内部程序通过向指定内存地址写数据（mmio方式）进行输出，你需要自己设定模拟cpu的pc起始、内存大小、mmio地址等参数，并为自己编写的程序编译测试用例。你可以安装必要的软件包。"
    )
    assert agent.sandbox.container is not None
    print("Docker id is:", agent.sandbox.container.id)
    print("You can exec into the sandbox with:")
    print(f"docker exec -it {agent.sandbox.container.short_id} /bin/bash")


def test():
    agent = Agent(end_point=END_POINT, model=MODEL)

    agent.write_file("/home/sandbox/123123123/test.txt", "Hello, sandbox!")

    agent.write_file(
        "main.c",
        """
#include <stdio.h>
//向标准输出文件和标准错误文件描述符写数据
int main(){
    printf("This is stdout.\\n");
    fprintf(stderr, "This is stderr.\\n");
    return 0;
}
""",
    )

    agent.write_file("/sandbox/t.txt", "123123123")

    commands = ["id", "ls", "cat 123123123/test.txt", "gcc main.c -o main", "./main"]

    for cmd in commands:
        stdout, stderr = agent.run_command(cmd)


import sys

if __name__ == "__main__":
    logging.basicConfig(
        level=logging.DEBUG, format="%(asctime)s - %(levelname)s - %(message)s"
    )
    if len(sys.argv) > 1 and sys.argv[1] == "test":
        test()
    else:
        main()
