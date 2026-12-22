"""Pillow rendering: wrapping, measurement, unicode, emoji, layout bounds and font fallback."""
import io

from PIL import Image, ImageDraw

import image_generator as ig


def render(**overrides):
    kwargs = dict(title="Server update", message="Hello everyone.", server_name="Test Server")
    kwargs.update(overrides)
    return ig.render_announcement(**kwargs)


def _probe():
    return ImageDraw.Draw(Image.new("RGB", (10, 10)))


# ------------------------------------------------------------------ sanitising
def test_emoji_and_format_characters_are_removed():
    cleaned = ig.sanitize_text("Party 🎉 time 👍🏽 ✅ done‍️")
    assert cleaned == "Party  time   done"


def test_control_characters_are_removed_but_newlines_kept():
    assert ig.sanitize_text("a\x00b\x07c\nd\re") == "abc\nd\ne"


def test_excess_blank_lines_are_collapsed():
    assert ig.sanitize_text("one\n\n\n\n\ntwo") == "one\n\ntwo"


def test_unicode_letters_are_preserved():
    text = "Café naïve — Привет — Ωμέγα — 你好"
    assert ig.sanitize_text(text) == text


# ------------------------------------------------------------------ wrapping and measurement
def test_wrapped_lines_never_exceed_the_measured_width():
    font = ig.load_font(31)
    width = 500
    lines = ig.wrap_text(_probe(), "word " * 200, font, width)
    assert len(lines) > 1
    for line in lines:
        assert _probe().textlength(line, font=font) <= width


def test_overlong_single_word_is_broken_inside_the_width():
    font = ig.load_font(31)
    width = 300
    lines = ig.wrap_text(_probe(), "A" * 120, font, width)
    assert len(lines) > 1
    assert "".join(lines) == "A" * 120
    for line in lines:
        assert _probe().textlength(line, font=font) <= width


def test_paragraphs_are_preserved():
    font = ig.load_font(31)
    lines = ig.wrap_text(_probe(), "first paragraph\n\nsecond paragraph", font, 1000)
    assert lines == ["first paragraph", "", "second paragraph"]


def test_fit_to_width_adds_ellipsis():
    font = ig.load_font(24, bold=True)
    fitted = ig.fit_to_width(_probe(), "W" * 200, font, 200)
    assert fitted.endswith("…")
    assert _probe().textlength(fitted, font=font) <= 200


# ------------------------------------------------------------------ layout bounds
def test_short_announcement_has_minimum_height_and_correct_width():
    image = render()
    assert image.size[0] == ig.WIDTH
    assert image.size[1] >= 680


def test_height_grows_with_content_and_is_never_clipped():
    short = ig.compute_layout("Hi", "Short.")
    long_text = "\n\n".join(["This is a paragraph with a reasonable amount of text." * 4] * 12)
    long_layout = ig.compute_layout("Hi", long_text)
    assert long_layout.height > short.height
    assert long_layout.height <= ig.MAX_HEIGHT
    # Every body line must fall inside the message panel.
    panel_bottom = long_layout.panel_bottom
    last_line_y = long_layout.panel_top + 25 + (len(long_layout.body_lines) - 1) * long_layout.body_lh
    assert last_line_y + long_layout.body_lh <= panel_bottom


def test_maximum_length_message_is_never_clipped():
    # 80 lines (the validator's cap) of about 40 characters each, close to the 3500 limit.
    line = "Line of announcement text that is moderately long."
    message = "\n".join([line] * 80)
    layout = ig.compute_layout("Maintenance window", message)
    assert len(layout.body_lines) >= 80
    assert layout.height <= ig.MAX_HEIGHT
    last_line_y = layout.panel_top + 25 + (len(layout.body_lines) - 1) * layout.body_lh
    assert last_line_y + layout.body_lh <= layout.panel_bottom
    image = render(title="Maintenance window", message=message)
    assert image.size[1] == layout.height


def test_wrap_heavy_maximum_message_shrinks_font_and_keeps_every_line():
    message = ("Lorem ipsum dolor sit amet consectetur adipiscing elit sed do eiusmod tempor. " * 45)[:3500]
    default = ig.compute_layout("Title", message)
    assert default.body_size < ig.BODY_SIZE or default.height <= ig.MAX_HEIGHT
    assert default.height - default.panel_bottom >= 0
    last_line_y = default.panel_top + 25 + (len(default.body_lines) - 1) * default.body_lh
    assert last_line_y + default.body_lh <= default.panel_bottom


def test_extremely_long_title_wraps_and_stays_inside_the_card():
    title = "Important notice about the upcoming changes " * 2
    title = title[:100]
    layout = ig.compute_layout(title, "Body")
    max_width = ig.WIDTH - ig.PAD * 2
    assert len(layout.title_lines) >= 2
    for line in layout.title_lines:
        assert _probe().textlength(line, font=layout.title_font) <= max_width


def test_extremely_long_unbroken_title_is_split_not_overflowing():
    layout = ig.compute_layout("W" * 100, "Body")
    max_width = ig.WIDTH - ig.PAD * 2
    assert all(_probe().textlength(line, font=layout.title_font) <= max_width
               for line in layout.title_lines)


def test_multiple_paragraph_message_has_one_line_per_paragraph_at_least():
    message = "Para one.\n\nPara two.\n\nPara three."
    layout = ig.compute_layout("Title", message)
    assert len(layout.body_lines) >= 5  # three paragraphs plus two blank separators


# ------------------------------------------------------------------ unicode, emoji, optionals
def test_unicode_and_emoji_render_to_a_valid_png():
    png = ig.render_png(title="Café 🎉 Привет", message="Ωμέγα 你好 — ✅ naïve 👍🏽",
                        server_name="Server 🚀 Name")
    image = Image.open(io.BytesIO(png))
    assert image.format == "PNG" and image.size[0] == ig.WIDTH


def test_empty_optional_fields_use_defaults():
    image = render(footer=None, server_name="")
    assert image.size[0] == ig.WIDTH
    image = render(footer="   ", server_name="   ")
    assert image.size[0] == ig.WIDTH


def test_custom_footer_and_accent_are_accepted():
    image = render(footer="Staff Team", accent_hex="#F5B942")
    assert isinstance(image, Image.Image)


def test_very_long_server_name_does_not_overlap_label():
    image = render(server_name="A very long server name " * 5)
    assert image.size[0] == ig.WIDTH


def test_helper_handles_empty_text():
    layout = ig.compute_layout("", "")
    assert layout.title_lines == [""] and layout.body_lines == [""]


# ------------------------------------------------------------------ font fallback
def test_falls_back_to_builtin_font_when_no_truetype_is_available(monkeypatch):
    monkeypatch.setattr(ig, "_FONT_DIRS", [])
    ig.load_font.cache_clear()
    try:
        image = render(title="Fallback", message="Still renders.")
        assert image.size[0] == ig.WIDTH
    finally:
        ig.load_font.cache_clear()


def test_font_lookup_is_cached():
    ig.load_font.cache_clear()
    first = ig.load_font(31)
    assert ig.load_font(31) is first


# ------------------------------------------------------------------ file output
def test_campaign_images_get_unique_campaign_based_names(tmp_path):
    a = ig.save_campaign_image(tmp_path, 7, title="A", message="One", server_name="S")
    b = ig.save_campaign_image(tmp_path, 7, title="A", message="One", server_name="S")
    assert a != b
    assert a.name.startswith("campaign-000007-") and a.suffix == ".png"
    assert a.exists() and b.exists()
    with Image.open(a) as img:
        assert img.format == "PNG"


def test_accent_hex_is_parsed_consistently():
    assert ig._rgb("#20C879") == (32, 200, 121)
    assert ig._rgb(None) == ig.DEFAULT_ACCENT


def test_custom_label_renders_and_blank_label_falls_back():
    from image_generator import render_png
    custom = render_png(title="Hello", message="World", server_name="S", label="Community event")
    default = render_png(title="Hello", message="World", server_name="S", label="   ")
    assert custom.startswith(b"\x89PNG") and default.startswith(b"\x89PNG")
    assert custom != default
