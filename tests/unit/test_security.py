"""The webhook trust boundary.

Everything a request can carry is attacker-controlled: the header may be absent, the wrong
length, the wrong alphabet, not even ASCII, or a perfectly valid signature over a different
body. Each of those is a case here, because the first one that raises something other than
`InvalidSignatureError` is a crash on the public edge of the system.
"""

import ast
import hashlib
import pathlib

import pytest

from app.core import security
from app.core.exceptions import ConfigurationError, InvalidSignatureError
from app.core.redaction import Redactor
from app.core.security import (
    SIGNATURE_HEADER,
    SIGNATURE_PREFIX,
    compute_signature,
    verify_signature,
)

pytestmark = pytest.mark.unit

SECRET = "prguard-test-secret"
BODY = b'{"action":"opened","number":7}'

# Produced independently by `openssl dgst -sha256 -hmac 'prguard-test-secret'` over BODY.
# A literal rather than a value recomputed with hashlib: re-deriving it here with the same
# library the module uses would agree with any algorithm, including the wrong one.
KNOWN_SIGNATURE = "sha256=f7dc7de83c941a6d27c22275d86f61ca15b57f65b99b95c208540a586029d44a"

SOURCE = pathlib.Path(security.__file__)


class TestComputeSignature:
    def test_it_matches_an_independently_produced_value(self) -> None:
        assert compute_signature(BODY, SECRET) == KNOWN_SIGNATURE

    def test_the_header_name_is_the_one_github_sends(self) -> None:
        assert SIGNATURE_HEADER == "X-Hub-Signature-256"

    def test_the_format_is_the_prefix_and_lowercase_hex(self) -> None:
        signature = compute_signature(BODY, SECRET)
        digest = signature.removeprefix(SIGNATURE_PREFIX)

        assert signature.startswith(SIGNATURE_PREFIX)
        assert len(digest) == hashlib.sha256().digest_size * 2
        assert digest == digest.lower()
        assert all(character in "0123456789abcdef" for character in digest)

    def test_an_empty_body_still_has_a_signature(self) -> None:
        assert compute_signature(b"", SECRET).startswith(SIGNATURE_PREFIX)

    def test_the_exact_bytes_matter(self) -> None:
        # The trap this module exists for: a body that was parsed and re-serialized is a
        # different sequence of bytes, and verifying against it verifies nothing.
        assert compute_signature(b'{"a": 1}', SECRET) != compute_signature(b'{"a":1}', SECRET)

    def test_a_body_that_is_not_utf8_is_signed_as_bytes(self) -> None:
        assert compute_signature(b"\xff\xfe\x00binary", SECRET).startswith(SIGNATURE_PREFIX)

    def test_a_secret_outside_ascii_is_usable(self) -> None:
        assert compute_signature(BODY, "pässwörd-with-ümlauts").startswith(SIGNATURE_PREFIX)

    def test_a_different_secret_gives_a_different_signature(self) -> None:
        assert compute_signature(BODY, SECRET) != compute_signature(BODY, SECRET + "x")

    @pytest.mark.parametrize("secret", ["", None])
    def test_an_unconfigured_secret_is_refused_as_a_fault_of_ours(self, secret: str | None) -> None:
        # Not an authentication failure: with no secret every signature is forgeable, so
        # this must fail closed and be classed as misconfiguration rather than a bad request.
        # None is reachable because the setting is optional outside production.
        with pytest.raises(ConfigurationError):
            compute_signature(BODY, secret)

    @pytest.mark.parametrize("secret", ["", None])
    def test_verification_refuses_an_unconfigured_secret(self, secret: str | None) -> None:
        # Must not be reported as a mismatch: a rejected request and an unusable deployment
        # are different problems, and only one of them is the sender's.
        with pytest.raises(ConfigurationError):
            verify_signature(BODY, KNOWN_SIGNATURE, secret)

    @pytest.mark.parametrize("header", [None, "", "sha256=nope", "garbage"])
    def test_our_own_fault_is_reported_before_the_request_is_judged(
        self, header: str | None
    ) -> None:
        # Otherwise a deployment with no secret reports a flood of bad requests instead of
        # the one problem it actually has.
        with pytest.raises(ConfigurationError):
            verify_signature(BODY, header, None)


class TestAcceptedRequests:
    def test_a_correct_signature_is_accepted(self) -> None:
        verify_signature(BODY, compute_signature(BODY, SECRET), SECRET)

    def test_the_known_value_is_accepted(self) -> None:
        verify_signature(BODY, KNOWN_SIGNATURE, SECRET)

    def test_an_empty_body_with_its_signature_is_accepted(self) -> None:
        verify_signature(b"", compute_signature(b"", SECRET), SECRET)

    def test_a_binary_body_with_its_signature_is_accepted(self) -> None:
        body = b"\x00\xff\xfe not text at all"
        verify_signature(body, compute_signature(body, SECRET), SECRET)


class TestRejectedRequests:
    def test_a_signature_from_another_secret_is_rejected(self) -> None:
        forged = compute_signature(BODY, "the-attackers-own-secret")

        with pytest.raises(InvalidSignatureError, match="does not match"):
            verify_signature(BODY, forged, SECRET)

    def test_a_tampered_body_is_rejected(self) -> None:
        signature = compute_signature(BODY, SECRET)

        with pytest.raises(InvalidSignatureError, match="does not match"):
            verify_signature(BODY.replace(b"opened", b"closed"), signature, SECRET)

    def test_a_single_changed_byte_is_rejected(self) -> None:
        signature = compute_signature(BODY, SECRET)

        with pytest.raises(InvalidSignatureError):
            verify_signature(BODY + b" ", signature, SECRET)

    def test_a_valid_signature_over_a_different_body_is_rejected(self) -> None:
        other = compute_signature(b'{"action":"closed","number":7}', SECRET)

        with pytest.raises(InvalidSignatureError):
            verify_signature(BODY, other, SECRET)

    @pytest.mark.parametrize(
        ("header", "description"),
        [
            (None, "absent"),
            ("", "empty"),
            ("   ", "whitespace"),
            ("sha256=", "prefix with no digest"),
            ("f7dc7de83c941a6d27c22275d86f61ca15b57f65b99b95c208540a586029d44a", "bare digest"),
            ("sha1=f7dc7de83c941a6d27c22275d86f61ca15b57f65b99b95c208540a586029d44a", "sha1"),
            ("md5=f7dc7de83c941a6d27c22275d86f61ca15b57f65b99b95c208540a586029d44a", "md5"),
            (
                "SHA256=f7dc7de83c941a6d27c22275d86f61ca15b57f65b99b95c208540a586029d44a",
                "uppercase prefix",
            ),
            (
                "sha256=F7DC7DE83C941A6D27C22275D86F61CA15B57F65B99B95C208540A586029D44A",
                "uppercase hex",
            ),
            ("sha256=f7dc7de8", "digest too short"),
            ("sha256=" + "f" * 65, "digest too long"),
            ("sha256=" + "z" * 64, "not hexadecimal"),
            (
                "sha256=f7dc7de83c941a6d27c22275d86f61ca15b57f65b99b95c208540a586029d44a ",
                "trailing space",
            ),
            (
                "sha256=sha256=f7dc7de83c941a6d27c22275d86f61ca15b57f65b99b95c208540a586029d44",
                "doubled prefix",
            ),
            ("sha256=" + "é" * 64, "not ascii"),
            ("sha256=\x00" + "f" * 63, "embedded null"),
        ],
    )
    def test_a_malformed_header_is_rejected(self, header: str | None, description: str) -> None:
        # Each of these must raise InvalidSignatureError and nothing else. A TypeError from
        # `compare_digest` on a non-ASCII header, for instance, would be a crash on the edge.
        with pytest.raises(InvalidSignatureError):
            verify_signature(BODY, header, SECRET)

    def test_a_missing_header_says_so(self) -> None:
        with pytest.raises(InvalidSignatureError, match="missing"):
            verify_signature(BODY, None, SECRET)

    def test_a_malformed_header_says_so(self) -> None:
        with pytest.raises(InvalidSignatureError, match="malformed"):
            verify_signature(BODY, "sha256=nope", SECRET)


class TestNothingSensitiveEscapes:
    """The phase gate: no request-path log may carry a body or a signature header."""

    @staticmethod
    def _rejection(header: str | None) -> InvalidSignatureError:
        with pytest.raises(InvalidSignatureError) as caught:
            verify_signature(BODY, header, SECRET)
        return caught.value

    def test_the_error_does_not_repeat_the_body(self) -> None:
        error = self._rejection(compute_signature(BODY, "wrong-secret"))
        rendered = f"{error} {error.log_fields()}"

        assert "opened" not in rendered
        assert BODY.decode() not in rendered

    def test_the_error_does_not_repeat_the_header(self) -> None:
        forged = compute_signature(BODY, "wrong-secret")
        error = self._rejection(forged)
        rendered = f"{error} {error.log_fields()}"

        assert forged not in rendered
        assert forged.removeprefix(SIGNATURE_PREFIX) not in rendered

    def test_the_error_does_not_reveal_the_expected_signature(self) -> None:
        # Handing back the correct digest would turn a rejection into an oracle.
        error = self._rejection("sha256=" + "0" * 64)
        rendered = f"{error} {error.log_fields()}"

        assert KNOWN_SIGNATURE.removeprefix(SIGNATURE_PREFIX) not in rendered

    def test_the_header_name_is_treated_as_sensitive_by_the_redactor(self) -> None:
        normalised = SIGNATURE_HEADER.lower().replace("-", "_")
        assert Redactor().is_sensitive_key(normalised)


class TestComparisonIsConstantTime:
    """Timing cannot be asserted in a unit test; the code that provides it can be."""

    @staticmethod
    def _tree() -> ast.Module:
        return ast.parse(SOURCE.read_text(encoding="utf-8"))

    def test_the_digest_comparison_uses_compare_digest(self) -> None:
        calls = {
            node.func.attr
            for node in ast.walk(self._tree())
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        }
        assert "compare_digest" in calls

    def test_no_signature_value_is_compared_with_an_operator(self) -> None:
        # An `==` on the digest returns at the first differing byte, which tells an attacker
        # how much of a guess was right and turns forgery into a byte-at-a-time search.
        offenders = []
        for node in ast.walk(self._tree()):
            if not isinstance(node, ast.Compare):
                continue
            if not any(isinstance(op, ast.Eq | ast.NotEq) for op in node.ops):
                continue
            names = {inner.id for inner in ast.walk(node) if isinstance(inner, ast.Name)}
            if names & {"digest", "signature_header"}:
                offenders.append(node.lineno)
        assert offenders == [], f"a signature value is compared with an operator at {offenders}"
