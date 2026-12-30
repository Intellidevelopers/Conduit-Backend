import hashlib, io, zipfile, requests
from pathlib import Path

name = "python-3.15.3-wasi_sdk-33.zip"
url = "https://api.github.com/repos/brettcannon/cpython-wasi-build/releases"
releases = requests.get(url, timeout=20).json()
asset = next(a for r in releases for a in r["assets"] if a["name"] == name)
data = requests.get(asset["browser_download_url"], timeout=60)
data.raise_for_status()
if (
    hashlib.sha256(data.content).hexdigest()
    != "5c16423350e8ea3fc91d197ba17a3bff79e3ff17e4378c8e47f8f69be277ae09"
):
    raise SystemExit("Unexpected runtime digest")
with zipfile.ZipFile(io.BytesIO(data.content)) as z:
    z.extractall(Path(__file__).parent / "runtime")
