"""Optional RAM-only HDMI setup status and a physically enabled local PTY."""
import argparse
import base64
import hashlib
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import threading
import time

BASE=Path('/var/lib/phoenix/display')
STATUS=Path('/run/phoenix-setup-status.json')
PORT=19982


def report(kind,message):
    if kind not in ('progress','need-policy','need-storage','need-config','need-retry','config-accepted','complete','failed','stopped'): return
    STATUS.parent.mkdir(parents=True,exist_ok=True)
    temporary=STATUS.with_suffix('.new')
    labels={'progress':'Setting up Phoenix','need-policy':'Checking firmware','need-storage':'Choose storage on the PC',
            'need-config':'Waiting for setup details','need-retry':'Setup paused','config-accepted':'Setup details received',
            'complete':'Setup complete','failed':'Setup paused','stopped':'Setup stopped by request'}
    temporary.write_text(json.dumps({'phase':labels[kind],'message':str(message)[:1200]}),encoding='utf-8')
    temporary.replace(STATUS)


def start(package,rows,found,ignore_shas):
    if Path('/run/phoenix-disable-setup-hdmi').exists(): return
    import harvest
    if BASE.exists(): return
    # Verified target dependencies only; never use files from the chosen HDD.
    selected=[(digest,name) for digest,name in rows if name.startswith('runtime/')]
    size=sum(Path(found[d]).stat().st_size for d,n in selected)
    if size+32*1024**2>shutil.disk_usage('/var/lib/phoenix').free:
        raise OSError('Not enough RAM filesystem space for optional setup display')
    harvest.copy(selected,found,BASE)
    runtime=BASE/'runtime'
    (runtime/'runtime-id.txt').write_text('NEXUS_RUNTIME_V1\n')
    module=next(found[d] for d,n in rows if n=='modules/nexus.ko')
    shutil.copyfile(module,BASE/'nexus.ko')
    if harvest.sha(BASE/'nexus.ko')!=harvest.sha(module): raise ValueError('Display module copy differs')
    for name in ('tmp','proc','dev','dev/shm','dev/input','opt/chromium/html-menu','opt/chromium/share/fonts'):
        (runtime/name).mkdir(parents=True,exist_ok=True)
    for name in ('null','zero','random','urandom'):
        target=runtime/'dev'/name
        if not target.exists():
            meta=(Path('/dev')/name).stat();os.mknod(target,meta.st_mode,meta.st_rdev)
    for digest,name in rows:
        if name.startswith('fonts/'):
            destination=runtime/'opt/chromium/share/fonts'/Path(name).name
            shutil.copyfile(found[digest],destination)
            if harvest.sha(destination)!=digest: raise ValueError('Display font copy differs')
    source=package/'project/source/boot/rootfs/usr/local/sbin/nexus-display-start'
    shutil.copyfile(source,BASE/'display-start')
    Path('/etc/phoenix').mkdir(parents=True,exist_ok=True)
    Path('/etc/phoenix/firmware-policy').write_text('RELAXED_VENDOR_HASHES_V1\n' if ignore_shas else 'STRICT_VENDOR_HASHES_V1\n')
    log=(BASE/'setup-hdmi.log').open('ab')
    try:
        subprocess.Popen([sys.executable,'-I','-u',str(Path(__file__).resolve()),'--worker'],
                         stdin=subprocess.DEVNULL,stdout=log,stderr=log,start_new_session=True)
    finally: log.close()


class Terminal:
    def __init__(self,enabled):
        self.enabled=enabled;self.active=False;self.confirm_pending=False
        self.fd=None;self.child=None;self.output='';self.lock=threading.Lock();self.input_lock=threading.RLock()
    def open_view(self):
        with self.input_lock:
            if not self.enabled and not self.confirm_pending:self.confirm_pending=True;return
            self.enabled=True;self.confirm_pending=False;self.active=True;self.send(b'\n')
    def close_view(self):
        with self.input_lock:self.active=False;self.confirm_pending=False
    def enable(self):
        self.enabled=True
    def send(self,data):
        with self.input_lock:self.write(data)
    def write(self,data):
        if not self.enabled: raise ValueError('Local terminal was not enabled at boot')
        if len(data)>4096: raise ValueError('Terminal input too long')
        if self.fd is None:
            import pty
            self.fd,slave=pty.openpty()
            command=[sys.executable,'-I','-c',"import fcntl,termios,os; fcntl.ioctl(0,termios.TIOCSCTTY,0); os.execv('/bin/sh',['/bin/sh','-i'])"]
            self.child=subprocess.Popen(command,stdin=slave,stdout=slave,stderr=slave,
                start_new_session=True,env=dict(os.environ,TERM='dumb',HOME='/root',PS1='phoenix-setup# '))
            os.close(slave)
            threading.Thread(target=self.read,daemon=True).start()
        os.write(self.fd,data)
    def read(self):
        while True:
            try: data=os.read(self.fd,4096)
            except OSError: return
            if not data:return
            with self.lock:self.output=(self.output+data.decode('utf-8','replace'))[-24000:]
    def close(self):
        if self.child is not None:
            try:os.killpg(self.child.pid,15)
            except ProcessLookupError:pass
            try:self.child.wait(timeout=2)
            except subprocess.TimeoutExpired:os.killpg(self.child.pid,9);self.child.wait(timeout=2)
        if self.fd is not None:os.close(self.fd)


PAGE='''<!doctype html><meta charset="utf-8"><title>Phoenix setup</title>
<style>body{background:#15202b;color:#eef3fa;font:25px sans-serif;margin:48px}h1{color:#ffb770}pre{white-space:pre-wrap;font:20px monospace;max-height:380px;overflow:auto}button{font:22px sans-serif;padding:10px}#message{min-height:110px}small{color:#bcc9d8}#terminal{position:fixed;right:24px;bottom:24px;z-index:2}#close-terminal{position:fixed;left:24px;bottom:24px;z-index:2}#output{position:fixed;left:32px;right:32px;top:120px;bottom:100px;max-height:none;margin:0;padding:16px;background:#101820;z-index:1}</style>
<h1>Phoenix setup · temporary Alpine</h1><div id="phase">Starting</div><p id="message">Waiting for setup status…</p>
<pre id="addresses">Waiting for an IP address</pre><small id="keyboard">Keyboard detection starting</small><br><small>Keep the DVR switched on. Continue setup on the PC. HDMI is optional.</small>
<p><button id="terminal">Enable local terminal (F2)</button><button id="close-terminal" hidden>Show setup status (F3)</button></p><div id="terminal-confirm" hidden style="position:fixed;left:32px;right:32px;bottom:100px;padding:20px;background:#402b16;z-index:3">The local root shell has full access to this DVR and connected drives. Press F2 again to enable it, or F3 to cancel.</div><pre id="output" hidden></pre>
<script>
var token='TOKEN',active=false,enabled=false,confirmPending=false,queue=[],sending=false;
function pump(){
 if(sending||!queue.length)return;sending=true;
 var job=queue.shift(),s=job.body;
 while(job.path==='/input'&&queue.length&&queue[0].path==='/input'&&s.length+queue[0].body.length<=4096)s+=queue.shift().body;
 var x=new XMLHttpRequest();x.open('POST',job.path);x.setRequestHeader('X-Phoenix-Token',token);
 x.onload=function(){sending=false;pump();poll()};x.onerror=function(){sending=false;pump()};x.send(s);
}
function send(s,path){queue.push({body:s,path:path||'/input'});pump()}
function applyStatus(s){
 document.getElementById('phase').textContent=s.phase;
 document.getElementById('message').textContent=s.message;
 document.getElementById('addresses').textContent=s.addresses;
 document.getElementById('keyboard').textContent=s.keyboard;
 enabled=s.terminal;active=s.active;confirmPending=s.confirm_pending;
 document.getElementById('terminal').textContent=confirmPending?'Confirm root terminal (F2)':enabled?'Open local terminal (F2)':'Enable local terminal (F2)';
 document.getElementById('terminal-confirm').hidden=!confirmPending;
 var p=document.getElementById('output');p.hidden=!active;p.textContent=s.output;p.scrollTop=p.scrollHeight;
 document.getElementById('close-terminal').hidden=!(active||confirmPending);
}
function poll(){var x=new XMLHttpRequest();x.open('GET','/status');x.onload=function(){if(x.status===200)applyStatus(JSON.parse(x.responseText))};x.send()}
function openTerminal(){send('','/open-terminal')}
function closeTerminal(){send('','/close-terminal')}
document.getElementById('terminal').onclick=openTerminal;
document.getElementById('close-terminal').onclick=closeTerminal;
function keyName(e){
 if(e.key&&e.key!=='Unidentified')return e.key;
 var c=e.which||e.keyCode,n={8:'Backspace',9:'Tab',13:'Enter',27:'Escape',37:'ArrowLeft',38:'ArrowUp',39:'ArrowRight',40:'ArrowDown',113:'F2',114:'F3'};
 if(n[c])return n[c];if(c>=65&&c<=90)return String.fromCharCode(c+(e.shiftKey?0:32));
 if(c>=48&&c<=57)return e.shiftKey?')!@#$%^&*('[c-48]:String.fromCharCode(c);
 var p={32:'  ',186:';:',187:'=+',188:',<',189:'-_',190:'.>',191:'/?',192:'`~',219:'[{',220:'\\\\|',221:']}',222:'\\'"'};
 return p[c]?p[c][e.shiftKey?1:0]:'';
}
// Physical evdev keyboards are grabbed outside Chromium. This remains a
// fallback for browser-supported keyboards and for clicking with a mouse.
document.onkeydown=function(e){
 var k=keyName(e);if(k==='F2'){e.preventDefault();openTerminal();return}
 if(k==='F3'){e.preventDefault();closeTerminal();return}if(!active)return;
 if(e.ctrlKey&&k.length===1){send(String.fromCharCode(k.toUpperCase().charCodeAt(0)&31));e.preventDefault();return}
 var keys={Enter:'\\n',Backspace:'\\x7f',Tab:'\\t',Escape:'\\x1b',ArrowUp:'\\x1b[A',ArrowDown:'\\x1b[B',ArrowRight:'\\x1b[C',ArrowLeft:'\\x1b[D'};
 if(keys[k]||k.length===1){send(keys[k]||k);e.preventDefault()}
};setInterval(poll,500);poll();
</script>'''


def handler(terminal,token,keyboard=None):
    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup();self.connection.settimeout(3)
        def log_message(self,*args):pass
        def reply(self,code,data,kind='application/json'):
            self.send_response(code);self.send_header('Content-Type',kind);self.send_header('Cache-Control','no-store');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
        def do_GET(self):
            # Reject browser requests using a foreign Host (DNS rebinding).
            if self.headers.get('Host')!=f'127.0.0.1:{PORT}':self.reply(403,b'{}');return
            if self.path=='/':self.reply(200,PAGE.replace('TOKEN',token).encode(),'text/html; charset=utf-8');return
            if self.path!='/status':self.reply(404,b'{}');return
            try:value=json.loads(STATUS.read_text())
            except (OSError,ValueError):value={'phase':'starting','message':'Starting the temporary setup environment'}
            value.update(addresses=addresses(),terminal=terminal.enabled,output=terminal.output,
                         active=terminal.active,confirm_pending=terminal.confirm_pending,
                         keyboard=keyboard.status() if keyboard else 'Keyboard detection starting')
            self.reply(200,json.dumps(value).encode())
        def do_POST(self):
            if self.path not in ('/input','/enable-terminal','/open-terminal','/close-terminal') or self.headers.get('Host')!=f'127.0.0.1:{PORT}' or not secrets.compare_digest(self.headers.get('X-Phoenix-Token',''),token):self.reply(403,b'{}');return
            try:
                length=int(self.headers.get('Content-Length','0'))
                if self.path in ('/open-terminal','/close-terminal'):
                    if length!=0:raise ValueError('View request must have no input')
                    if self.path=='/open-terminal':terminal.open_view()
                    else:terminal.close_view()
                    self.reply(200,b'{}');return
                if self.path=='/enable-terminal':
                    if length!=0:raise ValueError('Enable terminal request must have no input')
                    terminal.enable();self.reply(200,b'{}');return
                if not 0<length<=4096:raise ValueError('Invalid input size')
                terminal.send(self.rfile.read(length));self.reply(200,b'{}')
            except (OSError,ValueError):self.reply(400,b'{}')
    return Handler


def addresses():
    try:
        value=subprocess.run(['ip','-4','-o','addr','show'],check=True,capture_output=True,text=True,timeout=2)
        return '\n'.join(' '.join(row.split()[1:4]) for row in value.stdout.splitlines() if ' lo ' not in row) or 'No IPv4 address yet'
    except (OSError,subprocess.SubprocessError):return 'IP address unavailable'


def worker():
    runtime=BASE/'runtime';terminal=Terminal('phoenix.local_terminal=1' in Path('/proc/cmdline').read_text().split())
    sys.path.insert(0,str(Path(__file__).resolve().parent))
    from local_keyboard import Keyboard
    keyboard=Keyboard(terminal);keyboard.start()
    server=ThreadingHTTPServer(('127.0.0.1',PORT),handler(terminal,secrets.token_hex(32),keyboard))
    threading.Thread(target=server.serve_forever,daemon=True).start()
    mounts=[];browser=None
    try:
        for kind,target in [('proc',runtime/'proc'),('tmpfs',runtime/'dev/shm')]:
            subprocess.run(['mount','-t',kind,'-o','size=16m' if kind=='tmpfs' else 'nosuid,nodev,noexec',kind,str(target)],check=True)
            mounts.append(target)
        # Bind before the display driver/keyboard creates its first input node,
        # including when the terminal has not yet been enabled.
        Path('/dev/input').mkdir(parents=True,exist_ok=True)
        subprocess.run(['mount','-o','bind','/dev/input',str(runtime/'dev/input')],check=True);mounts.append(runtime/'dev/input')
        subprocess.run(['/bin/sh',str(BASE/'display-start')],check=True,timeout=45)
        binaries=list((runtime/'opt/chromium/bin').glob('chrome.*'))
        import re
        binaries=[p for p in binaries if re.fullmatch(r'chrome\.\d+(?:\.\d+)*',p.name)]
        binary=max(binaries,key=lambda p:tuple(int(v) for v in p.name.split('.')[1:]))
        inside='/opt/chromium/html-menu';work=runtime/inside.lstrip('/')
        (work/'fonts.conf').write_text('<fontconfig><dir>/opt/chromium/share/fonts</dir><cachedir>'+inside+'/cache</cachedir></fontconfig>')
        profile=work/'profile/u-phoenix';profile.mkdir(parents=True,exist_ok=True)
        (work/'profile/Local State').write_text(json.dumps({'profile':{'last_used':'u-phoenix','info_cache':{'u-phoenix':{'name':'phoenix'}}}}))
        (profile/'Preferences').write_text(json.dumps({'profile':{'name':'phoenix'}}))
        env=dict(os.environ,B_REFSW_BOXMODE='2',LD_LIBRARY_PATH='/opt/chromium/lib:/lib:/opt/blit/lib:/opt/tuner-libs',
                 LIBV3D_PATH='/opt/chromium/lib/libv3ddriver.so',FONTCONFIG_FILE=inside+'/fonts.conf',HOME=inside,
                 XDG_CONFIG_HOME=inside+'/xdg',WEBKITGL_KEYMAP_FILE_PATH='/opt/chromium/bin/irkeymap/',
                 WEBKITGL_CHROME_MARGIN_X='0',WEBKITGL_CHROME_MARGIN_Y='0')
        browser=subprocess.Popen(['chroot',str(runtime),'/opt/chromium/bin/'+binary.name,'--kiosk','--no-sandbox','--in-process-gpu',
            '--disable-background-networking','--no-first-run','--noerrdialogs','--disable-session-crashed-bubble',
            '--display-size=1280x720','--user-data-dir='+inside+'/profile','--login-profile=phoenix',f'http://127.0.0.1:{PORT}/'],env=env)
        browser.wait()
    finally:
        keyboard.close();terminal.close();server.shutdown();server.server_close()
        if browser is not None and browser.poll() is None:browser.terminate();browser.wait(timeout=5)
        for target in reversed(mounts):subprocess.run(['umount',str(target)],check=False)


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--worker',action='store_true');args=parser.parse_args()
    if args.worker:worker()
