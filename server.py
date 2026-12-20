import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
HTML_FILE = BASE_DIR / "player.html"
HTML_ROUTES = ("/", "/index.html", "/player.html")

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
BLOCKED_STATUSES = {"LOGIN_REQUIRED", "UNPLAYABLE", "ERROR", "CONTENT_CHECK_REQUIRED", "AGE_CHECK_REQUIRED"}
ID_RE = re.compile(r"^[\w-]{6,64}$")

CONFIG = {"providers": {}, "default": None, "fallback_module": None, "fallback_timeout": 60}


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
    CONFIG["default"] = data.get("default") or next(iter(providers))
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


# ---------------------------------------------------------------- repli local

def run_fallback(page_url: str) -> dict:
    module = CONFIG["fallback_module"]
    if not module:
        raise ResolveError(501, "Aucun résolveur de repli configuré (--fallback-module / FALLBACK_MODULE)")
    cmd = [sys.executable, "-m", module, "--dump-single-json", "--no-playlist", "--no-warnings",
           "-f", "best[ext=mp4]/best", page_url]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=os.environ.copy())
    try:
        out, err = proc.communicate(timeout=CONFIG["fallback_timeout"])
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise ResolveError(504, "Délai dépassé pour le résolveur de repli")
    if proc.returncode != 0:
        raise ResolveError(502, "Échec du résolveur de repli",
                           {"returncode": proc.returncode, "stderr": err.decode("utf-8", errors="replace")[-1500:]})
    try:
        info = json.loads(out.decode("utf-8"))
    except ValueError as exc:
        raise ResolveError(502, "Sortie JSON invalide du résolveur de repli") from exc

    url = info.get("url")
    ext = info.get("ext")
    if not url:
        muxed = [f for f in info.get("formats") or []
                 if f.get("url") and f.get("vcodec") not in (None, "none") and f.get("acodec") not in (None, "none")
                 and f.get("protocol", "").startswith("http")]
        muxed.sort(key=lambda f: f.get("height") or 0, reverse=True)
        if not muxed:
            raise ResolveError(422, "Le résolveur de repli n'a retourné aucun flux direct")
        url, ext, info = muxed[0]["url"], muxed[0].get("ext"), {**info, **muxed[0]}
    return {
        "url": url,
        "mimeType": f"video/{ext}" if ext else None,
        "qualityLabel": f"{info['height']}p" if info.get("height") else info.get("format_note"),
        "title": info.get("title"),
    }


# ---------------------------------------------------------------- pipeline

def resolve_stream(params: dict) -> tuple[int, dict]:
    raw_input = (params.get("url") or params.get("videoId") or "").strip()
    if not raw_input:
        raise ResolveError(400, "Paramètre url ou videoId manquant")
    use_fallback = params.get("fallback", "1") != "0"
    raw_mode = params.get("raw") == "1"

    provider_name, profile = resolve_provider(params.get("provider") or params.get("domain"), raw_input)
    content_id = extract_content_id(raw_input, profile)
    page_url = profile["watch_url"].format(id=urllib.parse.quote(content_id))

    clean, diag, direct, direct_error = {}, {}, None, None
    try:
        cfg = fetch_page_config(profile, content_id)
        clean = strip_promo(call_player_endpoint(profile, content_id, cfg))
        if raw_mode:
            return 200, {"provider": provider_name, "id": content_id, "raw": clean}
        status = (clean.get("playabilityStatus") or {}).get("status")
        diag = diagnostics(clean)
        if status not in BLOCKED_STATUSES:
            direct = pick_direct(clean)
    except ResolveError as exc:
        if raw_mode or not use_fallback:
            raise
        direct_error = {"error": str(exc), **exc.details}

    status = (clean.get("playabilityStatus") or {}).get("status")
    if direct:
        return 200, {"source": "direct", "provider": provider_name, "id": content_id,
                     "status": status, **direct, "title": diag.get("title")}

    if not use_fallback:
        raise ResolveError(422, "Aucun flux direct exploitable (statut bloqué, chiffré ou absent)",
                           {"provider": provider_name, "status": status, "direct": diag or direct_error})
    try:
        fb = run_fallback(page_url)
    except ResolveError as exc:
        raise ResolveError(exc.status, f"Flux direct et repli en échec : {exc}",
                           {"provider": provider_name, "status": status,
                            "direct": diag or direct_error, "fallback": {"error": str(exc), **exc.details}})
    return 200, {"source": "fallback", "provider": provider_name, "id": content_id,
                 "status": status or "FALLBACK", **fb}


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        params = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}

        if parsed.path == "/api/providers":
            self._send_json(200, {"default": CONFIG["default"], "providers": [
                {"name": n, "hosts": p.get("hosts", [])} for n, p in CONFIG["providers"].items()]})
            return

        if parsed.path == "/api/stream":
            try:
                code, payload = resolve_stream(params)
            except ResolveError as exc:
                code, payload = exc.status, {"status": "error", "error": str(exc), **exc.details}
            except Exception as exc:
                code, payload = 500, {"status": "error", "error": f"Erreur interne : {exc}"}
            self._send_json(code, payload)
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

    def _send_json(self, code: int, obj: dict):
        body = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        print(f"{self.address_string()} [{self.log_date_time_string()}] {format % args}")


def main() -> None:
    ap = argparse.ArgumentParser(description="Lecteur local de flux")
    ap.add_argument("--config", default=os.environ.get("PROVIDERS_FILE"), help="fichier JSON de profils")
    ap.add_argument("--provider", default=os.environ.get("PROVIDER"), help="profil actif par défaut")
    ap.add_argument("--fallback-module", default=os.environ.get("FALLBACK_MODULE"), help="module CLI de repli")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    args = ap.parse_args()

    cfg_path = Path(args.config) if args.config else next(
        (p for p in (BASE_DIR / "providers.json", BASE_DIR / "providers.example.json") if p.exists()), None)
    if not cfg_path or not cfg_path.exists():
        raise SystemExit("Fichier de profils introuvable (providers.json)")
    load_config(cfg_path)
    if args.provider:
        found = find_provider(args.provider)
        if not found:
            raise SystemExit(f"Provider inconnu : {args.provider}")
        CONFIG["default"] = found[0]
    CONFIG["fallback_module"] = args.fallback_module

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Serveur actif sur http://{args.host}:{args.port} (provider par défaut : {CONFIG['default']})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nArrêt du serveur.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
