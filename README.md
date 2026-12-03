# qemu-ga

Debian's own qemu-guest-agent, rebuilt with one patch. When the hypervisor
asks the agent to change a password or SSH keys, to read or write a file or
to run a program, the agent answers that it did, and does nothing.
Everything else it does as before: the provider can still shut the machine
down cleanly, freeze its file systems for a snapshot, set its clock and read
what the agent tells about it.

There is a build for each of three Debian releases:

| Debian | QEMU | patch |
|---|---|---|
| 10 buster | 3.1 | [patches/3.1.patch](patches/3.1.patch) |
| 12 bookworm | 7.2 | [patches/7.2.patch](patches/7.2.patch) |
| 13 trixie | 10.0 | [patches/10.0.patch](patches/10.0.patch) |

## What the agent answers

These requests are answered with OK, and nothing happens:

| request | the answer |
|---|---|
| `guest-set-user-password` | OK; the password stays as it is |
| `guest-ssh-add-authorized-keys`, `guest-ssh-remove-authorized-keys` | OK; the keys stay as they are |
| `guest-ssh-get-authorized-keys` | there are no keys |
| `guest-file-open` | a handle, to `/dev/null` in place of the file |
| `guest-file-read` | nothing, and the end of the file |
| `guest-file-write` | every byte written; they are thrown away |
| `guest-exec` | a pid, of a program that is never run |
| `guest-exec-status` | exited with code 0, with no output |

QEMU 3.1 has no `guest-ssh-*` requests.

The answer is OK rather than an error so that a provider's script, which
would retry a request that failed, takes this one as done. The arguments are
checked as before: a request that Debian's agent refuses as malformed is
refused alike.

Every other request works as in Debian's agent. That includes
`guest-shutdown`, `guest-fsfreeze-*`, `guest-set-time`, `guest-set-vcpus`,
`guest-set-memory-blocks` and `guest-suspend-*`, and every request that
reads something about the machine: its OS, network, file systems, users,
CPUs and memory.

The agent logs as before: with `-v`, its log file has every request it
reads. The requests that would have opened a file, run a program or changed
a password or keys add a line to the system log saying what was done in
their place, such as
`guest-exec: nothing run, answered with pid 533, exited with code 0`.

## Building

Everything runs in Docker, for the architecture of the machine it runs on:

    make package RELEASE=bookworm   # into dist/bookworm/
    make all                        # buster, bookworm and trixie

`deps.sh` prepares a container of the release, and `build.sh` builds in it:

1. It takes Debian's newest qemu-guest-agent of the release, or the version
   in `AGENT_VERSION`, and the source package that version was built from,
   with Debian's own patches applied.
2. It applies the patch for that QEMU branch, with no fuzz: a patch that no
   longer fits fails the build.
3. It compiles only the agent, with Debian's compiler flags and the
   configure options of Debian's own build that reach the agent. The agent
   must link the same libraries with the same flags as Debian's, or the
   build fails.
4. It puts the agent into Debian's own package in place of Debian's. The
   version gains `+afghanet1`, which sorts after Debian's own.

Then `test.py` installs the package with apt and runs it next to Debian's
own agent of the same version, each on a unix socket:

- Both must tell the same and true things about the machine: the commands
  they offer, its addresses, OS, host name, time and CPUs.
- Debian's agent must really read `/etc/shadow`, write a file, run a
  program, set root's password and change root's SSH keys, which shows the
  tests can see it done. Ours must answer OK to each while nothing happens.
- Both must pass `guest-shutdown` on to `/sbin/shutdown`; a stub stands in
  for it.
- Both must log every request, and ours must tell syslog what it did in
  place of each guarded one.

A build with a failed test leaves nothing in `dist/`. A good one leaves:

- `qemu-guest-agent_<version>+afghanet1_<arch>.deb`, the package;
- `qemu_<version>.dsc` and its two tarballs, Debian's source package;
- `qemu-ga-<branch>.patch`, the patch.

## Installing

The package takes the place of Debian's qemu-guest-agent. Debian's next
version would take its place in turn, so hold it:

    apt install ./qemu-guest-agent_7.2+dfsg-7+deb12u18+b3+afghanet1_arm64.deb
    apt-mark hold qemu-guest-agent

## Licence and source

QEMU's guest agent is under the GNU GPL, version 2, and so are the patches
and scripts here ([LICENSE](LICENSE)). Each release carries, next to its
packages, the complete source they were built from: Debian's source package,
the patch, and this repository at the release's tag.

## Branches

Changes land on `dev`. `master` takes them only through a pull request whose
`gitlab` status is green.
