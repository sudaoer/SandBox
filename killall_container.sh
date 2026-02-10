# docker kill所有容器，注意：会杀死所有容器，包括正在运行的和停止的
docker kill $(docker ps -q)
docker rm $(docker ps -a -q)  # 删除所有容器
rm -rf /tmp/docker_sandbox_*  # 删除所有沙箱的临时目录