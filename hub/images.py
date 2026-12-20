"""Room-local, content-addressed image attachments."""
import base64
import hashlib
import io
import re
from pathlib import Path
from hub import artifacts

from PIL import Image, ImageOps

MAX_IMAGES = 6
MAX_BYTES = 8 * 1024 * 1024



def directory(store, room_id):
    return store.db_path.parent / "attachments" / hashlib.sha256(room_id.encode()).hexdigest()


def save_image(folder: Path, raw: bytes, originals_out=None) -> str:
    if len(raw) > MAX_BYTES:
        raise ValueError("单张图片不能超过 8 MiB")
    try:
        with Image.open(io.BytesIO(raw), formats=["PNG", "JPEG", "WEBP", "GIF"]) as source:
            if source.width * source.height > 25_000_000:
                raise ValueError("图片超过 2500 万像素")
            original_format = source.format
            source.thumbnail((2048, 2048))
            img = ImageOps.exif_transpose(source).convert("RGBA")
            bg = Image.new("RGB", img.size, "white")
            bg.paste(img, mask=img.getchannel("A"))
            buf = io.BytesIO()
            bg.save(buf, "PNG")
            if buf.tell() > 3_500_000:
                buf = io.BytesIO()
                bg.save(buf, "JPEG", quality=90)
    except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("无法读取图片，请使用 PNG、JPEG、WebP 或 GIF") from exc
    data = buf.getvalue()
    name = hashlib.sha256(data).hexdigest() + (".png" if data.startswith(b"\x89PNG") else ".jpg")
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = folder / name
    if not path.exists():
        path.write_bytes(data)
    if originals_out is None:
        return name
    originals = folder/"files"
    originals.mkdir(mode=0o700,exist_ok=True)
    suffix = {"JPEG":"jpg","PNG":"png","GIF":"gif","WEBP":"webp"}[original_format]
    original = originals/(hashlib.sha256(raw).hexdigest()+"."+suffix)
    if not original.exists():
        original.write_bytes(raw)
    originals_out.append(original.name)
    return name


def uploads(folder, images, originals_out=None):
    result = []
    for value in images:
        if len(value) > MAX_BYTES * 4 // 3 + 128:
            raise ValueError("单张图片不能超过 8 MiB")
        try:
            raw = base64.b64decode(value.split(",")[-1], validate=True)
        except ValueError as exc:
            raise ValueError("图片编码无效") from exc
        result.append(save_image(folder, raw, originals_out))
    return result


def output_images(folder, repo, text):
    if not repo:
        return []
    result = []
    for kind, href in artifacts.links(text):
        if kind != "image":
            continue
        if len(result) >= MAX_IMAGES:
            break
        try:
            path, _ = artifacts.resolve(repo, href)
            if path.suffix.lower() not in {".jpg", ".jpeg", ".png", ".gif", ".webp"}:
                continue
            if path.stat().st_size <= MAX_BYTES:
                result.append(save_image(folder, path.read_bytes()))
        except (OSError, ValueError, RuntimeError):
            continue
    return result


def paths(folder, names):
    return [folder / name for name in dict.fromkeys(names)
            if re.fullmatch(r"[0-9a-f]{64}\.(png|jpg)", name) and (folder / name).is_file()]


def encoded(path):
    return base64.b64encode(path.read_bytes()).decode("ascii")


def mime(path):
    return "image/png" if path.suffix == ".png" else "image/jpeg"
