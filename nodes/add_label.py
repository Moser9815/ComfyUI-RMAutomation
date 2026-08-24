"""
RMAddLabel - draws a text label bar onto an image, or concatenates one alongside it.

Replaces the single node we used from KJNodes so that pack no longer has to be installed.
Widget names match the original (text_x, text_y, height, font_size, font_color, label_color,
font, text, direction, caption) so existing workflows rewire with minimal fuss.

Two deliberate differences from the original:

1. 'left'/'right' actually work. The original rendered the bar at the image's *width* and then
   called torch.rot90(batch, 3, (2, 3)) - dims 2 and 3 of a [B, H, W, C] tensor are width and
   channels, so it rotated width against the colour channels - followed by a permute that left
   the tensor in [B, C, H, W]. The result could not concatenate with the source image unless it
   happened to be square. Here the bar is rendered with its long axis equal to the image height
   and rotated on the (1, 2) axes, so vertical labels are correct at any aspect ratio.

2. Fonts come from this pack's fonts/ folder *and* the system font directory, so a clean install
   has usable fonts without anyone dropping files in first.
"""

import os
import numpy as np
import torch
from PIL import Image, ImageDraw, ImageFont, ImageColor

import folder_paths

SCRIPT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FONTS_DIR = os.path.join(SCRIPT_DIR, "fonts")

# Where to look for fonts, in priority order. The pack's own folder wins so a workflow can
# ship a specific face; the OS folder is the fallback that makes a clean install usable.
_SYSTEM_FONT_DIRS = [
    os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts"),
    os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "Windows", "Fonts"),
    "/usr/share/fonts",
    "/Library/Fonts",
    os.path.expanduser("~/.fonts"),
]

_FONT_EXTS = (".ttf", ".otf", ".ttc")

try:
    os.makedirs(FONTS_DIR, exist_ok=True)
    folder_paths.add_model_folder_path("rm_fonts", FONTS_DIR)
except Exception:
    # Non-fatal: we fall back to scanning FONTS_DIR directly.
    pass


def _walk_fonts(directory):
    """Font filenames directly inside `directory`. Not recursive - system font folders are flat
    and recursing into /usr/share/fonts on Linux would enumerate thousands of files."""
    found = []
    try:
        for name in os.listdir(directory):
            if name.lower().endswith(_FONT_EXTS):
                found.append(name)
    except (OSError, PermissionError):
        pass
    return found


def list_fonts():
    """Names offered in the dropdown. Pack fonts first, then system fonts, deduped."""
    names = []
    seen = set()
    for directory in [FONTS_DIR] + _SYSTEM_FONT_DIRS:
        if not directory or not os.path.isdir(directory):
            continue
        for name in sorted(_walk_fonts(directory)):
            key = name.lower()
            if key not in seen:
                seen.add(key)
                names.append(name)
    # A non-empty list is required or the widget renders as an unusable empty combo.
    return names or ["<no fonts found>"]


def resolve_font_path(font_name):
    """Map a dropdown entry back to a path. Returns None if it can't be found, in which case
    the caller falls back to PIL's built-in bitmap font rather than failing the prompt."""
    if not font_name or font_name == "<no fonts found>":
        return None
    try:
        path = folder_paths.get_full_path("rm_fonts", font_name)
        if path and os.path.isfile(path):
            return path
    except Exception:
        pass
    for directory in [FONTS_DIR] + _SYSTEM_FONT_DIRS:
        if not directory:
            continue
        candidate = os.path.join(directory, font_name)
        if os.path.isfile(candidate):
            return candidate
    return None


def load_font(font_name, font_size):
    path = resolve_font_path(font_name)
    if path:
        try:
            return ImageFont.truetype(path, font_size)
        except Exception:
            pass
    try:
        # Keeps text legible at the requested size instead of PIL's fixed ~11px default.
        return ImageFont.load_default(size=font_size)
    except TypeError:
        return ImageFont.load_default()


def string_to_color(color_string, default=(0, 0, 0)):
    """Accepts a CSS name ('white'), hex ('#RRGGBB' / '#RRGGBBAA'), or comma-separated
    channels in either 0-255 or 0.0-1.0 form. Returns an RGB or RGBA tuple."""
    if not isinstance(color_string, str):
        return default
    value = color_string.strip()
    if not value:
        return default

    if "," in value:
        try:
            parts = [float(c.strip()) for c in value.split(",")]
        except ValueError:
            return default
        if not parts:
            return default
        # All channels within 0-1 means normalised floats - but a literal "1,1,1" is
        # ambiguous, and treating it as near-black rather than white is the safer read
        # only if any channel is fractional. Require a fraction to trigger scaling.
        if all(0.0 <= p <= 1.0 for p in parts) and any(p != int(p) for p in parts):
            parts = [p * 255.0 for p in parts]
        return tuple(max(0, min(255, int(round(p)))) for p in parts[:4])

    try:
        return ImageColor.getrgb(value)
    except ValueError:
        return default


def _text_width(font, text):
    try:
        bbox = font.getbbox(text)
        return bbox[2] - bbox[0]
    except Exception:
        try:
            return font.getlength(text)
        except Exception:
            return len(text) * max(1, getattr(font, "size", 10) // 2)


def wrap_lines(text, font, max_width):
    """Greedy word wrap. Blank lines are preserved so multi-paragraph captions keep shape.
    A single word wider than max_width is left long rather than split mid-word."""
    lines = []
    for raw_line in str(text).split("\n"):
        if raw_line.strip() == "":
            lines.append("")
            continue
        current = []
        for word in raw_line.split():
            candidate = " ".join(current + [word]) if current else word
            if _text_width(font, candidate) <= max_width or not current:
                current.append(word)
            else:
                lines.append(" ".join(current))
                current = [word]
        if current:
            lines.append(" ".join(current))
    return lines or [""]


class RMAddLabel:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE",),
                "text": ("STRING", {"default": "Text", "multiline": True}),
                "direction": (["up", "down", "left", "right", "overlay"], {"default": "up"}),
                "height": ("INT", {"default": 48, "min": -1, "max": 4096, "step": 1}),
                "font": (list_fonts(),),
                "font_size": ("INT", {"default": 32, "min": 1, "max": 4096, "step": 1}),
                "font_color": ("STRING", {"default": "white"}),
                "label_color": ("STRING", {"default": "black"}),
                "text_x": ("INT", {"default": 10, "min": 0, "max": 4096, "step": 1}),
                "text_y": ("INT", {"default": 2, "min": 0, "max": 4096, "step": 1}),
            },
            "optional": {
                "caption": ("STRING", {"default": "", "forceInput": True}),
            },
        }

    RETURN_TYPES = ("IMAGE",)
    RETURN_NAMES = ("image",)
    FUNCTION = "add_label"
    CATEGORY = "RMAutomation/image"
    DESCRIPTION = (
        "Renders a text label and joins it to the image (up/down/left/right), or draws it "
        "straight onto the image (overlay).\n\n"
        "height = -1 auto-sizes the bar to the wrapped text. Note that any direction other "
        "than 'overlay' changes the output dimensions.\n\n"
        "Fonts are read from this pack's fonts/ folder and from the system font directory.\n\n"
        "Connect 'caption' to label each image in a batch differently; one caption per image."
    )

    def add_label(self, image, text, direction, height, font, font_size,
                  font_color, label_color, text_x, text_y, caption=""):
        batch_size, img_h, img_w, channels = image.shape
        mode = "RGBA" if channels == 4 else "RGB"

        loaded_font = load_font(font, font_size)

        fg = string_to_color(font_color, (255, 255, 255))
        bg = string_to_color(label_color, (0, 0, 0))
        # PIL needs the tuple arity to match the image mode.
        if mode == "RGBA":
            fg = tuple(fg[:3]) + (fg[3] if len(fg) > 3 else 255,)
            bg = tuple(bg[:3]) + (bg[3] if len(bg) > 3 else 255,)
        else:
            fg, bg = tuple(fg[:3]), tuple(bg[:3])

        vertical = direction in ("left", "right")
        # For a side bar the text runs along the image's height, so that is what we wrap to.
        long_axis = img_h if vertical else img_w
        wrap_width = max(1, long_axis - 2 * text_x)

        captions = self._resolve_captions(caption, text, batch_size)

        rendered = []
        for idx in range(batch_size):
            lines = wrap_lines(captions[idx], loaded_font, wrap_width)

            if direction == "overlay":
                frame = image[idx].detach().cpu().numpy()
                pil = Image.fromarray((np.clip(frame, 0.0, 1.0) * 255).astype(np.uint8), mode)
                draw = ImageDraw.Draw(pil)
                y = text_y
                for line in lines:
                    try:
                        draw.text((text_x, y), line, font=loaded_font, fill=fg, features=["-liga"])
                    except Exception:
                        draw.text((text_x, y), line, font=loaded_font, fill=fg)
                    y += font_size
                rendered.append(self._to_tensor(pil))
                continue

            if height == -1:
                margin = 8
                thickness = max(1, text_y + len(lines) * font_size + margin)
            else:
                thickness = max(1, height)

            bar = Image.new(mode, (long_axis, thickness), bg)
            draw = ImageDraw.Draw(bar)
            y = text_y
            for line in lines:
                try:
                    draw.text((text_x, y), line, font=loaded_font, fill=fg, features=["-liga"])
                except Exception:
                    draw.text((text_x, y), line, font=loaded_font, fill=fg)
                y += font_size
            rendered.append(self._to_tensor(bar))

        bars = torch.cat(rendered, dim=0).to(image.device, dtype=image.dtype)

        if direction == "overlay":
            return (bars,)

        if direction == "down":
            return (torch.cat((image, bars), dim=1),)
        if direction == "up":
            return (torch.cat((bars, image), dim=1),)

        # Vertical: bars are [B, thickness, img_h, C]; rotate on the height/width axes so they
        # become [B, img_h, thickness, C] and match the image's height for concatenation.
        # k=1 (counter-clockwise) reads bottom-to-top on the left; k=3 reads top-to-bottom.
        bars = torch.rot90(bars, 1 if direction == "left" else 3, (1, 2)).contiguous()
        if direction == "left":
            return (torch.cat((bars, image), dim=2),)
        return (torch.cat((image, bars), dim=2),)

    @staticmethod
    def _resolve_captions(caption, text, batch_size):
        """Per-image captions when connected, otherwise the text widget for every image."""
        if caption is None or (isinstance(caption, str) and caption == ""):
            return [text] * batch_size
        if isinstance(caption, str):
            return [caption] * batch_size
        items = list(caption)
        if len(items) == 1:
            return items * batch_size
        if len(items) != batch_size:
            raise ValueError(
                f"RMAddLabel: got {len(items)} captions for {batch_size} images. "
                "Supply one caption per image, a single caption, or leave it unconnected."
            )
        return items

    @staticmethod
    def _to_tensor(pil_image):
        return torch.from_numpy(
            np.array(pil_image).astype(np.float32) / 255.0
        ).unsqueeze(0)


NODE_CLASS_MAPPINGS = {
    "RMAddLabel": RMAddLabel,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "RMAddLabel": "RM Add Label",
}
