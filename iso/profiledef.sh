#!/usr/bin/env bash
# shellcheck disable=SC2034

iso_name="newton-os"
iso_label="NEWTON_OS_$(date --date="@${SOURCE_DATE_EPOCH:-$(date +%s)}" +%Y%m)"
iso_publisher="Newton OS <https://github.com/talha/newton-os>"
iso_application="Newton OS Live"
iso_version="$(date --date="@${SOURCE_DATE_EPOCH:-$(date +%s)}" +%Y.%m.%d)"
install_dir="arch"
buildmodes=('iso')
bootmodes=('bios.syslinux'
           'uefi.systemd-boot')
pacman_conf="pacman.conf"
airootfs_image_type="squashfs"
airootfs_image_tool_options=('-comp' 'xz' '-Xbcj' 'x86' '-b' '1M' '-Xdict-size' '1M')
bootstrap_tarball_compression=('zstd' '-c' '-T0' '--auto-threads=logical' '--long' '-19')
file_permissions=(
  # mkarchiso copies airootfs with --no-preserve=mode, so anything that has to
  # be executable on the booted system must be listed here. Without this the
  # venv's entry points arrive as 0644 and ai-shell falls back to bash.
  ["/opt/newton-os/venv/bin/"]="0:0:755"
  ["/etc/shadow"]="0:0:400"
  ["/etc/sudoers.d/ai"]="0:0:440"
  ["/root"]="0:0:750"
  ["/root/.automated_script.sh"]="0:0:755"
  ["/root/.gnupg"]="0:0:700"
  ["/usr/local/bin/ai-shell"]="0:0:755"
  ["/usr/local/bin/newton-os-netsetup"]="0:0:755"
  ["/usr/local/bin/choose-mirror"]="0:0:755"
  ["/usr/local/bin/livecd-sound"]="0:0:755"
)
