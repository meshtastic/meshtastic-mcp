# SPDX-FileCopyrightText: Meshtastic contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Frame reassembly, validation and PNG encoding for `display_mirror`.

Everything here is pure — no device, no serial port. The hostile-input cases
are the point: `total_size` and the rect geometry are device-controlled, so
each one must be rejected before anything is allocated.
"""

from __future__ import annotations

import contextlib
import struct
import types
import zlib

import pytest

from meshtastic_mcp import display_mirror as dm
from meshtastic_mcp.tools import core as tools_core

# ── wire helpers ───────────────────────────────────────────────────────────


def _bytes_field(number: int, payload: bytes) -> bytes:
    """Wire type 2: tag, then length, then the bytes."""
    return dm._encode_varint((number << 3) | 2) + dm._encode_varint(len(payload)) + payload


def _frame(
    *,
    width: int,
    height: int,
    fmt: int,
    total: int,
    data: bytes,
    offset: int = 0,
    frame_id: int = 1,
    rect: tuple[int, int, int, int] | None = None,
) -> bytes:
    """Encode a DisplayFrame the way the firmware does."""
    out = dm.encode_varint_field(dm._F_WIDTH, width)
    out += dm.encode_varint_field(dm._F_HEIGHT, height)
    out += dm.encode_varint_field(dm._F_FORMAT, fmt)
    out += dm.encode_varint_field(dm._F_FRAME_ID, frame_id)
    out += dm.encode_varint_field(dm._F_OFFSET, offset)
    out += dm.encode_varint_field(dm._F_TOTAL_SIZE, total)
    out += _bytes_field(dm._F_DATA, data)
    if rect is not None:
        x, y, w, h = rect
        out += dm.encode_varint_field(dm._F_RECT_X, x)
        out += dm.encode_varint_field(dm._F_RECT_Y, y)
        out += dm.encode_varint_field(dm._F_RECT_WIDTH, w)
        out += dm.encode_varint_field(dm._F_RECT_HEIGHT, h)
    return out


def _rect_frame(
    width: int, height: int, rect: tuple[int, int, int, int], pixels: bytes, **kw
) -> bytes:
    _, _, w, h = rect
    return _frame(
        width=width,
        height=height,
        fmt=dm.FORMAT_RGB565,
        total=kw.pop("total", w * h * 2),
        data=kw.pop("data", pixels),
        rect=rect,
        **kw,
    )


def _le565(value: int) -> bytes:
    return bytes((value & 0xFF, (value >> 8) & 0xFF))


RED = 0xF800
GREEN = 0x07E0


# ── protobuf codec ─────────────────────────────────────────────────────────


def test_varint_round_trip_across_byte_boundaries() -> None:
    for value in (0, 1, 127, 128, 300, 16383, 16384, 2**31):
        encoded = dm.encode_varint_field(5, value)
        assert dm.field(dm.parse_fields(encoded), 5) == value


def test_parse_fields_keeps_repeated_and_unknown_fields() -> None:
    buf = (
        dm.encode_varint_field(1, 7) + dm.encode_varint_field(1, 9) + dm.encode_varint_field(99, 3)
    )
    fields = dm.parse_fields(buf)
    assert fields[1] == [7, 9]
    assert dm.field(fields, 99) == 3
    assert dm.field(fields, 42, "fallback") == "fallback"


@pytest.mark.parametrize(
    "buf",
    [
        b"\xff",  # varint that never terminates
        b"\x0a\x05ab",  # length-delimited claiming more than it carries
        b"\x1f",  # wire type 7 is not a thing
    ],
)
def test_parse_fields_rejects_malformed_input(buf: bytes) -> None:
    with pytest.raises(ValueError):
        dm.parse_fields(buf)


def test_admin_request_frame_sets_the_one_shot_verb() -> None:
    fields = dm.parse_fields(dm.admin_request_frame())
    assert dm.field(fields, dm.ADMIN_GET_DISPLAY_FRAME_REQUEST) == 1


# ── PNG ────────────────────────────────────────────────────────────────────


def test_write_png_is_decodable_and_carries_the_pixels() -> None:
    rgb = bytes([255, 0, 0, 0, 255, 0, 0, 0, 255, 255, 255, 255])
    png = dm.write_png(2, 2, rgb)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"

    width, height, depth, colour = struct.unpack(">IIBB", png[16:26])
    assert (width, height, depth, colour) == (2, 2, 8, 2)

    idat = png[png.index(b"IDAT") + 4 : png.rindex(b"IEND") - 8]
    raw = zlib.decompress(idat)
    # One filter byte per row, then the row's RGB triples.
    assert raw == b"\x00" + rgb[:6] + b"\x00" + rgb[6:]


def test_rgb565_expands_to_full_range_endpoints() -> None:
    assert dm.rgb565_to_rgb(0x0000) == b"\x00\x00\x00"
    assert dm.rgb565_to_rgb(0xFFFF) == b"\xff\xff\xff"
    assert dm.rgb565_to_rgb(RED) == b"\xff\x00\x00"


# ── MONO_VLSB ──────────────────────────────────────────────────────────────


def test_mono_frame_lights_the_expected_pixels() -> None:
    # 8x8: one page, bit 0 of every byte = the top row lit.
    canvas = dm._MirrorCanvas()
    canvas.handle(_frame(width=8, height=8, fmt=dm.FORMAT_MONO_VLSB, total=8, data=b"\x01" * 8))

    assert canvas.complete
    assert (canvas.width, canvas.height, canvas.frames) == (8, 8, 1)
    rgb = canvas.render()
    assert rgb is not None
    assert rgb[:24] == b"\xff\xff\xff" * 8  # row 0 lit
    assert rgb[24:48] == b"\x00\x00\x00" * 8  # row 1 dark


def test_eink_mono_frame_renders_set_pixels_black_on_white() -> None:
    canvas = dm._MirrorCanvas()
    canvas.eink = True
    canvas.handle(_frame(width=8, height=8, fmt=dm.FORMAT_MONO_VLSB, total=8, data=b"\x01" * 8))

    rgb = canvas.render()
    assert rgb is not None
    assert rgb[:24] == b"\x00\x00\x00" * 8  # row 0 set, painted black
    assert rgb[24:48] == b"\xff\xff\xff" * 8  # row 1 clear, the white page


def test_mono_height_not_a_multiple_of_eight_still_rounds_up_to_whole_pages() -> None:
    # 8x12 needs 2 pages (16 bytes), not 12 — the validator and the renderer
    # must agree, or a legitimate frame is rejected.
    canvas = dm._MirrorCanvas()
    canvas.handle(_frame(width=8, height=12, fmt=dm.FORMAT_MONO_VLSB, total=16, data=b"\xff" * 16))
    assert canvas.complete
    assert (canvas.width, canvas.height) == (8, 12)


def test_mono_reassembles_across_chunks() -> None:
    canvas = dm._MirrorCanvas()
    canvas.handle(_frame(width=8, height=8, fmt=dm.FORMAT_MONO_VLSB, total=8, data=b"\x01" * 4))
    assert not canvas.complete  # half a frame is not a frame
    canvas.handle(
        _frame(width=8, height=8, fmt=dm.FORMAT_MONO_VLSB, total=8, data=b"\x01" * 4, offset=4)
    )
    assert canvas.complete


def test_mono_480x320_tft_frame_is_accepted() -> None:
    # A 3.5" 480x320 TFT under BaseUI (Makerfabs Nomad) sends 19200 B, above the old 16384 B cap,
    # in chunks no larger than DisplayFrame.data.
    width, height = 480, 320
    total = width * height // 8
    canvas = dm._MirrorCanvas()
    for offset in range(0, total, 200):
        size = min(200, total - offset)
        canvas.handle(
            _frame(
                width=width,
                height=height,
                fmt=dm.FORMAT_MONO_VLSB,
                total=total,
                data=b"\x01" * size,
                offset=offset,
            )
        )
    assert canvas.complete
    assert (canvas.width, canvas.height, canvas.frames) == (width, height, 1)


def test_mono_frame_beyond_the_firmware_16_bit_size_is_rejected() -> None:
    # 1024x1024 fits the panel-edge bound but is 131072 B, more than the firmware can ever send.
    canvas = dm._MirrorCanvas()
    canvas.handle(
        _frame(width=1024, height=1024, fmt=dm.FORMAT_MONO_VLSB, total=131072, data=b"\x00" * 8)
    )
    assert not canvas.complete


def test_mono_size_must_match_the_declared_geometry() -> None:
    canvas = dm._MirrorCanvas()
    # 8x8 is 8 bytes; a frame claiming 9 is lying about one of the three.
    canvas.handle(_frame(width=8, height=8, fmt=dm.FORMAT_MONO_VLSB, total=9, data=b"\x01" * 9))
    assert not canvas.complete


def test_mono_rejects_zero_dimensions() -> None:
    canvas = dm._MirrorCanvas()
    canvas.handle(_frame(width=0, height=8, fmt=dm.FORMAT_MONO_VLSB, total=0, data=b""))
    assert not canvas.complete


def test_mono_continuation_with_transposed_geometry_drops_the_partial_frame() -> None:
    # 16x8 and 8x16 are both 16 bytes, so only the latched geometry tells them apart.
    canvas = dm._MirrorCanvas()
    canvas.handle(_frame(width=16, height=8, fmt=dm.FORMAT_MONO_VLSB, total=16, data=b"\x01" * 8))
    canvas.handle(
        _frame(width=8, height=16, fmt=dm.FORMAT_MONO_VLSB, total=16, data=b"\x01" * 8, offset=8)
    )
    assert not canvas.complete


@pytest.mark.parametrize("fmt", [0, 3])
def test_unspecified_or_unknown_format_is_dropped(fmt: int) -> None:
    canvas = dm._MirrorCanvas()
    canvas.handle(_frame(width=8, height=8, fmt=fmt, total=8, data=b"\x01" * 8))
    assert not canvas.complete


# ── RGB565 dirty rects ─────────────────────────────────────────────────────


def test_rect_composites_at_its_offset_and_leaves_the_rest_untouched() -> None:
    canvas = dm._MirrorCanvas()
    canvas.handle(_rect_frame(4, 4, (1, 1, 2, 2), _le565(RED) * 4))

    assert canvas.complete
    assert (canvas.width, canvas.height, canvas.rects) == (4, 4, 1)
    assert canvas.rgb is not None
    rgb = canvas.rgb

    def px(x: int, y: int) -> bytes:
        start = (y * 4 + x) * 3
        return bytes(rgb[start : start + 3])

    assert px(1, 1) == b"\xff\x00\x00"
    assert px(2, 2) == b"\xff\x00\x00"
    assert px(0, 0) == b"\x00\x00\x00"  # outside the rect
    assert px(3, 3) == b"\x00\x00\x00"


def test_successive_rects_accumulate_on_one_canvas() -> None:
    canvas = dm._MirrorCanvas()
    canvas.handle(_rect_frame(4, 4, (0, 0, 1, 1), _le565(RED)))
    canvas.handle(_rect_frame(4, 4, (3, 3, 1, 1), _le565(GREEN), frame_id=2))

    assert canvas.rects == 2
    assert canvas.rgb is not None
    assert bytes(canvas.rgb[0:3]) == b"\xff\x00\x00"  # the first rect survived
    assert bytes(canvas.rgb[45:48]) == b"\x00\xff\x00"


def test_rect_omitting_width_and_height_covers_the_whole_panel() -> None:
    # rect_width/rect_height == 0 means "all of this axis", not "empty".
    canvas = dm._MirrorCanvas()
    canvas.handle(
        _frame(
            width=2,
            height=2,
            fmt=dm.FORMAT_RGB565,
            total=8,
            data=_le565(GREEN) * 4,
            rect=(0, 0, 0, 0),
        )
    )
    assert canvas.complete
    assert canvas.rgb is not None
    assert bytes(canvas.rgb) == b"\x00\xff\x00" * 4


def test_rect_geometry_is_latched_at_offset_zero() -> None:
    """A continuation must not be able to transpose an in-flight blit."""
    canvas = dm._MirrorCanvas()
    pixels = _le565(RED) * 4
    canvas.handle(_rect_frame(4, 4, (0, 0, 2, 2), pixels[:4]))
    # Same frame_id and the expected offset, but claiming a different origin.
    canvas.handle(_rect_frame(4, 4, (2, 2, 2, 2), pixels[4:], offset=4))

    assert canvas.rects == 1
    assert canvas.rgb is not None
    # Blitted at the latched (0,0), so the far corner stayed black.
    assert bytes(canvas.rgb[0:3]) == b"\xff\x00\x00"
    assert bytes(canvas.rgb[45:48]) == b"\x00\x00\x00"


def test_out_of_sequence_chunk_drops_the_partial_rect() -> None:
    canvas = dm._MirrorCanvas()
    pixels = _le565(RED) * 4
    canvas.handle(_rect_frame(4, 4, (0, 0, 2, 2), pixels[:4]))
    canvas.handle(_rect_frame(4, 4, (0, 0, 2, 2), pixels[4:], offset=6))  # gap
    assert not canvas.complete


def test_continuation_must_match_the_buffer_allocated_at_offset_zero() -> None:
    """Not merely its own total_size claim — that is attacker-chosen too."""
    canvas = dm._MirrorCanvas()
    canvas.handle(_rect_frame(4, 4, (0, 0, 2, 2), _le565(RED) * 2))
    # Consistent within itself (8x1 rect = 16 bytes) but not the frame in flight.
    canvas.handle(_rect_frame(8, 4, (0, 0, 8, 1), _le565(GREEN) * 4, offset=4, total=16))
    assert not canvas.complete


@pytest.mark.parametrize(
    ("panel", "rect"),
    [
        ((4, 4), (3, 0, 2, 2)),  # runs off the right edge
        ((4, 4), (0, 3, 2, 2)),  # runs off the bottom
        ((4, 4), (0, 0, 8, 2)),  # wider than the panel
        ((4, 4), (65535, 0, 2, 2)),  # x + w would overflow a naive check
    ],
)
def test_rect_outside_the_panel_is_rejected(
    panel: tuple[int, int], rect: tuple[int, int, int, int]
) -> None:
    canvas = dm._MirrorCanvas()
    canvas.handle(_rect_frame(panel[0], panel[1], rect, _le565(RED) * (rect[2] * rect[3])))
    assert not canvas.complete


def test_rect_total_size_must_equal_its_geometry() -> None:
    canvas = dm._MirrorCanvas()
    # 2x2 RGB565 is 8 bytes; claiming 6 must not allocate or blit.
    canvas.handle(_rect_frame(4, 4, (0, 0, 2, 2), _le565(RED) * 3, total=6))
    assert not canvas.complete


def test_oversized_panel_is_rejected_before_allocating() -> None:
    canvas = dm._MirrorCanvas()
    edge = dm._MAX_PANEL_EDGE + 1
    canvas.handle(
        _frame(
            width=edge,
            height=edge,
            fmt=dm.FORMAT_RGB565,
            total=8,
            data=b"\x00" * 8,
            rect=(0, 0, 2, 2),
        )
    )
    assert not canvas.complete
    assert canvas.rgb is None


def test_undecodable_payload_is_dropped_not_raised() -> None:
    canvas = dm._MirrorCanvas()
    canvas.handle(b"\xff\xff\xff")
    assert not canvas.complete


# ── blank detection ────────────────────────────────────────────────────────


def test_blank_detects_any_single_colour_not_just_black() -> None:
    # An inverted or e-ink panel blanks to white, so "all black" is too narrow.
    assert dm._looks_blank(b"\x00\x00\x00" * 16)
    assert dm._looks_blank(b"\xff\xff\xff" * 16)
    assert not dm._looks_blank(b"\x00\x00\x00" * 15 + b"\xff\xff\xff")


# ── colour palette ─────────────────────────────────────────────────────────


def _region(x: int, y: int, w: int, h: int, on: int, off: int) -> bytes:
    body = (
        dm.encode_varint_field(dm._R_X, x)
        + dm.encode_varint_field(dm._R_Y, y)
        + dm.encode_varint_field(dm._R_WIDTH, w)
        + dm.encode_varint_field(dm._R_HEIGHT, h)
        + dm.encode_varint_field(dm._R_ON_COLOR, on)
        + dm.encode_varint_field(dm._R_OFF_COLOR, off)
    )
    return _bytes_field(dm._P_REGIONS, body)


def _palette(
    *,
    signature: int = 7,
    default_on: int = 0xFFFF,
    default_off: int = 0x0000,
    offset: int = 0,
    total: int = 1,
    regions: bytes = b"",
) -> bytes:
    return (
        dm.encode_varint_field(dm._P_SIGNATURE, signature)
        + dm.encode_varint_field(dm._P_DEFAULT_ON, default_on)
        + dm.encode_varint_field(dm._P_DEFAULT_OFF, default_off)
        + dm.encode_varint_field(dm._P_REGION_OFFSET, offset)
        + dm.encode_varint_field(dm._P_REGION_TOTAL, total)
        + regions
    )


def _mono_frame(signature: int = 7) -> bytes:
    # 8x8, every pixel set, naming the palette it was painted with.
    return _frame(
        width=8,
        height=8,
        fmt=dm.FORMAT_MONO_VLSB,
        total=8,
        data=b"\xff" * 8,
    ) + dm.encode_varint_field(dm._F_PALETTE_SIGNATURE, signature)


def test_palette_colorizes_set_pixels_inside_its_region() -> None:
    canvas = dm._MirrorCanvas()
    canvas.palette.handle(_palette(regions=_region(0, 0, 4, 8, RED, GREEN)))
    canvas.handle(_mono_frame())

    assert canvas.colorized
    rgb = canvas.render()
    assert rgb is not None
    assert rgb[0:3] == b"\xff\x00\x00"  # inside the region, pixel set -> on_color
    assert rgb[12:15] == b"\xff\xff\xff"  # outside it -> palette default_on


def test_palette_clear_pixels_take_the_region_off_colour() -> None:
    canvas = dm._MirrorCanvas()
    canvas.palette.handle(_palette(regions=_region(0, 0, 8, 8, RED, GREEN)))
    # Every pixel clear.
    canvas.handle(
        _frame(width=8, height=8, fmt=dm.FORMAT_MONO_VLSB, total=8, data=b"\x00" * 8)
        + dm.encode_varint_field(dm._F_PALETTE_SIGNATURE, 7)
    )
    rgb = canvas.render()
    assert rgb is not None
    assert rgb[0:3] == b"\x00\xff\x00"


def test_higher_indexed_region_wins_where_regions_overlap() -> None:
    # The proto's precedence rule: later table index overrides earlier.
    canvas = dm._MirrorCanvas()
    canvas.palette.handle(
        _palette(total=2, regions=_region(0, 0, 8, 8, RED, 0) + _region(0, 0, 4, 8, GREEN, 0))
    )
    canvas.handle(_mono_frame())
    rgb = canvas.render()
    assert rgb is not None
    assert rgb[0:3] == b"\x00\xff\x00"  # inside both -> the later region
    assert rgb[15:18] == b"\xff\x00\x00"  # inside only the first


def test_palette_arriving_after_the_frame_still_colorizes() -> None:
    """Rendering is deferred, so an interleaved palette is not missed."""
    canvas = dm._MirrorCanvas()
    canvas.handle(_mono_frame())
    canvas.palette.handle(_palette(regions=_region(0, 0, 8, 8, RED, 0)))

    assert canvas.colorized
    rgb = canvas.render()
    assert rgb is not None
    assert rgb[0:3] == b"\xff\x00\x00"


def test_frame_naming_an_unheld_palette_renders_monochrome() -> None:
    canvas = dm._MirrorCanvas()
    canvas.palette.handle(_palette(signature=99, regions=_region(0, 0, 8, 8, RED, 0)))
    canvas.handle(_mono_frame(signature=7))  # references a different palette

    assert not canvas.colorized
    rgb = canvas.render()
    assert rgb is not None
    assert rgb[0:3] == b"\xff\xff\xff"


def test_frame_without_a_palette_signature_renders_monochrome() -> None:
    canvas = dm._MirrorCanvas()
    canvas.palette.handle(_palette(regions=_region(0, 0, 8, 8, RED, 0)))
    canvas.handle(_frame(width=8, height=8, fmt=dm.FORMAT_MONO_VLSB, total=8, data=b"\xff" * 8))

    assert not canvas.colorized  # signature 0 == device renders monochrome
    rgb = canvas.render()
    assert rgb is not None
    assert rgb[0:3] == b"\xff\xff\xff"


def test_half_received_palette_does_not_colorize() -> None:
    canvas = dm._MirrorCanvas()
    canvas.palette.handle(_palette(total=2, regions=_region(0, 0, 8, 8, RED, 0)))
    canvas.handle(_mono_frame())

    assert not canvas.palette.complete
    assert not canvas.colorized  # would colour some regions and not others


def test_palette_chunks_reassemble_in_order() -> None:
    canvas = dm._MirrorCanvas()
    canvas.palette.handle(_palette(total=2, regions=_region(0, 0, 8, 8, RED, 0)))
    canvas.palette.handle(_palette(total=2, offset=1, regions=_region(0, 0, 4, 8, GREEN, 0)))

    assert canvas.palette.complete
    assert len(canvas.palette.regions) == 2


def test_out_of_sequence_palette_chunk_discards_the_table() -> None:
    canvas = dm._MirrorCanvas()
    canvas.palette.handle(_palette(total=3, regions=_region(0, 0, 8, 8, RED, 0)))
    canvas.palette.handle(_palette(total=3, offset=2, regions=_region(0, 0, 4, 8, GREEN, 0)))

    assert not canvas.palette.complete
    assert canvas.palette.regions == []


def test_palette_chunk_for_a_different_signature_is_dropped() -> None:
    canvas = dm._MirrorCanvas()
    canvas.palette.handle(_palette(total=2, regions=_region(0, 0, 8, 8, RED, 0)))
    canvas.palette.handle(
        _palette(signature=8, total=2, offset=1, regions=_region(0, 0, 4, 8, GREEN, 0))
    )

    assert canvas.palette.regions == []


def test_palette_over_the_region_cap_is_rejected() -> None:
    canvas = dm._MirrorCanvas()
    canvas.palette.handle(
        _palette(total=dm._MAX_PALETTE_REGIONS + 1, regions=_region(0, 0, 8, 8, RED, 0))
    )
    assert canvas.palette.regions == []


# ── upscaling for documentation shots ──────────────────────────────────────


def test_upscale_is_a_no_op_at_factor_one() -> None:
    rgb = b"\xff\x00\x00\x00\xff\x00"
    assert dm.upscale(rgb, 2, 1, 1) == (rgb, 2, 1)


def test_upscale_replicates_each_pixel_into_a_block() -> None:
    # 2x1 red|green at 2x -> 4x2, every pixel doubled in both axes.
    rgb = b"\xff\x00\x00" + b"\x00\xff\x00"
    out, w, h = dm.upscale(rgb, 2, 1, 2)
    assert (w, h) == (4, 2)
    row = b"\xff\x00\x00" * 2 + b"\x00\xff\x00" * 2
    assert out == row * 2  # both output rows identical


def test_upscale_keeps_edges_hard() -> None:
    """Nearest-neighbour: no interpolated pixels between the two colours."""
    out, _, _ = dm.upscale(b"\x00\x00\x00" + b"\xff\xff\xff", 2, 1, 4)
    colours = {out[i : i + 3] for i in range(0, len(out), 3)}
    assert colours == {b"\x00\x00\x00", b"\xff\xff\xff"}


def test_truncated_fixed_width_field_is_rejected() -> None:
    # Field 1, wire type 5 (fixed32), but only two of its four bytes.
    with pytest.raises(ValueError, match="truncated fixed-width"):
        dm.parse_fields(b"\x0d\x01\x02")


def test_an_undecodable_region_drops_the_whole_table() -> None:
    palette = dm._Palette()
    good = _region(0, 0, 4, 8, RED, GREEN)
    bad = _bytes_field(dm._P_REGIONS, b"\x0d\x01")  # a truncated region
    palette.handle(_palette(total=2, regions=good + bad))

    assert palette.regions == []
    # The table restarts cleanly at offset 0 rather than accepting a chunk at the stale count.
    palette.handle(_palette(offset=1, total=2, regions=good))
    assert palette.regions == []


def test_capture_paths_stay_inside_the_capture_base(tmp_path, monkeypatch) -> None:

    monkeypatch.setenv("MESHTASTIC_MCP_CAPTURE_DIR", str(tmp_path))
    assert tools_core._capture_target("docs/01-home.png") == tmp_path / "docs" / "01-home.png"
    with pytest.raises(ValueError, match="inside"):
        tools_core._capture_target("../escape.png")
    with pytest.raises(ValueError, match="inside"):
        tools_core._capture_target("/etc/passwd.png")
    with pytest.raises(ValueError, match=r"\.png"):
        tools_core._capture_target("notes.txt")


# ── wake ───────────────────────────────────────────────────────────────────


def test_admin_input_event_matches_the_generated_encoding() -> None:
    from meshtastic.protobuf import admin_pb2  # type: ignore[import-untyped]

    expected = admin_pb2.AdminMessage()
    expected.send_input_event.event_code = 27
    assert dm.admin_input_event(27) == expected.SerializeToString()


class _FakeIface:
    """Answers a frame request with one 8x8 mono frame and records every admin payload."""

    def __init__(self) -> None:
        self.sent: list[bytes] = []
        self.myInfo = types.SimpleNamespace(my_node_num=1)
        display = types.SimpleNamespace(screen_on_secs=30)
        self.localNode = types.SimpleNamespace(localConfig=types.SimpleNamespace(display=display))

    def _handleFromRadio(self, payload: bytes, **kwargs) -> None:
        return None

    def sendData(self, payload: bytes, **kwargs) -> None:
        self.sent.append(payload)
        if payload == dm.admin_request_frame():
            frame = _frame(width=8, height=8, fmt=dm.FORMAT_MONO_VLSB, total=8, data=b"\x01" * 8)
            self._handleFromRadio(_bytes_field(dm.FROM_RADIO_DISPLAY_FRAME, frame))


@pytest.fixture
def fake_iface(monkeypatch) -> _FakeIface:
    from meshtastic_mcp import connection

    iface = _FakeIface()

    @contextlib.contextmanager
    def fake_connect(port=None, **kwargs):
        yield iface

    monkeypatch.setattr(connection, "connect", fake_connect)
    monkeypatch.setattr(dm, "_SETTLE_S", 0.0)
    monkeypatch.setattr(dm, "_WAKE_S", 0.0)
    monkeypatch.setattr(dm, "_QUIET_S", 0.01)
    return iface


def test_capture_presses_wake_once_on_its_own_connection_before_arming(fake_iface) -> None:
    result = dm.capture(port="fake", timeout_s=2, wake="BACK")

    assert result["frames"] == 1
    assert fake_iface.sent[:3] == [
        dm.admin_input_event(27),
        dm.admin_set_mirror(True),
        dm.admin_request_frame(),
    ]
    assert fake_iface.sent.count(dm.admin_input_event(27)) == 1
    assert fake_iface.sent[-1] == dm.admin_set_mirror(False)


def test_capture_without_wake_sends_no_input_event(fake_iface) -> None:
    dm.capture(port="fake", timeout_s=2)
    assert fake_iface.sent[:2] == [dm.admin_set_mirror(True), dm.admin_request_frame()]
    assert dm.admin_input_event(27) not in fake_iface.sent


def _eink_metadata():
    from meshtastic.protobuf import mesh_pb2  # type: ignore[import-untyped]

    meta = mesh_pb2.DeviceMetadata()
    meta.ParseFromString(_bytes_field(dm.METADATA_DISPLAY, dm.encode_varint_field(4, 4)))
    return meta


def _first_pixel(png: bytes) -> bytes:
    """Top-left RGB of a write_png image: one IDAT, filter byte then the row."""
    pos, idat = 8, b""
    while pos < len(png):
        (length,) = struct.unpack(">I", png[pos : pos + 4])
        if png[pos + 4 : pos + 8] == b"IDAT":
            idat += png[pos + 8 : pos + 8 + length]
        pos += 12 + length
    return zlib.decompress(idat)[1:4]


def test_capture_renders_an_eink_device_black_on_white(fake_iface) -> None:
    fake_iface.metadata = _eink_metadata()
    result = dm.capture(port="fake", timeout_s=2)

    assert result["panel_class"] == "EINK"
    assert _first_pixel(result["png"]) == b"\x00\x00\x00"  # row 0 is set


def test_capture_without_display_metadata_renders_white_on_black(fake_iface) -> None:
    result = dm.capture(port="fake", timeout_s=2)

    assert result["panel_class"] is None
    assert _first_pixel(result["png"]) == b"\xff\xff\xff"


def test_capture_rejects_an_unknown_wake_name_before_opening_the_port(fake_iface) -> None:
    with pytest.raises(ValueError, match="unknown event code"):
        dm.capture(port="fake", wake="NOT_A_KEY")
    assert fake_iface.sent == []


def test_admin_input_event_carries_touch_and_kb_fields_like_the_generated_encoding() -> None:
    from meshtastic.protobuf import admin_pb2  # type: ignore[import-untyped]

    expected = admin_pb2.AdminMessage()
    expected.send_input_event.event_code = 10
    expected.send_input_event.kb_char = 104
    expected.send_input_event.touch_x = 180
    expected.send_input_event.touch_y = 142
    assert dm.admin_input_event(10, 104, 180, 142) == expected.SerializeToString()


# ── DisplayInfo ────────────────────────────────────────────────────────────


def test_display_info_reads_the_field_the_released_bindings_do_not_know() -> None:
    from meshtastic.protobuf import mesh_pb2  # type: ignore[import-untyped]

    info = (
        dm.encode_varint_field(1, 320)
        + dm.encode_varint_field(2, 240)
        + dm.encode_varint_field(3, dm.FORMAT_RGB565)
        + dm.encode_varint_field(4, 3)
        + dm.encode_varint_field(5, 1)
    )
    wire = dm.encode_varint_field(2, 25) + _bytes_field(dm.METADATA_DISPLAY, info)
    meta = mesh_pb2.DeviceMetadata()
    meta.ParseFromString(wire)

    assert dm.display_info(meta) == {
        "width": 320,
        "height": 240,
        "format": "RGB565",
        "panel_class": "TFT",
        "has_touch": True,
    }


def test_display_info_is_none_without_the_field() -> None:
    from meshtastic.protobuf import mesh_pb2  # type: ignore[import-untyped]

    assert dm.display_info(mesh_pb2.DeviceMetadata(firmware_version="2.7.0")) is None
    assert dm.display_info(None) is None


def test_panel_class_comes_from_the_handshake_metadata() -> None:
    from meshtastic.protobuf import mesh_pb2  # type: ignore[import-untyped]

    meta = mesh_pb2.DeviceMetadata()
    meta.ParseFromString(_bytes_field(dm.METADATA_DISPLAY, dm.encode_varint_field(4, 4)))

    assert dm._panel_class(types.SimpleNamespace(metadata=meta)) == "EINK"
    assert dm._panel_class(types.SimpleNamespace(metadata=None)) is None
    assert dm._panel_class(object()) is None


# ── drive ──────────────────────────────────────────────────────────────────


def test_parse_steps_coerces_names_and_makes_file_safe_labels() -> None:
    steps = dm.parse_steps(
        [
            {"event": "DOWN"},
            {"event": "USER_PRESS", "touch_x": 20, "touch_y": 70, "label": "tap nodes/icon"},
            {"event": 255, "kb_char": ord("h")},
        ]
    )
    assert [s["event"] for s in steps] == [18, 28, 255]
    assert [s["label"] for s in steps] == ["01-down", "02-tap-nodes-icon", "03-255"]
    assert steps[1]["touch_x"] == 20 and steps[2]["kb_char"] == 104


@pytest.mark.parametrize(
    ("steps", "match"),
    [
        ([], "non-empty"),
        ([{"key": "DOWN"}], "'event'"),
        ([{"event": "DOWN", "extra": 1}], "unknown keys"),
        ([{"event": "NOT_A_KEY"}], "unknown event code"),
        ([{"event": "SELECT", "kb_char": 256}], "kb_char"),
        ([{"event": "USER_PRESS", "touch_x": 70000}], "touch"),
        ([{"event": "DOWN"}] * (dm.MAX_DRIVE_STEPS + 1), "at most"),
    ],
)
def test_parse_steps_rejects_bad_input_before_any_port_opens(steps, match) -> None:
    with pytest.raises(ValueError, match=match):
        dm.parse_steps(steps)


class _DrivenIface(_FakeIface):
    """Streams a new 8x8 mono frame on arm and on every key, lighting one more row each time."""

    def __init__(self) -> None:
        super().__init__()
        self.frame_id = 0

    def _emit(self, rows: int) -> None:
        self.frame_id += 1
        data = bytes([(1 << rows) - 1]) * 8
        frame = _frame(
            width=8, height=8, fmt=dm.FORMAT_MONO_VLSB, total=8, data=data, frame_id=self.frame_id
        )
        self._handleFromRadio(_bytes_field(dm.FROM_RADIO_DISPLAY_FRAME, frame))

    def sendData(self, payload: bytes, **kwargs) -> None:
        self.sent.append(payload)
        if payload == dm.admin_set_mirror(True):
            self._emit(1)
        elif dm.ADMIN_SEND_INPUT_EVENT in dm.parse_fields(payload):
            self._emit(min(self.frame_id + 1, 8))


def test_drive_snapshots_each_step_on_one_mirrored_connection(monkeypatch, tmp_path) -> None:
    from meshtastic_mcp import connection

    iface = _DrivenIface()

    @contextlib.contextmanager
    def fake_connect(port=None, **kwargs):
        yield iface

    monkeypatch.setattr(connection, "connect", fake_connect)
    for name in ("_SETTLE_S", "_WAKE_S"):
        monkeypatch.setattr(dm, name, 0.0)
    for name in ("_START_QUIET_S", "_STEP_QUIET_S"):
        monkeypatch.setattr(dm, name, 0.01)
    seen: list[str] = []

    results = dm.drive(
        "fake",
        dm.parse_steps([{"event": "DOWN"}, {"event": "USER_PRESS", "touch_x": 3, "touch_y": 4}]),
        tmp_path,
        on_step=lambda r: seen.append(r["label"]),
    )

    assert [r["label"] for r in results] == ["00-start", "01-down", "02-user-press"] == seen
    assert results[0]["changed_px"] is None
    assert all(r["changed_px"] == 8 for r in results[1:])  # one more lit row of 8 pixels
    assert all((tmp_path / f"{r['label']}.png").exists() for r in results)
    # one arm, one input per step, one disarm, and nothing else
    assert iface.sent[0] == dm.admin_set_mirror(True)
    assert iface.sent[1:3] == [dm.admin_input_event(18), dm.admin_input_event(28, 0, 3, 4)]
    assert iface.sent[-1] == dm.admin_set_mirror(False) and len(iface.sent) == 4


def test_drive_renders_an_eink_device_black_on_white(monkeypatch, tmp_path) -> None:
    from meshtastic_mcp import connection

    iface = _DrivenIface()
    iface.metadata = _eink_metadata()

    @contextlib.contextmanager
    def fake_connect(port=None, **kwargs):
        yield iface

    monkeypatch.setattr(connection, "connect", fake_connect)
    for name in ("_SETTLE_S", "_WAKE_S"):
        monkeypatch.setattr(dm, name, 0.0)
    for name in ("_START_QUIET_S", "_STEP_QUIET_S"):
        monkeypatch.setattr(dm, name, 0.01)

    results = dm.drive("fake", dm.parse_steps([{"event": "DOWN"}]), tmp_path)

    assert _first_pixel((tmp_path / f"{results[0]['label']}.png").read_bytes()) == b"\x00\x00\x00"
