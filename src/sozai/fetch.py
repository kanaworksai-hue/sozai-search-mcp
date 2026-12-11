"""Get an asset's files into a project folder, ready to use.

- quality picks the texture resolution: web 1k, game 2k, film 4k (or pass resolution directly).
- Models become one self-contained .glb by default (format="gltf" keeps the separate files).
- Materials become a folder of PBR maps: Poly Haven adds material.json (maps and the real-world tile
  size), ambientCG ships ready-made .tres (Godot), .mtlx (MaterialX) and .blend materials.
- HDRIs: .hdr for web/game, .exr for film.
- The credit line is appended to CREDITS.md in the destination folder.
Downloads are cached under the data folder, so fetching the same file twice costs nothing.

Names and URLs come from library APIs and the published data, so every path built from them is
checked to stay inside the destination folder, and the work happens in a private staging folder:
identical files can be reused, and a name conflict moves the incoming asset to its own folder.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from urllib.parse import parse_qs, unquote, urlparse

from sozai import paths
from sozai.http import Http, UnsafeURL, check_url, open_url
from sozai.protocol import ToolError

RESOLUTION = {"web": "1k", "game": "2k", "film": "4k"}
MAX_DOWNLOAD = 8 << 30          # bytes; the largest real files (8k EXRs, ambientCG zips) are far below
MAX_UNPACKED = 16 << 30         # bytes a zip may expand to
MAX_MEMBERS = 20_000            # files a zip may hold
MAP_KEYS = {  # Poly Haven texture map keys, by the name sozai gives the map
    "color": ("diffuse", "diff", "col", "color", "albedo"),
    "normal": ("nor_gl",),
    "roughness": ("rough", "roughness"),
    "arm": ("arm",),
    "ao": ("ao",),
    "displacement": ("disp", "displacement"),
    "metalness": ("metal", "metalness"),
}


def _safe_name(asset_id: str) -> str:
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", str(asset_id).replace(":", "_")).strip("_.")
    return name or "file"


def inside(base: Path, rel: str | Path) -> Path:
    """base/rel, refusing anything that would land outside base (absolute paths, '..', drive letters)."""
    rel = str(rel).replace("\\", "/")
    target = (base / rel).resolve()
    if PurePosixPath(rel).is_absolute() or re.match(r"^[A-Za-z]:", rel) or not target.is_relative_to(base.resolve()):
        raise ToolError(f"unsafe path from the asset data: {rel}")
    return target


def _url_name(url: str) -> str:
    return _safe_name(unquote(PurePosixPath(urlparse(url).path).name))


def download(url: str, expected_md5: str | None = None, max_bytes: int = MAX_DOWNLOAD) -> Path:
    """Fetch a URL into the cache (once) and return the cached file."""
    try:
        check_url(url)  # before touching the cache folder
    except UnsafeURL as error:
        raise ToolError(str(error)) from None
    parsed = urlparse(url)
    digest = hashlib.sha1(url.encode()).hexdigest()[:16]
    name = (parse_qs(parsed.query).get("file") or [""])[0]  # ambientCG: /get?file=<name>.zip
    name = _safe_name(PurePosixPath(unquote(name).replace("\\", "/")).name) if name else _url_name(url)
    folder = paths.data_dir() / "cache" / digest
    target = inside(folder, name)
    if target.is_file():
        return target
    folder.mkdir(parents=True, exist_ok=True)
    for attempt in range(3):  # some hosts (Arweave) now and then drop a large file midway
        try:
            return _download_once(url, target, expected_md5, max_bytes)
        except _CutOff as error:
            if attempt == 2:
                raise ToolError(f"{error}; try again") from None
    raise AssertionError("unreachable")


class _CutOff(Exception):
    pass


class TooLarge(ToolError):
    """The file is over the size the caller accepts; nothing was cached."""


def _mb(size: int) -> str:
    return f"{size / 1_000_000:.3g} MB"


def _download_once(url: str, target: Path, expected_md5: str | None, max_bytes: int) -> Path:
    tmp = target.with_name(f"{target.name}.{os.getpid()}.part")  # two sessions may fetch the same file
    md5 = hashlib.md5()
    size = 0
    try:
        with open_url(url, timeout=60) as response, tmp.open("wb") as out:
            headers = getattr(response, "headers", None) or {}
            length, encoded = headers.get("Content-Length"), headers.get("Content-Encoding")
            if length and length.isdigit() and int(length) > max_bytes:  # say so before reading it
                raise TooLarge(f"{url} is larger than {_mb(max_bytes)} ({_mb(int(length))}); not downloaded")
            while chunk := response.read(1 << 20):
                size += len(chunk)
                if size > max_bytes:
                    raise TooLarge(f"{url} is larger than {_mb(max_bytes)}; not downloaded")
                md5.update(chunk)
                out.write(chunk)
        # read(n) returns b"" when the connection drops early, without an error: never cache a cut file
        if length and length.isdigit() and not encoded and size != int(length):
            raise _CutOff(f"download of {url} was cut off ({size} of {length} bytes)")
        if expected_md5 and md5.hexdigest() != expected_md5:
            raise ToolError(f"checksum mismatch for {url}")
        tmp.replace(target)
    except UnsafeURL as error:
        raise ToolError(str(error)) from None
    finally:
        tmp.unlink(missing_ok=True)
    return target


def _place(src: Path, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dest)
    return dest


def check_archive(zf: zipfile.ZipFile, label: str) -> None:
    """Refuse archives that would unpack to absurd sizes or file counts (zip bombs)."""
    infos = zf.infolist()
    if len(infos) > MAX_MEMBERS or sum(i.file_size for i in infos) > MAX_UNPACKED:
        raise ToolError(f"{label} is too large to unpack safely")


def write_member(zf: zipfile.ZipFile, member: str, dest: Path) -> Path:
    """Stream one archive member to dest (zipfile stops at the size the archive declares)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zf.open(member) as src, dest.open("wb") as out:
        shutil.copyfileobj(src, out, 1 << 20)
    return dest


def _extract(zf: zipfile.ZipFile, member: str, folder: Path, as_name: str | None = None) -> Path:
    try:
        dest = inside(folder, as_name or member)
    except ToolError:
        raise ToolError(f"unsafe path in archive: {member}") from None
    return write_member(zf, member, dest)


def _credit(dest: Path, asset: dict) -> None:
    line = f"- {asset['title']} ({asset.get('url') or asset['id']}): {asset.get('credit') or asset['licence']}\n"
    credits = inside(dest, "CREDITS.md")
    text = credits.read_text(encoding="utf-8") if credits.exists() else "# Asset credits\n\n"
    if line not in text:
        credits.write_text(text + line, encoding="utf-8")


# --- per source ---

def _polyhaven(asset: dict, folder: Path, resolution: str, fmt: str, quality: str) -> tuple[Path, list[Path], list[str]]:
    files = Http().get_json(asset["downloads"]["files_api"])
    notes: list[str] = []
    name = _safe_name(asset["source_id"])

    def pick_res(options: dict) -> str:
        if resolution in options:
            return resolution
        order = sorted(options, key=lambda r: int(re.sub(r"\D", "", r) or 0))
        smaller = [r for r in order if int(re.sub(r"\D", "", r) or 0) <= int(re.sub(r"\D", "", resolution) or 0)]
        chosen = (smaller or order)[-1]
        notes.append(f"{resolution} not offered; used {chosen}")
        return chosen

    if asset["kind"] == "model":
        res = pick_res(files["gltf"])
        entry = files["gltf"][res]["gltf"]
        work = inside(folder, _safe_name(f"{name}_{res}"))
        gltf = _place(download(entry["url"], entry.get("md5")), inside(work, _url_name(entry["url"])))
        placed = [gltf]
        for rel, inc in entry.get("include", {}).items():  # textures and buffers, where the .gltf expects them
            placed.append(_place(download(inc["url"], inc.get("md5")), inside(work, rel)))
        if fmt == "glb":
            from sozai.gltf_pack import pack

            glb = pack(gltf, inside(folder, _safe_name(f"{name}_{res}") + ".glb"))
            shutil.rmtree(work)
            return glb, [glb], notes
        return gltf, placed, notes

    if asset["kind"] == "hdri":
        res = pick_res(files["hdri"])
        ext = "exr" if quality == "film" else "hdr"
        entry = files["hdri"][res].get(ext) or next(iter(files["hdri"][res].values()))
        out = _place(download(entry["url"], entry.get("md5")), inside(folder, _url_name(entry["url"])))
        return out, [out], notes

    # material: one file per PBR map
    lowered = {k.lower(): k for k in files}
    work = inside(folder, f"{name}_{resolution}")
    maps: dict[str, str] = {}
    placed: list[Path] = []
    for role, keys in MAP_KEYS.items():
        key = next((lowered[k] for k in keys if k in lowered), None)
        if not key:
            continue
        res = pick_res(files[key])
        options = files[key][res]
        entry = options.get("jpg") or options.get("png") or next(iter(options.values()))
        out = _place(download(entry["url"], entry.get("md5")), inside(work, _url_name(entry["url"])))
        maps[role] = out.name
        placed.append(out)
    size = asset.get("size_m")
    meta = {"asset": asset["id"], "maps": maps, "normal": "OpenGL (Y+)",
            "tile_size_m": size[:2] if size else None, "credit": asset.get("credit")}
    material = work / "material.json"
    material.write_text(json.dumps(meta, indent=1), encoding="utf-8")
    return material, [material, *placed], notes


def _ambientcg(asset: dict, folder: Path, resolution: str, fmt: str, quality: str) -> tuple[Path, list[Path], list[str]]:
    zips = (asset.get("downloads") or {}).get("zips") or []
    want = resolution.upper()
    notes: list[str] = []
    choice = next((z for z in zips if z["attributes"] in (f"{want}-JPG", f"HQ-{want}-JPG", f"LQ-{want}-JPG")), None)
    if choice is None:
        choice = next((z for z in zips if want in (z["attributes"] or "")), None) or (zips[0] if zips else None)
        if choice is None:
            raise ToolError(f"{asset['id']} has no downloads")
        notes.append(f"{want} JPG not offered; used {choice['attributes']}")
    work = inside(folder, _safe_name(f"{asset['source_id']}_{choice['attributes']}"))
    placed = []
    with zipfile.ZipFile(download(choice["url"])) as zf:
        check_archive(zf, choice["url"])
        for member in zf.namelist():
            if not member.endswith("/"):
                placed.append(_extract(zf, member, work))
    main = next((p for p in placed if p.suffix.lower() in (".obj", ".glb", ".gltf")), None)
    if main is None:
        main = next((p for p in placed if p.suffix.lower() == ".tres"), None) or work
        if asset["kind"] in ("material", "decal", "atlas"):
            notes.append("maps plus ready-made .tres (Godot), .mtlx (MaterialX) and .blend materials")
    elif main.suffix.lower() == ".obj" and fmt == "glb":
        notes.append("ambientCG ships this model as OBJ (with USD); kept as OBJ")
    return main, placed, notes


def _kit(asset: dict, folder: Path, resolution: str, fmt: str, quality: str) -> tuple[Path, list[Path], list[str]]:
    main, placed, notes = _kit_files(asset, folder, fmt)
    _scale_to_metres(asset, main, notes)
    return main, placed, notes


def _repo(asset: dict, folder: Path, resolution: str, fmt: str, quality: str) -> tuple[Path, list[Path], list[str]]:
    """KayKit, Polygonal Mind, NASA: the model's files from GitHub, at the commit the record was read at.
    Open Source Avatars: one .vrm (or .glb) from Arweave. Mint: one original GLB from its CDN."""
    from sozai.repos import materialise

    stem = _safe_name(PurePosixPath(asset["source_id"]).name)
    work = inside(folder, stem)
    main = materialise(asset["downloads"], work)
    if main.suffix.lower() == ".vrm":  # already one self-contained file; packing would drop nothing but the name
        out = inside(folder, main.name)
        shutil.move(main, out)
        shutil.rmtree(work)
        note = ("VRM avatar (a .glb with humanoid bones and VRM extensions): load it with a VRM importer "
                "(three-vrm, UniVRM, VRM Add-on for Blender, VRM4U), or rename it to .glb for a plain glTF loader")
        return out, [out], [note]
    if asset["source"] == "mint" and fmt == "gltf":
        from sozai.gltf_pack import unpack_embedded_glb

        try:
            model = unpack_embedded_glb(main)
        except (ValueError, KeyError, IndexError) as error:
            raise ToolError(f"could not split {asset['id']} into glTF files: {error}") from None
        main.unlink()  # only in the private staging folder
        return model, sorted(work.iterdir()), []
    if fmt == "glb" and main.suffix.lower() in (".gltf", ".glb"):
        from sozai.gltf_pack import needs_packing, pack

        out = inside(folder, f"{stem}.glb")
        if needs_packing(main):
            pack(main, out)
        else:
            shutil.copyfile(main, out)
        shutil.rmtree(work)
        main, placed = out, [out]
    else:
        placed = sorted(p for p in work.rglob("*") if p.is_file())
    notes: list[str] = []
    _scale_to_metres(asset, main, notes)
    return main, placed, notes


def _scale_to_metres(asset: dict, main: Path, notes: list[str]) -> None:
    # Kits not modelled in metres: write the calibration into the file, so the model arrives at
    # the size search reported (a 3.6-unit knight becomes 1.96 m).
    factor = ((asset.get("attributes") or {}).get("scale") or {}).get("factor")
    if factor and abs(factor - 1) > 0.001:
        if main.suffix.lower() in (".glb", ".gltf"):
            from sozai.gltf_pack import rescale

            rescale(main, factor)
            notes.append(f"scaled by {factor} to real size ({asset['attributes']['scale']['reference']})")
        else:
            notes.append(f"not rescaled: multiply this {main.suffix} by {factor} for real size in metres")
    elif factor is None and (asset.get("attributes") or {}).get("size_units"):
        reference = ((asset.get("attributes") or {}).get("scale") or {}).get("reference") or ""
        notes.append(f"not scaled to metres: {reference}" if asset["source"] == "nasa"
                     else "this kit has no real-world scale reference; size it by eye")


def _kit_files(asset: dict, folder: Path, fmt: str) -> tuple[Path, list[Path], list[str]]:
    downloads = asset.get("downloads") or {}
    kit_zip = downloads.get("kit_zip")
    if not kit_zip or not Path(kit_zip).is_file():
        raise ToolError(f"{asset['id']} comes from the {(asset.get('attributes') or {}).get('collection')} kit, which is not "
                        f"on this machine. Download the kit from {downloads.get('kit_page')} and run "
                        f"`sozai ingest {asset['source']} <folder>`.")
    member = downloads["member"]
    stem = _safe_name(asset["source_id"])
    converted = downloads.get("converted")
    catalog_dir = (paths.data_dir() / "catalog").resolve()
    if converted and Path(converted).is_file():  # an FBX the ingest already turned into a .glb
        if not Path(converted).resolve().is_relative_to(catalog_dir):  # ingest only writes there
            raise ToolError(f"{asset['id']}: converted model outside the sozai data folder; run `sozai ingest` again")
        out = _place(Path(converted), inside(folder, f"{stem}.glb"))
        return out, [out], ["converted from FBX with Blender"]
    work = inside(folder, stem)
    from sozai.catalog import extract_model

    with zipfile.ZipFile(kit_zip) as zf:
        check_archive(zf, kit_zip)
        main = extract_model(zf, downloads, work).resolve()
    moved = downloads.get("moved") or {}
    placed = [work / moved.get(name, name) for name in downloads.get("files") or [member]]
    if fmt == "glb" and main.suffix.lower() in (".gltf", ".glb"):
        from sozai.gltf_pack import needs_packing, pack

        out = inside(folder, f"{stem}.glb")
        if needs_packing(main):  # .gltf, or a .glb pointing at external textures (most Kenney kits)
            pack(main, out)
        else:
            shutil.move(main, out)
        shutil.rmtree(work)
        return out, [out], []
    return main, placed, []


HANDLERS = {"polyhaven": _polyhaven, "ambientcg": _ambientcg, "kenney": _kit, "quaternius": _kit,
            "kaykit": _repo, "polygonalmind": _repo, "opensourceavatars": _repo, "nasa": _repo, "mint": _repo}


def _same_file(left: Path, right: Path) -> bool:
    if not right.is_file() or left.stat().st_size != right.stat().st_size:
        return False
    with left.open("rb") as a, right.open("rb") as b:
        while chunk := a.read(1 << 20):
            if chunk != b.read(len(chunk)):
                return False
    return True


def _publish(stage: Path, folder: Path, asset_id: str) -> Path:
    """Expose a completed file or directory in one operation; reuse byte-identical results."""
    entries = list(stage.iterdir())
    files = [p.relative_to(stage) for p in stage.rglob("*") if p.is_file() and not p.is_symlink()]
    for base in (folder, folder / _safe_name(asset_id)[:150]):
        if base.is_symlink() or (base.exists() and not base.is_dir()):
            continue
        if base == folder and any(p.name.lower() in {"credits.md", ".sozai.lock"} for p in entries):
            continue
        try:
            if not base.exists():
                stage.rename(base)  # publish the entire asset under its own name
                return base
            if all(_same_file(stage / rel, inside(base, rel)) for rel in files):
                return base
            if len(entries) == 1:
                entry = entries[0]
                dest = base / entry.name
                if dest.exists() or dest.is_symlink():
                    continue
                if entry.is_dir():
                    entry.rename(dest)  # glTF and sidecars become visible together
                else:
                    os.link(entry, dest)  # publish the staged bytes without replacing another writer
                return base
        except OSError as error:
            # A late collision, or a filesystem without hard links: try the asset subfolder.
            if getattr(error, "winerror", None) in (1, 50):  # unsupported function on FAT/exFAT
                continue
            if error.errno not in (errno.EEXIST, errno.ENOTEMPTY, errno.ENOTDIR, errno.EISDIR,
                                   errno.ENOTSUP, errno.ENOSYS, errno.EPERM, errno.EACCES):
                raise
    raise ToolError(f"files for {asset_id} conflict with existing files in {folder}; choose a fresh folder")


def fetch_asset(asset: dict, dest: str, quality: str = "game", resolution: str | None = None, fmt: str = "glb") -> dict:
    folder = Path(dest).expanduser()
    if not folder.is_absolute():  # an MCP server's working directory is not the user's project
        raise ToolError(f"dest must be an absolute folder path, got {dest!r}")
    folder.mkdir(parents=True, exist_ok=True)
    folder = folder.resolve()
    resolution = (resolution or RESOLUTION[quality]).lower()
    handler = HANDLERS.get(asset["source"])
    if asset["source"] == "megascans":
        from sozai.search import how_to_get

        raise ToolError(f"{asset['id']} is a Megascans asset, which only its owner's Fab account can download. "
                        + how_to_get(asset))
    if handler is None:
        raise ToolError(f"fetching from {asset['source']} is not supported yet; see {asset.get('url')}")
    stage = Path(tempfile.mkdtemp(prefix=".sozai-", dir=folder)).resolve()
    try:
        main, placed, notes = handler(asset, stage, resolution, fmt, quality)
        with paths.file_lock(inside(folder, ".sozai.lock")):
            output = _publish(stage, folder, asset["id"])
            _credit(folder, asset)
        if output != folder:
            notes.append(f"kept existing files; saved this asset under {output.name}/")
    finally:
        shutil.rmtree(stage, ignore_errors=True)

    def final(path: Path) -> Path:
        path = Path(path).resolve()
        return output / path.relative_to(stage) if path.is_relative_to(stage) else path

    main, placed = final(main), [final(p) for p in placed]
    return {
        "asset_id": asset["id"],
        "main_file": str(main),
        "files": [p.relative_to(folder).as_posix() if p.is_relative_to(folder) else str(p) for p in placed],
        "folder": str(folder),
        "size_m": asset.get("size_m"),
        "licence": asset["licence"],
        "credit": asset.get("credit"),
        "notes": notes + ["credit line added to CREDITS.md"],
    }
