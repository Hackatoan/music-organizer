#!/usr/bin/env python3
"""
Tidal auto-organizer.

Watches one "main" Tidal playlist. Whenever new tracks appear, an LLM (Gemini)
classifies each into genre / subgenre / activities, and the track is added to the
matching genre, subgenre and activity playlists (created on demand).

Subcommands:
    python organizer.py login           # one-time Tidal device login
    python organizer.py list-playlists  # print your playlists + ids (pick the main one)
    python organizer.py run             # the watch loop (used by the container)
    python organizer.py once            # single pass, then exit (handy for testing)
    python organizer.py status [--json] # offline summary of saved state (no Tidal/Gemini calls)
    python organizer.py config [--json] # offline: effective config (file + defaults), example names
    python organizer.py links [filter] [--json]  # offline: managed playlists + Tidal URLs
    python organizer.py taxonomy [--json]  # offline: genres/subgenres/activities in use + near-duplicate names
"""
import json
import os
import re
import sys
import threading
import time
import urllib.request
import urllib.error
from pathlib import Path

import requests  # transitive via tidalapi; imported directly to patch its timeout
import tidalapi
import yaml

DATA = Path(os.environ.get("DATA_DIR", "./data"))
SESSION_FILE = DATA / "session.json"
STATE_FILE = DATA / "state.json"
META_FILE = DATA / "meta_cache.json"   # artist bio / album review / similar-artist cache
CONFIG_FILE = Path(os.environ.get("CONFIG_FILE", "./config.yaml"))
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")

# tidalapi drives every call through requests.Session, which has NO default
# timeout: a silently-dropped connection leaves recv() blocked forever and
# wedges the whole poll loop (happened 2026-08-17, hung 11 days at 0% CPU with
# no crash, so restart:unless-stopped never fired). Inject a default timeout so
# a stalled call raises instead — the per-pass except in cmd_run then recovers.
HTTP_TIMEOUT = float(os.environ.get("HTTP_TIMEOUT", "30"))
_orig_session_request = requests.Session.request


def _session_request_with_timeout(self, *a, **kw):
    if kw.get("timeout") is None:
        kw["timeout"] = HTTP_TIMEOUT
    return _orig_session_request(self, *a, **kw)


requests.Session.request = _session_request_with_timeout


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


# ----------------------------- config / state -----------------------------

def load_config():
    cfg = yaml.safe_load(CONFIG_FILE.read_text()) if CONFIG_FILE.exists() else {}
    cfg.setdefault("main_playlist_id", "")
    cfg.setdefault("poll_interval_seconds", 300)
    cfg.setdefault("process_existing_on_first_run", True)
    cfg.setdefault("batch_size", 10)
    cfg.setdefault("gemini_model", "gemini-flash-latest")
    cfg.setdefault("gemini_delay_seconds", 4)   # pause between classify calls (RPM safety)
    cfg.setdefault("tidal_delay_seconds", 0.5)  # pause between Tidal writes
    cfg.setdefault("add_chunk_size", 50)        # track ids per playlist.add() call
    cfg.setdefault("max_writes_per_pass", 0)    # 0 = unlimited; set e.g. 25 to trickle big backlogs
    cfg.setdefault("pass_watchdog_seconds", 900) # force exit+restart if a pass wedges past this
    cfg.setdefault("max_activities", 3)
    cfg.setdefault("fallback_playlist", "Unsorted")
    cfg.setdefault("hires_playlist", "Hi-Res")   # "" disables the hi-res mirror playlist
    cfg.setdefault("enrich", True)               # feed Tidal artist/album/track metadata to the LLM
    cfg.setdefault("artist_hints", True)         # tell the LLM how this artist's other tracks were filed
    cfg.setdefault("genres", list(DEFAULT_GENRES))          # canonical top-level genres (advisory)
    cfg.setdefault("activities", list(DEFAULT_ACTIVITIES))  # closed activity vocabulary (strict)
    cfg.setdefault("aliases", {})                # extra {"alt spelling": "Canonical Name"}
    cfg.setdefault("naming", {})
    cfg["naming"].setdefault("genre", "Genre · {name}")
    cfg["naming"].setdefault("subgenre", "Sub · {name}")
    cfg["naming"].setdefault("activity", "Activity · {name}")
    cfg["naming"].setdefault("vibe", "Vibe · {name}")
    cfg.setdefault("audio", True)               # listen to a clip of each track (ffmpeg) for vibe/activity
    cfg.setdefault("audio_per_pass", 40)        # tracks analysed per pass (each ~3-6 s)
    cfg.setdefault("gemini_fallback_models", [])  # tried when the main model is quota-limited
    # Validate that naming templates only contain the {name} placeholder to prevent
    # format string errors if config is misconfigured or maliciously crafted.
    for key, template in cfg["naming"].items():
        try:
            template.format(name="test")
        except (KeyError, IndexError) as e:
            raise ValueError(f"naming.{key} has invalid placeholder: {e}. "
                           f"Only {{name}} is allowed, but got: {template!r}")
    return cfg


def load_state():
    if STATE_FILE.exists():
        s = json.loads(STATE_FILE.read_text())
    else:
        s = {}
    s.setdefault("processed", [])
    s.setdefault("playlists", {})    # name -> playlist_id
    s.setdefault("classified", {})   # track_id(str) -> [playlist names]  (cache)
    s.setdefault("initialized", False)
    s.setdefault("artist_profile", {})  # artist(lower) -> {genre, sub} last filing, for consistency hints
    s.setdefault("track_class", {})     # track_id -> {genre, sub, act} (audit trail of what was decided)
    s.setdefault("audio", {})           # track_id -> measured features (loudness/brightness/bass/onsets/bpm)
    s.setdefault("audio_filed", [])     # track ids whose vibe/activity playlists were written
    s.setdefault("hires_done", [])   # track ids already mirrored into the hi-res playlist
    s["_processed_set"] = set(s["processed"])
    return s


def save_state(s):
    out = {k: v for k, v in s.items() if not k.startswith("_")}
    out["processed"] = sorted(s["_processed_set"])
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, indent=2))
    tmp.replace(STATE_FILE)


# ----------------------------- tidal auth -----------------------------

def new_session():
    return tidalapi.Session()


def save_session(session):
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = SESSION_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({
        "token_type": session.token_type,
        "access_token": session.access_token,
        "refresh_token": session.refresh_token,
        "expiry_time": session.expiry_time.isoformat() if session.expiry_time else None,
    }))
    # Restrict permissions before moving to final location to avoid world-readable window
    try:
        tmp.chmod(0o600)
    except OSError as e:
        log("warning: could not chmod temp session file to 600:", e)
    tmp.replace(SESSION_FILE)


def restore_session():
    session = new_session()
    if not SESSION_FILE.exists():
        return None
    d = json.loads(SESSION_FILE.read_text())
    from datetime import datetime
    expiry = datetime.fromisoformat(d["expiry_time"]) if d.get("expiry_time") else None
    ok = session.load_oauth_session(d["token_type"], d["access_token"],
                                    d["refresh_token"], expiry)
    if not ok or not session.check_login():
        return None
    # token may have been refreshed on load; persist latest
    save_session(session)
    return session


def cmd_login():
    session = new_session()
    login, future = session.login_oauth()
    url = getattr(login, "verification_uri_complete", None) or login.verification_uri
    if not url.startswith("http"):
        url = "https://" + url
    print("\n" + "=" * 60)
    print("  Open this URL and approve access to your Tidal account:")
    print("   ", url)
    print("  (code: %s)" % getattr(login, "user_code", "?"))
    print("=" * 60 + "\n", flush=True)
    future.result()  # blocks until approved or times out
    if not session.check_login():
        print("Login did not complete.")
        sys.exit(1)
    save_session(session)
    print("Logged in as user id:", session.user.id)
    print("Saved session ->", SESSION_FILE)


# ----------------------------- tidal helpers -----------------------------

def user_playlists(session):
    try:
        return list(session.user.playlists())
    except Exception:
        return list(session.user.playlist_and_favorite_playlists())


def cmd_list_playlists():
    session = restore_session()
    if not session:
        print("Not logged in. Run: python organizer.py login")
        sys.exit(1)
    print("Your playlists:")
    for pl in user_playlists(session):
        n = getattr(pl, "num_tracks", "?")
        print(f"  {pl.id}   {n:>5} tracks   {pl.name}")


def all_playlist_tracks(session, pid):
    pl = session.playlist(pid)
    out, offset = [], 0
    while True:
        chunk = pl.tracks(limit=100, offset=offset)
        if not chunk:
            break
        out.extend(chunk)
        offset += len(chunk)
        if len(chunk) < 100:
            break
    return out


def playlist_track_ids(session, pid):
    try:
        return {str(t.id) for t in all_playlist_tracks(session, pid)}
    except Exception:
        return set()


def ensure_playlist(session, state, name, pl_index, description=""):
    """Return playlist id for `name`, creating it if needed. pl_index maps
    known name->id from a single fresh fetch this run."""
    if name in state["playlists"]:
        return state["playlists"][name]
    if name in pl_index:
        state["playlists"][name] = pl_index[name]
        return pl_index[name]
    np = session.user.create_playlist(name, description or "Auto-organized by music-organizer")
    pid = np.id
    state["playlists"][name] = pid
    pl_index[name] = pid
    log("created playlist:", name, pid)
    time.sleep(0.5)   # be gentle when creating many playlists at once
    return pid


def chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def bulk_add(session, pid, track_ids, cfg, known_empty=False):
    """Add track_ids to playlist pid, skipping ones already present, in chunks
    with throttling and 429-aware retry. Returns count added.

    known_empty=True skips the existing-tracks lookup entirely: pass it when
    the playlist was just created moments earlier this pass (ensure_playlist),
    since a brand-new playlist can't already contain any of these tracks and
    the paginated fetch would just confirm an empty set."""
    existing = set() if known_empty else playlist_track_ids(session, pid)
    to_add = [tid for tid in track_ids if tid not in existing]
    added = 0
    for chunk in chunks(to_add, cfg["add_chunk_size"]):
        for attempt in range(5):
            try:
                session.playlist(pid).add(chunk)
                added += len(chunk)
                break
            except Exception as e:
                code = getattr(getattr(e, "response", None), "status_code", None)
                wait = 30 if code == 429 else 2 ** attempt
                log(f"  tidal add retry ({code or e}) in {wait}s")
                time.sleep(wait)
        else:
            # exhausted all retries: don't silently swallow this — the caller
            # (one_pass) relies on an exception here to keep these tracks OFF
            # the processed set, otherwise they'd be marked done despite never
            # actually landing in the playlist.
            raise RuntimeError(
                f"failed to add {len(chunk)} track(s) to playlist {pid} after 5 attempts")
        time.sleep(cfg["tidal_delay_seconds"])
    return added


# ----------------------------- gemini classify -----------------------------

DEFAULT_GENRES = [
    "Pop", "Rock", "Alternative", "Indie Rock", "Indie Pop", "Hip Hop", "R&B", "Soul",
    "Electronic", "Dance", "Jazz", "Blues", "Classical", "Country", "Folk", "Reggae",
    "Latin", "Metal", "Punk", "Funk", "Soundtrack", "Ambient", "Lo-Fi", "Gospel", "World",
]
DEFAULT_ACTIVITIES = [
    "Workout", "Focus", "Chill", "Party", "Drive", "Sleep", "Study", "Gaming", "Running",
]
# Spelling variants folded onto one canonical name (keys compared via canon_key).
BUILTIN_ALIASES = {
    "hiphop": "Hip Hop", "rap": "Hip Hop", "hip hop rap": "Hip Hop", "rnb": "R&B",
    "rhythm and blues": "R&B", "randb": "R&B", "electronica": "Electronic",
    "edm": "Electronic", "electronic dance": "Electronic", "alt rock": "Alternative",
    "alternative rock": "Alternative", "indie": "Indie Rock", "lofi": "Lo-Fi",
    "soundtracks": "Soundtrack", "ost": "Soundtrack", "score": "Soundtrack",
    "films": "Soundtrack", "work out": "Workout", "exercise": "Workout", "gym": "Workout",
    "relax": "Chill", "relaxing": "Chill", "studying": "Study", "concentration": "Focus",
    "driving": "Drive", "road trip": "Drive", "sleeping": "Sleep", "gamer": "Gaming",
}

CLASSIFY_INSTRUCTIONS = (
    "You are a music librarian filing tracks into a stable, consistent library. For each "
    "track assign ONE primary genre, ONE more specific subgenre, and 0-{maxact} "
    "'activity' moods.\n"
    "EVIDENCE: each track has JSON metadata fetched from Tidal. Prefer it over memory: "
    "'artist_bio' and 'album_review' (editorial text, usually name genres), "
    "'similar_artists', release 'year', 'bpm', 'version' (live/remix/acoustic), 'explicit'. "
    "'prior_filing' shows how this artist's other tracks were already filed - stay "
    "consistent with it unless this track clearly differs (e.g. a rap feature on a pop act).\n"
    "RULES:\n"
    "- genre: pick from GENRES. Only invent a new genre if none fits; never a synonym of one in the list.\n"
    "- subgenre: a narrower style. Reuse an entry from SUBGENRES_IN_USE when it fits; "
    "never repeat the genre as the subgenre. Title Case.\n"
    "- activities: ONLY values from ACTIVITIES (empty list is fine). Judge by tempo/energy.\n"
    "- Prefer reusing existing names over near-duplicates.\n"
    "- If you truly cannot identify the track (obscure/user upload, no evidence), set genre "
    'and subgenre to "Unknown" and activities to []. Otherwise give your best guess.'
)

# genre values that mean "could not classify" -> route to the fallback playlist
UNKNOWN_GENRES = {"", "unknown", "unclassified", "n/a", "na", "none", "other"}


def canon_key(name):
    """Case/punctuation-insensitive identity: 'Hip-Hop', 'hip hop', 'HIP HOP' collapse to
    the same key; '&' counts as 'and' so 'R&B' and 'R and B' agree."""
    n = (name or "").lower().replace("&", " and ")
    return re.sub(r"[^a-z0-9]+", "", n)


def _name_parts(cfg, kind):
    pre, _, suf = cfg["naming"][kind].partition("{name}")
    return pre, suf


def parse_playlist_name(cfg, name):
    """'Sub · Trip Hop' -> ('subgenre', 'Trip Hop'); None for names we don't manage."""
    for kind in ("genre", "subgenre", "activity", "vibe"):
        pre, suf = _name_parts(cfg, kind)
        if name.startswith(pre) and name.endswith(suf) and len(name) > len(pre) + len(suf):
            return kind, name[len(pre):len(name) - len(suf)]
    return None


def build_taxonomy(cfg, names):
    """Group existing playlist names into the vocabulary the classifier must reuse."""
    tax = {"genre": {}, "subgenre": {}, "activity": {}, "vibe": {}}
    for n in names:
        parsed = parse_playlist_name(cfg, n)
        if parsed:
            tax[parsed[0]][canon_key(parsed[1])] = parsed[1]
    # seed vocab so brand-new libraries start consistent; existing spelling wins
    for g in cfg["genres"]:
        tax["genre"].setdefault(canon_key(g), g)
    for a in cfg["activities"]:
        tax["activity"].setdefault(canon_key(a), a)
    return tax


def canonical(cfg, kind, name, tax):
    """Map a model-supplied name onto the existing/canonical spelling (or Title-case it)."""
    name = (name or "").strip()
    if not name:
        return ""
    aliases = {canon_key(k): v for k, v in {**BUILTIN_ALIASES, **cfg.get("aliases", {})}.items()}
    key = canon_key(name)
    if kind != "subgenre":              # subgenres are legitimately narrower than aliases
        key = canon_key(aliases.get(key, name))
    known = (tax or {}).get(kind, {})
    if key in known:
        return known[key]
    return name if any(c.isupper() for c in name) else name.title()


def gemini_classify(cfg, tracks, tax):
    """tracks: list of dicts {index, artist, title, album, ...rich Tidal metadata}.
    tax: build_taxonomy() result. Returns {index: {genre, subgenre, activities}}."""
    models = [cfg["gemini_model"]] + list(cfg.get("gemini_fallback_models") or [])
    instr = CLASSIFY_INSTRUCTIONS.format(maxact=cfg["max_activities"])
    # JSON-encode track metadata to prevent prompt injection via malicious track titles/artists
    lines = [f'{t["index"]}. ' + json.dumps({k: v for k, v in t.items()
                                             if k != "index" and v not in (None, "", [], False)},
                                            ensure_ascii=False)
             for t in tracks]
    prompt = (
        f"{instr}\n\nGENRES: {', '.join(sorted(tax['genre'].values())) or '(none)'}\n"
        f"SUBGENRES_IN_USE: {', '.join(sorted(tax['subgenre'].values())) or '(none yet)'}\n"
        f"ACTIVITIES: {', '.join(sorted(tax['activity'].values())) or '(none)'}\n\n"
        f"TRACKS:\n" + "\n".join(lines) +
        "\n\nReturn one object per track, echoing its 'index'."
    )
    schema = {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "index": {"type": "integer"},
                "genre": {"type": "string"},
                "subgenre": {"type": "string"},
                "activities": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["index", "genre", "subgenre", "activities"],
        },
    }
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseSchema": schema,
            "temperature": 0.2,
        },
    }
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "x-goog-api-key": GEMINI_KEY},
        method="POST",
    )
    for attempt in range(4 * len(models)):
        model = models[min(attempt // 4, len(models) - 1)]
        req = urllib.request.Request(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            data=req.data, headers=dict(req.header_items()), method="POST")
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                data = json.loads(r.read())
            text = data["candidates"][0]["content"]["parts"][0]["text"]
            arr = json.loads(text)
            return {int(o["index"]): o for o in arr}
        except urllib.error.HTTPError as e:
            wait = (45 if len(models) == 1 else 5) if e.code == 429 else 2 ** (attempt % 4)   # respect rate limit; hop to fallback model sooner
            log(f"gemini HTTP {e.code}; retry in {wait}s")
            time.sleep(wait)
        except (urllib.error.URLError, KeyError, json.JSONDecodeError) as e:
            wait = 2 ** attempt
            log(f"gemini error ({e}); retry in {wait}s")
            time.sleep(wait)
    raise RuntimeError("gemini classification failed after retries")


# ----------------------------- main pass -----------------------------

def track_meta(t):
    try:
        artist = t.artist.name if t.artist else ", ".join(a.name for a in (t.artists or []))
    except Exception:
        artist = "Unknown"
    album = getattr(getattr(t, "album", None), "name", "") or ""
    return {"artist": artist or "Unknown", "title": t.name, "album": album}


_TAG_RE = re.compile(r"\[/?wimpLink[^\]]*\]|\[/?[a-z]+\]", re.I)


def clean_text(text, limit):
    """Strip Tidal's [wimpLink ...] markup, collapse whitespace, cap length at a word."""
    t = re.sub(r"\s+", " ", _TAG_RE.sub("", text or "")).strip()
    if len(t) <= limit:
        return t
    return t[:limit].rsplit(" ", 1)[0] + "…"


def _cached(cache, bucket, key, fetch):
    """Per-artist/album lookups are memoised in data/meta_cache.json (failures cached
    as empty so a 404 isn't retried every pass)."""
    b = cache.setdefault(bucket, {})
    k = str(key)
    if k not in b:
        try:
            b[k] = fetch()
        except Exception:
            b[k] = None
    return b[k]


def load_meta_cache():
    try:
        return json.loads(META_FILE.read_text())
    except Exception:
        return {}


def save_meta_cache(cache):
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = META_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cache, ensure_ascii=False))
    tmp.replace(META_FILE)


def rich_meta(cfg, state, t, cache):
    """track_meta + everything Tidal knows that hints at genre/mood. tidalapi has no
    genre field, so the signal is: artist bio, album review, similar artists, year,
    BPM, version tags. Every lookup is best-effort."""
    m = track_meta(t)
    if not cfg.get("enrich", True):
        return m
    g = lambda o, a: getattr(o, a, None)
    alb, art = g(t, "album"), g(t, "artist")
    m["year"] = g(alb, "year") or None
    m["version"] = g(t, "version") or None
    m["explicit"] = bool(g(t, "explicit"))
    m["bpm"] = g(t, "bpm") or None
    try:
        m["all_artists"] = [a.name for a in (t.artists or [])] if len(t.artists or []) > 1 else None
    except Exception:
        pass
    if art is not None and g(art, "id"):
        bio = _cached(cache, "bio", art.id, lambda: clean_text(art.get_bio(), 400))
        sim = _cached(cache, "similar", art.id,
                      lambda: [a.name for a in art.get_similar()][:6])
        m["artist_bio"], m["similar_artists"] = bio or None, sim or None
    if alb is not None and g(alb, "id"):
        rev = _cached(cache, "review", alb.id, lambda: clean_text(alb.review(), 300))
        m["album_review"] = rev or None
    if cfg.get("artist_hints", True):
        prof = state["artist_profile"].get(m["artist"].lower())
        if prof:
            m["prior_filing"] = prof
    return m


def record_filing(state, meta, cls, cfg, tax):
    """Remember the normalised decision (audit trail + per-artist consistency hint)."""
    g, sub, acts = normalize_cls(cfg, cls, tax)
    if not g or g.lower() in UNKNOWN_GENRES:
        return
    state["artist_profile"][meta["artist"].lower()] = {"genre": g, "sub": sub or None}
    return {"genre": g, "sub": sub, "act": acts}


def normalize_cls(cfg, cls, tax):
    """Raw model output -> (genre, subgenre, activities) on canonical spellings.
    Activities outside the closed vocabulary are dropped; sub==genre collapses."""
    if not cls:
        return "", "", []
    g = canonical(cfg, "genre", cls.get("genre"), tax)
    if g.lower() in UNKNOWN_GENRES:
        return g, "", []
    sub = canonical(cfg, "subgenre", cls.get("subgenre"), tax)
    if sub.lower() in UNKNOWN_GENRES or canon_key(sub) == canon_key(g):
        sub = ""
    allowed = (tax or {}).get("activity") or {}
    acts, seen = [], set()
    for a in (cls.get("activities") or []):
        a = canonical(cfg, "activity", a, tax)
        k = canon_key(a)
        if a and k not in seen and (not allowed or k in allowed):
            seen.add(k)
            acts.append(a)
    return g, sub, acts[: cfg["max_activities"]]


def targets_for(cfg, cls, tax=None):
    fb = cfg.get("fallback_playlist") or "Unsorted"
    if not cls:
        return [fb]
    names = []
    g, s, acts = normalize_cls(cfg, cls, tax)
    if g.lower() in UNKNOWN_GENRES:
        return [fb]
    cls = {"genre": g, "subgenre": s, "activities": acts}
    g = (cls.get("genre") or "").strip()
    s = (cls.get("subgenre") or "").strip()
    if g:
        names.append(cfg["naming"]["genre"].format(name=g))
    if s and s.lower() not in UNKNOWN_GENRES and s.lower() != g.lower():
        names.append(cfg["naming"]["subgenre"].format(name=s))
    seen = set()
    for a in (cls.get("activities") or [])[: cfg["max_activities"]]:
        a = (a or "").strip()
        if a and a.lower() not in seen:
            seen.add(a.lower())
            names.append(cfg["naming"]["activity"].format(name=a))
    return names


def is_hires(t):
    """True when Tidal tags the track as hi-res lossless (up to 24-bit/192 kHz FLAC).
    media_metadata_tags is the catalogue property; audio_quality only reflects the
    session's requested quality, so it can't be used to tell tracks apart."""
    return "HIRES_LOSSLESS" in (getattr(t, "media_metadata_tags", None) or [])


def sync_hires(cfg, session, state, tracks, get_user_playlists):
    """Mirror every hi-res track of the main playlist into one playlist.

    Needs no LLM: the tag comes from Tidal. Tracks already mirrored are remembered
    in state["hires_done"], so a track you later remove by hand isn't re-added, and
    existing tracks are backfilled on the first pass after enabling this."""
    name = (cfg.get("hires_playlist") or "").strip()
    if not name:
        return
    done = set(state["hires_done"])
    todo = [str(t.id) for t in tracks if is_hires(t) and str(t.id) not in done]
    if not todo:
        return
    try:
        pl_index = {pl.name: pl.id for pl in get_user_playlists()}
        is_new = name not in state["playlists"] and name not in pl_index
        plid = ensure_playlist(session, state, name, pl_index,
                               "Hi-res lossless tracks - auto-organized by music-organizer")
        n = bulk_add(session, plid, todo, cfg, known_empty=is_new)
    except Exception as e:
        log(f"hi-res sync failed, retrying next pass: {e}")
        return
    state["hires_done"] = sorted(done | set(todo))
    save_state(state)
    log(f"hi-res: +{n} -> {name} ({len(todo)} new hi-res track(s) seen)")


def audio_targets(cfg, vibes, acts):
    names = [cfg["naming"]["vibe"].format(name=v) for v in vibes]
    names += [cfg["naming"]["activity"].format(name=a) for a in acts[: cfg["max_activities"]]]
    return names


def sync_audio(cfg, session, state, tracks, get_user_playlists):
    """Analyse up to audio_per_pass unheard tracks, then file every analysed-but-unfiled track
    into Vibe · / Activity · playlists using library-relative percentiles."""
    if not cfg.get("audio", True):
        return
    import audio
    todo = [t for t in tracks if str(t.id) not in state["audio"]][: cfg["audio_per_pass"]]
    for t in todo:
        try:
            url = t.get_url()
            state["audio"][str(t.id)] = audio.features(audio.decode(url))
        except Exception as e:
            log(f"  audio skip {t.id} ({type(e).__name__}: {str(e)[:60]})")
            state["audio"][str(t.id)] = None      # don't retry unplayable tracks forever
        time.sleep(0.3)
    if todo:
        save_state(state)
        log(f"audio: analysed {len(todo)} track(s); {sum(1 for v in state['audio'].values() if v)} total")
    pop = [f for f in state["audio"].values() if f]
    if len(pop) < audio.MIN_POP:
        return
    filed = set(state["audio_filed"])
    ids = {str(t.id) for t in tracks}
    pending = [tid for tid, f in state["audio"].items() if f and tid not in filed and tid in ids]
    if not pending:
        return
    name_tids = {}
    for tid in pending:
        vibes, acts = audio.moods(state["audio"][tid], pop)
        for n in audio_targets(cfg, vibes, acts):
            name_tids.setdefault(n, []).append(tid)
    pl_index = {pl.name: pl.id for pl in get_user_playlists()}
    failed = set()
    for name, tids in sorted(name_tids.items()):
        try:
            is_new = name not in state["playlists"] and name not in pl_index
            plid = ensure_playlist(session, state, name, pl_index)
            n = bulk_add(session, plid, tids, cfg, known_empty=is_new)
            save_state(state)
            if n:
                log(f"  +{n} -> {name}")
        except Exception as e:
            log(f"  playlist '{name}' failed: {e}")
            failed.update(tids)
    state["audio_filed"] = sorted(filed | (set(pending) - failed))
    save_state(state)


def one_pass(cfg, session, state):
    pid = str(cfg["main_playlist_id"]).strip()
    if not pid:
        log("main_playlist_id not set; run list-playlists and set it in config.yaml")
        return
    tracks = all_playlist_tracks(session, pid)
    log(f"main playlist has {len(tracks)} tracks")

    # First run: optionally skip existing so we only organize songs added later.
    if not state["initialized"]:
        state["initialized"] = True
        if not cfg["process_existing_on_first_run"]:
            for t in tracks:
                state["_processed_set"].add(str(t.id))
            save_state(state)
            log("baseline set; existing tracks marked processed (skipping them).")
            return

    # Fetched lazily, at most once per pass: both phases below need the
    # user's current playlist list, and until Phase 2 creates any new ones
    # (via ensure_playlist) that list can't have changed, so a second fetch
    # would just be the same paginated Tidal call repeated.
    playlists_cache = None

    def get_user_playlists():
        nonlocal playlists_cache
        if playlists_cache is None:
            playlists_cache = list(user_playlists(session))
        return playlists_cache

    # ---- Hi-res mirror (independent of classification) ----
    sync_hires(cfg, session, state, tracks, get_user_playlists)

    # ---- Audio: listen + file vibe/activity (independent of Gemini) ----
    try:
        sync_audio(cfg, session, state, tracks, get_user_playlists)
    except Exception as e:
        log(f"audio phase failed, retrying next pass: {e}")

    # ---- Phase 1: classify new tracks (cached + throttled) ----
    to_classify = [t for t in tracks
                   if str(t.id) not in state["_processed_set"]
                   and str(t.id) not in state["classified"]]
    if to_classify:
        log(f"classifying {len(to_classify)} new track(s)")
        existing_names = {pl.name for pl in get_user_playlists()} | set(state["playlists"])
        tax = build_taxonomy(cfg, existing_names)
        meta_cache = load_meta_cache()
        bs = cfg["batch_size"]
        for i in range(0, len(to_classify), bs):
            batch = to_classify[i:i + bs]
            payload = [dict(index=j, **rich_meta(cfg, state, t, meta_cache))
                       for j, t in enumerate(batch)]
            save_meta_cache(meta_cache)
            try:
                results = gemini_classify(cfg, payload, tax)
            except Exception as e:
                log("classify batch failed; resuming next pass:", e)
                break
            for j, t in enumerate(batch):
                names = targets_for(cfg, results.get(j), tax)
                state["classified"][str(t.id)] = names
                rec = record_filing(state, payload[j], results.get(j), cfg, tax)
                if rec:
                    state["track_class"][str(t.id)] = rec
                for n in names:     # new names join the vocabulary for the rest of the pass
                    parsed = parse_playlist_name(cfg, n)
                    if parsed:
                        tax[parsed[0]].setdefault(canon_key(parsed[1]), parsed[1])
            log(f"  classified {min(i + bs, len(to_classify))}/{len(to_classify)}")
            if i + bs < len(to_classify):
                time.sleep(cfg["gemini_delay_seconds"])
        save_state(state)

    # ---- Phase 2: write to playlists (grouped, bulk, throttled) ----
    pending = [tid for tid in state["classified"] if tid not in state["_processed_set"]]
    if not pending:
        log("nothing to write")
        return
    limit = cfg.get("max_writes_per_pass", 0)
    if limit and len(pending) > limit:
        log(f"gentle mode: writing {limit} of {len(pending)} this pass")
        pending = pending[:limit]
    name_tids = {}
    for tid in pending:
        for name in state["classified"][tid]:
            name_tids.setdefault(name, []).append(tid)
    log(f"writing {len(pending)} track(s) across {len(name_tids)} playlist(s)")

    pl_index = {pl.name: pl.id for pl in get_user_playlists()}
    failed = set()
    for name, tids in sorted(name_tids.items()):
        try:
            is_new = name not in state["playlists"] and name not in pl_index
            plid = ensure_playlist(session, state, name, pl_index)
            n = bulk_add(session, plid, tids, cfg, known_empty=is_new)
            save_state(state)
            if n:
                log(f"  +{n} -> {name}")
        except Exception as e:
            log(f"  playlist '{name}' failed: {e}")
            failed.add(name)

    # a track is done only if every one of its target playlists succeeded
    for tid in pending:
        if not (set(state["classified"][tid]) & failed):
            state["_processed_set"].add(tid)
            state["classified"].pop(tid, None)
    save_state(state)
    log("pass complete")


def _watchdog_exit(seconds):
    log(f"WATCHDOG: pass exceeded {seconds}s; forcing exit for container restart")
    os._exit(1)


def cmd_run():
    cfg = load_config()
    session = restore_session()
    if not session:
        log("Not logged in. Run: python organizer.py login")
        sys.exit(1)
    watchdog_s = cfg["pass_watchdog_seconds"]
    log("organizer started; poll every", cfg["poll_interval_seconds"], "s")
    while True:
        # Belt-and-suspenders: even with per-call timeouts, never let one pass
        # block the loop forever. If a pass overruns, exit so restart:unless-stopped
        # brings a fresh process back.
        wd = threading.Timer(watchdog_s, _watchdog_exit, args=(watchdog_s,))
        wd.daemon = True
        wd.start()
        try:
            session = restore_session() or session
            state = load_state()
            one_pass(cfg, session, state)
        except Exception as e:
            log("pass error:", repr(e))
        finally:
            wd.cancel()
        time.sleep(cfg["poll_interval_seconds"])


def cmd_sample():
    """Dry run: classify the first N tracks and print target playlists. No writes."""
    n = int(sys.argv[2]) if len(sys.argv) > 2 else 8
    cfg = load_config()
    session = restore_session()
    if not session:
        log("Not logged in.")
        sys.exit(1)
    tracks = all_playlist_tracks(session, str(cfg["main_playlist_id"]))[:n]
    state = load_state()
    cache = load_meta_cache()
    payload = [dict(index=j, **rich_meta(cfg, state, t, cache)) for j, t in enumerate(tracks)]
    save_meta_cache(cache)
    tax = build_taxonomy(cfg, {pl.name for pl in user_playlists(session)} | set(state["playlists"]))
    results = gemini_classify(cfg, payload, tax)
    print(f"\nDRY RUN — {len(tracks)} tracks (no changes made):\n")
    for j, t in enumerate(tracks):
        m = track_meta(t)
        names = targets_for(cfg, results.get(j), tax)
        print(f"  {m['artist']} — {t.name}")
        print(f"      -> {', '.join(names)}\n")


_DEDUP_TAIL = re.compile(
    r"\s*[-–]\s*(remaster(ed)?|mono|stereo|single version|album version|"
    r"radio edit|\d{4} version|\d{4} remaster).*$", re.I)


def dedup_key(t):
    """Normalized (artist|title) key so the SAME song counts as one even when it's
    a different Tidal stream (remaster/reissue/alt release). Deliberately does NOT
    merge live/remix/acoustic versions."""
    m = track_meta(t)
    def norm(s):
        s = s.lower()
        s = re.sub(r"\(.*?\)|\[.*?\]", "", s)          # drop (...) / [...] qualifiers
        s = _DEDUP_TAIL.sub("", s)                       # drop "- Remastered 2011" etc.
        s = re.sub(r"\bfeat\.?.*$", "", s)               # drop "feat. ..."
        s = re.sub(r"[^a-z0-9]+", " ", s).strip()        # keep alnum only
        return s
    return norm(m["artist"]) + " | " + norm(m["title"])


def cmd_dedupe():
    """Remove same-song duplicates (by artist+title) from a playlist, keeping the
    first copy. Dry-run unless --apply is passed. Does NOT delete the track/stream.
    Usage: dedupe [main|<playlist_id>] [--apply]"""
    raw = sys.argv[2:]
    apply = "--apply" in raw
    only = None
    if "--only" in raw and raw.index("--only") + 1 < len(raw):
        val = raw[raw.index("--only") + 1]
        only = {x.strip() for x in val.split(",") if x.strip()}
    else:
        val = None
    positional = [a for a in raw if not a.startswith("--") and a != val]
    cfg = load_config()
    session = restore_session()
    if not session:
        log("Not logged in.")
        sys.exit(1)
    target = positional[0] if positional else "main"
    pid = str(cfg["main_playlist_id"]) if target == "main" else target
    tracks = all_playlist_tracks(session, pid)
    seen, dups = {}, []
    for idx, t in enumerate(tracks):
        k = dedup_key(t)
        if k in seen:
            dups.append((idx, t, seen[k]))
        else:
            seen[k] = t
    if only is not None:
        dups = [d for d in dups if str(d[1].id) in only]
    print(f"\nPlaylist {pid}: {len(tracks)} tracks, {len(dups)} duplicate(s) "
          f"{'(DRY RUN — nothing removed)' if not apply else '(REMOVING)'}\n")
    for idx, t, kept in dups:
        md, mk = track_meta(t), track_meta(kept)
        print(f"  REMOVE  {md['artist']} — {t.name}   (id {t.id})")
        print(f"  KEEP    {mk['artist']} — {kept.name}   (id {kept.id})\n")
    if not dups or not apply:
        if dups and not apply:
            print("\nRe-run with --apply to remove these.")
        return
    pl = session.playlist(pid)
    for idx, t, kept in sorted(dups, key=lambda x: x[0], reverse=True):  # high->low
        try:
            pl.remove_by_index(idx)
            print(f"  removed idx {idx}: {track_meta(t)['artist']} — {t.name}  "
                  f"(kept: {track_meta(kept)['artist']} — {kept.name})")
        except Exception as e:
            log(f"  remove failed at {idx} ({t.name}): {e}")
        time.sleep(cfg["tidal_delay_seconds"])
    print(f"\nDone — removed {len(dups)} duplicate(s).")


def cmd_selftest():
    """Validate the Tidal write path: create a temp playlist, add a track,
    verify, then delete it."""
    cfg = load_config()
    session = restore_session()
    if not session:
        log("Not logged in. Run: python organizer.py login")
        sys.exit(1)
    tid = all_playlist_tracks(session, str(cfg["main_playlist_id"]))[0].id
    pl = session.user.create_playlist("zz-organizer-selftest", "temp — safe to delete")
    print("created:", pl.id)
    pl.add([tid])
    print("added track:", tid)
    ids = playlist_track_ids(session, pl.id)
    print("playlist now has", len(ids), "track(s); contains our track:", str(tid) in ids)
    pl.delete()
    print("deleted temp playlist — write path OK")


def cmd_once():
    cfg = load_config()
    session = restore_session()
    if not session:
        log("Not logged in. Run: python organizer.py login")
        sys.exit(1)
    one_pass(cfg, session, load_state())


def status_summary(cfg, state, top=10):
    """Pure summary of saved state — no network. Returns a JSON-friendly dict."""
    pending = {tid: names for tid, names in state["classified"].items()
               if tid not in state["_processed_set"]}
    per_playlist = {}
    for names in pending.values():
        for name in names:
            per_playlist[name] = per_playlist.get(name, 0) + 1
    fb = cfg.get("fallback_playlist") or "Unsorted"
    return {
        "main_playlist_id": str(cfg.get("main_playlist_id") or ""),
        "initialized": bool(state["initialized"]),
        "processed": len(state["_processed_set"]),
        "pending_writes": len(pending),
        "pending_fallback": per_playlist.get(fb, 0),
        "known_playlists": len(state["playlists"]),
        "hires_playlist": (cfg.get("hires_playlist") or "").strip(),
        "hires_mirrored": len(state["hires_done"]),
        "top_pending_playlists": sorted(per_playlist.items(),
                                        key=lambda kv: (-kv[1], kv[0]))[:top],
    }


def cmd_status():
    """Offline summary of state.json: what's been organized and what's queued.
    Makes no Tidal or Gemini calls and needs no login. Usage: status [--json]"""
    cfg = load_config()
    if not STATE_FILE.exists():
        print(f"No state yet at {STATE_FILE} — run 'once' or 'run' first.")
        return
    info = status_summary(cfg, load_state())
    if "--json" in sys.argv[2:]:
        print(json.dumps(info, indent=2, ensure_ascii=False))
        return
    print(f"State file:        {STATE_FILE}")
    print(f"Main playlist:     {info['main_playlist_id'] or '(not set)'}")
    print(f"Initialized:       {'yes' if info['initialized'] else 'no'}")
    print(f"Processed tracks:  {info['processed']}")
    print(f"Pending writes:    {info['pending_writes']}"
          f"  ({info['pending_fallback']} headed to fallback)")
    print(f"Known playlists:   {info['known_playlists']}")
    hires = info["hires_playlist"]
    print(f"Hi-res mirrored:   {info['hires_mirrored']}"
          f"  ({'-> ' + hires if hires else 'mirror disabled'})")
    if info["top_pending_playlists"]:
        print("\nQueued per playlist (top %d):" % len(info["top_pending_playlists"]))
        for name, n in info["top_pending_playlists"]:
            print(f"  {n:>5}  {name}")


def config_report(cfg, file_keys):
    """Pure view of the effective config — no network. file_keys is the set of
    top-level keys actually present in config.yaml; everything else is a default."""
    naming_file = file_keys.get("naming") or set()
    settings = {}
    for k, v in sorted(cfg.items()):
        if k == "naming":
            continue
        settings[k] = {"value": v, "source": "file" if k in file_keys else "default"}
    naming = {k: {"template": t, "example": t.format(name="Rock"),
                  "source": "file" if k in naming_file else "default"}
              for k, t in sorted(cfg["naming"].items())}
    return {
        "config_file": str(CONFIG_FILE),
        "config_file_exists": CONFIG_FILE.exists(),
        "settings": settings,
        "naming": naming,
        "gemini_api_key_set": bool(GEMINI_KEY),
        "tidal_session_present": SESSION_FILE.exists(),
    }


def cmd_config():
    """Offline: print the effective config (config.yaml merged with defaults),
    marking which values are defaults, plus example playlist names. Never prints
    secrets — only whether GEMINI_API_KEY / the Tidal session exist.
    Usage: config [--json]"""
    cfg = load_config()   # also validates the naming templates
    raw = yaml.safe_load(CONFIG_FILE.read_text()) if CONFIG_FILE.exists() else {}
    raw = raw if isinstance(raw, dict) else {}
    file_keys = {k: None for k in raw}
    if isinstance(raw.get("naming"), dict):
        file_keys["naming"] = set(raw["naming"])
    info = config_report(cfg, file_keys)
    if "--json" in sys.argv[2:]:
        print(json.dumps(info, indent=2, ensure_ascii=False, default=str))
        return
    print(f"Config file:  {info['config_file']}"
          f"{'' if info['config_file_exists'] else '  (missing — all defaults)'}")
    print()
    width = max(len(k) for k in info["settings"])
    for k, d in info["settings"].items():
        tag = "" if d["source"] == "file" else "   (default)"
        print(f"  {k:<{width}}  {d['value']!r}{tag}")
    print("\nPlaylist naming (example with name=Rock):")
    for k, d in info["naming"].items():
        tag = "" if d["source"] == "file" else "   (default)"
        print(f"  {k:<9} {d['template']!r} -> {d['example']!r}{tag}")
    print(f"\nGEMINI_API_KEY:  {'set' if info['gemini_api_key_set'] else 'NOT SET'}")
    print(f"Tidal session:   {'present' if info['tidal_session_present'] else 'missing — run login'}")


TIDAL_PLAYLIST_URL = "https://tidal.com/browse/playlist/{id}"


def links_report(state, needle=""):
    """Pure list of organizer-managed playlists (name -> id from state.json) with
    their Tidal web URLs, optionally filtered by a case-insensitive substring."""
    needle = needle.lower()
    return [{"name": name, "id": str(pid), "url": TIDAL_PLAYLIST_URL.format(id=pid)}
            for name, pid in sorted(state["playlists"].items(), key=lambda kv: kv[0].lower())
            if needle in name.lower()]


def cmd_links():
    """Offline: list the playlists the organizer manages with clickable Tidal links.
    Makes no Tidal or Gemini calls and needs no login.
    Usage: links [filter] [--json]   e.g. links rock"""
    args = [a for a in sys.argv[2:] if a != "--json"]
    if not STATE_FILE.exists():
        print(f"No state yet at {STATE_FILE} — run 'once' or 'run' first.")
        return
    rows = links_report(load_state(), " ".join(args))
    if "--json" in sys.argv[2:]:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return
    if not rows:
        print("No managed playlists" + (f" matching {' '.join(args)!r}." if args else " yet."))
        return
    width = max(len(r["name"]) for r in rows)
    for r in rows:
        print(f"  {r['name']:<{width}}  {r['url']}")
    print(f"\n{len(rows)} playlist(s)")


def taxonomy_report(cfg, state):
    """Pure: vocabulary in use (from managed playlist names) + hygiene problems:
    names that differ only by case/punctuation, and subgenres identical to a genre."""
    groups = {"genre": {}, "subgenre": {}, "activity": {}, "vibe": {}}
    for n in state["playlists"]:
        parsed = parse_playlist_name(cfg, n)
        if parsed:
            groups[parsed[0]].setdefault(canon_key(parsed[1]), []).append(parsed[1])
    dupes = [v for g in groups.values() for v in g.values() if len(v) > 1]
    overlap = sorted(groups["genre"][k][0] for k in groups["genre"] if k in groups["subgenre"])
    off_vocab = sorted(v[0] for k, v in groups["activity"].items()
                       if k not in {canon_key(a) for a in cfg["activities"]})
    return {"counts": {k: len(v) for k, v in groups.items()},
            "genres": sorted(x[0] for x in groups["genre"].values()),
            "subgenres": sorted(x[0] for x in groups["subgenre"].values()),
            "activities": sorted(x[0] for x in groups["activity"].values()),
            "near_duplicates": dupes, "genre_and_subgenre": overlap,
            "activities_outside_vocab": off_vocab,
            "artists_profiled": len(state["artist_profile"])}


def cmd_taxonomy():
    """Offline: show the genre/subgenre/activity vocabulary and naming problems."""
    cfg = load_config()
    if not STATE_FILE.exists():
        print(f"No state yet at {STATE_FILE}.")
        return
    rep = taxonomy_report(cfg, load_state())
    if "--json" in sys.argv[2:]:
        print(json.dumps(rep, indent=2, ensure_ascii=False))
        return
    print("counts:", rep["counts"], "| artists profiled:", rep["artists_profiled"])
    for k in ("genres", "subgenres", "activities"):
        print(f"{k}: {', '.join(rep[k]) or '-'}")
    for k in ("near_duplicates", "genre_and_subgenre", "activities_outside_vocab"):
        print(f"{k}: {rep[k] or 'none'}")


def artists_report(state, needle=""):
    """Pure: where each artist was last filed (state["artist_profile"]), optionally
    filtered by a case-insensitive substring, plus how many artists per genre."""
    needle = needle.lower()
    rows = [{"artist": a, "genre": p.get("genre"), "sub": p.get("sub")}
            for a, p in sorted(state["artist_profile"].items())
            if needle in a]
    per_genre = {}
    for r in rows:
        per_genre[r["genre"]] = per_genre.get(r["genre"], 0) + 1
    return {"artists": rows,
            "per_genre": sorted(per_genre.items(), key=lambda kv: (-kv[1], str(kv[0])))}


def cmd_artists():
    """Offline: which genre/subgenre each artist was filed under (the consistency
    hint fed back to the LLM). Makes no Tidal or Gemini calls and needs no login.
    Usage: artists [filter] [--json]   e.g. artists radiohead"""
    args = [a for a in sys.argv[2:] if a != "--json"]
    if not STATE_FILE.exists():
        print(f"No state yet at {STATE_FILE} — run 'once' or 'run' first.")
        return
    rep = artists_report(load_state(), " ".join(args))
    if "--json" in sys.argv[2:]:
        print(json.dumps(rep, indent=2, ensure_ascii=False))
        return
    rows = rep["artists"]
    if not rows:
        print("No profiled artists" + (f" matching {' '.join(args)!r}." if args else " yet."))
        return
    width = max(len(r["artist"]) for r in rows)
    for r in rows:
        print(f"  {r['artist']:<{width}}  {r['genre']}" + (f" / {r['sub']}" if r["sub"] else ""))
    print(f"\n{len(rows)} artist(s) — per genre: "
          + ", ".join(f"{g} {n}" for g, n in rep["per_genre"]))


COMMANDS = {
    "login": cmd_login, "list-playlists": cmd_list_playlists, "sample": cmd_sample,
    "dedupe": cmd_dedupe, "run": cmd_run, "selftest": cmd_selftest, "once": cmd_once,
    "status": cmd_status, "config": cmd_config, "links": cmd_links, "taxonomy": cmd_taxonomy,
    "artists": cmd_artists,
}

if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd not in COMMANDS:
        print(f"Unknown command: {cmd!r}")
        print("Usage: python organizer.py <command>")
        print("Commands:", ", ".join(sorted(COMMANDS)))
        sys.exit(1)
    COMMANDS[cmd]()
