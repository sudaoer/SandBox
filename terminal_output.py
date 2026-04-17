# pyright: strict

from dataclasses import dataclass, field


@dataclass
class _TerminalBuffer:
    lines: list[list[str]] = field(default_factory=lambda: [[]])
    cursor_line: int = 0
    cursor_col: int = 0
    saved_cursor: tuple[int, int] | None = None

    def ensure_line(self, index: int) -> None:
        while len(self.lines) <= index:
            self.lines.append([])

    def ensure_col(self, line_index: int, col_index: int) -> None:
        self.ensure_line(line_index)
        while len(self.lines[line_index]) < col_index:
            self.lines[line_index].append(" ")

    def put_char(self, char: str) -> None:
        self.ensure_col(self.cursor_line, self.cursor_col)
        if self.cursor_col == len(self.lines[self.cursor_line]):
            self.lines[self.cursor_line].append(char)
        else:
            self.lines[self.cursor_line][self.cursor_col] = char
        self.cursor_col += 1

    def erase_in_line(self, mode: int) -> None:
        self.ensure_line(self.cursor_line)
        line = self.lines[self.cursor_line]
        if mode == 0:
            del line[self.cursor_col :]
        elif mode == 1:
            end = min(self.cursor_col + 1, len(line))
            for idx in range(end):
                line[idx] = " "
        elif mode == 2:
            self.lines[self.cursor_line] = []
            self.cursor_col = 0

    def erase_in_display(self, mode: int) -> None:
        if mode == 2:
            self.lines = [[]]
            self.cursor_line = 0
            self.cursor_col = 0
            return
        if mode == 0:
            self.erase_in_line(0)
            for idx in range(self.cursor_line + 1, len(self.lines)):
                self.lines[idx] = []
        elif mode == 1:
            self.erase_in_line(1)
            for idx in range(self.cursor_line):
                self.lines[idx] = []

    def handle_csi(self, command: str, params: list[int]) -> None:
        if command == "A":
            self.cursor_line = max(0, self.cursor_line - (params[0] or 1))
        elif command == "B":
            self.cursor_line += params[0] or 1
            self.ensure_line(self.cursor_line)
        elif command == "C":
            self.cursor_col += params[0] or 1
        elif command == "D":
            self.cursor_col = max(0, self.cursor_col - (params[0] or 1))
        elif command == "E":
            self.cursor_line += params[0] or 1
            self.cursor_col = 0
            self.ensure_line(self.cursor_line)
        elif command == "F":
            self.cursor_line = max(0, self.cursor_line - (params[0] or 1))
            self.cursor_col = 0
        elif command == "G":
            self.cursor_col = max(0, (params[0] or 1) - 1)
        elif command in {"H", "f"}:
            row = (params[0] or 1) - 1
            col = ((params[1] if len(params) > 1 else 1) or 1) - 1
            self.cursor_line = max(0, row)
            self.cursor_col = max(0, col)
            self.ensure_line(self.cursor_line)
        elif command == "J":
            self.erase_in_display(params[0] if params else 0)
        elif command == "K":
            self.erase_in_line(params[0] if params else 0)
        elif command == "s":
            self.saved_cursor = (self.cursor_line, self.cursor_col)
        elif command == "u" and self.saved_cursor is not None:
            self.cursor_line, self.cursor_col = self.saved_cursor
            self.ensure_line(self.cursor_line)

    def render(self) -> str:
        return "\n".join("".join(line).rstrip() for line in self.lines).rstrip()


def handle_terminal_output(text: str) -> str:
    # Replays a minimal subset of terminal control sequences so progress bars
    # and redraw-heavy tools collapse to their final visible screen state.
    buffer = _TerminalBuffer()
    i = 0
    text_len = len(text)

    while i < text_len:
        char = text[i]
        if char == "\x1b":
            if i + 1 >= text_len:
                break
            next_char = text[i + 1]
            if next_char == "[":
                j = i + 2
                while j < text_len and not ("@" <= text[j] <= "~"):
                    j += 1
                if j >= text_len:
                    break
                command = text[j]
                raw_params = text[i + 2 : j]
                cleaned_params = raw_params.lstrip("?")
                params = (
                    [int(part) if part else 0 for part in cleaned_params.split(";")]
                    if cleaned_params
                    else [0]
                )
                buffer.handle_csi(command, params)
                i = j + 1
                continue
            if next_char == "]":
                j = i + 2
                while j < text_len:
                    if text[j] == "\x07":
                        j += 1
                        break
                    if text[j] == "\x1b" and j + 1 < text_len and text[j + 1] == "\\":
                        j += 2
                        break
                    j += 1
                i = j
                continue
            i += 2
            continue
        if char == "\n":
            buffer.cursor_line += 1
            buffer.cursor_col = 0
            buffer.ensure_line(buffer.cursor_line)
        elif char == "\r":
            buffer.cursor_col = 0
        elif char == "\b":
            buffer.cursor_col = max(0, buffer.cursor_col - 1)
        elif char == "\t":
            next_tab_stop = ((buffer.cursor_col // 8) + 1) * 8
            while buffer.cursor_col < next_tab_stop:
                buffer.put_char(" ")
        elif ord(char) >= 32:
            buffer.put_char(char)
        i += 1

    return buffer.render()
