"""Explicit storage selection and destructive replacement-drive preparation in RAM."""
import base64
import json
import os
from pathlib import Path
import re
import secrets
import stat

SYS=Path('/sys/class/block')
MIN_SECTORS=64*1024**3//512


def parent(partition):
    if not re.fullmatch('/dev/sd[a-z]1',str(partition)): raise ValueError('Unsupported installer USB partition')
    return str(partition)[:-1]


def disk_info(name):
    if not re.fullmatch('sd[a-z]',name): raise ValueError('Unsupported storage device')
    node=SYS/name; device=Path('/dev')/name
    if not device.is_block_device(): raise ValueError('Storage is not a block device')
    physical=str((node/'device').resolve())
    transport='usb' if '/usb' in physical else 'sata' if '/ata' in physical else None
    if transport is None: raise ValueError('Unsupported storage transport')
    def optional(relative):
        path=node/relative
        return ''.join(path.read_text().split()) if path.is_file() else ''
    sectors=int((node/'size').read_text())
    if sectors<MIN_SECTORS: raise ValueError('Storage must be at least 64 GiB')
    if (node/'ro').read_text().strip()!='0': raise ValueError('Storage is read-only')
    if (node/'queue/logical_block_size').read_text().strip()!='512': raise ValueError('Only 512-byte logical sectors are supported')
    model=optional('device/model')
    if not model: raise ValueError('Missing storage model identity')
    return dict(device=str(device),model=model,serial=optional('device/serial'),wwid=optional('device/wwid'),
                transport=transport,sectors=sectors,dev_id=(node/'dev').read_text().strip())


def unused(info):
    name=Path(info['device']).name; nodes=[SYS/name]+list((SYS/name).glob(name+'*'))
    ids={n.joinpath('dev').read_text().strip() for n in nodes if (n/'dev').is_file()}
    for row in Path('/proc/self/mountinfo').read_text().splitlines():
        fields=row.split()
        if len(fields)>2 and fields[2] in ids: raise ValueError('Selected storage or a partition is mounted')
    for row in Path('/proc/swaps').read_text().splitlines()[1:]:
        path=Path(row.split()[0])
        if path.exists() and stat.S_ISBLK(path.stat().st_mode):
            value=path.stat().st_rdev
            if f'{os.major(value)}:{os.minor(value)}' in ids: raise ValueError('Selected storage is used for swap')
    if any(any((n/'holders').iterdir()) for n in nodes if (n/'holders').is_dir()):
        raise ValueError('Selected storage has active device holders')


def discover(usbdev):
    excluded=parent(usbdev); found=[]
    for node in sorted(SYS.glob('sd[a-z]')):
        if '/dev/'+node.name==excluded: continue
        try:
            info=disk_info(node.name);unused(info)
            part=Path(info['device']+'1');header=b''
            if part.is_block_device():
                with part.open('rb',buffering=0) as stream: header=stream.read(64)
            info['xfs']=header[:4]==b'XFSB';info['uuid']=header[32:48].hex() if info['xfs'] else '';found.append(info)
        except (OSError,ValueError): continue
    return found


def receive(usbdev,event,stdin):
    candidates=discover(usbdev)
    if not candidates: raise OSError('No eligible SATA/USB storage drive detected; connect a separate drive of at least 64 GiB')
    request=secrets.token_hex(16)
    event('need-storage',protocol_version=1,request_id=request,disks=candidates,can_initialize=False,
          message='Choose the SATA or external USB drive for Phoenix applications, settings and recordings. The installer USB is excluded.')
    line=stdin.readline(16384)
    if not line.startswith('PHOENIX_STORAGE '): raise ValueError('Expected explicit storage selection; use the updated PC app')
    choice=json.loads(base64.b64decode(line[16:].strip(),validate=True))
    if choice.get('request_id')==request and choice.get('cancel') is True:raise ValueError('Storage selection cancelled; return to Ready to install when you want to continue')
    if choice.get('request_id')!=request or not isinstance(choice.get('initialize'),bool): raise ValueError('Invalid storage approval')
    selected=next((v for v in candidates if v['device']==choice.get('device')),None)
    if selected is None: raise ValueError('Storage selection was not offered')
    if choice['initialize']:raise ValueError('Drive formatting is not supported by this installer; prepare the drive separately')
    if not selected['xfs']:raise ValueError('Prepare this drive separately with an XFS first partition compatible with the DVR Linux 4.1 kernel, then return to Ready to install')
    recheck(selected,usbdev)
    return selected,False


def recheck(info,usbdev,filesystem=True):
    if info['device']==parent(usbdev): raise ValueError('The installer USB cannot be used as Phoenix storage')
    current=disk_info(Path(info['device']).name)
    if current!={k:v for k,v in info.items() if k not in ('xfs','uuid')}: raise ValueError('Selected storage identity changed')
    unused(info)
    if filesystem and info.get('uuid'):
        with Path(info['device']+'1').open('rb',buffering=0) as stream:header=stream.read(64)
        if header[:4]!=b'XFSB' or header[32:48].hex()!=info['uuid']:raise ValueError('Selected storage filesystem identity changed')
