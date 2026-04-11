FROM mcr.microsoft.com/playwright:v1.59.1-noble
# 安装必要的软件包
RUN apt update && apt install -y \
    build-essential \
    cmake \
    g++ \
    clang \
    python3 \
    python3-pip \
    curl \
    git \
    ninja-build \
    sudo \
    tree

#创建/sandbox
RUN mkdir -p /sandbox

#创建python到python3的符号链接
RUN ln -s /usr/bin/python3 /usr/bin/python

#干掉原来的uid1000用户，创建新的uid gid1000用户sandbox
RUN userdel -r $(getent group 1000 | cut -d: -f1) && \
    useradd -m -u 1000 -s /bin/bash sandbox


#允许用户免密sudo执行命令
RUN echo "sandbox ALL=(ALL) NOPASSWD:ALL" >> /etc/sudoers


#创建必要的目录并设置权限
RUN mkdir -p /sandbox && chown -R sandbox:sandbox /sandbox

#安装rg，放在这一行是为了复用先前的层

RUN apt install ripgrep -y

USER sandbox
WORKDIR /home/sandbox
#设置默认命令
CMD ["/bin/bash"]