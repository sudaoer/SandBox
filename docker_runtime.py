from __future__ import annotations

# pyright: strict

import logging
import os
import socket
import time
from dataclasses import dataclass
from typing import Protocol, cast
from urllib.parse import urlparse

import docker

from ..ConfigMgr.configMgr import (
    get_sandbox_max_pool_size,
    get_sandbox_mem_limit,
)

_DEFAULT_DOCKER_PREFIX = "sandbox"

DockerPortBinding = int | list[int] | tuple[str, int] | None
DockerPortBindings = dict[str, DockerPortBinding]
DockerCommand = list[str] | str


class ExecCommand(Protocol):
    def __call__(
        self,
        command: str | list[str],
        as_root: bool = False,
        raw_command: bool = False,
    ) -> tuple[int, str, str]: ...


@dataclass(frozen=True)
class PlaywrightMcpEndpoint:
    host: str
    host_port: int
    url: str


def get_docker_max_pool_size() -> int:
    raw_value = os.environ.get("SANDBOX_DOCKER_MAX_POOL_SIZE")
    if raw_value is not None:
        try:
            return max(1, int(raw_value))
        except ValueError:
            pass
    return get_sandbox_max_pool_size()


from docker import DockerClient


def build_docker_client() -> DockerClient:
    return docker.from_env(max_pool_size=get_docker_max_pool_size())


def get_default_docker_image_name(
    client: DockerClient,
    logger: logging.Logger,
    *,
    image_prefix: str = _DEFAULT_DOCKER_PREFIX,
) -> str:
    candidate_image_names: list[str] = []
    for image in client.images.list():
        for tag in image.tags:
            #如果以指定前缀开头且冒号后面第一个是数字
            if tag.startswith(image_prefix + ":") and len(tag) > len(image_prefix) + 1 and tag[len(image_prefix) + 1].isdigit():
                candidate_image_names.append(tag)
    if not candidate_image_names:
        raise RuntimeError(
            f"No Docker images found with prefix '{image_prefix}:'. "
            "Please build the sandbox image first."
        )
    candidate_image_names.sort(reverse=True)
    selected_tag = candidate_image_names[0]
    logger.info(f"Selected Docker image '{selected_tag}' for sandbox.")
    return selected_tag


def build_container_environment(
    proxy_url: str | None,
    no_proxy: str,
    *,
    playwright_mcp_container_port: int | None,
) -> dict[str, str]:
    environment = {
        "NO_PROXY": no_proxy,
        "no_proxy": no_proxy,
    }
    if playwright_mcp_container_port is not None:
        environment["PLAYWRIGHT_MCP_PORT"] = str(playwright_mcp_container_port)
    if proxy_url:
        environment.update(
            {
                "HTTP_PROXY": proxy_url,
                "HTTPS_PROXY": proxy_url,
                "ALL_PROXY": proxy_url,
                "http_proxy": proxy_url,
                "https_proxy": proxy_url,
                "all_proxy": proxy_url,
            }
        )
    return environment


def build_extra_hosts(proxy_url: str | None) -> dict[str, str] | None:
    extra_hosts: dict[str, str] = {}
    proxy_host = urlparse(proxy_url).hostname if proxy_url else None
    if proxy_host == "host.docker.internal":
        extra_hosts["host.docker.internal"] = "host-gateway"
    return extra_hosts or None


def build_published_ports(
    playwright_mcp_container_port: int | None,
) -> DockerPortBindings | None:
    if playwright_mcp_container_port is None:
        return None
    return {f"{playwright_mcp_container_port}/tcp": None}


def build_container_command(*, start_playwright: bool) -> DockerCommand | None:
    if start_playwright:
        return None
    return ["/bin/bash", "-lc", "exec sleep infinity"]


from docker.models.containers import Container


def create_sandbox_container(
    client: DockerClient,
    image_name: str,
    proxy_url: str | None,
    no_proxy: str,
    playwright_mcp_container_port: int,
    volumes: dict[str, dict[str, str]] | None,
    start_playwright: bool = True,
) -> Container:
    published_ports = build_published_ports(
        playwright_mcp_container_port if start_playwright else None
    )
    command = build_container_command(start_playwright=start_playwright)
    environment = build_container_environment(
        proxy_url,
        no_proxy,
        playwright_mcp_container_port=(
            playwright_mcp_container_port if start_playwright else None
        ),
    )
    extra_hosts = build_extra_hosts(proxy_url)

    if command is None:
        return client.containers.run(
            image_name,
            detach=True,
            auto_remove=False,
            mem_limit=get_sandbox_mem_limit(),
            network="bridge",
            user="sandbox",
            working_dir="/home/sandbox",
            read_only=False,
            ports=published_ports,
            environment=environment,
            extra_hosts=extra_hosts,
            volumes=volumes,
        )

    return client.containers.run(
        image_name,
        detach=True,
        auto_remove=False,
        mem_limit=get_sandbox_mem_limit(),
        network="bridge",
        user="sandbox",
        working_dir="/home/sandbox",
        read_only=False,
        ports=published_ports,
        environment=environment,
        extra_hosts=extra_hosts,
        volumes=volumes,
        command=command,
    )


def resolve_playwright_mcp_endpoint(
    container: Container,
    *,
    playwright_mcp_container_port: int,
) -> PlaywrightMcpEndpoint:
    container.reload()
    port_info = (
        container.attrs.get("NetworkSettings", {})
        .get("Ports", {})
        .get(f"{playwright_mcp_container_port}/tcp")
    )
    if not port_info:
        raise RuntimeError("Playwright MCP port is not published.")

    first_port_info = cast(dict[str, object], port_info[0])
    host = str(first_port_info.get("HostIp", "127.0.0.1"))
    if host == "0.0.0.0":
        host = "127.0.0.1"
    host_port_raw = first_port_info.get("HostPort")
    if not host_port_raw:
        raise RuntimeError("Playwright MCP host port is missing.")
    host_port = int(str(host_port_raw))
    return PlaywrightMcpEndpoint(
        host=host,
        host_port=host_port,
        url=f"http://{host}:{host_port}/mcp",
    )


def wait_for_playwright_mcp(
    *,
    host: str,
    host_port: int,
    exec_command: ExecCommand,
    timeout: float = 30.0,
) -> None:
    deadline = time.time() + timeout
    last_error = ""
    while time.time() < deadline:
        try:
            with socket.create_connection((host, host_port), timeout=2):
                return
        except OSError as exc:
            last_error = str(exc)
        except Exception as exc:
            last_error = str(exc)
        time.sleep(0.5)

    _, stdout, stderr = exec_command(
        "cat /tmp/playwright-mcp.log",
        as_root=True,
    )
    log_output = stderr.strip() or stdout.strip() or "n/a"
    raise RuntimeError(
        "Playwright MCP did not start in time. "
        f"Last probe error: {last_error or 'n/a'}\n"
        f"Playwright MCP log:\n{log_output}"
    )
