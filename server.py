import argparse
import configparser
import io
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

FROZEN = bool(getattr(sys, "frozen", False))
BASE_DIR = Path(sys._MEIPASS) if FROZEN else Path(__file__).resolve().parent
# dossier des fichiers modifiables par l'utilisateur (settings.ini, providers.json) : à côté de l'exécutable
APP_DIR = Path(sys.executable).resolve().parent if FROZEN else BASE_DIR
HTML_FILE = BASE_DIR / "player.html"
HTML_ROUTES = ("/", "/index.html", "/player.html", "/watch")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # pas de console pour les sous-processus (Windows)

if sys.stdout is None:  # exécutable sans console
    sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")


def module_cmd(module: str) -> list:
    # dans l'exécutable figé, le résolveur est relancé via l'exécutable lui-même
    return [sys.executable, "--run-module", module] if FROZEN else [sys.executable, "-m", module]


def run_module_entry(module: str, argv: list) -> None:
    import importlib
    mod = importlib.import_module(module)
    sys.argv = [module, *argv]
    entry = getattr(mod, "main", None)
    if callable(entry):
        entry(argv)
    else:
        import runpy
        runpy.run_module(module, run_name="__main__", alter_sys=True)


# Blocs promotionnels écartés systématiquement de toute réponse
PROMO_KEYS = {
    "adPlacements",
    "playerAds",
    "adSlots",
    "adBreakHeartbeatParams",
    "adBreakParams",
    "adSafetyReason",
    "bannerAds",
    "promotedContent",
}
ID_RE = re.compile(r"^[\w-]{6,64}$")

MAX_HEIGHT = 1080
MERGE_JOBS: dict = {}
MERGE_LOCK = threading.Lock()

CONFIG = {"providers": {}, "default": None, "fallback_module": None, "fallback_timeout": 60, "ffmpeg_path": None,
          "data_dir": None, "recordings_dir": None, "use_fallback": True}

# données utilisateur persistantes (dossier data\ à côté de l'exécutable) : nom -> valeur par défaut
STORE_NAMES = {"history": {"video": [], "playlist": []}, "prefs": {}, "playlists": {"items": []}}
STORE_LOCK = threading.Lock()


def store_path(name: str) -> Path:
    return Path(CONFIG["data_dir"]) / f"{name}.json"


def store_read(name: str):
    with STORE_LOCK:
        try:
            return json.loads(store_path(name).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return json.loads(json.dumps(STORE_NAMES[name]))


def store_write(name: str, data) -> None:
    with STORE_LOCK:
        path = store_path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)


class ResolveError(Exception):
    def __init__(self, status: int, message: str, details: dict | None = None):
        super().__init__(message)
        self.status = status
        self.details = details or {}


# ---------------------------------------------------------------- configuration

def load_config(path: Path) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    providers = data.get("providers") or {}
    if not providers:
        raise SystemExit(f"Aucun profil provider dans {path}")
    CONFIG["providers"] = providers
    CONFIG["fallback_module"] = data.get("fallback_module")
    CONFIG["default"] = data.get("default") or data.get("default_provider") or next(iter(providers))
    if CONFIG["default"] not in providers:
        raise SystemExit(f"Profil par défaut inconnu : {CONFIG['default']}")


def find_provider(key: str | None) -> tuple[str, dict] | None:
    """Retrouve un profil par nom ou par nom d'hôte."""
    if not key:
        return None
    key = key.strip().lower()
    for name, prof in CONFIG["providers"].items():
        if key == name.lower() or key in [h.lower() for h in prof.get("hosts", [])]:
            return name, prof
    return None


def resolve_provider(requested: str | None, url: str | None) -> tuple[str, dict]:
    if requested:
        found = find_provider(requested)
        if not found:
            raise ResolveError(400, f"Provider inconnu : {requested}", {"available": list(CONFIG["providers"])})
        return found
    if url:
        host = urllib.parse.urlparse(url).hostname
        found = find_provider(host)
        if found:
            return found
    name = CONFIG["default"]
    return name, CONFIG["providers"][name]


# ---------------------------------------------------------------- entrée

def extract_content_id(raw: str, profile: dict) -> str:
    raw = raw.strip()
    if ID_RE.match(raw):
        return raw
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme in ("http", "https"):
        qs = urllib.parse.parse_qs(parsed.query)
        value = qs.get(profile.get("id_param", "v"), [""])[0]
        if ID_RE.match(value):
            return value
        for pattern in profile.get("id_patterns", []):
            m = re.search(pattern, raw)
            if m and ID_RE.match(m.group(1)):
                return m.group(1)
    raise ResolveError(400, "Impossible d'extraire un identifiant de contenu depuis l'entrée")


# ---------------------------------------------------------------- réseau

def http_request(url: str, headers: dict, data: bytes | None = None, timeout: int = 15) -> bytes:
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        raise ResolveError(502, f"HTTP {exc.code} depuis le provider", {"url": url.split("?")[0]}) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ResolveError(502, f"Erreur réseau : {exc}", {"url": url.split("?")[0]}) from exc


def first_group(pattern: str | None, text: str) -> str:
    if not pattern:
        return ""
    m = re.search(pattern, text)
    return m.group(1) if m else ""


def fetch_page_config(profile: dict, content_id: str) -> dict:
    page_url = profile["watch_url"].format(id=urllib.parse.quote(content_id))
    html = http_request(page_url, dict(profile.get("headers", {}))).decode("utf-8", errors="ignore")
    api_key = first_group(profile.get("api_key_regex"), html)
    if not api_key:
        raise ResolveError(502, "Clé API embarquée introuvable dans la page de consultation", {"page": page_url})
    return {
        "api_key": api_key,
        "visitor": first_group(profile.get("visitor_regex"), html),
        "client_version": first_group(profile.get("client_version_regex"), html),
        "page_url": page_url,
    }


def call_player_endpoint(profile: dict, content_id: str, cfg: dict) -> dict:
    client = dict(profile.get("client", {}))
    if cfg["client_version"]:
        client["clientVersion"] = cfg["client_version"]
    if cfg["visitor"]:
        client["visitorData"] = cfg["visitor"]

    headers = dict(profile.get("headers", {}))
    headers.update(profile.get("extra_headers", {}))
    headers["Content-Type"] = "application/json; charset=utf-8"
    if cfg["visitor"] and profile.get("visitor_header"):
        headers[profile["visitor_header"]] = cfg["visitor"]

    endpoint = profile["player_endpoint"].format(api_key=urllib.parse.quote(cfg["api_key"]))
    body = json.dumps({"videoId": content_id, "context": {"client": client}}).encode("utf-8")
    raw = http_request(endpoint, headers, data=body)
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError as exc:
        raise ResolveError(502, "Réponse JSON invalide du endpoint lecteur") from exc


# ---------------------------------------------------------------- nettoyage / sélection

def strip_promo(node):
    if isinstance(node, dict):
        return {k: strip_promo(v) for k, v in node.items() if k not in PROMO_KEYS}
    if isinstance(node, list):
        return [strip_promo(v) for v in node]
    return node


def pick_direct(clean: dict) -> dict | None:
    streaming = clean.get("streamingData") or {}
    candidates = [f for f in streaming.get("formats") or [] if f.get("url")]
    if not candidates:
        return None
    candidates.sort(key=lambda f: f.get("height") or 0, reverse=True)
    best = candidates[0]
    return {
        "url": best["url"],
        "mimeType": best.get("mimeType"),
        "qualityLabel": best.get("qualityLabel"),
    }


def probe_stream(url: str, profile: dict) -> str | None:
    """Vérifie côté serveur que le flux direct est lisible ; renvoie la cause du refus, sinon None."""
    headers = dict(profile.get("headers", {}))
    headers["Range"] = "bytes=0-1"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return None if resp.status in (200, 206) else f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        return f"HTTP {exc.code}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return f"réseau : {exc}"


def diagnostics(clean: dict) -> dict:
    streaming = clean.get("streamingData") or {}
    playability = clean.get("playabilityStatus") or {}
    return {
        "playability": playability,
        "hasStreamingData": bool(streaming),
        "formatsCount": len(streaming.get("formats") or []),
        "adaptiveFormatsCount": len(streaming.get("adaptiveFormats") or []),
        "hlsManifestUrl": streaming.get("hlsManifestUrl"),
        "dashManifestUrl": streaming.get("dashManifestUrl"),
        "title": (clean.get("videoDetails") or {}).get("title"),
    }


def direct_meta(clean: dict) -> dict:
    d = clean.get("videoDetails") or {}
    thumbs = (d.get("thumbnail") or {}).get("thumbnails") or []
    return {
        "title": d.get("title"),
        "channel": d.get("author"),
        "views": int(d["viewCount"]) if str(d.get("viewCount", "")).isdigit() else None,
        "description": d.get("shortDescription"),
        "duration": int(d["lengthSeconds"]) if str(d.get("lengthSeconds", "")).isdigit() else None,
        "thumbnail": thumbs[-1].get("url") if thumbs else None,
    }


def fallback_meta(info: dict) -> dict:
    return {
        "title": info.get("title"),
        "channel": info.get("channel") or info.get("uploader"),
        "views": info.get("view_count"),
        "description": info.get("description"),
        "duration": info.get("duration"),
        "thumbnail": info.get("thumbnail"),
        "uploadDate": info.get("upload_date"),
    }


# ---------------------------------------------------------------- repli local

def run_fallback(page_url: str, extra_args: tuple | list = (), _retry: int = 2) -> dict:
    module = CONFIG["fallback_module"]
    if not module:
        raise ResolveError(501, "Aucun résolveur de repli configuré (--fallback-module / FALLBACK_MODULE)")
    cmd = [*module_cmd(module), "--dump-single-json", "--no-playlist", "--no-warnings",
           *extra_args, page_url]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              env=os.environ.copy(), timeout=CONFIG["fallback_timeout"], creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise ResolveError(504, "Délai dépassé pour le résolveur de repli")
    except OSError as exc:
        raise ResolveError(502, f"Lancement du résolveur de repli impossible : {exc}")
    if proc.returncode != 0:
        raise ResolveError(502, "Échec du résolveur de repli",
                           {"returncode": proc.returncode, "stderr": proc.stderr[-1500:]})
    try:
        info = json.loads(proc.stdout)
    except ValueError as exc:
        raise ResolveError(502, "Sortie JSON invalide du résolveur de repli") from exc

    formats = [f for f in info.get("formats") or [] if f.get("url") and str(f.get("protocol", "")).startswith("http")]
    has_v = lambda f: f.get("vcodec") not in (None, "none")
    has_a = lambda f: f.get("acodec") not in (None, "none")
    by_height = lambda f: (f.get("height") or 0, f.get("tbr") or 0)

    muxed = sorted((f for f in formats if has_v(f) and has_a(f)), key=by_height, reverse=True)
    if muxed:
        best = muxed[0]
        return {"mode": "single", "url": best["url"], "mimeType": f"video/{best.get('ext')}",
                "qualityLabel": f"{best['height']}p" if best.get("height") else None, **fallback_meta(info)}

    videos = [f for f in formats if has_v(f) and not has_a(f) and (f.get("height") or 0) <= MAX_HEIGHT]
    audios = [f for f in formats if has_a(f) and not has_v(f)]
    if not videos or not audios:
        raise ResolveError(422, "Le résolveur de repli n'a retourné aucun flux exploitable")
    # mp4 (codec avc1) + m4a : copie sans ré-encodage et lecture native
    # les URLs issues de certains clients sont refusées (403) : on les relègue en dernier
    ok = lambda f: "c=VISIONOS" not in f["url"] and "c%3DVISIONOS" not in f["url"]
    videos.sort(key=lambda f: (ok(f), str(f.get("vcodec", "")).startswith("avc1"), f.get("ext") == "mp4")
                + by_height(f), reverse=True)
    audios.sort(key=lambda f: (ok(f), f.get("ext") == "m4a", f.get("abr") or 0), reverse=True)
    video, audio = videos[0], audios[0]
    if not (ok(video) and ok(audio)) and _retry > 0:
        return run_fallback(page_url, extra_args, _retry - 1)

    headers = {**(video.get("http_headers") or info.get("http_headers") or {})}
    result = {"videoUrl": video["url"], "audioUrl": audio["url"], "mimeType": "video/mp4",
              "qualityLabel": f"{video['height']}p" if video.get("height") else None, **fallback_meta(info)}
    if find_ffmpeg():
        result["mode"] = "merged"
        result["url"] = register_merge(video["url"], audio["url"], headers, info.get("duration"), page_url,
                                       list(extra_args))
        result["duration"] = info.get("duration")
        result["mseType"] = f'video/mp4; codecs="{video.get("vcodec")}, {audio.get("acodec")}"'
    else:
        result["mode"] = "split"
        result["url"] = video["url"]
    return result


# ---------------------------------------------------------------- fusion locale

def find_ffmpeg() -> str | None:
    path = CONFIG.get("ffmpeg_path")
    if path and Path(path).exists():
        return path
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def register_merge(video_url: str, audio_url: str, headers: dict, duration: float | None = None,
                   page_url: str | None = None, extra_args: list | None = None) -> str:
    token = secrets.token_urlsafe(12)
    with MERGE_LOCK:
        if len(MERGE_JOBS) >= 50:
            MERGE_JOBS.pop(next(iter(MERGE_JOBS)))
        MERGE_JOBS[token] = {"video": video_url, "audio": audio_url, "headers": headers, "duration": duration,
                             "page": page_url, "extra": extra_args or []}
    return f"/api/media?token={token}"


def refresh_merge(job: dict) -> bool:
    """Les URLs de flux peuvent être refusées (403) : on relance le résolveur pour en obtenir de nouvelles."""
    if not job.get("page"):
        return False
    try:
        fresh = run_fallback(job["page"], job.get("extra") or [])
    except ResolveError:
        return False
    token = (fresh.get("url") or "").partition("token=")[2]
    with MERGE_LOCK:
        new = MERGE_JOBS.pop(token, None)
    if not new:
        return False
    job.update(video=new["video"], audio=new["audio"], headers=new["headers"])
    return True


def patch_duration(chunk: bytes, duration: float | None) -> bytes:
    """Un mp4 fragmenté n'annonce pas sa durée : on l'écrit dans les en-têtes mvhd, tkhd et mdhd."""
    if not duration:
        return chunk
    data = bytearray(chunk)

    def put(off: int, length: int, ticks: int) -> None:
        if off + length <= len(data) and 0 <= ticks < 1 << (8 * length):
            data[off:off + length] = ticks.to_bytes(length, "big")

    movie_ts = 0
    for box in (b"mvhd", b"mdhd", b"tkhd"):
        pos = data.find(box)
        while pos >= 0 and pos + 40 <= len(data):
            v1 = data[pos + 4] == 1
            if box == b"tkhd":
                put(pos + (32 if v1 else 24), 8 if v1 else 4, int(duration * movie_ts))
            else:
                ts_off = pos + (24 if v1 else 16)
                ts = int.from_bytes(data[ts_off:ts_off + 4], "big")
                if box == b"mvhd":
                    movie_ts = ts
                put(ts_off + 4, 8 if v1 else 4, int(duration * ts))
            pos = data.find(box, pos + 4)
    return bytes(data)


def stream_merge(handler, token: str, start: float = 0.0) -> None:
    job = MERGE_JOBS.get(token)
    ffmpeg = find_ffmpeg()
    if not job or not ffmpeg:
        handler._send_json(404, {"status": "error", "error": "Flux fusionné introuvable ou ffmpeg absent"})
        return
    hdr_of = lambda: "".join(f"{k}: {v}\r\n" for k, v in job["headers"].items())

    def launch() -> subprocess.Popen:
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error"]
        for src in (job["video"], job["audio"]):
            if start > 0:
                cmd += ["-ss", f"{start:.3f}"]
            cmd += ["-headers", hdr_of(), "-reconnect", "1", "-reconnect_streamed", "1", "-i", src]
        cmd += ["-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
                "-movflags", "frag_keyframe+empty_moov+default_base_moof", "-f", "mp4", "pipe:1"]
        return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=NO_WINDOW)

    proc = launch()
    try:
        first = proc.stdout.read(65536)
        # un 403 sporadique est fréquent : on retente d'abord les mêmes URLs, puis une fois avec des URLs rafraîchies
        for attempt in range(4):
            if first:
                break
            err = proc.stderr.read().decode("utf-8", errors="replace")[-800:]
            proc.wait()
            refresh = attempt == 2
            print(f"[fusion] échec ({'URLs rafraîchies' if refresh else 'même URLs'}) : {err.strip()[-120:]}", flush=True)
            if refresh and not refresh_merge(job):
                break
            time.sleep(1.0)
            proc = launch()
            first = proc.stdout.read(65536)
        if not first:
            err = proc.stderr.read().decode("utf-8", errors="replace")[-800:]
            handler._send_json(502, {"status": "error", "error": "Échec de la fusion locale", "stderr": err})
            return
        handler.send_response(200)
        handler.send_header("Content-Type", "video/mp4")
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        handler.wfile.write(patch_duration(first, job.get("duration")))
        while True:
            chunk = proc.stdout.read(65536)
            if not chunk:
                break
            handler.wfile.write(chunk)
    except (BrokenPipeError, ConnectionError):
        pass
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        proc.stdout.close()
        proc.stderr.close()


# ---------------------------------------------------------------- pipeline

def resolve_stream(params: dict) -> tuple[int, dict]:
    raw_input = (params.get("url") or params.get("videoId") or "").strip()
    if not raw_input:
        raise ResolveError(400, "Paramètre url ou videoId manquant")
    use_fallback = params.get("fallback", "1" if CONFIG["use_fallback"] else "0") != "0"
    raw_mode = params.get("raw") == "1"

    provider_name, profile = resolve_provider(params.get("provider") or params.get("domain"), raw_input)
    content_id = extract_content_id(raw_input, profile)
    page_url = profile["watch_url"].format(id=urllib.parse.quote(content_id))

    clean, diag, direct, direct_error, visitor = {}, {}, None, None, ""
    try:
        # la page de consultation est toujours chargée : elle révèle le jeton de visiteur transmis au repli
        cfg = fetch_page_config(profile, content_id)
        visitor = cfg["visitor"]
        clean = strip_promo(call_player_endpoint(profile, content_id, cfg))
        if raw_mode:
            return 200, {"provider": provider_name, "id": content_id, "raw": clean}
        status = (clean.get("playabilityStatus") or {}).get("status")
        diag = diagnostics(clean)
        if status in (None, "OK") and params.get("direct") != "0":
            direct = pick_direct(clean)
            if direct:
                refusal = probe_stream(direct["url"], profile)
                if refusal:
                    direct_error = {"error": f"Flux direct refusé ({refusal})"}
                    direct = None
    except ResolveError as exc:
        if raw_mode or not use_fallback:
            raise
        direct_error = {"error": str(exc), **exc.details}

    status = (clean.get("playabilityStatus") or {}).get("status")
    if direct:
        return 200, {"source": "direct", "provider": provider_name, "id": content_id,
                     "status": status, **direct, **direct_meta(clean)}

    if not use_fallback:
        raise ResolveError(422, "Aucun flux direct exploitable (statut bloqué, chiffré ou absent)",
                           {"provider": provider_name, "status": status, "direct": diag or direct_error})
    extra = [a.replace("{visitor}", visitor) for a in profile.get("fallback_args", [])] if visitor else []
    try:
        fb = run_fallback(page_url, extra)
    except ResolveError as exc:
        raise ResolveError(exc.status, f"Flux direct et repli en échec : {exc}",
                           {"provider": provider_name, "status": status,
                            "direct": diag or direct_error, "fallback": {"error": str(exc), **exc.details}})
    return 200, {"source": "fallback", "provider": provider_name, "id": content_id,
                 "status": status or "FALLBACK", **fb}


# ---------------------------------------------------------------- catalogue

def search_catalog(params: dict) -> tuple[int, dict]:
    query = (params.get("q") or "").strip()
    if not query:
        raise ResolveError(400, "Requête de recherche vide")
    name, prof = resolve_provider(params.get("provider") or params.get("domain"), None)
    try:
        limit = min(40, max(1, int(params.get("limit", "20"))))
    except ValueError:
        limit = 20
    kind = "playlist" if params.get("type") == "playlist" else "video"
    if kind == "playlist":
        template = prof.get("playlist_search_url")
        if not template:
            raise ResolveError(501, "Recherche de playlists non disponible pour ce provider (playlist_search_url)")
        target = template.replace("{query}", urllib.parse.quote_plus(query))
        extra = ["--playlist-end", str(limit)]
    else:
        prefix = prof.get("search_prefix")
        if not prefix:
            raise ResolveError(501, "Recherche non disponible pour ce provider (search_prefix)")
        target, extra = f"{prefix}{limit}:{query}", []
    info = run_catalog_cmd(target, extra)
    results = []
    for e in info.get("entries") or []:
        if not e or not e.get("id"):
            continue
        is_list = "list=" in str(e.get("url") or "") or e.get("_type") == "playlist" or str(e["id"]).startswith("PL")
        if kind == "playlist" and not is_list:
            continue
        if kind == "video" and len(str(e["id"])) != 11:  # écarte chaînes et listes
            continue
        results.append(catalog_entry(e))
    return 200, {"provider": name, "query": query, "type": kind, "results": results}


def catalog_entry(e: dict) -> dict:
    thumbs = e.get("thumbnails") or []
    return {
        "id": e["id"], "title": e.get("title"), "channel": e.get("channel") or e.get("uploader"),
        "views": e.get("view_count"), "duration": e.get("duration"), "count": e.get("playlist_count"),
        "thumbnail": e.get("thumbnail") or (thumbs[-1].get("url") if thumbs else None),
        "url": e.get("url") or e.get("webpage_url"),
    }


def list_playlist(params: dict) -> tuple[int, dict]:
    raw = (params.get("list") or params.get("url") or "").strip()
    if not raw:
        raise ResolveError(400, "Playlist manquante (paramètre list)")
    name, prof = resolve_provider(params.get("provider") or params.get("domain"),
                                  raw if raw.lower().startswith("http") else None)
    list_id = raw
    if raw.lower().startswith("http"):
        found = urllib.parse.parse_qs(urllib.parse.urlparse(raw).query).get("list")
        if not found:
            raise ResolveError(400, "Aucun identifiant de playlist dans l'URL")
        list_id = found[0]
    template = prof.get("playlist_url")
    if not template:
        raise ResolveError(501, "Playlists non disponibles pour ce provider (playlist_url)")
    info = run_catalog_cmd(template.replace("{id}", urllib.parse.quote(list_id)), [])
    items = [catalog_entry(e) for e in info.get("entries") or [] if e and e.get("id") and len(str(e["id"])) == 11]
    if not items:
        raise ResolveError(404, "Playlist vide ou inaccessible")
    return 200, {"provider": name, "id": list_id, "title": info.get("title"),
                 "channel": info.get("channel") or info.get("uploader"), "results": items}


def run_catalog_cmd(target: str, extra: list) -> dict:
    module = CONFIG["fallback_module"]
    if not module:
        raise ResolveError(501, "Aucun résolveur de repli configuré (--fallback-module / FALLBACK_MODULE)")
    cmd = [*module_cmd(module), "--flat-playlist", "--dump-single-json", "--no-warnings", *extra, target]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              env=os.environ.copy(), timeout=CONFIG["fallback_timeout"], creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise ResolveError(504, "Délai dépassé pour la recherche")
    except OSError as exc:
        raise ResolveError(502, f"Lancement de la recherche impossible : {exc}")
    if proc.returncode != 0:
        raise ResolveError(502, "Échec de la recherche", {"returncode": proc.returncode, "stderr": proc.stderr[-1500:]})
    try:
        info = json.loads(proc.stdout)
    except ValueError as exc:
        raise ResolveError(502, "Sortie JSON invalide de la recherche") from exc
    return info


# ---------------------------------------------------------------- enregistrements

SAVE_JOBS: dict = {}
SAVE_LOCK = threading.Lock()
SAVE_FORMATS = {
    "video": ["-f", f"bv*[height<={MAX_HEIGHT}][ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*[height<={MAX_HEIGHT}]+ba/b",
              "--merge-output-format", "mp4", "--embed-metadata", "--embed-thumbnail", "--convert-thumbnails", "jpg"],
    # MP3 CBR 256 kb/s à 44,1 kHz : le format le mieux lu par les autoradios et systèmes embarqués ;
    # la vignette est récupérée à côté puis intégrée par tag_audio
    "audio": ["-f", "ba", "-x", "--audio-format", "mp3", "--audio-quality", "256K",
              "--postprocessor-args", "ExtractAudio:-ar 44100", "--write-thumbnail"],
}
META_FIELDS = "id,title,track,artist,artists,creator,uploader,channel,album,release_year,release_date,upload_date,duration"
COVER_SIZE = 500
COVER_EXTS = (".jpg", ".jpeg", ".webp", ".png")
VARIOUS_ARTISTS = "Artistes divers"
NOISE_RE = re.compile(r"\s*[(\[][^)\]]*\b(official|officiel+e?|video|vidéo|clip|lyrics?|paroles|audio|visuali[sz]er"
                      r"|hd|hq|4k|mv|remaster(ed)?)\b[^)\]]*[)\]]", re.I)
TRACK_PREFIX_RE = re.compile(r"^\d{2,3} - ")
PROGRESS_RE = re.compile(r"^@@P\s+([\d.]+)%")


def save_public(job: dict) -> dict:
    return {k: job.get(k) for k in ("id", "kind", "title", "status", "progress", "file", "error", "entry",
                                    "total", "done", "failed")}


def safe_name(text: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", text or "").strip(" .")
    return name[:100] or "playlist"


def track_info(meta: dict) -> dict:
    """Titre / artiste / album / année exploitables, d'après les métadonnées du catalogue."""
    raw_title = (meta.get("title") or "").strip()
    artists = meta.get("artists") if isinstance(meta.get("artists"), list) else None
    artist = ", ".join(artists) if artists else meta.get("artist") or meta.get("creator")
    title = meta.get("track")
    if not artist or not title:
        clean = NOISE_RE.sub("", raw_title).strip()
        m = re.match(r"^(.+?)\s+[-–—]\s+(.+)$", clean)
        if m and not artist:
            artist, clean = m.group(1).strip(), m.group(2).strip()
        title = title or clean or raw_title
    if not artist:
        artist = re.sub(r"\s*-\s*Topic$", "", meta.get("uploader") or meta.get("channel") or "").strip()
    year = str(meta.get("release_year") or (meta.get("release_date") or meta.get("upload_date") or "")[:4])
    return {"title": title or raw_title, "artist": artist or "", "album": meta.get("album") or "",
            "year": year if year.isdigit() else "", "duration": meta.get("duration")}


def make_cover(base: Path) -> bytes | None:
    """Vignette voisine -> JPEG carré baseline (lisible par tous les lecteurs), fichier source supprimé."""
    from PIL import Image
    data = None
    for ext in COVER_EXTS:
        src = base.with_suffix(ext)
        if not src.is_file():
            continue
        if data is None:
            try:
                with Image.open(src) as img:
                    img = img.convert("RGB")
                    side = min(img.size)
                    left, top = (img.width - side) // 2, (img.height - side) // 2
                    img = img.crop((left, top, left + side, top + side)).resize((COVER_SIZE, COVER_SIZE),
                                                                                Image.LANCZOS)
                    out = io.BytesIO()
                    img.save(out, "JPEG", quality=90, optimize=True, progressive=False)
                    data = out.getvalue()
            except OSError:
                pass
        try:
            src.unlink()
        except OSError:
            pass
    return data


def tag_audio(path: Path, info: dict, cover: bytes | None = None, album: str | None = None,
              album_artist: str | None = None, track: tuple | None = None, compilation: bool = False) -> None:
    """Tags ID3v2.3 (+ v1) : la version comprise par les autoradios, pochette en JPEG intégrée."""
    from mutagen.id3 import APIC, ID3, ID3NoHeaderError, TALB, TCMP, TDRC, TIT2, TPE1, TPE2, TRCK
    try:
        tags = ID3(path)
    except ID3NoHeaderError:
        tags = ID3()
    if info:
        for frame_id in ("TIT2", "TPE1", "TDRC", "TYER"):
            tags.delall(frame_id)
        tags.add(TIT2(encoding=3, text=info["title"]))
        if info["artist"]:
            tags.add(TPE1(encoding=3, text=info["artist"]))
        if info["year"]:
            tags.add(TDRC(encoding=3, text=info["year"]))
    album = album or (info and (info["album"] or info["title"]))
    if album:
        tags.delall("TALB")
        tags.add(TALB(encoding=3, text=album))
    album_artist = album_artist or (info and info["artist"])
    if album_artist:
        tags.delall("TPE2")
        tags.add(TPE2(encoding=3, text=album_artist))
    if track:
        tags.delall("TRCK")
        tags.add(TRCK(encoding=3, text=f"{track[0]}/{track[1]}"))
    tags.delall("TCMP")
    if compilation:
        tags.add(TCMP(encoding=3, text="1"))
    if cover:
        tags.delall("APIC")
        tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=cover))
    tags.save(path, v1=2, v2_version=3)


def read_tags(path: Path) -> dict:
    from mutagen.mp3 import MP3
    try:
        audio = MP3(path)
    except Exception:
        return {}
    tags = audio.tags or {}
    text = lambda k: str(tags[k].text[0]) if k in tags and tags[k].text else ""
    return {"title": text("TIT2") or path.stem, "artist": text("TPE1"), "duration": int(audio.info.length),
            "cover": tags.getall("APIC")[0].data if hasattr(tags, "getall") and tags.getall("APIC") else None}


def find_track(out_dir: Path, vid: str) -> Path | None:
    tag = f"[{vid}].mp3"
    return next((f for f in out_dir.iterdir() if f.name.endswith(tag)), None) if out_dir.is_dir() else None


def finalize_list(out_dir: Path, ids: list, album: str) -> None:
    """Numérote les titres dans l'ordre de la playlist (nom + tag), album commun, folder.jpg et .m3u."""
    files = [f for f in (find_track(out_dir, i) for i in ids) if f]
    if not files:
        return
    infos = [read_tags(f) for f in files]
    artists = {i.get("artist") for i in infos}
    album_artist = next(iter(artists)) if len(artists) == 1 and "" not in artists else VARIOUS_ARTISTS
    lines = ["#EXTM3U", f"#PLAYLIST:{album}"]
    width = max(2, len(str(len(files))))
    for n, (f, info) in enumerate(zip(files, infos), 1):
        tag_audio(f, {}, album=album, album_artist=album_artist, track=(n, len(files)),
                  compilation=album_artist == VARIOUS_ARTISTS)
        name = f"{n:0{width}d} - " + TRACK_PREFIX_RE.sub("", f.name)
        if name != f.name:
            try:
                f = f.rename(f.with_name(name))
            except OSError:
                pass
        lines += [f"#EXTINF:{info.get('duration', -1)},{info.get('artist', '')} - {info.get('title', f.stem)}",
                  f.name]
    cover = next((i["cover"] for i in infos if i.get("cover")), None)
    if cover:
        (out_dir / "folder.jpg").write_bytes(cover)
    (out_dir / f"{safe_name(album)}.m3u").write_text("\n".join(lines) + "\n", encoding="utf-8")


def launch_save(kind: str, profile: dict, ids: list, title: str, entry: str, out_dir: Path,
                playlist: list | None = None) -> dict:
    module = CONFIG["fallback_module"]
    if not module:
        raise ResolveError(501, "Aucun résolveur de repli configuré (--fallback-module / FALLBACK_MODULE)")
    with SAVE_LOCK:
        for job in SAVE_JOBS.values():
            if job["entry"] == entry and job["kind"] == kind and job["status"] == "running":
                return save_public(job)
        # titres d'une playlist déjà présents dans le dossier : pas retéléchargés
        pending = [i for i in ids if not find_track(out_dir, i)] if playlist else ids
        job = {"id": secrets.token_urlsafe(8), "kind": kind, "entry": entry, "status": "running", "title": title,
               "progress": 0.0, "file": None, "error": None, "proc": None, "total": len(ids),
               "done": len(ids) - len(pending), "failed": 0}
        SAVE_JOBS[job["id"]] = job
    cmd = [*module_cmd(module), "--no-playlist", "--no-warnings", "--newline", "--progress", "--no-simulate",
           "--windows-filenames", "-P", str(out_dir), "-o", "%(title).150B [%(id)s].%(ext)s",
           "--progress-template", "download:@@P %(progress._percent_str)s",
           "--print", f"after_move:@@M %(.{{{META_FIELDS}}})j",
           "--print", "after_move:@@F %(filepath)s", *SAVE_FORMATS[kind]]
    if len(pending) > 1:
        cmd.append("--ignore-errors")  # un titre indisponible n'interrompt pas la liste
    ffmpeg = find_ffmpeg()
    if ffmpeg:
        cmd += ["--ffmpeg-location", ffmpeg]
    cmd += [profile["watch_url"].format(id=urllib.parse.quote(i)) for i in pending]
    threading.Thread(target=run_save, args=(job, cmd if pending else None, out_dir, pending, playlist),
                     daemon=True).start()
    return save_public(job)


def start_save(params: dict) -> dict:
    kind = params.get("kind")
    if kind not in SAVE_FORMATS:
        raise ResolveError(400, "Type d'enregistrement inconnu (video ou audio)")
    raw = (params.get("url") or params.get("videoId") or "").strip()
    if not raw:
        raise ResolveError(400, "Paramètre url ou videoId manquant")
    _, profile = resolve_provider(params.get("provider") or params.get("domain"), raw)
    content_id = extract_content_id(raw, profile)
    return launch_save(kind, profile, [content_id], params.get("title") or content_id, content_id,
                       Path(CONFIG["recordings_dir"]) / kind)


def start_save_list(body: dict) -> dict:
    """Playlist entière : un fichier audio par titre, dans audio\\<nom de la playlist>."""
    raw_ids = body.get("ids") if isinstance(body, dict) else None
    if not isinstance(raw_ids, list) or not raw_ids:
        raise ResolveError(400, "Liste de titres vide")
    _, profile = resolve_provider(body.get("provider"), None)
    ids = list(dict.fromkeys(extract_content_id(str(i), profile) for i in raw_ids))
    title = str(body.get("title") or "Playlist")
    folder = safe_name(title)
    return launch_save("audio", profile, ids, title, "list:" + folder,
                       Path(CONFIG["recordings_dir"]) / "audio" / folder, playlist=ids)


def run_save(job: dict, cmd: list | None, out_dir: Path, ids: list, playlist: list | None = None) -> None:
    # plusieurs pistes (image puis son) par titre et plusieurs titres : la progression est répartie
    tracks = 2 if job["kind"] == "video" else 1
    total = max(1, job["total"])
    part, last, tail, meta = 0, 0.0, [], {}
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        returncode = 0
        if cmd:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                    encoding="utf-8", errors="replace", env=os.environ.copy(),
                                    creationflags=NO_WINDOW)
            job["proc"] = proc
            for line in proc.stdout:
                line = line.strip()
                m = PROGRESS_RE.match(line)
                if m:
                    pct = float(m.group(1))
                    if pct < last - 50:
                        part = min(part + 1, tracks - 1)
                    last = pct
                    item = (part * 100 + pct) / tracks
                    job["progress"] = round(min(99.0, (job["done"] + job["failed"]) * 100 / total + item / total), 1)
                elif line.startswith("@@M "):
                    try:
                        meta = json.loads(line[4:])
                    except ValueError:
                        meta = {}
                elif line.startswith("@@F "):
                    path = Path(line[4:])
                    job["file"] = str(path)
                    if job["kind"] == "audio" and path.suffix.lower() == ".mp3" and path.is_file():
                        try:
                            tag_audio(path, track_info(meta), make_cover(path),
                                      album=job["title"] if playlist else None)
                        except Exception as exc:
                            print(f"[enregistrement] tags non écrits ({path.name}) : {exc}", flush=True)
                    job["done"] += 1
                    part, last, meta = 0, 0.0, {}
                elif line:
                    line = re.sub(r"^(ERROR|WARNING): \[[\w:]+\] ", r"\1: ", line)
                    if line.startswith("ERROR:"):
                        job["failed"] += 1
                        part, last = 0, 0.0
                    tail = (tail + [line])[-20:]
            proc.wait()
            returncode = proc.returncode
        if job["status"] == "cancelled":
            # fichiers intermédiaires abandonnés (pistes séparées, .part, son avant conversion, vignettes)
            tags = [f"[{i}]" for i in ids]
            temp = ((".part", ".ytdl", ".webm", ".m4a", ".opus", ".temp", *COVER_EXTS) if job["kind"] == "audio"
                    else (".part", ".ytdl", *COVER_EXTS))
            for _ in range(5):
                left = [f for f in out_dir.iterdir() if any(t in f.name for t in tags)
                        and (f.suffix in temp or re.search(r"\.f\d+\.\w+", f.name))]
                for f in left:
                    try:
                        f.unlink()
                    except OSError:
                        pass
                if not any(f.exists() for f in left):
                    break
                time.sleep(0.5)
            return
        if job["done"] and (returncode == 0 or total > 1):
            if playlist:
                job["file"] = str(out_dir)
                try:
                    finalize_list(out_dir, playlist, job["title"])
                except Exception as exc:
                    print(f"[enregistrement] finalisation de la playlist : {exc}", flush=True)
            if job["failed"]:
                errors = "\n".join(l for l in tail if l.startswith("ERROR:"))
                job["error"] = f"{job['failed']} titre(s) indisponible(s)\n{errors[-1500:]}"
            job.update(status="done", progress=100.0)
            print(f"[enregistrement] {job['kind']} terminé : {job['file']}", flush=True)
        else:
            job.update(status="error", error="\n".join(tail[-6:]) or f"code {returncode}")
    except OSError as exc:
        job.update(status="error", error=f"Lancement impossible : {exc}")
    finally:
        job["proc"] = None


def cancel_save(job_id: str) -> dict:
    job = SAVE_JOBS.get(job_id)
    if not job:
        raise ResolveError(404, "Enregistrement introuvable")
    proc = job.get("proc")
    if job["status"] == "running":
        job["status"] = "cancelled"
        if proc and proc.poll() is None:
            proc.kill()
    return save_public(job)


def open_recordings(kind: str | None, job_id: str | None = None) -> None:
    root = Path(CONFIG["recordings_dir"])
    path = root
    job = SAVE_JOBS.get(job_id or "")
    if job and job.get("file"):
        target = Path(job["file"])
        target = target if target.is_dir() else target.parent
        if target.is_dir() and target.resolve().is_relative_to(root.resolve()):
            path = target
    elif kind in SAVE_FORMATS and (root / kind).is_dir():
        path = root / kind
    path.mkdir(parents=True, exist_ok=True)
    if hasattr(os, "startfile"):
        os.startfile(str(path))
    else:
        subprocess.Popen(["xdg-open", str(path)])


# ---------------------------------------------------------------- bibliothèque locale (fichiers enregistrés)

LIBRARY_EXTS = {"audio": {".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".opus": "audio/ogg", ".ogg": "audio/ogg",
                          ".flac": "audio/flac", ".wav": "audio/wav"},
                "video": {".mp4": "video/mp4", ".webm": "video/webm", ".mkv": "video/x-matroska",
                          ".mov": "video/quicktime"}}
ID_TAG_RE = re.compile(r"\s*\[([\w-]{6,})\]$")
SIDE_COVER_EXTS = (".jpg", ".jpeg", ".png", ".webp")
REMOTE_COVERS: dict[str, bytes | None] = {}


def library_root(kind: str | None) -> Path:
    if kind not in LIBRARY_EXTS:
        raise ResolveError(400, "Type de bibliothèque inconnu (audio ou video)")
    return Path(CONFIG["recordings_dir"]) / kind


def library_path(kind: str | None, rel: str | None) -> Path:
    """Chemin d'un fichier de la bibliothèque, refusé s'il sort du dossier des enregistrements."""
    root = library_root(kind).resolve()
    path = (root / (rel or "")).resolve()
    if not rel or not path.is_relative_to(root) or not path.is_file() or path.suffix.lower() not in LIBRARY_EXTS[kind]:
        raise ResolveError(404, "Fichier introuvable dans les enregistrements")
    return path


def media_tags(path: Path) -> dict:
    """Titre / artiste / album / piste / durée / pochette d'un fichier audio ou vidéo (sans échec bloquant)."""
    import mutagen
    try:
        media = mutagen.File(path)
    except Exception:
        media = None
    info = {"title": "", "artist": "", "album": "", "track": 0, "duration": 0, "cover": None}
    if media is None:
        return info
    info["duration"] = int(getattr(media.info, "length", 0) or 0)
    tags = media.tags
    if not tags:
        return info
    first = lambda *keys: next((str(v[0] if isinstance(v, list) else getattr(v, "text", [v])[0])
                               for k in keys if (v := tags.get(k)) is not None), "")
    info["title"] = first("TIT2", "\xa9nam", "title")
    info["artist"] = first("TPE1", "\xa9ART", "artist")
    info["album"] = first("TALB", "\xa9alb", "album")
    track = first("TRCK", "tracknumber")
    if not track and tags.get("trkn"):
        track = str(tags["trkn"][0][0])
    info["track"] = int(track.split("/")[0]) if track.split("/")[0].isdigit() else 0
    if hasattr(tags, "getall") and tags.getall("APIC"):
        info["cover"] = tags.getall("APIC")[0].data
    elif tags.get("covr"):
        info["cover"] = bytes(tags["covr"][0])
    return info


def list_library(params: dict) -> tuple[int, dict]:
    kind = params.get("kind")
    root = library_root(kind)
    items = []
    if root.is_dir():
        for f in root.rglob("*"):
            if not f.is_file() or f.suffix.lower() not in LIBRARY_EXTS[kind]:
                continue
            rel = f.relative_to(root)
            tags = media_tags(f)
            items.append({"path": rel.as_posix(), "folder": rel.parent.as_posix() if rel.parent != Path(".") else "",
                          "title": tags["title"] or ID_TAG_RE.sub("", TRACK_PREFIX_RE.sub("", f.stem)),
                          "artist": tags["artist"], "album": tags["album"], "track": tags["track"],
                          "duration": tags["duration"], "size": f.stat().st_size, "mtime": int(f.stat().st_mtime),
                          "cover": bool(tags["cover"] or side_cover(f) or ID_TAG_RE.search(f.stem))})
    # dossiers (playlists) dans l'ordre alphabétique, titres dans l'ordre des fichiers (numérotés)
    items.sort(key=lambda i: (i["folder"] != "", i["folder"].lower(), i["path"].lower()))
    return 200, {"kind": kind, "dir": str(root), "items": items}


def side_cover(path: Path) -> Path | None:
    """Image posée à côté du fichier (même nom), sinon pochette du dossier."""
    for ext in SIDE_COVER_EXTS:
        if (img := path.with_suffix(ext)).is_file():
            return img
    folder = path.parent / "folder.jpg"
    return folder if folder.is_file() else None


def remote_cover(content_id: str) -> bytes | None:
    """Vignette du catalogue retrouvée grâce à l'identifiant inscrit dans le nom du fichier (mise en cache)."""
    if content_id not in REMOTE_COVERS:
        prof = CONFIG["providers"][CONFIG["default"]]
        template = prof.get("thumbnail_url")
        data = None
        if template:
            try:
                data = http_request(template.format(id=content_id), prof.get("headers", {}), timeout=8)
            except ResolveError:
                return None  # hors ligne : nouvel essai au prochain affichage
        REMOTE_COVERS[content_id] = data
    return REMOTE_COVERS[content_id]


def library_cover(params: dict) -> bytes:
    path = library_path(params.get("kind"), params.get("path"))
    cover = media_tags(path)["cover"]
    if not cover and (img := side_cover(path)):
        cover = img.read_bytes()
    if not cover and (m := ID_TAG_RE.search(path.stem)):
        cover = remote_cover(m.group(1))
    if not cover:
        raise ResolveError(404, "Pas de pochette")
    return cover


def delete_library(params: dict) -> dict:
    kind = params.get("kind")
    path = library_path(kind, params.get("path"))
    path.unlink()
    for ext in SIDE_COVER_EXTS:
        path.with_suffix(ext).unlink(missing_ok=True)
    folder, root = path.parent, library_root(kind).resolve()
    # playlist vidée : le dossier et ses fichiers annexes (folder.jpg, .m3u) disparaissent aussi
    if folder != root and not any(f.suffix.lower() in LIBRARY_EXTS[kind] for f in folder.iterdir()):
        for f in folder.iterdir():
            if f.is_file() and f.suffix.lower() in (".jpg", ".m3u", ".m3u8"):
                f.unlink()
        try:
            folder.rmdir()
        except OSError:
            pass
    return {"ok": True}


def send_file(handler: BaseHTTPRequestHandler, path: Path, mime: str) -> None:
    """Envoi d'un fichier avec prise en charge des requêtes partielles (déplacement dans la lecture)."""
    size = path.stat().st_size
    start, end = 0, size - 1
    m = re.match(r"bytes=(\d*)-(\d*)$", handler.headers.get("Range") or "")
    if m and (m.group(1) or m.group(2)):
        if m.group(1):
            start = int(m.group(1))
            end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
        else:
            start = max(0, size - int(m.group(2)))
        if start > end:
            handler.send_response(416)
            handler.send_header("Content-Range", f"bytes */{size}")
            handler.end_headers()
            return
        handler.send_response(206)
        handler.send_header("Content-Range", f"bytes {start}-{end}/{size}")
    else:
        handler.send_response(200)
    handler.send_header("Content-Type", mime)
    handler.send_header("Accept-Ranges", "bytes")
    handler.send_header("Content-Length", str(end - start + 1))
    handler.end_headers()
    try:
        with path.open("rb") as f:
            f.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = f.read(min(256 * 1024, left))
                if not chunk:
                    break
                handler.wfile.write(chunk)
                left -= len(chunk)
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
        pass


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        params = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}

        if parsed.path.startswith("/api/store/") and parsed.path.removeprefix("/api/store/") in STORE_NAMES:
            self._send_json(200, store_read(parsed.path.removeprefix("/api/store/")))
            return

        if parsed.path == "/api/providers":
            self._send_json(200, {"default": CONFIG["default"], "providers": [
                {"name": n, "hosts": p.get("hosts", [])} for n, p in CONFIG["providers"].items()]})
            return

        if parsed.path == "/api/save":
            with SAVE_LOCK:
                jobs = [save_public(j) for j in SAVE_JOBS.values() if not params.get("id") or j["id"] == params["id"]]
            self._send_json(200, {"jobs": jobs, "dir": CONFIG["recordings_dir"]})
            return

        handlers = {"/api/stream": resolve_stream, "/api/search": search_catalog, "/api/playlist": list_playlist,
                    "/api/library": list_library}
        if parsed.path in handlers:
            try:
                code, payload = handlers[parsed.path](params)
            except ResolveError as exc:
                code, payload = exc.status, {"status": "error", "error": str(exc), **exc.details}
            except Exception as exc:
                code, payload = 500, {"status": "error", "error": f"Erreur interne : {exc}"}
            self._send_json(code, payload)
            return

        if parsed.path in ("/api/library/file", "/api/library/cover"):
            try:
                if parsed.path.endswith("file"):
                    path = library_path(params.get("kind"), params.get("path"))
                    send_file(self, path, LIBRARY_EXTS[params["kind"]][path.suffix.lower()])
                    return
                cover = library_cover(params)
            except ResolveError as exc:
                self._send_json(exc.status, {"status": "error", "error": str(exc)})
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/png" if cover[:4] == b"\x89PNG" else "image/jpeg")
            self.send_header("Content-Length", str(len(cover)))
            self.send_header("Cache-Control", "max-age=3600")
            self.end_headers()
            self.wfile.write(cover)
            return

        if parsed.path == "/api/media":
            try:
                start = max(0.0, float(params.get("start", "0")))
            except ValueError:
                start = 0.0
            stream_merge(self, params.get("token", ""), start)
            return

        if parsed.path in HTML_ROUTES and HTML_FILE.exists():
            content = HTML_FILE.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return

        self.send_error(404, "Ressource introuvable")

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        params = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
        actions = {"/api/save": lambda: start_save(params),
                   "/api/save/playlist": lambda: start_save_list(self._read_json()),
                   "/api/save/cancel": lambda: cancel_save(params.get("id", "")),
                   "/api/library/delete": lambda: delete_library(params),
                   "/api/recordings/open": lambda: open_recordings(params.get("kind"), params.get("id")) or {"ok": True}}
        if parsed.path in actions:
            try:
                self._send_json(200, actions[parsed.path]())
            except ResolveError as exc:
                self._send_json(exc.status, {"status": "error", "error": str(exc), **exc.details})
            except Exception as exc:
                self._send_json(500, {"status": "error", "error": f"Erreur interne : {exc}"})
            return
        name = parsed.path.removeprefix("/api/store/") if parsed.path.startswith("/api/store/") else None
        if name not in STORE_NAMES:
            self.send_error(404, "Ressource introuvable")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send_json(400, {"status": "error", "error": "JSON invalide"})
            return
        try:
            store_write(name, data)
        except OSError as exc:
            self._send_json(500, {"status": "error", "error": f"Écriture impossible : {exc}"})
            return
        self._send_json(200, {"ok": True})

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ResolveError(400, "JSON invalide")

    def _send_json(self, code: int, obj: dict):
        body = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        print(f"{self.address_string()} [{self.log_date_time_string()}] {format % args}")


def load_settings(path: Path) -> dict:
    """Lit la section [server] du fichier ini (valeurs vides ignorées)."""
    parser = configparser.ConfigParser()
    if path.exists():
        parser.read(path, encoding="utf-8")
    return {k: v.strip() for k, v in parser["server"].items() if v.strip()} if parser.has_section("server") else {}


def main() -> None:
    if FROZEN and len(sys.argv) > 2 and sys.argv[1] == "--run-module":
        run_module_entry(sys.argv[2], sys.argv[3:])
        return
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--settings", default=os.environ.get("SETTINGS_FILE") or str(APP_DIR / "settings.ini"))
    known, _ = pre.parse_known_args()
    ini = load_settings(Path(known.settings))

    # priorité : ligne de commande > variable d'environnement > fichier ini > profils JSON
    def pick(env: str, key: str, default=None):
        return os.environ.get(env) or ini.get(key) or default

    ap = argparse.ArgumentParser(description="Lecteur local de flux", parents=[pre])
    ap.add_argument("--config", default=pick("PROVIDERS_FILE", "providers_file"), help="fichier JSON de profils")
    ap.add_argument("--provider", default=pick("PROVIDER", "provider"), help="profil actif par défaut")
    ap.add_argument("--fallback-module", default=pick("FALLBACK_MODULE", "fallback_module"), help="module CLI de repli")
    ap.add_argument("--ffmpeg-path", default=pick("FFMPEG_PATH", "ffmpeg_path"), help="binaire ffmpeg local (sinon imageio_ffmpeg)")
    ap.add_argument("--host", default=pick("HOST", "host", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(pick("PORT", "port", "8765" if FROZEN else "8000")))
    ap.add_argument("--fallback", default=pick("FALLBACK", "fallback", "1"), help="repli local activé (1) ou non (0)")
    ap.add_argument("--recordings-dir", default=pick("RECORDINGS_DIR", "recordings_dir", "enregistrements"),
                    help="dossier des vidéos enregistrées (relatif à l'exécutable)")
    ap.add_argument("--data-dir", default=pick("DATA_DIR", "data_dir"), help="dossier des données (historique, playlists…)")
    ap.add_argument("--window", action="store_true", default=FROZEN,
                    help="ouvre l'interface dans une fenêtre dédiée (actif dans l'exécutable)")
    args = ap.parse_args()

    cfg_path = Path(args.config) if args.config else next(
        (p for p in (APP_DIR / "providers.json", BASE_DIR / "providers.json", BASE_DIR / "providers.example.json")
         if p.exists()), None)
    if cfg_path and not cfg_path.is_absolute():
        cfg_path = APP_DIR / cfg_path
    if not cfg_path or not cfg_path.exists():
        raise SystemExit("Fichier de profils introuvable (providers.json)")
    load_config(cfg_path)
    if args.provider:
        found = find_provider(args.provider)
        if not found:
            raise SystemExit(f"Provider inconnu : {args.provider}")
        CONFIG["default"] = found[0]
    CONFIG["fallback_module"] = args.fallback_module or CONFIG["fallback_module"]
    CONFIG["ffmpeg_path"] = args.ffmpeg_path
    CONFIG["use_fallback"] = str(args.fallback).strip().lower() not in ("0", "false", "non", "no", "off")
    data_dir = Path(args.data_dir) if args.data_dir else APP_DIR / "data"
    CONFIG["data_dir"] = str(data_dir if data_dir.is_absolute() else APP_DIR / data_dir)
    rec_dir = Path(args.recordings_dir)
    CONFIG["recordings_dir"] = str(rec_dir if rec_dir.is_absolute() else APP_DIR / rec_dir)
    try:
        Path(CONFIG["recordings_dir"]).mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    for name, default in STORE_NAMES.items():  # fichiers de données créés dès le premier lancement
        if not store_path(name).exists():
            try:
                store_write(name, default)
            except OSError:
                pass

    try:
        server = ThreadingHTTPServer((args.host, args.port), Handler)
    except OSError:
        if not FROZEN:
            raise
        server = ThreadingHTTPServer((args.host, 0), Handler)  # port occupé : un port libre est choisi
    port = server.server_address[1]
    url = f"http://{args.host}:{port}/"
    print(f"Serveur actif sur {url} (provider par défaut : {CONFIG['default']})")
    if args.window:
        # fenêtre dédiée : sa fermeture arrête le serveur
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            import webview
            webview.create_window("LYT-Premium", url, width=1280, height=800, min_size=(800, 500))
            webview.start()
        except Exception as exc:
            print(f"Fenêtre indisponible ({exc}), ouverture dans le navigateur.")
            import webbrowser
            webbrowser.open(url)
            threading.Event().wait()
        os._exit(0)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nArrêt du serveur.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
