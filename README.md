# LYT-Premium

Lecteur vidéo local : un petit serveur Python (`ThreadingHTTPServer`) et une interface HTML/JS autonome permettent de lire les flux d'un catalogue en ligne dans un lecteur HTML5 natif, sans régie publicitaire ni éléments promotionnels.

## Fonctionnalités

- **Lecture** à partir d'une URL de consultation ou d'un identifiant, avec un lecteur `<video>` natif : reprise là où on s'était arrêté, mode cinéma et file de lecture.
- **Recherche** de vidéos et de playlists dans le catalogue, et **historique** de lecture.
- **Playlists du catalogue** et **playlists locales** (« Mes playlists ») : création, ajout, réordonnancement et mode aléatoire.
- **Enregistrement** :
  - une vidéo en MP4, ou l'audio seul en MP3 (CBR 256 kb/s) ;
  - une playlist entière en MP3, numérotés dans un dossier dédié, avec `folder.jpg` et un fichier `.m3u`.
- **Métadonnées** :
  - les MP3 reçoivent des tags ID3v2.3 + v1 (titre, artiste, album, piste n/N, année) et une pochette carrée intégrée, compatibles avec les lecteurs et les systèmes multimédia embarqués ;
  - les MP4 reçoivent une vignette et des métadonnées intégrées.
- **Téléchargements** : lecture locale des enregistrements, audio ou vidéo, avec pochettes, regroupement par playlist et suppression.
- **Multi-domaine** : chaque domaine cible est décrit par un profil dans `providers.json`, et le même pipeline sert pour tous.
- **Résolveur de repli** : `yt_dlp` est lancé en sous-processus quand aucun flux direct n'est exploitable (blocage, chiffrement, etc.).

## Installation (exécutable)

Téléchargez l'archive 7z de la dernière [release](../../releases) correspondant à votre système (Windows ou Linux), puis décompressez-la. Elle contient :

| Fichier | Rôle |
| --- | --- |
| `LYT-Premium(.exe)` | l'application (fenêtre intégrée sous Windows, navigateur sous Linux) |
| `settings.ini` | la configuration, lue au démarrage et jamais modifiée par l'application |

Au premier lancement, deux dossiers sont créés à côté de l'exécutable :

- `data\` : historique, préférences et playlists locales (fichiers JSON) ;
- `enregistrements\audio\` et `enregistrements\video\` : les fichiers enregistrés.

## Configuration (`settings.ini`)

| Clé | Défaut | Description |
| --- | --- | --- |
| `provider` | `yt` | profil actif (clé de `providers.json` ou l'un de ses hôtes) |
| `providers_file` | *(vide)* | autre fichier de profils ; s'il est vide : `providers.json`, puis `providers.example.json` |
| `fallback` | `1` | utilise le résolveur de repli quand le flux direct est indisponible |
| `fallback_module` | *(vide)* | module CLI de repli (remplace `fallback_module` des profils) |
| `ffmpeg_path` | *(vide)* | binaire ffmpeg ; s'il est vide, celui fourni par `imageio_ffmpeg` |
| `data_dir` | `data` | dossier des données (relatif à l'exécutable) |
| `recordings_dir` | `enregistrements` | dossier des enregistrements (relatif à l'exécutable) |
| `host` / `port` | `127.0.0.1` / `8000` | adresse d'écoute |

Ordre de priorité : ligne de commande > variable d'environnement (`PROVIDER`, `PORT`, `DATA_DIR`, `RECORDINGS_DIR`…) > `settings.ini` > `providers.json`.

### Changer de domaine cible

Ajoutez un profil dans `providers.json`, en partant de `providers.example.json`. Un profil contient :

- les hôtes (`hosts`) ;
- l'URL de consultation ;
- l'endpoint JSON lecteur ;
- les expressions d'extraction de la clé API, du jeton visiteur et de la version client ;
- les en-têtes par défaut.

Sélectionnez ensuite le profil par l'un de ces moyens :

- `provider = mon_profil` dans `settings.ini` ;
- `--provider mon_profil` en ligne de commande ;
- `?provider=mon_profil` (ou `?domain=hote`) sur `/api/stream`.

## Développement

Prérequis : Python 3.13 ou plus récent.

```powershell
py -m pip install -r requirements.txt
py server.py --port 8000          # puis ouvrir http://127.0.0.1:8000/
py server.py --window             # dans une fenêtre intégrée (pywebview)
```

Vérifications rapides :

```powershell
py -m py_compile server.py
curl "http://127.0.0.1:8000/api/providers"
curl "http://127.0.0.1:8000/api/stream?videoId=<id>"
```

### API principale

| Route | Description |
| --- | --- |
| `GET /`, `/watch` | interface |
| `GET /api/stream?url=…\|videoId=…&provider=…&raw=1&fallback=0\|1` | résolution d'un flux (`source` `direct` / `fallback`, `url`, `mimeType`, `qualityLabel`, `status`) |
| `GET /api/search`, `/api/playlist` | recherche dans le catalogue, contenu d'une playlist |
| `GET /api/media` | relais du flux vers le lecteur |
| `GET\|POST /api/store/<nom>` | données persistantes (historique, playlists, préférences) |
| `POST /api/save`, `/api/save/playlist`, `/api/save/cancel` ; `GET /api/save` | enregistrements et suivi |
| `GET /api/library?kind=audio\|video`, `/api/library/file`, `/api/library/cover` ; `POST /api/library/delete` | bibliothèque locale |

### Construire l'exécutable

```powershell
py -m PyInstaller --clean --onefile --noconsole --name LYT-Premium --icon icon.ico `
  --add-data "$PWD\player.html;." --add-data "$PWD\providers.json;." `
  --collect-all yt_dlp --collect-all imageio_ffmpeg --collect-all webview server.py
Copy-Item settings.ini dist\settings.ini
```

La CI (`.github/workflows/release.yml`) construit les exécutables Windows et Linux, vérifie que le serveur démarre, puis publie les archives `LYT-Premium-windows.7z` et `LYT-Premium-linux.7z` pour chaque tag `v*`.
