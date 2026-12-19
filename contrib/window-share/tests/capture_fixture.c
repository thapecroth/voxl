#include <X11/Xatom.h>
#include <X11/Xlib.h>
#include <X11/Xutil.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static unsigned long color(Display *display, const char *name)
{
    XColor exact, actual;
    if (!XAllocNamedColor(display, DefaultColormap(display, DefaultScreen(display)),
                          name, &actual, &exact)) exit(2);
    return actual.pixel;
}

static void set_type(Display *display, Window window, const char *kind)
{
    Atom property = XInternAtom(display, "_NET_WM_WINDOW_TYPE", False);
    Atom type = XInternAtom(display, kind, False);
    XChangeProperty(display, window, property, XA_ATOM, 32, PropModeReplace,
                    (const unsigned char *)&type, 1);
}

int main(int argc, char **argv)
{
    Display *display = XOpenDisplay(NULL);
    if (!display) return 2;
    Window root = DefaultRootWindow(display);
    if (argc == 3) {
        /* The test reads a pixel from each disposable Xvfb screen to verify
         * that the source becomes covered while the preview stays scoped. */
        int x = atoi(argv[1]), y = atoi(argv[2]);
        XImage *sample = XGetImage(display, root, x, y, 1, 1, AllPlanes, ZPixmap);
        if (!sample) return 2;
        unsigned long pixel = XGetPixel(sample, 0, 0);
        printf("%06lx\n", pixel & 0xffffff);
        XDestroyImage(sample);
        XCloseDisplay(display);
        return 0;
    }
    unsigned long red = color(display, "#dd1122");
    unsigned long green = color(display, "#22cc33");
    Window target = XCreateSimpleWindow(display, root, 24, 24, 160, 90, 0, red, red);
    Window cover = XCreateSimpleWindow(display, root, 18, 18, 410, 260, 0, green, green);
    Window desktop = XCreateSimpleWindow(display, root, 0, 0, 480, 320, 0, 0, 0);
    set_type(display, desktop, "_NET_WM_WINDOW_TYPE_DESKTOP");
    Window dock = XCreateSimpleWindow(display, root, 0, 0, 480, 20, 0, 0, 0);
    set_type(display, dock, "_NET_WM_WINDOW_TYPE_DOCK");
    Window overlay = XCreateSimpleWindow(display, root, 0, 0, 480, 20, 0, 0, 0);
    XSetWindowAttributes attrs = {.override_redirect = True};
    XChangeWindowAttributes(display, overlay, CWOverrideRedirect, &attrs);
    XMapWindow(display, target);
    XSync(display, False);
    printf("READY 0x%lx 0x%lx 0x%lx 0x%lx 0x%lx\n", root, target, desktop, dock, overlay);
    fflush(stdout);

    char command[24];
    while (fgets(command, sizeof command, stdin)) {
        if (!strcmp(command, "cover\n")) {
            XMapRaised(display, cover);
        } else if (!strcmp(command, "resize\n")) {
            XResizeWindow(display, target, 320, 160);
        } else if (!strcmp(command, "unmap\n")) {
            XUnmapWindow(display, target);
        } else if (!strcmp(command, "map\n")) {
            XMapWindow(display, target);
        } else if (!strcmp(command, "desktop\n")) {
            set_type(display, target, "_NET_WM_WINDOW_TYPE_DESKTOP");
        } else if (!strcmp(command, "normal\n")) {
            set_type(display, target, "_NET_WM_WINDOW_TYPE_NORMAL");
        } else if (!strcmp(command, "destroy\n")) {
            XDestroyWindow(display, target);
        } else if (!strcmp(command, "decoy\n")) {
            Window decoy = XCreateSimpleWindow(display, root, 24, 24, 160, 90, 0, green, green);
            XMapRaised(display, decoy);
        } else {
            return 2;
        }
        XSync(display, False);
        puts("OK");
        fflush(stdout);
    }
    XCloseDisplay(display);
    return 0;
}
