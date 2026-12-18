"""DESCRIBARR_AD_DEFAULT=false keeps the programme's own sound as the default track (issue #37).

A household that shares one library with sighted viewers had every described
film start on the narration: describarr made the AD the default audio track,
Jellyfin ignores the visual_impaired flag and breaks a tie between two English
tracks with the default flag, and TV apps follow the default flag too. With
the setting off, describealaign (2.3.3+) is asked for --keep_original_default:
the AD is still titled AD and flagged visual_impaired, and the original it was
aligned against stays the default. The publish check accepts exactly that
layout and nothing looser.
"""
from pathlib import Path

import pytest

import describarr.aligner as aligner
import describarr.workflow as workflow
from describarr.aligner import AlignResult
from describarr.config import Config


def _env(monkeypatch, value=None):
    monkeypatch.setenv("AUDIOVAULT_EMAIL", "a@b.c")
    monkeypatch.setenv("AUDIOVAULT_PASSWORD", "pw")
    if value is None:
        monkeypatch.delenv("DESCRIBARR_AD_DEFAULT", raising=False)
    else:
        monkeypatch.setenv("DESCRIBARR_AD_DEFAULT", value)


def test_the_ad_is_the_default_unless_told_otherwise(monkeypatch):
    _env(monkeypatch)
    assert Config.from_env().ad_default is True


@pytest.mark.parametrize("value, expected", [("false", False), ("0", False), ("no", False),
                                             ("true", True), ("1", True)])
def test_the_setting_is_read(monkeypatch, value, expected):
    _env(monkeypatch, value)
    assert Config.from_env().ad_default is expected


def test_a_setting_that_is_not_a_yes_or_no_stops_the_start(monkeypatch):
    _env(monkeypatch, "sometimes")
    with pytest.raises(ValueError, match="DESCRIBARR_AD_DEFAULT"):
        Config.from_env()


# --- the publish check ------------------------------------------------------

def _probe(*dispositions):
    """An output probe whose audio streams carry *dispositions*, AD first."""
    streams = [{"codec_type": "video"}]
    for flags in dispositions:
        streams.append({"codec_type": "audio",
                        "disposition": {"default": int("default" in flags),
                                        "visual_impaired": int("vi" in flags)}})
    return {"streams": streams}


AD_FIRST = _probe({"default", "vi"}, set())
ORIGINAL_FIRST = _probe({"vi"}, {"default"})


def test_the_check_still_wants_the_ad_as_the_default_by_default():
    assert aligner._has_expected_audio_disposition(AD_FIRST) is True
    assert aligner._has_expected_audio_disposition(ORIGINAL_FIRST) is False


def test_with_the_setting_off_the_check_wants_the_original():
    assert aligner._has_expected_audio_disposition(ORIGINAL_FIRST, ad_default=False) is True
    # An AD left as the default is exactly what the setting is there to stop.
    assert aligner._has_expected_audio_disposition(AD_FIRST, ad_default=False) is False


def test_the_original_kept_is_the_one_aligned_against():
    # A dub first, the English original second: the AD was aligned against
    # source audio 1, which is output audio 2.
    right = _probe({"vi"}, set(), {"default"})
    dub = _probe({"vi"}, {"default"}, set())
    assert aligner._has_expected_audio_disposition(right, ad_default=False, reference_stream=1) is True
    assert aligner._has_expected_audio_disposition(dub, ad_default=False, reference_stream=1) is False


@pytest.mark.parametrize("probe", [
    _probe({"vi"}, set()),                          # nothing plays by default
    _probe({"vi"}, {"default"}, {"default"}),       # two defaults
    _probe({"default", "vi"}, {"default"}),         # the AD and the original
    _probe(set(), {"default"}),                     # the AD lost its flag
])
def test_anything_else_is_refused(probe):
    assert aligner._has_expected_audio_disposition(probe, ad_default=False) is False


def test_a_missing_original_is_refused():
    assert aligner._has_expected_audio_disposition(
        _probe({"vi"}, {"default"}), ad_default=False, reference_stream=1) is False


def test_a_video_with_no_sound_of_its_own_keeps_the_ad_as_the_default():
    assert aligner._has_expected_audio_disposition(_probe({"default", "vi"}), ad_default=False) is True


# --- the engine is asked for it ---------------------------------------------

def _fake_engine(monkeypatch, tmp_path, languages):
    streams = [{"codec_type": "video"}] + [
        {"codec_type": "audio", "tags": {"language": lang}} for lang in languages]
    monkeypatch.setattr(aligner, "_ffprobe_json", lambda path, extra_args=None: {"streams": streams})
    commands, checks = [], []

    def fake_run(cmd, timeout=None):
        commands.append(cmd)
        run_dir = Path(cmd[cmd.index("--output_dir") + 1])
        (run_dir / "ad_v.mkv").write_bytes(b"x")
        return 0, "", ""

    def fake_validate(source, output, **kwargs):
        checks.append(kwargs)
        return True

    monkeypatch.setattr(aligner, "_run_subprocess", fake_run)
    monkeypatch.setattr(aligner, "_conform_pal_audio", lambda v, a, d: a)
    monkeypatch.setattr(aligner, "_find_output", lambda video_path, run_dir, min_mtime=0.0: run_dir / "ad_v.mkv")
    monkeypatch.setattr(aligner, "_find_report", lambda *a, **k: None)
    monkeypatch.setattr(aligner, "_validate_media_output", fake_validate)
    video = tmp_path / "v.mkv"
    video.write_bytes(b"v")
    audio = tmp_path / "ad.mp3"
    audio.write_bytes(b"a")
    return video, audio, commands, checks


@pytest.mark.parametrize("ad_default", [True, False])
def test_the_engine_is_asked_only_when_the_setting_is_off(monkeypatch, tmp_path, ad_default):
    video, audio, commands, checks = _fake_engine(monkeypatch, tmp_path, ["por", "eng"])
    result = aligner.run(video, audio, tmp_path / "out", tmp_path / "align",
                         stretch_audio=True, ad_default=ad_default)
    assert result is not None and result.output is not None
    assert ("--keep_original_default" in commands[0]) is (not ad_default)
    # The check is told the same thing, and which original was aligned against.
    assert checks == [{"ad_default": ad_default, "reference_stream": 1}]


def test_the_setting_reaches_the_engine(monkeypatch, tmp_path):
    seen = []

    def fake_align(video_path, audio_path, *args, **kwargs):
        seen.append(kwargs.get("ad_default"))
        return AlignResult(None, None, "No obvious cause from energy analysis.", returncode=1)

    monkeypatch.setattr(workflow, "align", fake_align)
    monkeypatch.setattr(workflow, "_audio_duration", lambda path: 1800.0)
    video = tmp_path / "Show.S01E01.mkv"
    video.write_bytes(b"x")
    audio = tmp_path / "Show S01E01.mp3"
    audio.write_bytes(b"y")
    for ad_default in (False, True):
        config = Config(email="e", password="p", cache_dir=tmp_path / "cache", ad_default=ad_default)
        workflow._align_and_keep(config, video, audio, label="Show S01E01")
    assert seen == [False, True]
