from openai import OpenAI
from sandbox import docker_sandbox_manager
import json


# 拥有function call能力的agent，能够向沙箱写文件，执行命令，并获取输出结果
class Agent:
    def __init__(
        self, end_point: str = "https://api.deepseek.com", model: str = "deepseek-chat"
    ):
        self.end_point = end_point
        self.model = model
        with open("config.json", "r") as f:
            config = json.load(f)
        self.api_key = config.get("openai-api-key")

        self.openai_client = OpenAI(api_key=self.api_key, base_url=self.end_point)

        self.sandbox: docker_sandbox_manager.DockerSandbox = (
            docker_sandbox_manager.create_sandbox()
        )

        self.system_instruction = "You are an agent that can write files and run commands in a sandbox environment."
        self.message = None
        self.tools = [
            {
                "type": "function",
                "function": {
                    "name": "write_file",
                    "description": "Write a file to the sandbox environment. You Should provide the file path and content.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "file_path": {
                                "type": "string",
                                "description": "The path of the file to write in the sandbox environment. For example, 'main.py' will create a file named main.py at /sandbox/main.py",
                            },
                            "content": {
                                "type": "string",
                                "description": "The content to write to the file.",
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
                    "description": "Run a command in the sandbox environment. The stdout and stderr will be return. You should provide the command to run. We don't support interactive commands.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "command": {
                                "type": "string",
                                "description": "The command to run in the sandbox environment. For example, 'python main.py' will run the main.py file using Python.",
                            }
                        },
                        "required": ["command"],
                    },
                },
            },
        ]

    def write_file(self, file_path: str, content: str):
        self.sandbox.files.write(file_path, content)
        return f"File {file_path} written successfully."

    def run_command(self, command: str) -> tuple[str, str]:
        res = self.sandbox.commands.run(command)
        return res.stdout, res.stderr

    def send_message(self, messages):
        response = self.openai_client.chat.completions.create(
            model=self.model, messages=messages, tools=self.tools
        )
        return response.choices[0].message

    # 处理单次工具调用，返回工具调用的结果
    def handle_tool_calls(self, message):
        if not message.tool_calls:
            return None
        tool = message.tool_calls[0]
        tool_name = tool.function.name
        tool_args = tool.function.arguments

        print(f"ToolCall>\t name: {tool_name}, args: {tool_args}")

        tool_args = json.loads(tool_args) if isinstance(tool_args, str) else tool_args
        toolcall_result = ""
        if tool_name == "write_file":
            file_path = tool_args["file_path"]
            content = tool_args["content"]
            toolcall_result = self.write_file(file_path, content)
        elif tool_name == "run_command":
            command = tool_args["command"]
            stdout, stderr = self.run_command(command)
            toolcall_result = f"stdout:\n{stdout}\nstderr:\n{stderr}"
        else:
            raise ValueError(f"Unknown tool {tool_name}")
        print(f"ToolCall Result>\t {toolcall_result}")
        return toolcall_result

    def chat(self, user_message):
        if self.message is None:
            messages = [{"role": "system", "content": self.system_instruction}]
            print(f"System>\t {self.system_instruction}")
        else:
            messages = self.message

        messages.append({"role": "user", "content": user_message})
        print(f"User>\t {user_message}")
        # 发送消息并处理工具调用
        msg = self.send_message(messages)
        print(f"Model>\t {msg.content}")
        messages.append(msg)
        while msg.tool_calls:
            toolcall_result = self.handle_tool_calls(msg)
            if toolcall_result is None:
                break
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": msg.tool_calls[0].id,
                    "content": toolcall_result,
                }
            )
            msg = self.send_message(messages)
            print(f"Model>\t {msg.content}")
            messages.append(msg)
        self.message = messages
        return msg.content


def main():
    agent = Agent()
    agent.chat(
        "请编写一个c程序，计算斐波那契数列的第10000项，并编译执行它，然后将结果返回给我。"
    )


if __name__ == "__main__":
    main()
