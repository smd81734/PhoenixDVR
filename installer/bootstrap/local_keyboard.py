"""Physical Linux evdev keyboard for the RAM HDMI console, independent of Chromium."""
import os
from pathlib import Path
import select
import stat
import struct
import threading
import time

EVENT=struct.Struct('@llHHi')
LETTERS=dict(zip((16,17,18,19,20,21,22,23,24,25,30,31,32,33,34,35,36,37,38,44,45,46,47,48,49,50),'qwertyuiopasdfghjklzxcvbnm'))
PAIRS={**dict(zip(range(2,12),zip('1234567890','!@#$%^&*()'))),12:('-','_'),13:('=','+'),26:('[','{'),27:(']','}'),39:(';',':'),40:("'",'"'),41:('`','~'),43:('\\','|'),51:(',','<'),52:('.','>'),53:('/','?'),57:(' ',' ')}
SPECIAL={1:b'\x1b',14:b'\x7f',15:b'\t',28:b'\n',96:b'\n',102:b'\x1b[H',103:b'\x1b[A',104:b'\x1b[5~',105:b'\x1b[D',106:b'\x1b[C',107:b'\x1b[F',108:b'\x1b[B',109:b'\x1b[6~',110:b'\x1b[2~',111:b'\x1b[3~'}


class KeyState:
    def __init__(self):self.held=set();self.caps=False
    def key(self,code,value):
        if value==0:self.held.discard(code);return None
        if value not in (1,2):return None
        self.held.add(code)
        if code==58:
            if value==1:self.caps=not self.caps
            return None
        # Holding a function key must not confirm root access via autorepeat.
        if code in (60,61):return ('open' if code==60 else 'close') if value==1 else None
        shift=bool(self.held & {42,54});ctrl=bool(self.held & {29,97})
        if code in LETTERS:
            text=LETTERS[code]
            if ctrl:return bytes([ord(text)&31])
            return (text.upper() if shift!=self.caps else text).encode()
        if code in PAIRS:
            text=PAIRS[code][int(shift)]
            if ctrl and text==' ':return b'\0'
            if ctrl and text in '@[\\]^_?':return bytes([127 if text=='?' else ord(text)&31])
            return text.encode()
        return SPECIAL.get(code)


def keyboard_bits(bits):
    # Exclude IR receivers, power buttons, mice and storage devices.
    return all(bits[code//8] & (1<<(code%8)) for code in (16,30,44,28,57,60,61))


class Keyboard:
    def __init__(self,terminal,root=Path('/dev/input')):
        self.terminal=terminal;self.root=root;self.devices={};self.stop=threading.Event();self.thread=None
        self.count=0;self.activity=0;self.error='';self.last_input=0
    def status(self):
        if self.error:return self.error
        if not self.count:return 'Keyboard: no usable Linux keyboard event device detected'
        activity=('; last input '+str(int(time.monotonic()-self.last_input))+'s ago') if self.last_input else '; waiting for a key'
        return 'Keyboard: '+str(self.count)+' detected (Linux input)'+activity
    def scan(self):
        import fcntl
        paths=set(self.root.glob('event*'))
        for path in list(self.devices):
            if path not in paths:self.remove(path)
        for path in sorted(paths):
            if path in self.devices:continue
            fd=None
            try:
                if not stat.S_ISCHR(path.stat().st_mode):continue
                fd=os.open(path,os.O_RDONLY|os.O_NONBLOCK|os.O_CLOEXEC)
                bits=bytearray(96)
                fcntl.ioctl(fd,(2<<30)|(len(bits)<<16)|(ord('E')<<8)|0x21,bits,True)
                if not keyboard_bits(bits):os.close(fd);continue
                # Exclusive ownership prevents duplicate input if the browser
                # also happens to understand this keyboard. Closing releases it.
                fcntl.ioctl(fd,0x40044590,1) # EVIOCGRAB
                state=KeyState();leds=bytearray(8)
                try:
                    fcntl.ioctl(fd,(2<<30)|(len(leds)<<16)|(ord('E')<<8)|0x19,leds,True)
                    state.caps=bool(leds[0]&2)
                except OSError:pass
                self.devices[path]=(fd,state,b'');self.count=len(self.devices)
            except OSError:
                if fd is not None:os.close(fd)
    def remove(self,path):
        fd,_,_=self.devices.pop(path);os.close(fd);self.count=len(self.devices)
    def handle(self,state,code,value):
        if value in (1,2):self.activity+=1;self.last_input=time.monotonic()
        action=state.key(code,value)
        if action=='open':self.terminal.open_view()
        elif action=='close':self.terminal.close_view()
        elif isinstance(action,bytes) and self.terminal.active:self.terminal.send(action)
    def run(self):
        next_scan=0
        try:
            while not self.stop.is_set():
                if time.monotonic()>=next_scan:self.scan();next_scan=time.monotonic()+1
                by_fd={row[0]:path for path,row in self.devices.items()}
                if not by_fd:self.stop.wait(.2);continue
                ready,_,_=select.select(list(by_fd),[],[],.2)
                for fd in ready:
                    path=by_fd[fd];_,state,pending=self.devices[path]
                    try:
                        data=os.read(fd,EVENT.size*64)
                        if not data:self.remove(path);continue
                        pending+=data
                        while len(pending)>=EVENT.size:
                            _,_,kind,code,value=EVENT.unpack(pending[:EVENT.size]);pending=pending[EVENT.size:]
                            if kind==1:self.handle(state,code,value)
                            elif kind==0 and code==3:
                                # SYN_DROPPED: discard modifier state until the
                                # next rescan instead of leaving Ctrl held down.
                                self.remove(path);break
                        if path in self.devices:self.devices[path]=(fd,state,pending)
                    except BlockingIOError:pass
                    except OSError:
                        if path in self.devices:self.remove(path)
        except Exception as error:self.error='Keyboard input unavailable: '+type(error).__name__
        finally:
            for path in list(self.devices):self.remove(path)
    def start(self):
        self.thread=threading.Thread(target=self.run,daemon=True);self.thread.start()
    def close(self):
        self.stop.set()
        if self.thread is not None:self.thread.join(3)
