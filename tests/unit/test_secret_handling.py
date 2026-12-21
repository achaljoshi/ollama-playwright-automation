"""Issue #20 — secret handling: redactor coverage, ledger scheme masking,
evidence sinks, clone hygiene, recorder password detection."""

from __future__ import annotations

from oapw.security.pii import PiiMasker
from oapw.team.ledger import mask_keep_lines

M = PiiMasker()


def test_redactor_covers_the_draft_fixtures():
    assert "hunter2" not in M.mask('{"refresh_token": "hunter2-value", "session_id": "sess-123456"}')
    assert "hunter2" not in M.mask("https://user:hunter2@host.example/x")
    assert "sig=abc123secret" not in M.mask("https://h/x?sig=abc123secret&y=1")
    assert "PRIVATE KEY" not in M.mask(
        "-----BEGIN PRIVATE KEY-----\nMIIabc\n-----END PRIVATE KEY-----")
    assert "DE89370400440532013000" not in M.mask("pay DE89370400440532013000 now")
    basic = M.mask("Authorization: Basic dXNlcjpwYXNz")
    assert "dXNlcjpwYXNz" not in basic


def test_git_sha_is_not_redacted_as_aws_secret():
    sha = "604595e8a1b2c3d4e5f60718293a4b5c6d7e8f90"
    assert sha in M.mask(f"commit {sha} pushed")


def test_ledger_masks_basic_auth_value_not_just_the_scheme_word():
    out = mask_keep_lines("Authorization: Basic dXNlcjpwYXNz end")
    assert "dXNlcjpwYXNz" not in out
    out2 = mask_keep_lines("Authorization: Bearer abc.def.ghi end")
    assert "abc.def.ghi" not in out2


def test_evidence_json_and_text_files_are_masked(tmp_path):
    from oapw.team.evidence import EvidenceBundle
    bundle = EvidenceBundle("T1", 1, "qa", "functional")
    bundle.dir = tmp_path
    rel = bundle.json("creds", {"refresh_token": "rt-secret-value", "note": "ok"})
    written = (tmp_path / rel).read_text()
    assert "rt-secret-value" not in written
    src = tmp_path / "raw.md"
    src.write_text("token: abc123456 in a copied file")
    rel2 = bundle.add_file(src)
    assert "abc123456" not in (tmp_path / rel2).read_text()
    png = tmp_path / "shot.png"
    png.write_bytes(b"\x89PNG abc123456")
    rel3 = bundle.add_file(png)
    assert (tmp_path / rel3).read_bytes() == b"\x89PNG abc123456"  # binary untouched


def test_repo_slug_never_yields_dot_segments():
    from oapw.enterprise.connectors.bitbucket import repo_slug
    assert repo_slug("https://bitbucket.org/ws/..") == "repo"
    assert repo_slug("https://bitbucket.org/ws/my-repo.git") == "my-repo"


def test_recorder_redacts_password_type_inputs():
    from oapw.team.recorder import to_steps
    steps, _ = to_steps('await page.locator("input[type=\\"password\\"]").fill("hunter2")')
    assert steps and "hunter2" not in steps[0] and "<password>" in steps[0]
    steps2, _ = to_steps('await page.get_by_label("Password").fill("hunter2")')
    assert "hunter2" not in steps2[0]
