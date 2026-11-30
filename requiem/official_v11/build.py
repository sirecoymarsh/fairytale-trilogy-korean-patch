"""Rebuild the seven changed archives from licensed retail, preview 4, and official 1.1 inputs."""
import argparse
from collections import defaultdict
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile

from merge_scripts import merge
from collection_core import parse_archive, read_entry

HERE = Path(__file__).resolve().parent


def digest(value):
    return hashlib.sha256(value).hexdigest()


def file_hash(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def localize_label(source, patch, tool, scratch):
    with tempfile.TemporaryDirectory(dir=scratch) as folder:
        root = Path(folder)
        shutil.copyfile(source, root/'official.wcg')
        shutil.copyfile(patch, root/'label.vcdiff')
        subprocess.run([tool, '-d', '-s', 'official.wcg', 'label.vcdiff', 'korean.wcg'],
                       cwd=root, check=True, capture_output=True)
        return (root/'korean.wcg').read_bytes()


def archive(source, target, changes):
    old = parse_archive(source)
    names = {entry.name for entry in old.entries}
    rows = [(e.name, e.raw_name, e.absolute_offset, e.size) for e in old.entries]
    for name in sorted(changes.keys()-names):
        field = name.encode('ascii')
        if len(field) >= 32:
            raise ValueError(name)
        rows.append((name, field.ljust(32, b'\0'), None, 0))
    stage = target.with_suffix('.building')
    with stage.open('wb') as out, source.open('rb') as inp:
        out.write(b'LB\x01\x00' + struct.pack('<II', len(rows)*40, len(rows)))
        offset = 0
        for name, field, _, size in rows:
            length = len(changes[name]) if name in changes else size
            out.write(field + struct.pack('<II', offset, length))
            offset += length
        for name, _, position, size in rows:
            if name in changes:
                out.write(changes[name])
                continue
            inp.seek(position)
            while size:
                chunk = inp.read(min(size, 4*1024*1024))
                if not chunk:
                    raise ValueError('Truncated input: ' + name)
                out.write(chunk)
                size -= len(chunk)
    # Reopen and compare the data of every entry (including untouched Korean data).
    new = parse_archive(stage)
    if len(new.entries) != len(rows):
        raise ValueError('Incorrect archive table')
    for e, (name, field, _, _) in zip(new.entries, rows):
        original = changes[name] if name in changes else read_entry(source, name)
        if e.raw_name != field or read_entry(stage, name) != original:
            raise ValueError(f'Archive mismatch: {target.name}/{name}')
    stage.replace(target)
    return len(new.entries)


def build(japanese, korean, official, output, xdelta):
    inputs = json.loads((HERE/'inputs.json').read_text(encoding='utf8'))
    labels = json.loads((HERE/'labels.json').read_text(encoding='utf8'))
    roots = [p.resolve() for p in (japanese,korean,official)]
    output = output.resolve()
    if any(output == p or output in p.parents or p in output.parents for p in roots):
        raise ValueError('Choose a separate output directory')
    if output.exists() and any(output.iterdir()):
        raise ValueError('Choose an empty output directory')
    output.mkdir(parents=True, exist_ok=True)
    for name, expected in inputs['preview4_archives'].items():
        if file_hash(korean/name) != expected:
            raise ValueError('Unsupported preview 4 archive: ' + name)
    if file_hash(japanese/'scr.xfl') != inputs['retail_scr_sha256']:
        raise ValueError('Unsupported Japanese scenario archive')
    changes = defaultdict(dict)
    scripts, checked = {}, {}
    for path, details in inputs['files'].items():
        src = official/path
        data = src.read_bytes()
        if digest(data) != details['official']:
            raise ValueError('Official file mismatch: ' + path)
        p = Path(path)
        if p.suffix.lower() == '.ico':
            (output/p.name).write_bytes(data)
            checked[path] = digest(data)
            continue
        group = p.parent.name
        bank = group+'.xfl'
        if group == 'scr':
            data, scripts[p.stem] = merge(p.stem, read_entry(japanese/bank,p.name), data,
                                          read_entry(korean/bank,p.name))
        elif group == 'grpo_ex':
            label = labels[p.stem]
            delta = HERE/'labels'/(p.stem+'.vcdiff')
            if file_hash(delta) != label['delta_sha256']:
                raise ValueError('Damaged Korean label delta: ' + path)
            data = localize_label(src, delta, xdelta.resolve(), output)
            if digest(data) != label['korean_sha256']:
                raise ValueError('Incorrect Korean graphic: ' + path)
        checked[path] = digest(data)
        changes[bank][p.name] = data
    archive_counts = {name: archive(korean/name,output/name,leaves) for name,leaves in changes.items()}
    products = {p.name: file_hash(p) for p in output.iterdir() if p.is_file()}
    return {'version':'2026.11.30-preview.5', 'archives':products, 'entries_verified':archive_counts,
            'files':checked, 'scripts':scripts}


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__)
    for name in ('japanese','korean','official','output','xdelta','report'):
        ap.add_argument('--'+name,required=True,type=Path)
    args = vars(ap.parse_args())
    report = args.pop('report')
    result = build(**args)
    report.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n',encoding='utf8')
    print(f"Verified {len(result['files'])} changed files in {len(result['archives'])} outputs.")
