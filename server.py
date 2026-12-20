import json
import re
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HTML_FILE = Path(__file__).with_name("youtube-playlist.html")
CLIENT_VERSION = "2.20261217.00.00"
USER_AGENT = "Mozilla/5.0"


def fetch_watch_config(video_id: str) -> tuple[str, str]:
    url = f"https://www.youtube.com/watch?v={urllib.parse.quote(video_id)}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        html = resp.read().decode("utf-8", errors="ignore")

    key_match = re.search(r'"INNERTUBE_API_KEY":"([^"]+)"', html)
    if not key_match:
        raise RuntimeError("INNERTUBE_API_KEY introuvable dans la page watch")

    visitor_match = re.search(r'"VISITOR_DATA":"([^"]+)"', html)
    visitor_data = visitor_match.group(1) if visitor_match else ""
    return key_match.group(1), visitor_data


def call_innertube_player(video_id: str, api_key: str, visitor_data: str = "") -> dict:
    client_ctx = {
        "clientName": "WEB",
        "clientVersion": CLIENT_VERSION,
        "hl": "fr",
        "gl": "FR",
    }
    if visitor_data:
        client_ctx["visitorData"] = visitor_data

    body = {
        "videoId": video_id,
        "context": {
            "client": client_ctx,
        },
    }
    payload = json.dumps(body).encode("utf-8")

    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": USER_AGENT,
        "X-Goog-Api-Format-Version": "2",
    }
    if visitor_data:
        headers["X-Goog-Visitor-Id"] = visitor_data

    req = urllib.request.Request(
        f"https://www.youtube.com/youtubei/v1/player?key={urllib.parse.quote(api_key)}",
        data=payload,
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)

        if parsed.path == "/api/stream":
            qs = urllib.parse.parse_qs(parsed.query)
            video_id = qs.get("videoId", [""])[0].strip()
            raw_mode = qs.get("raw", ["0"])[0] == "1"

            if not video_id:
                self._send_json(400, {"error": "videoId manquant"})
                return

            try:
                api_key, visitor_data = fetch_watch_config(video_id)
                player_json = call_innertube_player(video_id, api_key, visitor_data)

                if raw_mode:
                    self._send_json(200, player_json)
                    return

                playability = player_json.get("playabilityStatus") or {}
                streaming_data = player_json.get("streamingData") or {}
                formats = streaming_data.get("formats") or []
                adaptive_formats = streaming_data.get("adaptiveFormats") or []

                direct = next((f for f in formats if f.get("url")), None)
                if not direct:
                    self._send_json(
                        422,
                        {
                            "error": "Aucun flux progressif en clair dans streamingData (cipher/SABR/PO Token)",
                            "playability": playability.get("status"),
                            "playabilityStatus": playability,
                            "hasStreamingData": bool(streaming_data),
                            "formatsCount": len(formats),
                            "adaptiveFormatsCount": len(adaptive_formats),
                            "hlsManifestUrl": streaming_data.get("hlsManifestUrl"),
                            "dashManifestUrl": streaming_data.get("dashManifestUrl"),
                        },
                    )
                    return

                self._send_json(
                    200,
                    {
                        "url": direct["url"],
                        "mimeType": direct.get("mimeType"),
                        "qualityLabel": direct.get("qualityLabel"),
                        "playability": playability.get("status"),
                    },
                )
            except Exception as exc:
                self._send_json(502, {"error": str(exc)})
            return

        if parsed.path in ("/", "/index.html", "/youtube-playlist.html") and HTML_FILE.exists():
            content = HTML_FILE.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return

        self.send_error(404, "File not found")

    def _send_json(self, code: int, obj: dict):
        body = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        print(f"{self.address_string()} - - [{self.log_date_time_string()}] {format % args}")


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", 8000), Handler)
    print("Serveur actif sur http://127.0.0.1:8000")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nArrêt du serveur.")
    finally:
        server.server_close()