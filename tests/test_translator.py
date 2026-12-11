"""Unit tests of the pure Translator (no PTY)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from clawd_top import Translator  # noqa: E402

LINES = ["H1", "H2", "H3", "H4"]


def tr(strategy="translate"):
    t = Translator(4, 24, 80, strategy, LINES)
    t.setup()
    return t


def test_cup_and_vpa_shift_below_header():
    t = tr()
    assert t.feed_output(b"\x1b[5;10H") == b"\x1b[9;10H"
    assert t.feed_output(b"\x1b[H") == b"\x1b[5;H"
    assert t.feed_output(b"\x1b[3d") == b"\x1b[7d"
    assert t.feed_output(b"\x1b[2;3f") == b"\x1b[6;3f"


def test_split_sequence_across_reads():
    t = tr()
    assert t.feed_output(b"ab\x1b[") == b"ab"
    assert t.feed_output(b"5;1") == b""
    assert t.feed_output(b"0Hcd") == b"\x1b[9;10Hcd"


def test_strings_pass_intact():
    t = tr()
    osc = b"\x1b]0;title with H and \x1b[ inside\x07"
    assert t.feed_output(osc + b"x") == osc + b"x"
    dcs = b"\x1bP1$r0m\x1b\\"
    assert t.feed_output(dcs) == dcs
    assert t.counts["osc"] == 1 and t.counts["dcs"] == 1


def test_utf8_passes():
    t = tr()
    text = "✻ Clawd ▐▛███▜▌ 日本語".encode()
    assert t.feed_output(text) == text


def test_child_origin_mode_needs_no_offset():
    t = tr()
    out = t.feed_output(b"\x1b[?6h")
    assert out == b"\x1b[?6h"
    assert t.feed_output(b"\x1b[2;3H") == b"\x1b[2;3H"
    out = t.feed_output(b"\x1b[?6l")
    assert out == b"\x1b[?6l\x1b[5;1H"  # DECOM off homes to the absolute top: move back below the header
    assert t.feed_output(b"\x1b[2;3H") == b"\x1b[6;3H"


def test_child_margins_shift_and_home():
    t = tr()
    assert t.feed_output(b"\x1b[1;19r") == b"\x1b[5;23r\x1b[5;1H"
    assert t.feed_output(b"\x1b[r") == b"\x1b[5;24r\x1b[5;1H"
    assert t.feed_output(b"\x1b[1;99r") == b"\x1b[5;24r\x1b[5;1H"  # clamped to the child's screen


def test_decom_strategy_keeps_outer_origin():
    t = tr("decom")
    assert t.feed_output(b"\x1b[5;10H") == b"\x1b[5;10H"
    assert t.feed_output(b"\x1b[?6l") == b""
    assert t.feed_output(b"\x1b[?6;25l") == b"\x1b[?25l"
    assert t.counts["decom_child_origin_ignored"] == 2


def test_erase_display_redraws_header_after_chunk():
    t = tr()
    out = t.feed_output(b"\x1b[2Jtext")
    assert out.startswith(b"\x1b[2Jtext\x1b7")
    assert b"H1" in out and out.endswith(b"\x1b8")


def test_redraw_waits_for_sync_end_and_lands_inside_it():
    t = tr()
    out = t.feed_output(b"\x1b[?2026h\x1b[2Jx")
    assert b"H1" not in out
    out = t.feed_output(b"y\x1b[?2026l")
    assert out.index(b"H1") < out.index(b"\x1b[?2026l")


def test_redraw_waits_while_child_holds_saved_cursor():
    t = tr()
    assert b"H1" not in t.feed_output(b"\x1b7\x1b[2J")
    assert t.counts["header_redraw_deferred"] == 1
    assert b"H1" in t.feed_output(b"\x1b8")


def test_alt_screen_redraws_header():
    t = tr()
    assert b"H1" in t.feed_output(b"\x1b[?1049h")
    assert t.alt


def test_cpr_mapped_only_when_requested():
    t = tr()
    assert t.feed_input(b"\x1b[1;2R") == b"\x1b[1;2R"  # Shift+F3, not a report
    t.feed_output(b"\x1b[6n")
    assert t.feed_input(b"\x1b[7;5R") == b"\x1b[3;5R"
    assert t.feed_input(b"\x1b[7;5R") == b"\x1b[7;5R"  # nothing pending any more


def test_cpr_with_child_origin_passes():
    t = tr()
    t.feed_output(b"\x1b[?6h\x1b[6n")
    assert t.feed_input(b"\x1b[3;5R") == b"\x1b[3;5R"


def test_mouse_sgr_mapped_and_header_clicks_dropped():
    t = tr()
    assert t.feed_input(b"\x1b[<0;10;6M") == b"\x1b[<0;10;2M"
    assert t.feed_input(b"\x1b[<0;10;3M") == b""
    assert t.feed_input(b"\x1b[<64;1;5M\x1b[<0;2;7m") == b"\x1b[<64;1;1M\x1b[<0;2;3m"


def test_mouse_x10_mapped_when_enabled():
    t = tr()
    t.feed_output(b"\x1b[?1000h")
    assert t.feed_input(b"\x1b[M" + bytes([32, 33, 32 + 6])) == b"\x1b[M" + bytes([32, 33, 32 + 2])
    assert t.feed_input(b"\x1b[M" + bytes([32, 33, 32 + 4])) == b""


def test_keys_pass_through():
    t = tr()
    keys = b"hello\r\x1b[A\x1b[1;5C\x7f\x03\x1b[200~paste\x1b[201~"
    assert t.feed_input(keys) == keys


def test_passthrough_only_counts():
    t = Translator(0, 24, 80)
    data = b"\x1b[?1049h\x1b[5;1Hx\x1b[1;20r\x1b[2J\x1b[?2026l"
    assert t.setup() == b""
    assert t.feed_output(data) == data
    assert t.feed_input(b"\x1b[<0;1;1M") == b"\x1b[<0;1;1M"
    assert t.counts["CSI H"] == 1 and t.counts["CSI r"] == 1 and t.counts["CSI ?h:1049"] == 1


# -- follow-up to the prototype review (alt screen, fragmented input) ------------------------------------------

def test_alt_screen_switches_reapply_margins():
    t = tr()
    out = t.feed_output(b"\x1b[?1049h")
    assert out.startswith(b"\x1b[?1049h\x1b[5;24r\x1b[5;1H")  # entering: margins again, DECSC left alone
    out = t.feed_output(b"\x1b[?1049l")
    assert out.startswith(b"\x1b[?1049l\x1b7\x1b[5;24r\x1b[5;1H\x1b8")  # leaving: keep the restored cursor
    assert t.counts["alt_margins_reapplied"] == 2


def test_alt_leave_skips_cursor_save_while_child_holds_it():
    t = tr()
    t.feed_output(b"\x1b[?1049h\x1b7")
    out = t.feed_output(b"\x1b[?1049l")
    assert b"\x1b[5;24r" not in out and t.counts["alt_margins_skipped_child_saved"] == 1


def _split_everywhere(make, data, expect):
    for cut in range(1, len(data)):
        t = make()
        got = t.feed_input(data[:cut]) + t.feed_input(data[cut:])
        assert got == expect, (cut, got)
        assert not t.input_pending()


def test_sgr_mouse_split_at_every_byte():
    _split_everywhere(tr, b"a\x1b[<0;10;6Mb", b"a\x1b[<0;10;2Mb")
    _split_everywhere(tr, b"\x1b[<0;10;3M", b"")  # a header click, however it arrives


def test_cpr_split_at_every_byte():
    def make():
        t = tr()
        t.feed_output(b"\x1b[6n")
        return t
    _split_everywhere(make, b"\x1b[17;45R", b"\x1b[13;45R")


def test_x10_mouse_split_at_every_byte():
    def make():
        t = tr()
        t.feed_output(b"\x1b[?1000h")
        return t
    _split_everywhere(make, b"\x1b[M" + bytes([32, 40, 32 + 9]), b"\x1b[M" + bytes([32, 40, 32 + 5]))


def test_keys_and_paste_split_at_every_byte_pass_unchanged():
    keys = b"hi\x1b[A\x1b[1;5F\x1bx\x1b[200~a\x1b[<0;1;9M b\x1b[201~z"
    _split_everywhere(tr, keys, keys)  # nothing inside a paste is a report


def test_lone_escape_is_held_then_flushed():
    t = tr()
    assert t.feed_input(b"\x1b") == b""
    assert t.input_pending()
    assert t.flush_input() == b"\x1b"
    assert not t.input_pending()


def test_prefix_that_breaks_passes_through():
    t = tr()
    assert t.feed_input(b"\x1b[<0;1") == b""
    assert t.feed_input(b"x") == b"\x1b[<0;1x"


def test_held_prefix_is_bounded():
    t = tr()
    assert t.feed_input(b"\x1b[<" + b"1" * 40) == b"\x1b[<" + b"1" * 40


def test_job_control_recognizes_fragmented_extended_keys_and_preserves_paste():
    tr = Translator(4, 24, 80, job_control=True)
    for key in (b"\x1b[122;5u", b"\x1b[122:90:122;69:2u", b"\x1b[27;5;122~", b"\x1b[90;44;26;1;8;1_"):
        for byte in key[:-1]:
            assert tr.feed_input(bytes([byte])) == b""
            assert not tr.suspend_requested
        assert tr.feed_input(key[-1:] + b"discard") == b""
        assert tr.suspend_requested
        tr.suspend_requested = False
        paste = tr.PASTE_START + b"\x1a" + key + tr.PASTE_END
        assert b"".join(tr.feed_input(bytes([byte])) for byte in paste) == paste
        assert not tr.suspend_requested
    assert tr.feed_input(b"\x1b[122;5:3u\x1b[90;44;26;0;8;1_") == b""
    assert not tr.suspend_requested
    other = b"\x1b[122;3u\x1b[89;44;25;1;8;1_\x1b[27;5;120~"
    assert tr.feed_input(other) == other


def test_job_control_balances_keyboard_stacks_per_screen():
    tr = Translator(4, 24, 80)
    tr.feed_output(b"\x1b[>1u\x1b[?1047h\x1b[>5u\x1b[=2;2u\x1b[>4;2m")
    assert b"\x1b[<u\x1b[?1047l" in tr.shell_modes()
    assert b"\x1b[<u\x1b[>4m" in tr.shell_modes()
    assert tr.resume_modes(24, 80).startswith(b"\x1b[>1u\x1b[?1047h\x1b[>7u\x1b[>4;2m")
    tr.feed_output(b"\x1b[<u\x1b[?1047l\x1b[<u\x1b[>4m")
    assert b"\x1b[<u" not in tr.shell_modes()
    assert b"\x1b[>4m" not in tr.shell_modes()


def test_job_control_restores_child_margins_and_origin_in_passthrough():
    tr = Translator(0, 24, 80, job_control=True)
    child_modes = b"\x1b[2;21r\x1b[?6h\x1b[?2026h"
    assert tr.feed_output(child_modes) == child_modes
    assert b"\x1b[r\x1b[?6l" in tr.shell_modes()
    assert tr.resume_modes(24, 80) == b"\x1b[?6h\x1b[2;21r\x1b[?2026h"


def test_soft_reset_clears_application_cursor_and_keypad_modes():
    tr = Translator(4, 24, 80)
    tr.feed_output(b"\x1b[?1h\x1b=\x1b[!p")
    replay = tr.resume_modes(24, 80)
    assert b"\x1b[?1h" not in replay
    assert b"\x1b=" not in replay


def test_job_control_tracks_padded_dec_modes():
    tr = Translator(4, 24, 80)
    tr.feed_output(b"\x1b[?02004;01004;01047h")
    assert b"\x1b[?1047l" in tr.shell_modes()
    assert b"\x1b[?2004l" in tr.shell_modes()
    assert b"\x1b[?1004l" in tr.shell_modes()
    tr.feed_output(b"\x1b[?2004;01004l")
    replay = tr.resume_modes(24, 80)
    assert b"\x1b[?2004h" not in replay
    assert b"\x1b[?1004h" not in replay
