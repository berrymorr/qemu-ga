#!/usr/bin/env python3
"""test.py PACKAGE

Checks our qemu-guest-agent package, made by build.sh, against Debian's own
package of the same version, which it downloads. Ours is installed with apt
first, as a machine would install it. Then each agent in turn runs on a unix
socket and is asked the same things:

- What it tells about this machine: its commands, network addresses, OS,
  host name, time and CPUs. Both must answer alike, and truly.
- The guarded requests: read /etc/shadow, write a file, run a program, set
  root's password, add, list and remove SSH keys. Debian's agent must really
  do each, which shows the checks can see it done; ours must answer OK while
  nothing happens.
- guest-shutdown, which both must pass on to /sbin/shutdown. A stub stands
  in for it and notes how it was called.
- The log: the verbose log file must hold every request, and the system
  log, where a socket at /dev/log stands in for syslog, must say what ours
  did in place of each guarded request.

It changes the machine it runs on: it installs a package, sets root's
password and writes /root/.ssh, /sbin/shutdown and /dev/log. So it runs only
where QGA_TEST_THROWAWAY=1 says the machine is a container about to be
thrown away, as in the Dockerfile.
"""

import base64
import fcntl
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

SUFFIX = "+afghanet1"
KEY = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEhZUEVSVklTT1ItVEVTVC1LRVktTk9U"
    "LUEtUkVBTC1LRVk hypervisor@test"
)
# What an agent tells about the machine: every request that reads and
# changes nothing. Those in STABLE answer the same each time they are asked.
INFO = (
    "guest-ping",
    "guest-network-get-interfaces",
    "guest-network-get-route",
    "guest-fsfreeze-status",
)
STABLE = (
    "guest-ping",
    "guest-get-osinfo",
    "guest-get-host-name",
    "guest-get-timezone",
    "guest-get-users",
    "guest-get-vcpus",
    "guest-get-memory-block-info",
    "guest-fsfreeze-status",
)

failures = []


def check(ok, what):
    print(("ok    " if ok else "FAIL  ") + what, flush=True)
    if not ok:
        failures.append(what)
    return ok


def b64(data):
    return base64.b64encode(data).decode()


def unb64(text):
    return base64.b64decode(text or "")


def contents(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def digest(path):
    return hashlib.sha256(contents(path) or b"").hexdigest()


def run(*command, cwd=None):
    return subprocess.run(
        command, cwd=cwd, check=True, stdout=subprocess.PIPE, text=True
    ).stdout


class Agent:
    """One qemu-ga process listening on a unix socket, and a line to it."""

    def __init__(self, binary, workdir):
        self.log = os.path.join(workdir, "qemu-ga.log")
        path = os.path.join(workdir, "qemu-ga.sock")
        self.process = subprocess.Popen(
            [
                binary,
                "-m",
                "unix-listen",
                "-p",
                path,
                "-v",
                "-l",
                self.log,
                "-t",
                workdir,
                "-f",
                os.path.join(workdir, "qemu-ga.pid"),
            ],
            stdin=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 10
        while not os.path.exists(path):
            if self.process.poll() is not None or time.monotonic() > deadline:
                sys.exit("the agent did not start:\n" + self.read_log())
            time.sleep(0.05)
        self.line = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.line.settimeout(15)
        self.line.connect(path)
        self.pending = b""
        self.syncs = 0

    def send(self, command, arguments=None):
        message = {"execute": command}
        if arguments is not None:
            message["arguments"] = arguments
        self.line.sendall(json.dumps(message).encode() + b"\n")

    def receive(self):
        while b"\n" not in self.pending:
            chunk = self.line.recv(65536)
            if not chunk:
                sys.exit("the agent hung up:\n" + self.read_log())
            self.pending += chunk
        reply, self.pending = self.pending.split(b"\n", 1)
        return json.loads(reply.decode())

    def call(self, command, arguments=None):
        """("return", value) or ("error", its description)."""
        self.send(command, arguments)
        reply = self.receive()
        if "error" in reply:
            return "error", reply["error"].get("desc", "")
        return "return", reply["return"]

    def ok(self, command, arguments=None):
        kind, value = self.call(command, arguments)
        if kind != "return":
            raise Unexpected("%s answered an error: %s" % (command, value))
        return value

    def sync(self):
        """Waits out a request that sends no reply; returns what came before."""
        self.syncs += 1
        self.send("guest-sync", {"id": self.syncs})
        before = []
        while True:
            reply = self.receive()
            if reply.get("return") == self.syncs:
                return before
            before.append(reply)

    def read_log(self):
        return (contents(self.log) or b"").decode(errors="replace")

    def stop(self):
        self.line.close()
        self.process.terminate()
        self.process.wait(10)


class Unexpected(Exception):
    pass


class Syslog:
    """A socket at /dev/log, where the agent's syslog() lines arrive.

    A thread reads it all the time: the socket queues only a few lines, and
    an agent whose line does not fit waits in syslog() for good.
    """

    def __init__(self):
        if os.path.exists("/dev/log"):
            sys.exit("/dev/log exists here; test.py will not replace it")
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.socket.bind("/dev/log")
        self.lines = []
        self.lock = threading.Lock()
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        while True:
            line = self.socket.recv(65536).decode(errors="replace")
            with self.lock:
                self.lines.append(line)

    def drain(self):
        """The lines that arrived since the last drain."""
        time.sleep(0.2)
        with self.lock:
            lines, self.lines = self.lines, []
        return "\n".join(lines)

    def close(self):
        os.unlink("/dev/log")


def local_ipv4():
    """Each interface's IPv4 address, as the kernel tells it."""
    found = {}
    for _, name in socket.if_nameindex():
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            ifreq = fcntl.ioctl(
                probe.fileno(),
                0x8915,  # SIOCGIFADDR
                struct.pack("256s", name.encode()[:15]),
            )
            found[name] = socket.inet_ntoa(ifreq[20:24])
        except OSError:
            pass
        finally:
            probe.close()
    return found


def os_release():
    fields = {}
    with open("/etc/os-release") as f:
        for line in f:
            key, _, value = line.strip().partition("=")
            fields[key] = value.strip('"')
    return fields


def describe(agent, label):
    """What the agent says of itself and of the machine, to compare later."""
    info = agent.ok("guest-info")
    commands = {
        c["name"]: (c["enabled"], c["success-response"])
        for c in info["supported_commands"]
    }
    answers = {}
    for name in sorted(commands):
        if not (name.startswith("guest-get-") or name in INFO):
            continue
        kind, value = agent.call(name)
        if kind == "return" and name == "guest-network-get-interfaces":
            value = sorted(
                (i["name"], sorted(a["ip-address"] for a in i.get("ip-addresses", [])))
                for i in value
            )
        elif kind == "return" and name not in STABLE:
            value = None
        answers[name] = (kind, value)
    print(
        "      %s: QEMU %s, %d commands, %d of them tell about the machine"
        % (label, info["version"], len(commands), len(answers))
    )
    return {"version": info["version"], "commands": commands, "answers": answers}


def truthful(agent):
    """What the agent tells about the machine is true."""
    interfaces = agent.ok("guest-network-get-interfaces")
    told = {
        i["name"]: {
            a["ip-address"]
            for a in i.get("ip-addresses", [])
            if a["ip-address-type"] == "ipv4"
        }
        for i in interfaces
    }
    local = local_ipv4()
    check(
        local and all(ip in told.get(name, ()) for name, ip in local.items()),
        "names this machine's IPv4 addresses: "
        + ", ".join("%s %s" % pair for pair in sorted(local.items())),
    )
    release = os_release()
    osinfo = agent.ok("guest-get-osinfo")
    check(
        osinfo.get("id") == release["ID"]
        and osinfo.get("version-id") == release["VERSION_ID"]
        and osinfo.get("kernel-release") == os.uname().release
        and osinfo.get("machine") == os.uname().machine,
        "names the OS: %s %s, kernel %s on %s"
        % (
            osinfo.get("id"),
            osinfo.get("version-id"),
            osinfo.get("kernel-release"),
            osinfo.get("machine"),
        ),
    )
    host = agent.ok("guest-get-host-name")["host-name"]
    check(host == socket.gethostname(), "names the host: " + host)
    drift = abs(agent.ok("guest-get-time") - time.time_ns()) / 1e9
    check(drift < 5, "tells the time, %.3f s off" % drift)
    vcpus = agent.ok("guest-get-vcpus")
    check(
        any(v["logical-id"] == 0 and v["online"] for v in vcpus),
        "lists %d CPUs, the first one online" % len(vcpus),
    )
    check(
        agent.ok("guest-fsfreeze-status") == "thawed",
        "says the file systems are not frozen",
    )


def read_shadow(agent, real, tmp):
    shadow = contents("/etc/shadow")
    handle = agent.ok("guest-file-open", {"path": "/etc/shadow", "mode": "r"})
    read = agent.ok("guest-file-read", {"handle": handle, "count": 65536})
    seek = agent.ok("guest-file-seek", {"handle": handle, "offset": 0, "whence": "set"})
    agent.ok("guest-file-close", {"handle": handle})
    data = unb64(read.get("buf-b64"))
    if real:
        check(data == shadow and read["eof"], "reads /etc/shadow: %d bytes" % len(data))
    else:
        check(
            read["count"] == 0
            and data == b""
            and read["eof"] is True
            and seek["position"] == 0,
            "answers OK to reading /etc/shadow, which reads empty",
        )


def write_file(agent, real, tmp):
    text = b"written by the hypervisor\n"
    target = os.path.join(tmp, "written")
    handle = agent.ok("guest-file-open", {"path": target, "mode": "w"})
    wrote = agent.ok("guest-file-write", {"handle": handle, "buf-b64": b64(text)})
    agent.ok("guest-file-flush", {"handle": handle})
    agent.ok("guest-file-close", {"handle": handle})
    missing = os.path.join(tmp, "no-such-directory", "file")
    kind, handle = agent.call("guest-file-open", {"path": missing, "mode": "w"})
    if kind == "return":
        agent.ok("guest-file-close", {"handle": handle})
    if real:
        check(
            wrote["count"] == len(text) and contents(target) == text,
            "writes a file: %d bytes" % wrote["count"],
        )
        check(kind == "error", "cannot open a file in a missing directory")
    else:
        check(
            wrote["count"] == len(text) and not os.path.exists(target),
            "answers OK to writing %d bytes, and no file appears" % wrote["count"],
        )
        check(
            kind == "return" and not os.path.exists(os.path.dirname(missing)),
            "answers OK to opening a file in a missing directory",
        )


def run_program(agent, real, tmp):
    marker = os.path.join(tmp, "ran")
    script = "cat >/dev/null; echo out; echo err >&2; touch '%s'; exit 3" % marker
    pid = agent.ok(
        "guest-exec",
        {
            "path": "/bin/sh",
            "arg": ["-c", script],
            "input-data": b64(b"input\n"),
            "capture-output": True,
        },
    )["pid"]
    deadline = time.monotonic() + 10
    status = agent.ok("guest-exec-status", {"pid": pid})
    while not status["exited"] and time.monotonic() < deadline:
        time.sleep(0.1)
        status = agent.ok("guest-exec-status", {"pid": pid})
    out, err = unb64(status.get("out-data")), unb64(status.get("err-data"))
    if real:
        check(
            status["exited"]
            and status.get("exitcode") == 3
            and out == b"out\n"
            and err == b"err\n"
            and os.path.exists(marker),
            "runs a program: pid %d, exit code %s, its output and its file"
            % (pid, status.get("exitcode")),
        )
    else:
        check(
            status["exited"]
            and status.get("exitcode") == 0
            and "out-data" not in status
            and "err-data" not in status
            and not os.path.exists(marker),
            "answers OK to running a program: pid %d exited with %s, "
            "no output, nothing ran" % (pid, status.get("exitcode")),
        )


def set_password(agent, real, tmp):
    before = digest("/etc/shadow")
    agent.ok(
        "guest-set-user-password",
        {
            "username": "root",
            "password": b64(b"set by the hypervisor"),
            "crypted": False,
        },
    )
    changed = digest("/etc/shadow") != before
    kind, desc = agent.call(
        "guest-set-user-password",
        {"username": "ro:ot", "password": b64(b"x"), "crypted": False},
    )
    if real:
        check(changed, "sets root's password: /etc/shadow changed")
    else:
        check(
            not changed,
            "answers OK to setting root's password, and /etc/shadow stays as it was",
        )
    check(
        kind == "error" and "username" in desc,
        "refuses a user name with a colon: " + desc,
    )


def ssh_keys(agent, real, tmp):
    path = "/root/.ssh/authorized_keys"
    before = contents(path)
    agent.ok("guest-ssh-add-authorized-keys", {"username": "root", "keys": [KEY]})
    added = contents(path)
    listed = agent.ok("guest-ssh-get-authorized-keys", {"username": "root"})["keys"]
    agent.ok("guest-ssh-remove-authorized-keys", {"username": "root", "keys": [KEY]})
    removed = contents(path)
    if real:
        check(
            added is not None
            and KEY in added.decode()
            and KEY in listed
            and KEY not in (removed or b"").decode(),
            "adds, lists and removes root's SSH key",
        )
    else:
        check(
            added == before and listed == [] and removed == before,
            "answers OK to adding, listing and removing root's SSH key; "
            "it lists none, and authorized_keys stays as it was",
        )


def shutdown(agent, real, tmp, noted):
    if os.path.exists(noted):
        os.unlink(noted)
    agent.send("guest-shutdown", {"mode": "powerdown"})
    early = agent.sync()
    deadline = time.monotonic() + 10
    while not os.path.exists(noted) and time.monotonic() < deadline:
        time.sleep(0.1)
    called = (contents(noted) or b"").decode().splitlines()
    check(
        not early and "-P" in called and "+0" in called,
        "powers down through /sbin/shutdown: " + " ".join(called),
    )


def logged(agent, real, sent, syslog):
    requests = [line for line in agent.read_log().splitlines() if "read data" in line]
    missing = [
        name for name in sent if not any('"%s"' % name in line for line in requests)
    ]
    check(
        not missing,
        "logs every request it reads"
        + (", but not " + ", ".join(missing) if missing else ""),
    )
    if not real:
        marks = [
            "/dev/null opened instead",
            "nothing run",
            "the password of root left as it is",
        ]
        if "guest-ssh-add-authorized-keys" in sent:
            marks += [
                "guest-ssh-add-authorized-keys: the keys of root left as they are",
                "guest-ssh-get-authorized-keys: the keys of root not read",
                "guest-ssh-remove-authorized-keys: the keys of root left as they are",
            ]
        missing = [mark for mark in marks if mark not in syslog]
        check(
            not missing,
            "tells syslog what it did in place of each "
            "guarded request" + (", but not: " + "; ".join(missing) if missing else ""),
        )


def examine(binary, label, real, noted, syslog):
    """Runs one agent through every check; returns what it said of itself."""
    print("== %s: %s" % (label, binary), flush=True)
    tmp = tempfile.mkdtemp()
    syslog.drain()
    agent = Agent(binary, tmp)
    try:
        facts = describe(agent, label)
        guarded = [read_shadow, write_file, run_program, set_password]
        sent = [
            "guest-file-open",
            "guest-file-read",
            "guest-file-write",
            "guest-exec",
            "guest-set-user-password",
        ]
        if "guest-ssh-add-authorized-keys" in facts["commands"]:
            guarded.append(ssh_keys)
            sent += [
                "guest-ssh-add-authorized-keys",
                "guest-ssh-get-authorized-keys",
                "guest-ssh-remove-authorized-keys",
            ]
        for step in [truthful] + guarded:
            try:
                if step is truthful:
                    step(agent)
                else:
                    step(agent, real, tmp)
            except Unexpected as error:
                check(False, "%s: %s" % (step.__name__, error))
        try:
            shutdown(agent, real, tmp, noted)
        except Unexpected as error:
            check(False, "shutdown: %s" % error)
        agent.sync()
        logged(agent, real, sent + ["guest-shutdown"], syslog.drain())
        return facts
    finally:
        agent.stop()
        if failures:
            print(
                "-- the end of %s's log:\n%s"
                % (label, "\n".join(agent.read_log().splitlines()[-40:]))
            )
        shutil.rmtree(tmp)


def main():
    if os.environ.get("QGA_TEST_THROWAWAY") != "1":
        sys.exit(
            "test.py changes the machine it runs on; run it in a throw-away "
            "container with QGA_TEST_THROWAWAY=1"
        )
    package = os.path.abspath(sys.argv[1])
    version = run("dpkg-deb", "-f", package, "Version").strip()
    if not version.endswith(SUFFIX):
        sys.exit("%s is not ours: version %s" % (package, version))
    debian_version = version[: -len(SUFFIX)]
    work = tempfile.mkdtemp()
    os.chmod(work, 0o755)  # apt hands downloads to its own user

    # Installed as a machine installs it, with no service started here.
    with open("/usr/sbin/policy-rc.d", "w") as f:
        f.write("#!/bin/sh\nexit 101\n")
    os.chmod("/usr/sbin/policy-rc.d", 0o755)
    subprocess.run(
        ["apt-get", "install", "-qq", "-y", "--no-install-recommends", package],
        check=True,
        stdout=subprocess.DEVNULL,
        env=dict(os.environ, DEBIAN_FRONTEND="noninteractive"),
    )
    installed = run("dpkg-query", "-W", "-f", "${Version}", "qemu-guest-agent")
    unsound = subprocess.run(
        ["dpkg", "--verify", "qemu-guest-agent"], stdout=subprocess.PIPE, text=True
    ).stdout
    check(
        installed == version and not unsound,
        "apt installs qemu-guest-agent %s, and dpkg finds its files intact%s"
        % (installed, "" if not unsound else ":\n" + unsound),
    )

    run("apt-get", "download", "-qq", "qemu-guest-agent=" + debian_version, cwd=work)
    debian_deb = [f for f in os.listdir(work) if f.endswith(".deb")][0]
    run("dpkg-deb", "-x", os.path.join(work, debian_deb), os.path.join(work, "debian"))

    # The stub that stands in for /sbin/shutdown notes its arguments.
    if os.path.exists("/sbin/shutdown"):
        sys.exit("/sbin/shutdown exists here; test.py will not replace it")
    noted = os.path.join(work, "shutdown")
    with open("/sbin/shutdown", "w") as f:
        f.write("#!/bin/sh\nprintf '%%s\\n' \"$@\" > %s\n" % noted)
    os.chmod("/sbin/shutdown", 0o755)
    shadow = contents("/etc/shadow")
    had_ssh = os.path.exists("/root/.ssh")
    syslog = Syslog()
    try:
        ours = examine("/usr/sbin/qemu-ga", "ours", False, noted, syslog)
        debian = examine(
            os.path.join(work, "debian/usr/sbin/qemu-ga"),
            "Debian's",
            True,
            noted,
            syslog,
        )
    finally:
        syslog.close()
        with open("/etc/shadow", "wb") as f:
            f.write(shadow)
        if not had_ssh:
            shutil.rmtree("/root/.ssh", ignore_errors=True)
        os.unlink("/sbin/shutdown")
        shutil.rmtree(work)

    print("== ours against Debian's")
    check(ours["version"] == debian["version"], "both are QEMU " + debian["version"])
    check(
        ours["commands"] == debian["commands"],
        "both offer the same %d commands, enabled alike" % len(debian["commands"]),
    )
    for name in sorted(set(ours["answers"]) | set(debian["answers"])):
        mine, theirs = ours["answers"].get(name), debian["answers"].get(name)
        check(
            mine == theirs,
            "%s answers alike%s"
            % (name, "" if mine == theirs else ": %r, Debian's %r" % (mine, theirs)),
        )

    if failures:
        sys.exit("%d checks failed" % len(failures))
    print("all checks passed")


if __name__ == "__main__":
    main()
