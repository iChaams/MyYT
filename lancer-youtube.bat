@echo off
cd /d "%~dp0"
start "" http://127.0.0.1:8080/youtube-playlist.html
py -m http.server 8080 --bind 127.0.0.1
