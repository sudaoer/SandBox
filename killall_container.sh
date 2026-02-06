# docker kill所有容器，注意：会杀死所有容器，包括正在运行的和停止的
docker kill $(docker ps -q)
