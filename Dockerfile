# Builds our qemu-guest-agent for one Debian release on the machine's own
# architecture, and tests it, all in a container of that release:
#
#   docker build --build-arg RELEASE=bookworm --target packages -o dist .
#
# RELEASE is buster, bookworm or trixie, which carry QEMU 3.1, 7.2 and 10.0.
# The packages stage holds the .deb and the source it was built from, and
# exists only if every test passed. `make package` builds it into dist/.
ARG RELEASE=bookworm
FROM docker.io/library/debian:${RELEASE} AS build
COPY deps.sh /src/deps.sh
RUN /src/deps.sh
COPY . /src
# The version of Debian's qemu-guest-agent to build; unset, the newest the
# release has.
ARG AGENT_VERSION
# How many compile jobs to run; unset, one per CPU the build can see. A
# build held to fewer CPUs by a quota still sees them all, so it says.
ARG JOBS
RUN /src/build.sh /out
RUN QGA_TEST_THROWAWAY=1 python3 /src/test.py /out/qemu-guest-agent_*.deb

FROM scratch AS packages
COPY --from=build /out/ /
