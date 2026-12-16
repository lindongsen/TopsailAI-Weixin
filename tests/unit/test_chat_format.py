'''
Author: DawsonLin
Email: lin_dongsen@126.com
Created: 2026-11-28
Purpose: Unit tests for the formatting vocabulary shared by every bridge reply.

Two replies describe the same sessions, so the same number must render one way.
These tests pin the abbreviation rule, because a second spelling of one count
would make `/status` and `/list` disagree in the same conversation.
'''

import chat_format
from chat_format import (
    NOT_REPORTED,
    abbreviate_count,
    clock,
    one_line,
    percent,
    short_workspace,
)


def test_counts_below_one_thousand_stay_exact():
    assert abbreviate_count(0) == "0"
    assert abbreviate_count(999) == "999"


def test_one_thousand_becomes_one_k():
    assert abbreviate_count(1_000) == "1K"


def test_a_trailing_zero_decimal_is_dropped():
    assert abbreviate_count(2_000) == "2K"
    assert abbreviate_count(1_500) == "1.5K"


def test_thousands_use_one_decimal():
    assert abbreviate_count(128_000) == "128K"
    assert abbreviate_count(1_234) == "1.2K"


def test_millions_and_billions_use_their_own_suffix():
    assert abbreviate_count(1_000_000) == "1M"
    assert abbreviate_count(2_500_000) == "2.5M"
    assert abbreviate_count(1_000_000_000) == "1B"


def test_a_value_rounding_up_to_one_thousand_is_promoted():
    assert abbreviate_count(999_950) == "1M"
    assert abbreviate_count(999_999) == "1M"


def test_an_unusable_count_is_named_not_zeroed():
    assert abbreviate_count(None) == NOT_REPORTED
    assert abbreviate_count(-1) == NOT_REPORTED
    assert abbreviate_count("12") == NOT_REPORTED
    assert abbreviate_count(True) == NOT_REPORTED


def test_one_line_collapses_whitespace_so_a_field_cannot_forge_a_block():
    assert one_line("evil\n2. victim") == "evil 2. victim"
    assert one_line("  a\t\tb  ") == "a b"


def test_short_workspace_keeps_the_last_two_components():
    assert short_workspace("/srv/projects/topsailai-weixin") == ".../projects/topsailai-weixin"


def test_short_workspace_leaves_a_short_path_alone():
    assert short_workspace("/srv") == "/srv"
    assert short_workspace("") == ""


def test_clock_renders_a_time_of_day():
    assert clock(1_795_582_800_000) != ""


def test_clock_returns_nothing_for_an_unusable_time():
    assert clock(None) == ""
    assert clock(-5) == ""


def test_percent_matches_the_cli_formula():
    assert percent(60_000, 120_000) == "50.0%"


def test_percent_is_not_reported_without_a_usable_denominator():
    assert percent(1, 0) == NOT_REPORTED
    assert percent(None, 10) == NOT_REPORTED
    assert percent(1, None) == NOT_REPORTED


def test_not_reported_is_the_single_spelling_for_a_gap():
    assert chat_format.NOT_REPORTED == "not reported"
