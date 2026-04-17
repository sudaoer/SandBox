FROM mcr.microsoft.com/playwright:v1.59.1-noble

ARG SANDBOX_HTTP_PROXY=
ARG SANDBOX_HTTPS_PROXY=
ARG SANDBOX_ALL_PROXY=

ENV HTTP_PROXY=${SANDBOX_HTTP_PROXY} \
    HTTPS_PROXY=${SANDBOX_HTTPS_PROXY} \
    ALL_PROXY=${SANDBOX_ALL_PROXY} \
    http_proxy=${SANDBOX_HTTP_PROXY} \
    https_proxy=${SANDBOX_HTTPS_PROXY} \
    all_proxy=${SANDBOX_ALL_PROXY} \
    NO_PROXY=127.0.0.1,localhost \
    no_proxy=127.0.0.1,localhost \
    PLAYWRIGHT_MCP_PORT=8931

# 安装必要的软件包
RUN apt update && apt install -y \
    build-essential \
    cmake \
    g++ \
    clang \
    cppcheck \
    python3 \
    python3-pip \
    python3-venv \
    curl \
    wget \
    git \
    ninja-build \
    sudo \
    tree \
    ripgrep \
    vim \
    nano \
    less \
    jq \
    zip \
    unzip \
    p7zip-full \
    xz-utils \
    file \
    poppler-utils \
    rsync \
    procps \
    psmisc \
    lsof \
    strace \
    net-tools \
    iputils-ping \
    dnsutils \
    ca-certificates && \
    apt clean && rm -rf /var/lib/apt/lists/*

RUN if [ -n "${HTTP_PROXY}" ]; then npm config set proxy "${HTTP_PROXY}"; fi && \
    if [ -n "${HTTPS_PROXY}" ]; then npm config set https-proxy "${HTTPS_PROXY}"; fi && \
    npm install -g @playwright/mcp pyright && \
    npm cache clean --force

RUN python3 -m pip install --break-system-packages bandit

#创建python到python3的符号链接
RUN ln -s /usr/bin/python3 /usr/bin/python

#干掉原来的uid1000用户，创建新的uid gid1000用户sandbox
RUN userdel -r $(getent group 1000 | cut -d: -f1) && \
    useradd -m -u 1000 -s /bin/bash sandbox

#允许用户免密sudo执行命令
RUN echo "sandbox ALL=(ALL) NOPASSWD:ALL" >> /etc/sudoers

USER sandbox
WORKDIR /home/sandbox
EXPOSE 8931
#设置默认命令
CMD ["/bin/bash", "-lc", "PLAYWRIGHT_PROXY_ARG=\"\"; if [ -n \"${HTTP_PROXY}\" ]; then PLAYWRIGHT_PROXY_ARG=\"--proxy-server ${HTTP_PROXY}\"; fi; nohup playwright-mcp --host 0.0.0.0 --allowed-hosts '*' --headless --browser chromium --no-sandbox --port ${PLAYWRIGHT_MCP_PORT} ${PLAYWRIGHT_PROXY_ARG} > /tmp/playwright-mcp.log 2>&1 & exec sleep infinity"]
