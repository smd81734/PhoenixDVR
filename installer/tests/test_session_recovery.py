import base64
import contextlib
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'bootstrap'))
import stage2
import storage


class ReadyRecoveryTests(unittest.TestCase):
 def fixture(self,mounts=''):
  stack=contextlib.ExitStack()
  stack.enter_context(patch.object(Path,'read_text',return_value=mounts))
  stack.enter_context(patch.object(Path,'mkdir'))
  stack.enter_context(patch.object(stage2,'ensure_usb',return_value='/dev/sda1'))
  stack.enter_context(patch.object(stage2,'review_initial_target'))
  stack.enter_context(patch.object(stage2,'check_space',return_value=40*1024**3))
  stack.enter_context(patch.object(stage2,'event'))
  stack.enter_context(patch.object(stage2,'TARGET',None))
  return stack
 def test_missing_serial_returns_ready_then_rescans_without_reboot_or_rehash(self):
  choices=[]
  def choose(*args):
   choices.append(1)
   if len(choices)==1:raise ValueError('Erase requires a stable drive serial or WWID; prepare this drive separately')
   stage2.TARGET={'device':'/dev/sdc1'};return 'prepared external drive'
  with self.fixture(),patch.object(stage2,'select_storage',side_effect=choose),patch.object(stage2,'verify_storage'),patch.object(stage2,'run') as commands,patch.object(stage2,'request_retry') as prompt,patch.object(stage2.harvest,'check') as harvest:
   model,free=stage2.ready_target(Path('verified-package'),'original-manifest')
   self.assertEqual(model,'prepared external drive');self.assertEqual(len(choices),2)
   self.assertEqual(prompt.call_args.args[0],'ready-to-install');self.assertIn('WWID',prompt.call_args.args[1])
   self.assertTrue(prompt.call_args.kwargs['restartable']);harvest.assert_not_called()
   self.assertEqual(commands.call_args.args,('mount','-t','xfs','-o','ro,norecovery','/dev/sdc1',str(stage2.DISK)))
 def test_detached_readonly_mount_is_released_before_probing_replacement(self):
  mount='/dev/sdb1 '+str(stage2.DISK)+' xfs ro,norecovery 0 0\n'
  with self.fixture(mount),patch.object(stage2,'TARGET',{'device':'/dev/sdb1'}),patch.object(stage2,'select_storage',return_value='replacement'),patch.object(stage2,'verify_storage') as verify,patch.object(stage2,'run') as commands:
   # select_storage normally fills TARGET after the old mount has been released.
   def choose(*args):stage2.TARGET={'device':'/dev/sdc1'};return 'replacement'
   with patch.object(stage2,'select_storage',side_effect=choose):stage2.ready_target(Path('package'),'manifest')
   self.assertEqual(commands.call_args_list[0].args,('umount',str(stage2.DISK)))
   verify.assert_called_once()
 def test_ready_resume_rechecks_after_separate_drive_preparation(self):
  from types import SimpleNamespace
  selected=dict(device='/dev/sdb',model='D',serial='',transport='usb',sectors=storage.MIN_SECTORS)
  target=dict(selected,device='/dev/sdb1',uuid='a'*32,partition=storage.MIN_SECTORS-2048)
  rules=SimpleNamespace(probe=lambda *args:dict(target))
  with self.fixture(),patch.object(stage2,'locate_usb',return_value='/dev/sda1'),patch.object(stage2,'module',return_value=rules),patch.object(Path,'exists',return_value=True),patch.object(stage2,'verify_storage'),patch.object(stage2,'run') as commands,patch.object(stage2,'request_retry') as prompt,patch.object(storage,'receive',side_effect=[ValueError('Prepare this drive separately'),(selected,False)]) as choose,patch.object(storage,'recheck') as recheck:
   stage2.ready_target(Path('package'),'manifest')
   prompt.assert_called_once();self.assertEqual(choose.call_count,2);recheck.assert_called_once_with(selected,'/dev/sda1')
   self.assertEqual(commands.call_args_list,[unittest.mock.call('mount','-t','xfs','-o','ro,norecovery','/dev/sdb1',str(stage2.DISK))])
 def test_stop_at_ready_is_not_swallowed_as_another_repair(self):
  with self.fixture(),patch.object(stage2,'select_storage',side_effect=ValueError('no serial')),patch.object(stage2,'request_retry',side_effect=InterruptedError('user stop')) as prompt:
   with self.assertRaises(InterruptedError):stage2.ready_target(Path('package'),'manifest')
   prompt.assert_called_once()
 def test_unknown_write_failure_keeps_session_paused_without_replaying_main(self):
  with patch.object(stage2,'SESSION_PHASE','installation-writes'),patch.object(stage2,'SECRETS',['private-password']),patch.object(stage2,'main',side_effect=ValueError('bad private-password')) as main,patch.object(stage2,'request_retry',side_effect=[None,InterruptedError('stop')]) as prompt,patch.object(stage2,'event') as event:
   stage2.run_session();main.assert_called_once();self.assertEqual(prompt.call_count,2)
   self.assertFalse(prompt.call_args.kwargs['restartable']);self.assertNotIn('private-password',prompt.call_args.args[1])
   self.assertEqual(event.call_args.args[0],'stopped')
 def test_explicit_stop_exits_without_failed_event(self):
  with patch.object(stage2,'main',side_effect=InterruptedError('stop')),patch.object(stage2,'event') as event:
   stage2.run_session();event.assert_called_once();self.assertEqual(event.call_args.args[0],'stopped')
 def test_configuration_cancel_requests_ready_instead_of_disconnecting(self):
  encoded=base64.b64encode(json.dumps({'cancel':True}).encode()).decode()
  with patch.object(stage2,'ETHERNET',True),patch.object(stage2.sys,'stdin',io.StringIO('PHOENIX_CONFIG '+encoded+'\n')),patch.object(stage2,'event'):
   with self.assertRaises(stage2.ReadyRequested):stage2.receive_config('disk',40*1024**3)
