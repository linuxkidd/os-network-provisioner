#!/usr/bin/env python3
"""Minimal expect-style driver for the OPNsense VM serial console.

QEMU exposes the guest serial port on a UNIX socket (see vm.sh). This module
connects to it and lets a script wait for regex patterns and send input.

CLI usage (used by vm.sh):
    console.py SOCKET login PASSWORD      # log in as root and drop to a shell
    console.py SOCKET run 'command'       # run a shell script as root (any length), print output
    console.py SOCKET push LOCAL REMOTE    # copy a local file into the guest
    console.py SOCKET interactive          # attach your terminal (Ctrl-] detaches)
"""
import base64
import re
import socket
import sys
import time

ANSI = re.compile(rb"\x1b\[[0-9;?]*[a-zA-Z]|\x1b[()][0-9A-Za-z]|\r")


class Console:
    def __init__(self, path, verbose=True):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(path)
        self.sock.settimeout(0.5)
        self.buf = b""
        self.verbose = verbose

    def _read(self):
        try:
            data = self.sock.recv(65536)
        except socket.timeout:
            return False
        if not data:
            raise EOFError("serial console closed")
        if self.verbose:
            sys.stderr.write(ANSI.sub(b"", data).decode("utf-8", "replace"))
            sys.stderr.flush()
        self.buf += data
        return True

    def expect(self, patterns, timeout=60):
        """Wait until one of the regex patterns appears. Returns (index, text_before)."""
        if isinstance(patterns, (str, bytes)):
            patterns = [patterns]
        regs = [re.compile(p.encode() if isinstance(p, str) else p) for p in patterns]
        deadline = time.time() + timeout
        while True:
            clean = ANSI.sub(b"", self.buf)
            for i, r in enumerate(regs):
                m = r.search(clean)
                if m:
                    before = clean[: m.start()].decode("utf-8", "replace")
                    self.buf = clean[m.end():]
                    return i, before
            if time.time() > deadline:
                tail = clean[-600:].decode("utf-8", "replace")
                raise TimeoutError(f"timed out waiting for {patterns!r}; last output:\n{tail}")
            self._read()

    def send(self, text):
        # Throttle: the emulated UART drops input when flooded.
        data = text.encode()
        for i in range(0, len(data), 32):
            self.sock.sendall(data[i:i + 32])
            time.sleep(0.004)

    def sendline(self, text=""):
        self.send(text + "\r")

    def drain(self, quiet=1.0):
        """Discard output until the console has been quiet for `quiet` seconds."""
        last = time.time()
        while time.time() - last < quiet:
            if self._read():
                last = time.time()
        self.buf = b""


MARK = "__NPV_DONE__"


def login_to_shell(con, password, timeout=600):
    """From any state (login prompt, console menu, shell), reach a root sh prompt."""
    con.sendline()
    while True:
        i, _ = con.expect([r"login: ?$", r"Password:", r"Enter an option: ?$", r"# ?$"], timeout=timeout)
        if i == 0:
            con.sendline("root")
        elif i == 1:
            con.sendline(password)
        elif i == 2:
            con.sendline("8")  # Shell
        else:
            break
    # Use plain sh with a predictable prompt for scripting.
    con.sendline("exec /bin/sh")
    con.drain(1.0)
    con.sendline("set +o emacs +o vi 2>/dev/null; PS1='NPV# '; export PS1; stty -echo 2>/dev/null")
    con.expect(r"NPV# ", timeout=30)
    con.drain(0.5)


def reset_line(con):
    """Abort any half-typed or running command and resync on the prompt."""
    con.send("\x03")
    con.sendline()
    con.expect(r"NPV# ", timeout=30)
    con.sendline("set +o emacs +o vi 2>/dev/null; stty -echo 2>/dev/null")
    con.expect(r"NPV# ", timeout=30)
    con.drain(0.5)


def push_bytes(con, data, remote, chunk=256):
    """Copy bytes to a guest file. The serial tty limits a line to ~1 KiB,
    so the data is sent base64-encoded in short lines and decoded in place."""
    enc = base64.b64encode(data).decode()
    tmp = remote + ".b64"
    con.sendline(f": > {tmp}")
    con.expect(r"NPV# ", timeout=30)
    for i in range(0, len(enc), chunk):
        con.sendline(f"printf %s '{enc[i:i + chunk]}' >> {tmp}")
        con.expect(r"NPV# ", timeout=30)
    con.sendline(f"openssl base64 -d -A -in {tmp} -out {remote} && rm -f {tmp}")
    con.expect(r"NPV# ", timeout=30)


def run_command(con, command, timeout=600):
    """Run an arbitrary-length shell script as root; return (exit_code, output)."""
    reset_line(con)
    push_bytes(con, command.encode() + b"\n", "/tmp/npv_cmd.sh")
    con.drain(0.3)
    con.sendline(f"sh /tmp/npv_cmd.sh 2>&1; echo {MARK}$?{MARK}")
    reg = re.compile(rf"{MARK}(\d+){MARK}".encode())
    deadline = time.time() + timeout
    while True:
        clean = ANSI.sub(b"", con.buf)
        m = reg.search(clean)
        if m:
            out = clean[: m.start()].decode("utf-8", "replace")
            con.buf = clean[m.end():]
            lines = out.split("\n")
            if lines and MARK in lines[0]:
                lines = lines[1:]
            return int(m.group(1)), "\n".join(lines).strip("\n")
        if time.time() > deadline:
            raise TimeoutError(f"command timed out: {command[:200]}")
        con._read()


def interactive(path):
    """Attach the terminal to the serial console. Detach with Ctrl-]."""
    import os
    import select
    import termios
    import tty
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.connect(path)
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    print("[connected to serial console; Ctrl-] to detach]\r")
    try:
        tty.setraw(fd)
        while True:
            r, _, _ = select.select([sock, fd], [], [])
            if sock in r:
                data = sock.recv(4096)
                if not data:
                    break
                os.write(sys.stdout.fileno(), data)
            if fd in r:
                data = os.read(fd, 1024)
                if b"\x1d" in data:
                    break
                sock.sendall(data)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        print("\n[detached]")


def main():
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(2)
    path, action = sys.argv[1], sys.argv[2]
    con = Console(path, verbose="-v" in sys.argv)
    if action == "login":
        login_to_shell(con, sys.argv[3])
    elif action == "run":
        code, out = run_command(con, sys.argv[3])
        print(out)
        sys.exit(code)
    elif action == "interactive":
        interactive(path)
    elif action == "push":
        reset_line(con)
        with open(sys.argv[3], "rb") as fh:
            push_bytes(con, fh.read(), sys.argv[4])
    else:
        print(__doc__)
        sys.exit(2)


if __name__ == "__main__":
    main()
