"""Assemble a deterministic source archive from an explicit, reviewed allowlist."""

import argparse
import gzip
import hashlib
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tarfile
import tempfile

from lab import ROOT, check_sources, external, require

INDEX = 'release-files.txt'
DOC_IMAGES_INDEX = 'docs/images/MANIFEST.txt'
DOC_IMAGE_PATH = re.compile(r'^docs/images/[a-z0-9][a-z0-9._-]*\.png$')
MAX_FILE_BYTES = 1024 * 1024
MAX_DOC_IMAGE_BYTES = 2 * 1024 * 1024
MAX_DOC_IMAGES_TOTAL_BYTES = 4 * 1024 * 1024
MAX_ARCHIVE_BYTES = 64 * MAX_FILE_BYTES
PNG_SIGNATURE = b'\x89PNG\r\n\x1a\n'
IGNORE_HEADER = '# Only reviewed files belong to source control.'
EXAMPLE_NETWORKS = tuple(
    ipaddress.ip_network(n) for n in ('192.0.2.0/24', '198.51.100.0/24', '203.0.113.0/24')
)
ADDRESS = re.compile(r'(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])')
SENSITIVE_TYPES = re.compile(
    r'(?i)(?:\.env(?:\..*)?|\.so(?:\.\d+)*|\.sqlite3?(?:-wal|-shm|-journal)?|'
    r'\.(?:png|jpe?g|webp|gif|pt|pth|ckpt|onnx|o|a|pyc|key|pem|pfx|p12|db|log|jsonl|csv|'
    r'tar|tgz|gz|xz|bz2|zip|deb|bin|wandb|bak))$'
)
SENSITIVE_NAMES = {'site.json', 'id_rsa', 'id_ed25519', 'authorized_keys', 'known_hosts'}
PATTERNS = {
    'private key': r'-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----',
    'credential URL': r'(?i)\b[a-z][a-z0-9+.-]*://[^/\s:]+:[^/\s@]+@',
    'token': r'\b(?:gh[pousr]_[\w]{32,}|github_pat_[\w]{52,}|AKIA[0-9A-Z]{16}|sk-[A-Za-z0-9_-]{35,})\b',
    'credential assignment': (
        r'''(?mi)(?:^\s*(?:export\s+|Environment\s*=\s*)?|[{,][ \t]*)['"]?'''
        r'''(?:password|api_key|secret|token|storagepass|aws_secret_access_key|access_token|auth_token)['"]?'''
        r'''[ \t]*[:=][ \t]*['"][^'"\n]{6,}['"][ \t]*(?:[,}]|#|$)'''
    ),
    'plaintext configuration secret': (
        r'''(?mi)^[ \t]*(?:export\s+|Environment\s*=\s*)?'''
        r'''(?:StoragePass|password|api_key|aws_secret_access_key|access_token|auth_token)'''
        r'''[ \t]*=[ \t]*[\w./+~-]{6,}[ \t]*(?:#|$)'''
    ),
    'network device': r'(?i)\b(?:[a-f0-9]{2}:){5}[a-f0-9]{2}\b',
    'hardware ID': r'GPU-[0-9a-fA-F]{8}-[0-9a-fA-F-]{24,}',
    'private user path': r'/(?:home|Users)/(?![.@$\{])(?:[A-Za-z0-9_-]+)/',
}


def examine(name: str, content: bytes) -> None:
    """A final heuristic check. Never print matching credentials in diagnostics."""
    require(
        len(content) < MAX_FILE_BYTES and b'\x00' not in content, 'Binary or oversized file ' + name
    )
    text = content.decode('utf-8')
    for reason, regex in PATTERNS.items():
        if re.search(regex, text):
            raise ValueError(reason + ' in ' + name)
    for ip in ADDRESS.findall(text):
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if addr.is_loopback or addr.is_unspecified or any(addr in net for net in EXAMPLE_NETWORKS):
            continue
        # Example proxy subnet base. Other addresses in the subnet remain private.
        if ip == '172.31.0.0':
            continue
        raise ValueError('Unexpected address in ' + name)


def _validate_name(name: str) -> None:
    """Allow literal, portable Git paths only. No wildcard or negation syntax."""
    for part in name.split('/'):
        require(
            re.fullmatch(r'[\w.-]+', part) and not part.endswith('.') and part.casefold() != '.git',
            'Invalid source path in release manifest',
        )
    path = Path(name)
    require(
        not SENSITIVE_TYPES.search(path.name)
        and path.name.casefold() not in SENSITIVE_NAMES
        and not any(
            p.casefold().startswith('.env') or p.casefold() in ('.ssh', '__pycache__')
            for p in path.parts
        ),
        'Excluded file type ' + name,
    )


def _read_bytes(name: str, limit: int) -> bytes:
    """Open each path component relative to a held directory, rejecting links and special files."""
    parent = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        path = Path(name)
        for part in path.parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            os.close(parent)
            parent = child
        # Reject devices before opening, then validate the opened object again.
        meta = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        require(stat.S_ISREG(meta.st_mode) and meta.st_nlink == 1, 'Unsafe source ' + name)
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    except OSError as exc:
        raise ValueError('Cannot open source safely: ' + name) from exc
    finally:
        os.close(parent)
    try:
        before = os.fstat(fd)
        require(
            os.path.samestat(meta, before) and stat.S_ISREG(before.st_mode) and before.st_nlink == 1,
            'Unsafe source ' + name,
        )
        require(before.st_size < limit, 'Oversized file ' + name)
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            data = stream.read(limit)
        after = os.fstat(fd)
        require(
            len(data) == before.st_size == after.st_size and before.st_ctime_ns == after.st_ctime_ns,
            'Source changed during scan: ' + name,
        )
    finally:
        os.close(fd)
    return data


def _read(name: str) -> bytes:
    data = _read_bytes(name, MAX_FILE_BYTES)
    examine(name, data)
    return data


def _read_doc_image(name: str) -> bytes:
    data = _read_bytes(name, MAX_DOC_IMAGE_BYTES + 1)
    require(0 < len(data) <= MAX_DOC_IMAGE_BYTES, 'Empty or oversized doc image ' + name)
    require(
        len(data) >= 24 and data.startswith(PNG_SIGNATURE) and data[12:16] == b'IHDR',
        'Invalid PNG doc image ' + name,
    )
    return data


def manifest(index: bytes) -> list[str]:
    names = index.decode('utf-8').splitlines()
    require({INDEX, '.gitignore', 'README.md'}.issubset(names), 'Incomplete release manifest')
    require(
        len({n.casefold() for n in names}) == len(names), 'Duplicate or case-colliding source paths'
    )
    for name in names:
        _validate_name(name)
    return sorted(names)


def doc_images(index: bytes) -> list[str]:
    names = [
        line.strip()
        for line in index.decode('utf-8').splitlines()
        if line.strip() and not line.lstrip().startswith('#')
    ]
    require(
        len({n.casefold() for n in names}) == len(names),
        'Duplicate or case-colliding doc image paths',
    )
    for name in names:
        require(
            bool(DOC_IMAGE_PATH.fullmatch(name))
            and '..' not in name.split('/')
            and not name.endswith('.'),
            'Invalid doc image path in manifest: ' + name,
        )
    return sorted(names)


def ignore_text(names: list[str], extra_doc_images: tuple[str, ...] | list[str] = ()) -> str:
    allowed = sorted(set(names) | set(extra_doc_images))
    return '\n'.join([IGNORE_HEADER, '*', '!*/', *('!/' + name for name in allowed), ''])


def approved() -> dict[str, bytes]:
    index = _read(INDEX)
    names = manifest(index)
    cached = {INDEX: index}
    if DOC_IMAGES_INDEX in names:
        img_index = _read(DOC_IMAGES_INDEX)
        cached[DOC_IMAGES_INDEX] = img_index
        images = doc_images(img_index)
    else:
        images = []
    require(
        {n.casefold() for n in names}.isdisjoint({i.casefold() for i in images}),
        'Doc image collides with source manifest',
    )
    expected = ignore_text(names, images).splitlines()[1:]
    rules = _read('.gitignore')
    cached['.gitignore'] = rules
    actual = [r for r in rules.decode().splitlines() if r and not r.startswith('#')]
    require(
        actual[:2] == expected[:2] and sorted(actual[2:]) == expected[2:],
        'Allowlist drift; review release-files.txt and compare tools/package.py --print-gitignore',
    )
    if (ROOT / '.git').exists():
        tracked = subprocess.check_output(['git', 'ls-files', '-z'], cwd=ROOT)
        require(
            set(tracked.decode().split('\x00')) <= set(names) | set(images) | {''},
            'Unreviewed tracked paths',
        )

    image_total = 0
    for img in images:
        blob = _read_doc_image(img)
        image_total += len(blob)
        require(image_total <= MAX_DOC_IMAGES_TOTAL_BYTES, 'Doc images exceed total size limit')

    # Treat site state as external even if it has been added to both allowlists by mistake.
    runtime_names = set()
    boundary = 'config/external.json'
    if boundary in names:
        cached[boundary] = _read(boundary)
        for entries in json.loads(cached[boundary]).values():
            runtime_names.update(Path(entry).name.casefold() for entry in entries)
    files = {}
    size = 0
    for name in names:
        require(Path(name).name.casefold() not in runtime_names, 'External runtime state ' + name)
        blob = cached[name] if name in cached else _read(name)
        size += len(blob)
        require(size <= MAX_ARCHIVE_BYTES, 'Source archive exceeds the uncompressed size limit')
        files[name] = blob
    if 'config/layout.json' in files:
        for entry in json.loads(files['config/layout.json']):
            if 'source' in entry:
                require(
                    entry['source'] in files, 'A deployment source is missing from the release manifest'
                )
    return files


def write_archive(handle, files: dict[str, bytes]) -> None:
    with gzip.GzipFile(filename='', fileobj=handle, mode='wb', mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode='w|') as tf:
            for name in sorted(files):
                member = tarfile.TarInfo('LabSlurm/' + name)
                member.mode = 0o644
                member.size = len(files[name])
                member.mtime = member.uid = member.gid = 0
                tf.addfile(member, io.BytesIO(files[name]))


def pack(path: Path | None) -> None:
    files = approved()
    if 'config/layout.json' in files or 'tools/lab.py' in files:
        check_sources(json.loads(files['config/layout.json']))
    if path is None:
        print(len(files), 'approved text files')
        return
    path = path.expanduser()
    require(not path.is_symlink(), 'Refusing an output symlink')
    dest = external(path)
    require(not dest.exists(), 'Destination exists')
    # NamedTemporaryFile is owner-only. link() publishes atomically and never overwrites.
    with tempfile.NamedTemporaryFile(dir=dest.parent) as tmp:
        write_archive(tmp, files)
        tmp.flush()
        os.fsync(tmp.fileno())
        tmp.seek(0)
        checksum = hashlib.file_digest(tmp, 'sha256').hexdigest()
        os.link(tmp.name, dest)
    print(checksum, dest.name, len(files), 'files')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    option = parser.add_mutually_exclusive_group()
    option.add_argument('--out', type=Path)
    option.add_argument(
        '--print-gitignore', action='store_true', help='Print rules for the reviewed manifest'
    )
    args = parser.parse_args()
    if args.print_gitignore:
        names = manifest(_read(INDEX))
        images = doc_images(_read(DOC_IMAGES_INDEX)) if DOC_IMAGES_INDEX in names else []
        print(ignore_text(names, images), end='')
    else:
        pack(args.out)
