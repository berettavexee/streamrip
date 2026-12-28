"""Checks that recorded cassettes carry no personal data of the recorder."""

import copy
import glob
import os
import sys

import pytest
import yaml

sys.path.insert(0, os.path.dirname(__file__))
from conftest import _scrub_response, scrub_text

CASSETTES = sorted(
    glob.glob(
        os.path.join(os.path.dirname(__file__), "cassettes", "**", "*.yaml"),
        recursive=True,
    )
)


def test_scrub_response_masks_ip_and_account_ids():
    """A fresh recording has its IP address and account ids masked."""
    response = {
        "headers": {"X-Deezer-Client-IP": ["203.0.113.7"], "x-org": ["FR"]},
        "body": {
            "string": b'{"USER":{"USER_ID":42,"LOVEDTRACKS_ID":"43"},"SNG_ID":"42"}'
        },
    }

    scrubbed = _scrub_response(response)

    assert scrubbed["headers"] == {
        "X-Deezer-Client-IP": ["<redacted>"],
        "x-org": ["FR"],
    }
    assert scrubbed["body"]["string"] == (
        b'{"USER":{"USER_ID":1234567,"LOVEDTRACKS_ID":"123456789"},"SNG_ID":"42"}'
    )


def test_scrub_text_masks_the_loved_tracks_playlist():
    """song.getFavoriteIds repeats the loved-tracks playlist id on every page."""
    text = '{"count":1,"checksum":"0a1b","playlist_id":"43"}'

    assert scrub_text(text) == (
        '{"count":1,"checksum":"0a1b","playlist_id":"123456789"}'
    )


def test_scrub_text_keeps_the_anonymous_user_id():
    """USER_ID 0 means "not logged in" and must survive the scrubbing."""
    text = '{"USER":{"USER_ID":0,"LOVEDTRACKS_ID":"0"}}'

    assert scrub_text(text) == text


@pytest.mark.parametrize("path", CASSETTES, ids=os.path.basename)
def test_committed_cassettes_are_scrubbed(path):
    """Scrubbing a committed cassette again changes nothing."""
    with open(path, encoding="utf-8") as f:
        interactions = yaml.safe_load(f)["interactions"]

    for interaction in interactions:
        response = interaction["response"]
        # Compared outside the assert so a failure does not print the leaked data.
        clean = _scrub_response(copy.deepcopy(response)) == response
        assert clean, f"unscrubbed data in {interaction['request']['uri']}"
