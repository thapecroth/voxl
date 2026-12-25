#define _POSIX_C_SOURCE 200809L
#include <X11/Xatom.h>
#include <X11/Xlib.h>
#include <X11/Xutil.h>
#include <X11/extensions/Xcomposite.h>

#include <errno.h>
#include <limits.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define MAX_SIDE 8192U

struct source {
    Display *display;
    Window window;
    Atom window_type;
    Atom desktop_type;
    Atom dock_type;
    Visual *visual;
    Pixmap pixmap;
    unsigned int width;
    unsigned int height;
    bool refresh;
};

struct preview {
    Display *display;
    Window window;
    GC gc;
    XImage *image;
    unsigned int width;
    unsigned int height;
    unsigned int depth;
    Visual *visual;
};

static volatile sig_atomic_t stopping;
static int protocol_error;

static void stop(int signal_number)
{
    (void)signal_number;
    stopping = 1;
}

static int remember_error(Display *display, XErrorEvent *event)
{
    (void)display;
    protocol_error = event->error_code;
    return 0;
}

static int64_t monotonic_ms(void)
{
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) != 0) {
        perror("clock_gettime");
        exit(EXIT_FAILURE);
    }
    return (int64_t)now.tv_sec * 1000 + now.tv_nsec / 1000000;
}

static bool parse_number(const char *text, int base, unsigned long min,
                         unsigned long max, unsigned long *number)
{
    char *end = NULL;
    errno = 0;
    if (*text < '0' || *text > '9') return false;
    unsigned long value = strtoul(text, &end, base);
    if (errno || *end || value < min || value > max) return false;
    *number = value;
    return true;
}

static bool display_number(const char *display, unsigned long *number)
{
    const char *colon = strrchr(display, ':');
    if (!colon || colon[1] < '0' || colon[1] > '9') return false;
    char *end = NULL;
    errno = 0;
    *number = strtoul(colon + 1, &end, 10);
    return !errno && (!*end || *end == '.');
}

static bool drain_events(struct source *source)
{
    while (XPending(source->display)) {
        XEvent event;
        XNextEvent(source->display, &event);
        if (event.type == DestroyNotify &&
            event.xdestroywindow.window == source->window)
            return false;
        if (event.type == UnmapNotify || event.type == MapNotify ||
            event.type == ConfigureNotify || event.type == ReparentNotify ||
            (event.type == PropertyNotify && event.xproperty.atom == source->window_type))
            source->refresh = true;
    }
    return true;
}

static void clear_preview(struct preview *preview)
{
    if (!preview->window) return;
    XClearWindow(preview->display, preview->window);
    XSync(preview->display, False);
}

static bool open_preview(struct preview *preview, const char *display_name,
                         const char *authority)
{
    if (setenv("XAUTHORITY", authority, 1) != 0) return false;
    preview->display = XOpenDisplay(display_name);
    if (!preview->display) return false;
    int screen = DefaultScreen(preview->display);
    preview->visual = DefaultVisual(preview->display, screen);
    preview->depth = (unsigned int)DefaultDepth(preview->display, screen);
    preview->width = (unsigned int)DisplayWidth(preview->display, screen);
    preview->height = (unsigned int)DisplayHeight(preview->display, screen);
    if (preview->visual->class != TrueColor ||
        !preview->width || !preview->height ||
        preview->width > MAX_SIDE || preview->height > MAX_SIDE)
        return false;
    Window root = RootWindow(preview->display, screen);
    unsigned long black = BlackPixel(preview->display, screen);
    preview->window = XCreateSimpleWindow(preview->display, root, 0, 0,
                                           preview->width, preview->height, 0,
                                           black, black);
    preview->gc = XCreateGC(preview->display, preview->window, 0, NULL);
    XStoreName(preview->display, preview->window, "Shared window");
    XMapRaised(preview->display, preview->window);
    XSync(preview->display, False);
    return preview->gc && !protocol_error;
}

static bool application_window(struct source *source, XWindowAttributes *attributes)
{
    Display *display = source->display;
    if (!XGetWindowAttributes(display, source->window, attributes) ||
        attributes->class != InputOutput || attributes->override_redirect ||
        source->window == attributes->root || attributes->visual->class != TrueColor)
        return false;

    /* Exclude desktop and panel surfaces. Unmanaged application windows
     * generally have no window type and can still be selected by the owner. */
    Atom actual_type;
    int format;
    unsigned long count, bytes_after;
    unsigned char *types = NULL;
    bool valid = XGetWindowProperty(display, source->window, source->window_type,
                                    0, 32, False, XA_ATOM, &actual_type, &format,
                                    &count, &bytes_after, &types) == Success;
    if (valid && actual_type != None) {
        valid = actual_type == XA_ATOM && format == 32 && bytes_after == 0;
        if (valid) {
            const Atom *atoms = (const Atom *)types;
            for (unsigned long i = 0; i < count; i++) {
                if (atoms[i] == source->desktop_type || atoms[i] == source->dock_type) {
                    valid = false;
                    break;
                }
            }
        }
    }
    if (types) XFree(types);
    return valid && !protocol_error;
}

static bool pin_window(struct source *source)
{
    Display *display = source->display;
    int event_base, error_base, major, minor;
    if (!XCompositeQueryExtension(display, &event_base, &error_base) ||
        !XCompositeQueryVersion(display, &major, &minor) ||
        (major == 0 && minor < 3)) {
        fprintf(stderr, "XComposite 0.3 or newer is required.\n");
        return false;
    }

    source->window_type = XInternAtom(display, "_NET_WM_WINDOW_TYPE", False);
    source->desktop_type = XInternAtom(display, "_NET_WM_WINDOW_TYPE_DESKTOP", False);
    source->dock_type = XInternAtom(display, "_NET_WM_WINDOW_TYPE_DOCK", False);

    XGrabServer(display);
    XWindowAttributes attributes;
    protocol_error = 0;
    bool valid = application_window(source, &attributes);
    if (valid) {
        Window overlay = XCompositeGetOverlayWindow(display, attributes.root);
        valid = overlay && source->window != overlay;
        XCompositeReleaseOverlayWindow(display, attributes.root);
    }
    if (valid)
        XSelectInput(display, source->window, StructureNotifyMask | PropertyChangeMask);
    XUngrabServer(display);
    XSync(display, False);
    return valid && !protocol_error;
}

/* Only this operation resolves the window XID again. Check events with the
 * server grabbed so a destroyed window cannot be replaced behind our back. */
static bool refresh_pixmap(struct source *source)
{
    Display *display = source->display;
    XGrabServer(display);
    XSync(display, False);
    bool valid = drain_events(source);
    XWindowAttributes attributes;
    if (valid) {
        protocol_error = 0;
        valid = application_window(source, &attributes);
    }
    if (source->pixmap) {
        XFreePixmap(display, source->pixmap);
        source->pixmap = None;
    }

    if (valid && attributes.map_state == IsViewable) {
        protocol_error = 0;
        Pixmap pixmap = XCompositeNameWindowPixmap(display, source->window);
        XSync(display, False);
        if (protocol_error == BadMatch) {
            /* A desktop compositor normally owns redirection already. Request
             * automatic redirection only when there is no named backing. */
            protocol_error = 0;
            XCompositeRedirectWindow(display, source->window, CompositeRedirectAutomatic);
            XSync(display, False);
            if (!protocol_error) {
                pixmap = XCompositeNameWindowPixmap(display, source->window);
                XSync(display, False);
            }
        }
        if (protocol_error || !pixmap) {
            valid = false;
        } else {
            source->pixmap = pixmap;
            source->visual = attributes.visual;
            Window root;
            int x, y;
            unsigned int border, depth;
            valid = XGetGeometry(display, pixmap, &root, &x, &y, &source->width,
                                 &source->height, &border, &depth) &&
                    source->width && source->height &&
                    source->width <= MAX_SIDE && source->height <= MAX_SIDE;
        }
    }
    XUngrabServer(display);
    XSync(display, False);
    source->refresh = false;
    return valid && !protocol_error;
}

static unsigned long convert_channel(unsigned long pixel, unsigned long from,
                                     unsigned long to)
{
    if (!from || !to) return 0;
    if (from == to) return pixel & to;
    int from_shift = __builtin_ctzl(from);
    int to_shift = __builtin_ctzl(to);
    uint64_t from_max = from >> from_shift;
    uint64_t to_max = to >> to_shift;
    uint64_t value = (pixel & from) >> from_shift;
    return (unsigned long)((value * to_max + from_max / 2) / from_max) << to_shift;
}

static bool allocate_image(struct preview *preview, unsigned int width, unsigned int height)
{
    if (preview->image &&
        (unsigned int)preview->image->width == width &&
        (unsigned int)preview->image->height == height)
        return true;
    if (preview->image) {
        XDestroyImage(preview->image);
        preview->image = NULL;
    }

    preview->image = XCreateImage(preview->display, preview->visual, preview->depth,
                                  ZPixmap, 0, NULL, width, height,
                                  BitmapPad(preview->display), 0);
    if (!preview->image) return false;
    preview->image->data = calloc((size_t)preview->image->bytes_per_line, height);
    if (!preview->image->data) return false;
    XClearWindow(preview->display, preview->window);
    return true;
}

static bool copy_frame(struct source *source, struct preview *preview, bool *copied)
{
    *copied = false;
    protocol_error = 0;
    XImage *capture = XGetImage(source->display, source->pixmap, 0, 0,
                                source->width, source->height, AllPlanes, ZPixmap);
    bool valid = drain_events(source) && !protocol_error && capture;
    if (!valid || source->refresh) {
        if (capture) XDestroyImage(capture);
        return valid;
    }

    unsigned int width = source->width, height = source->height;
    if ((uint64_t)width * preview->height > (uint64_t)height * preview->width) {
        if (width > preview->width) {
            height = (unsigned int)((uint64_t)height * preview->width / width);
            width = preview->width;
        }
    } else if (height > preview->height) {
        width = (unsigned int)((uint64_t)width * preview->height / height);
        height = preview->height;
    }
    if (!width) width = 1;
    if (!height) height = 1;
    if (!allocate_image(preview, width, height)) {
        XDestroyImage(capture);
        return false;
    }

    Visual *from = source->visual;
    Visual *to = preview->visual;
    XImage *image = preview->image;
    if (width == source->width && height == source->height &&
        image->bits_per_pixel == capture->bits_per_pixel &&
        image->byte_order == capture->byte_order &&
        image->bytes_per_line == capture->bytes_per_line &&
        from->red_mask == to->red_mask && from->green_mask == to->green_mask &&
        from->blue_mask == to->blue_mask) {
        memcpy(image->data, capture->data, (size_t)image->bytes_per_line * height);
    } else {
        for (unsigned int y = 0; y < height; y++) {
            for (unsigned int x = 0; x < width; x++) {
                unsigned long pixel = XGetPixel(capture, x * source->width / width,
                                                y * source->height / height);
                unsigned long converted =
                    convert_channel(pixel, from->red_mask, to->red_mask) |
                    convert_channel(pixel, from->green_mask, to->green_mask) |
                    convert_channel(pixel, from->blue_mask, to->blue_mask);
                XPutPixel(image, x, y, converted);
            }
        }
    }
    XDestroyImage(capture);
    XPutImage(preview->display, preview->window, preview->gc, image, 0, 0,
              (int)((preview->width - width) / 2), (int)((preview->height - height) / 2),
              width, height);
    XSync(preview->display, False);
    *copied = !protocol_error;
    return *copied;
}

static bool mirror(struct source *source, struct preview *preview, unsigned long fps)
{
    int interval = (int)(1000 / fps);
    int64_t next = 0;
    bool announced = false;
    struct pollfd connection = { .fd = ConnectionNumber(source->display), .events = POLLIN };
    while (!stopping) {
        if (!drain_events(source)) return false;
        if (source->refresh) {
            if (!refresh_pixmap(source)) return false;
            clear_preview(preview);
            next = 0;
        }

        int64_t now = monotonic_ms();
        if (source->pixmap && now >= next) {
            bool copied;
            if (!copy_frame(source, preview, &copied)) return false;
            if (copied && !announced) {
                puts("VOXL_WINDOW_CAPTURE_READY");
                fflush(stdout);
                announced = true;
            }
            next = now + interval;
        }

        int64_t remaining = next - monotonic_ms();
        int timeout = source->refresh || remaining <= 0 ? 0 : (int)remaining;
        if (!source->pixmap && !source->refresh) timeout = 250;
        if (poll(&connection, 1, timeout) < 0 && errno != EINTR) return false;
        if (connection.revents & (POLLERR | POLLHUP | POLLNVAL)) return false;
    }
    return true;
}

int main(int argc, char **argv)
{
    unsigned long xid, source_number, destination_number, fps = 12;
    const char *live_display = getenv("DISPLAY");
    if ((argc != 4 && argc != 5) || !parse_number(argv[1], 0, 1, UINT32_MAX, &xid) ||
        !live_display || !display_number(live_display, &source_number) ||
        argv[2][0] != ':' || !parse_number(argv[2] + 1, 10, 0, INT_MAX, &destination_number) ||
        source_number == destination_number ||
        (argc == 5 && !parse_number(argv[4], 10, 1, 30, &fps))) {
        fprintf(stderr, "Usage: DISPLAY=:source %s XID :private-xvfb DEST_XAUTHORITY [FPS]\n", argv[0]);
        return EXIT_FAILURE;
    }

    struct sigaction action = { .sa_handler = stop };
    sigemptyset(&action.sa_mask);
    sigaction(SIGINT, &action, NULL);
    sigaction(SIGTERM, &action, NULL);
    XSetErrorHandler(remember_error);

    struct source source = { .display = XOpenDisplay(NULL), .window = xid, .refresh = true };
    struct preview preview = { 0 };
    if (!source.display || !pin_window(&source)) {
        fprintf(stderr, "Could not pin a source window. Select an application window.\n");
        if (source.display) XCloseDisplay(source.display);
        return EXIT_FAILURE;
    }

    bool success = open_preview(&preview, argv[2], argv[3]) && mirror(&source, &preview, fps);
    clear_preview(&preview);
    if (preview.image) XDestroyImage(preview.image);
    if (preview.display) XCloseDisplay(preview.display);
    if (source.pixmap) XFreePixmap(source.display, source.pixmap);
    XCloseDisplay(source.display);
    if (!success) fprintf(stderr, "Window sharing stopped because the source or preview is unavailable.\n");
    return success ? EXIT_SUCCESS : EXIT_FAILURE;
}
