"""Create private, temporary inline previews of issue attachments."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image, ImageSequence

from app.core import prebooking_issue_storage as storage


NATIVE = {"application/pdf", "image/png", "image/jpeg", "image/gif",
          "image/webp", "image/bmp"}
OFFICE = {"application/msword", "application/vnd.ms-excel",
          "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
          "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}


def prepare(item: dict) -> tuple[TemporaryDirectory, Path, str]:
    """Download privately, then convert Office/TIFF/HEIF to a browser PDF."""
    directory = TemporaryDirectory(prefix="issue-preview-")
    try:
        source = Path(directory.name) / f"source{Path(item['filename']).suffix.lower()}"
        body = storage.open_file(item["object_key"])
        try:
            with source.open("wb") as target:
                shutil.copyfileobj(body, target, length=1024 * 1024)
        finally:
            body.close()
        content_type = item["content_type"]
        if content_type in NATIVE:
            return directory, source, content_type
        if content_type in OFFICE:
            profile = (Path(directory.name) / "office-profile").as_uri()
            output = Path(directory.name) / "converted"
            output.mkdir()
            result = subprocess.run(
                ["libreoffice", "-env:UserInstallation=" + profile, "--headless",
                 "--convert-to", "pdf", "--outdir", str(output), str(source)],
                capture_output=True, timeout=120, check=False,
            )
            pdf = output / "source.pdf"
            if result.returncode != 0 or not pdf.is_file():
                raise RuntimeError("Document preview could not be created")
            return directory, pdf, "application/pdf"
        if content_type in {"image/heic", "image/heif"}:
            from pillow_heif import register_heif_opener
            register_heif_opener()
        if content_type in {"image/tiff", "image/heic", "image/heif"}:
            pdf = Path(directory.name) / "source.pdf"
            with Image.open(source) as original:
                frames = [frame.convert("RGB") for frame in ImageSequence.Iterator(original)]
                if not frames:
                    raise RuntimeError("Image preview could not be created")
                frames[0].save(pdf, "PDF", save_all=True, append_images=frames[1:])
            return directory, pdf, "application/pdf"
        raise RuntimeError("Unsupported issue file type")
    except Exception:
        directory.cleanup()
        raise
