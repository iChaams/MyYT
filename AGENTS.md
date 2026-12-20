# Consignes pour les agents

## Projet

Lecteur vidéo local, composé de trois éléments :

- `server.py` : backend Python, bibliothèque standard + `ThreadingHTTPServer` ;
- `player.html` : interface autonome sur une seule page (HTML/CSS/JS, sans framework ni build) ;
- `providers.json` : profils de domaines cibles.

Le projet est distribué en exécutable PyInstaller : fenêtre pywebview sous Windows, navigateur sous Linux.

## Règles impératives

- **Vocabulaire neutre** : n'écrivez jamais le nom de la plateforme d'origine, ni aucun terme qui y renvoie, dans le code, les commentaires, les noms, les routes, les logs, les messages, le JSON, l'interface ou la documentation. Employez « provider », « domaine cible », « page de consultation », « catalogue », « flux ». Seul `providers.json` contient les hôtes réels.
- **`settings.ini` est en lecture seule** : l'application l'utilise pour s'initialiser et ne doit jamais l'écrire. Les données utilisateur vont dans `data_dir`, les fichiers enregistrés dans `recordings_dir` (sous-dossiers `audio/` et `video/`). Ces deux chemins sont relatifs au dossier de l'exécutable.
- **Langue** : l'interface, les messages et les commits sont en français.
- **Git** : commits directement sur `main`, sans trailer `Co-authored-by` et sans aucune mention d'assistant IA.

## Repères dans le code

- `server.py` :
  - profils : `find_provider`, `resolve_provider` ;
  - résolution d'un flux : `resolve_stream`, qui fait appel au résolveur de repli `yt_dlp` en sous-processus ;
  - enregistrements : `SAVE_FORMATS`, `launch_save`, `run_save`, `tag_audio`, `finalize_list` ;
  - bibliothèque locale : `list_library`, `library_cover`, `send_file` (requêtes `Range`) ;
  - routes dans `Handler.do_GET` / `do_POST` (dictionnaires `handlers` / `actions`).
- `player.html` :
  - page d'accueil (`body.home`) et page de lecture (`/watch`) ;
  - filtres `data-k` partagés par les puces et le menu ☰ (`setKind`, `markChips`) ;
  - lecture : `openWatch`, `playAt` (branche `item.file` pour les fichiers locaux).
- Les dépendances lourdes (`mutagen`, `PIL`) sont importées dans les fonctions qui les utilisent.
- Les chemins de la bibliothèque passent par `library_path`, qui empêche de sortir du dossier des enregistrements. Gardez cette protection.

## Vérifications

```powershell
py -3.14 -m py_compile server.py
py -3.14 server.py --port 8818 --data-dir $env:TEMP\lyt_data --recordings-dir $env:TEMP\lyt_rec
curl "http://127.0.0.1:8818/api/providers"
```

- Testez l'interface dans un navigateur, sans aucune erreur JS dans la console.
- Testez avec des dossiers temporaires, jamais avec `dist\data` ni `dist\enregistrements`. Supprimez-les ensuite.
- Pour reconstruire l'exécutable, suivez la commande du README, puis copiez `settings.ini` dans `dist\`. La construction échoue si `dist\LYT-Premium.exe` est en cours d'exécution.
