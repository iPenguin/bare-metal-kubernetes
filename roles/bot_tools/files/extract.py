#!/usr/bin/env python3
"""Extract one regular-file member from a .tar.gz or .zip to a path (no tar/unzip needed)."""
import shutil
import sys
import tarfile
import zipfile

archive, member, dest = sys.argv[1:4]
if zipfile.is_zipfile(archive):
    with zipfile.ZipFile(archive) as z, z.open(member) as src, open(dest, "wb") as out:
        shutil.copyfileobj(src, out)
else:
    with tarfile.open(archive) as t:
        src = t.extractfile(t.getmember(member))
        with src, open(dest, "wb") as out:
            shutil.copyfileobj(src, out)
