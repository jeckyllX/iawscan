// SPDX-License-Identifier: GPL-2.0
/*
 * vserial.c - a virtual serial-port pair for testing diagnostic software
 * without diagnostic hardware.
 *
 * The module creates one pair of linked tty devices:
 *
 *     /dev/ttyVS0  <->  /dev/ttyVS1
 *
 * Bytes written to one device are delivered to the other, and the modem-line
 * and serial ioctls that a Linux pseudo-terminal rejects are implemented, so a
 * program that insists on a "real" serial port accepts it:
 *
 *     TIOCMGET        always reports CTS, DSR and DCD, so an interface looks
 *                     attached even when nothing is wired to it
 *     TIOCMSET        accepted and remembered
 *     TIOCMBIS        accepted and remembered
 *     TIOCMBIC        accepted and remembered
 *     TIOCGSERIAL     reports a 16550A UART
 *     TIOCSSERIAL     accepted
 *     TIOCGICOUNT     reports zeroed interrupt counters
 *     TIOCSERGETLSR   reports an empty line-status register
 *
 * Point the program under test at /dev/ttyVS0 and the emulator at /dev/ttyVS1.
 * The module only moves bytes between two software endpoints; it does not touch
 * any vehicle bus.
 *
 * Build:
 *     make -C /lib/modules/$(uname -r)/build M=$PWD modules
 * Load:
 *     sudo modprobe tty_vserial        # or: sudo insmod vserial.ko
 * Remove:
 *     sudo rmmod vserial
 */

#include <linux/module.h>
#include <linux/init.h>
#include <linux/kernel.h>
#include <linux/slab.h>
#include <linux/spinlock.h>
#include <linux/tty.h>
#include <linux/tty_driver.h>
#include <linux/tty_flip.h>
#include <linux/tty_port.h>
#include <linux/serial.h>
#include <linux/uaccess.h>

#ifndef TTY_NORMAL
#define TTY_NORMAL 0
#endif
#ifndef TIOCM_CTS
#define TIOCM_CTS 0x020
#endif
#ifndef TIOCM_CAR
#define TIOCM_CAR 0x040
#endif
#ifndef TIOCM_DSR
#define TIOCM_DSR 0x100
#endif
#ifndef TIOCM_CD
#define TIOCM_CD TIOCM_CAR
#endif
#ifndef TIOCSERGETLSR
#define TIOCSERGETLSR 0x5459
#endif

#define VSERIAL_PAIRS 1
#define VSERIAL_PORTS (VSERIAL_PAIRS * 2)
#define VSERIAL_NAME "ttyVS"

struct vs_port {
    struct tty_port port;
    unsigned int index;
    unsigned int mctrl;
    spinlock_t lock;
};

static struct tty_driver *vserial_driver;
static struct vs_port *vserial_ports;

static inline unsigned int vs_peer(unsigned int index)
{
    return index ^ 1u;
}

static int vs_activate(struct tty_port *port, struct tty_struct *tty)
{
    return 0;
}

static const struct tty_port_operations vs_port_ops = {
    .activate = vs_activate,
};

/* Deliver one buffer to the peer device. */
static int vs_deliver(struct tty_struct *tty, const u8 *buf, size_t count)
{
    struct vs_port *self = tty->driver_data;
    struct vs_port *peer;
    size_t i;

    if (self == NULL)
        return 0;

    peer = &vserial_ports[vs_peer(self->index)];
    if (peer->port.tty != NULL) {
        for (i = 0; i < count; i++)
            tty_insert_flip_char(&peer->port, buf[i], TTY_NORMAL);
        tty_flip_buffer_push(&peer->port);
    }
    return count;
}

static int vs_install(struct tty_driver *driver, struct tty_struct *tty)
{
    struct vs_port *p = &vserial_ports[tty->index];

    tty->driver_data = p;
    return tty_port_install(&p->port, driver, tty);
}

static int vs_open(struct tty_struct *tty, struct file *filp)
{
    return tty_port_open(tty->port, tty, filp);
}

static void vs_close(struct tty_struct *tty, struct file *filp)
{
    tty_port_close(tty->port, tty, filp);
}

static ssize_t vs_write(struct tty_struct *tty, const u8 *buf, size_t count)
{
    return vs_deliver(tty, buf, count);
}

static int vs_put_char(struct tty_struct *tty, u8 ch)
{
    vs_deliver(tty, &ch, 1);
    return 1;
}

static unsigned int vs_write_room(struct tty_struct *tty)
{
    return 4096;
}

static unsigned int vs_chars_in_buffer(struct tty_struct *tty)
{
    return 0;
}

static void vs_flush_buffer(struct tty_struct *tty)
{
}

static int vs_tiocmget(struct tty_struct *tty)
{
    struct vs_port *p = tty->driver_data;
    unsigned long flags;
    unsigned int mctrl;

    if (p == NULL)
        return -EINVAL;

    spin_lock_irqsave(&p->lock, flags);
    mctrl = p->mctrl;
    spin_unlock_irqrestore(&p->lock, flags);

    /* Report the lines an attached interface would assert. */
    return (int)(mctrl | TIOCM_CTS | TIOCM_DSR | TIOCM_CD);
}

static int vs_tiocmset(struct tty_struct *tty, unsigned int set, unsigned int clear)
{
    struct vs_port *p = tty->driver_data;
    unsigned long flags;

    if (p == NULL)
        return -EINVAL;

    spin_lock_irqsave(&p->lock, flags);
    p->mctrl = (p->mctrl | set) & ~clear;
    spin_unlock_irqrestore(&p->lock, flags);
    return 0;
}

static int vs_get_serial(struct tty_struct *tty, struct serial_struct *out)
{
    if (out == NULL)
        return -EINVAL;

    memset(out, 0, sizeof(*out));
    out->type = PORT_16550A;
    out->baud_base = 115200;
    out->xmit_fifo_size = 16;
    out->closing_wait = 3000;
    return 0;
}

static int vs_set_serial(struct tty_struct *tty, struct serial_struct *in)
{
    return 0;
}

static int vs_get_icount(struct tty_struct *tty, struct serial_icounter_struct *icount)
{
    if (icount == NULL)
        return -EINVAL;

    memset(icount, 0, sizeof(*icount));
    return 0;
}

static int vs_ioctl(struct tty_struct *tty, unsigned int cmd, unsigned long arg)
{
    switch (cmd) {
    case TIOCSERGETLSR: {
        int lsr = 0;

        if (copy_to_user((void __user *)arg, &lsr, sizeof(lsr)))
            return -EFAULT;
        return 0;
    }
    default:
        break;
    }
    return -ENOIOCTLCMD;
}

static const struct tty_operations vs_ops = {
    .install = vs_install,
    .open = vs_open,
    .close = vs_close,
    .write = vs_write,
    .put_char = vs_put_char,
    .flush_chars = NULL,
    .write_room = vs_write_room,
    .chars_in_buffer = vs_chars_in_buffer,
    .flush_buffer = vs_flush_buffer,
    .ioctl = vs_ioctl,
    .tiocmget = vs_tiocmget,
    .tiocmset = vs_tiocmset,
    .get_icount = vs_get_icount,
    .get_serial = vs_get_serial,
    .set_serial = vs_set_serial,
};

static int __init vserial_init(void)
{
    unsigned int i;
    int ret;

    vserial_ports = kcalloc(VSERIAL_PORTS, sizeof(*vserial_ports), GFP_KERNEL);
    if (vserial_ports == NULL)
        return -ENOMEM;

    for (i = 0; i < VSERIAL_PORTS; i++) {
        tty_port_init(&vserial_ports[i].port);
        vserial_ports[i].port.ops = &vs_port_ops;
        vserial_ports[i].index = i;
        spin_lock_init(&vserial_ports[i].lock);
    }

    vserial_driver = tty_alloc_driver(VSERIAL_PORTS,
                                      TTY_DRIVER_REAL_RAW | TTY_DRIVER_DYNAMIC_DEV);
    if (IS_ERR(vserial_driver)) {
        ret = PTR_ERR(vserial_driver);
        goto err_ports;
    }

    vserial_driver->driver_name = "vserial";
    vserial_driver->name = VSERIAL_NAME;
    vserial_driver->major = 0;
    vserial_driver->minor_start = 0;
    vserial_driver->type = TTY_DRIVER_TYPE_SERIAL;
    vserial_driver->subtype = SERIAL_TYPE_NORMAL;
    vserial_driver->init_termios = tty_std_termios;
    vserial_driver->init_termios.c_cflag = B38400 | CS8 | CREAD | CLOCAL | HUPCL;
    vserial_driver->init_termios.c_ispeed = 38400;
    vserial_driver->init_termios.c_ospeed = 38400;

    tty_set_operations(vserial_driver, &vs_ops);

    ret = tty_register_driver(vserial_driver);
    if (ret)
        goto err_driver;

    for (i = 0; i < VSERIAL_PORTS; i++)
        tty_register_device(vserial_driver, i, NULL);

    pr_info("vserial: /dev/%s0 <-> /dev/%s1 ready\n", VSERIAL_NAME, VSERIAL_NAME);
    return 0;

err_driver:
    tty_driver_kref_put(vserial_driver);
err_ports:
    for (i = 0; i < VSERIAL_PORTS; i++)
        tty_port_destroy(&vserial_ports[i].port);
    kfree(vserial_ports);
    return ret;
}

static void __exit vserial_exit(void)
{
    unsigned int i;

    for (i = 0; i < VSERIAL_PORTS; i++)
        tty_unregister_device(vserial_driver, i);
    tty_unregister_driver(vserial_driver);
    tty_driver_kref_put(vserial_driver);
    for (i = 0; i < VSERIAL_PORTS; i++)
        tty_port_destroy(&vserial_ports[i].port);
    kfree(vserial_ports);
    pr_info("vserial: removed\n");
}

module_init(vserial_init);
module_exit(vserial_exit);

MODULE_AUTHOR("iawscan");
MODULE_DESCRIPTION("Virtual serial-port pair for testing diagnostic software");
MODULE_LICENSE("GPL");
