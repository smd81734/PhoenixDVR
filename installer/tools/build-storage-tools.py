"""Build a small offline ARM XFS tool bundle on Linux using signed Alpine APKs."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request


def build(base,expected,output):
    base=Path(base);output=Path(output)
    if hashlib.sha256(base.read_bytes()).hexdigest()!=expected: raise ValueError('Base image checksum differs')
    if output.exists(): raise ValueError('Output exists')
    with tempfile.TemporaryDirectory(prefix='phoenix-storage-tools-') as directory:
        root=Path(directory)/'root';root.mkdir()
        def root_link(member,destination):
            if member.issym() and member.linkname.startswith('/'):
                member=member.replace(linkname=os.path.relpath(member.linkname.lstrip('/'),str(Path(member.name).parent)))
            return tarfile.data_filter(member,destination)
        with tarfile.open(base) as archive:archive.extractall(root,filter=root_link)
        host_archive=Path(directory)/'host.tar.gz'
        host_sha='f8e1cafba9b1b283b5d30d06f9885c8d2bc161ffe9083ade8e2e157813a53407'
        with urllib.request.urlopen('https://dl-cdn.alpinelinux.org/alpine/v3.24/releases/x86_64/alpine-minirootfs-3.24.3-x86_64.tar.gz',timeout=30) as response:host_archive.write_bytes(response.read())
        if hashlib.sha256(host_archive.read_bytes()).hexdigest()!=host_sha:raise ValueError('Native build root checksum differs')
        host=Path(directory)/'host';host.mkdir()
        with tarfile.open(host_archive) as archive:archive.extractall(host,filter=root_link)
        apk=[str(host/'lib/ld-musl-x86_64.so.1'),'--library-path',str(host/'lib')+':'+str(host/'usr/lib'),str(host/'sbin/apk')]
        # APK authenticates packages with the keys in the checksum-pinned base.
        for target,arch in ((root,'armv7'),(host,'x86_64')):
            (target/'etc/apk/repositories').write_text('https://dl-cdn.alpinelinux.org/alpine/v3.24/main\n')
            subprocess.run(apk+['--root',str(target),'--arch',arch,'--no-cache','--no-scripts','add','xfsprogs=7.0.1-r0'],check=True)
        binary=root/'sbin/mkfs.xfs';loader=root/'lib/ld-musl-armhf.so.1'
        files={'sbin/mkfs.xfs':binary,'lib/ld-musl-armhf.so.1':loader}
        pending=[binary];seen=set()
        while pending:
            path=pending.pop()
            if path in seen:continue
            seen.add(path)
            result=subprocess.run(['readelf','-d',str(path)],check=True,capture_output=True,text=True)
            for name in re.findall(r'\(NEEDED\).*?\[(.*?)\]',result.stdout):
                candidates=[root/'lib'/name,root/'usr/lib'/name]
                dep=next((p for p in candidates if p.is_file()),None)
                if dep is None or not dep.resolve().is_relative_to(root):raise ValueError('Unresolved ARM dependency '+name)
                files['lib/'+name]=dep;pending.append(dep)
        for path in files.values():
            header=path.read_bytes()[:20]
            if header[:6]!=b'\x7fELF\x01\x01' or int.from_bytes(header[18:20],'little')!=40:raise ValueError('Expected ARM ELF32 dependency')
        # Native same-version mkfs checks the selected format options. This is
        # deliberately separate from ARM execution / kernel 4.1 hardware testing.
        command=[str(host/'lib/ld-musl-x86_64.so.1'),'--library-path',str(host/'lib')+':'+str(host/'usr/lib'),str(host/'sbin/mkfs.xfs')]
        subprocess.run(command+['-V'],check=True)
        # Smoke-test only a new sparse regular file, never a physical disk.
        image=Path(directory)/'test.xfs'
        with image.open('wb') as stream:stream.truncate(512*1024**2)
        subprocess.run(command+['-f','-K','-m','crc=0,finobt=0,reflink=0,rmapbt=0,inobtcount=0,bigtime=0','-i','sparse=0','-n','ftype=0',str(image)],check=True)
        with image.open('rb') as stream:header=stream.read(128)
        if header[:4]!=b'XFSB' or int.from_bytes(header[100:102],'big')&15!=4:raise ValueError('Expected legacy XFS v4 superblock')
        receipt={'base_sha256':expected,'repository':'https://dl-cdn.alpinelinux.org/alpine/v3.24/main',
                 'xfsprogs':'7.0.1-r0','apk_signature_verification':True,'native_regular_file_smoke_test':True,'arm_runtime_test':False,'host_base_sha256':host_sha,
                 'files':{name:hashlib.sha256(path.read_bytes()).hexdigest() for name,path in files.items()}}
        output.parent.mkdir(parents=True,exist_ok=True)
        with tarfile.open(output,'w:gz') as archive:
            for name,path in sorted(files.items()):
                data=path.read_bytes();item=tarfile.TarInfo(name);item.size=len(data);item.mode=0o755;item.mtime=0;archive.addfile(item,io.BytesIO(data))
            data=(json.dumps(receipt,indent=2)+'\n').encode();item=tarfile.TarInfo('BUILD.json');item.size=len(data);item.mode=0o644;archive.addfile(item,io.BytesIO(data))
        output.with_suffix('.json').write_text(json.dumps(receipt,indent=2)+'\n')
        return receipt


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--base',required=True,type=Path);parser.add_argument('--base-sha256',required=True);parser.add_argument('--output',required=True,type=Path)
    args=parser.parse_args();print(json.dumps(build(args.base,args.base_sha256,args.output),indent=2))
