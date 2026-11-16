"""Canary values below are SYNTHETIC and never valid credentials."""

import pytest

from sre_investigator import sanitization
from sre_investigator.sanitization import (
    PolicyError,
    Sanitizer,
    check_origin,
    check_redirect,
    safe_reference_url,
)

KEY = b"test-key"

CANARIES = {
    "gitlab_pat": "glpat-CANARYaaaaBBBBccccDDDD1234",
    "gitlab_trigger": "glptt-CANARY0123456789abcdef0123",
    "bearer": "Authorization: Bearer CANARYbearerTOKEN0123456789",
    "basic": "auth=Basic Q0FOQVJZOnVzZXI6cGFzcw==",
    "aws_key": "AKIACANARY0123456789",
    "aws_secret": "aws_secret_access_key = CANARYsecretAWS/0123456789abcdefghijklmn",
    "url_userinfo": "https://deploy:CANARYurlpass@git.example.invalid/group/repo.git",
    "query": "https://git.example.invalid/api/v4/jobs/1/trace?private_token=CANARYquery123&page=2",
    "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJDQU5BUlkifQ.CANARYsignature0123456789",
    "slack": "xoxb-0000-CANARY-slacktoken",
    "openrouter": "sk-or-v1-CANARY0123456789abcdef0123456789abcdef",
    "anthropic": "sk-ant-api03-CANARY0123456789abcdef",
    "generic": 'db_password="CANARYgeneric!"',
    "pem": "-----BEGIN RSA PRIVATE KEY-----\nMIICANARYkeymaterial\n-----END RSA PRIVATE KEY-----",
}


@pytest.mark.parametrize("name", sorted(CANARIES))
def test_known_secret_formats_are_redacted(name):
    cleaned = Sanitizer(KEY).clean(f"line before\n{CANARIES[name]}\nline after")
    assert cleaned.text is not None
    assert "CANARY" not in cleaned.text
    assert cleaned.redactions >= 1
    assert "line before" in cleaned.text and "line after" in cleaned.text


def test_clean_is_idempotent():
    s = Sanitizer(KEY)
    once = s.clean("mail ops@example.com " + CANARIES["generic"]).text
    assert once is not None
    twice = s.clean(once)
    assert twice.text == once
    assert twice.redactions == 0


def test_emails_get_consistent_pseudonyms_per_key():
    a = Sanitizer(KEY).clean("from alice@example.com and alice@example.com, bob@example.com").text
    assert a is not None
    assert "alice@" not in a and "bob@" not in a
    tokens = [w.strip(",") for w in a.split() if "@pseudonym.invalid" in w]
    assert tokens[0] == tokens[1] != tokens[2]
    other = Sanitizer(b"other-key").clean("alice@example.com").text
    assert other != tokens[0]


def test_configured_identifiers_are_pseudonymized():
    s = Sanitizer(KEY, pseudonymize_patterns={"customer_id": r"CUST-[0-9]{4,}"})
    text = s.clean("failed for CUST-123456 then CUST-123456").text
    assert text is not None
    assert "CUST-123456" not in text
    assert text.count("customer_id-") == 2


def test_payment_card_line_is_withheld_rest_kept():
    cleaned = Sanitizer(KEY).clean("start\ncharge 4111 1111 1111 1111 declined\nERROR boom")
    assert cleaned.text == "start\n[line withheld: forbidden:payment_card]\nERROR boom"
    assert cleaned.withheld_lines == 1


def test_luhn_invalid_digits_are_kept():
    cleaned = Sanitizer(KEY).clean("batch 4111 1111 1111 1112 done")
    assert cleaned.text is not None


def test_configured_forbidden_pattern_withholds_content():
    s = Sanitizer(KEY, forbidden_patterns={"national_id": r"\b\d{6}/\d{4}\b"})
    cleaned = s.clean("person 900101/1234")
    assert cleaned.text == "[line withheld: forbidden:national_id]"


def test_sanitizer_failure_fails_closed(monkeypatch):
    def boom(self, text):
        raise RuntimeError("bug")

    monkeypatch.setattr(sanitization.Sanitizer, "_redact", boom)
    cleaned = Sanitizer(KEY).clean("anything")
    assert cleaned.text is None
    assert cleaned.withheld_reason == "sanitizer_error"


def test_documented_limit_bare_high_entropy_string_is_not_detected():
    # Pattern matching is not DLP: a secret with no known prefix or key name passes through.
    cleaned = Sanitizer(KEY).clean("value Zx9QpL2mN8vB4tR7wY1u")
    assert cleaned.text is not None and "Zx9QpL2mN8vB4tR7wY1u" in cleaned.text


def test_safe_reference_url_strips_credentials_and_secret_params():
    url = "https://deploy:pw@git.example.invalid/api/v4/jobs/1/trace?private_token=abc&page=2#frag"
    assert safe_reference_url(url) == "https://git.example.invalid/api/v4/jobs/1/trace"


ALLOWED = {"https://git.example.invalid"}


@pytest.mark.parametrize(
    "url",
    [
        "http://git.example.invalid/x",
        "https://evil.example.invalid/x",
        "https://user:pw@git.example.invalid/x",
        "https://git.example.invalid:8443/x",
        "https://169.254.169.254/latest/meta-data",
        "file:///etc/passwd",
    ],
)
def test_check_origin_refuses_other_origins(url):
    with pytest.raises(PolicyError):
        check_origin(url, ALLOWED)


def test_check_origin_accepts_allowed():
    check_origin("https://git.example.invalid/api/v4/projects/101", ALLOWED)


def test_cross_origin_redirect_is_refused():
    with pytest.raises(PolicyError):
        check_redirect("https://git.example.invalid/a", "https://cdn.example.invalid/b", ALLOWED)
    check_redirect("https://git.example.invalid/a", "https://git.example.invalid/b", ALLOWED)


@pytest.mark.parametrize(
    "line",
    [
        "Cookie: sessionid=CANARYcookie1; theme=dark",
        "Set-Cookie: auth=CANARYcookie2; Path=/",
        "session_id=CANARYsession3",
        "ghp_CANARY0123456789abcdefghijklmnopqrstuv",
        "github_pat_CANARY0123456789_abcdefghijklmnop",
    ],
)
def test_cookies_sessions_and_github_tokens_are_redacted(line):
    text = Sanitizer(KEY).clean(line).text
    assert text is not None and "CANARY" not in text


def test_json_structure_survives_redaction():
    text = Sanitizer(KEY).clean('{"password":"CANARYa","client_secret":CANARYb}').text
    assert text == '{"password":"[REDACTED]","client_secret":[REDACTED]}'


@pytest.mark.parametrize("chunk", ["a-", "a.", "a@", "ab", "x:y@"])
def test_long_runs_are_sanitized_quickly(chunk):
    import time

    started = time.monotonic()
    Sanitizer(KEY).clean(chunk * 20000 + " glpat-CANARYaaaaBBBBccccDDDD1234")
    assert time.monotonic() - started < 1.0


def test_oversized_input_keeps_the_tail():
    cleaned = Sanitizer(KEY).clean("x" * 500_000 + "\nERROR glpat-CANARYaaaaBBBBccccDDDD1234")
    assert cleaned.cut
    assert cleaned.text is not None and len(cleaned.text) <= 200_100
    assert cleaned.text.endswith("ERROR [REDACTED]")


def test_unterminated_private_key_markers_are_fast():
    import time

    started = time.monotonic()
    Sanitizer(KEY).clean("-----BEGIN PRIVATE KEY-----\n" * 7000)
    assert time.monotonic() - started < 1.0


def test_unterminated_private_key_is_still_redacted():
    text = Sanitizer(KEY).clean("before\n-----BEGIN PRIVATE KEY-----\nMIICANARYbody\nmore").text
    assert text is not None and "CANARY" not in text and text.startswith("before")


def test_terminal_control_sequences_are_removed():
    text = (
        Sanitizer(KEY)
        .clean("title \x1b]52;c;ZXZpbA==\x07 and \x1b]8;;https://x.invalid\x07link\x1b[31m red\x9b0m\tok")
        .text
    )
    assert text is not None and "\x1b" not in text and "\x07" not in text and "\x9b" not in text
    assert "\tok" in text


def test_oversized_input_keeps_head_and_tail():
    cleaned = Sanitizer(KEY).clean("ERROR first failure\n" + "x" * 500_000 + "\n=== summary ===")
    assert cleaned.cut and cleaned.text is not None and len(cleaned.text) <= 200_100
    assert cleaned.text.startswith("ERROR first failure") and cleaned.text.endswith("=== summary ===")
