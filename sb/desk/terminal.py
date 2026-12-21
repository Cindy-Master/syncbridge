"""对话台的本机 Windows 终端。调用方从对话记录取 cwd，按对话和编号管理。

输出是未经解释的 VT 文本，包括控制序列。回放时渲染端应禁用自动应答和
剪贴板等副作用。这里只保留内存历史，不执行输出，也不向终端自动回写。
"""
from __future__ import annotations

import codecs
import ctypes as ct
import os
import threading
import time
from collections import deque
from contextlib import ExitStack
from ctypes import wintypes as w
from pathlib import Path
from queue import Queue


class Scrollback:
    """按 LF 分行，未结束的末行也占一行。按 UTF-8 字节计费。"""

    def __init__(self, max_lines=5000, max_bytes=8 * 1024 * 1024):
        if max_lines < 1 or max_bytes < 1:
            raise ValueError("终端历史上限必须为正数")
        self._lines = deque()
        self._size = 0
        self._max_lines = max_lines
        self._max_bytes = max_bytes
        # 只索引输出块的绝对字节位置，文本仍只存一份，随回滚缓冲一起裁剪。
        self._starts = deque()
        self._total = self._seq = 0

    def append(self, text: str):
        data = text.encode("utf-8")
        if not data:
            return
        self._seq += 1
        self._starts.append(self._total)
        self._total += len(data)
        start = 0
        while start < len(data):
            end = data.find(b"\n", start) + 1 or len(data)
            if not self._lines or self._lines[-1].endswith(b"\n"):
                self._lines.append(bytearray())
            self._lines[-1].extend(data[start:end])
            self._size += end - start
            start = end
            while len(self._lines) > self._max_lines or self._size > self._max_bytes:
                first = self._lines[0]
                cut = self._size - self._max_bytes
                if len(self._lines) > self._max_lines or cut >= len(first):
                    self._size -= len(self._lines.popleft())
                    continue
                # 跳过截断字符剩余的 UTF-8 续字节。
                while cut < len(first) and first[cut] & 0xC0 == 0x80:
                    cut += 1
                del first[:cut]
                self._size -= cut
                if not first:
                    self._lines.popleft()
        while len(self._starts) > 1 and self._starts[1] <= self._total - self._size:
            self._starts.popleft()

    def snapshot(self) -> str:
        return b"".join(self._lines).decode("utf-8")

    def chunks_after(self, after):
        # 首块可能只剩后半段。需要该块的续读也必须重置。
        base = self._total - self._size
        oldest_cursor = self._seq - len(self._starts)
        if self._starts and self._starts[0] < base:
            oldest_cursor += 1
        reset = after != 0 and not oldest_cursor <= after <= self._seq
        count = len(self._starts) if reset or after == 0 else self._seq - after
        if not count:
            return [], reset
        # 增量请求只复制所需的末尾几行，避免每次按键都复制整份历史。
        start = max(base, self._starts[-count])
        remaining = self._total - start
        tail = []
        for line in reversed(self._lines):
            tail.append(line[-remaining:])
            remaining -= len(line)
            if remaining <= 0:
                break
        data = b"".join(reversed(tail))
        chunks = []
        end = len(data)
        for seq, offset in zip(range(self._seq, self._seq - count, -1), reversed(self._starts)):
            begin = max(0, offset - start)
            chunks.append({"seq": seq, "data": data[begin:end].decode("utf-8")})
            end = begin
        chunks.reverse()
        return chunks, reset


def _environment(env):
    values = dict(os.environ)
    for key, value in (env or {}).items():
        if not key or "=" in key or "\0" in key or "\0" in value:
            raise ValueError("无效的终端环境变量")
        values[key.upper()] = value
    values.setdefault("TERM", "xterm-256color")
    return values


def _shell(shell, values):
    requested = (shell or values.get("SYNCBRIDGE_TERMINAL_SHELL", "")).strip()
    system = Path(os.environ["SystemRoot"]) / "System32"
    # 不隐式搜索后台或项目的当前目录，不用 PATHEXT 启动脚本。
    folders = [system, system / "WindowsPowerShell" / "v1.0"]
    for entry in values.get("PATH", "").split(os.pathsep):
        path = Path(entry.strip('"'))
        if path.is_absolute():
            folders.append(path)
    for name in ([requested] if requested else ["pwsh.exe", "powershell.exe"]):
        path = Path(name)
        if ('"' in name or any(ord(c) < 32 for c in name)
                or (not path.is_absolute() and (name != path.name or any(c.isspace() for c in name)))
                or path.suffix.lower() not in ("", ".exe")):
            raise ValueError("终端 shell 只能是可执行文件名或完整路径，不能带引号或参数")
        if not path.suffix:
            path = Path(name + ".exe")
        for folder in folders:
            candidate = folder / path
            if candidate.is_file():
                return str(candidate)
            if path.is_absolute():
                break
    raise FileNotFoundError(f"找不到终端程序：{requested or 'pwsh.exe 或 powershell.exe'}")


class _Coord(ct.Structure):
    _fields_ = [("x", w.SHORT), ("y", w.SHORT)]


def _grid(cols, rows):
    if not all(type(n) is int and 1 <= n <= 32767 for n in (cols, rows)):
        raise ValueError("终端列数和行数必须是 1 到 32767 之间的整数")
    return _Coord(cols, rows)


class _StartupInfoEx(ct.Structure):
    _fields_ = [
        ("cb", w.DWORD), ("reserved", w.LPWSTR), ("desktop", w.LPWSTR), ("title", w.LPWSTR),
        ("x", w.DWORD), ("y", w.DWORD), ("width", w.DWORD), ("height", w.DWORD),
        ("xChars", w.DWORD), ("yChars", w.DWORD), ("fill", w.DWORD), ("flags", w.DWORD),
        ("show", w.WORD), ("reservedSize", w.WORD), ("reservedData", w.LPVOID),
        ("stdin", w.HANDLE), ("stdout", w.HANDLE), ("stderr", w.HANDLE),
        ("attributes", w.LPVOID),
    ]


class _ProcessInfo(ct.Structure):
    _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE),
                ("pid", w.DWORD), ("tid", w.DWORD)]


class _JobLimits(ct.Structure):
    # JOBOBJECT_EXTENDED_LIMIT_INFORMATION，含 BasicLimitInformation 和 IO_COUNTERS。
    _fields_ = [
        ("processTime", ct.c_int64), ("jobTime", ct.c_int64), ("flags", w.DWORD),
        ("minWorkingSet", ct.c_size_t), ("maxWorkingSet", ct.c_size_t),
        ("maxProcesses", w.DWORD), ("affinity", ct.c_size_t),
        ("priority", w.DWORD), ("scheduling", w.DWORD),
        ("ioCounters", ct.c_uint64 * 6), ("memoryLimitsAndPeaks", ct.c_size_t * 4),
    ]


class _Accounting(ct.Structure):
    _fields_ = [("times", ct.c_int64 * 4), ("faults", w.DWORD), ("total", w.DWORD),
                ("active", w.DWORD), ("terminated", w.DWORD)]


def _kernel32():
    dll = ct.WinDLL("kernel32", use_last_error=True)
    handle, ptr, size, dword = w.HANDLE, w.LPVOID, ct.c_size_t, w.DWORD

    def bind(name, result, *args):
        fn = getattr(dll, name)
        fn.argtypes = args
        fn.restype = result

    bind("CreatePipe", w.BOOL, w.PHANDLE, w.PHANDLE, ptr, dword)
    bind("CloseHandle", w.BOOL, handle)
    bind("CreatePseudoConsole", w.LONG, _Coord, handle, handle, dword, w.PHANDLE)
    bind("ResizePseudoConsole", w.LONG, handle, _Coord)
    bind("ClosePseudoConsole", None, handle)
    bind("InitializeProcThreadAttributeList", w.BOOL, ptr, dword, dword, ct.POINTER(size))
    bind("UpdateProcThreadAttribute", w.BOOL, ptr, dword, size, ptr, size, ptr, ptr)
    bind("DeleteProcThreadAttributeList", None, ptr)
    bind("CreateProcessW", w.BOOL, w.LPCWSTR, w.LPWSTR, ptr, ptr, w.BOOL, dword,
         ptr, w.LPCWSTR, ct.POINTER(_StartupInfoEx), ct.POINTER(_ProcessInfo))
    bind("CreateJobObjectW", handle, ptr, w.LPCWSTR)
    bind("SetInformationJobObject", w.BOOL, handle, dword, ptr, dword)
    bind("QueryInformationJobObject", w.BOOL, handle, dword, ptr, dword, ptr)
    bind("TerminateJobObject", w.BOOL, handle, dword)
    bind("CreateEventW", handle, ptr, w.BOOL, w.BOOL, w.LPCWSTR)
    bind("SetEvent", w.BOOL, handle)
    bind("WaitForMultipleObjects", dword, dword, w.PHANDLE, w.BOOL, dword)
    bind("WaitForSingleObject", dword, handle, dword)
    bind("GetExitCodeProcess", w.BOOL, handle, w.LPDWORD)
    for name in ("ReadFile", "WriteFile"):
        bind(name, w.BOOL, handle, ptr, dword, w.LPDWORD, ptr)
    return dll


if os.name == "nt":
    _win = _kernel32()


def _check(value):
    if not value:
        raise ct.WinError(ct.get_last_error())
    return value


def _check_hr(hr):
    if hr < 0:
        # HRESULT_FROM_WIN32 把原始错误码保存在低 16 位。
        raise ct.WinError(hr & 0xffff if hr & 0xffff0000 == 0x80070000 else hr)


def _pipe(read_owner, write_owner):
    read, write = w.HANDLE(), w.HANDLE()
    _check(_win.CreatePipe(ct.byref(read), ct.byref(write), None, 0))
    read_owner.callback(_win.CloseHandle, read)
    write_owner.callback(_win.CloseHandle, write)
    return read, write


def _spawn(console, job, shell, cwd, values):
    # 同时指定伪控制台和作业，子进程从第一条指令起就归本终端管理。
    pseudo_console, job_list = 0x00020016, 0x0002000D
    flags = 0x00080000 | 0x00000400  # EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT
    size = ct.c_size_t()
    _win.InitializeProcThreadAttributeList(None, 2, 0, ct.byref(size))
    if not size.value:
        raise ct.WinError(ct.get_last_error())
    attributes = ct.create_string_buffer(size.value)
    _check(_win.InitializeProcThreadAttributeList(attributes, 2, 0, ct.byref(size)))
    try:
        job_handle = w.HANDLE(job)
        for key, value in ((pseudo_console, console), (job_list, ct.byref(job_handle))):
            _check(_win.UpdateProcThreadAttribute(attributes, 0, key, value,
                                                  ct.sizeof(w.HANDLE), None, None))
        # STARTF_USESTDHANDLES + 三个 NULL，避免 shell 继承后台重定向的标准流。
        info = _StartupInfoEx(cb=ct.sizeof(_StartupInfoEx), flags=0x100,
                              attributes=ct.addressof(attributes))
        process = _ProcessInfo()
        # 只给 argv[0]，不经过命令解释器拼接或拆分参数。
        command = ct.create_unicode_buffer(f'"{shell}"')
        # 每项以 NUL 结尾，create_unicode_buffer 再补最后的 NUL。
        block = ct.create_unicode_buffer("".join(f"{k}={values[k]}\0" for k in sorted(values)))
        _check(_win.CreateProcessW(shell, command, None, None, False, flags, block, cwd,
                                  ct.byref(info), ct.byref(process)))
        _win.CloseHandle(process.thread)
        return process
    finally:
        _win.DeleteProcThreadAttributeList(attributes)


class Terminal:
    """一次性的终端。订阅队列依次返回历史、实时文本、结束标记 None。"""

    def __init__(self, *, max_lines=5000, max_bytes=8 * 1024 * 1024):
        self._history = Scrollback(max_lines, max_bytes)
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._subscribers = set()
        self._output_lock = threading.Lock()
        self._state = threading.Lock()
        self._writing = threading.Lock()
        self._finished = threading.Event()
        self._stopping = False
        self._error = None
        self.pid = self.exit_code = None
        self.shell = self.cwd = None

    @property
    def alive(self):
        return self.pid is not None and not self._finished.is_set()

    @property
    def history(self):
        with self._output_lock:
            return self._history.snapshot()

    def events_after(self, after):
        """在同一把锁下读输出和退出状态，避免页面在最后一块到达前停止轮询。"""
        with self._output_lock:
            chunks, reset = self._history.chunks_after(after)
            exited = self._finished.is_set()
            result = {"chunks": chunks, "exited": exited, "exit_code": self.exit_code if exited else None}
            if reset:
                result["reset"] = True
            return result

    def subscribe(self, replay=True) -> Queue:
        """慢订阅者积压过多也会收到 None，可重新订阅获取最新快照。"""
        stream = Queue(maxsize=513)  # 为结束标记留一格
        with self._output_lock:
            if replay:
                history = self._history.snapshot()
                if history:
                    stream.put_nowait(history)
            if self._finished.is_set():
                stream.put_nowait(None)
            else:
                self._subscribers.add(stream)
        return stream

    def unsubscribe(self, stream):
        with self._output_lock:
            if stream in self._subscribers:
                self._subscribers.remove(stream)
                stream.put_nowait(None)

    def _receive(self, data, final=False):
        text = self._decoder.decode(data, final=final)
        if not text:
            return
        with self._output_lock:
            self._history.append(text)
            for stream in tuple(self._subscribers):
                if stream.qsize() >= stream.maxsize - 1:
                    self._subscribers.remove(stream)
                    stream.put_nowait(None)
                else:
                    stream.put_nowait(text)

    def _read(self):
        buf = ct.create_string_buffer(16384)
        count = w.DWORD()
        try:
            while _win.ReadFile(self._output, buf, len(buf), ct.byref(count), None):
                if count.value:
                    self._receive(buf[:count.value])
            error = ct.get_last_error()
            if error not in (109, 232, 233):  # broken pipe / no data / disconnected
                raise ct.WinError(error)
        except Exception as exc:
            self._error = exc
            _win.SetEvent(self._stop)
        finally:
            self._receive(b"", final=True)

    def start(self, shell=None, cwd=None, cols=120, rows=30, env=None):
        """cwd 必须是对话的项目目录。env 按 Windows 规则覆盖继承的环境变量。"""
        if os.name != "nt":
            raise OSError("本机终端需要 Windows ConPTY")
        if not cwd or not os.path.isdir(cwd):
            raise NotADirectoryError(f"终端项目目录不存在：{cwd}")
        grid = _grid(cols, rows)
        values = _environment(env)
        executable = _shell(shell, values)
        with self._state:
            if self.pid is not None:
                raise RuntimeError("该终端已经启动过")
            self.cwd = os.path.abspath(cwd)
            self.shell = executable
            self.cols, self.rows = cols, rows
            resources = ExitStack()
            try:
                self._stop = _check(_win.CreateEventW(None, True, False, None))
                resources.callback(_win.CloseHandle, self._stop)
                self._job = _check(_win.CreateJobObjectW(None, None))
                resources.callback(_win.CloseHandle, self._job)
                limits = _JobLimits(flags=0x2000)  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                _check(_win.SetInformationJobObject(self._job, 9, ct.byref(limits), ct.sizeof(limits)))
                with ExitStack() as child:
                    read, self._input = _pipe(child, resources)
                    self._output, write = _pipe(resources, child)
                    self._console = w.HANDLE()
                    _check_hr(_win.CreatePseudoConsole(grid, read, write, 0, ct.byref(self._console)))
                    resources.callback(self._close_console)
                    process = _spawn(self._console, self._job, executable, self.cwd, values)
                    resources.callback(_win.CloseHandle, process.process)
                self.pid = process.pid
                self._reader = threading.Thread(target=self._read, daemon=True, name=f"pty-{self.pid}")
                self._reader.start()
                threading.Thread(target=self._watch, args=(process.process, resources),
                                 daemon=True, name=f"pty-watch-{self.pid}").start()
            except BaseException:
                resources.close()
                self.pid = None
                raise
        return self

    def _close_console(self):
        if self._console:
            _win.ClosePseudoConsole(self._console)
            self._console = None

    def _watch(self, process, resources):
        # 旧版 Windows 的 ClosePseudoConsole 可能阻塞，不能放在读线程或持锁调用。
        try:
            handles = (w.HANDLE * 2)(process, self._stop)
            result = _win.WaitForMultipleObjects(2, handles, False, 0xffffffff)
            if result == 0xffffffff:
                raise ct.WinError(ct.get_last_error())
            with self._state:
                self._stopping = True
            if result == 0:
                # shell 主动退出，作业内可能还留着后台进程。
                _check(_win.TerminateJobObject(self._job, 1))
            self._close_console()
            if _win.WaitForSingleObject(process, 0xffffffff) != 0:
                raise ct.WinError(ct.get_last_error())
            code = w.DWORD()
            _check(_win.GetExitCodeProcess(process, ct.byref(code)))
            self.exit_code = code.value
            # 包括已脱离控制台但仍在作业中的子进程。close 超时会强制结束它们。
            stats = _Accounting()
            while True:
                _check(_win.QueryInformationJobObject(self._job, 1, ct.byref(stats), ct.sizeof(stats), None))
                if not stats.active:
                    break
                time.sleep(0.01)
        except Exception as exc:
            with self._state:
                self._stopping = True
            self._error = exc
            _win.TerminateJobObject(self._job, 1)
            self._close_console()
        finally:
            self._reader.join()
            with self._writing, self._state:
                resources.close()
                with self._output_lock:
                    self._finished.set()
                    for stream in self._subscribers:
                        stream.put_nowait(None)
                    self._subscribers.clear()

    def _require_running(self):
        if not self.alive or self._stopping:
            raise RuntimeError("终端未运行或正在关闭")

    def write(self, text: str):
        data = text.encode("utf-8")
        # 同步管道可能阻塞；close 必须仍能发出关闭请求。
        with self._writing:
            with self._state:
                self._require_running()
            count = w.DWORD()
            offset = 0
            while offset < len(data):
                part = data[offset:offset + 16384]
                _check(_win.WriteFile(self._input, part, len(part), ct.byref(count), None))
                if not count.value:
                    raise BrokenPipeError("终端输入管道已关闭")
                offset += count.value

    def resize(self, cols, rows):
        grid = _grid(cols, rows)
        with self._state:
            self._require_running()
            _check_hr(_win.ResizePseudoConsole(self._console, grid))
            self.cols, self.rows = cols, rows

    def wait(self, timeout=None):
        if self.pid is None:
            raise RuntimeError("终端尚未启动")
        if not self._finished.wait(timeout):
            raise TimeoutError("等待终端结束超时")
        if self._error:
            raise self._error
        return self.exit_code

    def close(self, timeout=1.0):
        """由 ConPTY 通知进程关闭，不向可能尚未提交的命令行发送回车。"""
        with self._state:
            if self.pid is None:
                return
            if not self._stopping:
                self._stopping = True
                _check(_win.SetEvent(self._stop))
        if not self._finished.wait(timeout):
            with self._state:
                if not self._finished.is_set():
                    _check(_win.TerminateJobObject(self._job, 1))
        self.wait(5)


class TerminalManager:
    """每个对话独立编号，从 1 递增。自然退出的终端保留到显式关闭。"""

    def __init__(self):
        self._lock = threading.RLock()
        self._numbers = {}
        self._terminals = {}

    def open(self, thread_id, cwd, *, shell=None, cols=120, rows=30, env=None) -> int:
        with self._lock:
            terminal = Terminal().start(shell, cwd, cols, rows, env)
            number = self._numbers.get(thread_id, 0) + 1
            self._numbers[thread_id] = number
            self._terminals[thread_id, number] = terminal
            return number

    def list(self, thread_id):
        with self._lock:
            return [n for owner, n in self._terminals if owner == thread_id]

    def get(self, thread_id, number) -> Terminal:
        with self._lock:
            return self._terminals[thread_id, number]

    def subscribe(self, thread_id, number, replay=True):
        return self.get(thread_id, number).subscribe(replay)

    def close(self, thread_id, number):
        with self._lock:
            terminal = self._terminals.get((thread_id, number))
            if terminal is not None:
                terminal.close()
                del self._terminals[thread_id, number]

    def close_all(self):
        """供 Desk.shutdown 调用。一个终端出错时也继续收尾其他终端。"""
        error = None
        with self._lock:
            for key in list(self._terminals):
                try:
                    self.close(*key)
                except Exception as exc:
                    error = error or exc
        if error:
            raise error
