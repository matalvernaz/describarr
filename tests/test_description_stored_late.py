"""A description track stored minutes behind the picture is rebuilt beside it.

The engine muxes the description from one ffmpeg input and the video from
another, and ffmpeg holds the description's input back while a subtitle track
of the video is quiet. The muxer waits 30 s, then writes the picture without
it, so the description lands in the file late by the rest of the gap. The
timestamps are right and every other check passed, but a player streaming the
file stalled where the description ran out and dropped what arrived too late
(Percy Jackson S03, 2026-12-18: EchoFin froze at 40:21 of E02 on every pass,
where the track sat 102 s late). A rebuilt copy is used only once it has been
checked, and a file that cannot be rebuilt is handed on as the engine made it,
with how late it is on record: that file is what was published before, and it
plays. Built from real files, muxed the way the engine muxes them, because the
point is where ffmpeg really puts the packets.
"""

import io
import json
import shutil
import subprocess
from pathlib import Path

import pytest

import describarr.aligner as aligner
import describarr.interleave as interleave

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None or shutil.which("mkvmerge") is None,
    reason="needs ffmpeg, ffprobe and mkvmerge",
)

# The subtitle track speaks at 1 s and again at 95 s. The engine's 30 s
# interleave window covers the first 30 s of that silence, so the description
# is stored about a minute late.
_SECONDS = 100
_QUIET_SUBTITLES = (
    "1\n00:00:01,000 --> 00:00:02,000\nfirst\n\n"
    "2\n00:01:35,000 --> 00:01:36,000\nsecond\nline\n\n"
)
# The same two captions as a broadcast's come out: pushed sideways with spaces
# and a tab, and one line with spaces after it.
_PADDED_SUBTITLES = (
    "1\n00:00:01,000 --> 00:00:02,000\n      first  \n\tand wide\n\n"
    "2\n00:01:35,000 --> 00:01:36,000\n   second\n line\n\n"
)
_ENGINE_INTERLEAVE_WINDOW_US = "30000000"


def _run(*arguments):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *arguments], check=True)


# H.264 with an access unit delimiter in every picture, as a Blu-ray's has.
_DELIMITED_PICTURE = ["-c:v", "libx264", "-x264-params", "aud=1", "-pix_fmt", "yuv420p"]


def _source(tmp_path, subtitles=True, attachments=False, delimiters=False, captions=_QUIET_SUBTITLES):
    """A small video with its own English sound and, with *subtitles*, a
    subtitle track that is quiet for a minute and a half and says *captions*.
    With *attachments* it carries a font and a cover picture, as a release
    with styled subtitles does. With *delimiters* its picture is a Blu-ray's
    kind of H.264."""
    path = tmp_path / f"source-{subtitles}-{attachments}-{delimiters}.mkv"
    inputs = ["-f", "lavfi", "-i", f"testsrc=duration={_SECONDS}:size=64x48:rate=10",
              "-f", "lavfi", "-i", f"sine=frequency=440:duration={_SECONDS}"]
    picture = _DELIMITED_PICTURE if delimiters else ["-c:v", "mpeg4"]
    codecs = [*picture, "-c:a", "aac", "-b:a", "64k", "-metadata:s:a:0", "language=eng"]
    if subtitles:
        cues = tmp_path / "quiet.srt"
        cues.write_text(captions)
        inputs += ["-i", str(cues)]
        # Copied, not encoded, so the two-line caption keeps its bare LF, as
        # many releases have it; mkvmerge rewrites that break as CR LF.
        codecs += ["-c:s", "copy", "-metadata:s:s:0", "language=eng"]
    if attachments:
        font = tmp_path / "font.ttf"
        font.write_bytes(b"stands in for a font")
        cover = tmp_path / "cover.jpg"
        _run("-f", "lavfi", "-i", "testsrc=duration=1:size=64x48:rate=1", "-frames:v", "1", str(cover))
        codecs += ["-attach", str(font), "-metadata:s:t:0", "mimetype=application/x-truetype-font",
                   "-attach", str(cover), "-metadata:s:t:1", "mimetype=image/jpeg"]
    try:
        _run(*inputs, *codecs, str(path))
    except subprocess.CalledProcessError:
        if not delimiters:
            raise
        pytest.skip("this ffmpeg cannot encode H.264")
    return path


def _engine_output(tmp_path, source, ad_default=True):
    """*source* with a description track in front, muxed as describealaign
    muxes it: the recording as one input and the video as another, stream
    copied, with the engine's interleave window."""
    description = tmp_path / "description.mka"
    _run("-f", "lavfi", "-i", f"sine=frequency=880:duration={_SECONDS}", "-c:a", "aac", "-b:a", "64k", str(description))
    output = tmp_path / f"ad_{source.name}"
    flags = ["-disposition:a:0", "default+visual_impaired", "-disposition:a:1", "0"]
    if not ad_default:
        flags = ["-disposition:a:0", "visual_impaired", "-disposition:a:1", "default"]
    kinds = {stream["codec_type"] for stream in interleave._streams(source)}
    maps = ["-map", "0:a:0", "-map", "1:v", "-map", "1:a"]
    if "subtitle" in kinds:
        maps += ["-map", "1:s"]
    if "attachment" in kinds:
        maps += ["-map", "1:t", "-c:t", "copy"]
    _run("-i", str(description), "-i", str(source), *maps, "-c", "copy",
         "-max_interleave_delta", _ENGINE_INTERLEAVE_WINDOW_US, *flags,
         "-metadata:s:a:0", "language=eng", "-metadata:s:a:0", "title=AD",
         "-metadata:s:a:1", "title=original", str(output))
    return output


def _lag(path):
    streams = interleave._streams(path)
    description, dense = interleave._description_and_dense(streams)
    return interleave.measure(path, description, dense).lag


def _labels(path):
    """Each stream's kind, codec, language, title and set flags, in file order."""
    rows = []
    for stream in interleave._streams(path):
        tags = {name.lower(): value for name, value in stream.get("tags", {}).items()}
        flags = sorted(name for name, value in stream.get("disposition", {}).items() if value)
        rows.append((stream["codec_type"], stream["codec_name"], tags.get("language"), tags.get("title"),
                     tags.get("filename"), flags))
    return rows


def _attachments(path):
    """The name and size of each file attached to *path*, as mkvmerge lists them."""
    answer = subprocess.run(["mkvmerge", "-J", str(path)], capture_output=True, text=True, check=True)
    return [(attached["file_name"], attached["size"]) for attached in json.loads(answer.stdout)["attachments"]]


def _store(output, valid=True):
    """Run the step with a stand-in for the output checks that answers *valid*."""
    return interleave.store_description_beside_picture(output, lambda candidate: valid)


def _leftovers(output):
    return sorted(path.name for path in output.parent.iterdir() if path.name.startswith(".rebuilding"))


# The silence is 94 s and the muxer waits 30 of it.
_LATE_BY = pytest.approx(63, abs=5)


@pytest.fixture(scope="module")
def late_master(tmp_path_factory):
    """Made once: a source, the engine's output from it, and how late that is."""
    folder = tmp_path_factory.mktemp("late")
    source = _source(folder)
    output = _engine_output(folder, source)
    return source, output, _lag(output)


@pytest.fixture
def late_output(tmp_path, late_master):
    """An engine output whose description is stored about a minute late, with
    its source: this test's own copy of the output, since the step rewrites
    it. Skipped where this ffmpeg does not reproduce the fault, since nothing
    below could then be told from a pass by accident."""
    source, master, lag = late_master
    if lag < 30:
        pytest.skip("this ffmpeg stored the description in step, so there is no fault to rebuild")
    output = tmp_path / master.name
    shutil.copy(master, output)
    shutil.copy(master.with_name("description.mka"), tmp_path / "description.mka")
    return source, output


# ── the fault ─────────────────────────────────────────────────────────────────

def test_two_inputs_and_a_quiet_subtitle_track_store_the_description_late(late_output):
    _, output = late_output
    assert _lag(output) == _LATE_BY


def test_the_same_mux_without_a_quiet_track_is_in_step(tmp_path):
    source = _source(tmp_path, subtitles=False)
    assert _lag(_engine_output(tmp_path, source)) < interleave._REBUILD_ABOVE_SECONDS


# ── the rebuild ───────────────────────────────────────────────────────────────

def test_a_late_description_is_rebuilt_beside_the_picture(late_output):
    source, output = late_output
    labels_before = _labels(output)
    streams = interleave._streams(output)
    description, dense = interleave._description_and_dense(streams)
    packets_before = interleave.measure(output, description, dense).packets

    lag = interleave.store_description_beside_picture(
        output, lambda candidate: aligner._validate_media_output(source, candidate))

    assert lag < interleave._REBUILD_ABOVE_SECONDS
    after = interleave.measure(output, description, dense)
    assert after.lag == pytest.approx(lag)
    assert after.packets == packets_before
    # The description is still the first track, with its flags, language and
    # title, and every other track is where and what it was.
    assert _labels(output) == labels_before
    assert aligner._validate_media_output(source, output) is True


def test_the_rebuild_keeps_the_programmes_own_sound_as_the_default(tmp_path):
    source = _source(tmp_path)
    output = _engine_output(tmp_path, source, ad_default=False)
    labels_before = _labels(output)
    lag = interleave.store_description_beside_picture(
        output, lambda candidate: aligner._validate_media_output(source, candidate, ad_default=False))
    assert lag < interleave._REBUILD_ABOVE_SECONDS
    assert _lag(output) < interleave._REBUILD_ABOVE_SECONDS
    assert _labels(output) == labels_before
    assert aligner._validate_media_output(source, output, ad_default=False) is True


def test_a_font_and_a_cover_picture_do_not_stop_the_rebuild(tmp_path):
    # ffprobe lists a font among the streams and mkvmerge does not count it
    # as a track; the cover picture comes out of the engine's mux as a
    # one-picture video track, quiet for the whole file.
    source = _source(tmp_path, subtitles=False, attachments=True)
    output = _engine_output(tmp_path, source)
    assert [row[0] for row in _labels(output)] == ["audio", "video", "video", "audio", "attachment"]
    if _lag(output) < 30:
        pytest.skip("this ffmpeg stored the description in step, so there is no fault to rebuild")
    labels_before = _labels(output)
    attachments_before = _attachments(output)
    assert [name for name, size in attachments_before] == ["font.ttf"]

    lag = interleave.store_description_beside_picture(
        output, lambda candidate: aligner._validate_media_output(source, candidate))

    assert lag < interleave._REBUILD_ABOVE_SECONDS
    assert _lag(output) < interleave._REBUILD_ABOVE_SECONDS
    assert _labels(output) == labels_before
    assert _attachments(output) == attachments_before


def _packet_sizes(path, stream):
    answer = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", stream, "-show_entries", "packet=size", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True)
    return [int(size) for size in answer.stdout.split()]


def _caption_sizes(path):
    return _packet_sizes(path, "s:0")


def test_a_rebuild_that_takes_the_delimiters_out_of_the_picture_is_used(tmp_path, monkeypatch):
    source = _source(tmp_path, delimiters=True)
    output = _engine_output(tmp_path, source)
    if _lag(output) < 30:
        pytest.skip("this ffmpeg stored the description in step, so there is no fault to rebuild")
    sizes_before = _packet_sizes(output, "v:0")
    # What this mkvmerge does to the picture, seen for itself first.
    plain_copy = tmp_path / "plain-copy.mkv"
    subprocess.run(["mkvmerge", "-q", "-o", str(plain_copy), str(output)], check=True)
    if _packet_sizes(plain_copy, "v:0") == sizes_before:
        pytest.skip("this mkvmerge leaves the delimiters in")
    real_same = interleave.same_but_for_delimiters
    asked = []

    def same(one, layout, other, other_layout, stream, streams):
        answer = real_same(one, layout, other, other_layout, stream, streams)
        asked.append((stream["codec_name"], answer))
        return answer
    monkeypatch.setattr(interleave, "same_but_for_delimiters", same)
    lag = interleave.store_description_beside_picture(
        output, lambda candidate: aligner._validate_media_output(source, candidate))
    assert asked == [("h264", True)]
    assert lag < interleave._REBUILD_ABOVE_SECONDS
    # mkvmerge took the same few bytes off every picture.
    removed = {before - after for before, after in zip(sizes_before, _packet_sizes(output, "v:0"))}
    assert len(removed) == 1 and 0 < removed.pop() < 16


def test_a_line_break_mkvmerge_rewrites_in_a_caption_is_not_a_change(late_output):
    _, output = late_output
    # "first", and "second" and "line" with a bare LF between them.
    assert _caption_sizes(output) == [5, 11]
    assert _store(output) < interleave._REBUILD_ABOVE_SECONDS
    sizes = _caption_sizes(output)
    if sizes == [5, 11]:
        pytest.skip("this mkvmerge left the line break as it was")
    assert sizes == [5, 12]


def _caption_lines(path):
    """The first subtitle track's captions as the file holds them, end to
    end, cut into lines at either kind of line break."""
    answer = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:s:0", "-c", "copy", "-f", "data", "-"],
        capture_output=True, check=True)
    return answer.stdout.replace(b"\r\n", b"\n").split(b"\n")


def test_the_spaces_around_a_captions_lines_survive_the_rebuild(tmp_path):
    # Left to itself mkvmerge takes the spaces and tabs off both ends of every
    # line, which the comparison rightly calls a change: 29 library files
    # were refused for it on 2026-12-19, their captions padded like these.
    source = _source(tmp_path, captions=_PADDED_SUBTITLES)
    output = _engine_output(tmp_path, source)
    if _lag(output) < 30:
        pytest.skip("this ffmpeg stored the description in step, so there is no fault to rebuild")
    lines_before = _caption_lines(output)
    assert lines_before == [b"      first  ", b"\tand wide   second", b" line"]

    lag = interleave.store_description_beside_picture(
        output, lambda candidate: aligner._validate_media_output(source, candidate))

    assert lag < interleave._REBUILD_ABOVE_SECONDS
    assert _lag(output) < interleave._REBUILD_ABOVE_SECONDS
    assert _caption_lines(output) == lines_before


def test_a_file_muxed_in_step_is_left_alone(tmp_path, monkeypatch):
    output = _engine_output(tmp_path, _source(tmp_path, subtitles=False))
    before = output.read_bytes()
    rebuilds = []
    monkeypatch.setattr(interleave, "_rebuilt_copy", lambda *arguments: rebuilds.append(arguments))
    assert _store(output) < interleave._REBUILD_ABOVE_SECONDS
    assert rebuilds == []
    assert output.read_bytes() == before


def test_the_rebuild_leaves_nothing_behind(late_output):
    _, output = late_output
    assert _store(output) < interleave._REBUILD_ABOVE_SECONDS
    assert _leftovers(output) == []


# ── a rebuild that cannot be used leaves the engine's file as it was ──────────

def test_without_mkvmerge_the_file_stays_as_the_engine_made_it(late_output, monkeypatch, caplog):
    _, output = late_output
    before = output.read_bytes()
    monkeypatch.setattr(interleave.shutil, "which", lambda name: None)
    with caplog.at_level("ERROR"):
        assert _store(output) == _LATE_BY
    assert "mkvtoolnix" in caplog.text
    assert "may stall" in caplog.text
    assert output.read_bytes() == before


@pytest.mark.parametrize("ending", ["half a file and an error", "a whole copy and a warning"])
def test_a_copy_mkvmerge_did_not_finish_cleanly_is_not_used(late_output, monkeypatch, caplog, ending):
    _, output = late_output
    before = output.read_bytes()
    real_run = subprocess.run

    def run(cmd, *arguments, **keywords):
        if cmd[0] != "mkvmerge" or "-o" not in cmd:
            return real_run(cmd, *arguments, **keywords)
        if ending == "half a file and an error":
            # As a full disk would leave it.
            with open(cmd[cmd.index("-o") + 1], "wb") as half:
                half.write(before[: len(before) // 2])
            return subprocess.CompletedProcess(cmd, 2, stdout="Error: disk full\n", stderr="")
        # mkvmerge exits 1 when it wrote the file but warned about something.
        done = real_run(cmd, *arguments, **keywords)
        assert done.returncode == 0
        return subprocess.CompletedProcess(cmd, 1, stdout="Warning: something unexpected\n", stderr="")
    monkeypatch.setattr(interleave.subprocess, "run", run)
    with caplog.at_level("ERROR"):
        assert _store(output) == _LATE_BY
    assert "mkvmerge ended with status" in caplog.text
    assert output.read_bytes() == before
    assert _leftovers(output) == []


def test_a_copy_that_fails_the_output_checks_is_not_used(late_output, caplog):
    _, output = late_output
    before = output.read_bytes()
    asked = []

    def checks_fail(candidate):
        asked.append(candidate.name)
        return False
    with caplog.at_level("ERROR"):
        assert interleave.store_description_beside_picture(output, checks_fail) == _LATE_BY
    # The copy is what was checked, not the engine's file.
    assert asked == [f".rebuilding.{output.name}"]
    assert "failed the output checks" in caplog.text
    assert output.read_bytes() == before
    assert _leftovers(output) == []


def test_a_copy_that_lost_packets_is_not_used(late_output, monkeypatch, caplog):
    _, output = late_output
    before = output.read_bytes()
    real_measure = interleave.measure
    reads = []

    def measure(path, description, dense):
        layout = real_measure(path, description, dense)
        reads.append(path.name)
        if len(reads) == 2:
            # The second read is of the rebuilt copy: say it lost a subtitle.
            subtitle = max(layout.packets)
            layout.packets[subtitle] -= 1
        return layout
    monkeypatch.setattr(interleave, "measure", measure)
    with caplog.at_level("ERROR"):
        assert _store(output) == _LATE_BY
    assert reads == [output.name, f".rebuilding.{output.name}"]
    assert "packet count" in caplog.text
    assert output.read_bytes() == before
    assert _leftovers(output) == []


def test_a_copy_whose_tracks_moved_in_time_is_not_used(late_output, monkeypatch, caplog):
    # Same packets, same counts, nearer the picture, but the picture and the
    # programme's own sound now run 0.7 s later against the description.
    _, output = late_output
    before = output.read_bytes()
    real_run = subprocess.run

    def run(cmd, *arguments, **keywords):
        if cmd[0] == "mkvmerge" and "-o" in cmd:
            cmd = cmd[:-1] + ["--sync", "-1:700"] + cmd[-1:]
        return real_run(cmd, *arguments, **keywords)
    monkeypatch.setattr(interleave.subprocess, "run", run)
    with caplog.at_level("ERROR"):
        assert _store(output) == _LATE_BY
    assert "the rebuild changed the times of stream" in caplog.text
    assert output.read_bytes() == before
    assert _leftovers(output) == []


def test_checks_that_blow_up_leave_the_file_and_its_figure(late_output, caplog):
    _, output = late_output
    before = output.read_bytes()

    def checks_raise(candidate):
        raise RuntimeError("the probe fell over")
    with caplog.at_level("ERROR"):
        assert interleave.store_description_beside_picture(output, checks_raise) == _LATE_BY
    assert "the probe fell over" in caplog.text and "may stall" in caplog.text
    assert output.read_bytes() == before
    assert _leftovers(output) == []


def test_a_copy_no_nearer_the_picture_is_not_used(late_output, monkeypatch, caplog):
    _, output = late_output
    before = output.read_bytes()

    def same_again(path, description, streams):
        copy = path.with_name(f".rebuilding.{path.name}")
        shutil.copy(path, copy)
        return copy
    monkeypatch.setattr(interleave, "_rebuilt_copy", same_again)
    with caplog.at_level("ERROR"):
        assert _store(output) == _LATE_BY
    assert "no nearer" in caplog.text
    assert output.read_bytes() == before
    assert _leftovers(output) == []


def test_a_copy_that_cannot_be_read_is_not_used(late_output, monkeypatch):
    _, output = late_output
    before = output.read_bytes()
    real_measure = interleave.measure

    def measure(path, description, dense):
        if path.name.startswith(".rebuilding"):
            return None
        return real_measure(path, description, dense)
    monkeypatch.setattr(interleave, "measure", measure)
    assert _store(output) == _LATE_BY
    assert output.read_bytes() == before
    assert _leftovers(output) == []


@pytest.mark.parametrize("change", ["one track fewer", "another kind of track"])
def test_tracks_the_two_tools_list_differently_are_not_rebuilt(late_output, monkeypatch, caplog, change):
    _, output = late_output
    before = output.read_bytes()
    real_tracks = interleave._matroska_tracks

    def tracks(path):
        listed = real_tracks(path)
        if change == "one track fewer":
            return listed[:-1]
        listed[-1]["type"] = "buttons"
        return listed
    monkeypatch.setattr(interleave, "_matroska_tracks", tracks)
    with caplog.at_level("ERROR"):
        assert _store(output) == _LATE_BY
    assert "not rebuilding" in caplog.text
    assert output.read_bytes() == before


# ── what the read compares ───────────────────────────────────────────────────

def _read(path):
    streams = interleave._streams(path)
    description, dense = interleave._description_and_dense(streams)
    return interleave.measure(path, description, dense)


def test_different_sound_at_the_same_times_is_told_apart(tmp_path):
    first, second = tmp_path / "first.mka", tmp_path / "second.mka"
    for path, tone in ((first, 440), (second, 880)):
        _run("-f", "lavfi", "-i", f"sine=frequency={tone}:duration=3", "-c:a", "aac", "-b:a", "64k", str(path))
    one, other = _read(first), _read(second)
    assert one.packets == other.packets
    assert interleave.changed_streams(one, other) == {0: "bytes"}
    assert interleave.changed_streams(one, _read(first)) == {}


def test_a_caption_that_stays_up_longer_is_told_apart(tmp_path):
    base = tmp_path / "base.mkv"
    _run("-f", "lavfi", "-i", "sine=frequency=440:duration=6", "-f", "lavfi", "-i", "testsrc=duration=6:size=64x48:rate=10",
         "-map", "0:a", "-map", "1:v", "-c:a", "aac", "-b:a", "64k", "-c:v", "mpeg4", str(base))
    reads = []
    for ends in ("00:00:02,000", "00:00:03,000"):
        cues = tmp_path / f"until-{ends[6:8]}.srt"
        cues.write_text(f"1\n00:00:01,000 --> {ends}\ncaption\n\n")
        path = tmp_path / f"until-{ends[6:8]}.mkv"
        _run("-i", str(base), "-i", str(cues), "-map", "0", "-map", "1", "-c", "copy", "-c:s", "srt", str(path))
        reads.append(_read(path))
    short, long = reads
    assert short.packets == long.packets
    # Stream 2 is the caption; the sound and the picture are the same packets.
    assert interleave.changed_streams(short, long) == {2: "lengths"}


def _captioned(tmp_path, name, words, then=None, styled=False):
    """The same few seconds of sound and picture with one caption saying
    *words* and, with *then*, a second saying that. Stream 2 is the captions.
    Copied in, a caption keeps the bare LF between its lines. With *styled*
    the captions are ASS."""
    base = tmp_path / "captioned-base.mkv"
    if not base.exists():
        _run("-f", "lavfi", "-i", "sine=frequency=440:duration=6", "-f", "lavfi", "-i", "testsrc=duration=6:size=64x48:rate=10",
             "-map", "0:a", "-map", "1:v", "-c:a", "aac", "-b:a", "64k", "-c:v", "mpeg4", str(base))
    cues = tmp_path / f"{name}.srt"
    second = f"2\n00:00:03,000 --> 00:00:04,000\n{then}\n\n" if then else ""
    cues.write_text(f"1\n00:00:01,000 --> 00:00:02,000\n{words}\n\n{second}")
    path = tmp_path / f"{name}.mkv"
    captions = "ass" if styled else "copy"
    _run("-i", str(base), "-i", str(cues), "-map", "0", "-map", "1", "-c", "copy", "-c:s", captions, str(path))
    return path


def _line_break_rewritten(tmp_path, name, words):
    """The file ``_captioned`` makes for *words*, with the line break inside
    the caption written as CR LF, as mkvmerge writes it. Which break ffmpeg
    writes when it encodes a caption depends on its version, so a spare
    letter in front of the break is swapped for the CR in the file itself."""
    spare = words.replace("\n", "~\n")
    data = _captioned(tmp_path, f"{name}-spare", spare).read_bytes()
    assert data.count(spare.encode()) == 1
    path = tmp_path / f"{name}.mkv"
    path.write_bytes(data.replace(spare.encode(), words.replace("\n", "\r\n").encode()))
    return path


def _same_but_for_line_breaks(one, other):
    return interleave.same_but_for_line_breaks(one, _read(one), other, _read(other), interleave._streams(one))


def test_a_caption_with_other_words_is_told_apart(tmp_path):
    one = _captioned(tmp_path, "one", "second\nline")
    other = _captioned(tmp_path, "other", "another\nline")
    assert interleave.changed_streams(_read(one), _read(other)) == {2: "bytes"}
    assert _same_but_for_line_breaks(one, other) == set()


def test_words_moved_from_one_caption_to_the_next_are_told_apart(tmp_path):
    # The same letters end to end, at the same times, in two captions each.
    one = _captioned(tmp_path, "one", "above", then="board")
    other = _captioned(tmp_path, "other", "ab", then="oveboard")
    assert (_packet_sizes(one, "s:0"), _packet_sizes(other, "s:0")) == ([5, 5], [2, 8])
    assert interleave.changed_streams(_read(one), _read(other)) == {2: "bytes"}
    assert _same_but_for_line_breaks(one, other) == set()


def test_a_caption_that_differs_only_in_its_line_break_is_the_same_caption(tmp_path):
    bare = _captioned(tmp_path, "bare", "second\nline")
    rewritten = _line_break_rewritten(tmp_path, "rewritten", "second\nline")
    assert (_packet_sizes(bare, "s:0"), _packet_sizes(rewritten, "s:0")) == ([11], [12])
    assert interleave.changed_streams(_read(bare), _read(rewritten)) == {2: "bytes"}
    assert _same_but_for_line_breaks(bare, rewritten) == {2}
    assert not any(bare.parent.glob(".captions.*"))


def test_only_text_captions_have_their_line_breaks_set_aside(tmp_path):
    # In a subtitle made of pictures those two bytes are part of a picture,
    # so a stream that is not text is never called the same on this ground.
    bare = _captioned(tmp_path, "bare", "second\nline")
    rewritten = _line_break_rewritten(tmp_path, "rewritten", "second\nline")
    assert _same_but_for_line_breaks(bare, rewritten) == {2}
    as_pictures = [dict(stream, codec_name="hdmv_pgs_subtitle") if stream["index"] == 2 else stream
                   for stream in interleave._streams(bare)]
    assert interleave.same_but_for_line_breaks(bare, _read(bare), rewritten, _read(rewritten), as_pictures) == set()


def _styled(tmp_path, name, size):
    """A few seconds of sound and picture with one styled caption (stream 2)
    whose style, in the track's header, asks for letters of *size*."""
    base = tmp_path / "styled-base.mkv"
    if not base.exists():
        _run("-f", "lavfi", "-i", "sine=frequency=440:duration=6", "-f", "lavfi", "-i", "testsrc=duration=6:size=64x48:rate=10",
             "-map", "0:a", "-map", "1:v", "-c:a", "aac", "-b:a", "64k", "-c:v", "mpeg4", str(base))
    script = tmp_path / f"{name}.ass"
    script.write_text(
        "[Script Info]\nScriptType: v4.00+\n\n[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, Alignment\n"
        f"Style: Default,Arial,{size},&H00FFFFFF,2\n\n[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,caption\n")
    path = tmp_path / f"{name}.mkv"
    _run("-i", str(base), "-i", str(script), "-map", "0", "-map", "1", "-c", "copy", str(path))
    return path


def test_a_style_changed_in_a_subtitle_tracks_header_is_told_apart(tmp_path):
    # The style of styled subtitles is in the track's header, and in no caption.
    small = _styled(tmp_path, "small", 16)
    large = _styled(tmp_path, "large", 48)
    streams = interleave._streams(small)
    assert streams[2]["codec_name"] == "ass"
    assert interleave.changed_streams(_read(small), _read(large)) == {}
    assert interleave.changed_headers(streams, interleave._streams(large)) == [2]
    assert interleave.changed_headers(streams, interleave._streams(small)) == []
    # So such a copy does not take the file's place.
    reason, _ = interleave._why_not_used(small, large, _read(small), streams, lambda candidate: True)
    assert "header of streams [2]" in reason


def test_a_header_with_no_hash_is_not_compared(tmp_path):
    small = _styled(tmp_path, "small", 16)
    streams = interleave._streams(small)
    assert all(stream.get("extradata_hash") for stream in streams if stream.get("extradata_size"))
    unhashed = [{name: value for name, value in stream.items() if name != "extradata_hash"} for stream in streams]
    assert interleave.changed_headers(streams, unhashed) is None
    reason, _ = interleave._why_not_used(small, small, _read(small), unhashed, lambda candidate: True)
    assert reason == "a stream's header could not be compared"


def test_another_codec_under_the_same_index_is_told_apart(tmp_path):
    small = _styled(tmp_path, "small", 16)
    streams = interleave._streams(small)
    other = [dict(stream, codec_name="mp3") if stream["index"] == 0 else stream for stream in streams]
    assert interleave.changed_headers(streams, other) == [0]
    assert interleave.changed_headers(streams, streams[:2]) == [2]


def test_a_zero_byte_closing_a_styled_caption_is_not_a_change(tmp_path):
    # Some muxers end every styled caption with a zero byte, and mkvmerge
    # leaves it off (Call the Midwife S11E07). ffmpeg writes none, so the last
    # letter of each caption here is swapped for one in the file itself.
    plain = _captioned(tmp_path, "plain", "above", then="board", styled=True)
    marked = _captioned(tmp_path, "marked", "above~", then="board~", styled=True)
    data = marked.read_bytes()
    assert (data.count(b"above~"), data.count(b"board~")) == (1, 1)
    closed = tmp_path / "closed.mkv"
    closed.write_bytes(data.replace(b"above~", b"above\x00").replace(b"board~", b"board\x00"))
    assert interleave._streams(closed)[2]["codec_name"] == "ass"
    longer = [after - before for before, after in zip(_packet_sizes(plain, "s:0"), _packet_sizes(closed, "s:0"))]
    assert longer == [1, 1]
    assert interleave.changed_streams(_read(closed), _read(plain)) == {2: "bytes"}
    assert _same_but_for_line_breaks(closed, plain) == {2}
    # Another last letter is another caption.
    assert _same_but_for_line_breaks(marked, plain) == set()


def test_a_millisecond_of_rounding_is_not_a_change():
    def layout(times):
        return interleave.Layout(packets={0: len(times)}, times={0: interleave.array("d", times)}, content={0: "same"})
    untimed = float("nan")
    as_written = layout([0.0, 0.023, 0.046, 0.070, 0.093])
    assert interleave.changed_streams(as_written, layout([0.0, 0.023, 0.046, 0.070, 0.092])) == {}
    assert interleave.changed_streams(as_written, layout([0.0, 0.023, 0.046, 0.070, 0.193])) == {0: "times"}
    # One packet given a time in one file and none in the other is let by
    # (mkvmerge leaves one at the start of a TrueHD track); two of five are not.
    assert interleave.changed_streams(as_written, layout([0.0, untimed, 0.046, 0.070, 0.093])) == {}
    assert interleave.changed_streams(as_written, layout([0.0, untimed, untimed, 0.070, 0.093])) == {0: "times"}


def _delimited(tmp_path, name, pattern="testsrc"):
    """A few seconds of Blu-ray-style H.264 and nothing else."""
    path = tmp_path / name
    try:
        _run("-f", "lavfi", "-i", f"{pattern}=duration=4:size=64x48:rate=10", *_DELIMITED_PICTURE, str(path))
    except subprocess.CalledProcessError:
        pytest.skip("this ffmpeg cannot encode H.264")
    return path


def _read_picture(path):
    return interleave.measure(path, 0, [0])


def _same_picture(one, other):
    """Whether the picture (stream 0) of *other*, read as a rebuilt copy of *one*, is called the same."""
    streams = interleave._streams(one)
    return interleave.same_but_for_delimiters(one, _read_picture(one), other, _read_picture(other), streams[0], streams)


def test_a_picture_that_lost_only_its_delimiters_is_the_same_picture(tmp_path):
    delimited = _delimited(tmp_path, "delimited.mkv")
    stripped = tmp_path / "stripped.mkv"
    _run("-i", str(delimited), "-c", "copy", "-bsf:v", "h264_metadata=aud=remove", str(stripped))
    picture = interleave._streams(delimited)[0]
    assert picture["codec_name"] == "h264"
    # Every picture is a few bytes shorter, so packet for packet the bytes differ.
    assert interleave.changed_streams(_read_picture(delimited), _read_picture(stripped)) == {0: "bytes"}
    assert _same_picture(delimited, stripped) is True


def test_another_picture_is_not_the_same_but_for_delimiters(tmp_path):
    delimited = _delimited(tmp_path, "delimited.mkv")
    other = _delimited(tmp_path, "other.mkv", pattern="testsrc2")
    assert _same_picture(delimited, other) is False


@pytest.mark.parametrize("stream", [
    {"index": 0, "codec_type": "video", "codec_name": "mpeg4"},
    {"index": 0, "codec_type": "audio", "codec_name": "aac"},
])
def test_only_a_picture_with_a_delimiter_filter_is_compared_again(tmp_path, monkeypatch, stream):
    asked = []
    monkeypatch.setattr(interleave, "_picture_without_delimiters", lambda *arguments: asked.append(arguments) or "SHA256=same")
    nothing = interleave.Layout()
    assert interleave.same_but_for_delimiters(tmp_path / "one.mkv", nothing, tmp_path / "other.mkv", nothing, stream, [stream]) is False
    assert asked == []


class _Hashed:
    """Stands in for ffmpeg's packet-by-packet hash of a picture stream."""

    def __init__(self, lines, returncode=0):
        self.stdout = "".join(lines)
        self.stderr = ""
        self.returncode = returncode


_HEADER_LINE = "#extradata 0,                              38, " + "f3" * 32 + "\n"


def _hashed(size, letter):
    return f"0,       -177,         23,      100,     {size}, {letter * 64}\n"


def _picture_digest(tmp_path, monkeypatch, lines, returncode=0):
    monkeypatch.setattr(interleave.subprocess, "run", lambda *arguments, **keywords: _Hashed(lines, returncode))
    return interleave._picture_without_delimiters(tmp_path / "film.mkv", 0, "h264_metadata=aud=remove")


def test_a_picture_is_hashed_packet_by_packet(tmp_path, monkeypatch):
    comments = ["#format: frame checksums\n", "#stream#, dts,        pts, duration,     size, hash\n"]
    whole = _picture_digest(tmp_path, monkeypatch, [*comments, _HEADER_LINE, _hashed(1419, "a"), _hashed(198, "b")])
    assert whole is not None
    # The same without ffmpeg's comments, and whatever the times say.
    assert whole == _picture_digest(tmp_path, monkeypatch, [_HEADER_LINE, _hashed(1419, "a").replace("-177", "0"), _hashed(198, "b")])
    # Another packet, a packet more, a packet of another size, another header: each is another picture.
    for other in (
        [_HEADER_LINE, _hashed(1419, "a"), _hashed(198, "c")],
        [_HEADER_LINE, _hashed(1419, "a"), _hashed(198, "b"), _hashed(25, "c")],
        [_HEADER_LINE, _hashed(1418, "a"), _hashed(199, "b")],
        [_HEADER_LINE.replace("f3", "e4"), _hashed(1419, "a"), _hashed(198, "b")],
    ):
        assert _picture_digest(tmp_path, monkeypatch, other) not in (None, whole)


@pytest.mark.parametrize("lines, returncode", [
    # A hash cut short, a size that is no number, a line with a field missing.
    ([_hashed(1419, "a"), _hashed(198, "b")[:-9] + "\n"], 0),
    ([_hashed(1419, "a"), _hashed(198, "b").replace("198", "N/A")], 0),
    ([_hashed(1419, "a"), "0,       -177,         23,      100, " + "b" * 64 + "\n"], 0),
    # No packet at all, and all of them from an ffmpeg that then reported an error.
    (["#format: frame checksums\n", _HEADER_LINE], 0),
    ([_hashed(1419, "a"), _hashed(198, "b")], 1),
])
def test_a_hash_of_a_picture_that_is_not_whole_is_not_used(tmp_path, monkeypatch, lines, returncode):
    assert _picture_digest(tmp_path, monkeypatch, lines, returncode) is None


# ── HEVC, which mkvmerge writes its own way ───────────────────────────────────

def _hevc(tmp_path, name, pattern="testsrc"):
    """A few seconds of HEVC as ffmpeg muxes x265's: the parameter sets and
    the encoder's note are in the track's header and in no picture."""
    encoders = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True, check=True).stdout
    if "libx265" not in encoders:
        pytest.skip("this ffmpeg cannot encode HEVC")
    path = tmp_path / name
    _run("-f", "lavfi", "-i", f"{pattern}=duration=4:size=160x120:rate=10",
         "-c:v", "libx265", "-x265-params", "log-level=error:keyint=10", "-pix_fmt", "yuv420p", str(path))
    return path


def test_an_hevc_picture_mkvmerge_wrote_its_own_way_is_the_same_picture(tmp_path):
    made = _hevc(tmp_path, "made.mkv")
    copy = tmp_path / "copy.mkv"
    subprocess.run(["mkvmerge", "-q", "-o", str(copy), str(made)], check=True)
    sizes, copy_sizes = _packet_sizes(made, "v:0"), _packet_sizes(copy, "v:0")
    if copy_sizes == sizes:
        pytest.skip("this mkvmerge copies HEVC as it is")
    # No picture lost a byte, and some gained a copy of what the header holds.
    assert len(copy_sizes) == len(sizes)
    assert all(after >= before for before, after in zip(sizes, copy_sizes))
    assert interleave._streams(made)[0]["codec_name"] == "hevc"
    assert interleave.changed_streams(_read_picture(made), _read_picture(copy)) == {0: "bytes"}
    assert _same_picture(made, copy) is True
    # The other way round, the copy would have lost what was added.
    assert _same_picture(copy, made) is False


def test_another_hevc_picture_is_not_the_same_picture(tmp_path):
    made = _hevc(tmp_path, "made.mkv")
    other = _hevc(tmp_path, "other.mkv", pattern="testsrc2")
    assert _same_picture(made, other) is False


class _CannedBytes:
    """Stands in for ffmpeg writing out a picture stream: hands back *data*
    and exits with *status*."""

    def __init__(self, data, status=0):
        self.stdout = io.BytesIO(data)
        self.status = status
        self.killed = False

    def wait(self):
        return self.status

    def kill(self):
        self.killed = True


def _unit(kind, body=b"", length_bytes=4):
    """One HEVC unit of *kind* behind its length, as a Matroska packet holds it."""
    unit = bytes([kind << 1, 1]) + body
    return len(unit).to_bytes(length_bytes, "big") + unit


def _header(*units, length_bytes=4):
    """An HEVC track's header holding *units* (each as ``_unit`` makes it),
    as hexadecimal, the way mkvmerge reports it."""
    record = bytearray(22)
    record[0] = 1
    record[21] = 0xFC | (length_bytes - 1)
    record.append(len(units))
    for unit in units:
        bare = unit[length_bytes:]
        record += bytes([0x80 | (bare[0] >> 1)]) + (1).to_bytes(2, "big") + len(bare).to_bytes(2, "big") + bare
    return bytes(record).hex().upper()


# The header's units: three parameter sets and the encoder's note. A delimiter
# and filler. Units no header holds. Pictures.
_VIDEO_SET, _SEQUENCE_SET, _PICTURE_SET = _unit(32, b"video set"), _unit(33, b"sequence set"), _unit(34, b"picture set")
_SETS = _VIDEO_SET + _SEQUENCE_SET + _PICTURE_SET
_NOTE = _unit(39, b"the encoder's note")
_HEADER = _header(_VIDEO_SET, _SEQUENCE_SET, _PICTURE_SET, _NOTE)
_DELIMITER, _FILLER = _unit(35), _unit(38, b"\xff\xff\xff")
_OTHER_NOTE, _OTHER_SET = _unit(39, b"another note"), _unit(34, b"another picture set")
_KEY, _BETWEEN, _LATER_KEY = _unit(19, b"a key picture"), _unit(1, b"a picture between"), _unit(21, b"a later key picture")
_LAST = _unit(1, b"the last picture")
_HEVC_STREAM = {"index": 0, "codec_type": "video", "codec_name": "hevc"}


def _canned_hevc(monkeypatch, tmp_path, engine, rebuilt, header=_HEADER, rebuilt_header=None, status=0,
                 claimed=None, readers=None):
    """Ask whether *rebuilt* is the same HEVC picture as *engine*, each a list
    of packets, with ffmpeg and mkvmerge stood in for. *claimed* is the
    packet sizes the read of each file found, when not the real ones."""
    packets = {"engine.mkv": engine, "rebuilt.mkv": rebuilt}
    headers = {"engine.mkv": header, "rebuilt.mkv": header if rebuilt_header is None else rebuilt_header}

    def popen(cmd, *arguments, **keywords):
        reader = _CannedBytes(b"".join(packets[Path(cmd[cmd.index("-i") + 1]).name]), status)
        if readers is not None:
            readers.append(reader)
        return reader

    def tracks(path):
        return [{"id": 0, "type": "video", "properties": {"codec_private_data": headers[path.name]}}]
    monkeypatch.setattr(interleave.subprocess, "Popen", popen)
    monkeypatch.setattr(interleave, "_matroska_tracks", tracks)

    def layout(name):
        sizes = [len(packet) for packet in packets[name]] if claimed is None else claimed
        return interleave.Layout(sizes={0: interleave.array("q", sizes)})
    return interleave.same_but_for_delimiters(
        tmp_path / "engine.mkv", layout("engine.mkv"), tmp_path / "rebuilt.mkv", layout("rebuilt.mkv"),
        _HEVC_STREAM, [_HEVC_STREAM])


@pytest.mark.parametrize("engine, rebuilt, same", [
    # The same units, with a delimiter and filler mkvmerge left out.
    ([_DELIMITER + _KEY + _FILLER, _BETWEEN], [_KEY, _BETWEEN], True),
    # mkvmerge's way with ffmpeg's kind of file: the whole header in front of
    # the first picture, its parameter sets in front of each later key picture.
    ([_KEY, _BETWEEN, _LATER_KEY], [_SETS + _NOTE + _KEY, _BETWEEN, _SETS + _LATER_KEY], True),
    # And with its own kind: the note again in front of a later key picture.
    ([_SETS + _NOTE + _KEY, _BETWEEN, _LATER_KEY], [_SETS + _NOTE + _KEY, _BETWEEN, _SETS + _NOTE + _LATER_KEY], True),
    # The header's note in front of the first picture and of whatever note
    # that picture has of its own; after that note it could override it.
    ([_OTHER_NOTE + _KEY, _BETWEEN, _LATER_KEY], [_SETS + _NOTE + _OTHER_NOTE + _KEY, _BETWEEN, _SETS + _LATER_KEY], True),
    ([_OTHER_NOTE + _KEY, _BETWEEN], [_OTHER_NOTE + _NOTE + _KEY, _BETWEEN], False),
    # But not in front of a later key picture once the stream has had a note
    # of its own, earlier or with that picture: the copy could override it.
    ([_OTHER_NOTE + _KEY, _BETWEEN, _LATER_KEY], [_OTHER_NOTE + _KEY, _BETWEEN, _SETS + _NOTE + _LATER_KEY], False),
    ([_KEY, _BETWEEN, _OTHER_NOTE + _LATER_KEY], [_KEY, _BETWEEN, _NOTE + _OTHER_NOTE + _LATER_KEY], False),
    # A note or a parameter set the header does not hold.
    ([_KEY, _BETWEEN], [_OTHER_NOTE + _KEY, _BETWEEN], False),
    ([_KEY, _BETWEEN], [_OTHER_SET + _KEY, _BETWEEN], False),
    # The header's own units, but in front of a picture that is no key
    # picture, after the key picture, or between two parts of it.
    ([_KEY, _BETWEEN], [_KEY, _SETS + _BETWEEN], False),
    ([_KEY, _BETWEEN], [_KEY + _NOTE, _BETWEEN], False),
    ([_KEY + _LATER_KEY, _BETWEEN], [_KEY + _NOTE + _LATER_KEY, _BETWEEN], False),
    # A stream with a parameter set of its own, which a copy of the header's could undo.
    ([_OTHER_SET + _KEY, _LATER_KEY], [_OTHER_SET + _KEY, _SETS + _LATER_KEY], False),
    # A unit lost from the front of a packet and from its end, a picture changed, a picture in another order.
    ([_NOTE + _KEY, _BETWEEN], [_KEY, _BETWEEN], False),
    ([_KEY + _LAST, _BETWEEN], [_KEY, _BETWEEN], False),
    ([_KEY, _BETWEEN], [_KEY, _unit(1, b"another one between")], False),
    ([_KEY + _BETWEEN + _LAST], [_KEY + _LAST + _BETWEEN], False),
    # The same units end to end, one of them moved into the next packet.
    ([_KEY + _BETWEEN, _LAST], [_KEY, _BETWEEN + _LAST], False),
])
def test_an_hevc_copy_may_add_only_its_headers_units_in_front_of_key_pictures(tmp_path, monkeypatch, engine, rebuilt, same):
    assert _canned_hevc(monkeypatch, tmp_path, engine, rebuilt) is same


def test_an_hevc_copy_with_another_header_is_not_the_same_picture(tmp_path, monkeypatch):
    packets = [_KEY, _BETWEEN]
    assert _canned_hevc(monkeypatch, tmp_path, packets, packets) is True
    other = _header(_VIDEO_SET, _SEQUENCE_SET, _OTHER_SET, _NOTE)
    assert _canned_hevc(monkeypatch, tmp_path, packets, packets, rebuilt_header=other) is False
    # A header that cannot be read, or is cut short, says nothing about what may be added.
    assert _canned_hevc(monkeypatch, tmp_path, packets, packets, header="") is False
    assert _canned_hevc(monkeypatch, tmp_path, packets, packets, header="not hexadecimal") is False
    assert _canned_hevc(monkeypatch, tmp_path, packets, packets, header=_HEADER[:-4]) is False
    assert _canned_hevc(monkeypatch, tmp_path, packets, packets, header=_HEADER + "00") is False


def test_how_long_a_units_length_is_comes_from_the_header(tmp_path, monkeypatch):
    def two(unit):
        return _unit(unit[4] >> 1, unit[6:], length_bytes=2)
    packets = [two(_KEY), two(_BETWEEN)]
    header = _header(two(_VIDEO_SET), two(_SEQUENCE_SET), two(_PICTURE_SET), length_bytes=2)
    added = [two(_VIDEO_SET) + two(_SEQUENCE_SET) + two(_PICTURE_SET) + two(_KEY), two(_BETWEEN)]
    assert _canned_hevc(monkeypatch, tmp_path, packets, added, header=header) is True
    # Read with the wrong length, the same packets are not units at all.
    assert _canned_hevc(monkeypatch, tmp_path, packets, added, header=_header(_VIDEO_SET, _SEQUENCE_SET, _PICTURE_SET)) is False


@pytest.mark.parametrize("packets, claimed, status", [
    # The stream ends inside the last packet, and goes on after it.
    ([_KEY, _BETWEEN], [len(_KEY), len(_BETWEEN) + 3], 0),
    ([_KEY, _BETWEEN], [len(_KEY), len(_BETWEEN) - 3], 0),
    ([_KEY, _BETWEEN, _LAST], [len(_KEY), len(_BETWEEN)], 0),
    # A packet said to hold nothing.
    ([_KEY, _BETWEEN], [len(_KEY) + len(_BETWEEN), 0], 0),
    # A unit said to be longer than its packet, and one shorter than its own header.
    ([_KEY, (40).to_bytes(4, "big") + b"\x02\x01" + bytes(20)], None, 0),
    ([_KEY, (1).to_bytes(4, "big") + b"\x02" + _BETWEEN], None, 0),
    # All of it, from an ffmpeg that then reported an error.
    ([_KEY, _BETWEEN], None, 1),
])
def test_an_hevc_picture_that_is_not_whole_is_not_the_same_picture(tmp_path, monkeypatch, packets, claimed, status):
    # The same bytes in both files, so only how they were read can tell them apart.
    assert _canned_hevc(monkeypatch, tmp_path, packets, packets, status=status, claimed=claimed) is False


def test_a_packet_too_big_to_hold_is_not_read(tmp_path, monkeypatch):
    packets = [_KEY, _BETWEEN]
    monkeypatch.setattr(interleave, "_HEVC_PACKET_LIMIT", len(_BETWEEN))
    assert _canned_hevc(monkeypatch, tmp_path, packets, packets) is True
    monkeypatch.setattr(interleave, "_HEVC_PACKET_LIMIT", len(_BETWEEN) - 1)
    assert _canned_hevc(monkeypatch, tmp_path, packets, packets) is False


def test_readers_stopped_part_way_are_not_left_running(tmp_path, monkeypatch):
    readers = []
    assert _canned_hevc(monkeypatch, tmp_path, [_KEY, _BETWEEN], [_LATER_KEY, _BETWEEN], readers=readers) is False
    assert [reader.killed for reader in readers] == [True, True]
    # Read to the end, they are left to finish by themselves.
    readers.clear()
    assert _canned_hevc(monkeypatch, tmp_path, [_KEY, _BETWEEN], [_KEY, _BETWEEN], readers=readers) is True
    assert [reader.killed for reader in readers] == [False, False]


class _CannedRead:
    """Stands in for ffprobe's packet read: hands back *lines* and exits 0."""

    def __init__(self, lines):
        self.stdout = iter(lines)
        self.killed = False

    def wait(self):
        return 0

    def poll(self):
        return 0

    def kill(self):
        self.killed = True


def _line(stream, time, extra="", digest="CRC32:0a1b2c3d", size="size=280,", length="0.100000"):
    return f"stream_index={stream},pts_time={time},duration_time={length},{size}data_hash={digest}{extra}\n"


# A packet's side data, as some ffprobe versions add it to the packet's own line.
_SIDE_DATA = ",side_data_type=Skip Samples,skip_samples=0,discard_padding=648,skip_reason=0,discard_reason=0"


@pytest.mark.parametrize("lines, trusted", [
    # The description (stream 0) a second behind the picture (stream 1).
    ([_line(1, "0.000000"), _line(1, "1.000000"), _line(0, "0.000000")], True),
    # The same with side data on the description's line: it is not mistaken for the hash.
    ([_line(1, "0.000000"), _line(1, "1.000000"), _line(0, "0.000000", extra=_SIDE_DATA)], True),
    # A line cut short: what else is missing cannot be known.
    ([_line(1, "0.000000"), _line(0, "0.000000"), "stream_index=1,pts_time=1.000000\n"], False),
    # A packet with its hash but no time, and one with no size.
    ([_line(1, "0.000000"), _line(1, "1.000000"), "stream_index=0,duration_time=0.100000,size=280,data_hash=CRC32:0a1b2c3d\n"], False),
    ([_line(1, "0.000000"), _line(1, "1.000000"), _line(0, "0.000000", size="")], False),
    # A packet with no hash of its bytes, with something else where the hash
    # goes, or with a hash that is not eight hexadecimal digits.
    ([_line(1, "0.000000"), _line(1, "1.000000"), _line(0, "0.000000", digest="")], False),
    ([_line(1, "0.000000"), _line(1, "1.000000"), _line(0, "0.000000", digest="Skip Samples")], False),
    ([_line(1, "0.000000"), _line(1, "1.000000"), _line(0, "0.000000", digest="CRC32:0a1b2c")], False),
    ([_line(1, "0.000000"), _line(1, "1.000000"), _line(0, "0.000000", digest="CRC32:not-hex!")], False),
    # Lines without the fields' names say nothing about any packet.
    (["1,0.000000,0.100000,280,CRC32:0a1b2c3d\n", "0,0.000000,0.023000,Skip Samples,0,648,0,0\n"], False),
    # No packet of the description at all: nothing was late, and nothing was measured.
    ([_line(1, "0.000000"), _line(1, "1.000000")], False),
])
def test_a_read_that_is_not_whole_is_not_trusted(tmp_path, monkeypatch, lines, trusted):
    monkeypatch.setattr(interleave.subprocess, "Popen", lambda *arguments, **keywords: _CannedRead(lines))
    layout = interleave.measure(tmp_path / "ad_film.mkv", 0, [0, 1])
    if not trusted:
        assert layout is None
        return
    assert layout.lag == pytest.approx(1.0) and layout.packets == {0: 1, 1: 2}
    # The description's digest is of its hash and nothing else on the line.
    monkeypatch.setattr(interleave.subprocess, "Popen",
                        lambda *arguments, **keywords: _CannedRead([_line(1, "0.000000"), _line(1, "1.000000"), _line(0, "0.000000")]))
    assert layout.content == interleave.measure(tmp_path / "ad_film.mkv", 0, [0, 1]).content


def test_an_ffprobe_that_gives_no_hashes_is_not_trusted(late_output, monkeypatch):
    # Every line would be a field short; skipping them would leave no packet late, a file in step.
    _, output = late_output
    real_popen = subprocess.Popen

    def popen(cmd, *arguments, **keywords):
        without_hash = [part.replace(",data_hash", "") for part in cmd if part not in ("-show_data_hash", "crc32")]
        return real_popen(without_hash, *arguments, **keywords)
    monkeypatch.setattr(interleave.subprocess, "Popen", popen)
    assert _store(output) is None


# ── what is not measured ──────────────────────────────────────────────────────

def test_a_layout_that_cannot_be_read_is_not_measured(late_output, monkeypatch):
    _, output = late_output
    before = output.read_bytes()
    monkeypatch.setattr(interleave, "measure", lambda *arguments: None)
    assert _store(output) is None
    assert output.read_bytes() == before


def test_a_file_whose_streams_cannot_be_read_is_not_measured(tmp_path):
    broken = tmp_path / "ad_broken.mkv"
    broken.write_bytes(b"not a video")
    assert _store(broken) is None


def test_an_mp4_is_let_through_unread(tmp_path, monkeypatch):
    probes = []
    monkeypatch.setattr(interleave, "_streams", lambda path: probes.append(path))
    assert _store(tmp_path / "ad_film.mp4") is None
    assert probes == []


def test_the_description_is_not_measured_against_attachments_or_subtitles():
    streams = [
        {"index": 0, "codec_type": "audio", "disposition": {"visual_impaired": 1}},
        {"index": 1, "codec_type": "video", "disposition": {}},
        {"index": 2, "codec_type": "video", "disposition": {"attached_pic": 1}},
        {"index": 3, "codec_type": "audio", "disposition": {}},
        {"index": 4, "codec_type": "subtitle", "disposition": {}},
        {"index": 5, "codec_type": "attachment", "disposition": {}},
    ]
    assert interleave._description_and_dense(streams) == (0, [0, 1, 3])


# ── through the run ───────────────────────────────────────────────────────────

def _fake_engine(monkeypatch, output):
    """Stand in for the engine: put *output* where describealaign would."""
    def fake_run(cmd, timeout=None):
        run_dir = cmd[cmd.index("--output_dir") + 1]
        shutil.copy(output, f"{run_dir}/{output.name}")
        return 0, "", ""
    monkeypatch.setattr(aligner, "_run_subprocess", fake_run)
    monkeypatch.setattr(aligner, "_conform_pal_audio", lambda video, audio, work_dir: audio)


def _run_engine(tmp_path, source):
    return aligner.run(source, tmp_path / "description.mka", tmp_path / "out", tmp_path / "align")


def test_a_run_does_not_read_or_rebuild_its_output(late_output, tmp_path, monkeypatch):
    # Whether the recording is kept is decided after the run, and a refused
    # one is thrown away: the read and the second copy would be wasted on it.
    source, output = late_output
    _fake_engine(monkeypatch, output)
    real_measure = interleave.measure
    reads = []

    def measure(path, description, dense):
        reads.append(path.name)
        return real_measure(path, description, dense)
    monkeypatch.setattr(interleave, "measure", measure)
    result = _run_engine(tmp_path, source)
    assert reads == []
    assert result.output is not None and result.output.read_bytes() == output.read_bytes()
    assert _leftovers(result.output) == []


def test_an_accepted_runs_file_gets_its_description_in_step(late_output, tmp_path, monkeypatch):
    source, output = late_output
    _fake_engine(monkeypatch, output)
    result = _run_engine(tmp_path, source)
    lag = aligner.store_description_beside_picture(result)
    assert lag is not None and lag < interleave._REBUILD_ABOVE_SECONDS
    assert _lag(result.output) == pytest.approx(lag)


def test_the_rebuilt_copy_is_checked_as_the_engines_file_was(late_output, tmp_path, monkeypatch):
    source, output = late_output
    _fake_engine(monkeypatch, output)
    real_validate = aligner._validate_media_output
    checked = []

    def validate(video, candidate, **settings):
        checked.append((video, candidate.name, settings))
        return real_validate(video, candidate, **settings)
    monkeypatch.setattr(aligner, "_validate_media_output", validate)
    result = aligner.run(source, tmp_path / "description.mka", tmp_path / "out", tmp_path / "align",
                         ad_default=True)
    assert aligner.store_description_beside_picture(result) < interleave._REBUILD_ABOVE_SECONDS
    settings = {"ad_default": True, "reference_stream": 0}
    assert checked == [(source, output.name, settings), (source, f".rebuilding.{output.name}", settings)]


def test_an_output_that_cannot_be_rebuilt_is_handed_on_with_its_figure(late_output, tmp_path, monkeypatch):
    source, output = late_output
    _fake_engine(monkeypatch, output)
    monkeypatch.setattr(interleave, "_rebuilt_copy", lambda *arguments: None)
    result = _run_engine(tmp_path, source)
    assert aligner.store_description_beside_picture(result) == _LATE_BY
    assert result.output.read_bytes() == output.read_bytes()


def test_a_rebuilt_copy_that_fails_the_runs_checks_is_not_used(late_output, tmp_path, monkeypatch):
    source, output = late_output
    _fake_engine(monkeypatch, output)
    real_validate = aligner._validate_media_output

    def validate(video, candidate, **settings):
        if candidate.name.startswith(".rebuilding"):
            return False
        return real_validate(video, candidate, **settings)
    monkeypatch.setattr(aligner, "_validate_media_output", validate)
    result = _run_engine(tmp_path, source)
    assert aligner.store_description_beside_picture(result) == _LATE_BY
    assert result.output.read_bytes() == output.read_bytes()


def test_a_step_that_blows_up_leaves_the_file_to_be_published(late_output, tmp_path, monkeypatch):
    source, output = late_output
    _fake_engine(monkeypatch, output)
    result = _run_engine(tmp_path, source)

    def blow_up(output, still_valid):
        raise RuntimeError("unexpected")
    monkeypatch.setattr(interleave, "store_description_beside_picture", blow_up)
    assert aligner.store_description_beside_picture(result) is None
    assert result.output.read_bytes() == output.read_bytes()


def test_a_result_no_run_made_is_not_read(tmp_path, monkeypatch):
    reads = []
    monkeypatch.setattr(interleave, "store_description_beside_picture",
                        lambda output, still_valid: reads.append(output))
    result = aligner.AlignResult(tmp_path / "ad_film.mkv", None)
    assert aligner.store_description_beside_picture(result) is None
    assert reads == []


# ── picture captions that come back without their lengths ────────────────────

# Four packets of a Blu-ray's picture captions as ffprobe read them from an
# engine file (The Super Mario Galaxy Movie's remux): a picture, the packet
# that clears it, and again. Each: its time, the length ffmpeg's muxer gave
# it, its size and the hash of its bytes.
_PICTURE_CAPTIONS = [
    ("17.901000", "1.501000", 4684, "CRC32:5d1f0a01"), ("19.403000", "0.021000", 30, "CRC32:5d1f0a02"),
    ("19.486000", "1.292000", 13131, "CRC32:5d1f0a03"), ("20.779000", "0.021000", 30, "CRC32:5d1f0a04"),
]
_PICTURE_CAPTION_STREAM = {"index": 2, "codec_type": "subtitle", "codec_name": "hdmv_pgs_subtitle"}
_TEXT_CAPTION_STREAM = {"index": 2, "codec_type": "subtitle", "codec_name": "subrip"}


def _captions_with(lengths=None, times=None, digests=None):
    """``_PICTURE_CAPTIONS`` with other *lengths*, *times* or *digests*, each
    a list with None where the packet keeps its own."""
    captions = []
    for number, (time, length, size, digest) in enumerate(_PICTURE_CAPTIONS):
        captions.append((
            (times[number] if times else None) or time,
            (lengths[number] if lengths else None) or length,
            size,
            (digests[number] if digests else None) or digest,
        ))
    return captions


_NO_LENGTHS = ["N/A", "N/A", "N/A", "N/A"]


def _read_of(monkeypatch, tmp_path, captions, late):
    """What ``measure`` makes of ffprobe's read of a file with a description
    (stream 0), a picture (stream 1) and *captions* (stream 2): stored 40 s
    behind the picture as the engine leaves it with *late*, beside it as a
    rebuilt copy has it without."""
    description = [_line(0, "0.000000")]
    picture = [_line(1, "0.000000"), _line(1, "20.000000"), _line(1, "40.000000")]
    theirs = [_line(2, time, digest=digest, size=f"size={size},", length=length) for time, length, size, digest in captions]
    lines = picture + theirs + description if late else description + picture + theirs
    with monkeypatch.context() as patch:
        patch.setattr(interleave.subprocess, "Popen", lambda *arguments, **keywords: _CannedRead(lines))
        return interleave.measure(tmp_path / "ad_film.mkv", 0, [0, 1])


def test_picture_captions_that_come_back_without_their_lengths_are_the_same_captions(tmp_path, monkeypatch):
    before = _read_of(monkeypatch, tmp_path, _PICTURE_CAPTIONS, late=True)
    after = _read_of(monkeypatch, tmp_path, _captions_with(lengths=_NO_LENGTHS), late=False)
    assert before.lag == pytest.approx(40.0) and after.lag == 0.0
    assert interleave.changed_streams(before, after) == {2: "lengths"}
    assert interleave.same_but_for_lost_lengths(before, after, _PICTURE_CAPTION_STREAM)


def test_a_copy_may_keep_some_lengths_and_leave_others_out(tmp_path, monkeypatch):
    before = _read_of(monkeypatch, tmp_path, _PICTURE_CAPTIONS, late=True)
    after = _read_of(monkeypatch, tmp_path, _captions_with(lengths=[None, "N/A", "N/A", "N/A"]), late=False)
    assert interleave.changed_streams(before, after) == {2: "lengths"}
    assert interleave.same_but_for_lost_lengths(before, after, _PICTURE_CAPTION_STREAM)


@pytest.mark.parametrize("engine, rebuilt, stream", [
    # A length that is given, and is not the one the packet had.
    (_PICTURE_CAPTIONS, _captions_with(lengths=["2.501000", "N/A", "N/A", "N/A"]), _PICTURE_CAPTION_STREAM),
    # A length where the engine's file gave none.
    (_captions_with(lengths=[None, "N/A", None, None]), _captions_with(lengths=["N/A", "0.021000", "N/A", "N/A"]), _PICTURE_CAPTION_STREAM),
    # The bytes of one caption changed as well.
    (_PICTURE_CAPTIONS, _captions_with(lengths=_NO_LENGTHS, digests=[None, None, "CRC32:00000bad", None]), _PICTURE_CAPTION_STREAM),
    # Text captions: a line of text has no other end than its length.
    (_PICTURE_CAPTIONS, _captions_with(lengths=_NO_LENGTHS), _TEXT_CAPTION_STREAM),
])
def test_only_a_missing_length_of_a_picture_caption_is_set_aside(tmp_path, monkeypatch, engine, rebuilt, stream):
    before = _read_of(monkeypatch, tmp_path, engine, late=True)
    after = _read_of(monkeypatch, tmp_path, rebuilt, late=False)
    assert interleave.changed_streams(before, after) == {2: "lengths"}
    assert not interleave.same_but_for_lost_lengths(before, after, stream)


def test_lengths_that_cannot_be_compared_are_not_called_missing(tmp_path, monkeypatch):
    before = _read_of(monkeypatch, tmp_path, _PICTURE_CAPTIONS, late=True)
    after = _read_of(monkeypatch, tmp_path, _captions_with(lengths=_NO_LENGTHS), late=False)
    del after.lengths[2]
    assert not interleave.same_but_for_lost_lengths(before, after, _PICTURE_CAPTION_STREAM)


def _why_not(monkeypatch, tmp_path, before, after, captions):
    """What the step decides about a rebuilt copy read as *after*, of an
    engine file read as *before* whose third stream is *captions*."""
    streams = [
        {"index": 0, "codec_type": "audio", "codec_name": "mp3"},
        {"index": 1, "codec_type": "video", "codec_name": "h264"},
        captions,
    ]
    monkeypatch.setattr(interleave, "_streams", lambda path: streams)
    monkeypatch.setattr(interleave, "measure", lambda *arguments: after)
    reason, layout = interleave._why_not_used(
        tmp_path / "ad_film.mkv", tmp_path / ".rebuilding.ad_film.mkv", before, streams, lambda candidate: True)
    assert layout is after
    return reason


def test_a_copy_whose_picture_captions_lost_their_lengths_is_used(tmp_path, monkeypatch):
    before = _read_of(monkeypatch, tmp_path, _PICTURE_CAPTIONS, late=True)
    after = _read_of(monkeypatch, tmp_path, _captions_with(lengths=_NO_LENGTHS), late=False)
    assert _why_not(monkeypatch, tmp_path, before, after, _PICTURE_CAPTION_STREAM) is None


def test_a_copy_whose_text_captions_lost_their_lengths_is_not_used(tmp_path, monkeypatch):
    before = _read_of(monkeypatch, tmp_path, _PICTURE_CAPTIONS, late=True)
    after = _read_of(monkeypatch, tmp_path, _captions_with(lengths=_NO_LENGTHS), late=False)
    assert _why_not(monkeypatch, tmp_path, before, after, _TEXT_CAPTION_STREAM) == "the rebuild changed the lengths of stream 2"


def test_missing_lengths_do_not_excuse_picture_captions_that_moved(tmp_path, monkeypatch):
    before = _read_of(monkeypatch, tmp_path, _PICTURE_CAPTIONS, late=True)
    moved = _captions_with(lengths=_NO_LENGTHS, times=["18.601000", None, None, None])
    after = _read_of(monkeypatch, tmp_path, moved, late=False)
    assert _why_not(monkeypatch, tmp_path, before, after, _PICTURE_CAPTION_STREAM) == "the rebuild changed the times of stream 2"
