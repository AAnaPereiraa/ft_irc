#!/usr/bin/env python3
"""Integration tests for ircserv.

Each test starts the real ./ircserv, talks to it over TCP like an IRC client
would, and checks what the server does. Only the Python standard library is
used, so it runs anywhere python3 is installed (including GitHub Actions).

The connection tests rely on what we can observe without replies: whether
the server keeps a connection open or closes it, and on one reply. The rule
we use is the 512-byte line limit: a client whose buffer reaches 512 bytes
without a '\\n' gets 417 (the rest of that line is thrown away, the client
stays connected). That proves a client was accepted, polled and read, and
that buffering works across several recv() calls.

The fragmented input tests (#25) go further now that the server replies:
commands cut across several packets, many commands glued in one, and bad
lines mixed with good ones must all give the right replies, in order.

The registration tests (ReplyTestCase) read the numeric replies.
PING/PONG tests check responses, validation and line limits after dispatch.
Explicit QUIT tests check reasons, disconnection, recipients and line limits.
Flush-before-close tests check that replies already queued still reach a
client that QUITs or half-closes its connection (nc -N) before it is closed.

The channel and message tests (ChannelTestCase: JOIN, PART, MODE, INVITE,
TOPIC, KICK, PRIVMSG, NOTICE, and the QUIT sent to channel members when a
client disconnects) work the same way. The groups marked "(review)" check
what was asked in PR reviews. The "edge cases" groups cover the corners:
odd but valid input, limits, nick changes seen by channel members,
operators losing their status, and so on.

Nothing is ever skipped: every command is implemented, so a test that
cannot run is a failure. Each test also has a time limit (TEST_LIMIT), so
a test that hangs fails by itself and the run always reaches the summary.

The multiple-client tests (#26) have 10 clients talking at once, and a
client that stops reading while another floods the channel: the server
must keep serving everyone else and clean up when that client drops. The
stress group has 30 clients in 5 channels quit, reset and vanish together.

Everything runs twice: once normally, then with the server under valgrind
(memory leaks, memory errors, sockets left open). Full logs of every server
run are saved in tests/.logs/.

Run:
    make test                              # both passes
    make test FULL=1                       # + print every valgrind report
    make test FAST=1                       # normal pass only, no valgrind

    python3 tests/test_server.py --help    # all options
    python3 tests/test_server.py LineLimit # only tests whose name matches
    CLIENTS=10000 python3 tests/test_server.py ManyClients   # more clients
"""

import argparse
import os
import re
import resource
import selectors
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time
import traceback
import unittest
from unittest.suite import _ErrorHolder

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BINARY = os.path.join(ROOT, "ircserv")
LOG_DIR = os.path.join(ROOT, "tests", ".logs")
PASSWORD = "testpass"
MAX_LINE = 512                      # RFC 2812 2.3, "\r\n" included

VALGRIND_CMD = [
    "valgrind",
    "--error-exitcode=42",          # any memory error or leak -> exit 42
    "--leak-check=full",
    "--show-leak-kinds=all",        # full report, still-reachable included
    "--errors-for-leak-kinds=definite,indirect",   # these fail the test
    "--track-fds=yes",              # report fds still open at exit
]

# Current pass. set_mode() changes these between the two passes; every
# function reads them at call time.
PASS_NAME = "normal"
USE_VALGRIND = False
TIMEOUT = 3.0       # max wait for something that must happen
QUIET = 0.3         # how long silence means "the server did NOT close it"
TEST_LIMIT = 120    # seconds one test may take before it is failed


def set_mode(valgrind):
    global PASS_NAME, USE_VALGRIND, TIMEOUT, QUIET, TEST_LIMIT
    PASS_NAME = "valgrind" if valgrind else "normal"
    USE_VALGRIND = valgrind
    # valgrind makes the server ~10-50x slower, so give it more time.
    TIMEOUT = 15.0 if valgrind else 3.0
    QUIET = 1.0 if valgrind else 0.3
    TEST_LIMIT = 600 if valgrind else 120


# ===========================================================================
# Terminal output
# ===========================================================================

class UI:
    """Colors and symbols. Colors are off when the output is not a terminal
    (except on GitHub Actions, which shows them) or when NO_COLOR is set."""

    def __init__(self):
        env = os.environ
        self.color = not env.get("NO_COLOR") and (
            sys.stdout.isatty() or env.get("GITHUB_ACTIONS") == "true"
            or bool(env.get("FORCE_COLOR")))
        utf8 = (sys.stdout.encoding or "").lower().replace("-", "") == "utf8"
        self.OK, self.FAIL, self.DOT, self.RULE, self.ARROW, self.BAR = (
            ("✓", "✗", "·", "─", "▶", "│") if utf8 else ("+", "x", "-", "-", ">", "|"))

    def _c(self, code, text):
        return "\033[%sm%s\033[0m" % (code, text) if self.color else text

    def bold(self, t):   return self._c("1", t)
    def dim(self, t):    return self._c("2", t)
    def red(self, t):    return self._c("31", t)
    def green(self, t):  return self._c("32", t)
    def yellow(self, t): return self._c("33", t)
    def cyan(self, t):   return self._c("36", t)

    def write(self, text=""):
        sys.stdout.write(text + "\n")
        sys.stdout.flush()

    def rule(self):
        self.write(self.dim(self.RULE * 64))


ui = UI()
NAME_WIDTH = 46


def test_title(test):
    """First docstring line, or the method name made readable."""
    doc = test._testMethodDoc
    if doc:
        return doc.strip().splitlines()[0]
    return test._testMethodName[len("test_"):].replace("_", " ")


def group_title(cls):
    return getattr(cls, "title", cls.__name__)


def short_reason(err):
    """One readable line for an exception."""
    exc_type, value, _ = err
    text = str(value).strip()
    if exc_type is AssertionError:
        # assertX(..., msg) gives "<auto text> : <msg>": keep our msg.
        if " : " in text.splitlines()[0]:
            text = text.split(" : ", 1)[1]
        return text.splitlines()[0] if text else "assertion failed"
    return "%s: %s" % (exc_type.__name__, text.splitlines()[0] if text else "")


def full_reason(err):
    exc_type, value, tb = err
    if exc_type is AssertionError:
        return str(value)
    return "".join(traceback.format_exception(exc_type, value, tb)).rstrip()


# ===========================================================================
# valgrind reports
# ===========================================================================

def _num(pattern, text):
    m = re.search(pattern, text)
    return int(m.group(1).replace(",", "")) if m else 0


def parse_valgrind(text):
    return {
        "allocs":    _num(r"total heap usage: ([\d,]+) allocs", text),
        "frees":     _num(r"([\d,]+) frees", text),
        "definite":  _num(r"definitely lost: ([\d,]+) bytes", text),
        "indirect":  _num(r"indirectly lost: ([\d,]+) bytes", text),
        "possible":  _num(r"possibly lost: ([\d,]+) bytes", text),
        "reachable": _num(r"still reachable: ([\d,]+) bytes", text),
        "errors":    _num(r"ERROR SUMMARY: ([\d,]+) errors", text),
        # Only sockets: std fds, valgrind's own log file and fds inherited
        # from the CI runner are not ours.
        "sockets":   len(re.findall(r"Open AF_INET6? socket", text)),
    }


def clean_valgrind_log(text):
    """Make the report readable: drop the '==PID==' prefixes, the banner,
    fds that are not ours, and shorten long library names."""
    skip = re.compile(r"(Memcheck,|Copyright|Using Valgrind|Command:|Parent PID:"
                      r"|For lists of detected|For counts of detected|Rerun with"
                      r"|FILE DESCRIPTORS:)")
    lines = []
    skip_fd_details = False
    for line in text.splitlines():
        line = re.sub(r"^==\d+== ?", "", line)
        # fd list: keep sockets (ours), hide std fds / valgrind's own log.
        if re.match(r"Open (file descriptor|AF_)", line):
            skip_fd_details = not line.startswith("Open AF_")
            if skip_fd_details:
                continue
        elif skip_fd_details and line.startswith("   "):
            continue
        else:
            skip_fd_details = False
        if skip.match(line) or (line == "" and (not lines or lines[-1] == "")):
            continue
        line = line.replace("std::__cxx11::basic_string<char, std::char_traits<char>, "
                            "std::allocator<char> >", "std::string")
        line = re.sub(r"\(in (/[^)]*/)?([^/)]+)\)", r"(\2)", line)   # path -> file name
        lines.append(line)
    return "\n".join(lines).strip("\n")


class MemoryCheck:
    """Result of one server run under valgrind."""

    def __init__(self, label, log_text, log_path):
        self.label = label
        self.info = parse_valgrind(log_text)
        self.report = clean_valgrind_log(log_text)
        self.log_path = log_path
        i = self.info
        self.problems = []
        if i["definite"] or i["indirect"]:
            self.problems.append("{:,} bytes leaked ({:,} definitely, {:,} indirectly lost)"
                                 .format(i["definite"] + i["indirect"], i["definite"], i["indirect"]))
        # Leaks are counted as errors too, so only report errors on their
        # own (invalid read/write, use after free, ...).
        if i["errors"] and not self.problems:
            self.problems.append("{:,} memory error(s)".format(i["errors"]))
        if i["sockets"]:
            self.problems.append("%d socket(s) still open at exit" % i["sockets"])

    @property
    def ok(self):
        return not self.problems

    def print(self, full):
        i = self.info
        if self.ok:
            text = "no leaks %s %s allocs / %s frees %s 0 errors %s no open sockets" % (
                ui.DOT, format(i["allocs"], ","), format(i["frees"], ","), ui.DOT, ui.DOT)
            if i["reachable"]:
                text += " " + ui.yellow("%s %s bytes still reachable" % (ui.DOT, format(i["reachable"], ",")))
            ui.write("    %s %s %s" % (ui.green(ui.OK), ui.cyan("valgrind"), ui.dim(text)))
        else:
            ui.write("    %s %s %s" % (ui.red(ui.FAIL), ui.cyan("valgrind"),
                                       ui.red(" %s " % ui.DOT).join(ui.red(p) for p in self.problems)))
        if full or not self.ok:
            for line in self.report.splitlines():
                ui.write("        %s %s" % (ui.dim(ui.BAR), line))
            ui.write("        %s %s" % (ui.dim(ui.BAR), ui.dim("log: " + os.path.relpath(self.log_path, ROOT))))


# Filled by Server.stop(), printed by the result at the right place.
PENDING_MEMORY = []


# ===========================================================================
# The server under test
# ===========================================================================

def free_port():
    """Ask the kernel for a port nobody is using."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    """Starts ./ircserv in the background and stops it with SIGINT."""

    def __init__(self, label):
        self.label = label
        self.port = free_port()
        log_dir = os.path.join(LOG_DIR, PASS_NAME)
        os.makedirs(log_dir, exist_ok=True)
        self.log_path = os.path.join(log_dir, label + ".server.log")
        self.vg_path = os.path.join(log_dir, label + ".valgrind.log")
        self.proc = None

    def start(self):
        cmd = [BINARY, str(self.port), PASSWORD]
        if USE_VALGRIND:
            cmd = VALGRIND_CMD + ["--log-file=" + self.vg_path] + cmd
        self.log = open(self.log_path, "w")
        self.proc = subprocess.Popen(cmd, stdout=self.log, stderr=subprocess.STDOUT)

        # Wait until the port accepts connections instead of a fixed sleep.
        deadline = time.time() + TIMEOUT
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise AssertionError("server exited at startup\n" + self.output_tail())
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=1).close()
                return
            except OSError:
                time.sleep(0.05)
        raise AssertionError("server did not start listening\n" + self.output_tail())

    def stop(self, sig=signal.SIGINT):
        """Signal the server (SIGINT = Ctrl+C by default) and check it shut
        down cleanly.

        Returns a list of problems (empty = all good)."""
        problems = []
        if self.proc.poll() is not None:
            problems.append("server died during the tests (exit %d)" % self.proc.returncode)
        else:
            self.proc.send_signal(sig)
            try:
                self.proc.wait(timeout=TIMEOUT)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
                problems.append("server ignored %s and had to be killed" % sig.name)
            if self.proc.returncode not in (0, 42):
                problems.append("server exited with %d after %s" % (self.proc.returncode, sig.name))
        self.log.close()

        if USE_VALGRIND and os.path.exists(self.vg_path):
            with open(self.vg_path) as f:
                check = MemoryCheck(self.label, f.read(), self.vg_path)
            if self.proc.returncode == 42 and check.ok:
                check.problems.append("valgrind reported errors (see log)")
            PENDING_MEMORY.append(check)
            problems += ["valgrind: " + p for p in check.problems]

        if problems:
            problems.append(self.output_tail())
        return problems

    def output_tail(self, max_lines=12, width=100):
        """Last lines of the server output, long lines cut."""
        lines = self.output().splitlines() or ["(empty)"]
        shown = [l if len(l) <= width else l[:width] + "..." for l in lines[-max_lines:]]
        head = "last %d lines of server output" % len(shown) if len(lines) > max_lines \
            else "server output"
        return "%s (full: %s):\n  %s" % (head, os.path.relpath(self.log_path, ROOT),
                                         "\n  ".join(shown))

    def output(self):
        if not self.log.closed:
            self.log.flush()
        with open(self.log_path) as f:
            return f.read().rstrip()


# ===========================================================================
# Pretty test result
# ===========================================================================

class PrettyResult(unittest.TestResult):
    """Prints one line per test, grouped by class, as the tests run."""

    def __init__(self, full_report):
        super().__init__()
        self.full_report = full_report
        self.current_class = None
        self.started = 0.0
        self.passed = 0
        self.failed_tests = set()
        self.failed_checks = 0      # server start/shutdown checks
        self.details = []           # (title, text) for the failure section
        self.memory = []            # MemoryCheck for every server run

    # -- helpers --
    def flush_memory(self):
        while PENDING_MEMORY:
            check = PENDING_MEMORY.pop(0)
            self.memory.append(check)
            check.print(self.full_report)

    def line(self, ok, title, reason=None):
        mark = ui.green(ui.OK) if ok else ui.red(ui.FAIL)
        name = title.ljust(NAME_WIDTH)
        ui.write("    %s %s %s" % (mark, name if ok else ui.red(name),
                                   ui.dim("%5.2fs" % (time.time() - self.started))))
        if reason:
            ui.write("      %s %s" % (ui.dim("└"), ui.red(reason)))

    def record_failure(self, test, title, err):
        self.failed_tests.add(test.id())
        self.details.append(("%s %s %s" % (group_title(type(test)), ui.ARROW, title),
                             full_reason(err)))

    # -- unittest hooks --
    def startTest(self, test):
        super().startTest(test)
        # Watchdog: a test that hangs fails with a clear message and the run
        # goes on to the next test, so it always reaches the summary.
        def too_slow(signum, frame):
            raise TimeoutError("test still running after %ds (TEST_LIMIT)" % TEST_LIMIT)
        signal.signal(signal.SIGALRM, too_slow)
        signal.alarm(TEST_LIMIT)
        cls = type(test)
        if cls is not self.current_class:
            self.flush_memory()     # from the previous class's tearDownClass
            self.current_class = cls
            doc = (cls.__doc__ or "").strip().splitlines()
            ui.write()
            ui.write("  %s  %s" % (ui.bold(group_title(cls)), ui.dim(doc[0] if doc else "")))
        self.started = time.time()

    def stopTest(self, test):
        signal.alarm(0)
        super().stopTest(test)

    def addSuccess(self, test):
        super().addSuccess(test)
        self.passed += 1
        self.line(True, test_title(test))
        self.flush_memory()

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self.line(False, test_title(test), short_reason(err))
        self.record_failure(test, test_title(test), err)
        self.flush_memory()

    def addError(self, test, err):
        super().addError(test, err)
        if isinstance(test, _ErrorHolder):
            # setUpClass / tearDownClass: the shared server failed to start,
            # or something went wrong when it was stopped.
            self.flush_memory()
            what = "server start" if "setUp" in test.description else "server shutdown"
            self.started = time.time()
            ui.write("    %s %s" % (ui.red(ui.FAIL), ui.red(what + " check failed")))
            ui.write("      %s %s" % (ui.dim("└"), ui.red(short_reason(err))))
            self.failed_checks += 1
            self.details.append(("%s %s %s" % (
                group_title(self.current_class) if self.current_class else test.description,
                ui.ARROW, what), full_reason(err)))
            return
        self.line(False, test_title(test), short_reason(err))
        self.record_failure(test, test_title(test), err)
        self.flush_memory()

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err is not None:
            params = ", ".join("%s=%r" % kv for kv in subtest.params.items())
            title = "%s [%s]" % (test_title(test), params)
            self.line(False, title, short_reason(err))
            self.record_failure(test, title, err)

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        ui.write("    %s %s %s" % (ui.yellow("-"), test_title(test).ljust(NAME_WIDTH),
                                   ui.yellow("skipped: " + reason)))


# ===========================================================================
# Tests
# ===========================================================================

class IrcTestCase(unittest.TestCase):
    """One server shared by every test in the class (faster, and it also
    proves the server survives everything the previous tests did)."""

    @classmethod
    def setUpClass(cls):
        cls.server = Server(cls.__name__)
        cls.server.start()

    @classmethod
    def tearDownClass(cls):
        problems = cls.server.stop()
        if problems:
            raise AssertionError("\n".join(problems))

    def setUp(self):
        self.sockets = []

    def tearDown(self):
        for s in self.sockets:
            s.close()

    # --- helpers -----------------------------------------------------------

    def connect(self):
        s = socket.create_connection(("127.0.0.1", self.server.port), timeout=TIMEOUT)
        self.sockets.append(s)
        return s

    def send_in_pieces(self, sock, *pieces):
        """Send each piece separately, with a pause, so they arrive as
        different TCP packets (the subject's `com^Dman^Dd` test)."""
        for piece in pieces:
            sock.sendall(piece)
            time.sleep(0.05)

    def assert_closed_by_server(self, sock):
        """The server must close this connection (recv() returns b'')."""
        sock.settimeout(TIMEOUT)
        try:
            while True:
                if sock.recv(4096) == b"":
                    return
        except ConnectionResetError:
            return              # closed with unread data -> RST, also closed
        except socket.timeout:
            self.fail("server did not close the connection")

    def assert_still_open(self, sock):
        """The server must NOT close this connection. Replies are fine."""
        sock.settimeout(QUIET)
        try:
            while True:
                if sock.recv(4096) == b"":
                    self.fail("server closed the connection")
        except socket.timeout:
            return
        except ConnectionResetError:
            self.fail("server reset the connection")

    def assert_gets_417(self, sock, check_open=True):
        """A 417 (line too long) must arrive, and the connection stay open.
        Only a client that was accepted, polled and read can get it."""
        sock.settimeout(TIMEOUT)
        got = b""
        try:
            while b" 417 " not in got:
                chunk = sock.recv(4096)
                if chunk == b"":
                    self.fail("server closed the connection instead of 417")
                got += chunk
        except socket.timeout:
            self.fail("no 417, got %r" % got[:80])
        if check_open:
            self.assert_still_open(sock)

    def assert_server_alive(self):
        self.assertIsNone(self.server.proc.poll(), "server process died")
        # A new client must still be served: prove it with an overlong line.
        s = self.connect()
        s.sendall(b"A" * MAX_LINE)
        self.assert_gets_417(s)


class TestArguments(unittest.TestCase):
    """./ircserv <port> <password> rejects bad input with exit 1"""
    title = "Arguments"

    def run_server(self, *args):
        return subprocess.run([BINARY] + list(args), capture_output=True, timeout=TIMEOUT)

    def assert_rejected(self, *args):
        result = self.run_server(*args)
        self.assertEqual(result.returncode, 1,
                         "args %r: expected exit 1, got %d" % (args, result.returncode))
        self.assertNotEqual(result.stderr, b"", "args %r: no error message" % (args,))

    def test_missing_arguments(self):
        """missing or extra arguments"""
        self.assert_rejected()
        self.assert_rejected("6667")
        self.assert_rejected("6667", "pw", "extra")

    def test_invalid_ports(self):
        """invalid ports (abc, 0, 65536, ...)"""
        for port in ("abc", "66a7", "-1", "0", "65536", "", "99999999999999999999"):
            with self.subTest(port=port):
                self.assert_rejected(port, PASSWORD)

    def test_empty_password(self):
        """empty password"""
        self.assert_rejected("6667", "")

    def test_port_already_in_use(self):
        """port already in use"""
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as busy:
            busy.bind(("0.0.0.0", 0))
            busy.listen(1)
            self.assert_rejected(str(busy.getsockname()[1]), PASSWORD)


class TestConnections(IrcTestCase):
    """poll loop, accept, client tracking (issues #8, #9)"""
    title = "Connections"

    def test_accepts_many_clients(self):
        """30 clients at once are all served"""
        # Each client only gets 417 if the server accepted it, polled it
        # and read from it -- a connect() alone would just sit in the backlog.
        clients = [self.connect() for _ in range(30)]
        for c in clients:
            c.sendall(b"A" * MAX_LINE)
        for c in clients:
            self.assert_gets_417(c, check_open=False)
        self.assert_still_open(clients[-1])

    def test_disconnect_does_not_affect_others(self):
        """a disconnect doesn't affect other clients"""
        # Removing an entry from the middle of the poll set must not skip
        # or break the clients after it.
        a, b, c = self.connect(), self.connect(), self.connect()
        self.assert_still_open(b)
        b.close()
        time.sleep(0.1)
        for s in (a, c):
            s.sendall(b"A" * MAX_LINE)
            self.assert_gets_417(s)

    def test_client_closes_mid_line(self):
        """client closes in the middle of a line"""
        s = self.connect()
        s.sendall(b"NICK ab")
        s.close()
        self.assert_server_alive()

    def test_client_resets_connection(self):
        """client resets the connection (RST)"""
        # SO_LINGER 0 makes close() send RST instead of a normal FIN.
        s = self.connect()
        s.sendall(b"NICK ab\r\n")
        s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\x00\x00\x00\x00\x00\x00\x00")
        s.close()
        self.assert_server_alive()

    def test_many_connect_disconnect_cycles(self):
        """100 connect/close cycles (fd reuse)"""
        # Freed fds get reused; stale map/poll entries would break this.
        for _ in range(100):
            s = socket.create_connection(("127.0.0.1", self.server.port), timeout=TIMEOUT)
            s.close()
        self.assert_server_alive()


class TestInputBuffering(IrcTestCase):
    """TCP may split or glue messages"""
    title = "Input buffering"

    def test_subject_partial_command(self):
        """subject test: 'com' + 'man' + 'd\\n'"""
        s = self.connect()
        self.send_in_pieces(s, b"com", b"man", b"d\n")
        self.assert_still_open(s)

    def test_buffer_kept_between_recv(self):
        """data kept between recv() calls"""
        # 300 + 300 bytes with no '\n': only overlong (417) if the server
        # kept the first 300 bytes while waiting for the rest.
        s = self.connect()
        self.send_in_pieces(s, b"A" * 300, b"A" * 300)
        self.assert_gets_417(s)

    def test_buffer_cleared_after_line(self):
        """processed lines removed from buffer"""
        # Same 600 bytes, but with line ends: each line is short, so the
        # server must remove processed lines from the buffer.
        s = self.connect()
        self.send_in_pieces(s, b"A" * 299 + b"\n", b"A" * 299 + b"\n")
        self.assert_still_open(s)

    def test_several_commands_in_one_send(self):
        """several commands in one send()"""
        s = self.connect()
        s.sendall(b"PASS testpass\r\nNICK ana\r\nUSER ana 0 * :Ana P\r\n")
        self.assert_still_open(s)

    def test_bare_lf_accepted(self):
        """bare '\\n' accepted as line end"""
        s = self.connect()
        s.sendall(b"PING x\n")
        self.assert_still_open(s)

    def test_garbage_lines_ignored(self):
        """garbage lines ignored, no disconnect"""
        s = self.connect()
        s.sendall(b"\r\n\r\n:\r\n: NICK\r\n123456\r\nNI CK\x00x\r\n\xff\xfe\r\n")
        self.assert_still_open(s)


class TestLineLimit(IrcTestCase):
    """512 bytes including \\r\\n (RFC 2812 2.3)"""
    title = "Line limit"

    def test_max_length_line_accepted(self):
        """510 chars + '\\r\\n' accepted"""
        s = self.connect()
        s.sendall(b"A" * (MAX_LINE - 2) + b"\r\n")
        self.assert_still_open(s)

    def test_511_bytes_without_newline_kept(self):
        """511 bytes without '\\n' kept"""
        s = self.connect()
        s.sendall(b"A" * (MAX_LINE - 1))
        self.assert_still_open(s)

    def test_512_bytes_without_newline_gets_417(self):
        """512 bytes without '\\n' -> 417, connection kept"""
        s = self.connect()
        s.sendall(b"A" * MAX_LINE)
        self.assert_gets_417(s)


class ReplyTestCase(IrcTestCase):
    """Base for tests that read the server's replies."""

    def setUp(self):
        super().setUp()
        self.inbox = {}             # socket -> bytes received, not yet split

    # --- reading replies ---------------------------------------------------

    def read_line(self, sock, timeout):
        """Next full line from the server (with its "\\r\\n"), or None."""
        buf = self.inbox.get(sock, b"")
        deadline = time.time() + timeout
        while b"\n" not in buf:
            left = deadline - time.time()
            if left <= 0:
                self.inbox[sock] = buf
                return None
            sock.settimeout(left)
            try:
                chunk = sock.recv(4096)
            except socket.timeout:
                continue
            except ConnectionResetError:
                chunk = b""
            if chunk == b"":
                self.inbox[sock] = buf
                return None         # closed: callers treat it like silence
            buf += chunk
        line, buf = buf.split(b"\n", 1)
        self.inbox[sock] = buf
        return line + b"\n"

    def parse(self, raw):
        """b":srv 001 ana :Welcome" -> ("001", ["ana", "Welcome"])."""
        self.assertTrue(raw.endswith(b"\r\n"), "reply not ended by \\r\\n: %r" % raw)
        self.assertLessEqual(len(raw), MAX_LINE, "reply longer than 512 bytes: %r" % raw[:80])
        text = raw[:-2].decode("utf-8", "replace")
        if text.startswith(":"):
            text = text.split(" ", 1)[1] if " " in text else ""
        head, _, trailing = text.partition(" :")
        words = head.split()
        params = words[1:] + ([trailing] if _ else [])
        return (words[0] if words else ""), params

    def expect(self, sock, code):
        """Read until reply `code` arrives; return its params. Every line
        read on the way is checked for "\\r\\n" and the 512-byte limit."""
        seen = []
        while True:
            raw = self.read_line(sock, TIMEOUT)
            if raw is None:
                self.fail("expected %s, got %s" % (code, ", ".join(seen) or "nothing"))
            got, params = self.parse(raw)
            if got == code:
                return params
            seen.append(got)

    def expect_none(self, sock, *codes):
        """None of `codes` may arrive within QUIET (closing is also fine)."""
        while True:
            raw = self.read_line(sock, QUIET)
            if raw is None:
                return
            got, params = self.parse(raw)
            self.assertNotIn(got, codes, "unexpected %s %r" % (got, params))

    def codes_until(self, sock, last):
        """Every reply code read until `last` arrives (inclusive)."""
        codes = []
        while not codes or codes[-1] != last:
            raw = self.read_line(sock, TIMEOUT)
            if raw is None:
                self.fail("expected %s, got %s" % (last, ", ".join(codes) or "nothing"))
            codes.append(self.parse(raw)[0])
        return codes

    # --- registering ---------------------------------------------------------

    def register(self, nick, user="user"):
        """New client that completed PASS/NICK/USER and got its welcome."""
        s = self.connect()
        s.sendall(("PASS %s\r\nNICK %s\r\nUSER %s 0 * :Real Name\r\n"
                   % (PASSWORD, nick, user)).encode())
        self.expect(s, "004")
        return s


class TestRegistration(ReplyTestCase):
    """PASS / NICK / USER and welcome 001-004 (issues #14, #15)"""
    title = "Registration"

    def test_welcome_pass_nick_user(self):
        """PASS NICK USER -> 001 002 003 004"""
        s = self.connect()
        s.sendall(b"PASS testpass\r\nNICK ana\r\nUSER anau 0 * :Ana P\r\n")
        self.assertEqual(self.codes_until(s, "004"), ["001", "002", "003", "004"])

    def test_welcome_pass_user_nick(self):
        """PASS USER NICK -> 001 002 003 004"""
        s = self.connect()
        s.sendall(b"PASS testpass\r\nUSER bobu 0 * :Bob\r\nNICK bob\r\n")
        self.assertEqual(self.codes_until(s, "004"), ["001", "002", "003", "004"])

    def test_registration_order_pass_before_last_nick_user(self):
        """PASS may appear between NICK and USER in either order"""
        sequences = (
            b"NICK rpr1\r\nPASS testpass\r\nUSER rpr1 0 * :Rpr1\r\n",
            b"USER rpr2 0 * :Rpr2\r\nPASS testpass\r\nNICK rpr2\r\n",
        )

        for sequence in sequences:
            with self.subTest(sequence=sequence):
                s = self.connect()
                s.sendall(sequence)
                self.assertEqual(
                    self.codes_until(s, "004"), ["001", "002", "003", "004"]
                )

    def test_pass_required_before_final_nick_user_field(self):
        """the second of NICK/USER is rejected until PASS has succeeded"""
        s = self.connect()
        s.sendall(b"NICK rpr3\r\nUSER rpr3 0 * :Rpr3\r\n")
        self.assertEqual(self.expect(s, "464")[-1], "Password required")
        self.expect_none(s, "001")

        s.sendall(b"PASS testpass\r\nUSER rpr3 0 * :Rpr3\r\n")
        self.assertEqual(self.codes_until(s, "004"), ["001", "002", "003", "004"])

    def test_welcome_identity(self):
        """001 addressed to nick, names nick!user@host"""
        s = self.connect()
        s.sendall(b"PASS testpass\r\nNICK carl\r\nUSER carlu 0 * :Carl\r\n")
        params = self.expect(s, "001")
        self.assertEqual(params[0], "carl", "001 target")
        self.assertIn("carl!carlu@", params[-1], "001 text")

    def test_welcome_sent_once(self):
        """second USER -> 462, no second welcome"""
        s = self.register("dora")
        s.sendall(b"USER again 0 * :Again\r\n")
        self.expect(s, "462")
        self.expect_none(s, "001")

    def test_steps_alone_do_not_register(self):
        """NICK alone / USER alone: no welcome"""
        a = self.connect()
        a.sendall(b"PASS testpass\r\nNICK lone\r\n")
        b = self.connect()
        b.sendall(b"PASS testpass\r\nUSER lone 0 * :Lone\r\n")
        self.expect_none(a, "001")
        self.expect_none(b, "001")

    def test_pass_without_param(self):
        """PASS without parameter -> 461"""
        s = self.connect()
        s.sendall(b"PASS\r\n")
        self.assertEqual(self.expect(s, "461")[:2], ["*", "PASS"])

    def test_wrong_password(self):
        """wrong PASS -> 464, never welcomed"""
        s = self.connect()
        s.sendall(b"PASS wrong\r\nNICK eve\r\nUSER eve 0 * :Eve\r\n")
        self.expect(s, "464")
        self.expect_none(s, "001")

    def test_no_password(self):
        """NICK + USER without PASS: final registration field gets 464"""
        s = self.connect()
        s.sendall(b"NICK frank\r\nUSER frank 0 * :Frank\r\n")
        self.assertEqual(self.expect(s, "464")[-1], "Password required")
        self.expect_none(s, "001")

    def test_pass_after_registration(self):
        """PASS after registration -> 462"""
        s = self.register("gina")
        s.sendall(b"PASS testpass\r\n")
        self.expect(s, "462")

    def test_nick_without_param(self):
        """NICK without parameter -> 431"""
        s = self.connect()
        s.sendall(b"PASS testpass\r\nNICK\r\n")
        self.expect(s, "431")

    def test_invalid_nicknames(self):
        """invalid nicknames -> 432"""
        for nick in ("1abc", "-abc", "toolongnick", "a@b", "a.b", "a#b"):
            with self.subTest(nick=nick):
                s = self.connect()
                s.sendall(("PASS testpass\r\nNICK %s\r\n" % nick).encode())
                self.expect(s, "432")

    def test_valid_special_nickname(self):
        """nick with []\\`_^{|}- is accepted"""
        s = self.connect()
        s.sendall(b"PASS testpass\r\nNICK [a]_^{|}-\r\nUSER sp 0 * :Sp\r\n")
        self.assertEqual(self.expect(s, "001")[0], "[a]_^{|}-")

    def test_nickname_in_use(self):
        """nick in use (any case) -> 433"""
        self.register("Hana")
        s = self.connect()
        s.sendall(b"PASS testpass\r\nNICK hANA\r\n")
        self.assertEqual(self.expect(s, "433")[1], "hANA")

    def test_nickname_held_before_registration(self):
        """unregistered client's nick is taken too"""
        a = self.connect()
        a.sendall(b"PASS testpass\r\nNICK ivan\r\n")
        self.assert_still_open(a)
        b = self.connect()
        b.sendall(b"PASS testpass\r\nNICK ivan\r\n")
        self.expect(b, "433")

    def test_nick_without_pass_does_not_block_registration(self):
        """an unauthenticated nickname holder cannot block a valid client"""
        squatter = self.connect()
        squatter.sendall(b"NICK shared\r\n")

        owner = self.connect()
        owner.sendall(
            b"PASS testpass\r\n"
            b"NICK shared\r\n"
            b"USER sharedu 0 * :Shared User\r\n"
        )
        self.assertEqual(
            self.codes_until(owner, "004"), ["001", "002", "003", "004"]
        )

    def test_duplicate_nick_is_checked_at_registration(self):
        """an unauthenticated nick holder gets 433 when later registering"""
        squatter = self.connect()
        squatter.sendall(b"NICK delayed\r\n")

        owner = self.connect()
        owner.sendall(
            b"PASS testpass\r\n"
            b"NICK delayed\r\n"
            b"USER delayedu 0 * :Delayed User\r\n"
        )
        self.assertEqual(
            self.codes_until(owner, "004"), ["001", "002", "003", "004"]
        )

        squatter.sendall(
            b"PASS testpass\r\n"
            b"USER squatteru 0 * :Squatter\r\n"
        )
        self.assertEqual(self.expect(squatter, "433")[1], "delayed")
        self.expect_none(squatter, "001")

        squatter.sendall(b"NICK delayed2\r\n")
        self.assertEqual(
            self.codes_until(squatter, "004"), ["001", "002", "003", "004"]
        )

    def test_privmsg_skips_unauthenticated_nick_holder(self):
        """PRIVMSG reaches the authenticated owner, not the squatter"""
        squatter = self.connect()
        squatter.sendall(b"NICK routed\r\n")

        owner = self.connect()
        owner.sendall(
            b"PASS testpass\r\n"
            b"NICK routed\r\n"
            b"USER routedu 0 * :Routed User\r\n"
        )
        self.codes_until(owner, "004")

        sender = self.register("sender")
        sender.sendall(b"PRIVMSG routed :hello\r\n")

        self.assertEqual(self.expect(owner, "PRIVMSG"), ["routed", "hello"])
        self.assertIsNone(
            self.read_line(squatter, QUIET),
            "message was delivered to the unauthenticated nickname holder",
        )

    def test_retry_after_nick_in_use(self):
        """433, then another nick -> welcome"""
        self.register("jack")
        s = self.connect()
        s.sendall(b"PASS testpass\r\nNICK jack\r\nUSER jack 0 * :Jack\r\n")
        self.expect(s, "433")
        s.sendall(b"NICK jack2\r\n")
        self.assertEqual(self.expect(s, "001")[0], "jack2")

    def test_nickname_freed_on_disconnect(self):
        """nick is free again after disconnect"""
        s = self.register("kira")
        s.close()
        time.sleep(QUIET)
        self.register("kira")

    def test_user_not_enough_params(self):
        """USER with 3 parameters -> 461"""
        s = self.connect()
        s.sendall(b"PASS testpass\r\nUSER a 0 *\r\n")
        self.assertEqual(self.expect(s, "461")[1], "USER")

    def test_long_username_reply_fits(self):
        """long username: no reply over 512 bytes"""
        s = self.connect()
        s.sendall(b"PASS testpass\r\nNICK long\r\nUSER " + b"u" * 450 + b" 0 * :Long\r\n")
        # expect_none() parses every line, which checks the 512-byte limit.
        self.expect_none(s)

    def test_known_commands_before_registration(self):
        """known commands before registration -> 451"""
        # Agreed in #23 / #38: a command we implement, but which needs
        # registration, gets 451 (unknown ones get 421, see the review group).
        for line in (b"JOIN #x", b"PART #x", b"PRIVMSG bob :hi", b"KICK #x bob",
                     b"INVITE bob #x", b"TOPIC #x", b"MODE #x +i"):
            with self.subTest(line=line):
                s = self.connect()
                s.sendall(b"PASS testpass\r\n" + line + b"\r\n")
                self.expect(s, "451")

    def assert_no_reply(self, sock):
        """Nothing at all comes back, and the connection stays open."""
        raw = self.read_line(sock, QUIET)
        self.assertIsNone(raw, "unexpected reply %r" % raw)
        self.assert_still_open(sock)

    def test_notice_before_registration_silent(self):
        """NOTICE before registration: no reply"""
        # RFC 2812 3.3.2: servers MUST NOT send error replies to a NOTICE,
        # so not even 451.
        s = self.connect()
        s.sendall(b"PASS testpass\r\nNOTICE bob :hi\r\n")
        self.assert_no_reply(s)

    def test_notice_unknown_target_silent(self):
        """NOTICE to unknown nick: no reply (no 401)"""
        s = self.register("mona")
        s.sendall(b"NOTICE nobody :hi\r\n")
        self.assert_no_reply(s)


class TestPingPong(ReplyTestCase):
    """PING and PONG received by the server (#54)"""
    title = "PING / PONG"

    def test_ping_before_and_after_registration(self):
        """PING echoes the token before and after registration"""
        unregistered = self.connect()
        unregistered.sendall(b"PING :before registration\r\n")
        self.assertEqual(self.read_line(unregistered, TIMEOUT),
                         b":ircserv PONG ircserv :before registration\r\n")

        registered = self.register("pinger")
        registered.sendall(b"ping token\r\n")
        self.assertEqual(self.read_line(registered, TIMEOUT),
                         b":ircserv PONG ircserv :token\r\n")

    def test_missing_and_empty_origin(self):
        """PING and PONG without an origin return 409"""
        s = self.connect()
        for line in (b"PING", b"PING :", b"PONG", b"PONG :"):
            with self.subTest(line=line):
                s.sendall(line + b"\r\n")
                self.assertEqual(self.read_line(s, TIMEOUT),
                                 b":ircserv 409 * :No origin specified\r\n")

    def test_pong_is_silent(self):
        """valid PONG receives no reply and leaves the connection usable"""
        s = self.register("ponger")
        s.sendall(b"PONG :token\r\nPONG token IRCserv\r\nPING :still here\r\n")
        self.assertEqual(self.read_line(s, TIMEOUT),
                         b":ircserv PONG ircserv :still here\r\n")
        self.assertIsNone(self.read_line(s, QUIET), "unexpected PONG reply")

    def test_optional_local_destination(self):
        """local server destination is matched case-insensitively"""
        s = self.connect()
        s.sendall(b"PING token IRCSERV\r\n")
        self.assertEqual(self.read_line(s, TIMEOUT),
                         b":ircserv PONG ircserv :token\r\n")
        s.sendall(b"PONG token IrCsErV\r\nPING :after pong\r\n")
        self.assertEqual(self.read_line(s, TIMEOUT),
                         b":ircserv PONG ircserv :after pong\r\n")

    def test_unknown_destination(self):
        """PING and PONG with an unknown destination return 402"""
        s = self.connect()
        for command in (b"PING", b"PONG"):
            with self.subTest(command=command):
                s.sendall(command + b" token other.example\r\n")
                self.assertEqual(self.read_line(s, TIMEOUT),
                                 b":ircserv 402 * other.example :No such server\r\n")

    def test_invalid_destination_is_safe(self):
        """empty, malformed and overlong destinations get a safe 402"""
        s = self.connect()
        for target in (b":", b":bad server", b"::bad", b"x" * 490):
            with self.subTest(target=target):
                s.sendall(b"PING token " + target + b"\r\n")
                self.assertEqual(self.read_line(s, TIMEOUT),
                                 b":ircserv 402 * * :No such server\r\n")

    def test_too_many_parameters(self):
        """extra parameters return 400 for both commands"""
        s = self.connect()
        for command in (b"PING", b"PONG"):
            with self.subTest(command=command):
                s.sendall(command + b" a b c\r\n")
                self.assertEqual(self.read_line(s, TIMEOUT),
                                 b":ircserv 400 * " + command + b" :Too many parameters\r\n")

    def test_pong_line_limit(self):
        """largest fitting token is echoed; the next byte gets an error"""
        s = self.connect()
        prefix = b":ircserv PONG ircserv :"
        token = b"x" * (MAX_LINE - 2 - len(prefix))
        s.sendall(b"PING :" + token + b"\r\n")
        raw = self.read_line(s, TIMEOUT)
        self.assertEqual(raw, prefix + token + b"\r\n")
        self.assertEqual(len(raw), MAX_LINE)

        s.sendall(b"PING :" + token + b"x\r\n")
        self.assertEqual(self.read_line(s, TIMEOUT),
                         b":ircserv 400 * PING :Response too long\r\n")
        s.sendall(b"PING :after limit\r\n")
        self.assertEqual(self.read_line(s, TIMEOUT),
                         b":ircserv PONG ircserv :after limit\r\n")

    def test_fragmented_and_pipelined_commands(self):
        """fragmented PING and pipelined PING/PONG preserve reply order"""
        s = self.connect()
        self.send_in_pieces(s, b"PI", b"NG :fragmented\r", b"\n")
        self.assertEqual(self.read_line(s, TIMEOUT),
                         b":ircserv PONG ircserv :fragmented\r\n")

        s.sendall(b"PING :one\r\nPONG :silent\r\nPING :two\r\n")
        self.assertEqual(self.read_line(s, TIMEOUT),
                         b":ircserv PONG ircserv :one\r\n")
        self.assertEqual(self.read_line(s, TIMEOUT),
                         b":ircserv PONG ircserv :two\r\n")
        self.assertIsNone(self.read_line(s, QUIET), "unexpected extra reply")

    def test_ping_only_replies_to_sender(self):
        """PING does not send anything to an unrelated client"""
        sender = self.register("pingone")
        other = self.register("pingtwo")
        sender.sendall(b"PING :sender\r\n")
        self.assertEqual(self.read_line(sender, TIMEOUT),
                         b":ircserv PONG ircserv :sender\r\n")
        self.assertIsNone(self.read_line(other, QUIET), "unexpected broadcast")
        other.sendall(b"PING :other\r\n")
        self.assertEqual(self.read_line(other, TIMEOUT),
                         b":ircserv PONG ircserv :other\r\n")


class TestParseErrors(ReplyTestCase):
    """lines the parser rejects (#24)"""
    title = "Parse errors"

    def test_line_too_long(self):
        """511 chars + '\\n' -> 417, connection kept"""
        # 511 + "\r\n" would be 513 bytes and be cut by the buffer limit
        # (Line limit), so only a bare '\n' can bring it to the parser.
        s = self.register("ptl")
        s.sendall(b"PRIVMSG ptl :" + b"x" * (MAX_LINE - 1 - len("PRIVMSG ptl :")) + b"\n")
        self.assertEqual(self.expect(s, "417")[0], "ptl")
        self.assert_still_open(s)

    def test_long_line_discarded_connection_kept(self):
        """600-byte line -> one 417; next line works"""
        s = self.register("pld")
        s.sendall(b"PRIVMSG pld :" + b"x" * 600 + b"\r\nPING :after\r\n")
        self.assertEqual(self.expect(s, "417")[0], "pld")
        self.assertEqual(self.read_line(s, TIMEOUT), b":ircserv PONG ircserv :after\r\n")
        self.assertIsNone(self.read_line(s, QUIET), "more than one reply")
        self.assert_still_open(s)

    def test_tail_of_long_line_not_run(self):
        """the end of a too-long line is never run as a command"""
        # Without discarding, the bytes after the first 512 would be read
        # as a new line: here a PING whose PONG must never come.
        s = self.register("ptail")
        s.sendall(b"A" * 600 + b" PING :tail\r\nPING :real\r\n")
        self.expect(s, "417")
        self.assertEqual(self.read_line(s, TIMEOUT), b":ircserv PONG ircserv :real\r\n")
        self.assertIsNone(self.read_line(s, QUIET), "tail of the long line was run")

    def test_long_line_in_pieces(self):
        """long line split over many sends: one 417, then normal"""
        s = self.register("ppc")
        self.send_in_pieces(s, b"PRIVMSG ppc :" + b"x" * 400, b"x" * 400, b"x" * 400,
                            b"x\r\nPING :ok\r\n")
        self.expect(s, "417")
        self.assertEqual(self.read_line(s, TIMEOUT), b":ircserv PONG ircserv :ok\r\n")
        self.assertIsNone(self.read_line(s, QUIET), "more than one 417")

    def test_endless_line_bounded(self):
        """64 KB without '\\n': one 417, connection kept, memory bounded"""
        s = self.register("pinf")
        for _ in range(16):
            s.sendall(b"z" * 4096)
        self.expect(s, "417")
        s.sendall(b"\nPING :end\r\n")
        self.assertEqual(self.read_line(s, TIMEOUT), b":ircserv PONG ircserv :end\r\n")

    def test_long_private_message(self):
        """HexChat /msg case: long PRIVMSG to a user -> 417 to sender only"""
        a = self.register("plma")
        b = self.register("plmb")
        a.sendall(b"PRIVMSG plmb :" + b"y" * 700 + b"\r\n")
        self.expect(a, "417")
        self.assertIsNone(self.read_line(b, QUIET), "receiver got part of it")
        a.sendall(b"PRIVMSG plmb :short one\r\n")
        raw = self.read_line(b, TIMEOUT)
        self.assertIsNotNone(raw, "sender can no longer talk")
        self.assertEqual(self.parse(raw), ("PRIVMSG", ["plmb", "short one"]))

    def test_malformed_line_ignored(self):
        """malformed line (prefix only) -> no reply, connection kept"""
        s = self.register("pmf")
        s.sendall(b":onlyaprefix\r\n")
        raw = self.read_line(s, QUIET)
        self.assertIsNone(raw, "unexpected reply %r" % raw)
        self.assert_still_open(s)


class TestRegistrationReview(ReplyTestCase):
    """agreed in the reviews of #37 and #38"""
    title = "Registration (review)"

    def test_nick_change_is_echoed(self):
        """registered NICK change echoed to client"""
        s = self.register("lena", user="lenau")
        s.sendall(b"NICK lena2\r\n")
        raw = self.read_line(s, TIMEOUT)
        self.assertIsNotNone(raw, "no reply to NICK change")
        self.assertTrue(raw.startswith(b":lena!lenau@"), "bad prefix: %r" % raw)
        self.assertEqual(self.parse(raw), ("NICK", ["lena2"]))

    def test_second_user_before_nick(self):
        """second USER before NICK -> 462"""
        s = self.connect()
        s.sendall(b"PASS testpass\r\nUSER first 0 * :First\r\nUSER second 0 * :Second\r\n")
        self.expect(s, "462")

    def test_cap_support(self):
        """CAP LS/LIST/REQ/END works before registration"""
        s = self.connect()

        s.sendall(b"CAP LS 302\r\n")
        self.assertEqual(self.read_line(s, TIMEOUT), b":ircserv CAP * LS :\r\n")

        s.sendall(b"CAP LIST\r\n")
        self.assertEqual(self.read_line(s, TIMEOUT), b":ircserv CAP * LIST :\r\n")

        s.sendall(b"CAP REQ :sasl\r\n")
        self.assertEqual(self.read_line(s, TIMEOUT), b":ircserv CAP * NAK :sasl\r\n")

        s.sendall(b"CAP END\r\n")
        self.expect_none(s, "421")

        s.sendall(b"PASS testpass\r\nNICK capnick\r\nUSER capnick 0 * :CAP User\r\n")
        self.expect(s, "001")
        self.assert_still_open(s)

    def test_unknown_command(self):
        """unknown command -> 421, registered or not"""
        # Agreed in #23 / #38: unknown commands get 421 even before
        # registration (some clients send CAP before registering).
        for registered, line in ((False, b"FOO bar"),
                                 (True, b"FOO bar")):
            with self.subTest(registered=registered, line=line):
                if registered:
                    s = self.register("nora")
                else:
                    s = self.connect()
                    s.sendall(b"PASS testpass\r\n")
                s.sendall(line + b"\r\n")
                params = self.expect(s, "421")
                self.assertEqual(params[1], line.split()[0].decode(), "421 names the command")


class ChannelTestCase(ReplyTestCase):
    """Base for the channel and message tests.

    The server is shared by the whole class, so every test uses its own
    nicks and channel names."""

    def send(self, sock, *lines):
        sock.sendall("".join(line + "\r\n" for line in lines).encode())

    def expect_msg(self, sock, command):
        """Read until a `command` message (JOIN, PRIVMSG...) arrives; return
        (source, params), source being the "nick!user@host" that sent it."""
        seen = []
        while True:
            raw = self.read_line(sock, TIMEOUT)
            if raw is None:
                self.fail("expected %s, got %s" % (command, ", ".join(seen) or "nothing"))
            got, params = self.parse(raw)
            if got == command:
                text = raw.decode("utf-8", "replace")
                source = text[1:].split(" ", 1)[0] if text.startswith(":") else ""
                return source, params
            seen.append(got)

    def join(self, sock, channel, key=None):
        """JOIN `channel` and read up to its 366; return the 353 names."""
        self.send(sock, "JOIN " + channel + (" " + key if key else ""))
        names, seen = [], []
        while True:
            raw = self.read_line(sock, TIMEOUT)
            if raw is None:
                self.fail("JOIN %s: expected 366, got %s" % (channel, ", ".join(seen) or "nothing"))
            code, params = self.parse(raw)
            if code == "353" and params[2].lower() == channel.lower():
                names += params[-1].split()
            elif code == "366" and params[1].lower() == channel.lower():
                return names
            seen.append(code)

    def drain(self, *socks):
        """Throw away everything already sent to these clients."""
        for sock in socks:
            while self.read_line(sock, QUIET) is not None:
                pass

    def assert_no_reply(self, sock):
        """Nothing at all comes back, and the connection stays open."""
        raw = self.read_line(sock, QUIET)
        self.assertIsNone(raw, "unexpected reply %r" % raw)
        self.assert_still_open(sock)

    def channel(self, name, *nicks):
        """Register `nicks`; the first creates `name` (operator), the others
        join it. Returns the sockets with nothing left to read."""
        socks = [self.register(nick, user=nick) for nick in nicks]
        for sock in socks:
            self.join(sock, name)
        self.drain(*socks)
        return socks


class TestJoinPart(ChannelTestCase):
    """JOIN / PART and channel storage (PRs #42, #43)"""
    title = "Channels: JOIN / PART"

    def test_join_creates_channel(self):
        """JOIN new channel -> JOIN, 353 @creator, 366"""
        a = self.register("jpa1", user="ua")
        self.send(a, "JOIN #jp1")
        source, params = self.expect_msg(a, "JOIN")
        self.assertTrue(source.startswith("jpa1!ua@"), "JOIN source %r" % source)
        self.assertEqual(params, ["#jp1"])
        names = self.expect(a, "353")
        self.assertEqual(names[2], "#jp1", "353 channel")
        self.assertEqual(names[-1].split(), ["@jpa1"], "creator is operator")
        self.assertEqual(self.expect(a, "366")[1], "#jp1")

    def test_second_member(self):
        """2nd JOIN: everyone sees it, 353 lists both"""
        a, = self.channel("#jp2", "jpa2")
        b = self.register("jpb2")
        self.assertEqual(sorted(self.join(b, "#jp2")), ["@jpa2", "jpb2"])
        source, params = self.expect_msg(a, "JOIN")
        self.assertTrue(source.startswith("jpb2!"), "JOIN source %r" % source)
        self.assertEqual(params, ["#jp2"])

    def test_who_lists_channel_members(self):
        """WHO #channel -> 352 for each member with status, then 315"""
        a, b = self.channel("#who1", "whoa", "whob")
        self.send(a, "WHO #who1")

        members = {}
        for _ in range(2):
            params = self.expect(a, "352")
            self.assertEqual(params[1], "#who1")
            members[params[5]] = params[6]

        self.assertEqual(members, {"whoa": "H@", "whob": "H"})
        end = self.expect(a, "315")
        self.assertEqual(end[1], "#who1")

    def test_who_unknown_targets_only_end_list(self):
        """unknown channel and nickname targets return only 315"""
        a, = self.channel("#who2", "who2user")

        for target in ("#who-missing", "who2user"):
            with self.subTest(target=target):
                self.send(a, "WHO " + target)
                raw = self.read_line(a, TIMEOUT)
                self.assertIsNotNone(raw, "missing RPL_ENDOFWHO")
                self.assertEqual(self.parse(raw)[0], "315")
                self.assertEqual(self.parse(raw)[1][1], target)
                self.assertIsNone(
                    self.read_line(a, QUIET),
                    "WHO returned an unexpected extra reply",
                )

    def test_who_without_target(self):
        """WHO without a target returns 461"""
        a = self.register("who3")
        self.send(a, "WHO")
        params = self.expect(a, "461")
        self.assertEqual(params[1], "WHO")

    def test_who_operator_filter(self):
        """WHO #channel o returns only operators"""
        op, member = self.channel("#who4", "whoop", "whomem")
        self.send(op, "WHO #who4 o")

        row = self.expect(op, "352")
        self.assertEqual(row[1], "#who4")
        self.assertEqual(row[5], "whoop")
        self.assertEqual(row[6], "H@")

        end = self.expect(op, "315")
        self.assertEqual(end[1], "#who4")
        self.assertIsNone(
            self.read_line(op, QUIET),
            "WHO operator filter returned another member",
        )

    def test_who_before_registration(self):
        """WHO before registration returns 451"""
        client = self.connect()
        self.send(client, "WHO #who5")
        params = self.expect(client, "451")
        self.assertEqual(params[-1], "You have not registered")

    def test_channel_name_case_insensitive(self):
        """#CaseA and #casea are the same channel"""
        self.channel("#CaseA", "jpa3")
        b = self.register("jpb3")
        self.assertIn("@jpa3", self.join(b, "#casea"))

    def test_join_several(self):
        """JOIN #a,#b joins both"""
        a = self.register("jpa4")
        self.send(a, "JOIN #jp4a,#jp4b")
        self.assertEqual(self.expect(a, "366")[1], "#jp4a")
        self.assertEqual(self.expect(a, "366")[1], "#jp4b")

    def test_bad_channel_names(self):
        """bad channel names -> 476"""
        a = self.register("jpa5")
        for name in ("foo", "#", "#" + "x" * 50):
            with self.subTest(name=name[:12]):
                self.send(a, "JOIN " + name)
                self.expect(a, "476")

    def test_join_without_param(self):
        """JOIN without parameter -> 461"""
        a = self.register("jpa6")
        self.send(a, "JOIN")
        self.assertEqual(self.expect(a, "461")[1], "JOIN")

    def test_join_twice_is_silent(self):
        """JOIN a channel you are on: no reply"""
        a, = self.channel("#jp7", "jpa7")
        self.send(a, "JOIN #jp7")
        self.assert_no_reply(a)

    def test_join_zero_parts_all(self):
        """JOIN 0 leaves every channel"""
        a = self.register("jpa8")
        self.join(a, "#jp8a")
        self.join(a, "#jp8b")
        b, = self.channel("#jp8a", "jpb8")
        self.drain(a)
        self.send(a, "JOIN 0")
        self.assertEqual(sorted([self.expect_msg(a, "PART")[1][0],
                                 self.expect_msg(a, "PART")[1][0]]), ["#jp8a", "#jp8b"])
        source, params = self.expect_msg(b, "PART")
        self.assertTrue(source.startswith("jpa8!"), "PART source %r" % source)

    def test_part(self):
        """PART with reason reaches every member"""
        a, b = self.channel("#jp9", "jpa9", "jpb9")
        self.send(b, "PART #jp9 :see you")
        for sock in (a, b):
            source, params = self.expect_msg(sock, "PART")
            self.assertTrue(source.startswith("jpb9!"), "PART source %r" % source)
            self.assertEqual(params, ["#jp9", "see you"])

    def test_part_errors(self):
        """PART errors: 403, 442, 461"""
        self.channel("#jp10", "jpa10")
        b = self.register("jpb10")
        self.send(b, "PART #nochan10")
        self.expect(b, "403")
        self.send(b, "PART #jp10")
        self.expect(b, "442")
        self.send(b, "PART")
        self.expect(b, "461")

    def test_empty_channel_is_deleted(self):
        """last member leaves: channel is created anew"""
        a, = self.channel("#jp11", "jpa11")
        self.send(a, "PART #jp11")
        self.expect_msg(a, "PART")
        b = self.register("jpb11")
        self.assertEqual(self.join(b, "#jp11"), ["@jpb11"], "new channel, new operator")

    def test_disconnect_leaves_channels(self):
        """disconnected client is no longer a member"""
        a, b = self.channel("#jp12", "jpa12", "jpb12")
        b.close()
        time.sleep(QUIET)
        c = self.register("jpc12")
        self.assertEqual(sorted(self.join(c, "#jp12")), ["@jpa12", "jpc12"])


class TestChannelMode(ChannelTestCase):
    """MODE i, t, k, o, l (PR #44)"""
    title = "Channels: MODE"

    def test_mode_query(self):
        """MODE #chan -> 324"""
        a, = self.channel("#mo1", "moa1")
        self.send(a, "MODE #mo1")
        self.assertEqual(self.expect(a, "324")[1:3], ["#mo1", "+"])

    def test_invite_only(self):
        """+i is announced and blocks JOIN with 473"""
        a, b = self.channel("#mo2", "moa2", "mob2")
        self.send(a, "MODE #mo2 +i")
        source, params = self.expect_msg(b, "MODE")
        self.assertTrue(source.startswith("moa2!"), "MODE source %r" % source)
        self.assertEqual(params, ["#mo2", "+i"])
        c = self.register("moc2")
        self.send(c, "JOIN #mo2")
        self.expect(c, "473")

    def test_key(self):
        """+k: JOIN needs the key (475); -k removes it"""
        a, = self.channel("#mo3", "moa3")
        self.send(a, "MODE #mo3 +k s3cret")
        self.assertEqual(self.expect_msg(a, "MODE")[1], ["#mo3", "+k", "s3cret"])
        b = self.register("mob3")
        self.send(b, "JOIN #mo3")
        self.expect(b, "475")
        self.send(b, "JOIN #mo3 wrong")
        self.expect(b, "475")
        self.join(b, "#mo3", "s3cret")
        self.send(a, "MODE #mo3 -k s3cret")
        self.expect_msg(a, "MODE")
        c = self.register("moc3")
        self.join(c, "#mo3")

    def test_remove_key_without_parameter(self):
        """-k without the key removes it and tells the members"""
        a, b = self.channel("#mo15", "moa15", "mob15")
        self.send(a, "MODE #mo15 +k s3cret")
        self.expect_msg(b, "MODE")
        self.send(a, "MODE #mo15 -k")
        self.assertEqual(self.expect_msg(b, "MODE")[1][:2], ["#mo15", "-k"])
        c = self.register("moc15")
        self.join(c, "#mo15")

    def test_remove_key_that_is_not_set(self):
        """-k on a channel without a key: no error, nothing announced"""
        a, b = self.channel("#mo16", "moa16", "mob16")
        self.send(a, "MODE #mo16 -k")
        self.assert_no_reply(a)
        self.assert_no_reply(b)

    def test_remove_key_leaves_parameter_to_next_mode(self):
        """-k+o <nick>: the nick goes to +o, not to -k"""
        a, b = self.channel("#mo17", "moa17", "mob17")
        self.send(a, "MODE #mo17 +k s3cret")
        self.expect_msg(b, "MODE")
        self.send(a, "MODE #mo17 -k+o mob17")
        self.assertEqual(self.expect_msg(b, "MODE")[1][1], "-k+o")
        self.send(b, "MODE #mo17")              # key gone
        self.assertEqual(self.expect(b, "324")[2:], ["+"])
        self.send(b, "MODE #mo17 +t")           # b is operator now
        self.assertEqual(self.expect_msg(b, "MODE")[1], ["#mo17", "+t"])

    def test_key_only_shown_to_members(self):
        """324 shows the key to members only"""
        a, = self.channel("#mo4", "moa4")
        self.send(a, "MODE #mo4 +k hidden4")
        self.drain(a)
        self.send(a, "MODE #mo4")
        self.assertEqual(self.expect(a, "324")[2:], ["+k", "hidden4"])
        b = self.register("mob4")
        self.send(b, "MODE #mo4")
        self.assertNotIn("hidden4", self.expect(b, "324"))

    def test_limit(self):
        """+l 1 blocks JOIN with 471; -l lifts it"""
        a, = self.channel("#mo5", "moa5")
        self.send(a, "MODE #mo5 +l 1")
        self.assertEqual(self.expect_msg(a, "MODE")[1], ["#mo5", "+l", "1"])
        b = self.register("mob5")
        self.send(b, "JOIN #mo5")
        self.expect(b, "471")
        self.send(a, "MODE #mo5 -l")
        self.expect_msg(a, "MODE")
        self.join(b, "#mo5")

    def test_bad_limit(self):
        """+l 0 / +l abc -> 461"""
        a, = self.channel("#mo6", "moa6")
        for value in ("0", "abc", "-5"):
            with self.subTest(value=value):
                self.send(a, "MODE #mo6 +l " + value)
                self.expect(a, "461")
        self.expect_none(a, "MODE")

    def test_operator(self):
        """+o lets a member change modes; -o takes it back"""
        a, b = self.channel("#mo7", "moa7", "mob7")
        self.send(a, "MODE #mo7 +o mob7")
        self.assertEqual(self.expect_msg(b, "MODE")[1], ["#mo7", "+o", "mob7"])
        self.expect_msg(a, "MODE")                  # a's own echo of +o
        self.send(b, "MODE #mo7 +t")
        self.assertEqual(self.expect_msg(a, "MODE")[1], ["#mo7", "+t"])
        self.send(a, "MODE #mo7 -o mob7")
        self.expect_msg(b, "MODE")
        self.send(b, "MODE #mo7 -t")
        self.expect(b, "482")

    def test_operator_shown_in_names(self):
        """+o member gets @ in NAMES"""
        a, b = self.channel("#mo8", "moa8", "mob8")
        self.send(a, "MODE #mo8 +o mob8")
        self.expect_msg(a, "MODE")
        c = self.register("moc8")
        self.assertEqual(sorted(self.join(c, "#mo8")), ["@moa8", "@mob8", "moc8"])

    def test_op_target_not_on_channel(self):
        """+o for a nick not on the channel -> 441"""
        a, = self.channel("#mo9", "moa9")
        self.register("mob9")
        for nick in ("mob9", "nobody9"):
            with self.subTest(nick=nick):
                self.send(a, "MODE #mo9 +o " + nick)
                self.expect(a, "441")

    def test_not_operator(self):
        """MODE change by a non-operator -> 482"""
        a, b = self.channel("#mo10", "moa10", "mob10")
        self.send(b, "MODE #mo10 +i")
        self.expect(b, "482")
        self.expect_none(a, "MODE")

    def test_unknown_mode(self):
        """unknown mode letter -> 472"""
        a, = self.channel("#mo11", "moa11")
        self.send(a, "MODE #mo11 +x")
        self.assertEqual(self.expect(a, "472")[1], "x")

    def test_missing_mode_parameter(self):
        """+k / +o / +l without parameter -> 461"""
        a, = self.channel("#mo12", "moa12")
        for mode in ("+k", "+o", "+l"):
            with self.subTest(mode=mode):
                self.send(a, "MODE #mo12 " + mode)
                self.expect(a, "461")

    def test_no_such_channel(self):
        """MODE on a channel that does not exist -> 403"""
        a = self.register("moa13")
        self.send(a, "MODE #nochan13 +i")
        self.expect(a, "403")

    def test_several_modes(self):
        """+it in one command, announced once"""
        a, b = self.channel("#mo14", "moa14", "mob14")
        self.send(a, "MODE #mo14 +it")
        self.assertEqual(self.expect_msg(b, "MODE")[1], ["#mo14", "+it"])
        self.send(a, "MODE #mo14")
        self.assertEqual(self.expect(a, "324")[2], "+it")


class TestInvite(ChannelTestCase):
    """INVITE (PR #45)"""
    title = "Channels: INVITE"

    def test_invite_to_invite_only(self):
        """operator invites: INVITE + 341, then JOIN works"""
        a, = self.channel("#iv1", "iva1")
        self.send(a, "MODE #iv1 +i")
        self.expect_msg(a, "MODE")
        b = self.register("ivb1")
        self.send(a, "INVITE ivb1 #iv1")
        self.assertEqual(self.expect(a, "341"), ["iva1", "ivb1", "#iv1"])
        source, params = self.expect_msg(b, "INVITE")
        self.assertTrue(source.startswith("iva1!"), "INVITE source %r" % source)
        self.assertEqual(params, ["ivb1", "#iv1"])
        self.join(b, "#iv1")

    def test_invite_only_needs_operator(self):
        """non-operator INVITE on +i channel -> 482"""
        a, b = self.channel("#iv2", "iva2", "ivb2")
        self.send(a, "MODE #iv2 +i")
        self.expect_msg(b, "MODE")
        self.register("ivc2")
        self.send(b, "INVITE ivc2 #iv2")
        self.expect(b, "482")

    def test_member_cannot_invite_open_channel(self):
        """non-operator INVITE on an open channel -> 482"""
        a, b = self.channel("#iv3", "iva3", "ivb3")
        c = self.register("ivc3")
        self.send(b, "INVITE ivc3 #iv3")
        self.expect(b, "482")
        self.assert_no_reply(c)

    def test_operator_invites_open_channel(self):
        """operator may invite to a channel without +i"""
        a, = self.channel("#iv9", "iva9")
        b = self.register("ivb9")
        self.send(a, "INVITE ivb9 #iv9")
        self.assertEqual(self.expect(a, "341"), ["iva9", "ivb9", "#iv9"])
        self.assertEqual(self.expect_msg(b, "INVITE")[1], ["ivb9", "#iv9"])

    def test_invite_not_member(self):
        """INVITE to a channel you are not on -> 442"""
        self.channel("#iv4", "iva4")
        b = self.register("ivb4")
        self.register("ivc4")
        self.send(b, "INVITE ivc4 #iv4")
        self.expect(b, "442")

    def test_invite_already_member(self):
        """INVITE someone already on the channel -> 443"""
        a, b = self.channel("#iv5", "iva5", "ivb5")
        self.send(a, "INVITE ivb5 #iv5")
        self.expect(a, "443")

    def test_invite_unknown_nick(self):
        """INVITE an unknown nick -> 401"""
        a, = self.channel("#iv6", "iva6")
        self.send(a, "INVITE nobody6 #iv6")
        self.expect(a, "401")

    def test_invite_nonexistent_channel(self):
        """INVITE to a channel that does not exist yet"""
        a = self.register("iva7")
        b = self.register("ivb7")
        self.send(a, "INVITE ivb7 #iv7")
        self.expect(a, "341")
        self.assertEqual(self.expect_msg(b, "INVITE")[1], ["ivb7", "#iv7"])

    def test_invite_missing_params(self):
        """INVITE with one parameter -> 461"""
        a = self.register("iva8")
        self.send(a, "INVITE iva8")
        self.expect(a, "461")


class TestTopic(ChannelTestCase):
    """TOPIC (PR #46)"""
    title = "Channels: TOPIC"

    def test_no_topic(self):
        """TOPIC query, no topic set -> 331"""
        a, = self.channel("#to1", "toa1")
        self.send(a, "TOPIC #to1")
        self.expect(a, "331")

    def test_set_and_query(self):
        """set: every member sees TOPIC; query -> 332"""
        a, b = self.channel("#to2", "toa2", "tob2")
        self.send(a, "TOPIC #to2 :hello world")
        for sock in (a, b):
            source, params = self.expect_msg(sock, "TOPIC")
            self.assertTrue(source.startswith("toa2!"), "TOPIC source %r" % source)
            self.assertEqual(params, ["#to2", "hello world"])
        self.send(b, "TOPIC #to2")
        self.assertEqual(self.expect(b, "332")[1:], ["#to2", "hello world"])

    def test_topic_sent_on_join(self):
        """JOIN a channel with a topic -> 332"""
        a, = self.channel("#to3", "toa3")
        self.send(a, "TOPIC #to3 :welcome")
        self.expect_msg(a, "TOPIC")
        b = self.register("tob3")
        self.send(b, "JOIN #to3")
        self.assertEqual(self.expect(b, "332")[-1], "welcome")
        self.expect(b, "366")

    def test_topic_restricted(self):
        """+t: only operators set the topic (482)"""
        a, b = self.channel("#to4", "toa4", "tob4")
        self.send(b, "TOPIC #to4 :free for all")
        self.expect_msg(a, "TOPIC")
        self.send(a, "MODE #to4 +t")
        self.expect_msg(b, "MODE")
        self.send(b, "TOPIC #to4 :not allowed")
        self.expect(b, "482")
        self.send(a, "TOPIC #to4 :ops only")
        self.expect_msg(b, "TOPIC")

    def test_not_member(self):
        """set topic of a channel you are not on -> 442"""
        self.channel("#to5", "toa5")
        b = self.register("tob5")
        self.send(b, "TOPIC #to5 :hi")
        self.expect(b, "442")

    def test_clear_topic(self):
        """TOPIC #chan : clears it -> 331 afterwards"""
        a, = self.channel("#to6", "toa6")
        self.send(a, "TOPIC #to6 :something")
        self.expect_msg(a, "TOPIC")
        self.send(a, "TOPIC #to6 :")
        self.expect_msg(a, "TOPIC")
        self.send(a, "TOPIC #to6")
        self.expect(a, "331")

    def test_errors(self):
        """TOPIC errors: 403, 461"""
        a = self.register("toa7")
        self.send(a, "TOPIC #nochan7")
        self.expect(a, "403")
        self.send(a, "TOPIC")
        self.expect(a, "461")

    def test_topic_too_long(self):
        """topic that cannot fit a reply -> 417"""
        a, = self.channel("#to8", "toa8")
        self.send(a, "TOPIC #to8 :" + "x" * 480)
        self.expect(a, "417")


class TestKick(ChannelTestCase):
    """KICK (PR #47)"""
    title = "Channels: KICK"

    def test_kick(self):
        """KICK reaches every member, target is removed"""
        a, b, c = self.channel("#ki1", "kia1", "kib1", "kic1")
        self.send(a, "KICK #ki1 kib1 :behave")
        for sock in (a, b, c):
            source, params = self.expect_msg(sock, "KICK")
            self.assertTrue(source.startswith("kia1!"), "KICK source %r" % source)
            self.assertEqual(params, ["#ki1", "kib1", "behave"])
        self.send(b, "PART #ki1")
        self.expect(b, "442")

    def test_kick_several(self):
        """KICK #chan a,b kicks both"""
        a, b, c = self.channel("#ki2", "kia2", "kib2", "kic2")
        self.send(a, "KICK #ki2 kib2,kic2")
        self.assertEqual(self.expect_msg(a, "KICK")[1][:2], ["#ki2", "kib2"])
        self.assertEqual(self.expect_msg(a, "KICK")[1][:2], ["#ki2", "kic2"])

    def test_kick_needs_operator(self):
        """KICK by a non-operator -> 482"""
        a, b = self.channel("#ki3", "kia3", "kib3")
        self.send(b, "KICK #ki3 kia3")
        self.expect(b, "482")
        self.expect_none(a, "KICK")

    def test_kick_errors(self):
        """KICK errors: 441, 442, 403, 461"""
        a, = self.channel("#ki4", "kia4")
        b = self.register("kib4")
        self.send(a, "KICK #ki4 kib4")
        self.expect(a, "441")
        self.send(b, "KICK #ki4 kia4")
        self.expect(b, "442")
        self.send(a, "KICK #nochan4 kib4")
        self.expect(a, "403")
        self.send(a, "KICK #ki4")
        self.expect(a, "461")


class TestPrivmsg(ChannelTestCase):
    """PRIVMSG / NOTICE (PR #48)"""
    title = "Messages: PRIVMSG / NOTICE"

    def test_privmsg_to_nick(self):
        """PRIVMSG nick: delivered with sender's prefix"""
        a = self.register("pma1", user="ua")
        b = self.register("pmb1")
        self.send(a, "PRIVMSG pmb1 :hi there")
        source, params = self.expect_msg(b, "PRIVMSG")
        self.assertTrue(source.startswith("pma1!ua@"), "PRIVMSG source %r" % source)
        self.assertEqual(params, ["pmb1", "hi there"])

    def test_privmsg_to_channel(self):
        """PRIVMSG #chan: every other member, not the sender"""
        a, b, c = self.channel("#pm2", "pma2", "pmb2", "pmc2")
        self.send(a, "PRIVMSG #pm2 :hello all")
        for sock in (b, c):
            self.assertEqual(self.expect_msg(sock, "PRIVMSG")[1], ["#pm2", "hello all"])
        self.expect_none(a, "PRIVMSG")

    def test_privmsg_several_targets(self):
        """PRIVMSG a,b reaches both"""
        a = self.register("pma3")
        b = self.register("pmb3")
        c = self.register("pmc3")
        self.send(a, "PRIVMSG pmb3,pmc3 :both")
        self.expect_msg(b, "PRIVMSG")
        self.expect_msg(c, "PRIVMSG")

    def test_privmsg_errors(self):
        """PRIVMSG errors: 401, 403, 404, 411, 412"""
        self.channel("#pm4", "pma4")
        b = self.register("pmb4")
        for line, code in (("PRIVMSG nobody4 :hi", "401"), ("PRIVMSG #nochan4 :hi", "403"),
                           ("PRIVMSG #pm4 :hi", "404"), ("PRIVMSG", "411"),
                           ("PRIVMSG pma4", "412"), ("PRIVMSG pma4 :", "412")):
            with self.subTest(line=line):
                self.send(b, line)
                self.expect(b, code)

    def test_notice_delivered(self):
        """NOTICE to nick and to channel is delivered"""
        a, b = self.channel("#pm5", "pma5", "pmb5")
        self.send(a, "NOTICE pmb5 :direct")
        self.assertEqual(self.expect_msg(b, "NOTICE")[1], ["pmb5", "direct"])
        self.send(a, "NOTICE #pm5 :to channel")
        self.assertEqual(self.expect_msg(b, "NOTICE")[1], ["#pm5", "to channel"])

    def test_notice_errors_are_silent(self):
        """NOTICE that cannot be delivered: no reply"""
        self.channel("#pm6", "pma6")
        b = self.register("pmb6")
        for line in ("NOTICE #nochan6 :x", "NOTICE #pm6 :not a member", "NOTICE pmb6"):
            with self.subTest(line=line):
                self.send(b, line)
                self.assert_no_reply(b)


class TestQuitOnDisconnect(ChannelTestCase):
    """channel members are told when a client disconnects (PR #53, #49)"""
    title = "Channels: QUIT on disconnect"

    def test_members_get_quit(self):
        """member disconnects: the others get QUIT from its prefix"""
        a, b, c = self.channel("#qd1", "qda1", "qdb1", "qdc1")
        b.close()
        for sock in (a, c):
            source, params = self.expect_msg(sock, "QUIT")
            self.assertTrue(source.startswith("qdb1!qdb1@"), "QUIT source %r" % source)
            self.assertEqual(len(params), 1, "QUIT has one parameter (the reason)")

    def test_quit_sent_once(self):
        """several shared channels: still only one QUIT"""
        a, b = self.channel("#qd2a", "qda2", "qdb2")
        self.join(a, "#qd2b")
        self.join(b, "#qd2b")
        self.drain(a, b)
        b.close()
        self.expect_msg(a, "QUIT")
        self.assert_no_reply(a)

    def test_no_shared_channel_no_quit(self):
        """clients sharing no channel with it hear nothing"""
        a, = self.channel("#qd3a", "qda3")
        b, = self.channel("#qd3b", "qdb3")
        c = self.register("qdc3")
        b.close()
        self.assert_no_reply(a)
        self.assert_no_reply(c)

    def test_parted_member_no_quit(self):
        """a member who already left the channel hears nothing"""
        a, b = self.channel("#qd4", "qda4", "qdb4")
        self.send(a, "PART #qd4")
        self.drain(a, b)
        b.close()
        self.assert_no_reply(a)

    def test_unregistered_disconnect_silent(self):
        """a client that never registered leaves without any QUIT"""
        a, = self.channel("#qd5", "qda5")
        u = self.connect()
        self.send(u, "PASS " + PASSWORD, "NICK qdu5")
        time.sleep(QUIET)
        u.close()
        self.assert_no_reply(a)


class TestExplicitQuit(ChannelTestCase):
    """QUIT commands close the client and notify shared channel members"""
    title = "Channels: explicit QUIT"

    def test_default_and_empty_reason(self):
        """QUIT without a reason or with an empty reason uses the default"""
        for i, command in enumerate(("QUIT", "QUIT :")):
            with self.subTest(command=command):
                a, b = self.channel("#eq%d" % i, "eqa%d" % i, "eqb%d" % i)
                self.send(b, command)
                source, params = self.expect_msg(a, "QUIT")
                self.assertTrue(source.startswith("eqb%d!eqb%d@" % (i, i)))
                self.assertEqual(params, ["Client disconnected"])
                self.assert_closed_by_server(b)
                self.assert_no_reply(a)

    def test_reason_dedup_and_buffered_command(self):
        """reason with spaces is sent once; commands after QUIT are ignored"""
        a, b = self.channel("#eqa", "eqalice", "eqbob")
        self.join(a, "#eqb")
        self.join(b, "#eqb")
        self.drain(a, b)
        self.send(b, "QUIT :bye everyone", "PRIVMSG #eqa :must not arrive")
        source, params = self.expect_msg(a, "QUIT")
        self.assertTrue(source.startswith("eqbob!eqbob@"))
        self.assertEqual(params, ["bye everyone"])
        self.assert_closed_by_server(b)
        self.assert_no_reply(a)

    def test_unregistered_quit(self):
        """QUIT before registration closes the client without notifying others"""
        a, = self.channel("#equ", "eqwatch")
        b = self.connect()
        self.send(b, "QUIT :before registration")
        self.assert_closed_by_server(b)
        self.assert_no_reply(a)

    def test_long_reason_fits_irc_limit(self):
        """a long QUIT reason is truncated to fit 512 bytes including CRLF"""
        a, b = self.channel("#eql", "eqreader", "eqsender")
        reason = "x" * 504
        self.send(b, "QUIT :" + reason)
        raw = self.read_line(a, TIMEOUT)
        self.assertIsNotNone(raw)
        self.assertEqual(len(raw), MAX_LINE)
        code, params = self.parse(raw)
        self.assertEqual(code, "QUIT")
        self.assertEqual(len(params), 1)
        self.assertEqual(params[0], reason[:len(params[0])])
        self.assertLess(len(params[0]), len(reason))
        self.assert_closed_by_server(b)
        self.assert_no_reply(a)


class TestFlushBeforeClose(ChannelTestCase):
    """replies queued before QUIT / end of input are sent before closing (#67)"""
    title = "Flush before close"

    def half_close(self, sock):
        """The client sends nothing more but keeps reading (nc -N)."""
        sock.shutdown(socket.SHUT_WR)

    def test_half_close_after_ping(self):
        """PING, then SHUT_WR: PONG arrives, then the server closes"""
        s = self.connect()
        s.sendall(b"PING :halfclose\r\n")
        self.half_close(s)
        self.assertEqual(self.read_line(s, TIMEOUT), b":ircserv PONG ircserv :halfclose\r\n")
        self.assert_closed_by_server(s)

    def test_half_close_after_registration(self):
        """PASS/NICK/USER, then SHUT_WR: 001-004 arrive"""
        s = self.connect()
        s.sendall(b"PASS testpass\r\nNICK fbc2\r\nUSER fbc2 0 * :X\r\n")
        self.half_close(s)
        self.assertEqual(self.codes_until(s, "004"), ["001", "002", "003", "004"])
        self.assert_closed_by_server(s)

    def test_unfinished_line_dropped_on_half_close(self):
        """SHUT_WR in the middle of a line: that line is not run"""
        s = self.connect()
        s.sendall(b"PING :done\r\nPING :unfinished")
        self.half_close(s)
        self.assertEqual(self.read_line(s, TIMEOUT), b":ircserv PONG ircserv :done\r\n")
        self.assertIsNone(self.read_line(s, QUIET), "unfinished line was run")
        self.assert_closed_by_server(s)

    def test_replies_before_quit_sent(self):
        """PING + QUIT in one packet: PONG, then ERROR, then close"""
        s = self.register("fbc4")
        self.send(s, "PING :first", "QUIT :bye")
        self.assertEqual(self.read_line(s, TIMEOUT), b":ircserv PONG ircserv :first\r\n")
        self.assertEqual(self.read_line(s, TIMEOUT), b"ERROR :Closing Link: 127.0.0.1 (bye)\r\n")
        self.assert_closed_by_server(s)

    def test_quit_error_line(self):
        """QUIT gets ERROR: default reason, and a long reason fits 512 bytes"""
        s = self.connect()
        self.send(s, "QUIT")
        self.assertEqual(self.read_line(s, TIMEOUT),
                         b"ERROR :Closing Link: 127.0.0.1 (Client disconnected)\r\n")
        self.assert_closed_by_server(s)
        s = self.connect()
        self.send(s, "QUIT :" + "r" * 500)
        raw = self.read_line(s, TIMEOUT)
        self.assertIsNotNone(raw, "no ERROR line")
        self.assertEqual(self.parse(raw)[0], "ERROR")     # parse checks <= 512
        self.assertTrue(raw.endswith(b"r)\r\n"), raw[-20:])
        self.assert_closed_by_server(s)

    def test_members_told_on_half_close(self):
        """a member half-closes: the others get its QUIT once"""
        a, b = self.channel("#fbc6", "fbc6a", "fbc6b")
        self.join(a, "#fbc6x")
        self.join(b, "#fbc6x")
        self.drain(a, b)
        self.half_close(b)
        source, params = self.expect_msg(a, "QUIT")
        self.assertTrue(source.startswith("fbc6b!"), source)
        self.assertEqual(params, ["Client disconnected"])
        self.assert_no_reply(a)
        self.assert_closed_by_server(b)

    def test_nick_free_right_after_quit(self):
        """after QUIT the nick can be taken again at once"""
        a = self.register("fbc7")
        self.send(a, "QUIT :bye")
        self.register("fbc7")

    def test_leaving_client_never_reads(self):
        """half-closed client with ~1 MB queued that never reads: others served"""
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        s.settimeout(TIMEOUT * 5)
        s.connect(("127.0.0.1", self.server.port))
        self.sockets.append(s)
        s.sendall(("PASS %s\r\nNICK fbc8\r\nUSER fbc8 0 * :X\r\n" % PASSWORD).encode()
                  + b"".join(b"PING :%s\r\n" % (b"p" * 480) for _ in range(2500)))
        self.half_close(s)
        # Once the server has read all its input it is leaving: its nick is
        # no longer known (401). How long that reading takes depends on the
        # machine (much longer under valgrind in CI), so ask until the 401
        # comes instead of after a fixed wait. Until then the message is
        # still delivered to it, which gives no reply to the sender.
        b = self.register("fbc8b")
        deadline = time.time() + TIMEOUT * 4
        while True:
            self.send(b, "PRIVMSG fbc8 :are you there?")
            raw = self.read_line(b, QUIET)
            if raw is not None:
                self.assertEqual(self.parse(raw), ("401", ["fbc8b", "fbc8", "No such nick/channel"]))
                break
            if time.time() > deadline:
                self.fail("fbc8 still reachable: the server never finished reading it")
        self.assert_server_alive()
        # tearDown closes it: the server must then drop it (checked by
        # valgrind at the end of the class: no leak, no socket left open).


class TestFragmentedInput(ChannelTestCase):
    """commands split across packets or glued in one (#25)"""
    title = "Fragmented input"

    def send_pieces(self, sock, *pieces):
        """Each piece in its own TCP packet: no Nagle batching, and a pause
        so the server gets one recv() per piece."""
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.send_in_pieces(sock, *pieces)

    def texts(self, sock, count):
        """Read `count` PRIVMSGs; return their texts in arrival order."""
        return [self.expect_msg(sock, "PRIVMSG")[1][-1] for _ in range(count)]

    def test_registration_in_pieces(self):
        """PASS/NICK/USER cut mid-word and between '\\r' and '\\n' -> 001"""
        s = self.connect()
        self.send_pieces(s, b"PA", b"SS test", b"pass\r", b"\nNICK fr",
                         b"a1\r\nUSER fra1 0 * :F", b"ra\r\n")
        self.assertEqual(self.expect(s, "001")[0], "fra1")

    def test_message_split_delivered_whole(self):
        """PRIVMSG in 3 packets arrives once, complete"""
        a = self.register("fra2")
        b = self.register("frb2")
        self.send_pieces(a, b"PRIVMSG frb2 :hel", b"lo wor", b"ld\r\n")
        self.assertEqual(self.texts(b, 1), ["hello world"])
        self.assert_no_reply(b)

    def test_complete_line_runs_before_rest_arrives(self):
        """full line runs at once; the unfinished one waits for its end"""
        a = self.register("fra3")
        b = self.register("frb3")
        self.send(a, "PRIVMSG frb3 :first")
        a.sendall(b"PRIVMSG frb3 :sec")
        self.assertEqual(self.texts(b, 1), ["first"])
        self.assert_no_reply(b)
        a.sendall(b"ond\r\n")
        self.assertEqual(self.texts(b, 1), ["second"])

    def test_commands_in_one_packet_in_order(self):
        """5 commands in one send() -> all run, in order"""
        a = self.register("fra4")
        b = self.register("frb4")
        a.sendall(b"".join(b"PRIVMSG frb4 :%d\r\n" % i for i in range(5)))
        self.assertEqual(self.texts(b, 5), [str(i) for i in range(5)])

    def test_many_commands_cross_recv_boundaries(self):
        """60 commands (~2 KB) in one send() -> all 60, in order"""
        # The server reads 512 bytes at a time, so several lines are cut
        # between two recv() calls.
        a = self.register("fra5")
        b = self.register("frb5")
        a.sendall(b"".join(b"PRIVMSG frb5 :message %02d\r\n" % i for i in range(60)))
        self.assertEqual(self.texts(b, 60), ["message %02d" % i for i in range(60)])

    def test_mixed_line_endings_and_empty_lines(self):
        """'\\n', '\\r\\n' and empty lines mixed in one packet"""
        a = self.register("fra6")
        b = self.register("frb6")
        a.sendall(b"\r\n\nPRIVMSG frb6 :one\nPRIVMSG frb6 :two\r\n\r\n")
        self.assertEqual(self.texts(b, 2), ["one", "two"])
        self.assert_no_reply(a)

    def test_bad_lines_do_not_block_others(self):
        """malformed and too-long lines between good ones: good ones run"""
        a = self.register("fra7")
        b = self.register("frb7")
        long_line = b"PRIVMSG frb7 :" + b"x" * (MAX_LINE - 1 - len("PRIVMSG frb7 :")) + b"\n"
        a.sendall(b"PRIVMSG frb7 :before\r\n:onlyaprefix\r\n" + long_line
                  + b"PRIVMSG frb7 :after\r\n")
        self.assertEqual(self.texts(b, 2), ["before", "after"])
        self.expect(a, "417")
        self.assert_still_open(a)

    def test_unfinished_line_dropped_on_disconnect(self):
        """line without its end is never run, even when the client leaves"""
        a = self.register("fra8")
        b = self.register("frb8")
        a.sendall(b"PRIVMSG frb8 :never sent")
        time.sleep(QUIET)
        a.close()
        self.assert_no_reply(b)


# --- Review requests: these fail until the PR is fixed --------------------

class TestChannelModeReview(ChannelTestCase):
    """asked in the review of #44"""
    title = "Channels: MODE (review)"

    def test_user_mode_not_channel_error(self):
        """MODE <own nick> +i: no 403"""
        # irssi / HexChat send this right after connecting.
        a = self.register("mra1")
        self.send(a, "MODE mra1 +i")
        self.expect_none(a, "403")

    def test_long_key_does_not_crash(self):
        """long +k key, then MODE query: server survives"""
        # Before the fix, the 324 reply grows past 512 bytes and handleMode
        # throws, which stops the server. Keep this test last in the class.
        a = self.register("mra2")
        self.send(a, "JOIN #mrk")
        # Longest key the MODE broadcast still fits: depends on our prefix.
        prefix = ":%s MODE #mrk +k " % self.expect_msg(a, "JOIN")[0]
        b, = self.channel("#mrk", "ninechars")
        self.send(a, "MODE #mrk +k " + "k" * (MAX_LINE - 2 - len(prefix)),
                  "MODE #mrk +l 18446744073709551615")
        self.drain(a, b)
        self.send(b, "MODE #mrk")
        self.expect(b, "324")      # also checks it fits in 512 bytes
        self.assert_server_alive()


class TestInviteReview(ChannelTestCase):
    """asked in the review of #45"""
    title = "Channels: INVITE (review)"

    def test_long_channel_name_does_not_crash(self):
        """INVITE to a 480-char channel: error, server survives"""
        # Before the fix, the INVITE line grows past 512 bytes and
        # handleInvite throws, which stops the server.
        a = self.register("ira1")
        self.register("irb1")
        self.send(a, "INVITE irb1 #" + "x" * 480)
        raw = self.read_line(a, TIMEOUT)
        self.assertIsNotNone(raw, "no reply (did the server stop?)")
        self.assertIn(self.parse(raw)[0], ("403", "476"), "expected 403 or 476")
        self.assert_server_alive()


class TestPrivmsgReview(ChannelTestCase):
    """asked in the review of #48"""
    title = "Messages (review)"

    def test_no_such_nick_text(self):
        """401 text is "No such nick/channel" (RFC 2812)"""
        a = self.register("pra1")
        self.send(a, "PRIVMSG nobody :hi")
        self.assertEqual(self.expect(a, "401")[-1], "No such nick/channel")

    def test_recipient_nick_as_registered(self):
        """PRIVMSG BOB reaches bob as "PRIVMSG bob" """
        a = self.register("pra2")
        b = self.register("prb2")
        self.send(a, "PRIVMSG PRB2 :hi")
        self.assertEqual(self.expect_msg(b, "PRIVMSG")[1][0], "prb2")


class TestMultipleClients(ChannelTestCase):
    """many clients at once, slow clients, disconnects (#26)"""
    title = "Multiple clients"

    CLIENTS = 10
    # 10000 x ~480 bytes = ~4.8 MB: more than the kernel can buffer between
    # the server and a client that never reads (Linux caps the send buffer
    # at 4 MB by default), so part of it must wait in the server's queue.
    FLOOD_LINES = 10000

    def slow_client(self, nick, channel):
        """A registered member of `channel` that will never read again.
        Its tiny receive buffer fills up fast, so the server's send()
        to it soon stops accepting data."""
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        s.settimeout(TIMEOUT)
        s.connect(("127.0.0.1", self.server.port))
        self.sockets.append(s)
        self.send(s, "PASS " + PASSWORD, "NICK " + nick, "USER %s 0 * :Slow" % nick)
        self.expect(s, "004")
        self.join(s, channel)
        return s

    def flood(self, sock, channel):
        """Send FLOOD_LINES channel messages as fast as possible. Fails
        (timeout) if the server stops reading from `sock`."""
        sock.settimeout(TIMEOUT * 5)
        sock.sendall(b"".join(b"PRIVMSG %s :%05d %s\r\n" % (channel.encode(), i, b"x" * 440)
                              for i in range(self.FLOOD_LINES)))

    def assert_all_silent(self, socks):
        """Nothing more arrives on any of `socks` (one shared wait)."""
        time.sleep(QUIET)
        for sock in socks:
            raw = self.read_line(sock, 0.05)
            self.assertIsNone(raw, "unexpected extra message %r" % raw)

    def test_channel_chat(self):
        """10 members all talk at once: each gets the 9 others, in order"""
        nicks = ["mcc%d" % i for i in range(self.CLIENTS)]
        socks = self.channel("#mc1", *nicks)
        for nick, sock in zip(nicks, socks):
            self.send(sock, "PRIVMSG #mc1 :hello from %s" % nick, "PRIVMSG #mc1 :bye from %s" % nick)
        for nick, sock in zip(nicks, socks):
            got = {}
            for _ in range(2 * (self.CLIENTS - 1)):
                source, params = self.expect_msg(sock, "PRIVMSG")
                got.setdefault(source.split("!")[0], []).append(params[1])
            self.assertEqual(sorted(got), sorted(set(nicks) - {nick}), "%s: senders" % nick)
            for sender, texts in got.items():
                self.assertEqual(texts, ["hello from " + sender, "bye from " + sender],
                                 "%s: messages from %s" % (nick, sender))
        self.assert_all_silent(socks)

    def test_private_messages(self):
        """10 clients each message all 9 others: every message arrives once"""
        nicks = ["mcp%d" % i for i in range(self.CLIENTS)]
        socks = [self.register(nick, user=nick) for nick in nicks]
        for nick, sock in zip(nicks, socks):
            self.send(sock, *["PRIVMSG %s :%s to %s" % (to, nick, to) for to in nicks if to != nick])
        for nick, sock in zip(nicks, socks):
            got = sorted(self.expect_msg(sock, "PRIVMSG")[1][1] for _ in range(self.CLIENTS - 1))
            self.assertEqual(got, sorted("%s to %s" % (frm, nick) for frm in nicks if frm != nick))
        self.assert_all_silent(socks)

    def test_slow_client_does_not_block_others(self):
        """member stops reading during a flood: others still served"""
        a, c = self.channel("#mc3", "mca3", "mcc3")
        self.slow_client("mcs3", "#mc3")
        self.drain(a, c)
        self.flood(a, "#mc3")
        # c gets the whole flood, in order, although mcs3 never reads.
        for i in range(self.FLOOD_LINES):
            text = self.expect_msg(c, "PRIVMSG")[1][1]
            self.assertTrue(text.startswith("%05d " % i), "message %d: got %r" % (i, text[:10]))
        # New clients are still accepted and served right away.
        d = self.register("mcd3")
        self.send(d, "PRIVMSG mcc3 :still alive")
        self.assertEqual(self.expect_msg(c, "PRIVMSG")[1], ["mcc3", "still alive"])

    def test_slow_client_disconnects_with_output_queued(self):
        """slow member leaves with unsent output: cleaned up, others told"""
        a, c = self.channel("#mc4", "mca4", "mcc4")
        s = self.slow_client("mcs4", "#mc4")
        self.drain(a, c)
        self.flood(a, "#mc4")
        self.drain(c)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        s.close()               # RST: the server's queued output can't be sent
        self.assertTrue(self.expect_msg(c, "QUIT")[0].startswith("mcs4!"))
        self.assertEqual(sorted(self.join(self.register("mcd4"), "#mc4")),
                         ["@mca4", "mcc4", "mcd4"], "mcs4 left the channel")


class TestRegistrationEdges(ReplyTestCase):
    """registration corners: username rules, PASS order, limits, parsing"""
    title = "Registration (edge cases)"

    def test_username_rules(self):
        """USER with '@' or 11+ chars -> 400; 10 chars accepted"""
        for i, user in enumerate(("a@b", "abcdefghijk")):
            with self.subTest(user=user):
                s = self.connect()
                s.sendall(("PASS testpass\r\nNICK reu%d\r\nUSER %s 0 * :X\r\n"
                           % (i, user)).encode())
                self.assertEqual(self.expect(s, "400")[1], "USER")
                self.expect_none(s, "001")
        s = self.connect()
        s.sendall(b"PASS testpass\r\nNICK reu9\r\nUSER abcdefghij 0 * :X\r\n")
        self.assertIn("!abcdefghij@", self.expect(s, "001")[-1])

    def test_first_registration_field_may_precede_password(self):
        """NICK or USER may be sent first, before PASS and the other field"""
        for line in (b"NICK rep1", b"USER rep1 0 * :X"):
            with self.subTest(line=line):
                s = self.connect()
                s.sendall(line + b"\r\n")
                self.assertIsNone(self.read_line(s, QUIET), "unexpected reply before PASS")

    def test_last_pass_wins(self):
        """wrong then right PASS registers; right then wrong does not"""
        s = self.connect()
        s.sendall(b"PASS nope\r\nPASS testpass\r\nNICK rlp1\r\nUSER rlp1 0 * :X\r\n")
        self.expect(s, "464")
        self.expect(s, "001")
        s = self.connect()
        s.sendall(b"PASS testpass\r\nPASS nope\r\nNICK rlp2\r\nUSER rlp2 0 * :X\r\n")
        self.expect(s, "464")
        self.expect_none(s, "001")

    def test_nick_length_limit(self):
        """9-char nick accepted, 10 chars -> 432"""
        s = self.connect()
        s.sendall(b"PASS testpass\r\nNICK abcdefghi\r\nUSER n9 0 * :X\r\n")
        self.assertEqual(self.expect(s, "001")[0], "abcdefghi")
        s = self.connect()
        s.sendall(b"PASS testpass\r\nNICK abcdefghij\r\n")
        self.expect(s, "432")

    def test_irc_case_mapping_nick_collisions(self):
        """IRC-equivalent special characters cannot register as separate nicks"""
        pairs = (
            ("nca[", "NCA{"),
            ("ncb]", "NCB}"),
            ("ncc\\", "NCC|"),
        )

        for existing, equivalent in pairs:
            with self.subTest(existing=existing):
                self.register(existing)
                contender = self.connect()
                contender.sendall(
                    ("PASS %s\r\nNICK %s\r\n" % (PASSWORD, equivalent)).encode()
                )
                self.assertEqual(self.expect(contender, "433")[1], equivalent)

    def test_change_case_of_own_nick(self):
        """NICK with only the case changed is allowed (no 433)"""
        s = self.register("casey")
        s.sendall(b"NICK CASEY\r\n")
        raw = self.read_line(s, TIMEOUT)
        self.assertIsNotNone(raw, "no reply to NICK")
        self.assertEqual(self.parse(raw), ("NICK", ["CASEY"]))

    def test_late_pass_does_not_share_nick(self):
        """NICK, then PASS after another user took the nick: no shared nick"""
        # The holder sends NICK before PASS. Then someone registers with
        # that nick, and only then does the holder send PASS.
        holder = self.connect()
        holder.sendall(b"NICK lena\r\n")
        owner = self.register("lena")
        # PING makes sure the server has handled the PASS before we go on.
        holder.sendall(b"PASS testpass\r\nPING :sync\r\n")
        self.expect(holder, "PONG")

        # Messages for "lena" still reach the registered owner.
        sender = self.register("lsender")
        sender.sendall(b"PRIVMSG lena :hello\r\n")
        self.assertEqual(self.expect(owner, "PRIVMSG"), ["lena", "hello"])

        # The owner can still change the case of its own nick.
        owner.sendall(b"NICK LENA\r\n")
        self.assertEqual(self.expect(owner, "NICK"), ["LENA"])

        # The holder is never welcomed as "lena", but can pick another nick.
        holder.sendall(b"USER lenah 0 * :Holder\r\n")
        self.expect_none(holder, "001")
        holder.sendall(b"NICK lena2\r\n")
        self.assertEqual(self.expect(holder, "001")[0], "lena2")

    def test_commands_are_case_insensitive(self):
        """lowercase pass / nick / user / ping work"""
        s = self.connect()
        s.sendall(b"pass testpass\r\nnick lower\r\nuser lower 0 * :X\r\n")
        self.expect(s, "004")
        s.sendall(b"ping :tok\r\n")
        self.assertEqual(self.read_line(s, TIMEOUT), b":ircserv PONG ircserv :tok\r\n")

    def test_prefix_from_client_ignored(self):
        """':someone PING :x' is handled as PING :x"""
        s = self.register("pfx")
        s.sendall(b":someone PING :x\r\n")
        self.assertEqual(self.read_line(s, TIMEOUT), b":ircserv PONG ircserv :x\r\n")

    def test_numeric_command_is_unknown(self):
        """a numeric like '001' sent by a client -> 421"""
        s = self.register("numc")
        s.sendall(b"001 hello\r\n")
        self.assertEqual(self.expect(s, "421")[1], "001")

    def test_too_many_params_dropped(self):
        """16 parameters: line dropped, connection kept and usable"""
        s = self.register("tmp")
        s.sendall(b"PRIVMSG " + b" ".join([b"x"] * 15) + b" :y\r\nPING :after\r\n")
        self.assertEqual(self.read_line(s, TIMEOUT), b":ircserv PONG ircserv :after\r\n")

    def test_nul_byte_line_dropped(self):
        """a line with a NUL byte is dropped, the next one works"""
        s = self.register("nul")
        s.sendall(b"PING :a\x00b\r\nPING :ok\r\n")
        self.assertEqual(self.read_line(s, TIMEOUT), b":ircserv PONG ircserv :ok\r\n")


class TestNickChange(ChannelTestCase):
    """NICK after registration, seen from the channels (RFC 2812 3.1.2)"""
    title = "Nick change (edge cases)"

    def test_members_see_nick_change(self):
        """channel members get ':old!user@host NICK new'"""
        a, b = self.channel("#nc1", "nca1", "ncb1")
        self.send(a, "NICK nca1new")
        self.expect_msg(a, "NICK")
        source, params = self.expect_msg(b, "NICK")
        self.assertTrue(source.startswith("nca1!nca1@"), "bad source %r" % source)
        self.assertEqual(params, ["nca1new"])

    def test_nick_change_sent_once(self):
        """a member sharing two channels gets the NICK once"""
        a, b = self.channel("#nc2", "nca2", "ncb2")
        self.join(a, "#nc2b")
        self.join(b, "#nc2b")
        self.drain(a, b)
        self.send(a, "NICK nca2new")
        self.expect_msg(b, "NICK")
        self.assert_no_reply(b)

    def test_unrelated_client_not_told(self):
        """a client sharing no channel is not told"""
        a, = self.channel("#nc3", "nca3")
        c = self.register("ncc3")
        self.send(a, "NICK nca3new")
        self.expect_msg(a, "NICK")
        self.assert_no_reply(c)

    def test_new_nick_used_afterwards(self):
        """messages carry the new nick; the old one is free"""
        a, b = self.channel("#nc4", "nca4", "ncb4")
        self.send(a, "NICK nca4new")
        self.expect_msg(a, "NICK")
        self.drain(b)
        self.send(a, "PRIVMSG #nc4 :hello")
        source, _ = self.expect_msg(b, "PRIVMSG")
        self.assertTrue(source.startswith("nca4new!"), "bad source %r" % source)
        self.send(b, "PRIVMSG nca4 :anyone?")
        self.assertEqual(self.expect(b, "401")[1], "nca4")
        self.send(b, "PRIVMSG nca4new :found you")
        self.assertEqual(self.expect_msg(a, "PRIVMSG")[1], ["nca4new", "found you"])
        self.register("nca4")       # the old nick can be taken again

    def test_names_show_new_nick(self):
        """NAMES after a nick change: new nick, operator flag kept"""
        a, = self.channel("#nc5", "nca5")
        self.send(a, "NICK nca5new")
        self.expect_msg(a, "NICK")
        b = self.register("ncb5")
        self.assertIn("@nca5new", self.join(b, "#nc5"))

    def test_nick_taken_by_other(self):
        """NICK to a nick in use -> 433, nick unchanged"""
        a, b = self.channel("#nc6", "nca6", "ncb6")
        self.send(a, "NICK ncb6")
        self.assertEqual(self.expect(a, "433")[1], "ncb6")
        self.send(b, "PRIVMSG nca6 :still you")
        self.expect_msg(a, "PRIVMSG")

    def test_irc_equivalent_nick_routes_privmsg(self):
        """a PRIVMSG target with an equivalent nick reaches the registered client"""
        recipient = self.register("nca[")
        sender = self.register("ncb")

        self.send(sender, "PRIVMSG NCA{ :mapped target")
        source, params = self.expect_msg(recipient, "PRIVMSG")

        self.assertTrue(source.startswith("ncb!user@"), "bad source %r" % source)
        self.assertEqual(params, ["nca[", "mapped target"])
        self.assert_no_reply(sender)

    def test_irc_equivalent_nick_change_by_same_client(self):
        """the current client may change to an equivalent spelling of its nick"""
        a, b = self.channel("#nc7", "nca7[", "ncb7")
        self.send(a, "NICK NCA7{")

        source_a, params_a = self.expect_msg(a, "NICK")
        source_b, params_b = self.expect_msg(b, "NICK")

        self.assertTrue(source_a.startswith("nca7[!nca7[@"), "bad source %r" % source_a)
        self.assertTrue(source_b.startswith("nca7[!nca7[@"), "bad source %r" % source_b)
        self.assertEqual(params_a, ["NCA7{"])
        self.assertEqual(params_b, ["NCA7{"])
        self.assert_no_reply(a)
        self.assert_no_reply(b)


class TestChannelEdges(ChannelTestCase):
    """channel corners: key lists, modes, operators, kicks, parts"""
    title = "Channels (edge cases)"

    def test_join_with_key_list(self):
        """JOIN #a,#b one,wrong: joins #a, 475 for #b"""
        a, = self.channel("#ce1a", "cea1")
        self.join(a, "#ce1b")
        self.send(a, "MODE #ce1a +k one", "MODE #ce1b +k two")
        self.drain(a)
        b = self.register("ceb1")
        self.send(b, "JOIN #ce1a,#ce1b one,wrong")
        self.assertEqual(self.expect_msg(b, "JOIN")[1], ["#ce1a"])
        self.assertEqual(self.expect(b, "475")[1], "#ce1b")

    def test_key_already_set(self):
        """+k when a key is set -> 467; after -k a new key works"""
        a, = self.channel("#ce2", "cea2")
        self.send(a, "MODE #ce2 +k one")
        self.expect_msg(a, "MODE")
        self.send(a, "MODE #ce2 +k two")
        self.expect(a, "467")
        self.send(a, "MODE #ce2 -k one")
        self.expect_msg(a, "MODE")
        self.send(a, "MODE #ce2 +k two")
        self.assertEqual(self.expect_msg(a, "MODE")[1], ["#ce2", "+k", "two"])

    def test_bad_key(self):
        """+k with a comma in the key -> 461"""
        a, = self.channel("#ce2b", "cea2b")
        self.send(a, "MODE #ce2b +k a,b")
        self.expect(a, "461")
        self.expect_none(a, "MODE")

    def test_modeless_channel(self):
        """'+chan' has no operator and no modes: MODE -> 477"""
        a = self.register("cea3")
        self.assertEqual(self.join(a, "+ce3"), ["cea3"])
        self.send(a, "MODE +ce3 +i")
        self.expect(a, "477")

    def test_ampersand_channel(self):
        """'&chan' works like '#chan'"""
        a, b = self.channel("&ce4", "cea4", "ceb4")
        self.send(b, "PRIVMSG &ce4 :local")
        self.assertEqual(self.expect_msg(a, "PRIVMSG")[1], ["&ce4", "local"])

    def test_mode_string_combined(self):
        """'+i-i+t' in one MODE: relayed, query shows the end state"""
        a, b = self.channel("#ce5", "cea5", "ceb5")
        self.send(a, "MODE #ce5 +i-i+t")
        self.assertEqual(self.expect_msg(b, "MODE")[1], ["#ce5", "+i-i+t"])
        self.drain(a)
        self.send(a, "MODE #ce5")
        self.assertEqual(self.expect(a, "324")[2], "+t")

    def test_operator_drops_own_status(self):
        """op gives +o away then -o self: gets 482, new op works"""
        a, b = self.channel("#ce6", "cea6", "ceb6")
        self.send(a, "MODE #ce6 +o ceb6", "MODE #ce6 -o cea6")
        self.expect_msg(a, "MODE")
        self.expect_msg(a, "MODE")
        self.send(a, "MODE #ce6 +i")
        self.expect(a, "482")
        self.drain(b)
        self.send(b, "MODE #ce6 +i")
        self.assertEqual(self.expect_msg(b, "MODE")[1], ["#ce6", "+i"])

    def test_kick_default_reason(self):
        """KICK without reason: reason is the kicker's nick; kicked can't talk"""
        a, b = self.channel("#ce7", "cea7", "ceb7")
        self.send(a, "KICK #ce7 ceb7")
        self.assertEqual(self.expect_msg(b, "KICK")[1], ["#ce7", "ceb7", "cea7"])
        self.send(b, "PRIVMSG #ce7 :hey")
        self.expect(b, "404")

    def test_operator_kicks_self(self):
        """op kicks themself: others told, op is out"""
        a, b = self.channel("#ce8", "cea8", "ceb8")
        self.send(a, "KICK #ce8 cea8 :bye")
        self.assertEqual(self.expect_msg(b, "KICK")[1], ["#ce8", "cea8", "bye"])
        self.send(a, "PRIVMSG #ce8 :x")
        self.expect(a, "404")

    def test_part_list_with_unknown(self):
        """PART #a,#nope,#b -> PART, 403, PART in that order"""
        a, = self.channel("#ce9a", "cea9")
        self.join(a, "#ce9b")
        self.drain(a)
        self.send(a, "PART #ce9a,#ce9nope,#ce9b")
        got = []
        for _ in range(3):
            raw = self.read_line(a, TIMEOUT)
            self.assertIsNotNone(raw, "got only %r" % got)
            code, params = self.parse(raw)
            got.append((code, params[0] if code == "PART" else params[1]))
        self.assertEqual(got, [("PART", "#ce9a"), ("403", "#ce9nope"), ("PART", "#ce9b")])

    def test_part_reason_relayed(self):
        """PART reason reaches the other members"""
        a, b = self.channel("#ce10", "cea10", "ceb10")
        self.send(b, "PART #ce10 :see you")
        self.assertEqual(self.expect_msg(a, "PART")[1], ["#ce10", "see you"])

    def test_channel_reset_after_last_quit(self):
        """last member QUITs: channel gone, modes gone, next joiner is op"""
        a, = self.channel("#ce11", "cea11")
        self.send(a, "MODE #ce11 +i", "MODE #ce11 +k key", "QUIT :done")
        self.assert_closed_by_server(a)
        b = self.register("ceb11")
        self.assertEqual(self.join(b, "#ce11"), ["@ceb11"])

    def test_duplicate_channel_in_join(self):
        """JOIN #a,#a joins once"""
        a = self.register("cea12")
        self.send(a, "JOIN #ce12,#ce12")
        self.expect_msg(a, "JOIN")
        self.expect(a, "366")
        self.expect_none(a, "JOIN", "353")


class TestMessageEdges(ChannelTestCase):
    """PRIVMSG / NOTICE corners: self, lists, limits, odd bytes"""
    title = "Messages (edge cases)"

    def test_privmsg_to_self(self):
        """PRIVMSG to your own nick comes back"""
        a = self.register("mea1")
        self.send(a, "PRIVMSG mea1 :me")
        self.assertEqual(self.expect_msg(a, "PRIVMSG")[1], ["mea1", "me"])

    def test_empty_target_list(self):
        """PRIVMSG ',,' -> 411"""
        a = self.register("mea2")
        self.send(a, "PRIVMSG ,, :x")
        self.expect(a, "411")

    def test_channel_and_nick_targets(self):
        """PRIVMSG #chan,nick: both get it"""
        a, b = self.channel("#me3", "mea3", "meb3")
        c = self.register("mec3")
        self.send(a, "PRIVMSG #me3,mec3 :both")
        self.assertEqual(self.expect_msg(b, "PRIVMSG")[1], ["#me3", "both"])
        self.assertEqual(self.expect_msg(c, "PRIVMSG")[1], ["mec3", "both"])

    def test_notice_to_channel(self):
        """NOTICE #chan: others get it, the sender gets nothing"""
        a, b = self.channel("#me4", "mea4", "meb4")
        self.send(a, "NOTICE #me4 :note")
        self.assertEqual(self.expect_msg(b, "NOTICE")[1], ["#me4", "note"])
        self.assert_no_reply(a)

    def test_text_kept_as_sent(self):
        """tabs, colons and UTF-8 in the text arrive unchanged"""
        a, b = self.channel("#me5", "mea5", "meb5")
        text = "a\tb :c: olá ✓"
        self.send(a, "PRIVMSG #me5 :" + text)
        self.assertEqual(self.expect_msg(b, "PRIVMSG")[1], ["#me5", text])

    def test_unregistered_target_unknown(self):
        """a client that only sent NICK can't be messaged -> 401"""
        a = self.register("mea6")
        half = self.connect()
        half.sendall(b"PASS testpass\r\nNICK meb6\r\n")
        self.assert_still_open(half)
        self.send(a, "PRIVMSG meb6 :hello?")
        self.assertEqual(self.expect(a, "401")[1], "meb6")

    def test_longest_message_cut_to_512(self):
        """longest possible message is cut to fit 512 bytes with the prefix"""
        a, b = self.channel("#me7", "mea7", "meb7")
        c = self.register("mec7")
        for target, reader in (("#me7", b), ("mec7", c)):
            with self.subTest(target=target):
                head = "PRIVMSG %s :" % target
                text = "x" * (MAX_LINE - 2 - len(head))
                self.send(a, head + text)
                raw = self.read_line(reader, TIMEOUT)
                self.assertIsNotNone(raw, "message not delivered")
                self.assertEqual(len(raw), MAX_LINE)
                code, params = self.parse(raw)
                self.assertEqual(code, "PRIVMSG")
                self.assertTrue(text.startswith(params[1]) and params[1], "text changed")


class TestStress(ChannelTestCase):
    """30 clients in 5 channels; channels created and deleted in bulk"""
    title = "Stress"

    CLIENTS = 30
    CHANNELS = 5

    def test_crowd_leaves_every_way(self):
        """30 clients chat, then QUIT / reset / close all at once"""
        names = ["#st%d" % i for i in range(self.CHANNELS)]
        clients = [self.register("st%02d" % i) for i in range(self.CLIENTS)]
        for c in clients:
            self.send(c, "JOIN " + ",".join(names))
            while True:         # read up to the 366 of the last channel
                code, params = self.parse(self.read_line(c, TIMEOUT) or self.fail("JOIN"))
                if code == "366" and params[1] == names[-1]:
                    break
        for i, c in enumerate(clients):
            self.send(c, "PRIVMSG %s :hello from %d" % (names[i % self.CHANNELS], i))
        self.drain(*clients)

        third = self.CLIENTS // 3
        for c in clients[:third]:
            self.send(c, "QUIT :bye")
        for c in clients[third:2 * third]:      # RST: close with unread data
            c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            c.close()
        for c in clients[2 * third:]:
            c.close()
        time.sleep(QUIET)

        w = self.register("watcher")
        for name in names:          # every channel was freed
            self.assertEqual(self.join(w, name), ["@watcher"])
        self.assert_server_alive()

    def test_channel_churn(self):
        """300 channels created and deleted by JOIN / PART"""
        a = self.register("churn")
        self.send(a, *["JOIN #ch%d\r\nPART #ch%d" % (i, i) for i in range(300)])
        self.send(a, "PING :end")
        parts = 0
        while True:
            raw = self.read_line(a, TIMEOUT)
            self.assertIsNotNone(raw, "stopped after %d PARTs" % parts)
            code, _ = self.parse(raw)
            if code == "PART":
                parts += 1
            elif code == "PONG":
                break
        self.assertEqual(parts, 300)

    def test_one_client_many_channels(self):
        """one client in 100 channels QUITs: every member is told once"""
        a = self.register("many")
        b = self.register("manyb")
        for i in range(100):
            self.join(a, "#mc%d" % i)
            self.join(b, "#mc%d" % i)
        self.drain(a, b)
        self.send(a, "QUIT :gone")
        self.assertEqual(self.expect_msg(b, "QUIT")[1], ["gone"])
        self.assert_no_reply(b)


class TestManyClients(ChannelTestCase):
    """thousands of clients connected at the same time"""
    title = "Many clients"

    GROUP = 50          # clients per channel in the crowd test
    BATCH = 250         # clients connecting at once
    SPARE_FDS = 50      # stdin, logs, listening socket, valgrind...
    # Longest silence allowed. The server queues the replies to thousands of
    # clients before it sends any, so TIMEOUT would be too short.
    STALL = 45

    @classmethod
    def setUpClass(cls):
        # One fd per client, here and in the server: allow as many as the
        # system does. The server inherits the limit, so do it before start().
        cls.old_limit = resource.getrlimit(resource.RLIMIT_NOFILE)
        hard = cls.old_limit[1]
        resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))

        cls.crowd = int(os.environ.get("CLIENTS", 1000 if USE_VALGRIND else 5000))
        cls.one_channel = min(cls.crowd, 200 if USE_VALGRIND else 1000)
        note = ""
        if hard != resource.RLIM_INFINITY and cls.crowd > hard - cls.SPARE_FDS:
            cls.crowd = hard - cls.SPARE_FDS
            cls.one_channel = min(cls.one_channel, cls.crowd)
            note = " (this system allows only %d open files)" % hard
        # Shown next to the group title.
        cls.__doc__ = "%d clients at once, %d in one channel%s" % (cls.crowd, cls.one_channel, note)
        try:
            super().setUpClass()
        except BaseException:
            resource.setrlimit(resource.RLIMIT_NOFILE, cls.old_limit)
            raise

    @classmethod
    def tearDownClass(cls):
        try:
            super().tearDownClass()
        finally:
            resource.setrlimit(resource.RLIMIT_NOFILE, cls.old_limit)

    def collect(self, socks, token, each):
        """Read from all `socks` at the same time until every one got `each`
        lines containing `token`. Returns {socket: its complete lines}.

        Fails when nothing at all arrives for STALL seconds, so a slow
        machine only makes it slower."""
        lines = {s: [] for s in socks}
        found = {s: 0 for s in socks}
        missing = len(socks)
        last_data = time.time()
        with selectors.DefaultSelector() as sel:
            for s in socks:
                sel.register(s, selectors.EVENT_READ)
            while missing:
                for key, _ in sel.select(0.1):
                    s = key.fileobj
                    chunk = s.recv(65536)
                    if chunk == b"":
                        self.fail("server closed a connection")
                    last_data = time.time()
                    whole = (self.inbox.get(s, b"") + chunk).split(b"\n")
                    self.inbox[s] = whole.pop()     # unfinished line
                    lines[s] += whole
                    before = found[s]
                    found[s] += sum(token in line for line in whole)
                    if before < each <= found[s]:
                        missing -= 1
                        sel.unregister(s)
                if missing and time.time() - last_data > self.STALL:
                    self.fail("%d of %d clients did not get %d x %r"
                              % (missing, len(socks), each, token))
        return lines

    def connect_crowd(self, prefix, count):
        """Register `count` clients, BATCH at a time."""
        clients = []
        for start in range(0, count, self.BATCH):
            batch = []
            for i in range(start, min(start + self.BATCH, count)):
                s = self.connect()
                self.send(s, "PASS " + PASSWORD, "NICK %s%d" % (prefix, i), "USER user 0 * :Real Name")
                batch.append(s)
            self.collect(batch, b" 004 ", 1)
            clients += batch
        return clients

    def chat(self, prefix, clients, group):
        """Clients join channels of `group` members and all talk at once.
        Each must get every other member's message exactly once."""
        for i, s in enumerate(clients):
            self.send(s, "JOIN #%s%d" % (prefix, i // group))
        self.collect(clients, b" 366 ", 1)
        for i, s in enumerate(clients):
            self.send(s, "PRIVMSG #%s%d :from-%d" % (prefix, i // group, i))

        members = [range(i - i % group, min(i - i % group + group, len(clients)))
                   for i in range(len(clients))]
        got = {s: [] for s in clients}
        # Members of a smaller last channel expect fewer messages.
        by_size = {}
        for i, s in enumerate(clients):
            by_size.setdefault(len(members[i]) - 1, []).append(s)
        for size, socks in by_size.items():
            if size:
                for s, lines in self.collect(socks, b" PRIVMSG ", size).items():
                    got[s] += lines
        # PONG comes after everything queued before it: catches duplicates.
        for s in clients:
            self.send(s, "PING :end")
        for s, lines in self.collect(clients, b" PONG ", 1).items():
            got[s] += lines

        for i, s in enumerate(clients):
            senders = sorted(int(line.rsplit(b"from-", 1)[1]) for line in got[s] if b" PRIVMSG " in line)
            if senders != [m for m in members[i] if m != i]:
                self.fail("client %d got %d messages, expected %d different ones"
                          % (i, len(senders), len(members[i]) - 1))

    def test_crowd(self):
        """a crowd connected at once, chatting in channels of 50, then cut off"""
        clients = self.connect_crowd("c", self.crowd)
        self.chat("crowd", clients, self.GROUP)

        for s in clients:       # RST from everyone at the same time
            s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            s.close()
        # The nick is free again only once the last client was cleaned up.
        w = self.connect()
        self.send(w, "PASS " + PASSWORD, "USER user 0 * :Real Name")
        deadline = time.time() + self.STALL
        while True:
            self.send(w, "NICK c%d" % (self.crowd - 1))
            raw = self.read_line(w, self.STALL)
            self.assertIsNotNone(raw, "no reply after the crowd left")
            if self.parse(raw)[0] == "001":
                break
            self.assertLess(time.time(), deadline, "the crowd was not cleaned up")
            time.sleep(0.05)
        self.expect(w, "004")
        for i in (0, (self.crowd - 1) // self.GROUP):   # channels freed too
            self.assertEqual(self.join(w, "#crowd%d" % i), ["@c%d" % (self.crowd - 1)])
        self.assert_server_alive()

    def test_one_channel(self):
        """a crowd in one channel: everyone gets everyone's message once"""
        clients = self.connect_crowd("o", self.one_channel)
        self.chat("one", clients, self.one_channel)
        self.assert_server_alive()


class TestShutdown(unittest.TestCase):
    """SIGINT / SIGTERM exit 0 and free everything"""
    title = "Shutdown"

    def raw_register(self, port, nick, rcvbuf=None):
        """A registered client socket, without the ReplyTestCase helpers."""
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if rcvbuf:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
        s.settimeout(TIMEOUT)
        s.connect(("127.0.0.1", port))
        s.sendall(("PASS %s\r\nNICK %s\r\nUSER %s 0 * :X\r\nJOIN #down\r\n"
                   % (PASSWORD, nick, nick)).encode())
        got = b""
        while b" 366 " not in got:
            chunk = s.recv(4096)
            if not chunk:
                self.fail("%s: server closed the connection" % nick)
            got += chunk
        return s

    def test_sigint_with_connected_clients(self):
        """Ctrl+C with 5 clients still connected"""
        server = Server("TestShutdown")
        server.start()
        clients = []
        try:
            for i in range(5):
                c = socket.create_connection(("127.0.0.1", server.port), timeout=TIMEOUT)
                c.sendall(b"NICK half" + str(i).encode())    # unfinished line
                clients.append(c)
            time.sleep(QUIET)
            problems = server.stop()
            if problems:
                self.fail("\n".join(problems))
        finally:
            for c in clients:
                c.close()

    def test_sigterm(self):
        """SIGTERM (kill) with registered clients in a channel"""
        server = Server("TestShutdown-sigterm")
        server.start()
        clients = []
        try:
            for i in range(3):
                clients.append(self.raw_register(server.port, "term%d" % i))
            problems = server.stop(signal.SIGTERM)
            if problems:
                self.fail("\n".join(problems))
        finally:
            for c in clients:
                c.close()

    def test_sigint_with_output_queued(self):
        """Ctrl+C while a client that never reads has output queued"""
        server = Server("TestShutdown-queued")
        server.start()
        clients = []
        try:
            slow = self.raw_register(server.port, "slow", rcvbuf=4096)
            talker = self.raw_register(server.port, "talker")
            clients += [slow, talker]
            # ~2 MB for `slow`: much more than its socket buffers hold, so
            # the rest stays in the server's queue when the signal comes.
            talker.settimeout(TIMEOUT * 5)
            talker.sendall(b"".join(b"PRIVMSG #down :%05d %s\r\n" % (i, b"x" * 440)
                                    for i in range(4000)))
            time.sleep(QUIET)
            problems = server.stop()
            if problems:
                self.fail("\n".join(problems))
        finally:
            for c in clients:
                c.close()


# Display order.
TEST_CLASSES = [TestArguments, TestConnections, TestInputBuffering, TestLineLimit,
                TestRegistration, TestPingPong, TestParseErrors, TestRegistrationReview,
                TestJoinPart, TestChannelMode, TestInvite, TestTopic, TestKick, TestPrivmsg,
                TestQuitOnDisconnect, TestExplicitQuit, TestFlushBeforeClose,
                TestFragmentedInput,
                TestChannelModeReview, TestInviteReview, TestPrivmsgReview,
                TestRegistrationEdges, TestNickChange, TestChannelEdges, TestMessageEdges,
                TestMultipleClients, TestStress, TestManyClients,
                TestShutdown]


# ===========================================================================
# Runner
# ===========================================================================

def build_suite(filters):
    suite = unittest.TestSuite()
    for cls in TEST_CLASSES:
        # Methods in the order they are written in this file (unittest
        # would sort them alphabetically).
        for name in [n for n in vars(cls) if n.startswith("test_")]:
            test = cls(name)
            if not filters or any(f.lower() in test.id().lower() for f in filters):
                suite.addTest(test)
    return suite


def run_pass(number, total, valgrind, args):
    set_mode(valgrind)
    suite = build_suite(args.filters)
    label = "valgrind" if valgrind else "normal"
    note = "server under valgrind: leaks, memory errors, open sockets" if valgrind \
        else "server run directly"
    ui.write()
    ui.write(ui.bold(ui.cyan("%s Pass %d/%d %s %s" % (ui.ARROW, number, total, ui.DOT, label)))
             + "  " + ui.dim(note))
    result = PrettyResult(args.full_report)
    started = time.time()
    suite.run(result)
    result.flush_memory()
    return label, result, time.time() - started, suite.countTestCases()


def print_summary(passes):
    failures = [d for _, r, _, _ in passes for d in r.details]
    if failures:
        ui.write()
        ui.rule()
        ui.write(ui.bold(ui.red("Failures")))
        for (label, result, _, _) in passes:
            for title, text in result.details:
                ui.write()
                ui.write("  %s %s  %s" % (ui.red(ui.FAIL), ui.bold(title), ui.dim("(%s pass)" % label)))
                for line in text.splitlines():
                    ui.write("      " + line)

    ui.write()
    ui.rule()
    ui.write(ui.bold("Summary"))
    all_ok = True
    for label, result, seconds, count in passes:
        failed = len(result.failed_tests)
        skipped = len(result.skipped)
        # Nothing should ever be skipped any more: a skip means a test did
        # not run, so it fails the run too.
        bad = failed or skipped or result.failed_checks
        all_ok = all_ok and not bad
        # Pad before coloring: escape codes would break ljust().
        status = "%d/%d passed" % (count - failed - skipped, count)
        if skipped:
            status += ", %d skipped" % skipped
        if result.failed_checks:
            status += ", %d server check(s) failed" % result.failed_checks
        status = status.ljust(30)
        status = ui.red(status) if bad else ui.green(status)
        ui.write("  %s %s %s" % (label.ljust(10), status, ui.dim("%6.1fs" % seconds)))
        if result.memory:
            clean = sum(1 for m in result.memory if m.ok)
            all_ok = all_ok and clean == len(result.memory)
            text = "%d/%d server runs clean" % (clean, len(result.memory))
            ui.write("  %s %s" % ("memory".ljust(10), ui.green(text) if clean == len(result.memory)
                                  else ui.red(text)))
    ui.write("  %s %s" % ("logs".ljust(10), ui.dim(os.path.relpath(LOG_DIR, ROOT) + "/")))
    ui.write()
    if all_ok:
        ui.write(ui.bold(ui.green("%s All tests passed" % ui.OK)))
    else:
        ui.write(ui.bold(ui.red("%s Some tests failed" % ui.FAIL)))
    return all_ok


def main():
    parser = argparse.ArgumentParser(description="ircserv integration tests")
    parser.add_argument("filters", nargs="*",
                        help="only run tests whose name contains one of these (e.g. LineLimit)")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--no-valgrind", action="store_true", help="normal pass only")
    group.add_argument("--valgrind-only", action="store_true", help="valgrind pass only")
    parser.add_argument("--full-report", action="store_true",
                        help="print the full valgrind report of every server run")
    args = parser.parse_args()

    if not os.path.exists(BINARY):
        ui.write(ui.red("ircserv not found: run `make` first"))
        return 1
    modes = [False, True]
    if args.no_valgrind:
        modes = [False]
    elif args.valgrind_only:
        modes = [True]
    if True in modes and not shutil.which("valgrind"):
        ui.write(ui.red("valgrind is not installed. Install it, or skip the valgrind pass "
                        "with `make test FAST=1`."))
        return 1

    shutil.rmtree(LOG_DIR, ignore_errors=True)
    ui.write(ui.bold("ircserv integration tests"))
    passes = [run_pass(n, len(modes), vg, args) for n, vg in enumerate(modes, 1)]
    return 0 if print_summary(passes) else 1


if __name__ == "__main__":
    sys.exit(main())
