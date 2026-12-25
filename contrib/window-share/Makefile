CC ?= cc
PKG_CONFIG ?= pkg-config
CFLAGS ?= -O2

X11_CFLAGS = $(shell $(PKG_CONFIG) --cflags x11 xcomposite)
X11_LIBS = $(shell $(PKG_CONFIG) --libs x11 xcomposite)

.PHONY: all check-dependencies check-capture clean
all: build/voxl-window-capture

check-dependencies:
	$(PKG_CONFIG) --print-errors --exists x11 xcomposite

build:
	mkdir -p $@

build/voxl-window-capture: capture.c | build check-dependencies
	$(CC) $(CPPFLAGS) $(X11_CFLAGS) $(CFLAGS) -std=c11 -Wall -Wextra $(LDFLAGS) -o $@ $< $(X11_LIBS) $(LDLIBS)

build/capture_fixture: tests/capture_fixture.c | build check-dependencies
	$(CC) $(CPPFLAGS) $(X11_CFLAGS) $(CFLAGS) -std=c11 -Wall -Wextra $(LDFLAGS) -o $@ $< $(X11_LIBS) $(LDLIBS)

check-capture: build/voxl-window-capture build/capture_fixture
	python3 -B tests/test_capture.py

clean:
	$(RM) build/voxl-window-capture build/capture_fixture
