# Sourced in stock BusyBox or Alpine. Never choose by enumeration order.
resolve_storage() {
 PHOENIX_DEV=
 PHOENIX_NAME=
 if [ -z "${DISK_TOKEN:-}" ]; then
  PHOENIX_DEV=/dev/sda1; PHOENIX_NAME=sda
  [ "$("$BB" cat /sys/class/block/sda/device/model | "$BB" tr -d ' \n')" = "$DISK_MODEL" ] || return 1
  [ "$("$BB" cat /sys/class/block/sda/size)" = "$DISK_SECTORS" ] || return 1
  [ "$("$BB" cat /sys/class/block/sda1/size)" = "$PART_SECTORS" ] || return 1
  return 0
 fi
 "$BB" mkdir -p /mnt/phoenix-storage-probe || return 1
 for node in /sys/class/block/sd[a-z]; do
  [ -d "$node" ] || continue
  name=${node##*/}
  [ -b "/dev/${name}1" ] || continue
  [ "$("$BB" cat "$node/device/model" | "$BB" tr -d ' \n')" = "$DISK_MODEL" ] || continue
  [ "$("$BB" cat "$node/size")" = "$DISK_SECTORS" ] || continue
  [ "$("$BB" cat "/sys/class/block/${name}1/size")" = "$PART_SECTORS" ] || continue
  if [ -n "${DISK_SERIAL:-}" ]; then
   [ "$("$BB" cat "$node/device/serial" | "$BB" tr -d ' \n')" = "$DISK_SERIAL" ] || continue
  fi
  "$BB" mount -t xfs -o ro,norecovery "/dev/${name}1" /mnt/phoenix-storage-probe 2>/dev/null || continue
  token=$("$BB" cat /mnt/phoenix-storage-probe/alpine-system/storage-token.txt 2>/dev/null)
  "$BB" umount /mnt/phoenix-storage-probe || return 1
  [ "$token" = "$DISK_TOKEN" ] || continue
  [ -z "$PHOENIX_DEV" ] || return 1
  PHOENIX_DEV=/dev/${name}1; PHOENIX_NAME=$name
 done
 [ -n "$PHOENIX_DEV" ]
}
