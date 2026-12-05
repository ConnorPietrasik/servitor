"""Unit: the namer's prompt shaping and title judging (naming.py).

The namer is a fork of the agent, not the session: these tests pin the
pieces that keep it that way — the excerpt carries the conversation's
opening and nothing else, and a title is the model's own words, cleaned
of unambiguous noise and never mangled: a reply that breaks the contract
(multi-line chatter, an over-long name, pure markup) is sent back for
correction, not silently rewritten by the app.
"""
from __future__ import annotations

from app.naming import MAX_NAME_LEN, build_excerpt, build_prompt, judge_title
from app.rpc.launch import NAMER_MAX_WORDS


def _msg(role: str, text: str) -> dict:
    return {"role": role, "text": text}


def test_excerpt_needs_an_exchange():
    # a user message alone is not a conversation yet: nothing to name
    assert build_excerpt([_msg("user", "hello")]) is None
    assert build_excerpt([_msg("assistant", "hi")]) is None
    assert build_excerpt([]) is None
    # blank texts do not count as an exchange either
    assert build_excerpt([_msg("user", "  "), _msg("assistant", "\n")]) is None


def test_excerpt_is_the_opening_only():
    messages = [
        _msg("user", "fix the flaky test"),
        _msg("assistant", "on it — the race is in the setup"),
        _msg("user", "and the second one too"),
        _msg("tool_result", "ignored"),
        _msg("assistant", "done"),
    ]
    excerpt = build_excerpt(messages)
    assert excerpt is not None
    assert "<user>\nfix the flaky test" in excerpt
    assert "<assistant>\non it — the race is in the setup" in excerpt
    assert "ignored" not in excerpt
    # the opening keeps conversation order: a reply never precedes the turn
    # it answers (a later user turn lands after the replies so far)
    assert excerpt.index("fix the flaky test") < excerpt.index("the race is in the setup")
    assert excerpt.index("the race is in the setup") < excerpt.index("and the second one too")
    assert excerpt.index("and the second one too") < excerpt.index("done")


def test_excerpt_truncates_each_turn():
    messages = [
        _msg("user", "u" * 5000),
        _msg("assistant", "a" * 5000),
    ]
    excerpt = build_excerpt(messages)
    assert excerpt is not None
    assert "u" * 5000 not in excerpt
    assert "u" * 1200 in excerpt  # the turn cap, to the character
    assert "a" * 1200 in excerpt


def test_prompt_carries_the_excerpt_and_nothing_else():
    prompt = build_prompt("<user>\nhello")
    assert "<user>\nhello" in prompt
    assert "title" in prompt.lower()


# --- the title contract: accept, clean, or send back — never mangle -------


def test_judge_accepts_a_plain_title():
    title, complaint = judge_title("Flaky Test Fix")
    assert title == "Flaky Test Fix"
    assert complaint is None


def test_judge_strips_unambiguous_noise():
    # wrappers, heading markers, lead-in words, trailing punctuation:
    # noise that is NOT part of a name under any reading
    assert judge_title('"Quoted Title"')[0] == "Quoted Title"
    assert judge_title("Title: Prefaced Name")[0] == "Prefaced Name"
    assert judge_title("**Bold Title**")[0] == "Bold Title"
    assert judge_title("_Italic Title_")[0] == "Italic Title"
    assert judge_title("# Heading Title")[0] == "Heading Title"
    assert judge_title("tabs\tand   spaces")[0] == "tabs and spaces"
    assert judge_title("Fix the bug.")[0] == "Fix the bug"
    assert judge_title("Fix the bug.\n")[0] == "Fix the bug"  # trailing newline


def test_judge_keeps_the_name_itself():
    # the strip is matched-wrapper-only: a legitimate leading character
    # survives (a blind end-strip of noise chars would eat it)
    assert judge_title("#1 fan fix")[0] == "#1 fan fix"
    assert judge_title("C++ build break")[0] == "C++ build break"
    # an unmatched stray quote at an end is noise and comes off; a
    # character INSIDE the name is never touched
    assert judge_title('"Unclosed quote')[0] == "Unclosed quote"
    # ... and a leading quote with an interior match later is part of the
    # name: only a SOLO occurrence is noise
    assert judge_title('"Weird" Eyes')[0] == '"Weird" Eyes'


def test_judge_sends_back_chatter_instead_of_guessing_a_line():
    """A multi-line reply is not the contract: the lead-in case ("here's
    a title:") and the explanation-after case ("Title:\\nwhy") are the
    SAME shape to the app — guessing which line is the title is exactly
    the mangling the corrective turn exists to avoid."""
    title, complaint = judge_title("Sure, here's a title:\nFlaky Test Fix")
    assert title is None
    assert complaint and "single line" in complaint.lower()
    # and the explanation shape: the first line is NOT auto-taken
    title, complaint = judge_title("Fix the race:\nthe race was in the setup")
    assert title is None
    assert complaint is not None


def test_judge_sends_back_an_over_long_name_instead_of_truncating():
    raw = "x" * (MAX_NAME_LEN + 40)
    title, complaint = judge_title(raw)
    assert title is None  # NEVER truncated mid-word
    assert complaint is not None
    assert str(MAX_NAME_LEN) in complaint  # the limit is stated back
    assert str(len(raw)) in complaint  # ... and so is the actual length
    # exactly at the limit is a name, not a complaint
    title, complaint = judge_title("x" * MAX_NAME_LEN)
    assert title == "x" * MAX_NAME_LEN
    assert complaint is None


def test_judge_sends_back_too_many_words_instead_of_trimming():
    # the contract's word ceiling is enforced, not trimmed: an over-wordy
    # name goes back for a shorter one
    too_many = " ".join(f"w{i}" for i in range(NAMER_MAX_WORDS + 1))
    title, complaint = judge_title(too_many)
    assert title is None
    assert str(NAMER_MAX_WORDS) in complaint and str(NAMER_MAX_WORDS + 1) in complaint
    at_limit = " ".join(f"w{i}" for i in range(NAMER_MAX_WORDS))
    assert judge_title(at_limit) == (at_limit, None)


def test_judge_rejects_what_carries_no_word():
    for raw in ("", "\n \n", '""', "# ", "???", "** **"):
        title, complaint = judge_title(raw)
        assert title is None, raw
        assert complaint, raw  # every rejection is a corrective turn


def test_every_complaint_asks_for_only_the_name():
    """The complaint IS the next turn's prompt: each one must carry the
    contract back (only the name, nothing else) so a model that lost the
    thread is reminded, not confused further."""
    for raw in ("", "a\nb", "x" * (MAX_NAME_LEN + 1), "???", "w1 w2 w3 w4 w5 w6 w7 w8"):
        _, complaint = judge_title(raw)
        assert complaint is not None
        assert "ONLY" in complaint and "nothing else" in complaint, raw
