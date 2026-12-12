"""Identify SATA/USB XFS storage independently of Linux enumeration order."""
import re
import shlex
from pathlib import Path

SYS = Path('/sys/class/block')


def xfs_uuid(partition):
    with Path(partition).open('rb', buffering=0) as stream:
        header = stream.read(64)
    if len(header) < 64 or header[:4] != b'XFSB':
        raise ValueError('Storage must have an XFS first partition')
    return header[32:48].hex()


def probe(partition):
    partition = Path(partition)
    if not re.fullmatch(r'sd[a-z]1', partition.name) or not partition.is_block_device():
        raise ValueError('Expected a first partition on a SATA or USB disk')
    name = partition.name[:-1]
    node = SYS/name
    device = str((node/'device').resolve())
    transport = 'usb' if '/usb' in device else 'sata' if '/ata' in device else None
    if transport is None: raise ValueError('Unsupported storage transport')
    model = ''.join((node/'device/model').read_text().split())
    serial_path = node/'device/serial'
    serial = ''.join(serial_path.read_text().split()) if serial_path.is_file() else ''
    if not model: raise ValueError('Storage has no model identity')
    return dict(device=str(partition), model=model, serial=serial, transport=transport,
                sectors=int((node/'size').read_text()),
                partition=int((SYS/partition.name/'size').read_text()), uuid=xfs_uuid(partition))


def mounted(disk, writable=False):
    rows = [r.split() for r in Path('/proc/mounts').read_text().splitlines()]
    rows = [r for r in rows if len(r) >= 4 and r[1] == str(disk)]
    if len(rows) != 1 or rows[0][2] != 'xfs' or (writable and 'rw' not in rows[0][3].split(',')):
        raise ValueError('Expected verified XFS storage mount')
    return probe(rows[0][0])


def policy(path=Path('/etc/phoenix/disk.conf')):
    values = {}
    for line in Path(path).read_text().splitlines():
        if '=' in line:
            name, value = line.split('=', 1)
            words = shlex.split(value)
            values[name] = words[0] if words else ''
    return values


def verify(actual, expected):
    if 'DISK_UUID' not in expected and actual['device']!='/dev/sda1':
        raise ValueError('Legacy storage policy requires sda1')
    pairs = {'model':'DISK_MODEL', 'sectors':'DISK_SECTORS', 'partition':'PART_SECTORS',
             'uuid':'DISK_UUID', 'serial':'DISK_SERIAL', 'transport':'DISK_TRANSPORT'}
    for key, name in pairs.items():
        if name in expected and str(actual[key]) != str(expected[name]):
            raise ValueError('Storage differs from the recorded disk policy: '+key)
    return actual


if __name__ == '__main__':
    values=policy()
    actual=verify(mounted('/mnt/recording-disk'),values)
    if values.get('DISK_TOKEN') and Path('/mnt/recording-disk/alpine-system/storage-token.txt').read_text().strip()!=values['DISK_TOKEN']:
        raise ValueError('Storage installation token differs')
    print(actual['device'])
