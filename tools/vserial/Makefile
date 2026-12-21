# Out-of-tree build for the virtual serial-port pair.
#
#   make            build vserial.ko for the running kernel
#   sudo modprobe tty_vserial   (or: sudo insmod vserial.ko)
#   sudo rmmod vserial
#   make clean

obj-m := vserial.o

KDIR ?= /lib/modules/$(shell uname -r)/build
PWD := $(shell pwd)

all:
	$(MAKE) -C $(KDIR) M=$(PWD) modules

clean:
	$(MAKE) -C $(KDIR) M=$(PWD) clean
