"""Guardrails: SSRF policy, URL validation, budget ledger."""
import pytest

from loomcrew.guardrails import (
    GuardViolation,
    RunBudget,
    check_url,
    host_is_public,
)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/x",
        "http://localhost/x",
        "http://10.0.0.5/x",
        "http://192.168.1.1/x",
        "http://169.254.169.254/latest/meta-data/",  # cloud metadata
        "ftp://example.com/x",
        "not a url",
        "",
    ],
)
def test_rejects_bad_or_private_urls(url):
    with pytest.raises(GuardViolation):
        check_url(url)


def test_accepts_public_url():
    # example.com resolves publicly; DNS may fail in sandboxes -> host guard is
    # resolution-based, so only assert the scheme/length path here.
    assert check_url("https://example.com:443/jobs") == "https://example.com:443/jobs"


def test_long_url_rejected():
    with pytest.raises(GuardViolation):
        check_url("https://example.com/" + "a" * 3000)


def test_host_is_public_blocks_localhost():
    assert host_is_public("localhost") is False
    assert host_is_public("") is False


def test_budget_fails_closed_on_calls():
    b = RunBudget(max_calls=2, max_tokens=1000)
    b.spend(10)
    b.spend(10)
    with pytest.raises(GuardViolation):
        b.spend(10)
    assert b.remaining()["calls_left"] == 0


def test_budget_fails_closed_on_tokens():
    b = RunBudget(max_calls=100, max_tokens=50)
    with pytest.raises(GuardViolation):
        b.spend(60)