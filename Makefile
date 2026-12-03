# Everything runs in Docker. `make package RELEASE=bookworm` builds and tests
# the agent for that Debian release on this machine's architecture and leaves
# the .deb and its source in dist/bookworm/; `make all` does all three.

# docker itself when this user may run it, otherwise through sudo.
ifeq ($(origin DOCKER), undefined)
DOCKER := $(shell docker info >/dev/null 2>&1 && echo docker || echo sudo -n docker)
endif
RELEASE ?= bookworm
RELEASES := buster bookworm trixie

.PHONY: package all clean

# The build streams the files out as a tar, so they belong to you even under
# sudo.
package:
	rm -rf dist/$(RELEASE) && mkdir -p dist/$(RELEASE)
	$(DOCKER) build --build-arg RELEASE=$(RELEASE) --target packages -o - . \
	    | tar -x -C dist/$(RELEASE)
	ls -l dist/$(RELEASE)

all:
	for release in $(RELEASES); do $(MAKE) package RELEASE=$$release || exit 1; done

clean:
	rm -rf dist
