import importlib.util
from pathlib import Path
import sys
import os
import time
import stat
import unittest
from unittest.mock import Mock,patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'bootstrap'))
import local_keyboard as kb
import setup_display


class KeyboardTests(unittest.TestCase):
 def test_physical_f2_requires_two_distinct_presses_and_f3_returns_to_status(self):
  terminal=setup_display.Terminal(False);reader=kb.Keyboard(terminal);state=kb.KeyState()
  with patch.object(terminal,'send') as send:
   reader.handle(state,30,1);send.assert_not_called()
   reader.handle(state,60,1);self.assertTrue(terminal.confirm_pending);self.assertFalse(terminal.active);send.assert_not_called()
   reader.handle(state,60,2);send.assert_not_called()
   reader.handle(state,60,0);reader.handle(state,60,1)
   self.assertTrue(terminal.enabled and terminal.active);send.assert_called_once_with(b'\n')
   reader.handle(state,30,0);reader.handle(state,30,1);self.assertEqual(send.call_args.args,(b'a',))
   reader.handle(state,61,1);self.assertFalse(terminal.active or terminal.confirm_pending)
   send.reset_mock();reader.handle(state,30,1);send.assert_not_called()
  self.assertIn('last input',reader.status() if reader.count else self.activity_status(reader))
 def activity_status(self,reader):reader.count=1;return reader.status()
 def test_f3_cancels_without_ever_enabling_root_shell(self):
  terminal=setup_display.Terminal(False);reader=kb.Keyboard(terminal);state=kb.KeyState()
  with patch.object(terminal,'send') as send:
   reader.handle(state,60,1);reader.handle(state,61,1)
   self.assertFalse(terminal.enabled or terminal.confirm_pending);send.assert_not_called()
 def test_modifiers_punctuation_and_real_terminal_control_bytes(self):
  state=kb.KeyState();self.assertEqual(state.key(30,1),b'a');state.key(42,1);self.assertEqual(state.key(30,2),b'A')
  self.assertEqual(state.key(2,1),b'!');state.key(42,0);state.key(58,1);self.assertEqual(state.key(30,1),b'A')
  state.key(29,1);self.assertEqual(state.key(46,1),b'\x03');self.assertEqual(state.key(57,1),b'\0');state.key(29,0)
  self.assertEqual(state.key(28,1),b'\n');self.assertEqual(state.key(14,1),b'\x7f');self.assertEqual(state.key(103,1),b'\x1b[A')
  self.assertIsNone(state.key(30,0))
 def test_ir_and_mouse_are_excluded_from_keyboard_grab(self):
  bits=bytearray(96);self.assertFalse(kb.keyboard_bits(bits))
  for key in (16,30,44,28,57,60,61):bits[key//8]|=1<<(key%8)
  self.assertTrue(kb.keyboard_bits(bits))
 def test_kernel_event_abi_retains_signed_value_and_native_word_size(self):
  event=kb.EVENT.pack(1,2,1,60,1);self.assertEqual(kb.EVENT.unpack(event),(1,2,1,60,1))
  self.assertIn(kb.EVENT.size,(16,24))
 @unittest.skipUnless(sys.platform=='linux','Linux evdev ioctl')
 def test_scan_grabs_only_identified_keyboard_and_releases_on_unplug(self):
  import fcntl
  path=Mock();path.stat.return_value.st_mode=stat.S_IFCHR;root=Mock();root.glob.return_value=[path];reader=kb.Keyboard(Mock(),root)
  def ioctl(fd,request,*args):
   if request&255==0x21:
    for key in (16,30,44,28,57,60,61):args[0][key//8]|=1<<(key%8)
  with patch.object(kb.os,'open',return_value=101),patch.object(kb.os,'close') as close,patch.object(fcntl,'ioctl',side_effect=ioctl) as io:
   reader.scan();self.assertEqual(reader.count,1);self.assertIn(unittest.mock.call(101,0x40044590,1),io.call_args_list)
   root.glob.return_value=[];reader.scan();self.assertEqual(reader.count,0);close.assert_called_once_with(101)
 def test_missing_keyboard_is_visible_without_stopping_setup(self):
  reader=kb.Keyboard(Mock());self.assertIn('no usable Linux keyboard',reader.status())
  reader.error='Keyboard input unavailable: OSError';self.assertEqual(reader.status(),reader.error)
 @unittest.skipUnless(sys.platform=='linux','Linux evdev and PTY integration')
 def test_native_event_reader_drives_real_shell_without_browser_input(self):
  terminal=setup_display.Terminal(False);reader=kb.Keyboard(terminal);read_fd,write_fd=os.pipe()
  os.set_blocking(read_fd,False);device=Path('fixture-keyboard');reader.devices[device]=(read_fd,kb.KeyState(),b'');reader.count=1
  def emit(code,value=1):os.write(write_fd,kb.EVENT.pack(0,0,1,code,value))
  def wait(predicate):
   deadline=time.monotonic()+3
   while not predicate() and time.monotonic()<deadline:time.sleep(.01)
   self.assertTrue(predicate(),repr(terminal.output)+'; '+reader.error)
  try:
   with patch.object(reader,'scan'):
    reader.start();emit(60);wait(lambda:terminal.confirm_pending);self.assertIsNone(terminal.child)
    emit(60,2);self.assertIsNone(terminal.child);emit(60,0);emit(60);wait(lambda:terminal.child is not None)
    # Type a real shell command using event packets, with output different from
    # the echoed command so the assertion proves execution, not just input echo.
    reverse={letter:code for code,letter in kb.LETTERS.items()}
    for char in 'echo abc':emit(57 if char==' ' else reverse[char]);emit(57 if char==' ' else reverse[char],0)
    emit(28);wait(lambda:terminal.output.count('abc\r\n')>=2)
    emit(61);wait(lambda:not terminal.active);self.assertIsNone(terminal.child.poll())
  finally:reader.close();terminal.close();os.close(write_fd)


if __name__=='__main__':unittest.main()
