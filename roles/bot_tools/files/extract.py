#!/usr/bin/env python3
"""Extract one regular-file member from a verified .tar.gz or .zip to dest.

Writes a temp file beside dest and swaps it in with os.replace, so a symlink at
dest is replaced, never followed. Prints 'ok' if dest already matches, else
'changed'. With --check nothing is replaced; a missing archive prints 'skipped'.
"""
import hashlib
import os
import shutil
import sys
import tarfile
import tempfile
import zipfile


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main():
    args = sys.argv[1:]
    check = "--check" in args
    archive, member, dest = [a for a in args if a != "--check"]
    if not os.path.exists(archive):
        if check:
            print("skipped")
            return 0
        sys.exit(f"archive not found: {archive}")

    dest_dir = os.path.dirname(os.path.abspath(dest))
    tmp = tempfile.NamedTemporaryFile(dir=dest_dir, prefix=".extract-", delete=False)
    try:
        with tmp:
            if zipfile.is_zipfile(archive):
                with zipfile.ZipFile(archive) as z, z.open(member) as src:
                    shutil.copyfileobj(src, tmp)
            else:
                with tarfile.open(archive) as t:
                    info = t.getmember(member)
                    if not info.isfile():
                        sys.exit(f"not a regular file: {member}")
                    with t.extractfile(info) as src:
                        shutil.copyfileobj(src, tmp)
        os.chmod(tmp.name, 0o755)
        if (os.path.lexists(dest) and not os.path.islink(dest) and os.path.isfile(dest)
                and sha256(dest) == sha256(tmp.name)):
            os.unlink(tmp.name)
            print("ok")
        elif check:
            os.unlink(tmp.name)
            print("changed")
        else:
            os.replace(tmp.name, dest)
            print("changed")
    finally:
        if os.path.lexists(tmp.name):
            os.unlink(tmp.name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
