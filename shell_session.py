# pyright: strict

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any, cast
import pexpect
from .terminal_output import handle_terminal_output


class SandboxShell:
    _logger = logging.getLogger(__name__)
    PROMPT = "__PROMPT__"

    def __init__(
        self,
        container_id: str,
        owner: object | None = None,
        unregister_callback: Callable[[SandboxShell], None] | None = None,
    ) -> None:
        self.container_id = container_id
        self.container_short_id = container_id[:12]
        self.owner = owner
        self._unregister_callback = unregister_callback
        self._closed = False
        self.child: Any = pexpect.spawn(
            f"docker exec -it {self.container_id} /bin/bash -i",
            encoding="utf-8",
            codec_errors="replace",
        )
        self.child.setecho(False)
        self.child.sendline("stty -echo")
        self.child.sendline("bind 'set enable-bracketed-paste off'")
        self.child.sendline(f'export PS1="{self.PROMPT}"')

        while True:
            try:
                self.child.expect(self.PROMPT, timeout=0.1)
            except pexpect.exceptions.TIMEOUT:
                break

    def clear_buffer(self) -> None:
        try:
            self.child.expect(r".*", timeout=0.01)
        except pexpect.exceptions.TIMEOUT:
            pass

    def send_command(self, command: str) -> str:
        self.clear_buffer()
        self.child.sendline(command)
        self.child.expect(self.PROMPT, timeout=300)
        result = self.child.before
        if result is None:
            result = ""
        result = cast(str, result)

        self._logger.debug(f"Command: {command}\nResult: {result}")
        return handle_terminal_output(result).strip()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.child.close(force=True)
        finally:
            if self._unregister_callback is not None:
                self._unregister_callback(self)
