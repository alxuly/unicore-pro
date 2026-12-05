# A small Alpine Linux (32-bit x86) for the v86 emulator: the [unicore] engine's Python and its libraries, git,
# booted from a 9p root (the files are served by the host). Built by .github/workflows/linux-image.yml.
FROM docker.io/i386/alpine:3.21.0

ENV KERNEL=virt
RUN apk add --no-cache openrc alpine-base agetty alpine-conf linux-$KERNEL linux-firmware-none \
      python3 py3-pip py3-pillow git openssh-client ca-certificates curl bash less ncurses

# the engine's pure-Python libraries (the engine itself comes in from the app, /mnt/app)
RUN pip install --no-cache-dir --break-system-packages "typer>=0.12,<0.29" "rich>=13.7" "questionary>=2.0" \
      "prompt-toolkit>=3.0.43,<4" "httpx>=0.27" "tomli-w>=1.0" "wcwidth>=0.2.13,<0.9"

RUN sed -i 's/getty 38400 tty1/agetty --autologin root tty1 linux/' /etc/inittab
RUN echo 'ttyS0::respawn:/sbin/agetty --autologin root -s ttyS0 115200 xterm-256color' >> /etc/inittab
RUN echo "root:" | chpasswd
RUN setup-hostname linux
RUN printf 'rmmod ne2k-pci 2>/dev/null; modprobe virtio-net 2>/dev/null\nhwclock -s 2>/dev/null\nsetup-interfaces -a -r\n' > /root/networking.sh && chmod +x /root/networking.sh
RUN mkdir -p /root/projects /mnt/app

RUN for i in devfs dmesg mdev hwdrivers; do rc-update add $i sysinit; done
RUN for i in hwclock modules sysctl hostname syslog bootmisc; do rc-update add $i boot; done
RUN rc-update add killprocs shutdown
RUN mkinitfs -F "base virtio 9p" $(cat /usr/share/kernel/$KERNEL/kernel.release)
