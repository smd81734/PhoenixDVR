import base64
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'bootstrap'))
import storage


class StorageTests(unittest.TestCase):
 def disk(self):
  return dict(device='/dev/sdb',model='ExternalDisk',serial='stable-id',wwid='',transport='usb',sectors=storage.MIN_SECTORS,dev_id='8:16',xfs=True)
 def reply(self,**changes):
  value=dict(request_id='a'*32,device='/dev/sdb',initialize=False);value.update(changes)
  return io.StringIO('PHOENIX_STORAGE '+base64.b64encode(json.dumps(value).encode()).decode()+'\n')
 def receive(self,stream):
  with patch.object(storage,'discover',return_value=[self.disk()]),patch.object(storage.secrets,'token_hex',return_value='a'*32),patch.object(storage,'recheck'):
   return storage.receive('/dev/sda1',lambda *a,**k:None,stream)
 def test_selected_external_disk_requires_no_internal_sata(self):
  disk,erase=self.receive(self.reply());self.assertEqual(disk['device'],'/dev/sdb');self.assertFalse(erase)
 def test_prepared_disk_without_serial_is_usable_and_formatting_is_never_advertised(self):
  disk=self.disk();disk['serial']='';events=[]
  with patch.object(storage,'discover',return_value=[disk]),patch.object(storage.secrets,'token_hex',return_value='a'*32),patch.object(storage,'recheck'):
   selected,erase=storage.receive('/dev/sda1',lambda *a,**k:events.append(k),self.reply())
  self.assertEqual(selected,disk);self.assertFalse(erase);self.assertFalse(events[0]['can_initialize'])
 def test_erase_is_refused_even_with_exact_disk_confirmation(self):
  for value in ('','ERASE /dev/sda','erase /dev/sdb'):
   with self.assertRaisesRegex(ValueError,'not supported'):self.receive(self.reply(initialize=True,erase_confirmation=value))
  with self.assertRaisesRegex(ValueError,'not supported'):self.receive(self.reply(initialize=True,erase_confirmation='ERASE /dev/sdb'))
 def test_stale_or_unoffered_approval_rejected(self):
  for value in ({'request_id':'b'*32},{'device':'/dev/sdc'},{'initialize':'true'}):
   with self.assertRaises(ValueError):self.receive(self.reply(**value))
 def test_blank_drive_is_not_implicitly_formatted(self):
  disk=self.disk();disk['xfs']=False
  with patch.object(storage,'discover',return_value=[disk]),patch.object(storage.secrets,'token_hex',return_value='a'*32),patch.object(storage,'recheck'):
   with self.assertRaisesRegex(ValueError,'Prepare this drive separately'):storage.receive('/dev/sda1',lambda *a,**k:None,self.reply())
 def test_installer_usb_never_offered_even_when_it_is_sda(self):
  with patch.object(storage.SYS.__class__,'glob',return_value=[Path('/sys/class/block/sda'),Path('/sys/class/block/sdb')]),patch.object(storage,'disk_info',side_effect=lambda n:dict(self.disk(),device='/dev/'+n)),patch.object(storage,'unused'),patch.object(Path,'is_block_device',return_value=False):
   self.assertEqual([d['device'] for d in storage.discover('/dev/sda1')],['/dev/sdb'])
 def test_usb_exclusion_is_rechecked_before_writes(self):
  with patch.object(storage,'disk_info') as probe:
   with self.assertRaisesRegex(ValueError,'installer USB'):storage.recheck(self.disk(),'/dev/sdb1')
   probe.assert_not_called()
 def test_hot_swapped_serial_is_rejected(self):
  disk=self.disk();actual={k:v for k,v in disk.items() if k!='xfs'};actual['serial']='other'
  with patch.object(storage,'disk_info',return_value=actual),patch.object(storage,'unused') as unused:
   with self.assertRaisesRegex(ValueError,'identity changed'):storage.recheck(disk,'/dev/sda1')
   unused.assert_not_called()


class SharedStorageTests(unittest.TestCase):
 def setUp(self):
  path=ROOT.parent/'dvr/source/boot/rootfs/usr/local/lib/phoenix_storage.py'
  if not path.is_file():path=ROOT/'runtime/project/source/boot/rootfs/usr/local/lib/phoenix_storage.py'
  spec=importlib.util.spec_from_file_location('shared_storage',path);self.rules=importlib.util.module_from_spec(spec);spec.loader.exec_module(self.rules)
 def test_xfs_uuid_is_read_without_mounting(self):
  with tempfile.TemporaryDirectory() as d:
   path=Path(d)/'partition';header=bytearray(64);header[:4]=b'XFSB';header[32:48]=bytes(range(16));path.write_bytes(header)
   self.assertEqual(self.rules.xfs_uuid(path),bytes(range(16)).hex())
   path.write_bytes(b'other filesystem')
   with self.assertRaisesRegex(ValueError,'XFS'):self.rules.xfs_uuid(path)
 def test_same_geometry_different_uuid_or_transport_is_rejected(self):
  actual=dict(model='D',sectors=100,partition=90,uuid='a'*32,serial='S',transport='usb')
  expected=dict(DISK_MODEL='D',DISK_SECTORS='100',PART_SECTORS='90',DISK_UUID='a'*32,DISK_SERIAL='S',DISK_TRANSPORT='usb')
  self.rules.verify(actual,expected)
  for field in ('uuid','serial','transport'):
   with self.assertRaisesRegex(ValueError,field):self.rules.verify(dict(actual,**{field:'different'}),expected)
 def test_legacy_policy_never_silently_adopts_external_storage(self):
  actual=dict(device='/dev/sdb1',model='D',sectors=100,partition=90)
  with self.assertRaisesRegex(ValueError,'Legacy'):self.rules.verify(actual,{'DISK_MODEL':'D'})
