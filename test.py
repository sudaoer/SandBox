import sandbox.docker_code_runner


# 加上r后vscode可能会将#号当成注释渲染，但是在字符串中#号是正常的字符，不会被当成注释。
# 所以请忽略vscode的渲染，直接看字符串内容就好。
C_CODE = r"""
#include <stdio.h>
int main() {
    printf("Hello, World!\n");
    return 0;
}
"""
print(C_CODE)

res = sandbox.docker_code_runner.run_c_code(C_CODE)


print(res)