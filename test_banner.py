"""Banner images attached to panel embeds."""
import io

import pytest
from PIL import Image

from banner_image import HEIGHT, WIDTH, clean_banner_text, render_banner


def _size(data: bytes):
    return Image.open(io.BytesIO(data)).size


@pytest.mark.parametrize("title", [
    "Commands", "", "A" * 300, "<a:sparklesxx:1576633835523678258> Dashboard ✨", "日本語のタイトル",
])
def test_banner_always_renders_at_fixed_size(title):
    data = render_banner(title, "Admin panel", "#8B5CF6")
    assert data.startswith(b"\x89PNG")
    assert _size(data) == (WIDTH, HEIGHT)


def test_custom_emoji_markup_is_removed_from_text():
    assert clean_banner_text("<:yesxx:1576634418452365442> Done", "x") == "Done"
    assert clean_banner_text("✨", "Fallback") == "Fallback"


def test_bad_colour_falls_back_to_default():
    assert render_banner("T", "K", "not-a-colour").startswith(b"\x89PNG")


def test_same_input_is_cached():
    assert render_banner("Same", "K", "#20C879") is render_banner("Same", "K", "#20C879")
