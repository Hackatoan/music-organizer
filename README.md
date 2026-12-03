# Music Organizer

Automatically sorts a Tidal playlist into genre / subgenre / activity playlists using an LLM.

☕ **Support:** [Buy Me a Coffee](https://buymeacoffee.com/hackatoa)

## Overview

Point it at a source Tidal playlist and it classifies each track with an LLM, then files tracks into the right genre, subgenre, and activity playlists — keeping a large library organized hands-free.

## Features

- LLM-based track classification
- Auto-sorts into genre / subgenre / activity playlists
- Mirrors Tidal hi-res lossless tracks into a dedicated "Hi-Res" playlist (no LLM needed)
- Runs on a schedule
- Offline `status` command: processed / queued / hi-res counts from saved state, no Tidal or Gemini calls (`--json` for scripts)
- Offline `config` command: effective settings (config.yaml + defaults, defaults marked) and example playlist names; never prints secrets
- Offline `links` command: every organizer-managed playlist with its Tidal web link, optional name filter (`links rock`, `--json`)
- **Evidence-based classification:** tidalapi has no genre field, so each track is sent to the LLM with Tidal's artist bio, album review, similar artists, year, BPM and version tags (cached in `data/meta_cache.json`), plus how that artist's other tracks were already filed (`artist_profile` in state)
- **Stable names:** a canonical genre list + closed activity vocabulary (`genres`, `activities`, `aliases` in config), case/punctuation-insensitive reuse of existing playlists (no `Hip-Hop` vs `Hip Hop` duplicates), sub==genre collapsed
- Offline `artists` command: genre / subgenre each artist was filed under, optional name filter (`artists radiohead`, `--json`)
- Offline `taxonomy` command: vocabulary in use plus near-duplicate / overlapping names (`taxonomy --json`)

- **Listens to the music:** ffmpeg decodes a ~25 s clip per track; loudness, brightness, bass, onset density and tempo are measured (`audio.py`) and turned into library-relative `Vibe · X` and `Activity · X` playlists. Needs no LLM, so it still works when Gemini quota is out. Config: `audio`, `audio_per_pass`, `gemini_fallback_models`

## Tech Stack

Python · tidalapi · Gemini · Docker

## Development

```bash
pip install -r requirements.txt
# configure Tidal + LLM credentials, then:
python3 organizer.py

# offline summary of what's organized and what's queued (no network, no login)
python3 organizer.py status          # or: status --json
# effective config (file + defaults) and example playlist names (no network, no login)
python3 organizer.py config          # or: config --json
# managed playlists with Tidal links, optionally filtered (no network, no login)
python3 organizer.py links rock      # or: links --json
# where each artist was filed (no network, no login)
python3 organizer.py artists nas     # or: artists --json
# in the container:
docker compose run --rm music-organizer python organizer.py status
```

## Deployment

Docker on the homelab host; GHCR + Watchtower auto-deploy (default branch `master`).

## Support

If this project is useful to you, consider supporting development:

☕ **[Buy Me a Coffee](https://buymeacoffee.com/hackatoa)**

---

Part of the **[Hackatoa](https://hackatoa.com)** ecosystem — self-hosted apps, browser games, and bots. · [All repositories »](https://github.com/Hackatoan)
