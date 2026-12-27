"""Lease descriptors named by ``RUST_CLEANUP_LEASE_FDS`` stop being inherited."""

import contextlib
import decimal
import fcntl
import os
import stat
import string
import subprocess
import sys
import typing as typ

import pytest
from hypothesis import given
from hypothesis import strategies as st

from buildlimits import adapter, lease_fds

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

VARIABLE = "RUST_CLEANUP_LEASE_FDS"


def _is_cloexec(fd: int) -> bool:
    """Report whether an ``exec`` would close ``fd``."""
    return bool(fcntl.fcntl(fd, fcntl.F_GETFD) & fcntl.FD_CLOEXEC)


@pytest.fixture
def lock_fds(tmp_path: Path) -> cabc.Iterator[list[int]]:
    """Open three inheritable lock-file descriptors, as the launcher passes."""
    with contextlib.ExitStack() as cleanup:
        fds: list[int] = []
        for n in range(3):
            fd = os.open(tmp_path / f"{n}.lock", os.O_RDWR | os.O_CREAT)
            # Registered before anything else can fail, so no descriptor leaks.
            cleanup.callback(os.close, fd)
            os.set_inheritable(fd, True)
            fds.append(fd)
        yield fds


def test_a_listed_descriptor_is_closed_on_exec_and_an_unlisted_one_is_not(
    lock_fds: list[int],
) -> None:
    """Only the descriptors the launcher named change their inheritance."""
    listed, unlisted = lock_fds[:2], lock_fds[2]
    lease_fds.close_on_exec({VARIABLE: ",".join(str(fd) for fd in listed)})
    assert [_is_cloexec(fd) for fd in listed] == [True, True], "listed fds close"
    assert not _is_cloexec(unlisted), "an unlisted fd is untouched"


def test_malformed_entries_are_reported_and_the_rest_still_apply(
    lock_fds: list[int],
) -> None:
    """A bad entry never stops a good one, and every bad one is reported."""
    value = f"junk,,{lock_fds[0]},-4,0,2,99999999999999999999,{lock_fds[1]}"
    ignored = lease_fds.close_on_exec({VARIABLE: value})
    assert ignored == ["junk", "", "-4", "0", "2", "99999999999999999999"], ignored
    assert _is_cloexec(lock_fds[0]), "the first good entry applies"
    assert _is_cloexec(lock_fds[1]), "the last good entry applies"
    assert not _is_cloexec(lock_fds[2]), "an unlisted fd is untouched"


def _in_digits(number: int, zero: str) -> str:
    """Write ``number`` in the decimal digits that start at ``zero``."""
    return "".join(chr(ord(zero) + int(digit)) for digit in str(number))


def test_digits_outside_ascii_are_reported_and_name_no_descriptor(
    lock_fds: list[int],
) -> None:
    """Only ASCII digits name a descriptor, whatever ``int`` would accept.

    ``str.isdigit`` accepts all three spellings. ``int`` reads the first two as
    the descriptor's number and raises ``ValueError`` for the superscript.
    """
    entries = [
        _in_digits(lock_fds[0], "\N{FULLWIDTH DIGIT ZERO}"),
        _in_digits(lock_fds[1], "\N{ARABIC-INDIC DIGIT ZERO}"),
        "\N{SUPERSCRIPT THREE}",
    ]
    value = ",".join([*entries, str(lock_fds[2])])
    ignored = lease_fds.close_on_exec({VARIABLE: value})
    assert ignored == entries, "every non-ASCII entry is reported"
    assert not _is_cloexec(lock_fds[0]), "full-width digits name nothing"
    assert not _is_cloexec(lock_fds[1]), "Arabic-Indic digits name nothing"
    assert _is_cloexec(lock_fds[2]), "the ASCII entry after them still applies"


@pytest.mark.parametrize("value", [None, ""])
def test_an_absent_or_empty_variable_changes_nothing(
    lock_fds: list[int], value: str | None
) -> None:
    """Outside a launcher there is nothing to close and nothing to report."""
    env = {} if value is None else {VARIABLE: value}
    assert not lease_fds.close_on_exec(env), "nothing to report"
    assert not any(_is_cloexec(fd) for fd in lock_fds), "nothing changed"


def test_a_closed_descriptor_is_skipped_without_complaint() -> None:
    """A stale number is not malformed, and must not abort the compile."""
    read_end, write_end = os.pipe()
    os.close(read_end)
    os.close(write_end)
    assert not lease_fds.close_on_exec({VARIABLE: str(write_end)}), "stale is silent"


def test_standard_streams_are_never_touched() -> None:
    """Descriptors 0 to 2 are never leases, so naming them is malformed."""
    before = [_is_cloexec(fd) for fd in (0, 1, 2)]
    assert lease_fds.close_on_exec({VARIABLE: "0,1,2"}) == ["0", "1", "2"], "refused"
    assert [_is_cloexec(fd) for fd in (0, 1, 2)] == before, "streams unchanged"


@pytest.mark.parametrize("entry", ["rustc_main", "rustdoc_main"])
def test_both_entry_points_close_leases_before_doing_anything_else(
    monkeypatch: pytest.MonkeyPatch, lock_fds: list[int], entry: str
) -> None:
    """Neither wrapper may start sccache or a compiler with a lease open."""
    monkeypatch.setenv(VARIABLE, str(lock_fds[0]))
    seen: list[bool] = []

    def observe(*_args: object, **_kwargs: object) -> int:
        """Record whether the lease was already close-on-exec when work began."""
        seen.append(_is_cloexec(lock_fds[0]))
        return 0

    resolved: list[bool] = []

    def resolve(*_args: object, **_kwargs: object) -> str:
        """Record the lease's state at the moment rustdoc resolution starts."""
        # Resolving rustdoc runs ``rustup``, so a lease still inheritable here
        # would reach that process.
        resolved.append(_is_cloexec(lock_fds[0]))
        return "/bin/true"

    monkeypatch.setattr(adapter, "_main", observe)
    monkeypatch.setattr(adapter, "resolve_rustdoc", resolve)
    getattr(adapter, entry)()
    assert seen == [True], "the lease was already close-on-exec when work began"
    expected_resolutions = [True] if entry == "rustdoc_main" else []
    assert resolved == expected_resolutions, "rustdoc resolution came too early"


def test_a_compiler_the_adapter_starts_does_not_inherit_a_lease(
    tmp_path: Path, lock_fds: list[int]
) -> None:
    """End to end: the exec'd compiler cannot see the leased descriptor."""
    compiler = tmp_path / "rustc"
    compiler.write_text(
        f"#!{sys.executable}\nimport os, sys\n"
        "for fd in map(int, os.environ['CHECK_FDS'].split(',')):\n"
        "    try:\n"
        "        os.fstat(fd)\n"
        "        print('open', fd)\n"
        "    except OSError:\n"
        "        print('closed', fd)\n",
        encoding="utf-8",
    )
    compiler.chmod(compiler.stat().st_mode | stat.S_IXUSR)
    env = {
        **os.environ,
        VARIABLE: ",".join(str(fd) for fd in lock_fds[:2]),
        "CHECK_FDS": ",".join(str(fd) for fd in lock_fds),
    }
    # ``-vV`` is an exempt query, so the adapter execs the compiler directly.
    result = subprocess.run(
        [sys.executable, "-m", "buildlimits.adapter", str(compiler), "-vV"],
        env=env,
        pass_fds=lock_fds,
        capture_output=True,
        text=True,
        check=False,
    )
    lines = sorted(result.stdout.split("\n")[:-1])
    expected = sorted([
        f"closed {lock_fds[0]}",
        f"closed {lock_fds[1]}",
        f"open {lock_fds[2]}",
    ])
    assert lines == expected, (result.stdout, result.stderr)


def test_a_malformed_entry_is_warned_about_once_and_the_compile_goes_on(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    progress_writer,
) -> None:
    """The adapter reports unusable entries on stderr and still runs."""
    monkeypatch.setenv(VARIABLE, "junk")
    monkeypatch.setattr(adapter, "_main", lambda *_a, **_k: 0)
    monkeypatch.setattr(adapter, "ProgressWriter", lambda _stream: progress_writer)
    assert adapter.rustc_main() == 0, "the compile goes on"
    assert progress_writer.wait(5), "warning delivered"
    expected = (
        "build-limits: warning: ignoring unusable RUST_CLEANUP_LEASE_FDS "
        "entries ['junk']\n"
    )
    assert capfd.readouterr().err == expected, "one warning line"


def test_an_oversized_entry_is_ignored_and_later_entries_still_apply(
    lock_fds: list[int],
) -> None:
    """A digit string past Python's int-conversion limit is just a bad entry."""
    oversized = "9" * 5000
    value = f"{oversized},{lock_fds[0]},{'0' * 5000}{lock_fds[1]}"
    ignored = lease_fds.close_on_exec({VARIABLE: value})
    assert ignored == [oversized], "only the oversized entry is unusable"
    assert _is_cloexec(lock_fds[0]), "the entry after it applies"
    assert _is_cloexec(lock_fds[1]), "leading zeroes, however many, still mean fd"


@pytest.mark.parametrize("entry", ["rustc_main", "rustdoc_main"])
def test_both_entry_points_survive_an_oversized_entry(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    lock_fds: list[int],
    entry: str,
) -> None:
    """The compile goes on, with the warning, when an entry cannot be parsed."""
    oversized = "7" * 5000
    monkeypatch.setenv(VARIABLE, f"{oversized},{lock_fds[0]}")
    monkeypatch.setattr(adapter, "_main", lambda *_a, **_k: 0)
    monkeypatch.setattr(adapter, "resolve_rustdoc", lambda *_a: "/bin/true")
    progress_writer = adapter.ProgressWriter(sys.stderr)
    monkeypatch.setattr(adapter, "ProgressWriter", lambda _stream: progress_writer)
    assert getattr(adapter, entry)() == 0, "the compile goes on"
    assert progress_writer.wait(5), "warning delivered"
    assert "ignoring unusable RUST_CLEANUP_LEASE_FDS" in capfd.readouterr().err, (
        "the oversized entry is reported"
    )
    assert _is_cloexec(lock_fds[0]), "the valid entry still closes on exec"


def _in_range(text: str) -> bool:
    """Decide, without ``int``, whether digits name a lease descriptor."""
    # Literal bounds, not the module's constants: a wrong constant must change
    # the answer here and fail the test instead of moving the oracle with it.
    return 3 <= decimal.Decimal(text) <= 2147483647


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        ("2", None),
        ("3", 3),
        ("0003", 3),
        ("2147483647", 2147483647),
        ("2147483648", None),
        ("4294967296", None),
    ],
    ids=(
        "last-standard-stream",
        "lowest-lease",
        "leading-zeroes",
        "highest-descriptor",
        "first-above-the-bound",
        "past-32-bits",
    ),
)
def test_the_descriptor_bounds_are_exactly_three_and_the_largest_c_int(
    entry: str, expected: int | None
) -> None:
    """Pin both ends of the accepted range with literal values."""
    assert lease_fds._descriptor(entry) == expected, entry


def test_a_number_above_the_largest_descriptor_is_reported_not_raised() -> None:
    """The first out-of-range number is a bad entry, not an ``OSError`` or worse."""
    ignored = lease_fds.close_on_exec({VARIABLE: "2147483648"})
    assert ignored == ["2147483648"], "the entry is reported, not raised"


@given(
    st.one_of(
        st.text(alphabet=string.digits, max_size=12),
        st.builds(
            lambda zeros, digit, count: "0" * zeros + digit * count,
            st.integers(min_value=0, max_value=6000),
            st.sampled_from("123456789"),
            st.integers(min_value=1, max_value=6000),
        ),
    )
)
def test_an_entry_parses_exactly_when_it_names_a_lease_descriptor(text: str) -> None:
    """Digit strings of any length are accepted or refused, never an error."""
    parsed = lease_fds._descriptor(text)
    expected = bool(text) and _in_range(text)
    assert (parsed is not None) == expected, text[:40]
    if parsed is not None:
        assert parsed == int(text.lstrip("0")), "the value is the number written"


@pytest.mark.parametrize("entry", ["rustc_main", "rustdoc_main"])
def test_the_variable_is_gone_once_the_descriptors_are_handled(
    monkeypatch: pytest.MonkeyPatch, lock_fds: list[int], entry: str
) -> None:
    """Descendants must not apply numbers that may name other descriptors."""
    monkeypatch.setenv(VARIABLE, str(lock_fds[0]))
    monkeypatch.setattr(adapter, "_main", lambda *_a, **_k: 0)
    monkeypatch.setattr(adapter, "resolve_rustdoc", lambda *_a: "/bin/true")
    getattr(adapter, entry)()
    assert VARIABLE not in os.environ, "a stale lease number would be inherited"


def test_a_descriptor_that_reuses_a_lease_number_is_left_alone(
    monkeypatch: pytest.MonkeyPatch, lock_fds: list[int]
) -> None:
    """A nested adapter must not mark a jobserver that took a closed lease's fd.

    The removal of the variable by the first adapter, not anything the second
    call does, is what protects the reused number, so the test checks the
    variable between the two calls.
    """
    monkeypatch.setenv(VARIABLE, str(lock_fds[0]))
    monkeypatch.setattr(adapter, "_main", lambda *_a, **_k: 0)
    adapter.rustc_main()
    assert _is_cloexec(lock_fds[0]), "the first adapter marks the lease"
    assert VARIABLE not in os.environ, "release must remove the stale number"

    # The lease descriptor was closed and its number is now someone else's, as
    # a nested build would find it.
    os.set_inheritable(lock_fds[0], True)
    nested_status = adapter.rustc_main()
    assert nested_status == 0, "the nested adapter still runs its compile"
    assert not _is_cloexec(lock_fds[0]), "a reused number was marked close-on-exec"


def test_release_routes_warnings_to_the_injected_sink(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lease unit needs neither stderr nor a delivery worker."""
    monkeypatch.setenv(VARIABLE, "bad")
    messages: list[str] = []
    lease_fds.release_and_warn(messages.append)
    assert VARIABLE not in os.environ, "remove the lease environment before returning"
    assert len(messages) == 1 and "bad" in messages[0], "report the invalid entry once"
