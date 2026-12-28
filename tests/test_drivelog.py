"""
The qlog fixtures are synthetic: BluePilot 7.1's initData schema and model
bundle (for steering_only, sunnypilot's schemas of December 2026), written by the official Cap'n Proto encoder, spanning several segments.
"""
import bz2
from pathlib import Path

import httpx
import pytest
import zstandard

from backend.app import comma_api
from backend.app.comma_api import CommaAPIError, CommaClient
from backend.app.drivelog import (
    DriveSoftware, LogFormatError, default_model_urls, parse_default_model, parse_jetlink_index,
    read_drive_software, read_samples, ModelUsage, SteeringOnly,
)

FIXTURES = Path(__file__).parent / "fixtures"
SPLIT = [(FIXTURES / f"bluepilot_jetlink_split_{i}.qlog.zst").read_bytes() for i in range(2)]
PICKED = (FIXTURES / "bluepilot_picked_model.qlog.zst").read_bytes()
DEFAULT = (FIXTURES / "bluepilot_default_model.qlog.zst").read_bytes()
COMMIT = "e2032cfdf902074cbc94c51399eb26d74d1247ca"
REMOTE = "https://github.com/BluePilotDev/bluepilot.git"
ROUTE = "5beb9b58bd12b691|0000010a--a51155e496"


def test_reads_picked_model():
    assert read_drive_software(PICKED) == DriveSoftware(
        "bp-7.1", COMMIT, REMOTE, "Test Model (November 05, 2026)")


def test_no_picked_model_means_default():
    assert read_drive_software(DEFAULT) == DriveSoftware("bp-7.1", COMMIT, REMOTE, None)


def test_reads_bz2_logs():
    raw = zstandard.ZstdDecompressor().decompressobj().decompress(PICKED)
    assert read_drive_software(bz2.compress(raw)).model == "Test Model (November 05, 2026)"


def read_model_usage(*logs):
    usage = ModelUsage()
    for log in logs:
        usage.add_log(log) if log else usage.skip_log()
    usage.finish()
    return usage


def test_model_usage_follows_the_model_that_drove():
    joining = (FIXTURES / "bluepilot_jetlink_joining.qlog.zst").read_bytes()
    usage = read_model_usage(joining)
    assert (usage.frames, usage.big_frames, usage.engaged_frames, usage.engaged_big_frames) == (120, 50, 80, 50)
    assert read_model_usage(DEFAULT).big_share is None
    software = read_drive_software(joining)
    assert software.jetlink and software.big_model == "Newer Pick" and software.big_model_sha.startswith("be6030a")
    assert not read_drive_software(DEFAULT).jetlink


def test_model_usage_with_only_the_big_flag():
    usage = read_model_usage((FIXTURES / "big_flag_only.qlog.zst").read_bytes())
    assert (usage.frames, usage.big_frames, usage.engaged_frames, usage.engaged_big_frames) == (120, 50, 80, 50)


def test_disengagements_and_distance_belong_to_the_model_that_drove():
    # Engaged on the small model with JetLink ready (30 s at 20 m/s), JetLink takes
    # over at the disengagement, is disengaged twice (once right between two
    # segments), then its link drops and the small model drives until parking.
    usage = read_model_usage(*SPLIT)
    assert (usage.big.disengagements, usage.small.disengagements, usage.waiting_disengagements) == (2, 1, 1)
    assert usage.big.engaged_distance == pytest.approx(80 * 30, rel=0.02)
    assert usage.big.distance == pytest.approx(80 * 30 + 140 * 10, rel=0.02)
    assert usage.small.engaged_distance == pytest.approx(30 * 20 + 20 * 15, rel=0.03)


def test_jetlink_stretches_for_drawing():
    trace = read_model_usage(*SPLIT).trace()
    assert trace["k"] == "wbb"  # the first one let JetLink take over
    [[a, b]] = trace["s"]
    metres = 30 * 20 + 80 * 30 + 140 * 10 + 20 * 15
    assert 0 < a < b < 1 and b - a == pytest.approx((80 * 30 + 140 * 10) / metres, abs=0.05)
    assert read_model_usage(SPLIT[0], None, SPLIT[1]).trace() is None  # positions would be off


def test_a_missing_segment_never_invents_a_disengagement():
    usage = read_model_usage(SPLIT[0], None, SPLIT[1])
    assert (usage.big.disengagements, usage.small.disengagements) == (1, 1)


def test_only_parking_at_the_end_is_not_a_disengagement():
    # Ends engaged, so the earlier disengagement was no parking.
    usage = read_model_usage(SPLIT[0])
    assert (usage.big.disengagements, usage.small.disengagements) == (1, 1)


def test_damaged_logs_never_crash_usage():
    raw = zstandard.ZstdDecompressor().decompressobj().decompress(
        (FIXTURES / "bluepilot_jetlink_joining.qlog.zst").read_bytes())
    for i in range(0, len(raw), 37):
        damaged = bytearray(raw)
        damaged[i] ^= 0xFF
        for data in (bytes(damaged), raw[:i]):
            try:
                read_model_usage(zstandard.compress(data, 1))
            except LogFormatError:
                pass


STEERING = [(FIXTURES / f"sunnypilot_steering_only_{i}.qlog.zst").read_bytes() for i in range(2)]


def steering_stretches(*logs):
    steering = SteeringOnly()
    for log in logs:
        steering.add_samples(read_samples(log))
    return [(round(a / 1000), round(b / 1000)) for a, b in steering.stretches()]


def test_steering_only_from_sunnypilot_logs():
    # openpilot 10-40 s; steering stays on until 100 s, but is paused at 70-75 s.
    assert read_drive_software(STEERING[0]).mads and not read_drive_software(DEFAULT).mads
    assert steering_stretches(*STEERING) == [(40, 70), (75, 100)]


def test_steering_only_with_a_segment_missing():
    assert steering_stretches(STEERING[0]) == [(40, 60)]
    assert steering_stretches(STEERING[1]) == [(60, 70), (75, 100)]  # still timed from the drive's start
    assert steering_stretches(SPLIT[0]) == []  # no MADS in this log


def test_jetlink_index_parsing():
    assert parse_jetlink_index('{"models": [{"oid": "a", "name": "A"}, 3, {"oid": "b"}]}') == {"a": "A"}
    assert parse_jetlink_index("not json") == parse_jetlink_index("[]") == {}


def test_corrupt_logs_raise_only_log_format_error():
    raw = zstandard.ZstdDecompressor().decompressobj().decompress(PICKED)
    bad = [b"", b"junk", PICKED[:200], zstandard.compress(b""), zstandard.compress(b"\xff" * 64),
           zstandard.compress(b"\0" * 64)]
    for data in bad:
        with pytest.raises(LogFormatError):
            read_drive_software(data)
    for i in range(0, 600):  # damage each pointer near the start
        damaged = bytearray(raw)
        damaged[i] ^= 0xFF
        try:
            read_drive_software(zstandard.compress(bytes(damaged), 1))
        except LogFormatError:
            pass


@pytest.mark.parametrize("source, expected", [
    ('DEFAULT_MODEL = "CD210"\nDEFAULT_BIG_MODEL = "Big"\n', "CD210 (Default)"),
    ('#define DEFAULT_MODEL "CD210 (Default)"\n', "CD210 (Default)"),
    ('DEFAULT_BIG_MODEL = "Big"\n', None),
])
def test_parse_default_model(source, expected):
    assert parse_default_model(source) == expected


def test_default_model_urls_only_for_github_commits():
    urls = default_model_urls(DriveSoftware("b", COMMIT, REMOTE, None))
    assert urls[0] == (f"https://raw.githubusercontent.com/BluePilotDev/bluepilot/{COMMIT}"
                       "/openpilot/sunnypilot/models/model_name.py")
    assert default_model_urls(DriveSoftware("b", COMMIT, "git@github.com:a/b.git", None))
    assert default_model_urls(DriveSoftware("b", COMMIT, "https://evil.example/github.com/a/b", None)) == []
    assert default_model_urls(DriveSoftware("b", "../x", REMOTE, None)) == []


def client_for(files, log=httpx.Response(200, content=b"log")):
    seen = []

    def storage(req):
        seen.append(req)
        return log
    c = CommaClient("tok", retries=0)
    c._api = httpx.Client(base_url=comma_api.API_BASE, transport=httpx.MockTransport(lambda r: files))
    c._files = httpx.Client(transport=httpx.MockTransport(storage))
    return c, seen


def test_route_log_download_does_not_send_token():
    c, seen = client_for(httpx.Response(200, json={"qlogs": ["https://logs.example/0/qlog.zst?sig=x"]}))
    [url] = c.route_log_urls(ROUTE)
    assert c.log_file(url) == b"log"
    assert "authorization" not in seen[0].headers


def test_route_log_missing_or_failing():
    assert client_for(httpx.Response(200, json={"qlogs": []}))[0].route_log_urls(ROUTE) == []
    assert client_for(httpx.Response(200, json={"qlogs": ["file:///etc/passwd"]}))[0].route_log_urls(ROUTE) == []
    assert client_for(httpx.Response(404))[0].route_log_urls(ROUTE) == []
    with pytest.raises(CommaAPIError):
        client_for(httpx.Response(403))[0].route_log_urls(ROUTE)
