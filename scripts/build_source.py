#!/usr/bin/env python3
"""
Rebuild the AltStore / LiveContainer source for this repo.

Reads apps.txt (one app per line: "<Name> <owner/repo>" plus optional
bundle id, min iOS version and tint colour), pulls each project's GitHub
releases, and rewrites:

  apps/<Name>/apps.json         per-app source
  all-apps.json                 combined source

Metadata (subtitle, description, developer, icon) is kept in
apps/<Name>/meta.json — edit that file, not the generated sources.

Run locally:   GITHUB_TOKEN=xxx python3 scripts/build_source.py
In Actions:   the token is provided automatically.
"""
import io
import json
import os
import plistlib
import re
import subprocess
import sys
import tempfile
import zipfile

OWNER_REPO = os.environ.get("SOURCE_REPO", "").strip()  # e.g. "dayvight/LC-source"
BRANCH = os.environ.get("SOURCE_BRANCH", "main")
TOKEN = os.environ.get("GITHUB_TOKEN", "")
MAX_VERSIONS = int(os.environ.get("MAX_VERSIONS", "1"))  # 1 = latest only; raise to keep rollback versions
MAX_CHANGELOG = int(os.environ.get("MAX_CHANGELOG", "1200"))  # chars of release notes kept per version
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def raw_url(path=""):
    base = f"https://raw.githubusercontent.com/{OWNER_REPO}/refs/heads/{BRANCH}"
    return f"{base}/{path}" if path else base


def api_json(url):
    """Fetch via curl: the Python urllib in some sandboxes truncates large responses."""
    fd, path = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    try:
        cmd = ["curl", "-sfL", "--retry", "3", "--max-time", "120", "-o", path]
        if TOKEN:
            cmd += ["-H", f"Authorization: Bearer {TOKEN}"]
        cmd += ["-H", "Accept: application/vnd.github+json", url]
        subprocess.run(cmd, check=True)
        with open(path, "rb") as f:
            return json.load(f)
    finally:
        os.unlink(path)


VERSION_TAG_RE = re.compile(
    r"(\d+(?:\.\d+)+)(?:[.\-_ ]?(?:b|beta|rc|a|alpha|pre|p|build)\.?(\d+))?",
    re.IGNORECASE)


def norm_version(tag):
    """Turn a release tag into a numeric version, used to order releases.

    Finds the version wherever it sits in the tag, so "release-v1.3.3-2026-11-20"
    yields 1.3.3. Also folds beta/build counters into the number, because
    "1.0b15-release" used to collapse into "1.15" instead of "1.0.15".
    """
    m = VERSION_TAG_RE.search(tag.strip())
    if not m:
        return tag.strip().lstrip("vV") or tag
    parts = [str(int(p)) for p in m.group(1).split(".")]
    if m.group(2):
        parts.append(str(int(m.group(2))))
    return ".".join(parts)


MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
HTML_TAG_RE = re.compile(r"<[^>]+>")
MD_RULE_RE = re.compile(r"^(?:[-*_]\s*){3,}$")


def release_notes(body, limit=None):
    """Turn a release's markdown body into the plain text clients actually draw.

    AltStore-family clients assign `version.localizedDescription` straight to a
    text view, so markdown or HTML from the release body would show up verbatim.
    """
    limit = MAX_CHANGELOG if limit is None else limit
    if not body:
        return ""
    text = body.replace("\r\n", "\n").replace("\r", "\n")
    text = MD_IMAGE_RE.sub("", text)
    text = MD_LINK_RE.sub(r"\1", text)
    text = HTML_TAG_RE.sub("", text)
    text = text.replace("**", "").replace("__", "").replace("`", "")

    lines = []
    for line in text.split("\n"):
        s = line.rstrip()
        t = s.strip()
        if t.startswith("```") or MD_RULE_RE.match(t):
            continue
        if t.startswith("|"):
            continue  # markdown table rows (download matrices) read as noise
        if re.match(r"^#{1,6}\s", t):
            s = t.lstrip("#").strip()
        elif t.startswith(">"):
            s = t[1:].strip()
        elif t.startswith(("- ", "* ", "+ ")):
            s = "• " + t[2:].strip()
        lines.append(s)

    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    if len(text) > limit:
        cut = text[:limit]
        text = (cut[:cut.rfind("\n")] if "\n" in cut else cut).rstrip() + " …"
    return text


def version_key(v):
    return [int(x) if x.isdigit() else 0 for x in v["version"].split(".")]


def parse_apps():
    apps = []
    path = os.path.join(ROOT, "apps.txt")
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            cols = line.split()
            if len(cols) < 2 or "/" not in cols[1]:
                print(f"  ! skipping malformed line: {line}", file=sys.stderr)
                continue
            meta = {"name": cols[0], "repo": cols[1]}
            if len(cols) > 2:
                meta["bundle"] = cols[2]
            if len(cols) > 3:
                meta["min_os"] = cols[3]
            if len(cols) > 4:
                meta["tint"] = cols[4]
            apps.append(meta)
    return apps


def load_meta(name):
    path = os.path.join(ROOT, "apps", name, "meta.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return {}


def pick_asset(assets, name):
    """Prefer an .ipa asset; ignore source archives and Android/macOS/Windows builds."""
    ipas = [a for a in assets if a["name"].lower().endswith(".ipa")]
    if not ipas:
        return None
    # prefer one whose filename mentions the app, else the smallest (usually arm64-only)
    named = [a for a in ipas if name.lower().replace(" ", "") in a["name"].lower().replace("-", "")]
    cands = named or ipas
    # skip "unsigned" only as a tie-breaker, not a filter
    cands.sort(key=lambda a: (("unsigned" in a["name"].lower()), a["size"]))
    return cands[0]


class RangeFile(io.RawIOBase):
    """Read-only seekable file over HTTP range requests.

    Lets us pull one entry out of an IPA without downloading it — which matters
    when the IPA is over a gigabyte.
    """

    BLOCK = 256 * 1024

    def __init__(self, url):
        self.url = url
        self._blocks = {}
        self._pos = 0
        head = subprocess.run(["curl", "-sIL", "--max-time", "60", url],
                              capture_output=True, text=True).stdout
        lengths = [line.split(":", 1)[1].strip() for line in head.splitlines()
                   if line.lower().startswith("content-length")]
        if not lengths:
            raise RuntimeError(f"no content-length for {url}")
        self._size = int(lengths[-1])

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self._pos

    def seek(self, offset, whence=io.SEEK_SET):
        if whence == io.SEEK_SET:
            self._pos = offset
        elif whence == io.SEEK_CUR:
            self._pos += offset
        else:
            self._pos = self._size + offset
        return self._pos

    def _block(self, index):
        if index not in self._blocks:
            start = index * self.BLOCK
            end = min(start + self.BLOCK, self._size) - 1
            run = subprocess.run(["curl", "-sfL", "--max-time", "180",
                                  "-r", f"{start}-{end}", self.url], capture_output=True)
            if run.returncode != 0 or not run.stdout:
                raise RuntimeError(f"range request failed ({run.returncode})")
            self._blocks[index] = run.stdout
        return self._blocks[index]

    def read(self, n=-1):
        if n is None or n < 0:
            n = self._size - self._pos
        chunks = []
        while n > 0 and self._pos < self._size:
            index, offset = divmod(self._pos, self.BLOCK)
            chunk = self._block(index)[offset:offset + n]
            if not chunk:
                break
            chunks.append(chunk)
            self._pos += len(chunk)
            n -= len(chunk)
        return b"".join(chunks)


def ipa_versions(url):
    """CFBundleShortVersionString / CFBundleVersion of the app inside an IPA."""
    try:
        with zipfile.ZipFile(RangeFile(url)) as archive:
            plists = [n for n in archive.namelist() if n.endswith(".app/Info.plist")]
            if not plists:
                return {}
            info = plistlib.loads(archive.read(plists[0]))
    except Exception as e:  # noqa: BLE001 - fall back to the tag-derived version
        print(f"  ! could not read Info.plist: {e}", file=sys.stderr)
        return {}
    return {key: info.get(key) for key in ("CFBundleShortVersionString", "CFBundleVersion")}



def build_app(meta):
    name, repo = meta["name"], meta["repo"]
    extra = load_meta(name)
    print(f"==> {name} ({repo})")
    releases = api_json(f"https://api.github.com/repos/{repo}/releases?per_page=100")

    # Projects that only ever publish alphas still need to be installable;
    # meta.json opts in with "allow_prerelease": true.
    allow_pre = bool(extra.get("allow_prerelease", False))
    seen, versions = set(), []
    for rel in releases:
        if rel.get("draft") or (rel.get("prerelease") and not allow_pre):
            continue
        asset = pick_asset(rel.get("assets", []), name)
        if not asset:
            continue
        ver = norm_version(rel["tag_name"])
        if ver in seen:
            continue
        seen.add(ver)
        versions.append({
            "version": ver,       # from the tag; replaced by the IPA's own value below
            "buildVersion": ver,
            "date": rel["published_at"].replace("Z", "+00:00"),
            "downloadURL": f"https://github.com/{repo}/releases/download/"
                           f"{rel['tag_name']}/{asset['name']}",
            "size": asset["size"],
            "minOSVersion": extra.get("min_os", "15.0"),
            "localizedDescription": release_notes(rel.get("body") or ""),
        })

    # Keep by version number, not by API order: a release re-published later
    # shouldn't outrank a genuinely higher version.
    versions.sort(key=version_key, reverse=True)
    versions = versions[:MAX_VERSIONS]
    versions.sort(key=version_key)
    if not versions:
        print(f"  ! no IPA assets found, skipping")
        return None

    # Clients refuse to install when the source's version/buildVersion disagree
    # with the IPA's Info.plist, so take them from the bundle itself.
    for version in versions:
        tag_version = version["version"]
        info = ipa_versions(version["downloadURL"])
        version["version"] = str(info.get("CFBundleShortVersionString") or tag_version)
        version["buildVersion"] = str(info.get("CFBundleVersion") or version["version"])
        print(f"  tag {tag_version} -> {version['version']} ({version['buildVersion']})")

    print(f"  {len(versions)} version(s): {[v['version'] for v in versions]}")
    icon_url = raw_url(f"apps/{name}/icon.png")
    desc = extra.get("description", f"Source for {name}.")

    app = {
        "name": name,
        "bundleIdentifier": extra.get("bundle") or f"com.example.{name.lower()}",
        "developerName": extra.get("developer") or repo.split("/")[0],
        "subtitle": extra.get("subtitle", ""),
        # Plain text: AltStore/Feather draw this in a text view, so HTML tags
        # would be shown literally instead of being rendered.
        "localizedDescription": desc.strip(),
        "iconURL": icon_url,
        "tintColor": extra.get("tint", "#3B82F6"),
        "category": extra.get("category", "utilities"),
        "screenshots": extra.get("screenshots", []),
        "versions": versions,
        "appPermissions": {"entitlements": [], "privacy": {}},
    }

    out_dir = os.path.join(ROOT, "apps", name)
    os.makedirs(out_dir, exist_ok=True)

    flat = {
        "name": name,
        "subtitle": extra.get("source_subtitle", extra.get("subtitle", "")),
        "description": desc,
        "iconURL": icon_url,
        "website": f"https://github.com/{repo}",
        "tintColor": extra.get("tint", "#3B82F6"),
        "apps": [app],
    }
    write_json(os.path.join(out_dir, "apps.json"), flat)

    # keep icon.png alongside the source if the repo doesn't have one yet
    ensure_icon(out_dir, name, repo, versions[-1]["downloadURL"])
    return app


def ensure_icon(out_dir, name, repo, download_url):
    """Extract the app icon from the newest IPA if apps/<Name>/icon.png is missing."""
    icon_path = os.path.join(out_dir, "icon.png")
    if os.path.exists(icon_path):
        return
    try:
        from PIL import Image
    except ImportError:
        print("  ! Pillow missing, cannot extract icon")
        return
    print("  extracting icon from IPA …")
    fd, ipa_path = tempfile.mkstemp(suffix=".ipa")
    os.close(fd)
    try:
        subprocess.run(["curl", "-sfL", "--max-time", "300", "-o", ipa_path, download_url],
                       check=True)
        with zipfile.ZipFile(ipa_path) as z:
            cands = [n for n in z.namelist() if "AppIcon" in n and n.endswith(".png")]
            if not cands:
                print("  ! no AppIcon png in bundle (icons may be in Assets.car)")
                return
            cands.sort(key=lambda n: z.getinfo(n).file_size, reverse=True)
            data = z.read(cands[0])
        data = cgbi_to_png(data) if data[12:16] == b"CgBI" else data
        im = Image.open(io.BytesIO(data))
        im.load()
        im.convert("RGB").resize((512, 512), Image.LANCZOS).save(icon_path, optimize=True)
        print(f"  icon written ({len(data)}B source → {os.path.getsize(icon_path)}B)")
    except Exception as e:  # noqa: BLE001 - icon is nice-to-have, never fail the build
        print(f"  ! icon extraction failed: {e}")
    finally:
        os.unlink(ipa_path)


def cgbi_to_png(data):
    """Convert Apple-optimised (CgBI) PNG to a standard PNG readable by Pillow."""
    import struct
    import zlib

    pos, idat, ihdr, plte = 8, b"", None, b""
    while pos < len(data):
        (ln,) = struct.unpack(">I", data[pos:pos + 4])
        typ = data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + ln]
        pos += 12 + ln
        if typ == b"CgBI":
            continue
        if typ == b"IHDR":
            ihdr = body
        elif typ == b"PLTE":
            plte = body
        elif typ == b"IDAT":
            idat += body
        elif typ == b"IEND":
            break
    w, h, _depth, ctype = struct.unpack(">IIBB", ihdr[:10])
    try:
        raw = zlib.decompress(idat)
    except zlib.error:
        raw = zlib.decompressobj(-15).decompress(idat)
    bpp = {6: 4, 2: 3, 0: 1, 4: 2}[ctype]
    stride = w * bpp
    out = bytearray()
    for y in range(h):
        line = bytearray(raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)])
        if bpp >= 3:
            for x in range(0, len(line), bpp):
                line[x], line[x + 2] = line[x + 2], line[x]
        out.append(0)
        out += line

    def chunk(t, b):
        return (struct.pack(">I", len(b)) + t + b
                + struct.pack(">I", zlib.crc32(t + b) & 0xFFFFFFFF))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + (chunk(b"PLTE", plte) if plte else b"")
            + chunk(b"IDAT", zlib.compress(bytes(out), 9)) + chunk(b"IEND", b""))


def write_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")


def main():
    global OWNER_REPO
    if not OWNER_REPO:
        OWNER_REPO = os.environ.get("GITHUB_REPOSITORY", "")

    # allow running locally: detect origin remote
    if not OWNER_REPO and os.path.isdir(os.path.join(ROOT, ".git")):
        try:
            url = subprocess.run(["git", "-C", ROOT, "remote", "get-url", "origin"],
                                 capture_output=True, text=True, check=True).stdout.strip()
            m = re.search(r"github\.com[:/](.+?)(?:\.git)?$", url)
            if m:
                OWNER_REPO = m.group(1)
        except subprocess.CalledProcessError:
            pass

    if not OWNER_REPO:
        sys.exit("SOURCE_REPO or GITHUB_REPOSITORY must be set")

    apps = parse_apps()
    if not apps:
        sys.exit("no apps in apps.txt")

    built = []
    for meta in apps:
        try:
            app = build_app(meta)
            if app:
                built.append(app)
        except Exception as e:  # noqa: BLE001 - one bad repo shouldn't kill the run
            print(f"  ! {meta['name']} failed: {e}", file=sys.stderr)

    combined = {
        "name": "LC-source",
        "subtitle": "我自己的 AltStore 软件源",
        "description": "个人自用的 AltStore / LiveContainer 源，收录 GitHub 上的开源 IPA 项目。",
        "iconURL": raw_url("assets/icon.png"),
        "website": f"https://github.com/{OWNER_REPO}",
        "tintColor": "#3B82F6",
        "apps": built,
    }
    write_json(os.path.join(ROOT, "all-apps.json"), combined)
    print(f"\n✔ wrote {len(built)} app(s) to all-apps.json")


if __name__ == "__main__":
    main()
