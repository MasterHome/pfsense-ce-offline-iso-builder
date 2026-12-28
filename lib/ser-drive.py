#!/usr/bin/env python3
"""Drive the pfSense installer over the VM's serial console.

QEMU's emulated keyboard (the monitor's sendkey) injects PS/2 scancodes
that reach the guest's *video* console.  When the ISO boots with a serial
console (comconsole), the installer reads its prompts from the UART
instead, so the only way to answer them is to write bytes to the serial
line.  A QEMU chardev socket is bidirectional: everything the guest prints
can be logged, and anything written back becomes console input.

This helper connects to such a socket and walks the installer through to
the rescue shell, answering each prompt by marker:

    Console type [vt100]:    ->  "xterm"
    copyright notice dialog  ->  Enter        (Accept is the default button)
    Welcome menu             ->  move highlight to "Rescue Shell", Enter
    rescue shell banner      ->  dhclient + fetch of the build script
    build script             ->  run it, then wait for its exit marker

The Welcome menu highlight moves with the bsddialog navigation keys.  The
installer ISO carries no terminfo database, so the ESC-based arrow keys may
not be recognized; PF_MENU_MODE selects the candidate to try:

    ctrln  (default)  Ctrl-n (0x0E), the vi-style "down" -- a single byte
                      that needs no terminfo mapping
    arrows            ESC [ B, the classic xterm down arrow

usage: ser-drive.py <chardev-socket> <output-log> <http-port>
"""

import os
import socket
import sys
import time

CONNECT_WAIT = 120      # seconds to wait for the chardev socket to appear
CONSOLE_WAIT = 900      # seconds from start until the terminal-type prompt
DIALOG_WAIT  = 180      # seconds between installer screens
SHELL_WAIT   = 120      # seconds from menu pick to the rescue shell
NET_WAIT     = 90       # seconds for dhclient + fetch to finish
COPY_WAIT    = 7200     # seconds for mk-memstick.sh (slow without KVM)
POLL         = 0.2


def die(msg):
    print("!! " + msg, file=sys.stderr)
    sys.exit(1)


class SerialDrive:
    def __init__(self, sock_path, log_path):
        self.sock_path = sock_path
        self.log = open(log_path, "ab")
        self.buf = bytearray()
        self.pos = 0            # marker searches resume here
        self.conn = None
        self.eof = False

    def connect(self):
        deadline = time.time() + CONNECT_WAIT
        while time.time() < deadline:
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.connect(self.sock_path)
                s.settimeout(POLL)
                self.conn = s
                return True
            except OSError:
                time.sleep(0.5)
        return False

    def pump(self):
        """Move whatever the guest sent into the buffer and the log."""
        while True:
            try:
                data = self.conn.recv(65536)
            except (socket.timeout, TimeoutError):
                return
            except OSError:
                self.eof = True
                return
            if not data:
                self.eof = True
                return
            self.buf.extend(data)
            self.log.write(data)
            self.log.flush()
            # keep memory bounded on very verbose guests
            if len(self.buf) > 16 * 1024 * 1024:
                drop = len(self.buf) - 4 * 1024 * 1024
                del self.buf[:drop]
                self.pos = max(0, self.pos - drop)

    def wait(self, patterns, timeout, what, bad=None):
        """Wait until any of the byte patterns shows up after self.pos.

        If *bad* is given and one of its patterns appears first, fail right
        away with a message instead of waiting out the timeout.
        """
        pats = [p if isinstance(p, bytes) else p.encode() for p in patterns]
        bad = [p if isinstance(p, bytes) else p.encode() for p in (bad or [])]
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.pump()
            for p in bad:
                if self.buf.find(p, self.pos) >= 0:
                    die("went down the wrong installer path while waiting for %s" % what)
            for p in pats:
                i = self.buf.find(p, self.pos)
                if i >= 0:
                    self.pos = i + len(p)
                    return i
            if self.eof:
                die("serial connection closed by the guest (%s)" % what)
            time.sleep(POLL)
        tail = bytes(self.buf[-600:]).decode("utf-8", "replace")
        die("timed out waiting for %s; last serial output:\n%s" % (what, tail))

    def send(self, data):
        if isinstance(data, str):
            data = data.encode()
        self.conn.sendall(data)


def main():
    if len(sys.argv) != 4:
        print("usage: ser-drive.py <chardev-socket> <output-log> <http-port>",
              file=sys.stderr)
        sys.exit(2)
    sock_path, log_path, port = sys.argv[1], sys.argv[2], sys.argv[3]
    if not port.isdigit():
        die("bad http port: %r" % port)

    d = SerialDrive(sock_path, log_path)
    if not d.connect():
        die("could not connect to %s" % sock_path)

    print("== serial console connected; walking the installer")

    # 1. Terminal type.  The serial ISO asks for it before anything else;
    #    "xterm" is accepted by the installer and gives ncurses the arrow
    #    keys needed to move through the Welcome menu.
    d.wait(["Console type"], CONSOLE_WAIT, "the terminal-type prompt")
    print("   answering terminal type: xterm")
    d.send("xterm\r")

    # 2. Copyright notice: Accept is the highlighted button -> Enter.
    d.wait(["Distribution"], DIALOG_WAIT, "the copyright dialog")
    print("   accepting the copyright notice")
    d.send("\r")

    # 3. Welcome menu: the highlight starts on "Install", so one "down"
    #    moves it to "Rescue Shell" and Enter selects it.  Wait until the
    #    menu is fully drawn, then let it settle before sending any keys.
    #    (The item labels are colored letter-by-letter by ncurses, so the
    #    menu body text is the reliable marker, not the item names.)
    mode = os.environ.get("PF_MENU_MODE", "ctrln")
    if mode not in ("ctrln", "arrows"):
        die("bad PF_MENU_MODE: %r (want ctrln or arrows)" % mode)
    d.wait(["Welcome to pfSense"], DIALOG_WAIT, "the Welcome menu")
    print("   selecting Rescue Shell (menu mode: %s)" % mode)
    time.sleep(1.0)
    if mode == "arrows":
        d.send("\x1b[B")
    else:
        d.send("\x0e")
    time.sleep(0.5)
    d.send("\r")

    # 4. Rescue shell banner, then hand over the build commands.  Pick the
    #    first interface that is not a loopback (ifconfig -l lists lo0 first).
    #    If the menu pick missed and the installer started an actual
    #    installation, the requirements/subscription screens show up and we
    #    fail fast instead of hanging.
    d.wait(["When finished, type 'exit'"], SHELL_WAIT, "the rescue shell",
           bad=["Requirements Check", "Verifying the System",
                "Active Subscription", "Installation canceled"])
    # Configure the network and fetch the build script.  The trailing echo
    # marks completion (dhclient and "fetch -q" are silent), so there is no
    # need to match the echoed command line -- the tty may re-edit it around
    # line wraps, which breaks naive pattern matching.
    # The marker is split ("===NE""T=") so the terminal echo of the command
    # line does not contain the marker verbatim -- otherwise this driver
    # would match its own echo (with the unexpanded $?) instead of the
    # real result line.
    cmd1 = ('IF=$(ifconfig -l | tr " " "\\n" | grep -vx lo0 | head -1); '
            'dhclient "$IF" >/dev/null 2>&1; '
            'fetch -q -o /tmp/mk.sh http://10.0.2.2:%s/mk-memstick.sh; '
            'echo "===NE""T=$?==="' % port)
    print("   fetching the build script")
    d.send(cmd1 + "\r")
    i = d.wait(["===NET="], NET_WAIT, "the network setup to finish")
    code = bytes(d.buf[i + len("===NET="): i + len("===NET=") + 8])
    code = code.decode("utf-8", "replace").split("===")[0].strip()
    if code != "0":
        die("network setup failed (dhclient/fetch exit %s)" % (code or "?"))

    # 5. Run it.  On a serial console the shell's own stdout is already the
    #    log, so no device redirect is needed.  The exit marker is split for
    #    the same echo reason as above.
    print("   running the memstick build (this can take a while)")
    d.send('sh /tmp/mk.sh vtbd0 2>&1; echo "===MK-""EXIT=$?==="\r')
    i = d.wait(["===MK-EXIT="], COPY_WAIT, "the build to finish")
    code = bytes(d.buf[i + len("===MK-EXIT="): i + len("===MK-EXIT=") + 8])
    code = code.decode("utf-8", "replace").split("===")[0].strip()
    print("   build script exit code: %s" % (code or "?"))
    sys.exit(0 if code == "0" else 1)


if __name__ == "__main__":
    main()