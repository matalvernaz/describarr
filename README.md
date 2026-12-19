# describarr

Automatically syncs audio descriptions from [AudioVault](https://audiovault.net) with TV episodes and movies downloaded by [Sonarr](https://sonarr.tv) and [Radarr](https://radarr.video).

When Sonarr or Radarr imports a new file, describarr:

1. Searches AudioVault for a matching audio description track.
2. Downloads the file (caching season ZIPs so they are only fetched once per season).
3. Runs [describealaign](https://github.com/matalvernaz/describealaign) to align and combine the audio description with the video.
4. If the alignment is confident enough that the description lands at the right time, replaces the original file in-place with the combined version. The primary gate is the **similarity score (default ≥ 65 %)**, which measures how well the description track's embedded program audio locked onto the video — i.e. how confidently the narration was placed in time. A secondary *drift rescue* accepts a lower similarity only when the time-mapping is uniform and the cause is known (commercial-break seams, or a PAL/NTSC rate conversion). Two narrower rescues each cover one more measured cause: a *mixed-rate rescue* for off-air recordings whose acts the broadcaster sped up by different amounts (nearly all of the runtime in long straight segments within 2 % of native, e.g. NBC's This Is Us and Brooklyn Nine-Nine), and a *corroborated rescue* for a similarity between describealaign's own 20 % mismatch line and the 30 % rescue floor over an almost perfect native-rate line — accepted only when the donor's filename names the same episode and the aligned audio track is English, because a straight line proves the timing, not the content. A *steep-drift rescue* applies the same two content checks to a recording that runs on one straight line faster or slower than any standard rate conversion, more than 6 % and within the engine's own replace limit (the recording's length within 10 % of the video's, which in a report's rate is up to +11.11 % or down to -9.09 %; a Phineas and Ferb pack runs 7-10.3 %). Since describealaign 2.3.0 the engine itself follows a recording whose speed changes within an act, and measures how well the map it rendered holds; a *measured-sync rescue* accepts on that measurement whatever the map's shape: at least 30 % of the whole video confirmed within 40 ms, at least 90 % of the engine's anchors within 40 ms and at most 2 % over 120 ms, with the same two content checks (another episode's recording that shares only the opening theme confirms about 8 %; Law & Order: SVU's broadcast recordings confirm 39-77 %). Otherwise the description is discarded and the original is untouched. As a safety net, the original is hardlinked into a backup before any overwrite (see `DESCRIBARR_BACKUP_*`), so a bad alignment is always recoverable.

---

## Requirements

- An AudioVault account (<https://audiovault.net/register>)
- Sonarr v3+ and/or Radarr v3+
- Docker (recommended) **or** Python 3.10+ with `ffmpeg` and `mkvmerge` (the `mkvtoolnix` package) installed

---

## Setup — Docker (recommended)

This is the recommended approach if Sonarr/Radarr run in Docker, since the Custom Script executes inside each container and needs access to the same Python environment.

### 1. Create your `.env` file

```env
AUDIOVAULT_EMAIL=your@email.com
AUDIOVAULT_PASSWORD=yourpassword

# Minimum alignment score to keep a combined file (default: 65)
DESCRIBARR_MIN_SCORE=65
```

Keep this file private (`chmod 600 .env`).

### 2. Start the container

Copy `compose.example.yaml` to `compose.yaml`, adjust the volume paths to match what your Sonarr/Radarr containers mount (e.g. `/tv`, `/movies`), and set the network name to the one your arr containers share:

```bash
cp compose.example.yaml compose.yaml
# edit compose.yaml
docker compose up -d
```

The container starts a small webhook server on port 8686 (internal only — no need to expose it).

Verify your credentials loaded:

```bash
docker exec describarr describarr --test-auth
```

You should see `Login successful.`

### 3. Add the hook script to Sonarr and Radarr

Sonarr/Radarr execute Custom Scripts inside their own containers. The easiest place to drop a script that's already visible inside each container is their `config` volume (mounted at `/config`).

> The script uses `curl`, which the LinuxServer.io Sonarr/Radarr images already include. On a minimal image without it, install `curl` in that container first (or rewrite the hook using `wget`).

Create `/path/to/sonarr/config/describarr-hook.sh`:

```sh
#!/bin/sh
curl -sf --retry 5 --retry-all-errors --retry-delay 3 --max-time 30 \
  -X POST http://describarr:8686/hook \
  --data-urlencode "sonarr_eventtype=$sonarr_eventtype" \
  --data-urlencode "sonarr_series_title=$sonarr_series_title" \
  --data-urlencode "sonarr_series_year=$sonarr_series_year" \
  --data-urlencode "sonarr_episodefile_seasonnumber=$sonarr_episodefile_seasonnumber" \
  --data-urlencode "sonarr_episodefile_episodenumbers=$sonarr_episodefile_episodenumbers" \
  --data-urlencode "sonarr_episodefile_episodetitles=$sonarr_episodefile_episodetitles" \
  --data-urlencode "sonarr_episodefile_episodeairdates=$sonarr_episodefile_episodeairdates" \
  --data-urlencode "sonarr_episodefile_path=$sonarr_episodefile_path"
```

Sonarr and Radarr never re-run a failed Custom Script, so without the retry flags any import that lands while describarr restarts is lost. A stopped container makes the hostname fail to resolve, which plain `--retry` does not retry; `--retry-all-errors` does (curl ≥ 7.71). The episode title is optional: it lets describarr check that a donor names the episode it is describing. So is the air date, which tells describarr how often to look again for an episode that arrived before its description (see [Episodes that arrive before their description](#episodes-that-arrive-before-their-description)); a hook script without either line still works, and describarr asks Sonarr for them when `SONARR_URL` and `SONARR_API_KEY` are set.

Create `/path/to/radarr/config/describarr-hook.sh`:

```sh
#!/bin/sh
curl -sf --retry 5 --retry-all-errors --retry-delay 3 --max-time 30 \
  -X POST http://describarr:8686/hook \
  --data-urlencode "radarr_eventtype=$radarr_eventtype" \
  --data-urlencode "radarr_movie_title=$radarr_movie_title" \
  --data-urlencode "radarr_movie_year=$radarr_movie_year" \
  --data-urlencode "radarr_moviefile_path=$radarr_moviefile_path"
```

Make both executable:

```bash
chmod +x /path/to/sonarr/config/describarr-hook.sh
chmod +x /path/to/radarr/config/describarr-hook.sh
```

If you set `DESCRIBARR_API_KEY` (optional; the server is open by default, relying on docker-network isolation), add a matching header to both hook scripts so the mutating endpoints accept them:

```sh
curl -sf -X POST http://describarr:8686/hook \
  -H "X-Api-Key: your-secret" \
  --data-urlencode ...
```

### 4. Configure Sonarr and Radarr

In each app: **Settings → Connect → + → Custom Script**

| Field | Value |
|---|---|
| Name | `describarr` |
| On Import | ✅ |
| On Upgrade | ✅ |
| Path | `/config/describarr-hook.sh` |

Click **Test** — you should see a green tick. Then **Save**.

---

## Setup — bare metal / non-Docker

If Sonarr and Radarr run directly on the host (not in Docker), you can install describarr as a regular Python package and point the Custom Script at the binary.

### Install

```bash
pip install git+https://github.com/matalvernaz/describarr.git
```

This also pulls the `describealaign` engine straight from its git fork — it is **not published on PyPI**. Its optional GUI component (wxPython) isn't needed and can fail to build on some platforms; if the install trips on wxPython, install the engine `--no-deps` and add its runtime deps by hand:

```bash
pip install --no-deps "git+https://github.com/matalvernaz/describealaign.git@v2.1.9"
pip install "ffmpeg-python~=0.2.0" "static-ffmpeg~=3.0" \
    "numpy<3.0,>=1.21" "scipy~=1.10" "platformdirs~=4.2" \
    "natsort~=8.4.0" "sortedcontainers~=2.4.0" future
pip install --no-deps git+https://github.com/matalvernaz/describarr.git
```

### Configure

```bash
mkdir -p ~/.config/describarr
cp .env.example ~/.config/describarr/.env
nano ~/.config/describarr/.env
```

### Verify credentials

```bash
describarr --test-auth
```

### Set up in Sonarr / Radarr

**Settings → Connect → + → Custom Script**

| Field | Value |
|---|---|
| Name | `describarr` |
| On Import | ✅ |
| On Upgrade | ✅ |
| Path | output of `which describarr` (e.g. `/usr/local/bin/describarr`) |

---

## How it works

### TV episodes (Sonarr)

AudioVault distributes audio descriptions for TV shows as ZIP files containing one MP3 per episode. describarr:

1. Searches AudioVault for the series name and season number.
2. Downloads the season ZIP (cached — only downloaded once per season).
3. Extracts the ZIP and finds the right episode MP3 by episode number.
4. Runs describealaign on the video + MP3.
5. If the score is ≥ threshold, replaces the original file in-place with the combined version.

A search reads every page of AudioVault's answer (it lists 100 entries a page), so a show whose name is a common word still finds its own seasons.

Two things can make a season's number point at the wrong pack, and each is looked for:

- **A remake of the same name.** When the catalogue's only first season of a title is dated more than two years after the series began (the year Sonarr gives), that entry and everything dated after it belong to a later production and are left out. A show whose own first season is in the catalogue is never judged this way.
- **A season the catalogue numbers differently.** When the pack found by number files this episode's number under another episode's title, the catalogue counts the show's seasons differently from your library. describarr then opens up to two of the show's other packs (one dated the year the episode aired, the pack AudioVault added last when the episode is recent, or one dated a year either side) and takes from them only a recording titled exactly as the episode. It is judged by the same gate as any other. This needs the episode's title and air date, so it works for Sonarr imports and for retries when Sonarr can be asked.

### Movies (Radarr)

AudioVault distributes movie audio descriptions as individual MP3 files. describarr searches by title, downloads the file, and runs the same alignment + scoring step.

### Caching

Downloaded season ZIPs are stored in `~/.cache/describarr/shows/<series>/` (or the Docker container's cache) and are never re-downloaded for the same season.

### Where the description sits in the file

A player that streams a file reads it front to back and needs each moment's sound stored near that moment's picture. The engine's mux can leave the description stored minutes behind the picture wherever one of the video's subtitle tracks goes quiet, or for the whole file when it carries a cover picture. The timestamps are right, so the file looks fine, but a player streaming it freezes there for some seconds and then skips what arrived too late.

So a Matroska file that is about to be published is measured, and one whose description is stored more than a second late is rebuilt with `mkvmerge`, which copies every track untouched and stores the description beside the picture. The rebuilt copy is used only once it has been compared with the engine's file (every track with the same codec and the same header, which is where styled subtitles keep their styles; the same sound, picture and subtitles, byte for byte, every packet and caption at the same time to within 10 ms) and has passed the same checks. `mkvmerge` is told to keep the spaces and tabs at either end of a caption's lines, which it would otherwise take off. A few things come out different and mean nothing: a line break inside a two-line caption is written as CR LF and a zero byte some muxers put at the end of a styled caption is left off (text subtitles are compared again, caption by caption, with both read alike), a three-letter language code that has two spellings is written the other way (`zho` becomes `chi`), an empty track title is dropped, a sound packet's time can move by a few milliseconds of rounding, a Blu-ray's picture subtitles can come back without the length the file gave each packet (they say themselves when each picture is cleared; a length that is still given must be unchanged, and text subtitles must keep theirs), the delimiter at the start of each picture of a Blu-ray's H.264 is taken out (such a track is compared again, packet by packet, with the delimiters set aside in both files), and an HEVC track's key pictures gain a copy of what the track's header already holds (such a track is compared again packet by packet and unit by unit: the header must be the same, every unit of the engine's file must be there in order, and anything added must be one of the header's own units, byte for byte, in front of a key picture).

If the rebuild can't be done or the copy fails a check (`mkvmerge` missing or failing, no room for the copy), the engine's file is published as it is, the success notification says how late its description is stored, and the decision history records it as `description_lag`. MP4 outputs are not measured or rebuilt.

### Which track plays first

A described file keeps every audio track it had and gains one more, first in the file: the description, titled `AD` and flagged for the visually impaired. By default it is also the default track, so a player starts on it without being asked.

If the library is shared with sighted viewers, set `DESCRIBARR_AD_DEFAULT=false`. The programme's own sound then stays the default track (the one the description was aligned against, which is the English original in a release that puts a dub first), and the description becomes an extra track to pick in the player. Jellyfin ignores the visually impaired flag, and when two tracks share a language it plays the default one, so with the setting off nobody gets the description without picking it unless their player looks for it by name. The setting applies to files described from then on; it does not rewrite files already described.

---

## Episodes that arrive before their description

A description usually turns up after the episode does: a season pack is added once the season has finished airing, and a weekly source posts each episode some days after it airs. So an episode nothing could describe when it was imported goes on a **watch list**, and describarr looks for it again by itself.

- **What joins.** A Sonarr import, or a retry of one file, that found nothing, whose recordings were all refused, or whose alignment failed in the engine. A directory retry's misses do not join: a library's old undescribed seasons would bury the new episodes. Films are not watched.
- **When it is looked for again.** A daily pass runs at 00:05, after the retry queue's drain. An episode that aired in the last 14 days is looked for every day, one up to 60 days old every week, and an older one every month. The pass also asks AudioVault, in one request, which entries it has added since the last pass; when one is for a show with waiting episodes, those are all looked at that night, however long they have waited. At most 60 episodes are looked at in a night, the longest unlooked-at first.
- **What a look costs.** A look is the ordinary lookup through the ordinary gate. A recording already refused for this very file is not aligned again while the file, the engine version and the pass mark are the same, so a look that finds nothing new is a few requests and no alignment. A recording the engine failed on is remembered the same way: the failure is told once, as an error, and the list does not run into it again at every look. An engine stopped for memory is the exception, since nothing was learned about the recording; it is tried again at the next look. A retry by hand still tries everything afresh.
- **When it leaves.** When the file is described, when the file is gone from its folder (replaced or deleted), or after `DESCRIBARR_WATCH_DAYS` days (default 365). `0` switches the list off: nothing joins it and nothing on it is looked for, and what it already holds is kept for when it is switched on again.
- **What you hear.** The miss is told once, as *"No audio description yet. describarr will keep looking and will say when one turns up."* After that the list is silent until something changes: the description is added (told to everyone, like any other), or a recording turns up and is refused (told to the operator once, with *"describarr will keep looking for another."*). *"No audio description found."* is kept for a miss that is not being watched.

`GET /watching` lists what is waiting, with when each joined and was last looked at. `GET /status?format=json` counts them as `watching`. `POST /recheck` runs the daily pass now.

The list is `watch_list.json` in the cache directory. A list whose content cannot be understood is moved to `watch_list.json.unreadable` and a new one started, and one that cannot be read at all is left as it is; it is never written over.

### Releases that carry their own description

Some releases are posted with the description already in them (*"… with Audio Description …"*). describarr can have Sonarr fetch one for a watched episode. It needs `SONARR_URL` and `SONARR_API_KEY`, and a Sonarr custom format that marks such releases:

1. In Sonarr, **Settings → Custom Formats → +**. Name it, say, `Audio Description`, and add a **Release Title** condition with the regular expression `\baudio[ ._-]+descri(?:ption|bed)\b`.
2. Give the format a positive score in each quality profile (**Settings → Profiles**), so Sonarr prefers a described release over a plain one of the same quality when it first grabs an episode.
3. Set `DESCRIBARR_DESCRIBED_FORMAT` to the format's name.

Sonarr's own upgrades can stay off, and are better off: Sonarr judges a file by its release name, so with upgrades on it would also replace a file describarr has already described, which it cannot tell from a plain one. Instead describarr asks only on behalf of files it knows have no description. For each watched episode that aired in the last 60 days it runs Sonarr's own search (half an hour after the miss, then at 3 and 12 hours, daily for a week, and on days 10, 14, 21 and 28; just three times for a file that joined more than a week after it aired), three episodes at most every ten minutes. It has Sonarr fetch the first release Sonarr marks with the format, but only one that Sonarr's import will accept over the file in the library:

- it is this episode and nothing else, in English, and Sonarr has no objection to it other than that a file already exists;
- its quality is not lower in the show's quality profile (qualities grouped in the profile count as one, as they do to Sonarr);
- and at the same quality it is not an earlier revision, nor lower on custom format score, than the file in the library.

Sonarr downloads, imports and replaces by its own rules; describarr never touches the download client. When the copy is imported, the hook finds the description already there and everyone is told (*"Arrived with its own audio description."*). At most two copies are ever asked for one episode, and if a copy has not replaced the file after a day the operator is told, since it may be stuck in Sonarr's queue. A described release usually carries only the described mix, so the plain soundtrack goes with the file it replaces.

---

## Manual retry

If AudioVault didn't have an audio description when a file was imported, use the `/retry` endpoint on the running server. (An import's miss is also looked for again without being asked: see [Episodes that arrive before their description](#episodes-that-arrive-before-their-description).) All retry requests return **202 Accepted immediately** — processing happens in the background and progress is visible in the container logs.

> **Base URL.** describarr publishes no host port by default (step 2), so the `http://localhost:8686` in the examples below works when you've `docker exec`'d into the container, or on a bare-metal install. From another container on the arr network, use `http://describarr:8686` instead (see the note at the end of this section).

All paths must be paths *inside the describarr container*, which are the same as what Sonarr/Radarr see (i.e. the same volume mounts).

`title`, `year`, `season`, and `episode` are inferred from the path layout — Sonarr's `/tv/<series>/Season N/<file.SxxExx.mkv>` and Radarr's `/movies/<Title (Year)>/<file>` are recognised automatically. Pass any of those parameters explicitly to override what was inferred (e.g. when the series folder name doesn't match AudioVault).

For TV, `year` is the year the series began and is what keeps a show apart from a same-titled reboot in the catalogue (`Season 1 (2005)` vs `Season 1 (2024)`). It is read from the series folder suffix (`Archer (2009)`), then from a Sonarr-style filename (`Show (2005) - S01E01 - …`), then from a `tvshow.nfo` in the series folder. If none of those carries it, the log says so — pass `year=` to pin it.

An episode's **title** matters too: the recording named for the episode is tried first, and a recording whose timing is perfect but whose similarity is low (20–30 %) can still be accepted when its file name gives the episode's title exactly. Exactly means the same words, but for a leading "The", "A" or "An" and the way a closing part number is written: "Misunderstanding" names "A Misunderstanding", and "Closure (Part 2)" or "ClosurePart2" names "Closure (2)"; a near spelling ("Lost Traveler" for "Lost Traveller") or another part number does not. Sonarr's hook sends the title with every import; a retry has to find it. With `SONARR_URL` and `SONARR_API_KEY` set (e.g. `http://sonarr:8989` and the key from Sonarr's Settings → General), a retry asks Sonarr which episode the file is: the series whose folder holds it, the episode file Sonarr has by that name, and the episodes Sonarr maps to that file. Sonarr's answer is used only when it is unambiguous and Sonarr numbers the file as the retry searches it, so a file Sonarr numbers differently from the search (a release one episode behind TVDB, say, or a special or absolute-numbered episode Sonarr files under other numbers) gets no title from Sonarr. Without Sonarr, or when it cannot say, the title comes from a media server's `.nfo` beside the file, then from the release name. A Sonarr that cannot be reached is left alone for ten minutes at a time, and its API key is never logged.

### Single TV episode

```
http://localhost:8686/retry?path=/tv/ted/Season%201/ted.S01E03.mkv
```

### Whole season

Point `dir=` at the season directory. describarr scans for video files and parses `SxxExx` from each filename automatically. Files that don't match that pattern are skipped — check the container logs if fewer episodes than expected are processed.

```
http://localhost:8686/retry?dir=/tv/ted/Season%201
```

A multi-episode file (`S02E12-E13`, `S03E18-E21`) is described with every covered episode's AD joined in order. If a source lacks one of the parts the file is left alone rather than published half described.

### Whole show

Point `dir=` at the show root. All seasons are queued and processed in order.

```
http://localhost:8686/retry?dir=/tv/ted
```

### What a directory scan skips

A rescan is meant to be cheap to repeat, so it queues only episodes that still need work. It skips:

- **Episodes whose file already carries an audio-description track.** The file is the authority, not the `.done` ledger — an episode described by any route is left alone even if the ledger never recorded it, and the ledger is repaired as the scan goes.
- **Episodes no source could cover**, for `DESCRIBARR_NOMATCH_TTL_DAYS` (default 30) after the miss. Otherwise every rescan re-runs the same fruitless search against every catalogue for a show none of them carry.

Both are self-correcting. An episode whose file loses its AD track (an arr re-grab replaced the merged file) is reprocessed and cleared from the ledger. A remembered miss is discarded as soon as the file changes, so an upgrade is always searched again, and it expires anyway because catalogues do gain titles. To override the memory for one scan, add `force=1`; a single-file `path=` retry always searches.

### Movie

```
http://localhost:8686/retry?path=/movies/Inception%20(2010)/Inception.2010.mkv
```

If the folder name doesn't include the year (or the AudioVault title differs), pass `title=` and `year=` explicitly.

---

> **Accessing the endpoint:** If describarr is not exposed on port 8686 externally, trigger retries from another container on the same Docker network:
> ```
> curl "http://describarr:8686/retry?dir=/tv/ted/Season%202"
> ```
> Or open a shell into the describarr container and use curl from there.

---

### Stopping a run

A directory retry expands into one item per episode, so a whole show can be hundreds of
items. `GET /pending` lists what is waiting (and what the worker has claimed), and
`DELETE /pending` drops everything waiting; the job already running finishes. `DELETE
/queue` is a different thing: it empties the retry queue of items waiting for the next
day's download allowance.

## Monitoring

`GET /status` is a status page showing the current job, the download-cap and queue counts, and a **recent-decisions** table: the last N accept / reject / skip / no-match decisions with their scores and reasons (`DESCRIBARR_HISTORY_SIZE`, default 50). It's a plain semantic page — headings and real tables — so it reads cleanly with a screen reader, and there's a `?format=json` view for programmatic polling. It replaces grepping container logs to see what happened overnight.

### The log and the decision history

A container's own log (`docker logs`) goes with the container, and every redeploy, compose edit or image update makes a new one. So describarr keeps two files of its own in `logs/` under its cache directory (`DESCRIBARR_CACHE_DIR`, `/root/.cache/describarr` in the container), beside the queues and downloads it already keeps there:

- **`describarr.log`**: everything the container logs, one file a day, rotated at local midnight.
- **`decisions-YYYY-MM.jsonl`**: every decision, one JSON object per line: each recording tried on each file, published or refused, and why. Beyond what `/status` shows, a line names the `video`, the `donor` (its path inside the cache, which shows the source's folder and the file), the `source`, the `engine` version, the `episode_title` and `min_score` it was judged with, and what the gate read: `piecewise`, `sync_ok`, `described_runtime`, `uncovered` and `longest_gap` (seconds no recording reaches, in all and in one stretch), `title_corroborated` and `english_track`. Those last two are `null` where the gate never asked: the title is checked only for a score in the corroborated rescue's band (or for a rescue that leaves much uncovered, a steep line, or a recording the engine measured in sync), and the track's language only once the title agrees. From describealaign 2.3.0 a line also carries the engine's measurement of the map it rendered: `sync_confirmed`, `sync_within`, `sync_over` and `sync_anchored` (percentages), `passthrough` (the recording was muxed untouched, so the figures describe that constant offset) and what the engine bent, `refined_bent` and `refined_max_ms`; all `null` from an older engine. `description_lag` is how many seconds the description is stored behind the picture in the published file (see [Where the description sits in the file](#where-the-description-sits-in-the-file)): a fraction of a second normally, more when a late file could not be rebuilt, `null` when it was not measured. An engine refusal adds the engine's own figures as `diagnostic`.

Both are kept for `DESCRIBARR_LOG_RETENTION_DAYS` (default 365); a month's history counts from the month's last day. `0` keeps neither, and deletes nothing already kept, so rotated logs from before stay until you remove them. Both files contain library paths. Writing them never fails the work they record, but a share that hangs holds a write as it holds every other file in the cache. A history line is a single write, so lines never interleave; a crash can still leave a torn last line, so skip a line that does not parse. To see how one episode was decided:

```
grep -h 'S05E08' /root/.cache/describarr/logs/decisions-*.jsonl
```

When a description was found but refused, the notification says so — *"Found an audio description, but it did not line up with this copy, so the file was left alone. (match score 21%)"* — rather than claiming none exists; *"No audio description found."* is kept for when no source had one. When an alignment can't be made, the Pushover notification carries the specific cause instead of a generic "errored" — e.g. *"AD is 22 min vs 45 min video — likely wrong/truncated episode"* or *"AD audio is 95% silence"* — so you know whether to swap the AD source or re-grab the video. (This relies on the failure diagnosis emitted by describealaign ≥ v2.1.9.)

Adding a show sends its episodes through one after another, so notifications are held per show rather than sent per episode. The first outcome for a show is sent at once, so a single new episode is still heard as soon as it is ready. What follows is held and sent as one summary when the show has had no outcome for `DESCRIBARR_NOTIFY_QUIET_MINUTES` (default 30), or every `DESCRIBARR_NOTIFY_MAX_WAIT_MINUTES` (default 120; 0 for no limit) while a long run is still going. A summary counts what happened, then lists problems first, each with its reason, and runs the rest together: *"36 described, 1 no match."* then *"S04E07: No audio description found."* then *"S04E11 to E24, S05E01 to E22: Described."* Films share one summary. The notifications hub hears only what was described, and only once the show goes quiet. So does a Jellyfin server that sends library notices to its users' phones, when `JELLYFIN_URL` and `JELLYFIN_API_KEY` are set: it gets the described files' paths and the same sentence, and tells each user who asked and can see them. `/status` and `/outcome` never wait. Set `DESCRIBARR_NOTIFY_QUIET_MINUTES=0` to send every outcome as it happens.

When an alignment *is* published but the AD source turns out to be a different cut of the film (an unrated video against a theatrical description, say), the success notification says so and says where — *"Described. (AD source is a different cut: 75 s of the picture has no description at 1:19–1:45, 5:02–5:31)"* — because the inserted footage keeps its original soundtrack and you should expect stretches without narration. A stretch right after the title card is usually a recap the AD source omits. When most of the runtime is undescribed the wording changes to *"description covers only part of the picture: 23 min of 47 min has no description at 24:12–46:38"*, which is what a double episode aligned against a single episode's AD looks like. The same figures land in the `/status` decision log as `undescribed` and `dropped` seconds. Anything under 20 s is treated as ordinary seams and not mentioned.

A published file inherits the owner, group and permission bits of the file it replaces, and the sibling `.describarr_backup` folder and `.admerge.lock` file take the library folder's owner with group-writable modes. describarr runs as root in its container; without this every publish left root-owned entries behind, and a root-owned folder later blocks Sonarr/Radarr (uid 1000) from replacing the file on an upgrade.

---

## Troubleshooting

**"Login failed"** — Double-check your AudioVault credentials and run `describarr --test-auth`.

**"No AudioVault results"** — The show or movie may not have an audio description on AudioVault yet. Use the [manual retry](#manual-retry) endpoint once it becomes available.

**"Discarding … no trusted sync signal"** — The audio description didn't align confidently with the video (possibly a different version/cut), so describarr won't risk publishing a description that plays at the wrong moment. The original file is untouched.

**Green tick on Test but nothing happens on import** — Check that the hook script is executable and that the `describarr` container is on the same Docker network as Sonarr/Radarr.

**"stopped from outside the container while the server was short of memory"** — An alignment holds a few gigabytes for most of an hour on a feature film (about 0.3 MB for each second of video, plus 300 MB). If something outside the container kills it for memory (a watchdog on a shared host, the kernel's out-of-memory handling for the whole machine), that says nothing about the file or the recording, so describarr waits until the server has kept that much free, plus `DESCRIBARR_MEMORY_RESERVE_MB` (default 2000), for ten minutes in a row, and runs the same recording again; twice at most, then the file is reported as failed. It tells the two kinds of kill apart by the container's own count of out-of-memory kills (cgroup v2's `memory.events`): a kill by the container's memory limit would happen again, so that one still ends the file's turn at once, as does any kill when the count can't be read. One worker means the queue waits with it; `/status` says what it is waiting for, and the log says so every ten minutes. A wait that lasts six hours gives up.

**"the description is stored N s behind the picture in the file"** — The file was described and published, but `mkvmerge` could not rebuild it, so a player that streams it may freeze where the description runs late (see [Where the description sits in the file](#where-the-description-sits-in-the-file)). The log line just before says why. Install `mkvtoolnix` if it is missing, free some space in the cache directory, then retry the file.

**"alignment timed out after N minutes"** — The engine may run for an hour or one and a half times the video's length, whichever is longer, before it is taken for hung. A 142-minute remux takes about an hour with its sound already decoded.

---

## Adjusting the score threshold

Set `DESCRIBARR_MIN_SCORE=50` in your `.env` to accept lower-quality alignments. The describealaign documentation notes that scores below 20 % are likely mismatched files and scores above 90 % may indicate undescribed media.

---

## License

MIT
