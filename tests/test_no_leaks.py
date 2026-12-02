"""No tracked text file names a real AWS account, a machine path, or a personal email address.

Seam: the text of every file git tracks (``checkout.tracked_files``; skipped in a ``git archive``
export) and a tracked symlink's target. Text is decoded as UTF-8 or UTF-16 by its BOM, as BOM-less
UTF-16 by its NUL pattern, else as UTF-8 with undecodable bytes replaced, so no text file is
skipped. A binary (by extension, or by content: a NUL in its first 8 KiB, or over a tenth of it
undecodable) must be in ``BINARY_ALLOWLIST``; its printable strings are scanned. Catches a 12-digit account ID in an ARN; after "account"/"owner" (``account ID: N``,
``account number is N``, ``owner = "N"``) or just before it; anywhere in a list assigned to an
account key (``allowed_account_ids = ["N"]``, also over several lines); as a name's ``-N`` suffix
(a state bucket ``<stack>-tfstate-N``; not a UUID's last group); or backticked on a line about an
account. Also an absolute ``/mnt``, ``/root``, ``/home/<user>`` or ``/Users/<user>`` path; a
Capacity Reservation, FIS experiment or EC2 instance ID (any case) outside AWS's examples and
per-file fixtures; and an email address outside the reserved example domains (a fixture address
passes only in its file; none passes by its local part).
Misses anything without those shapes: a bare 12-digit number in prose, a role name, a bucket name
without an account suffix, an IP address, a hostname, a name in prose. The patterns are generic on
purpose, and they are built so this file doesn't match itself.
"""

import bz2
import codecs
import re
import tarfile
import zipfile
from bisect import bisect_right
from collections.abc import Callable
from itertools import accumulate
from pathlib import Path

import pytest

from checkout import ROOT, tracked_files

# AWS's documented example accounts, allowed everywhere.
EXAMPLE_ACCOUNTS = {"111122223333", "123456789012", "444455556666"}
# Repeated-digit filler accounts, allowed only in the files that need them: the emulator's fixed
# account, a test's foreign account, a fake Terraform's caller.
FILLER_ACCOUNTS = {
    "docs/research/aws-emulator.md": {"0" * 12},
    "tests/fake_terraform.py": {"0" * 12},
    "tests/test_deploy.py": {"0" * 12, "9" * 12},
    "tests/test_no_real_aws.py": {"0" * 12},
    "tests/test_probe_match.py": {"0" * 12},
    "tests/test_request_cli.py": {"1" * 12},
    "tests/test_teardown.py": {"0" * 12},
}

ACCOUNT_IN_ARN = re.compile(r"\barn:aws[\w-]*:[\w-]*:[\w-]*:(\d{12})\b")
# After the word ("account ID: N", "account number is N", "owner = [N]") or before it ("N (account)").
ACCOUNT_NEAR_WORD = re.compile(
    r"(?i)(?:account|owner)[\w-]*(?:[\s_-]*(?:id|number|no)\b\.?)?(?:\s+(?:is|was))?"
    r"[\[\]\"'`\s:=,]{0,6}(\d{12})\b"
    r"|\b(\d{12})[\"'`\s,()]{0,4}(?:account|owner)"
)
# Every number in a list assigned to an account key: ``allowed_account_ids = ["N", "M"]``.
ACCOUNT_LIST = re.compile(r"(?i)account[\w-]*[\"'`]?\s*[:=]\s*\[([^\]]*)\]")
TWELVE_DIGITS = re.compile(r"(?<!\d)(\d{12})(?!\d)")
# A 12-digit name suffix, as a bucket or file name takes the account: ``<stack>-tfstate-N``,
# ``teardown-N-alertx.json``. A UUID's last group has the same shape, so UUIDs are blanked first.
NAME_SUFFIX = re.compile(r"(?<=[A-Za-z0-9]-)(\d{12})\b")
UUID = re.compile(r"(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
# A backticked 12-digit number on a line that mentions an account (a Markdown table or list).
ACCOUNT_CONTEXT = re.compile(r"(?i)account|owner")
BACKTICKED_NUMBER = re.compile(r"`(\d{12})`")
# An absolute path starts a token (line start, space, quote, bracket, `=`, `:`) or follows
# ``file://``; a web URL's path segment, or one after an ellipsis (``…/root/opt``), is not one.
START = r"(?:(?<![\w./…-])|(?<=file://))"
MACHINE_PATH = re.compile(START + r"/(?:mnt/|root/|(?:home|Users)/[A-Za-z])")
# A Capacity Reservation ID (cr- and 17 hex digits) and an FIS experiment ID (EXP and mixed-case
# alphanumerics). The AWS-style documentation examples pass everywhere; the fixed IDs a test or the
# emulator note uses pass only in that file. IDs a fake builds at runtime have no literal.
RESERVATION_ID = re.compile(r"(?i)\bcr-[0-9a-f]{17}\b")
EXAMPLE_RESERVATIONS = {"cr-0123456789abcdef0", "cr-1234567890abcdef0"}
CR = "cr-"  # split from the digits, so this file doesn't match itself
FIXTURE_RESERVATIONS = {
    "docs/research/aws-emulator.md": {CR + "0" * 15 + "a1", CR + "0" * 15 + "a3"},
    "tests/test_status.py": {CR + "0" * 16 + "a", CR + "0" * 16 + "b"},
    "tests/test_teardown.py": {CR + "0fedcba9876543210"},
}
EXPERIMENT_ID = re.compile(r"\bEXP(?=[A-Za-z0-9]*[0-9])[A-Za-z0-9]{10,}\b")
# An EC2 instance ID (i- and 17 hex digits); AWS's documentation examples pass.
INSTANCE_ID = re.compile(r"(?i)\bi-[0-9a-f]{17}\b")
EXAMPLE_INSTANCES = {"i-1234567890abcdef0", "i-0123456789abcdef0"}
EMAIL = re.compile(r"[\w.%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
EMAIL_DOMAINS = ("example.com", "example.org", "example.invalid")
# Addresses allowed only in the files that use them: the validator's fixture shapes. No address
# passes by its local part (a "noreply" one names its user too).
FIXTURE_EMAILS = {
    "terraform/tests/settings_cases.json": {"a@b.co", "b@c.io"},
    "tests/test_deploy.py": {"a@b.org"},
    "tests/test_no_leaks.py": {"a@b.co", "b@c.io", "a@b.org"},
}


def leaks(text: str, name: str = "") -> list[tuple[int, str]]:
    """Each (line number, finding) in ``text``, the content of tracked file ``name``."""
    allowed = EXAMPLE_ACCOUNTS | FILLER_ACCOUNTS.get(name, set())
    # An account list can span lines (terraform fmt, pretty-printed JSON), so it is matched over the
    # whole text, and each number in it is reported on its own line.
    listed: dict[int, list[str]] = {}
    starts = list(accumulate(len(line) for line in text.splitlines(keepends=True)))
    for match in ACCOUNT_LIST.finditer(text):
        for digits in TWELVE_DIGITS.finditer(match.group(1)):
            at = bisect_right(starts, match.start(1) + digits.start()) + 1
            listed.setdefault(at, []).append(digits.group())
    found = []
    for number, line in enumerate(text.splitlines(), 1):
        accounts = []
        for pattern in (ACCOUNT_IN_ARN, ACCOUNT_NEAR_WORD, NAME_SUFFIX):
            target = UUID.sub(" ", line) if pattern is NAME_SUFFIX else line
            accounts += [next(g for g in m.groups() if g) for m in pattern.finditer(target)]
        accounts += listed.get(number, [])
        if ACCOUNT_CONTEXT.search(line):
            accounts += BACKTICKED_NUMBER.findall(line)
        for account in dict.fromkeys(accounts):
            if account not in allowed:
                found.append((number, f"account ID {account}"))
        reservations = EXAMPLE_RESERVATIONS | FIXTURE_RESERVATIONS.get(name, set())
        found += [
            (number, f"reservation ID {m.group()}")
            for m in RESERVATION_ID.finditer(line)
            if m.group().lower() not in reservations
        ]
        found += [(number, f"FIS experiment ID {m.group()}") for m in EXPERIMENT_ID.finditer(line)]
        found += [
            (number, f"instance ID {m.group()}")
            for m in INSTANCE_ID.finditer(line)
            if m.group().lower() not in EXAMPLE_INSTANCES
        ]
        found += [(number, f"machine path {m.group()}") for m in MACHINE_PATH.finditer(line)]
        for match in EMAIL.finditer(line):
            address = match.group()
            domain = address.rsplit("@", 1)[1]
            if not (domain.lower() in EMAIL_DOMAINS or address in FIXTURE_EMAILS.get(name, set())):
                found.append((number, f"email address {address}"))
    return found


# Binary formats, read as their printable strings instead of as text. A tracked binary (one of
# these extensions, or told by its content: see is_binary) must be in BINARY_ALLOWLIST, with why
# it's tracked: a new PDF, image, office file or archive needs a decision, since its pixels or
# compressed streams can hold what its strings don't show.
BINARY_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".zip", ".gz", ".whl",
}
BINARY_ALLOWLIST: dict[str, str] = {}
BINARY_REPLACEMENT_SHARE = 0.1
BOMS = ((codecs.BOM_UTF8, "utf-8-sig"), (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16"))
PRINTABLE_RUN = re.compile(rb"[\t\x20-\x7e]{4,}")  # as strings(1) finds them


def is_binary(name: str, data: bytes) -> bool:
    """Whether tracked file ``name`` is a binary: it has a binary extension, or, unless it is
    UTF-16 (by its BOM or NUL pattern), a NUL in its first 8 KiB or more than a tenth of its
    characters undecodable as UTF-8. A zip-based office file, a tarball or a bzip2 stream has
    no listed extension, and its compressed content hides what it holds."""
    if Path(name).suffix.lower() in BINARY_EXTENSIONS:
        return True
    if any(data.startswith(bom) for bom, _ in BOMS) or utf16_by_nuls(data):
        return False
    if 0 in data[:8192]:
        return True
    text = data.decode("utf-8", errors="replace")
    return text.count("\ufffd") > len(text) * BINARY_REPLACEMENT_SHARE


def needs_decision(name: str, data: bytes) -> bool:
    """Whether tracked file ``name`` is a binary that BINARY_ALLOWLIST doesn't list."""
    return name not in BINARY_ALLOWLIST and is_binary(name, data)


def utf16_by_nuls(data: bytes) -> str | None:
    """"utf-16-le" or "utf-16-be" for BOM-less UTF-16, told by its NUL pattern: mostly-ASCII
    UTF-16 has a NUL in every other byte, odd-placed for little-endian. None otherwise."""
    head = data[:4096]
    pairs = len(head) // 2
    if pairs == 0:
        return None
    odd, even = head[1::2].count(0), head[0::2].count(0)
    if odd >= pairs * 0.3 and even <= odd / 10:
        return "utf-16-le"
    if even >= pairs * 0.3 and odd <= even / 10:
        return "utf-16-be"
    return None


def scanned_text(name: str, data: bytes) -> str:
    """What the guard scans in tracked file ``name``. A binary (``is_binary``): its printable
    strings, one per line. Otherwise text, decoded by its BOM (UTF-8 or UTF-16), as BOM-less UTF-16 by its
    NUL pattern, else as UTF-8. Bytes that don't decode become U+FFFD; the rest is still scanned."""
    if is_binary(name, data):
        return "\n".join(run.decode("ascii") for run in PRINTABLE_RUN.findall(data))
    by_bom = next((codec for bom, codec in BOMS if data.startswith(bom)), None)
    codec = by_bom or utf16_by_nuls(data) or "utf-8"
    return data.decode(codec, errors="replace")


def test_no_tracked_file_leaks_an_account_a_machine_path_or_an_email() -> None:
    findings = []
    for name in tracked_files():
        path = ROOT / name
        if path.is_symlink():
            text = str(path.readlink())
        else:
            data = path.read_bytes()
            if needs_decision(name, data):
                findings.append(f"{name}: a binary not in BINARY_ALLOWLIST; decide whether to track it")
            text = scanned_text(name, data)
        findings += [f"{name}:{line}: {what}" for line, what in leaks(text, name)]
    assert not findings, "\n".join(findings)


# Built at runtime, so this file holds no real-looking literal.
REAL = "2109" + "87654321"


@pytest.mark.parametrize(
    "text",
    [
        f"arn:aws:iam::{REAL}:role/x",
        f"arn:aws-us-gov:sts::{REAL}:assumed-role/r/s",
        f"Account {REAL} (sandbox)",
        f'ACCOUNT = "{REAL}"',
        f'"--expected-bucket-owner", "{REAL}"',
        f"{REAL} (account)",
        f"account ID: {REAL}",
        f"Account ID {REAL}",
        f"account {REAL}",
        f"the sandbox account `{REAL}`",
        f"| `{REAL}` | the maintainers' account |",
        f'allowed_account_ids = ["{REAL}"]',
        f"allowed_account_ids = ['{REAL}']",
        f'"allowed_account_ids": ["111122223333", "{REAL}"]',
        f"allowed_account_ids = [{REAL}]",
        f'allowed_account_ids = [\n  "{REAL}",\n]',  # terraform fmt, over three lines
        f'{{\n  "allowed_account_ids": [\n    "{REAL}"\n  ]\n}}',  # json.dumps(indent=2), jq .
        f'bucket = "example-alertx-tfstate-{REAL}"',
        f"s3://alertx-smoke-{REAL}/state",
        f"teardown-{REAL}-alertx.json",
        f"The account number is {REAL}.",
        f"account no. {REAL}",
        "arn:aws:sns:us-east-1:" + "0" * 12 + ":alertx-alerts",
        "account " + "1" * 12,
        "see /" + "mnt/data/x",
        "cd /" + "home/someone",
        "PATH=/usr/bin:/" + "mnt/tools/bin",
        "file:///" + "mnt/x/report.html",
        "(/" + "mnt/data) and `/" + "home/someone/x`",
        "mail me at someone@" + "corp.io",
        "Hold `cr-" + "0f1e2d3c4b5a69788` was cancelled",
        "| 3 | cr-" + "0ABCDEF9876543210 | Probe |",
        "experiment EXP" + "Ab3dE5gH7jK9mN",
        "arn:aws:fis:us-east-1:111122223333:experiment/EXP" + "Ab3dE5gH7jK9mN",
        "experiment EXP" + "AB3DE5GH7JK9MN",
        "| 3 | CR-" + "0F1E2D3C4B5A69788 | Probe |",
        "instance i-" + "0f1e2d3c4b5a69788 stopped",
        "cd /" + "Users/someone/src",
        "cd /" + "home/Someone",
        "see /" + "root/.aws/config",
    ],
)
def test_the_guard_flags(text: str) -> None:
    assert leaks(text)


def test_a_number_in_a_multi_line_account_list_is_reported_on_its_own_line() -> None:
    text = f'x = 1\r\nallowed_account_ids = [\r\n  "111122223333",\f\n  "{REAL}",\n]\n'
    assert leaks(text) == [(5, f"account ID {REAL}")]


@pytest.mark.parametrize(
    "text",
    [
        "arn:aws:iam::123456789012:role/x",
        "arn:aws:iam::111122223333:policy/ExampleBoundary",
        "account 444455556666",
        "123456789012345678901234567890",
        "--op-id 11111111-1111-4111-8111-" + "2" * 12,
        "a request id 3f2a9c1e-7b4d-4e8a-9c2f-" + "21098765" + "4321",
        "an epoch of 1764405300123 ms, port 8443, and 2026-11-29",
        "s3://example-alertx-tfstate-111122223333/state and alertx-tfstate-123456789012",
        "AWS's examples cr-0123456789abcdef0, cr-1234567890abcdef0, cr-1234abcd56EXAMPLE",
        "an experiment template EXT" + "Ab3dE5gH7jK9mN, EXPECTEDACCOUNTIDS, ABC12DeFGhI3jKLMNOP",
        "/home/ is a path prefix, ~/.config is not absolute",
        "AWS's example instances i-1234567890abcdef0 and i-0123456789abcdef0",
        "an extracted package's …/root/opt/tool/bin, and /usr/local/bin",
        "see https://docs.example.com/home/index.html and <https://example.org/mnt/x>",
        "ops@example.org, teardown@example.invalid, alerts@example.com",
    ],
)
def test_the_guard_passes(text: str) -> None:
    assert not leaks(text)


def test_a_filler_account_passes_only_in_the_files_allowed_it() -> None:
    emulator = "arn:aws:sns:us-east-1:" + "0" * 12 + ":alertx-alerts"
    assert not leaks(emulator, "tests/test_teardown.py")
    assert leaks(emulator, "docs/quota.md")
    assert leaks("account " + "1" * 12, "tests/test_teardown.py")


def test_a_fixture_email_passes_only_in_the_files_allowed_it() -> None:
    assert not leaks("expected a@b.co", "terraform/tests/settings_cases.json")
    assert leaks("expected a@b.co", "docs/quota.md")
    assert leaks("expected a@b.co", "tests/test_deploy.py")


def test_a_noreply_address_is_not_exempt_by_its_name() -> None:
    assert leaks("from noreply.someone@" + "corp.io")
    assert leaks("from 12345+someone@" + "users.noreply.github.com")
    assert leaks("from noreply@" + "github.com", "docs/quota.md")


def test_a_fixture_reservation_id_passes_only_in_the_files_allowed_it() -> None:
    emulator = "returns `cr-" + "000000000000000a1`"
    assert not leaks(emulator, "docs/research/aws-emulator.md")
    assert leaks(emulator, "docs/quota.md")


# One of each leak shape on its own line; claude's review staged these six in six file forms.
SIX_LEAKS = [
    f"arn:aws:iam::{REAL}:role/x",
    f'allowed_account_ids = ["{REAL}"]',
    f'bucket = "alertx-tfstate-{REAL}"',
    "cd /" + "home/someone/x",
    "mail someone@" + "corp.io",
    "Hold cr-" + "0f1e2d3c4b5a69788",
]
SIX = "\n".join(SIX_LEAKS) + "\n"
PDF = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n" + SIX.encode() + b"\x00\x01\xff\xfe\n%%EOF\n"


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("docs/notes.md", SIX.encode("utf-8")),
        ("config/notes.yaml", ("notes: |\n" + "".join(f"  {x}\n" for x in SIX_LEAKS)).encode("utf-8")),
        ("docs/notes.txt", SIX.encode("utf-16")),  # with a BOM
        ("docs/notes-le.txt", SIX.encode("utf-16-le")),  # no BOM
        ("docs/notes-be.txt", SIX.encode("utf-16-be")),  # no BOM
        ("docs/notes.md", ("Caf\u00e9 \u2019notes\u2019\n" + SIX).encode("cp1252")),  # Latin-1 / cp1252
        ("docs/notes.pdf", PDF),  # a skipped extension, plain text inside
    ],
    ids=["utf8-md", "utf8-yaml", "utf16-bom", "utf16le-no-bom", "utf16be-no-bom", "latin1-md", "pdf"],
)
def test_each_file_form_shows_all_six_leaks(name: str, data: bytes) -> None:
    lines = {line for line, _ in leaks(scanned_text(name, data), name)}
    assert len(lines) == 6, leaks(scanned_text(name, data), name)


def test_bytes_that_dont_decode_are_scanned_with_replacement() -> None:
    data = b"\x80\xc3\x28\xfe\x00\xd8 see /" + b"mnt/data/x\n"  # invalid UTF-8, no BOM
    assert leaks(scanned_text("docs/blob.dat", data))


def test_a_tracked_binary_needs_a_decision() -> None:
    assert needs_decision("docs/new.pdf", PDF)
    assert needs_decision("img/logo.PNG", b"\x89PNG\r\n\x1a\n")
    assert needs_decision("docs/plain.pdf", b"%PDF-1.4\n" + SIX.encode())  # by its extension only
    assert not needs_decision("docs/a.md", SIX.encode())
    assert not any(needs_decision(name, b"\x00") for name in BINARY_ALLOWLIST)


def office_document(path: Path) -> None:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as docx:
        docx.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types/>')
        docx.writestr("word/document.xml", f"<w:document><w:t>{SIX}</w:t></w:document>")


def tarball(path: Path) -> None:
    member = path.parent / "notes.md"
    member.write_text(SIX)
    with tarfile.open(path, "w:gz") as tgz:
        tgz.add(member, arcname="notes.md")


def bzip2_stream(path: Path) -> None:
    path.write_bytes(bz2.compress(SIX.encode()))


@pytest.mark.parametrize(
    ("name", "build"),
    [("docs/costs.docx", office_document), ("dist/notes.tgz", tarball), ("docs/notes.bz2", bzip2_stream)],
    ids=["docx", "tgz", "bz2"],
)
def test_a_binary_without_a_listed_extension_needs_a_decision(
    tmp_path: Path, name: str, build: Callable[[Path], None]
) -> None:
    path = tmp_path / Path(name).name
    build(path)
    assert Path(name).suffix not in BINARY_EXTENSIONS
    assert needs_decision(name, path.read_bytes())


def test_a_utf8_markdown_file_needs_no_decision(tmp_path: Path) -> None:
    path = tmp_path / "notes.md"
    path.write_text("# Caf\u00e9 notes \u2014 \u5bb9\u91cf\n\n" + "A Watch\u2019s Candidate List.\n" * 200)
    assert not needs_decision("docs/notes.md", path.read_bytes())


def test_an_uncompressed_tarball_of_text_needs_a_decision(tmp_path: Path) -> None:
    member = tmp_path / "notes.md"
    member.write_text(SIX)
    with tarfile.open(tmp_path / "notes.tar", "w") as tar:  # NUL padding, no undecodable byte
        tar.add(member, arcname="notes.md")
    data = (tmp_path / "notes.tar").read_bytes()
    assert needs_decision("dist/notes.tar", data)
    assert len({line for line, _ in leaks(scanned_text("dist/notes.tar", data))}) == 6


def test_mostly_undecodable_bytes_without_a_nul_need_a_decision() -> None:
    blob = bytes(range(0x80, 0x100)) * 8 + b"see /" + b"mnt/data\n"  # no NUL, no BOM
    assert needs_decision("docs/blob.dat", blob)
    assert leaks(scanned_text("docs/blob.dat", blob))
    latin1 = ("Caf\u00e9 notes\n" + SIX).encode("cp1252")  # one bad byte in a text
    assert not needs_decision("docs/notes.md", latin1)


def test_utf16_text_with_a_bom_is_scanned() -> None:
    line = "see /" + "mnt/data/x\n"
    for codec in ("utf-16", "utf-16-le", "utf-16-be"):
        data = line.encode(codec)
        if codec != "utf-16":
            data = ("\ufeff" + line).encode(codec)
        assert leaks(scanned_text("docs/notes.md", data))


def test_utf8_with_a_bom_and_a_nul_is_scanned() -> None:
    data = ("\ufeffx\0 see /" + "mnt/data/x\n").encode("utf-8")
    assert leaks(scanned_text("docs/notes.md", data))


def test_a_binarys_printable_strings_are_scanned() -> None:
    assert leaks(scanned_text("docs/diagram.png", b"\x89PNG\r\n\x1a\n\x00see /" + b"mnt/data\x00\x01"))
    assert not leaks(scanned_text("docs/diagram.png", b"\x89PNG\r\n\x1a\n\x00\x01\x02"))


def test_the_skipped_extensions() -> None:
    assert BINARY_EXTENSIONS == {
        ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".zip", ".gz", ".whl",
    }
