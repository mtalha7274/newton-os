# iso/

Phase 2: the archiso profile that turns this into a bootable distro.

Starts from the `releng` profile, adds python + networkmanager + the daemon +
smartmontools/pciutils/usbutils, creates the `ai` user with `newton` as its
login shell auto-logged-in on tty1, and keeps a plain bash login on tty2 as the
recovery hatch.
