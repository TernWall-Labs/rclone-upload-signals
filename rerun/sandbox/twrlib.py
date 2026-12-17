"""Shared helpers for the sandbox scripts. Python 3 standard library only.

Clocks, JSON-lines writers, PID files, child processes that die with the
runner, mount checks, rclone remote-control calls, and a small inotify
wrapper (ctypes). Nothing here scores anything.
"""
import ctypes
import ctypes.util
import errno
import hashlib
import json
import os
import signal
import socket
import struct
import subprocess
import sys
import time

# ---------------------------------------------------------------- clocks

def clocks():
    """Both clocks, taken together: (mono_ns, real_ns)."""
    m = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
    r = time.clock_gettime_ns(time.CLOCK_REALTIME)
    return m, r


def stamp(prefix):
    """{'<prefix>_mono_ns': .., '<prefix>_real_ns': ..}"""
    m, r = clocks()
    return {prefix + "_mono_ns": m, prefix + "_real_ns": r}


def mono():
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC)


def boot_id():
    try:
        with open("/proc/sys/kernel/random/boot_id") as f:
            return f.read().strip()
    except OSError:
        return None

# ---------------------------------------------------------------- jsonl

def dumps(obj):
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


CTX_ENV = "TWR_CTX"
CTX_FIELDS = ("trial_id", "boot_id", "mount_pid")


def write_ctx(path, trial_id, mount_pid):
    """Write the trial's context file (INTERFACE.md ruling 12). Every Jsonl line
    written by any process of the trial carries these three fields."""
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"trial_id": trial_id, "boot_id": boot_id(), "mount_pid": mount_pid}, f)
    os.replace(tmp, path)


class Context:
    """Reads the context file named by $TWR_CTX, again only when it was replaced."""

    def __init__(self, path=None):
        self.path = path if path is not None else os.environ.get(CTX_ENV)
        self.key = None
        self.fields = None

    def get(self):
        if not self.path:
            return None
        try:
            st = os.stat(self.path)
        except OSError:
            return self.fields
        key = (st.st_ino, st.st_mtime_ns, st.st_size)
        if key != self.key:
            try:
                with open(self.path) as f:
                    d = json.load(f)
                self.fields = {k: d.get(k) for k in CTX_FIELDS}
                self.key = key
            except (OSError, ValueError):
                pass
        return self.fields


class Jsonl:
    """Append-only JSON-lines file. One line per write, flushed at once.

    Opened with O_APPEND so that several processes may share one file:
    each line goes out in a single write() call.

    When $TWR_CTX names a context file, every line starts with trial_id,
    boot_id and mount_pid from it (ruling 12).
    """

    def __init__(self, path):
        self.path = path
        self.ctx = Context()
        self.fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_CLOEXEC, 0o644)

    def write(self, obj):
        c = self.ctx.get()
        if c is not None:
            obj = dict(c, **{k: v for k, v in obj.items() if k not in CTX_FIELDS})
        data = (dumps(obj) + "\n").encode("utf-8")
        n = 0
        while n < len(data):
            n += os.write(self.fd, data[n:])

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def read_jsonl(path):
    out = []
    with open(path, "rb") as f:
        for line in f:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def write_json_atomic(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1, ensure_ascii=False)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    dfd = os.open(os.path.dirname(path) or ".", os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


class Tail:
    """Reads complete new lines from a growing JSON-lines file."""

    def __init__(self, path):
        self.path = path
        self.pos = 0
        self.buf = b""

    def read(self):
        out = []
        try:
            with open(self.path, "rb") as f:
                f.seek(self.pos)
                data = f.read()
        except FileNotFoundError:
            return out
        self.pos += len(data)
        self.buf += data
        while True:
            i = self.buf.find(b"\n")
            if i < 0:
                break
            line, self.buf = self.buf[:i], self.buf[i + 1:]
            if line.strip():
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
        return out

# ---------------------------------------------------------------- hashing

def sha256_file(path, bufsize=1 << 20):
    h = hashlib.sha256()
    with open(path, "rb", buffering=0) as f:
        while True:
            b = f.read(bufsize)
            if not b:
                break
            h.update(b)
    return h.hexdigest()

# ---------------------------------------------------------------- processes

_libc = None


def libc():
    global _libc
    if _libc is None:
        _libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)
    return _libc


PR_SET_PDEATHSIG = 1


def _child_setup():
    # Die with the runner: the kernel sends SIGTERM to this child when
    # the thread that started it exits for any reason, SIGKILL included.
    libc().prctl(PR_SET_PDEATHSIG, signal.SIGTERM, 0, 0, 0)
    os.setsid()


def spawn(argv, stdout=None, stderr=None, stdin=None, pidfile=None, env=None):
    """Start a child that dies with this process. Writes its PID file."""
    p = subprocess.Popen(argv, stdout=stdout, stderr=stderr, stdin=stdin,
                         preexec_fn=_child_setup, close_fds=True, env=env)
    if pidfile:
        with open(pidfile, "w") as f:
            f.write("%d\n" % p.pid)
    return p


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A zombie still answers kill(0). Look at its state.
    try:
        with open("/proc/%d/stat" % pid) as f:
            st = f.read().rsplit(")", 1)[1].split()[0]
        return st != "Z"
    except OSError:
        return False


def pid_cmdline(pid):
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            return f.read().replace(b"\0", b" ").decode("utf-8", "replace")
    except OSError:
        return None


def read_pidfile(path):
    try:
        with open(path) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def stop_process(p, sig=signal.SIGTERM, wait_s=10.0, kill_after=True):
    """Signal a Popen child and wait. Returns how it ended."""
    if p is None:
        return {"stopped": None}
    if p.poll() is not None:
        return {"already_exited": True, "returncode": p.returncode}
    res = {"signal": int(sig)}
    try:
        p.send_signal(sig)
    except ProcessLookupError:
        pass
    try:
        p.wait(timeout=wait_s)
        res["returncode"] = p.returncode
    except subprocess.TimeoutExpired:
        if kill_after:
            p.kill()
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
            res["killed"] = True
            res["returncode"] = p.returncode
    return res

# ---------------------------------------------------------------- mounts

def mount_present(path):
    """True when path is a mount point in this mount namespace."""
    path = os.path.realpath(path)
    try:
        with open("/proc/self/mountinfo") as f:
            for line in f:
                parts = line.split()
                if len(parts) > 4 and _unescape(parts[4]) == path:
                    return True
    except OSError:
        pass
    return False


def _unescape(s):
    return s.replace("\\040", " ").replace("\\011", "\t").replace("\\012", "\n").replace("\\134", "\\")


def run_cmd(argv, timeout=30):
    """Run a short command. Returns dict with times, exit code and output."""
    m0, r0 = clocks()
    try:
        cp = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        code, out, err = cp.returncode, cp.stdout, cp.stderr
    except subprocess.TimeoutExpired as e:
        code, out, err = None, e.stdout or b"", (e.stderr or b"") + b" [timeout]"
    except OSError as e:
        code, out, err = None, b"", str(e).encode()
    m1, r1 = clocks()
    return {"argv": argv, "exit": code,
            "stdout": out.decode("utf-8", "replace")[-4000:],
            "stderr": err.decode("utf-8", "replace")[-4000:],
            "start_mono_ns": m0, "start_real_ns": r0, "end_mono_ns": m1, "end_real_ns": r1}

# ---------------------------------------------------------------- rc calls

class RcClient:
    """POSTs to an rclone remote-control server, one call at a time, on one kept-alive
    connection.

    Ruling 84 (review findings 19 and 43): a reply counts only if the whole HTTP reply
    arrived, inside one overall deadline of timeout_s from the send. The client reads the raw
    socket itself: every wait (connect, send, each read of the head and the body) gets only
    the time that is left, so a slowly trickling head or body cannot stretch the call. The
    body must be framed by Content-Length or chunked encoding; an end of stream before the
    declared length, an unfinished chunked body or a reply with no framing is no reading."""

    MAX_HEAD = 65536
    MAX_BODY = 64 << 20

    def __init__(self, host, port, timeout_s):
        self.host, self.port, self.timeout_s = host, port, timeout_s
        self.sock = None
        self.buf = b""

    def close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None
        self.buf = b""

    def _left(self, deadline):
        left = deadline - mono()
        if left <= 0:
            raise TimeoutError("call deadline of %.0f ms passed" % (self.timeout_s * 1000))
        return left / 1e9

    def _recv(self, deadline):
        self.sock.settimeout(self._left(deadline))
        b = self.sock.recv(65536)
        if not b:
            raise ConnectionError("connection closed by the server")
        self.buf += b

    def _need(self, n, deadline):
        while len(self.buf) < n:
            self._recv(deadline)

    def _line(self, deadline, limit=MAX_HEAD):
        while b"\r\n" not in self.buf:
            if len(self.buf) > limit:
                raise ValueError("line too long")
            self._recv(deadline)
        line, self.buf = self.buf.split(b"\r\n", 1)
        return line

    def _read_reply(self, deadline):
        """Returns (status, headers dict lower-case, body bytes, keep_alive)."""
        while b"\r\n\r\n" not in self.buf:
            if len(self.buf) > self.MAX_HEAD:
                raise ValueError("reply head too long")
            self._recv(deadline)
        head, self.buf = self.buf.split(b"\r\n\r\n", 1)
        lines = head.decode("iso-8859-1").split("\r\n")
        parts = lines[0].split(" ", 2)
        if len(parts) < 2 or not parts[0].startswith("HTTP/1.") or not parts[1].isdigit():
            raise ValueError("bad status line %r" % lines[0][:100])
        status = int(parts[1])
        headers = {}
        for ln in lines[1:]:
            if ":" not in ln:
                raise ValueError("bad header line %r" % ln[:100])
            k, v = ln.split(":", 1)
            k = k.strip().lower()
            v = v.strip()
            if k in headers and k == "content-length" and headers[k] != v:
                raise ValueError("two different Content-Length headers")
            headers[k] = v
        te = headers.get("transfer-encoding", "").lower()
        if te:
            if te != "chunked":
                raise ValueError("transfer encoding %r not handled" % te)
            chunks = []
            total = 0
            while True:
                size_line = self._line(deadline).split(b";", 1)[0].strip()
                try:
                    n = int(size_line, 16)
                except ValueError:
                    raise ValueError("bad chunk size %r" % size_line[:20])
                if n == 0:
                    while self._line(deadline) != b"":    # trailers, then the empty line
                        pass
                    break
                total += n
                if total > self.MAX_BODY:
                    raise ValueError("reply body too large")
                self._need(n + 2, deadline)
                if self.buf[n:n + 2] != b"\r\n":
                    raise ValueError("chunk not followed by CRLF")
                chunks.append(self.buf[:n])
                self.buf = self.buf[n + 2:]
            body = b"".join(chunks)
        elif "content-length" in headers:
            try:
                n = int(headers["content-length"])
            except ValueError:
                raise ValueError("bad Content-Length %r" % headers["content-length"][:20])
            if n < 0 or n > self.MAX_BODY:
                raise ValueError("bad Content-Length %d" % n)
            self._need(n, deadline)
            body, self.buf = self.buf[:n], self.buf[n:]
        else:
            raise ValueError("reply has neither Content-Length nor chunked encoding")
        keep = headers.get("connection", "").lower() != "close" and parts[0] != "HTTP/1.0"
        return status, headers, body, keep

    def call(self, path, params=None, headers=None):
        """Returns a dict: send/recv clocks, ok, http_status, body, error.

        The receive clocks are taken right after the last byte of the reply, before it is
        decoded (finding 19). The whole call has one deadline of timeout_s from the send."""
        payload = dumps(params or {}).encode()
        sm, sr = clocks()
        deadline = sm + int(self.timeout_s * 1e9)
        status, raw, body, err = None, None, None, None
        rm = rr = None
        try:
            if self.sock is None:
                self.sock = socket.create_connection((self.host, self.port), timeout=self._left(deadline))
                self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self.buf = b""
            extra = "".join("%s: %s\r\n" % (k, v) for k, v in (headers or {}).items())
            req = ("POST /%s HTTP/1.1\r\nHost: %s:%d\r\nContent-Type: application/json\r\n"
                   "Content-Length: %d\r\n%s\r\n" % (path, self.host, self.port, len(payload), extra)
                   ).encode("iso-8859-1") + payload
            view = memoryview(req)
            while view:
                self.sock.settimeout(self._left(deadline))
                n = self.sock.send(view)
                view = view[n:]
            status, _h, raw, keep = self._read_reply(deadline)
            rm, rr = clocks()
            if not keep or self.buf:
                self.close()      # never read a later reply from a dirty connection
        except Exception as e:  # any failure is "no reading"
            err = "%s: %s" % (type(e).__name__, e)
            self.close()
        if rm is None:
            rm, rr = clocks()
        if err is None:
            try:
                body = json.loads(raw) if raw else None
            except ValueError:
                body = None
                err = "reply is not JSON: %r" % raw[:200]
        ok = (err is None and status == 200 and isinstance(body, dict))
        if ok and (rm - sm) > self.timeout_s * 1e9:
            ok = False
            err = "late: reply after %.1f ms" % ((rm - sm) / 1e6)
        if not ok:
            if err is None:
                err = "http status %s" % status
            body_out = None
        else:
            body_out = body
        return {"send_mono_ns": sm, "send_real_ns": sr, "recv_mono_ns": rm, "recv_real_ns": rr,
                "ok": ok, "http_status": status, "body": body_out, "error": err,
                "_raw_body": body}


def free_port(host="127.0.0.1"):
    s = socket.socket()
    s.bind((host, 0))
    port = s.getsockname()[1]
    s.close()
    return port


def tcp_probe(host, port, timeout=1.0):
    """'open', 'refused' or an error string."""
    s = socket.socket()
    s.settimeout(timeout)
    try:
        s.connect((host, port))
        return "open"
    except ConnectionRefusedError:
        return "refused"
    except Exception as e:
        return "%s: %s" % (type(e).__name__, e)
    finally:
        s.close()

# ---------------------------------------------------------------- inotify

IN_MODIFY = 0x00000002
IN_ATTRIB = 0x00000004
IN_CLOSE_WRITE = 0x00000008
IN_MOVED_FROM = 0x00000040
IN_MOVED_TO = 0x00000080
IN_CREATE = 0x00000100
IN_DELETE = 0x00000200
IN_DELETE_SELF = 0x00000400
IN_MOVE_SELF = 0x00000800
IN_UNMOUNT = 0x00002000
IN_Q_OVERFLOW = 0x00004000
IN_IGNORED = 0x00008000
IN_ONLYDIR = 0x01000000
IN_ISDIR = 0x40000000
IN_NONBLOCK = 0o4000
IN_CLOEXEC = 0o2000000

MASK_NAMES = [
    (IN_MODIFY, "IN_MODIFY"), (IN_ATTRIB, "IN_ATTRIB"), (IN_CLOSE_WRITE, "IN_CLOSE_WRITE"),
    (IN_MOVED_FROM, "IN_MOVED_FROM"), (IN_MOVED_TO, "IN_MOVED_TO"), (IN_CREATE, "IN_CREATE"),
    (IN_DELETE, "IN_DELETE"), (IN_DELETE_SELF, "IN_DELETE_SELF"), (IN_MOVE_SELF, "IN_MOVE_SELF"),
    (IN_UNMOUNT, "IN_UNMOUNT"), (IN_Q_OVERFLOW, "IN_Q_OVERFLOW"), (IN_IGNORED, "IN_IGNORED"),
    (IN_ISDIR, "IN_ISDIR"),
]

WATCH_MASK = IN_CREATE | IN_MODIFY | IN_CLOSE_WRITE | IN_MOVED_FROM | IN_MOVED_TO | IN_DELETE | IN_ATTRIB

_EV = struct.Struct("iIII")


def mask_names(mask):
    return [n for b, n in MASK_NAMES if mask & b]


class Inotify:
    def __init__(self):
        fd = libc().inotify_init1(IN_NONBLOCK | IN_CLOEXEC)
        if fd < 0:
            e = ctypes.get_errno()
            raise OSError(e, "inotify_init1: " + os.strerror(e))
        self.fd = fd
        self.wd_path = {}
        self.path_wd = {}

    def add(self, path, rel, mask=WATCH_MASK):
        if rel in self.path_wd:
            return self.path_wd[rel]
        wd = libc().inotify_add_watch(self.fd, os.fsencode(path), mask | IN_ONLYDIR)
        if wd < 0:
            e = ctypes.get_errno()
            raise OSError(e, "inotify_add_watch %s: %s" % (path, os.strerror(e)))
        self.wd_path[wd] = rel
        self.path_wd[rel] = wd
        return wd

    def read(self):
        """Returns a list of (wd, mask, cookie, name). Empty if nothing waiting."""
        try:
            data = os.read(self.fd, 1 << 20)
        except BlockingIOError:
            return []
        out = []
        i = 0
        while i + _EV.size <= len(data):
            wd, mask, cookie, ln = _EV.unpack_from(data, i)
            i += _EV.size
            name = data[i:i + ln].rstrip(b"\0").decode("utf-8", "surrogateescape")
            i += ln
            out.append((wd, mask, cookie, name))
        return out

    def forget(self, wd):
        """Call after an IN_IGNORED event: the kernel dropped this watch."""
        rel = self.wd_path.pop(wd, None)
        if rel is not None:
            self.path_wd.pop(rel, None)

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def die(msg, code=1):
    sys.stderr.write(msg.rstrip() + "\n")
    sys.exit(code)
