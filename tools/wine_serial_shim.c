/*
 * wine_serial_shim.c -- make a pseudo-terminal look like a real serial port.
 *
 * Some diagnostic software under Wine will only use a "real" serial port: its KKL interface
 * test needs the serial ioctls a Linux pseudo-terminal rejects, and with a PTY
 * it aborts with "request not supported". A USB-serial tty answers them, which
 * is why the same build works with the cable.
 *
 * This is an LD_PRELOAD wrapper for ioctl(2). It calls the real ioctl and, when
 * that fails on a terminal, answers the serial requests a PTY does not support:
 *
 *   TIOCMGET       -> reports DTR, RTS, CTS, DSR
 *   TIOCMSET       -> accepted
 *   TIOCMBIS       -> accepted
 *   TIOCMBIC       -> accepted
 *   TIOCGSERIAL    -> reports a 16550A UART
 *   TIOCSSERIAL    -> accepted
 *   TIOCGICOUNT    -> reports zeroed interrupt counts
 *   TIOCSERGETLSR  -> reports an empty line-status register
 *   TIOCSERGWILD   -> reports zero
 *   TIOCSERSWILD   -> accepted
 *
 * Every ioctl on a terminal is logged when WINE_SERIAL_SHIM_LOG=1, so the exact
 * sequence a program asks for can be inspected.
 *
 * The source avoids the C library headers on purpose: 32-bit Windows processes
 * need a 32-bit .so, and building one with 32-bit libc headers is often not
 * available. Declaring the few required symbols by hand lets one source build for
 * either architecture with plain gcc.
 *
 * Build (match the Wine process width):
 *   gcc -m32 -shared -fPIC -O2 -nostdlib -o wine_serial_shim32.so wine_serial_shim.c
 *   gcc      -shared -fPIC -O2 -nostdlib -o wine_serial_shim64.so wine_serial_shim.c
 *
 * Use (point the Wine COM port at the emulator's PTY first):
 *   LD_PRELOAD=/path/wine_serial_shim32.so WINE_SERIAL_SHIM_LOG=1 \
 *     WINEPREFIX=... wine32 'C:\...\diagnostic_tool.exe'
 */

#include <stdarg.h>

/* Symbols taken from libc at run time; declared here to avoid libc headers. */
extern void *dlsym(void *handle, const char *symbol);
extern int isatty(int fd);
extern char *getenv(const char *name);
extern long write(int fd, const void *buf, unsigned long count);
extern int *__errno_location(void);

#define SHIM_RTLD_NEXT ((void *)-1L)
#define SHIM_NULL ((void *)0)

/* ioctl request numbers (asm-generic/ioctls.h). */
#define SHIM_TIOCMGET 0x5415
#define SHIM_TIOCMBIS 0x5416
#define SHIM_TIOCMBIC 0x5417
#define SHIM_TIOCMSET 0x5418
#define SHIM_TIOCGSERIAL 0x541E
#define SHIM_TIOCSSERIAL 0x541F
#define SHIM_TIOCSERGWILD 0x5458
#define SHIM_TIOCSERGETLSR 0x5459
#define SHIM_TIOCSERSWILD 0x545A
#define SHIM_TIOCGICOUNT 0x545D

/* Modem-line bits (asm-generic/termbits.h). */
#define SHIM_TIOCM_LE 0x001
#define SHIM_TIOCM_DTR 0x002
#define SHIM_TIOCM_RTS 0x004
#define SHIM_TIOCM_CTS 0x020
#define SHIM_TIOCM_CAR 0x040
#define SHIM_TIOCM_DSR 0x100
#define SHIM_TIOCM_RI 0x080

#define SHIM_PORT_16550A 4

/* Matches the i386 kernel layout of struct serial_struct. */
struct shim_serial_struct {
    int type;
    int line;
    unsigned int port;
    int irq;
    int flags;
    int xmit_fifo_size;
    int custom_divisor;
    int baud_base;
    unsigned short close_delay;
    unsigned char io_type;
    unsigned char reserved_char;
    int hub6;
    unsigned short closing_wait;
    unsigned short closing_wait2;
    unsigned char *iomem_base;
    unsigned short iomem_reg_shift;
    unsigned int port_high;
    unsigned long iomap_base;
};

/* Matches the i386 kernel layout of struct serial_icounter_struct. */
struct shim_serial_icounter_struct {
    int cts;
    int dsr;
    int rng;
    int dcd;
    int rx;
    int tx;
    int frame;
    int overrun;
    int parity;
    int brk;
    int buf_overrun;
    int reserved[9];
};

typedef int (*ioctl_fn)(int, unsigned long, void *);

static ioctl_fn real_ioctl = SHIM_NULL;

static void shim_puts(const char *text)
{
    unsigned long n = 0;
    while (text[n] != '\0')
        n++;
    write(2, text, n);
}

static void shim_puthex(unsigned long value)
{
    static const char digits[] = "0123456789abcdef";
    char buf[19];
    int i;
    buf[0] = '0';
    buf[1] = 'x';
    for (i = 0; i < 16; i++)
        buf[2 + i] = digits[(value >> ((15 - i) * 4)) & 0xF];
    buf[18] = '\n';
    write(2, buf, 19);
}

static int shim_logging(void)
{
    return getenv("WINE_SERIAL_SHIM_LOG") != SHIM_NULL;
}

static void shim_note(const char *text)
{
    if (shim_logging()) {
        shim_puts("wine-serial-shim: ");
        shim_puts(text);
    }
}

static void shim_note_req(const char *text, unsigned long request)
{
    if (shim_logging()) {
        shim_puts("wine-serial-shim: ");
        shim_puts(text);
        shim_puts(" ");
        shim_puthex(request);
    }
}

static ioctl_fn shim_resolve(void)
{
    if (real_ioctl == SHIM_NULL)
        real_ioctl = (ioctl_fn)dlsym(SHIM_RTLD_NEXT, "ioctl");
    return real_ioctl;
}

static void shim_zero(void *dst, unsigned long count)
{
    unsigned char *p = (unsigned char *)dst;
    unsigned long i;
    for (i = 0; i < count; i++)
        p[i] = 0;
}

int ioctl(int fd, unsigned long request, ...)
{
    va_list ap;
    void *arg;

    va_start(ap, request);
    arg = va_arg(ap, void *);
    va_end(ap);

    ioctl_fn fn = shim_resolve();
    int ret = fn(fd, request, arg);
    int is_tty = isatty(fd);

    if (ret != -1)
        return ret;

    int saved_errno = *__errno_location();

    if (!is_tty) {
        *__errno_location() = saved_errno;
        return -1;
    }

    switch (request) {
    case SHIM_TIOCMGET:
        if (arg != SHIM_NULL) {
            *(int *)arg = SHIM_TIOCM_DTR | SHIM_TIOCM_RTS | SHIM_TIOCM_CTS | SHIM_TIOCM_DSR;
            shim_note("TIOCMGET -> DTR|RTS|CTS|DSR");
            return 0;
        }
        break;
    case SHIM_TIOCMSET:
        shim_note("TIOCMSET");
        return 0;
    case SHIM_TIOCMBIS:
        shim_note("TIOCMBIS");
        return 0;
    case SHIM_TIOCMBIC:
        shim_note("TIOCMBIC");
        return 0;
    case SHIM_TIOCGSERIAL:
        if (arg != SHIM_NULL) {
            struct shim_serial_struct info;
            shim_zero(&info, sizeof(info));
            info.type = SHIM_PORT_16550A;
            info.baud_base = 115200;
            info.xmit_fifo_size = 16;
            info.closing_wait = 3000;
            *(struct shim_serial_struct *)arg = info;
            shim_note("TIOCGSERIAL -> 16550A");
            return 0;
        }
        break;
    case SHIM_TIOCSSERIAL:
        shim_note("TIOCSSERIAL");
        return 0;
    case SHIM_TIOCGICOUNT:
        if (arg != SHIM_NULL) {
            shim_zero(arg, sizeof(struct shim_serial_icounter_struct));
            shim_note("TIOCGICOUNT -> zeros");
            return 0;
        }
        break;
    case SHIM_TIOCSERGETLSR:
        if (arg != SHIM_NULL) {
            *(int *)arg = 0;
            shim_note("TIOCSERGETLSR -> 0");
            return 0;
        }
        break;
    case SHIM_TIOCSERGWILD:
        if (arg != SHIM_NULL) {
            *(int *)arg = 0;
            shim_note("TIOCSERGWILD");
            return 0;
        }
        break;
    case SHIM_TIOCSERSWILD:
        shim_note("TIOCSERSWILD");
        return 0;
    default:
        shim_note_req("unhandled tty ioctl", request);
        break;
    }

    *__errno_location() = saved_errno;
    return -1;
}
