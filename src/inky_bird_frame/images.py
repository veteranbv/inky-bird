"""Image sizing and orientation helpers."""

from __future__ import annotations

from pathlib import Path
from typing import Final

from .errors import GenerationError, MissingDependencyError

PORTRAIT_SIZE: Final = (1200, 1600)
HARDWARE_SIZE: Final = (1600, 1200)
COMPACT_HARDWARE_SIZE: Final = (800, 480)
SUPPORTED_HARDWARE_SIZES: Final = frozenset({HARDWARE_SIZE, COMPACT_HARDWARE_SIZE})
ROTATION_DEGREES: Final = 90
PAPER_COLOR: Final = (238, 222, 184)


def slugify(value: str) -> str:
    chars: list[str] = []
    previous_dash = False
    for char in value.lower():
        if char.isalnum():
            chars.append(char)
            previous_dash = False
        elif not previous_dash:
            chars.append("-")
            previous_dash = True
    return "".join(chars).strip("-")


def prepare_uploaded_image(
    source_path: Path,
    output_dir: Path,
    *,
    paper_color: tuple[int, int, int] = PAPER_COLOR,
) -> tuple[Path, Path]:
    try:
        from PIL import Image, ImageOps
    except ModuleNotFoundError as exc:
        raise MissingDependencyError("Pillow is required to prepare images") from exc

    if not source_path.exists():
        raise FileNotFoundError(source_path)

    output_dir.mkdir(parents=True, exist_ok=True)
    image = Image.open(source_path).convert("RGB")
    portrait = Image.new("RGB", PORTRAIT_SIZE, paper_color)
    fitted = ImageOps.contain(image, PORTRAIT_SIZE, Image.Resampling.LANCZOS)
    portrait.paste(
        fitted,
        (
            (PORTRAIT_SIZE[0] - fitted.width) // 2,
            (PORTRAIT_SIZE[1] - fitted.height) // 2,
        ),
    )

    portrait_path = output_dir / f"{source_path.stem}-portrait.png"
    display_path = output_dir / f"{source_path.stem}-display.png"
    portrait.save(portrait_path)
    portrait.rotate(ROTATION_DEGREES, expand=True).save(display_path)
    return portrait_path, display_path


def prepare_generated_plate(
    source_path: Path,
    portrait_path: Path,
    display_path: Path,
    *,
    paper_color: tuple[int, int, int] = PAPER_COLOR,
) -> None:
    try:
        from PIL import Image, ImageOps
    except ModuleNotFoundError as exc:
        raise MissingDependencyError("Pillow is required to prepare generated plates") from exc

    if source_path.is_symlink() or not source_path.is_file():
        raise GenerationError("The generated plate image was not written")
    try:
        with Image.open(source_path) as source:
            source.load()
            rgba = source.convert("RGBA")
        # A fresh canvas carries no colour profile or text metadata into the
        # plate, and transparency lands on paper rather than black.
        canvas = Image.new("RGB", rgba.size, paper_color)
        canvas.paste(rgba, mask=rgba.getchannel("A"))
        image = ImageOps.fit(canvas, PORTRAIT_SIZE, method=Image.Resampling.LANCZOS)
        portrait_path.parent.mkdir(parents=True, exist_ok=True)
        image.save(portrait_path, format="PNG")
        display = image.rotate(ROTATION_DEGREES, expand=True)
        if display.size != HARDWARE_SIZE:
            raise GenerationError(
                f"Rotated plate size {display.size} does not match {HARDWARE_SIZE}"
            )
        display.save(display_path, format="PNG")
    except GenerationError:
        raise
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
        raise GenerationError("The generated plate image could not be prepared") from exc
