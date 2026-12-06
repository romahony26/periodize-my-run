"""Shrink the page scripts for sending: static/min/<name>.js, made by esbuild from static/<name>.js, with no change to what they do.

The readable files in static/ stay the source. static/min/manifest.json records the SHA-256 of each source file a copy was made from;
the app sends a shrunk copy only while its source is unchanged, so an out-of-date copy is never sent (the readable file goes instead).

    python tools/minify.py          rebuild every copy (needs esbuild: brew install esbuild)
    python tools/minify.py --check  exit 1 if any copy is missing or out of date (needs nothing; run by check.sh)
"""
import hashlib
import json
import os
import shutil
import subprocess  # nosec B404 - runs esbuild on the app's own files, no shell
import sys

APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(APP, "static")
OUT = os.path.join(SRC, "min")
MANIFEST = os.path.join(OUT, "manifest.json")


def sources():
    return sorted(f for f in os.listdir(SRC) if f.endswith(".js"))


def sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def stale():
    """Names of scripts whose shrunk copy is missing or was made from a different source."""
    try:
        with open(MANIFEST) as f:
            man = json.load(f)
    except (OSError, ValueError):
        man = {}
    return [f for f in sources() if man.get(f) != sha(os.path.join(SRC, f)) or not os.path.exists(os.path.join(OUT, f))]


def build():
    exe = shutil.which("esbuild")
    if not exe:
        sys.exit("esbuild is not installed (brew install esbuild)")
    os.makedirs(OUT, exist_ok=True)
    man = {}
    for f in sources():
        # the scripts share one scope (not modules): esbuild keeps every top-level name and shortens only local ones
        cmd = [exe, os.path.join(SRC, f), "--minify", "--target=es2020", "--log-level=warning", "--outfile=" + os.path.join(OUT, f)]
        subprocess.run(cmd, check=True)  # noqa: S603  # nosec B603 - fixed arguments, the app's own files
        man[f] = sha(os.path.join(SRC, f))
    for f in os.listdir(OUT):
        if f.endswith(".js") and f not in man:
            os.remove(os.path.join(OUT, f))
    with open(MANIFEST, "w") as fh:
        json.dump(man, fh, indent=1, sort_keys=True)
        fh.write("\n")
    print(f"{len(man)} scripts shrunk into static/min")


if __name__ == "__main__":
    if "--check" in sys.argv:
        bad = stale()
        if bad:
            print("Shrunk scripts out of date: " + ", ".join(bad) + ". Run: python tools/minify.py")
            sys.exit(1)
        print("Shrunk scripts match their sources")
    else:
        build()
