"""Run the early-boot resolver with fake disks and mount commands only."""
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[1]


@unittest.skipIf(os.name=='nt','Run shell resolver integration on Linux')
class ResolverTests(unittest.TestCase):
 def resolve(self,tokens):
  with tempfile.TemporaryDirectory() as directory:
   root=Path(directory);sys=root/'sys';dev=root/'dev';dev.mkdir();mount=root/'mount'
   for name,token in tokens.items():
    node=sys/name;(node/'device').mkdir(parents=True)
    (node/'device/model').write_text('USB Drive');(node/'device/serial').write_text('SERIAL')
    (node/'size').write_text('10000000');(sys/(name+'1')).mkdir();(sys/(name+'1')/'size').write_text('9990000')
    (dev/(name+'1')).write_text(token)
   code=(ROOT/'source/boot/rootfs/etc/phoenix/storage-resolve.sh').read_text()
   code=code.replace('/sys/class/block',str(sys)).replace('/dev/',str(dev)+'/').replace('/mnt/phoenix-storage-probe',str(mount)).replace('[ -b ','[ -f ')
   prefix='''BB=bb
bb() {
 case "$1" in
 mount) mkdir -p "$7/alpine-system"; cat "$6" > "$7/alpine-system/storage-token.txt" ;;
 umount) rm -f "$2/alpine-system/storage-token.txt" ;;
 *) command "$@" ;;
 esac
}
DISK_MODEL=USBDrive
DISK_SERIAL=SERIAL
DISK_SECTORS=10000000
PART_SECTORS=9990000
DISK_TOKEN=chosen
'''
   return subprocess.run(['bash','-c',prefix+code+'\nresolve_storage || exit 42\nprintf "%s" "$PHOENIX_NAME"\n'],capture_output=True,text=True,timeout=5)
 def test_finds_external_storage_after_device_order_changes(self):
  for name in ('sda','sdb','sdc'):
   result=self.resolve({name:'chosen','sdd':'other'})
   self.assertEqual(result.returncode,0,result.stderr);self.assertEqual(result.stdout,name)
 def test_identical_geometry_does_not_select_a_different_installation(self):
  self.assertEqual(self.resolve({'sdb':'other'}).returncode,42)
 def test_cloned_identity_is_ambiguous_and_never_mounted_writable(self):
  self.assertEqual(self.resolve({'sdb':'chosen','sdc':'chosen'}).returncode,42)
