"""Keeps a described file's description track stored beside the picture it belongs to.

The engine muxes the description from one ffmpeg input and the video file from
another. ffmpeg reads its inputs in step with whichever output stream is
furthest behind, and a subtitle track that has gone quiet (or a cover picture,
which never speaks again) is always the one furthest behind, so the
description's input is held back until that track's next packet. The muxer
waits 30 s for it (the engine's interleave window), then writes the picture
without it, and the description lands in the file late by the rest of the gap:
minutes, on an ordinary episode. Its timestamps are right, so every other check
passes. A player streaming the file runs out of description sound there, stalls,
and drops the part that arrives too late (Percy Jackson S03, 2026-12-18: EchoFin
froze about 10 s at 40:21 of E02 on every pass, where the track sat 102 s late;
E01's sat 896 s late; a film with a cover picture had its whole track at the
end of the file).

So the engine's output is measured, and one whose description is stored late
is rebuilt: mkvmerge reads the file through two readers, one for the
description track alone and one for everything else. That copies every packet
and holds neither reader's packets in memory. A single reader, ffmpeg's or
mkvmerge's, would have to hold a whole gap's worth of picture in memory to put
the description back beside it.

The rebuilt copy takes the engine's file's place only once it has been checked:
every stream has the same codec and header and holds the same packets at the
same times (see ``Layout`` for what is compared), the description is stored
nearer the picture than it was,
and the copy passes the same checks the engine's file passed. A rebuild
that cannot run, or a copy that fails a check, leaves the engine's file as it
was. That file is what was published before this module existed and it plays,
with a stall on some players, so it is still published; how late its
description is stored goes in the decision record.

Only a file that is about to be published is measured (see
``aligner.store_description_beside_picture``): a recording the gate refuses is
thrown away, and reading and rebuilding it first would be wasted.

Only Matroska is measured and rebuilt. mkvmerge writes nothing else, and where
an MP4 output's description is stored has not been measured.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
from array import array
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger(__name__)

_MATROSKA_SUFFIXES = (".mkv", ".mka", ".mk3d")
# A file muxed in step keeps its description within about a third of a second
# of the picture (measured: 0.12 to 0.35 s on engine outputs with no quiet
# track and on rebuilt ones). Past this it is rebuilt. A player's buffer covers
# a few seconds (EchoFin's stalls began at 13 s).
_REBUILD_ABOVE_SECONDS = 1.0
# Reading every packet's time reads the whole file: minutes for a 60 GB remux
# on NFS, the same budget as the packet count in aligner.
_PACKET_READ_TIMEOUT_SEC = 900
_PROBE_TIMEOUT_SEC = 120
# The rebuild reads the file twice and writes it once.
_REBUILD_TIMEOUT_SEC = 3 * 3600
# mkvmerge exits 1 when it finished with warnings. A warning is something this
# code did not expect, so that copy is not used either.
_MKVMERGE_OK = 0
# How far a packet's time may differ between the engine's file and the rebuilt
# copy. mkvmerge works a sound track's times out from its sample count, which
# lands a few milliseconds from ffmpeg's rounding on some packets (measured:
# 1 ms on 2673 of 4308 AAC packets at 44.1 kHz; 3 ms at most across six real
# files). A shift anyone could hear or see is far above this.
_TIME_TOLERANCE_SECONDS = 0.010
# A packet ffprobe gives no time for in one file and a time for in the other
# has nothing to be compared with. mkvmerge leaves one such at the start of a
# TrueHD track (measured: the second of 107,940 packets). This share of a
# stream's packets, and always one, may be like that.
_UNTIMED_SHARE_ALLOWED = 0.001
# mkvmerge takes the access unit delimiter out of every H.264 picture it copies
# (measured on a Blu-ray remux: the same six bytes off each of 2158 packets, a
# two-byte unit that marks where a picture starts, which Matroska's own framing
# already says). So a picture track whose bytes differ is compared again,
# packet by packet, with the delimiters and filler set aside in both files by
# the ffmpeg filter that does it for that codec; one with no such filter stays
# different.
_WITHOUT_DELIMITERS = {
    "h264": "h264_metadata=aud=remove:delete_filler=1",
}
# The hash of a packet's bytes as ffmpeg's framehash writes it.
_FRAME_HASH = re.compile(r"[0-9a-fA-F]{64}")
# An HEVC track mkvmerge writes its own way: it puts a copy of what the
# track's header holds in front of key pictures, and takes nothing out.
# Measured on two x265 episodes, whose headers both hold three parameter sets
# and the encoder's supplemental note. Call the Midwife S11E07 (the first four
# minutes, 6002 pictures; a file of ffmpeg's kind, with nothing of the header
# in any picture): the first picture gains all four units (2451 bytes), each
# of the 67 later key pictures the parameter sets (89 bytes). The Big Bang
# Theory S09E12 (the first two minutes; a file of mkvmerge's own kind, whose
# first picture carries them already): each of the 22 later key pictures
# gains the parameter sets, and the second key picture the note again. The
# header itself comes out byte for byte the same.
#
# So an HEVC track whose bytes differ is read again, packet by packet and
# unit by unit, the two files side by side. Each packet of the copy must hold
# every unit of the engine's packet, in order and byte for byte. What it holds
# besides must be a unit of the track's header, byte for byte, in front of a
# key picture: a decoder is given the header's units before the first picture
# anyway. That only holds while the stream never replaces one of them, so a
# stream with a parameter set of its own that the header does not hold is
# not compared this way and stays different. In the same way the header's
# supplemental note may always stand in front of the first picture and of
# any note that picture has of its own, and in front of a later key picture
# only while the stream has carried no note of its own (kinds 39 and 40),
# which a copy of the header's could override.
# Delimiters (35) and filler (38) are passed over in both files: they say
# nothing about a picture, and mkvmerge takes them out of H.264.
_HEVC_PARAMETER_SETS = (32, 33, 34)
_HEVC_NOTES = (39, 40)
_HEVC_PASSED_OVER = (35, 38)
# A unit of these kinds is (part of) a picture; of these, a key picture.
_HEVC_PICTURE_BELOW = 32
_HEVC_KEY_PICTURES = range(16, 24)
_HEVC_HEADER_BYTES = 2
# The biggest packet read into memory, with a copy of each of its units, for
# each of the two files. A picture of a 4K Blu-ray is a few megabytes.
_HEVC_PACKET_LIMIT = 64 << 20
# Where an HEVC track's header says how many bytes each unit's length takes in
# a packet, how many lists of units follow, and where the first list starts.
_HVCC_LENGTH_SIZE_AT = 21
_HVCC_LISTS_AT = 22
_HVCC_FIRST_LIST_AT = 23
# mkvmerge also rewrites the line break inside a two-line caption, a bare LF,
# as CR LF (measured: 135 captions of one track of Percy Jackson S03E05), and
# leaves off the zero byte some muxers put at the end of a styled caption
# (measured: one byte off every caption of Call the Midwife S11E07). Neither
# changes what a viewer sees. So a text subtitle track whose bytes differ is
# compared again, caption by caption, with every CR LF read as LF and closing
# zero bytes left off in both files.
_TEXT_CAPTIONS = ("subrip", "ass", "ssa", "webvtt", "text")
# A Blu-ray's captions are pictures, and each one stays up until a later packet
# of the track clears or replaces it: the track times itself. The length the
# container gives each packet only repeats that, and players do not read it.
# ffmpeg's muxer writes those lengths and mkvmerge v82 leaves every one of
# them out (v92 keeps them; measured on The Super Mario Galaxy Movie's remux,
# five such tracks). So a track of these that differs only in its lengths is
# looked at again: a length may be missing from the copy, never different.
_SELF_TIMED_CAPTIONS = ("hdmv_pgs_subtitle",)
# Left to itself mkvmerge also takes the spaces and tabs off both ends of every
# line of a text caption, and captions made from a broadcast's are pushed
# sideways with exactly those (measured: 10,768 captions of 29 files, most of
# them Family Guy seasons 19 to 21, each rebuilt copy refused for it). That is
# the caption's own text, so it is not set aside: mkvmerge is told to keep it.
_KEEP_CAPTION_SPACES = ("--engage", "keep_whitespaces_in_text_subtitles")
# The hash of a packet's bytes as ffprobe writes it.
_PACKET_HASH = re.compile(r"CRC32:[0-9a-fA-F]{8}")
# The rebuilt copy is written beside the output under this name until it is checked.
_REBUILT_PREFIX = ".rebuilding."
# What mkvmerge calls each kind of track ffprobe lists.
_MKVMERGE_KIND = {"audio": "audio", "video": "video", "subtitle": "subtitles"}


@dataclass
class Layout:
    """What one read of a file's packets, in the order they are stored, found."""

    # How late the description track is stored at its worst, in seconds.
    lag: float = 0.0
    # The description's own time at that point, for the log.
    lag_at: Optional[float] = None
    # How many packets each stream holds, by stream index.
    packets: dict[int, int] = field(default_factory=dict)
    # Every packet's time, in the order the stream stores them, by stream index.
    times: dict[int, array] = field(default_factory=dict)
    # A digest of every packet's bytes, in order, by stream index.
    content: dict[int, str] = field(default_factory=dict)
    # How many bytes each packet holds, by stream index: where one caption or
    # picture ends and the next begins when a stream is read again on its own.
    sizes: dict[int, array] = field(default_factory=dict)
    # For the other streams (subtitles): how long each packet stays on screen.
    lengths: dict[int, array] = field(default_factory=dict)


def late_note(lag: Optional[float]) -> Optional[str]:
    """What to tell whoever hears that a file was described when its
    description is still stored *lag* seconds late. None for a file in step,
    and for one that was not measured."""
    if lag is None or lag <= _REBUILD_ABOVE_SECONDS:
        return None
    return (f"the description is stored {lag:.0f} s behind the picture in the file and could not be "
            "moved beside it, so a player that streams the file may freeze there")


def _is_matroska(path: Path) -> bool:
    return path.suffix.lower() in _MATROSKA_SUFFIXES


def _streams(path: Path) -> Optional[list[dict]]:
    """The file's streams as ffprobe lists them, each with a hash of its
    header, or None when the file cannot be read."""
    cmd = ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_data_hash", "sha256", str(path)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=_PROBE_TIMEOUT_SEC, check=False)
    except (subprocess.TimeoutExpired, OSError) as exc:
        logger.warning("ffprobe failed on %s: %s", path, exc)
        return None
    if proc.returncode != 0:
        logger.warning("ffprobe returned %d for %s: %s", proc.returncode, path, proc.stderr.strip())
        return None
    try:
        return json.loads(proc.stdout).get("streams", [])
    except json.JSONDecodeError as exc:
        logger.warning("ffprobe JSON parse failed for %s: %s", path, exc)
        return None


def _headers(streams: list[dict]) -> Optional[dict[int, tuple]]:
    """Each stream's kind, codec and header (its size and ffprobe's hash of
    it), by stream index. None when ffprobe hashed a header it reports no hash
    for. A stream's header is what its packets are read by: a picture's
    parameter sets, the styles of styled subtitles. An attachment's is the
    font or picture itself."""
    headers: dict[int, tuple] = {}
    for stream in streams:
        size = stream.get("extradata_size") or 0
        digest = stream.get("extradata_hash")
        if size and not digest:
            return None
        headers[stream.get("index")] = (stream.get("codec_type"), stream.get("codec_name"), size, digest)
    return headers


def changed_headers(streams: list[dict], other_streams: list[dict]) -> Optional[list]:
    """The indexes of the streams whose kind, codec or header is not the same
    in both lists. None when a header could not be compared."""
    one = _headers(streams)
    other = _headers(other_streams)
    if one is None or other is None:
        return None
    return sorted(index for index in set(one) | set(other) if one.get(index) != other.get(index))


def _is_attachment(stream: dict) -> bool:
    """Whether ffprobe's *stream* is one of the file's attachments: a font, or
    a cover picture. ffprobe lists those among the streams; to Matroska, and so
    to mkvmerge, they are not tracks."""
    if stream.get("codec_type") == "attachment":
        return True
    return bool((stream.get("disposition") or {}).get("attached_pic"))


def _description_and_dense(streams: list[dict]) -> tuple[Optional[int], list[int]]:
    """The description track's stream index, and the indexes of every stream
    that has a packet for each moment of the file: the sound and the picture.

    The engine writes the description as the first audio stream. Subtitles and
    attachments are left out of the comparison: they are the quiet streams,
    and where they sit says nothing about where the description should.
    """
    description: Optional[int] = None
    dense: list[int] = []
    for stream in streams:
        kind = stream.get("codec_type")
        if kind not in ("audio", "video") or _is_attachment(stream):
            continue
        index = stream.get("index")
        if index is None:
            continue
        dense.append(index)
        if kind == "audio" and description is None:
            description = index
    return description, dense


def _seconds(text: str) -> float:
    """ffprobe's figure as a number; not-a-number where it gave none ("N/A")."""
    try:
        return float(text)
    except ValueError:
        return math.nan


def _packet(line: str) -> Optional[tuple[int, float, float, int, str]]:
    """One line of ffprobe's packet read as the packet's stream, its time, its
    length on screen, its size in bytes and the hash of those bytes. None for
    a line that is no packet's.

    The fields are read by name, so whatever else ffprobe adds to a line (a
    packet's side data, in some versions) is not taken for one of them. Raises
    ValueError for a packet that lacks a field, or whose hash is not a hash:
    what else such a read is missing cannot be known.
    """
    named: dict[str, str] = {}
    for part in line.strip().split(","):
        name, found, value = part.partition("=")
        if found:
            named.setdefault(name, value)
    if "stream_index" not in named:
        return None
    digest = named.get("data_hash", "")
    if _PACKET_HASH.fullmatch(digest) is None:
        raise ValueError(f"no hash of the packet's bytes in {line.strip()!r}")
    if "pts_time" not in named or "duration_time" not in named:
        raise ValueError(f"no time or length in {line.strip()!r}")
    if not named["stream_index"].isdigit() or not named.get("size", "").isdigit():
        raise ValueError(f"no stream or size in {line.strip()!r}")
    return (int(named["stream_index"]), _seconds(named["pts_time"]), _seconds(named["duration_time"]),
            int(named["size"]), digest)


def _apart(one: array, other: array) -> bool:
    """Whether two streams' lists of times differ anywhere by more than the
    tolerance, or too many of them are given in one list and not the other."""
    if len(one) != len(other):
        return True
    one_sided = 0
    for first, second in zip(one, other):
        if math.isnan(first) or math.isnan(second):
            if math.isnan(first) != math.isnan(second):
                one_sided += 1
        elif abs(first - second) > _TIME_TOLERANCE_SECONDS:
            return True
    return one_sided > max(1, int(len(one) * _UNTIMED_SHARE_ALLOWED))


def changed_streams(before: Layout, after: Layout) -> dict[int, str]:
    """The streams that do not hold the same packets at the same times in
    *after* as in *before*, each with what changed: its packet "count", its
    "times", its captions' "lengths", or (those being the same) its "bytes"."""
    changed: dict[int, str] = {}
    for index in sorted(set(before.packets) | set(after.packets)):
        if before.packets.get(index) != after.packets.get(index):
            changed[index] = "count"
        elif _apart(before.times[index], after.times[index]):
            changed[index] = "times"
        elif (index in before.lengths) != (index in after.lengths):
            changed[index] = "lengths"
        elif index in before.lengths and _apart(before.lengths[index], after.lengths[index]):
            changed[index] = "lengths"
        elif before.content.get(index) != after.content.get(index):
            changed[index] = "bytes"
    return changed


def same_but_for_lost_lengths(before: Layout, after: Layout, stream: dict) -> bool:
    """Whether *stream*, whose packets are at the same times in *after* as in
    *before*, is a track of captions that time themselves (see
    ``_SELF_TIMED_CAPTIONS``) holding the same bytes, with nothing changed but
    packets no longer being given a length. A length that is given must be
    the one the packet had."""
    if stream.get("codec_name") not in _SELF_TIMED_CAPTIONS:
        return False
    index = stream.get("index")
    if before.content.get(index) != after.content.get(index):
        return False
    lengths, kept = before.lengths.get(index, ()), after.lengths.get(index, ())
    if len(kept) != len(lengths):
        return False
    for was, now in zip(lengths, kept):
        if not math.isnan(now) and not abs(was - now) <= _TIME_TOLERANCE_SECONDS:
            return False
    return True


def _picture_without_delimiters(path: Path, index: int, bitstream_filter: str) -> Optional[str]:
    """A digest of picture stream *index*, packet by packet (each packet's
    size and the hash of its bytes), with the delimiters set aside by
    *bitstream_filter*. None when it cannot be worked out."""
    cmd = [
        "ffmpeg", "-v", "error", "-i", str(path),
        "-map", f"0:{index}", "-c", "copy", "-bsf:v", bitstream_filter,
        "-f", "framehash", "-hash", "sha256", "-",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=_PACKET_READ_TIMEOUT_SEC, check=False)
    except (subprocess.TimeoutExpired, OSError) as exc:
        logger.warning("ffmpeg could not hash stream %d of %s: %s", index, path, exc)
        return None
    if proc.returncode != 0:
        logger.warning("ffmpeg returned %d hashing stream %d of %s: %s", proc.returncode, index, path, proc.stderr.strip())
        return None
    digest = hashlib.sha256()
    packets = 0
    for line in proc.stdout.splitlines():
        if line.startswith("#extradata"):
            # The size and hash of the track's header, which must be the same too.
            digest.update(("".join(line.split()) + ";").encode())
            continue
        if not line.strip() or line.startswith("#"):
            continue
        # The stream, two times, a length, then the packet's size and hash.
        fields = [part.strip() for part in line.split(",")]
        if len(fields) < 6 or not fields[4].isdigit() or _FRAME_HASH.fullmatch(fields[5]) is None:
            logger.warning("ffmpeg's hash of stream %d of %s cannot be used: %r", index, path, line)
            return None
        digest.update(f"{fields[4]},{fields[5].lower()};".encode())
        packets += 1
    if packets == 0:
        logger.warning("ffmpeg hashed no packet of stream %d of %s.", index, path)
        return None
    return f"{packets}:{digest.hexdigest()}"


def _hevc_header_units(header: bytes) -> Optional[tuple[int, list[bytes]]]:
    """What an HEVC track's header (Matroska's codec private, an
    HEVCDecoderConfigurationRecord) holds: how many bytes each unit's length
    takes in a packet, and the header's own units. None when it is not whole."""
    if len(header) < _HVCC_FIRST_LIST_AT:
        return None
    length_bytes = (header[_HVCC_LENGTH_SIZE_AT] & 3) + 1
    units: list[bytes] = []
    at = _HVCC_FIRST_LIST_AT
    for _ in range(header[_HVCC_LISTS_AT]):
        # Each list: a byte for the kind of unit, two for how many there are,
        # then each unit behind its size in two bytes.
        count = int.from_bytes(header[at + 1:at + 3], "big")
        at += 3
        for _ in range(count):
            size = int.from_bytes(header[at:at + 2], "big")
            at += 2
            units.append(header[at:at + size])
            at += size
    # A list or a unit cut short leaves the place past the end, and it never
    # comes back, so this one check covers them all.
    if at != len(header):
        return None
    return length_bytes, units


def _hevc_header(path: Path, index: int, streams: list[dict]) -> Optional[bytes]:
    """The header of track *index* (ffprobe's index, among *streams*) of
    *path*, as mkvmerge reports it. None when it cannot be read."""
    tracks = _tracks_by_stream(path, streams)
    if tracks is None or index not in tracks:
        return None
    written = (tracks[index].get("properties") or {}).get("codec_private_data")
    if not isinstance(written, str) or not written:
        logger.warning("mkvmerge reports no header for stream %d of %s.", index, path)
        return None
    try:
        return bytes.fromhex(written)
    except ValueError:
        logger.warning("mkvmerge's header for stream %d of %s is not hexadecimal.", index, path)
        return None


def _hevc_kind(unit: bytes) -> int:
    return (unit[0] >> 1) & 0x3F


def _hevc_packets(stream, sizes, length_bytes: int):
    """Each packet of an HEVC picture stream, as ffmpeg writes the stream out
    of a Matroska file, as the list of its units; delimiters and filler are
    passed over. *sizes* is how many bytes each packet holds. Raises
    ValueError when the stream is not those packets, each of whole units."""
    for size in sizes:
        if not 0 < size <= _HEVC_PACKET_LIMIT:
            raise ValueError("a packet of impossible size")
        # A packet the stream ends inside has a unit that does not fit it.
        packet = stream.read(size)
        units = []
        at = 0
        while at < size:
            length = int.from_bytes(packet[at:at + length_bytes], "big")
            at += length_bytes
            if length < _HEVC_HEADER_BYTES or at + length > len(packet):
                raise ValueError("a unit does not fit its packet")
            unit = packet[at:at + length]
            at += length
            if _hevc_kind(unit) not in _HEVC_PASSED_OVER:
                units.append(unit)
        yield units
    if stream.read(1):
        raise ValueError("the stream holds more than its packets")


def _only_header_added(engine_units: list[bytes], copy_units: list[bytes], header_units: frozenset,
                       notes_too: bool) -> bool:
    """Whether a packet of the copy holds every unit of the engine's packet,
    in order and byte for byte, and nothing besides but units of the track's
    header in front of a key picture: its parameter sets and, with
    *notes_too*, its other units (see ``_HEVC_PARAMETER_SETS``)."""
    for unit in engine_units:
        if _hevc_kind(unit) in _HEVC_PARAMETER_SETS and unit not in header_units:
            # The stream replaces what the header says, so a copy of the
            # header put in after it could undo that.
            return False
    if copy_units == engine_units:
        return True
    key_picture = any(_hevc_kind(unit) in _HEVC_KEY_PICTURES for unit in engine_units)
    remaining = iter(copy_units)
    in_front = True
    for unit in engine_units:
        for candidate in remaining:
            if candidate == unit:
                break
            if not (key_picture and in_front and candidate in header_units):
                return False
            if not notes_too and _hevc_kind(candidate) not in _HEVC_PARAMETER_SETS:
                return False
        else:
            # The copy's packet ran out before the engine's did.
            return False
        if _hevc_kind(unit) < _HEVC_PICTURE_BELOW:
            in_front = False
        if _hevc_kind(unit) in _HEVC_NOTES and unit not in header_units:
            # After a note of the picture's own, the header's would override it.
            notes_too = False
    # Nothing may follow the engine's last unit.
    return next(remaining, None) is None


def _same_hevc_packets(engine_packets, copy_packets, header_units: frozenset) -> bool:
    """Whether each packet of the copy is the engine's packet with nothing
    added but units of the track's header where they change nothing (see
    ``_only_header_added``). Raises ValueError when one stream holds more
    packets than the other."""
    own_note_seen = False
    first = True
    for engine_units, copy_units in zip(engine_packets, copy_packets, strict=True):
        for unit in engine_units:
            if _hevc_kind(unit) in _HEVC_NOTES and unit not in header_units:
                own_note_seen = True
        if not _only_header_added(engine_units, copy_units, header_units, notes_too=first or not own_note_seen):
            return False
        first = False
    return True


def _same_hevc_picture(one: Path, layout: Layout, other: Path, other_layout: Layout,
                       index: int, streams: list[dict]) -> bool:
    """Whether HEVC stream *index* of *other*, a rebuilt copy of *one*, holds
    the same pictures: the same header, and in each packet every unit of
    *one*'s packet and nothing added that could change a picture. The two
    streams are read side by side, a packet of each in memory at a time."""
    sizes = layout.sizes.get(index)
    other_sizes = other_layout.sizes.get(index)
    if sizes is None or other_sizes is None or len(sizes) != len(other_sizes):
        return False
    header = _hevc_header(one, index, streams)
    if header is None or header != _hevc_header(other, index, streams):
        logger.warning("Stream %d of %s and of its rebuilt copy do not have the same header, or it cannot be read.", index, one)
        return False
    parsed = _hevc_header_units(header)
    if parsed is None:
        logger.warning("The header of stream %d of %s is not whole.", index, one)
        return False
    length_bytes, units = parsed
    header_units = frozenset(units)
    readers = []
    timers = []
    same = False
    try:
        for path in (one, other):
            cmd = ["ffmpeg", "-v", "error", "-i", str(path), "-map", f"0:{index}", "-c", "copy", "-f", "data", "-"]
            reader = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            readers.append(reader)
            timer = threading.Timer(_PACKET_READ_TIMEOUT_SEC, reader.kill)
            timer.start()
            timers.append(timer)
        engine_packets = _hevc_packets(readers[0].stdout, sizes, length_bytes)
        copy_packets = _hevc_packets(readers[1].stdout, other_sizes, length_bytes)
        same = _same_hevc_packets(engine_packets, copy_packets, header_units)
    except (OSError, ValueError) as exc:
        logger.warning("Stream %d of %s and of its rebuilt copy could not be compared unit by unit: %s", index, one, exc)
    finally:
        for timer in timers:
            timer.cancel()
        statuses = []
        for reader in readers:
            if not same:
                # The walk stopped part way, so ffmpeg is still writing.
                reader.kill()
            statuses.append(reader.wait())
            reader.stdout.close()
    if same and any(status != 0 for status in statuses):
        # A stream that ended early because ffmpeg did is not the whole stream.
        logger.warning("ffmpeg returned %s reading stream %d of %s and of its rebuilt copy.", statuses, index, one)
        return False
    return same


def same_but_for_delimiters(one: Path, layout: Layout, other: Path, other_layout: Layout,
                            stream: dict, streams: list[dict]) -> bool:
    """Whether picture *stream* (one of *streams*) of *other*, a rebuilt copy
    of *one*, holds the same pictures packet for packet once what mkvmerge
    adds or takes out around them is set aside: an H.264 picture's delimiter
    (see ``_WITHOUT_DELIMITERS``), the copies of an HEVC track's header in
    front of its key pictures (see ``_HEVC_PARAMETER_SETS``). Each file's own
    read says how big each packet is."""
    index = stream.get("index")
    if stream.get("codec_type") != "video" or index is None:
        return False
    if stream.get("codec_name") == "hevc":
        return _same_hevc_picture(one, layout, other, other_layout, index, streams)
    bitstream_filter = _WITHOUT_DELIMITERS.get(stream.get("codec_name"))
    if bitstream_filter is None:
        return False
    first = _picture_without_delimiters(one, index, bitstream_filter)
    if first is None:
        return False
    return first == _picture_without_delimiters(other, index, bitstream_filter)


def measure(path: Path, description: int, dense: list[int]) -> Optional[Layout]:
    """Read *path*'s packets in the order they are stored and report how late
    the description track (stream *description*) sits among the *dense* streams.

    A description packet is late by however far any other dense stream had
    already got when the packet turns up. ffprobe's lines are read as they
    come; what is kept is each stream's running digest and sixteen bytes a
    packet for its time and size, a hundred megabytes or so for a long film
    with many sound tracks. None when the file cannot be read to its end.
    """
    cmd = [
        "ffprobe",
        "-v", "error",
        # A hash of each packet's bytes, from the same read.
        "-show_data_hash", "crc32",
        "-show_entries", "packet=stream_index,pts_time,duration_time,size,data_hash",
        # Each field with its name, as "pts_time=1.250000".
        "-of", "csv=p=0:nk=0",
        str(path),
    ]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    except OSError as exc:
        logger.warning("ffprobe packet read failed on %s: %s", path, exc)
        return None
    timer = threading.Timer(_PACKET_READ_TIMEOUT_SEC, proc.kill)
    timer.start()
    layout = Layout()
    reached: dict[int, Optional[float]] = {index: None for index in dense}
    digests: dict[int, "hashlib._Hash"] = {}
    complete = True
    try:
        for line in proc.stdout:
            try:
                packet = _packet(line)
            except ValueError as exc:
                # An ffprobe that leaves a field out would make every file
                # look in step, or every copy look the same; such a read says
                # nothing.
                logger.warning("ffprobe's packet read of %s cannot be used: %s", path, exc)
                complete = False
                break
            if packet is None:
                continue
            index, packet_time, length, size, digest = packet
            if index not in layout.packets:
                layout.packets[index] = 0
                layout.times[index] = array("d")
                digests[index] = hashlib.sha1()
                layout.sizes[index] = array("q")
                if index not in reached:
                    layout.lengths[index] = array("d")
            layout.packets[index] += 1
            layout.times[index].append(packet_time)
            layout.sizes[index].append(size)
            digests[index].update(digest.encode())
            if index not in reached:
                layout.lengths[index].append(length)
                continue
            if math.isnan(packet_time):
                continue
            if index == description:
                others = [time for other, time in reached.items() if other != index and time is not None]
                if others:
                    lag = max(others) - packet_time
                    if lag > layout.lag:
                        layout.lag = lag
                        layout.lag_at = packet_time
            furthest = reached[index]
            if furthest is None or packet_time > furthest:
                reached[index] = packet_time
        if not complete:
            proc.kill()
        returncode = proc.wait()
    finally:
        timer.cancel()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    if not complete:
        return None
    if returncode != 0:
        logger.warning("ffprobe packet read of %s returned %d", path, returncode)
        return None
    if description not in layout.packets:
        logger.warning("ffprobe found no description packets in %s", path)
        return None
    layout.content = {index: digest.hexdigest() for index, digest in digests.items()}
    return layout


def _matroska_tracks(path: Path) -> Optional[list[dict]]:
    """mkvmerge's own list of the file's tracks, in file order, or None."""
    try:
        proc = subprocess.run(["mkvmerge", "-J", str(path)], capture_output=True, text=True,
                              timeout=_PROBE_TIMEOUT_SEC, check=False)
    except (subprocess.TimeoutExpired, OSError) as exc:
        logger.warning("mkvmerge could not identify %s: %s", path, exc)
        return None
    if proc.returncode != _MKVMERGE_OK:
        logger.warning("mkvmerge returned %d identifying %s", proc.returncode, path)
        return None
    try:
        return json.loads(proc.stdout).get("tracks", [])
    except json.JSONDecodeError as exc:
        logger.warning("mkvmerge's answer for %s could not be read: %s", path, exc)
        return None


def _tracks_by_stream(path: Path, streams: list[dict]) -> Optional[dict[int, dict]]:
    """mkvmerge's track of *path* for each of ffprobe's *streams* that is one,
    by ffprobe's stream index and in file order. None when the two tools do
    not list the same tracks.

    mkvmerge numbers tracks its own way and does not count attachments, so its
    tracks are matched to ffprobe's streams by position with the attachments
    set aside, and each pair must be the same kind of track.
    """
    tracks = _matroska_tracks(path)
    if tracks is None:
        return None
    track_streams = [stream for stream in streams if not _is_attachment(stream)]
    if len(tracks) != len(track_streams):
        logger.error(
            "mkvmerge sees %d tracks in %s where ffprobe sees %d; not rebuilding.",
            len(tracks), path.name, len(track_streams),
        )
        return None
    by_stream: dict[int, dict] = {}
    for track, stream in zip(tracks, track_streams):
        kind = stream.get("codec_type")
        if _MKVMERGE_KIND.get(kind) != track.get("type") or "id" not in track:
            logger.error(
                "mkvmerge calls a track of %s %r where ffprobe sees %r; not rebuilding.",
                path.name, track.get("type"), kind,
            )
            return None
        by_stream[stream.get("index")] = track
    return by_stream


def _description_track_id(path: Path, description: int, streams: list[dict]) -> Optional[tuple[int, list[int]]]:
    """mkvmerge's id for the description track (ffprobe's stream *description*
    of *streams*) and its ids for every track, in file order. None when the two
    tools do not list the same tracks."""
    tracks = _tracks_by_stream(path, streams)
    if tracks is None:
        return None
    if description not in tracks:
        logger.error("The description is not one of mkvmerge's tracks in %s; not rebuilding.", path.name)
        return None
    return tracks[description]["id"], [track["id"] for track in tracks.values()]


def _rebuilt_copy(path: Path, description: int, streams: list[dict]) -> Optional[Path]:
    """Write a copy of *path* beside it with the description track (ffprobe's
    stream *description* of *streams*) stored beside the picture, and return
    the copy. None when it could not be written, with nothing left behind.
    *path* itself is not touched.
    """
    if shutil.which("mkvmerge") is None:
        logger.error("mkvmerge is not installed, so %s cannot be rebuilt. Install mkvtoolnix.", path.name)
        return None
    found = _description_track_id(path, description, streams)
    if found is None:
        return None
    description_id, track_ids = found

    # The tracks keep the order they had: reader 0 supplies the description,
    # reader 1 everything else. Left to itself mkvmerge puts the picture first.
    order = []
    for track_id in track_ids:
        reader = 0 if track_id == description_id else 1
        order.append(f"{reader}:{track_id}")
    rebuilt = path.with_name(_REBUILT_PREFIX + path.name)
    cmd = [
        "mkvmerge", "-o", str(rebuilt),
        *_KEEP_CAPTION_SPACES,
        "--track-order", ",".join(order),
        "--audio-tracks", str(description_id),
        "--no-video", "--no-subtitles", "--no-attachments", "--no-chapters", "--no-global-tags",
        str(path),
        "--audio-tracks", f"!{description_id}",
        str(path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=_REBUILD_TIMEOUT_SEC, check=False)
    except (subprocess.TimeoutExpired, OSError) as exc:
        logger.error("Rebuilding %s failed: %s", path.name, exc)
        _remove(rebuilt)
        return None
    if proc.returncode != _MKVMERGE_OK:
        tail = " | ".join(proc.stdout.strip().splitlines()[-3:])
        logger.error("mkvmerge ended with status %d rebuilding %s: %s", proc.returncode, path.name, tail)
        _remove(rebuilt)
        return None
    return rebuilt


def _remove(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("Could not remove %s: %s", path, exc)


def _caption_text(path: Path, sizes: dict[int, array], folder: Path) -> Optional[dict[int, str]]:
    """A digest of the text of each subtitle stream in *sizes* (by stream
    index, each caption's size in bytes as *path* holds it), caption by
    caption, with every CR LF read as LF and a caption's closing zero bytes
    left off. None when it cannot be read.

    One pass over the file writes each stream's captions end to end to a
    small file of its own in *folder*; the sizes say where each caption ends,
    so text that moved from one caption to the next is not the same text.
    """
    cmd = ["ffmpeg", "-v", "error", "-y", "-i", str(path)]
    dumps = {}
    for index in sizes:
        dumps[index] = folder / f"{index}.captions"
        cmd += ["-map", f"0:{index}", "-c", "copy", "-f", "data", str(dumps[index])]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=_PACKET_READ_TIMEOUT_SEC, check=False)
        if proc.returncode != 0:
            logger.warning("ffmpeg returned %d reading the captions of %s: %s", proc.returncode, path, proc.stderr.strip())
            return None
        digests = {}
        for index, dump in dumps.items():
            text = dump.read_bytes()
            dump.unlink()
            if len(text) != sum(sizes[index]):
                logger.warning("Stream %d of %s holds %d bytes of captions where its packets hold %d.",
                               index, path, len(text), sum(sizes[index]))
                return None
            digest = hashlib.sha256()
            start = 0
            for size in sizes[index]:
                caption = text[start:start + size].rstrip(b"\x00").replace(b"\r\n", b"\n")
                start += size
                # Its length first, so two captions cannot be read as one.
                digest.update(len(caption).to_bytes(8, "big"))
                digest.update(caption)
            digests[index] = digest.hexdigest()
        return digests
    except (subprocess.TimeoutExpired, OSError) as exc:
        logger.warning("Could not read the captions of %s: %s", path, exc)
        return None


def same_but_for_line_breaks(one: Path, layout: Layout, other: Path, other_layout: Layout,
                             streams: list[dict]) -> set[int]:
    """The indexes of those text subtitle *streams* that hold the same text,
    caption for caption, in both files once every CR LF is read as LF and a
    caption's closing zero bytes are left off (see ``_TEXT_CAPTIONS``). Each
    file's own read says how big each caption is."""
    indexes = [
        stream["index"] for stream in streams
        if stream.get("codec_type") == "subtitle" and stream.get("codec_name") in _TEXT_CAPTIONS
        and stream.get("index") in layout.sizes and stream.get("index") in other_layout.sizes
    ]
    if not indexes:
        return set()
    with tempfile.TemporaryDirectory(dir=one.parent, prefix=".captions.") as folder:
        first = _caption_text(one, {index: layout.sizes[index] for index in indexes}, Path(folder))
        if first is None:
            return set()
        second = _caption_text(other, {index: other_layout.sizes[index] for index in indexes}, Path(folder))
        if second is None:
            return set()
    return {index for index in indexes if first[index] == second[index]}


def _why_not_used(output: Path, rebuilt: Path, before: Layout, streams: list[dict],
                  still_valid: Callable[[Path], bool]) -> tuple[Optional[str], Optional[Layout]]:
    """Why the *rebuilt* copy must not take *output*'s place, or None when it
    may, with the copy's own layout."""
    # Every stream must still be read the same way: the same codec, and the
    # same header, which no packet holds.
    rebuilt_streams = _streams(rebuilt)
    if rebuilt_streams is None:
        return "the rebuilt copy's streams could not be read", None
    headers = changed_headers(streams, rebuilt_streams)
    if headers is None:
        return "a stream's header could not be compared", None
    if headers:
        return f"the rebuild changed the codec or header of streams {headers}", None
    description, dense = _description_and_dense(streams)
    after = measure(rebuilt, description, dense)
    if after is None:
        return "the rebuilt copy could not be read", None
    # The rebuild copies packets, so every stream must still hold as many.
    if after.packets != before.packets:
        changed = sorted(
            index for index in set(before.packets) | set(after.packets)
            if after.packets.get(index) != before.packets.get(index)
        )
        return f"the rebuild changed the packet count of streams {changed}", after
    # And the same packets, at the same times: only where they are stored may change.
    changed = changed_streams(before, after)
    # Captions that time themselves may come back without the lengths the
    # container gave their packets.
    for stream in streams:
        index = stream.get("index")
        if changed.get(index) == "lengths" and same_but_for_lost_lengths(before, after, stream):
            logger.info("Stream %d of %s differs from the rebuilt copy only in that its captions' packets are given no length.",
                        index, output.name)
            del changed[index]
    # Some differences in a stream's bytes are mkvmerge's own and harmless:
    # how a caption's line breaks and end are written, and what stands around
    # a picture (delimiters, copies of the track's header). Those are looked
    # at again with the difference set aside.
    only_bytes = [stream for stream in streams if changed.get(stream.get("index")) == "bytes"]
    line_breaks = sorted(same_but_for_line_breaks(output, before, rebuilt, after, only_bytes))
    for index in line_breaks:
        del changed[index]
    if line_breaks:
        logger.info("Streams %s of %s differ from the rebuilt copy only in how their captions' line breaks and ends are written.",
                    line_breaks, output.name)
    for stream in only_bytes:
        index = stream["index"]
        if index in changed and same_but_for_delimiters(output, before, rebuilt, after, stream, streams):
            logger.info("Stream %d of %s differs from the rebuilt copy only in what stands around its pictures.", index, output.name)
            del changed[index]
    if changed:
        told = "; ".join(f"the {what} of stream {index}" for index, what in changed.items())
        return f"the rebuild changed {told}", after
    if after.lag >= before.lag:
        return f"the rebuilt copy's description is stored {after.lag:.1f}s late, no nearer than before", after
    if not still_valid(rebuilt):
        return "the rebuilt copy failed the output checks", after
    return None, after


def store_description_beside_picture(output: Path, still_valid: Callable[[Path], bool]) -> Optional[float]:
    """Make sure *output*'s description track is stored where a player reading
    the file in order will find it in time, rebuilding the file if it is not.

    *still_valid* is asked whether a rebuilt copy passes the checks *output*
    itself has passed; a copy takes *output*'s place only when it does.

    Returns how late the description is stored, in seconds, in *output* as it
    stands afterwards: a fraction of a second for a file that was in step or
    was rebuilt, the engine's own figure for one that could not be. None when
    that was not measured: the file is not Matroska, or could not be read.
    """
    if not _is_matroska(output):
        logger.info("%s is not Matroska; where its description is stored is not measured.", output.name)
        return None
    streams = _streams(output)
    if streams is None:
        logger.error("Cannot read the streams of %s to see where its description is stored.", output.name)
        return None
    description, dense = _description_and_dense(streams)
    if description is None:
        logger.error("%s has no audio stream to be its description.", output.name)
        return None

    before = measure(output, description, dense)
    if before is None:
        logger.error("Cannot read where the description is stored in %s.", output.name)
        return None
    if before.lag <= _REBUILD_ABOVE_SECONDS:
        logger.info("Description stored within %.2fs of the picture in %s.", before.lag, output.name)
        return before.lag

    logger.warning(
        "Description stored %.1fs late at %.1fs in %s; rebuilding the file.",
        before.lag, before.lag_at or 0.0, output.name,
    )
    # Whatever goes wrong from here, the engine's file is known to be late:
    # the copy is cleared away and that figure is still what goes back.
    rebuilt: Optional[Path] = None
    try:
        rebuilt = _rebuilt_copy(output, description, streams)
        if rebuilt is None:
            reason: Optional[str] = "it could not be rebuilt"
            after = None
        else:
            reason, after = _why_not_used(output, rebuilt, before, streams, still_valid)
        if reason is None and rebuilt is not None and after is not None:
            os.replace(rebuilt, output)
            logger.info("Rebuilt %s: description now within %.2fs of the picture (was %.1fs).",
                        output.name, after.lag, before.lag)
            return after.lag
    except Exception as exc:
        logger.exception("Rebuilding %s went wrong.", output.name)
        reason = f"the rebuild went wrong ({exc})"
    finally:
        _remove(output.with_name(_REBUILT_PREFIX + output.name))
    logger.error(
        "%s keeps its description stored %.1fs late (at %.1fs): %s. A player streaming "
        "the file may stall there.", output.name, before.lag, before.lag_at or 0.0, reason,
    )
    return before.lag
