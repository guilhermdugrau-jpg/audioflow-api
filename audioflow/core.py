"""Motor de download do AudioFlow.

Mecânica: metadados vêm do Spotify (spotify_api.py), o áudio é localizado
no SoundCloud e no Audius (fontes que liberam stream completo sem login)
e, por último, no YouTube via yt-dlp. A correspondência é estrita (título +
artista + duração, para não baixar remix/versão errada), com transcode para
o formato escolhido via FFmpeg e tags + capa com Mutagen.

Sem dependência de GUI: o motor emite eventos por callbacks, então tanto a
interface Tkinter quanto a CLI consomem exatamente a mesma lógica.
"""

from __future__ import annotations

import concurrent.futures
import glob
import json
import logging
import os
import re
import shutil
import threading
import unicodedata
from collections.abc import Callable

import requests
from yt_dlp import YoutubeDL

from .spotify_api import (
    SpotifyClient,
    SpotifyError,
    TrackInfo,
    cap_filename,
    parse_spotify_url,
    sanitize_filename,
)
from .utils import FORMATS, QUALITIES, SAMPLE_RATES, get_ffmpeg_path
from .watermark import apply_watermark

log = logging.getLogger("audioflow.core")

MANIFEST_FILENAME = ".audioflow-manifest.jsonl"

# Limite de distância de duração Spotify-vs-YouTube para considerar o mesmo
# áudio; e o limite largo para título certo mas duração muito divergente.
DURATION_TOLERANCE_S = 7
DURATION_TOLERANCE_WIDE_S = 30

# Audius: catálogo descentralizado com stream completo e sem autenticação.
# É a primeira alternativa quando o YouTube bloqueia o IP do servidor.
AUDIUS_API = "https://api.audius.co/v1"
AUDIUS_APP = "AudioFlow"


class _YtdlpLog:
    """Liga o log do yt-dlp ao nosso e guarda o último erro."""

    def __init__(self) -> None:
        self.last_error: str | None = None
        self.last_warning: str | None = None

    # Palavras-chave que ajudam a diagnosticar YouTube (PO token, SABR, 429...).
    _DIAG_KEYS = ("[pot", "[jsc", "sabr", "429", "login_required", "visitor data", "challenge")

    def debug(self, msg):  # noqa: ANN001
        low = msg.lower()
        if any(k in low for k in self._DIAG_KEYS):
            log.info("yt-dlp: %s", msg)
        else:
            log.debug("yt-dlp: %s", msg)

    info = debug

    def warning(self, msg):  # noqa: ANN001
        self.last_warning = msg
        log.warning("yt-dlp: %s", msg)

    def error(self, msg):  # noqa: ANN001
        self.last_error = msg
        log.warning("yt-dlp error: %s", msg)


class Callbacks:
    """Hooks de progresso/eventos consumidos pela GUI e pela CLI."""

    def __init__(self) -> None:
        self.on_track_start: Callable[[TrackInfo, str], None] | None = None
        self.on_track_done: Callable[[TrackInfo, str], None] | None = None
        self.on_track_skip: Callable[[TrackInfo, str], None] | None = None
        self.on_track_fail: Callable[[TrackInfo, str], None] | None = None
        self.on_warning: Callable[[str], None] | None = None
        self.on_metadata: Callable[[str], None] | None = None
        self.on_finish: Callable[[int, int, int], None] | None = None  # ok, skipped, failed


def _normalize_title(s: str | None) -> str:
    """Minúsculas, sem acentos, sem parênteses/colchetes/feat., só letras."""
    if not s:
        return ""
    s = "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))
    s = s.lower()
    s = re.sub(r"\([^)]*\)", " ", s)
    s = re.sub(r"\[[^\]]*\]", " ", s)
    s = re.sub(r"\b(feat\.?|ft\.?)\s+.*$", "", s, flags=re.IGNORECASE)
    s = s.replace("'", "").replace("’", "")
    s = "".join(ch if (ch.isspace() or unicodedata.category(ch)[0] in "LNM") else " " for ch in s)
    return re.sub(r"\s+", " ", s).strip()


def _spotify_core(s: str | None) -> str:
    """Remove o sufixo ` - Variante` que o Spotify adiciona aos títulos."""
    if not s:
        return ""
    return s.split(" - ", 1)[0]


def _title_matches(yt_title: str | None, expected: str | None) -> bool:
    yt = _normalize_title(yt_title)
    target = _normalize_title(_spotify_core(expected))
    if not target or not yt:
        return False
    if len(target) >= 4:
        return target in yt
    return target in yt.split()


class DownloadEngine:
    """Baixa playlists/álbuns/faixas do Spotify como áudio local com tags."""

    MAX_WORKERS = 4

    def __init__(
        self,
        *,
        audio_format: str = "mp3",
        audio_quality: str = "192",
        sample_rate: str = "auto",
        include_track_number: bool = False,
        artist_first: bool = False,
        loose_match: bool = False,
        max_workers: int | None = None,
        session: requests.Session | None = None,
        watermark: dict | None = None,
        limit: int | None = None,
    ) -> None:
        self.audio_format = audio_format if audio_format in FORMATS else "mp3"
        self.audio_quality = audio_quality if audio_quality in QUALITIES else "192"
        self.sample_rate = sample_rate if sample_rate in SAMPLE_RATES else "auto"
        self.include_track_number = bool(include_track_number)
        self.artist_first = bool(artist_first)
        self.loose_match = bool(loose_match)
        self.max_workers = max_workers or self.MAX_WORKERS
        self.session = session or requests.Session()
        self.client = SpotifyClient(session=self.session)
        self.cb = Callbacks()
        self._cancel = threading.Event()
        self._failed: list[str] = []
        self._lock = threading.Lock()
        self.watermark = watermark or {}
        self.limit = max(1, int(limit)) if limit else None

    # --- cancelamento ------------------------------------------------------

    def cancel(self) -> None:
        self._cancel.set()

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def _reset(self) -> None:
        self._cancel.clear()
        with self._lock:
            self._failed.clear()

    # --- nomes de arquivo --------------------------------------------------

    def _name_parts(self, title: str, artists: str) -> tuple[str, str]:
        t, a = sanitize_filename(title), sanitize_filename(artists)
        return (a, t) if self.artist_first else (t, a)

    def _build_path(self, folder: str, track: TrackInfo, track_num: int) -> str:
        first, second = self._name_parts(track.title, track.artists)
        if self.include_track_number:
            name = f"{track_num:02d}. {first} - {second}.{self.audio_format}"
        else:
            name = f"{first} - {second}.{self.audio_format}"
        return os.path.join(folder, cap_filename(name))

    # --- correspondência no YouTube ----------------------------------------

    def _search_candidates(self, query: str) -> list[dict]:
        base = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "extract_flat": True,
            "ignoreerrors": True,
            "retries": 5,
            "socket_timeout": 15,
        }
        # Tenta o client web padrão e, se o YouTube bloquear ("bot"), tenta os
        # clients alternativos que costumam continuar servindo.
        variants = [
            dict(base),
            {**base, "extractor_args": {"youtube": {"player_client": ["android", "ios", "tv"]}}},
        ]
        for opts in variants:
            try:
                with YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(query, download=False)
            except Exception as exc:
                log.warning("busca no youtube falhou (%s): %s", type(exc).__name__, str(exc)[:200])
                continue
            entries = [e for e in (info or {}).get("entries", []) if e and e.get("id")]
            if entries:
                return entries
        log.warning("busca no youtube retornou 0 resultados para %r (bot-block/região?)", query)
        return []

    def _rank_videos(
        self, candidates: list[dict], track: TrackInfo, limit: int = 3
    ) -> list[str]:
        """Ranqueia os vídeos do YouTube que correspondem à faixa.

        Retorna até ``limit`` URLs. O chamador tenta uma por uma: se o
        primeiro vídeo estiver indisponível/bloqueado, o próximo ainda pode
        funcionar. Isso evita falhar a faixa inteira por causa de um único
        resultado ruim da busca.
        """
        expected_dur = (track.duration_ms or 0) / 1000 if track.duration_ms else None

        title_ok = [e for e in candidates if _title_matches(e.get("title"), track.title)]
        if not title_ok:
            if not self.loose_match:
                return []
            picked = self._loose_pick(candidates, expected_dur)
            return [picked] if picked else []

        pool = title_ok
        artist_tokens: list[str] = []
        if track.artists:
            tokens = re.split(r"[,&]+|\s+(?:feat\.?|ft\.?)\s+", track.artists, flags=re.IGNORECASE)
            artist_tokens = [t for t in (_normalize_title(t) for t in tokens) if t]
            if artist_tokens:
                artist_pool = [
                    e for e in title_ok
                    if any(tok in _normalize_title(e.get("title") or "") for tok in artist_tokens)
                ]
                pool = artist_pool if artist_pool else title_ok
                if not artist_pool:
                    log.info("filtro de artista rejeitou todos (artists=%r)", track.artists)

        def rank(entry: dict) -> tuple[int, int, int]:
            title_norm = _normalize_title(entry.get("title") or "")
            artist_miss = 0 if any(tok in title_norm for tok in artist_tokens) else 1
            duration = entry.get("duration")
            if expected_dur and duration:
                diff = int(abs(int(duration) - expected_dur))
            else:
                diff = 9999
            official = 0 if re.search(r"\b(official|audio|topic|lyrics?)\b", title_norm) else 1
            return (artist_miss, diff, official)

        ranked = sorted(pool, key=rank)
        urls: list[str] = []
        for entry in ranked:
            duration = entry.get("duration")
            if expected_dur and duration:
                if abs(int(duration) - expected_dur) > DURATION_TOLERANCE_WIDE_S:
                    continue
            urls.append(f"https://www.youtube.com/watch?v={entry['id']}")
            if len(urls) >= limit:
                break

        if not urls and self.loose_match:
            picked = self._loose_pick(pool or candidates, expected_dur)
            if picked:
                urls.append(picked)
        if urls:
            log.debug("candidatos youtube: %s", ", ".join(urls))
        return urls

    def _loose_pick(self, candidates: list[dict], expected_dur: float | None) -> str | None:
        if not candidates:
            return None
        chosen = candidates[0]
        if expected_dur:
            timed = [e for e in candidates if e.get("duration")]
            if timed:
                chosen = min(timed, key=lambda e: abs(int(e["duration"]) - expected_dur))
        log.warning("loose match: selecionado %s", chosen["id"])
        return f"https://www.youtube.com/watch?v={chosen['id']}"

    # --- fontes alternativas (sem login e sem proxy) ----------------------

    def _search_soundcloud(self, track: TrackInfo) -> list[dict]:
        """Busca no SoundCloud via yt-dlp (scsearch), sem cookies."""
        query = f"scsearch8:{track.title} {track.artists}".strip()
        opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "extract_flat": True,
            "ignoreerrors": True,
            "retries": 3,
            "socket_timeout": 15,
        }
        try:
            with YoutubeDL(opts) as ydl:
                info = ydl.extract_info(query, download=False)
        except Exception as exc:  # noqa: BLE001
            log.warning("busca no SoundCloud falhou: %s", str(exc)[:200])
            return []
        entries: list[dict] = []
        for entry in (info or {}).get("entries", []):
            if not entry:
                continue
            entry = dict(entry)
            url = entry.get("webpage_url") or entry.get("url")
            if not url:
                continue
            entry["webpage_url"] = url
            entries.append(entry)
        log.info(
            "SoundCloud: %d candidatos para %s - %s",
            len(entries), track.title, track.artists,
        )
        return entries

    def _search_audius(self, track: TrackInfo) -> list[dict]:
        """Busca no catálogo público do Audius (stream completo, sem chave)."""
        query = f"{track.title} {track.artists}".strip()
        try:
            resp = requests.get(
                f"{AUDIUS_API}/tracks/search",
                params={"query": query, "app_name": AUDIUS_APP, "limit": 10},
                timeout=20,
            )
            resp.raise_for_status()
            data = (resp.json() or {}).get("data") or []
        except Exception as exc:  # noqa: BLE001
            log.warning("busca no Audius falhou: %s", str(exc)[:200])
            return []
        entries: list[dict] = []
        for item in data:
            track_id = item.get("id")
            if not track_id:
                continue
            entries.append({
                "id": track_id,
                "title": item.get("title") or "",
                "duration": item.get("duration"),
                "uploader": (item.get("user") or {}).get("name") or "",
                "webpage_url": (
                    f"{AUDIUS_API}/tracks/{track_id}/stream"
                    f"?app_name={AUDIUS_APP}"
                ),
            })
        log.info(
            "Audius: %d candidatos para %s - %s",
            len(entries), track.title, track.artists,
        )
        return entries

    def _rank_alternatives(
        self, candidates: list[dict], track: TrackInfo, limit: int = 2
    ) -> list[str]:
        """Ranqueia resultados de SoundCloud/Audius por título, artista e duração.

        As fontes alternativas costumam ter versões ao vivo/covers com o mesmo
        título; o filtro de artista + duração evita entregar a faixa errada.
        """
        expected_dur = (track.duration_ms or 0) / 1000 if track.duration_ms else None
        title_ok = [e for e in candidates if _title_matches(e.get("title"), track.title)]
        if not title_ok:
            return []

        artist_tokens: list[str] = []
        if track.artists:
            tokens = re.split(
                r"[,&]+|\s+(?:feat\.?|ft\.?)\s+",
                track.artists,
                flags=re.IGNORECASE,
            )
            artist_tokens = [t for t in (_normalize_title(t) for t in tokens) if t]

        pool = title_ok
        if artist_tokens:
            artist_pool = [
                e for e in title_ok
                if any(
                    tok in _normalize_title(
                        f"{e.get('title') or ''} {e.get('uploader') or ''}"
                    )
                    for tok in artist_tokens
                )
            ]
            pool = artist_pool or title_ok

        unwanted = re.compile(
            r"\b(speed\s*up|sped\s*up|slowed|nightcore|8d|reverb|remix|"
            r"karaoke|instrumental|cover|tribute)\b"
        )

        def rank(entry: dict) -> tuple[int, int, int, int]:
            hay = _normalize_title(
                f"{entry.get('title') or ''} {entry.get('uploader') or ''}"
            )
            artist_miss = 0 if any(tok in hay for tok in artist_tokens) else 1
            duration = entry.get("duration")
            if expected_dur and duration:
                diff = int(abs(int(duration) - expected_dur))
            else:
                diff = 9999
            # Versões alteradas (speed up, remix, cover…) perdem para o áudio
            # original mesmo quando a duração parece mais próxima. Usa o título
            # bruto porque _normalize_title remove o conteúdo entre [colchetes],
            # que é onde o SoundCloud costuma marcar "[speed up]".
            raw = f"{entry.get('title') or ''} {entry.get('uploader') or ''}".lower()
            altered = 1 if unwanted.search(raw) else 0
            official = 0 if re.search(
                r"\b(official|audio|topic|lyrics?)\b", hay
            ) else 1
            return (artist_miss, altered, diff, official)

        ranked = sorted(pool, key=rank)
        urls: list[str] = []
        for entry in ranked:
            duration = entry.get("duration")
            if expected_dur and duration:
                # Tolerância maior que a do YouTube: metadados de catálogos
                # diferentes divergem com frequência (versão de álbum x single).
                tolerance = max(DURATION_TOLERANCE_WIDE_S, int(expected_dur * 0.25))
                if abs(int(duration) - expected_dur) > tolerance:
                    continue
            url = entry.get("webpage_url")
            if url:
                urls.append(url)
            if len(urls) >= limit:
                break
        if urls:
            log.debug("candidatos alternativos: %s", ", ".join(urls))
        return urls

    @staticmethod
    def _cookies_look_valid(text: str) -> bool:
        """Confere se o texto parece um cookies.txt Netscape de verdade.

        O formato exige 7 campos separados por TAB. Placeholders como
        ``youtube.com TRUE / FALSE 0 youtube_cookies_placeholder`` fazem o
        yt-dlp abortar com "failed to load cookies" e derrubam TODAS as
        variantes — melhor ignorar o cookie do que falhar o download.
        """
        for line in (text or "").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if len(line.split("\t")) >= 7:
                return True
        return False

    def _download_audio(
        self, video_url: str, dest_path: str, youtube: bool = True
    ) -> str | None:
        """Baixa o áudio da URL e transcode com ffmpeg.

        ``youtube=False`` é usado para SoundCloud/Audius: pula as variantes de
        player client do YouTube, que não se aplicam a essas fontes.

        Retorna o caminho do arquivo gerado (str) ou None em caso de falha.
        Sem ffmpeg (Android) baixa o áudio nativo (m4a/webm/opus) sem converter.
        """
        ffmpeg = get_ffmpeg_path()
        native = ffmpeg is None

        fmt = self.audio_format
        base, _ = os.path.splitext(dest_path)

        # Preferência de formato: codecs rápidos primeiro (opus/m4a), evita re-encode
        # quando o formato de saída já existe nativamente.
        native_fast = fmt in ("opus", "m4a")
        format_sort = (
            ["acodec:opus", "acodec:m4a", "acodec:aac", "abr", "proto:https"]
            if not native_fast else
            ["acodec:opus", "acodec:m4a", "abr", "proto:https"]
        )

        opts: dict = {
            "format": "bestaudio/best",
            "quiet": True,
            "no_warnings": True,
            "outtmpl": base + ".%(ext)s",
            "retries": 1,
            "socket_timeout": 10,
            "concurrent_fragment_downloads": 32,
            "ignoreerrors": True,
            "ignore_no_formats_error": True,
            "logger": _YtdlpLog(),
            "format_sort": format_sort,
            # Anti-detecção: headers de navegador real
            "http_headers": {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.5",
                "Accept-Encoding": "gzip, deflate",
                "DNT": "1",
                "Connection": "keep-alive",
                "Upgrade-Insecure-Requests": "1",
            },
            # HLS / fragmentos: máximo paralelismo, sem MPEG-TS overhead
            "hls_use_mpegts": False,
            "hls_prefer_native": True,
            "fragment_retries": 1,
            "skip_unavailable_fragments": True,
            # Buffer maior para menos syscalls
            "buffer_size": "16K",
            # EJS: solver de JavaScript oficial do yt-dlp (baixa 1x do GitHub e cacheia).
            # Sem ele, o cliente web só recebe formatos SABR (sem URL para baixar).
            "remote_components": ["ejs:github"],
        }

        # ================================================================
        # DETECÇÃO AUTOMÁTICA DE RECURSOS ANTI-DETECÇÃO YOUTUBE
        # ================================================================
        # O sistema detecta o que está disponível e monta a estratégia ideal:
        # 1. Cookies válidos (YTDLP_COOKIES) → prioridade MÁXIMA
        # 2. PO Token Provider (bgutil) → prioridade ALTA
        # 3. Player clients otimizados sem PO token → prioridade MÉDIA
        # 4. Geo-bypass → prioridade BAIXA
        # 5. Fallback agressivo → último recurso
        # ================================================================

        # --- Cookies do navegador (exportados via extensão Get cookies.txt LOCALLY) ---
        cookies_file = os.environ.get("YTDLP_COOKIES_FILE")
        if not (cookies_file and os.path.exists(cookies_file)):
            cookies_file = None
        cookies_text = os.environ.get("YTDLP_COOKIES")
        has_valid_cookies = False
        if cookies_text:
            import tempfile
            if self._cookies_look_valid(cookies_text):
                with tempfile.NamedTemporaryFile(
                    mode="w", suffix=".txt", delete=False, encoding="utf-8"
                ) as cf:
                    cf.write(cookies_text)
                    cookies_file = cf.name
                has_valid_cookies = True
                log.info("YouTube: cookies válidos detectados → modo autenticado")
            else:
                log.warning("YTDLP_COOKIES inválido (placeholder?); ignorando")
        elif cookies_file and os.path.exists(cookies_file):
            try:
                with open(cookies_file, encoding="utf-8", errors="ignore") as fh:
                    if self._cookies_look_valid(fh.read()):
                        has_valid_cookies = True
                        log.info("YouTube: cookies de arquivo válidos → modo autenticado")
            except OSError:
                pass
        if cookies_file and has_valid_cookies:
            opts["cookiefile"] = cookies_file
        elif cookies_file:
            log.warning("arquivo de cookies inválido (%s); ignorando", cookies_file)

        # --- PO Token Provider (bgutil) ---
        # O provider HTTP escuta em 127.0.0.1:4416 e expõe /ping.
        # O plugin bgutil-ytdlp-pot-provider (instalado no venv) conversa com ele.
        pot_host = os.environ.get("POT_PROVIDER_HOST", "127.0.0.1")
        pot_port = os.environ.get("POT_PROVIDER_PORT", "4416")
        pot_url = f"http://{pot_host}:{pot_port}"
        pot_available = False
        try:
            import urllib.request
            with urllib.request.urlopen(f"{pot_url}/ping", timeout=2) as resp:
                if resp.status == 200:
                    pot_available = True
                    log.info("YouTube: PO Token Provider disponível em %s", pot_url)
        except Exception:
            pot_available = False

        # O plugin precisa estar instalado no mesmo ambiente do yt-dlp.
        pot_plugin = False
        try:
            import importlib.metadata as _md
            _md.version("bgutil-ytdlp-pot-provider")
            pot_plugin = True
        except Exception:
            pot_plugin = False
        pot_ready = pot_available and pot_plugin
        if pot_available and not pot_plugin:
            log.warning("YouTube: provider no ar, mas plugin bgutil NÃO instalado no venv")
        if pot_plugin and not pot_available:
            log.info("YouTube: plugin bgutil instalado, mas provider não respondeu em %s", pot_url)

        # ================================================================
        # ESTRATÉGIA INTELIGENTE BASEADA NO QUE ESTÁ DISPONÍVEL
        # ================================================================
        # Se tem cookies: usa TODOS os player clients (incluindo web/mweb)
        # Se tem PO token: usa visionos/ios_producer/android/tv com po_token
        # Se não tem nada: usa APENAS clients que funcionam SEM PO token em datacenter
        # ================================================================

        try:
            import certifi

            opts["cafile"] = certifi.where()
        except Exception:
            pass

        if ffmpeg:
            opts["ffmpeg_location"] = ffmpeg
            post = {"key": "FFmpegExtractAudio", "preferredcodec": fmt}
            if fmt in ("mp3", "m4a", "opus"):
                post["preferredquality"] = self.audio_quality
            opts["postprocessors"] = [post]
            # FFmpeg rápido: threads auto, preset ultrafast, sem estatísticas
            ffmpeg_args = [
                "-threads", "0",
                "-preset", "ultrafast",
                "-nostats",
                "-loglevel", "error",
            ]
            if self.sample_rate != "auto" and fmt in ("mp3", "flac", "wav"):
                ffmpeg_args += ["-ar", self.sample_rate]
            opts["postprocessor_args"] = {"extractaudio": ffmpeg_args}

        expected = base + "." + fmt

        if youtube:
            # ================================================================
            # ESTRATÉGIA INTELIGENTE YOUTUBE - ADAPTA-SE AO QUE TEM
            # ================================================================
            # Prioridade:
            # 1. COOKIES VÁLIDOS → todos os clients (web, mweb, tv, mobile)
            # 2. PO TOKEN → visionos, ios_producer, android, tv com po_token
            # 3. SEM NADA → APENAS clients que funcionam SEM PO token em datacenter
            # ================================================================

            # Garante que o solver EJS use o Deno do sistema (mesmo do CLI).
            deno_path = shutil.which("deno") or "/usr/local/bin/deno"
            if os.path.exists(deno_path):
                opts["js_runtimes"] = {"deno": {"path": deno_path}}
                log.info("YouTube: usando Deno em %s para o solver EJS", deno_path)

            # O BS: NÃO se passa URL em "po_token" — quem busca o token é o plugin.
            base_extractor = {"youtube": {}}
            variants = []

            # ---- TIER 1: COOKIES VÁLIDOS → usa TUDO (web, mweb, tv, mobile) ----
            if has_valid_cookies:
                log.info("YouTube: MODO COOKIES - todos os player clients disponíveis")
                # Com cookies, TODOS os clients funcionam. Prioriza qualidade.
                cookie_clients = [
                    ["visionos"],              # Opus 160k
                    ["ios_producer"],          # M4A 256k
                    ["android"],               # M4A 128k
                    ["tv"],                    # Smart TV
                    ["web_embedded"],          # Embedded
                    ["web_safari"],            # Safari UA
                    ["mweb"],                  # Mobile web
                    ["web"],                   # Web desktop
                    ["visionos", "ios_producer"],
                    ["android", "android_vr"],
                ]
                for pc in cookie_clients:
                    strat = {**base_extractor, "youtube": {**base_extractor["youtube"], "player_client": pc}}
                    v = {**opts, "extractor_args": strat}
                    v["throttled_rate"] = None
                    v["sleep_interval"] = 0
                    v["max_sleep_interval"] = 0
                    variants.append(v)

                # Geo-bypass extra com cookies (desbloqueia regiões restritas)
                for country in ["US", "BR", "DE", "JP"]:
                    variants.append({
                        **opts,
                        "extractor_args": {"youtube": {"player_client": ["tv"]}},
                        "geo_bypass": True,
                        "geo_bypass_country": country,
                        "throttled_rate": None,
                        "sleep_interval": 0,
                        "max_sleep_interval": 0,
                    })

            # ---- TIER 2: PO TOKEN → clients WebPO (web/mweb/tv) + fetch_pot=always ----
            elif pot_ready:
                log.info("YouTube: MODO PO TOKEN - clients WebPO + fetch_pot=always")
                # Só clients WebPO usam o token do bgutil (visionos/ios/android NÃO usam).
                # web/mweb são os que passam no bot check com player token + EJS.
                po_clients = [
                    ["web"],
                    ["mweb"],
                    ["web", "mweb"],
                ]
                for pc in po_clients:
                    strat = {"youtube": {
                        "player_client": pc,
                        "fetch_pot": ["always"],
                    }}
                    v = {**opts, "extractor_args": strat}
                    v["throttled_rate"] = None
                    v["sleep_interval"] = 0
                    v["max_sleep_interval"] = 0
                    variants.append(v)

                # Geo-bypass com PO token
                for country in ["US", "BR", "DE", "JP"]:
                    variants.append({
                        **opts,
                        "extractor_args": {"youtube": {
                            "player_client": ["tv"],
                            "fetch_pot": ["always"],
                        }},
                        "geo_bypass": True,
                        "geo_bypass_country": country,
                        "throttled_rate": None,
                        "sleep_interval": 0,
                        "max_sleep_interval": 0,
                    })

            # ---- TIER 3: SEM NADA → APENAS clients SEM PO token (validado 2026) ----
            else:
                log.info("YouTube: MODO SEM AUTENTICAÇÃO - apenas clients nativos datacenter")
                # APENAS estes 3 funcionam sem PO token em IP de datacenter
                native_clients = [
                    ["visionos"],       # Opus ~160kbps, HLS, MELHOR
                    ["ios_producer"],   # M4A 256k, HLS
                    ["android"],        # M4A 128k, HLS
                ]
                for pc in native_clients:
                    strat = {**base_extractor, "youtube": {**base_extractor["youtube"], "player_client": pc}}
                    v = {**opts, "extractor_args": strat}
                    v["throttled_rate"] = None
                    v["sleep_interval"] = 0
                    v["max_sleep_interval"] = 0
                    variants.append(v)

                # Geo-bypass MÍNIMO (apenas TV client, sem throttling)
                for country in ["US", "BR", "DE"]:
                    variants.append({
                        **opts,
                        "extractor_args": {"youtube": {"player_client": ["tv"]}},
                        "geo_bypass": True,
                        "geo_bypass_country": country,
                        "throttled_rate": None,
                        "sleep_interval": 0,
                        "max_sleep_interval": 0,
                    })

            # ---- FALLBACK COMUM: yt-dlp decide + agressivo ----
            # Sempre por último, para não gastar tempo se já funcionou
            variants.append(opts)  # yt-dlp default

            fallback_opts = {**opts}
            fallback_opts["format"] = "bestaudio/best"
            fallback_opts["ignore_no_formats_error"] = True
            fallback_opts["format_sort"] = ["acodec:opus", "acodec:m4a", "acodec:aac", "abr"]
            variants.append(fallback_opts)
            log.warning(
                "YouTube: %d variantes (pot=%s cookies=%s)",
                len(variants), pot_ready, has_valid_cookies,
            )

        else:
            # SoundCloud/Audius: já usa format_sort do opts base
            variants = [opts]
            fallback_opts = {**opts}
            fallback_opts["format"] = "bestaudio/best"
            fallback_opts["ignore_no_formats_error"] = True
            variants.append(fallback_opts)

        def _produced() -> str | None:
            if ffmpeg:
                return expected if os.path.exists(expected) else None
            hits = [p for p in glob.glob(base + ".*")
                    if not p.endswith((".part", ".ytdl"))]
            return max(hits, key=os.path.getmtime) if hits else None

        try:
            for i, variant in enumerate(variants):
                ytlog = _YtdlpLog()
                try:
                    with YoutubeDL({**variant, "logger": ytlog}) as ydl:
                        ydl.extract_info(video_url, download=True)
                except Exception as exc:
                    log.warning("variante %d falhou para %s: %s", i, video_url, str(exc)[:150])
                    continue
                produced = _produced()
                if produced:
                    return produced
                reason = (ytlog.last_error or "sem erro relatado pelo yt-dlp").strip()
                extra = f" | warn: {ytlog.last_warning.strip()[:160]}" if ytlog.last_warning else ""
                log.warning("tentativa %d sem arquivo para %s: %s%s", i, video_url, reason[:200], extra)
        except Exception as exc:
            log.warning("download falhou para %s: %s", video_url, str(exc)[:200])
        return None

    # --- faixa única -------------------------------------------------------

    @staticmethod
    def _clean_partial(path: str) -> None:
        """Remove restos de tentativas anteriores (.part/.ytdl/.temp)."""
        base, _ = os.path.splitext(path)
        for name in glob.glob(base + ".*"):
            if name.endswith((".part", ".ytdl", ".temp")) or ".frag" in name:
                try:
                    os.remove(name)
                except OSError:
                    pass

    def _download_one(
        self, track: TrackInfo, folder: str, track_num: int, default_cover: str | None = None
    ) -> tuple[str, str]:
        """Baixa uma faixa. Retorna ('ok'|'skip'|'fail', path_ou_motivo)."""
        if self.cancelled:
            return ("fail", "cancelado")
        path = self._build_path(folder, track, track_num)
        if os.path.exists(path):
            return ("skip", path)

        if self.cb.on_track_start:
            self.cb.on_track_start(track, path)

        # Enriquecimento de capa: playlist embed não tem capa por faixa, então
        # prioriza a capa individual (busca no embed da faixa quando faltar) e
        # só usa a capa da coleção como último recurso — toda faixa sai com
        # capa mesmo quando o enriquecimento individual falhar (rate limit,
        # rede) ou quando a coleção nem tiver capa.
        cover = track.cover_url
        release_date = track.release_date
        if not cover and track.id and not self.cancelled:
            try:
                enriched = self.client.get_track(track.id)
                cover = cover or enriched.cover_url
                release_date = release_date or enriched.release_date
            except SpotifyError:
                pass
        cover = cover or default_cover

        produced = None

        # ================================================================
        # FONTES DE ÁUDIO - ORDEM: YouTube → Audius
        # ================================================================
        # SoundCloud REMOVIDO (instável). Ordem:
        # 1. YouTube (catálogo total, anti-detect inteligente)
        # 2. Audius (stream direto, sem chave, catálogo descentralizado)
        # ================================================================

        # --- 1) YouTube: fonte principal (anti-detect inteligente) ---
        if not produced and not self.cancelled:
            query = f"ytsearch5:{track.title} {track.artists} audio"
            candidates = self._search_candidates(query)
            videos = self._rank_videos(candidates, track) if candidates else []
            for video in videos:
                if self.cancelled:
                    return ("fail", "cancelado")
                self._clean_partial(path)
                produced = self._download_audio(video, path)
                if produced:
                    log.info("baixada via YouTube: %s", video)
                    break
                log.warning("vídeo %s falhou; tentando próximo candidato", video)

        # --- 2) Audius: fallback (stream direto, sem chave, catálogo descentralizado) ---
        # DESATIVE se quiser só YouTube: comente este bloco
        if not produced and not self.cancelled:
            audius = self._search_audius(track)
            for url in self._rank_alternatives(audius, track):
                self._clean_partial(path)
                produced = self._download_audio(url, path, youtube=False)
                if produced:
                    log.info("baixada via Audius: %s", url)
                    break
                log.warning("Audius falhou para %s; tentando próximo", url)

        if not produced:
            return ("fail", "sem áudio jogável nas fontes disponíveis")

        if os.path.splitext(produced)[1].lower().lstrip(".") in ("mp3", "m4a", "flac"):
            self._write_tags(produced, {
                "title": track.title,
                "artists": track.artists,
                "album": track.album or "",
                "year": (release_date or "")[:4],
                "cover": cover or "",
                "trackNumber": track_num,
            })

        self._apply_watermark(produced)
        return ("ok", produced)

    def _apply_watermark(self, path: str) -> None:
        """Aplica a assinatura de áudio configurada (não faz nada se desativada)."""
        wm = self.watermark or {}
        if not wm.get("enabled"):
            return
        if self.cancelled or not os.path.exists(path):
            return
        try:
            ok = apply_watermark(
                path,
                text=str(wm.get("text") or "LJCD"),
                voice_source=str(wm.get("voice") or "tts"),
                position=str(wm.get("position") or "middle"),
                volume=float(wm.get("volume") or 0.3),
                effects=wm.get("effects") or [],
                repeat_every=float(wm.get("repeat_every") or 0.0),
                repeat_count=int(wm.get("repeat_count") or 0),
                positions=wm.get("positions") or [wm.get("position") or "middle"],
            )
            if not ok:
                log.warning("assinatura de áudio não aplicada em %s", os.path.basename(path))
        except Exception:
            log.exception("falha na assinatura de áudio de %s", os.path.basename(path))

    # --- tags + capa -------------------------------------------------------

    @staticmethod
    def _fetch_bytes(url: str) -> bytes | None:
        if not url:
            return None
        try:
            resp = requests.get(url, timeout=15)
            if resp.status_code == 200 and resp.content:
                return resp.content
        except Exception:
            pass
        return None

    @staticmethod
    def _detect_mime(data: bytes) -> str:
        if data[:4] == b"\x89PNG":
            return "image/png"
        if data[:3] == b"GIF":
            return "image/gif"
        return "image/jpeg"

    def _write_tags(self, path: str, meta: dict) -> None:
        """Grava tags + capa com Mutagen, conforme a extensão do arquivo."""
        ext = os.path.splitext(path)[1].lower().lstrip(".")
        if ext == "opus":
            log.info("opus sem suporte a capa/tags; pulando")
            return
        cover = self._fetch_bytes(meta.get("cover", ""))
        try:
            if ext == "mp3":
                from mutagen.easyid3 import EasyID3
                from mutagen.id3 import APIC, ID3

                try:
                    tags = EasyID3(path)
                except Exception:
                    tags = EasyID3()
                tags["title"] = meta["title"]
                tags["artist"] = meta["artists"]
                tags["album"] = meta["album"]
                tags["tracknumber"] = str(meta.get("trackNumber") or "")
                if meta.get("year"):
                    tags["date"] = meta["year"]
                tags.save(path)
                if cover:
                    audio = ID3(path)
                    audio.delall("APIC")
                    audio.add(APIC(encoding=3, mime=self._detect_mime(cover), type=3, desc="Cover", data=cover))
                    audio.save(path)
            elif ext == "m4a":
                from mutagen.mp4 import MP4, MP4Cover

                tags = MP4(path)
                tags["\xa9nam"] = [meta["title"]]
                tags["\xa9ART"] = [meta["artists"]]
                tags["\xa9alb"] = [meta["album"]]
                tags["trkn"] = [(int(meta.get("trackNumber") or 0), 0)]
                if meta.get("year"):
                    tags["\xa9day"] = [meta["year"]]
                if cover:
                    tags["covr"] = [MP4Cover(cover, imageformat=MP4Cover.FORMAT_PNG if cover[:4] == b"\x89PNG" else MP4Cover.FORMAT_JPEG)]
                tags.save(path)
            elif ext == "flac":
                from mutagen.flac import FLAC, Picture

                tags = FLAC(path)
                tags["title"] = meta["title"]
                tags["artist"] = meta["artists"]
                tags["album"] = meta["album"]
                tags["tracknumber"] = str(meta.get("trackNumber") or "")
                if meta.get("year"):
                    tags["date"] = meta["year"]
                if cover:
                    pic = Picture()
                    pic.type = 3
                    pic.mime = self._detect_mime(cover)
                    pic.data = cover
                    tags.add_picture(pic)
                tags.save(path)
            else:
                log.info("extensão %s sem suporte a tags; pulando", ext)
        except Exception:
            log.exception("falha ao gravar tags em %s", path)

    # --- orquestração ------------------------------------------------------

    def _write_manifest(self, folder: str, track: TrackInfo, path: str) -> None:
        try:
            with open(os.path.join(folder, MANIFEST_FILENAME), "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"id": track.id, "file": os.path.basename(path)}) + "\n")
        except OSError:
            pass

    def _load_manifest(self, folder: str) -> set[str]:
        done: set[str] = set()
        try:
            with open(os.path.join(folder, MANIFEST_FILENAME), encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    if rec.get("id") and rec.get("file") and os.path.exists(os.path.join(folder, rec["file"])):
                        done.add(rec["id"])
        except OSError:
            return set()
        return done

    def _folder_for(self, out_dir: str, meta) -> str:
        name = sanitize_filename(f"{meta.name} - {meta.owner}" if meta.owner else meta.name)
        if name in ("Unknown", ""):
            name = "AudioFlow Playlist"
        folder = os.path.join(out_dir, name)
        os.makedirs(folder, exist_ok=True)
        return folder

    def scrape(self, url: str, out_dir: str) -> int:
        """Executa o download completo. Retorna 0 (ok) / 1 (falha parcial)."""
        self._reset()
        kind, item_id = parse_spotify_url(url)

        if kind == "track":
            return self._scrape_track(item_id, out_dir)
        return self._scrape_collection(kind, item_id, out_dir)

    def _scrape_track(self, track_id: str, out_dir: str) -> int:
        os.makedirs(out_dir, exist_ok=True)
        if self.cb.on_metadata:
            self.cb.on_metadata("buscando faixa...")
        track = self.client.get_track(track_id)
        result, detail = self._download_one(track, out_dir, 1)
        self._finish_track(result, track, detail, out_dir)
        failed = 1 if result == "fail" else 0
        if self.cb.on_finish:
            self.cb.on_finish(1 if result == "ok" else 0, 1 if result == "skip" else 0, failed)
        return 1 if failed else 0

    def _scrape_collection(self, kind: str, item_id: str, out_dir: str) -> int:
        os.makedirs(out_dir, exist_ok=True)
        if self.cb.on_metadata:
            self.cb.on_metadata("buscando metadados da coleção...")
        meta = self.client.get_collection_metadata(item_id, kind)
        folder = self._folder_for(out_dir, meta)

        done = self._load_manifest(folder)
        resume_count = len(done)
        if resume_count and self.cb.on_warning:
            self.cb.on_warning(f"retomando: {resume_count} faixa(s) já baixada(s)")

        tracks: list[TrackInfo] = []
        for track in self.client.iter_collection_tracks(item_id, kind, skip_ids=done):
            if self.cancelled:
                break
            tracks.append(track)
            if self.limit and len(tracks) >= self.limit:
                break

        return self._run_tracks(tracks, meta, folder, resume_count)

    def scrape_tracks(
        self,
        tracks: list[TrackInfo],
        meta,
        out_dir: str,
        use_folder: bool = True,
    ) -> int:
        """Baixa faixas já resolvidas (busca por nome) reusando a conversão.

        Recebe ``TrackInfo`` prontos (ex.: catálogo público do Deezer) e roda
        exatamente o mesmo worker de ``_scrape_collection`` — a lógica de
        áudio, tags e assinatura não muda.
        """
        self._reset()
        os.makedirs(out_dir, exist_ok=True)
        if self.limit:
            tracks = tracks[:self.limit]
        if not tracks:
            if self.cb.on_finish:
                self.cb.on_finish(0, 0, 0)
            return 0
        folder = self._folder_for(out_dir, meta) if use_folder else out_dir
        return self._run_tracks(tracks, meta, folder, 0)

    def _run_tracks(
        self,
        tracks: list[TrackInfo],
        meta,
        folder: str,
        resume_count: int = 0,
    ) -> int:
        ok = skipped = failed = 0

        def worker(track: TrackInfo, num: int) -> tuple[str, str, TrackInfo]:
            result, detail = self._download_one(track, folder, num, meta.cover_url)
            return result, detail, track

        workers = 1 if len(tracks) < 3 else min(self.max_workers, len(tracks))
        if workers == 1:
            results = [worker(t, i) for i, t in enumerate(tracks, start=1)]
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {pool.submit(worker, t, i): t for i, t in enumerate(tracks, start=1)}
                results = []
                for future in concurrent.futures.as_completed(futures):
                    if self.cancelled:
                        for f in futures:
                            f.cancel()
                        break
                    try:
                        results.append(future.result())
                    except Exception as exc:
                        log.error("erro inesperado no worker: %s", exc)

        for result, detail, track in results:
            if result == "ok":
                ok += 1
            elif result == "skip":
                skipped += 1
            else:
                failed += 1
                with self._lock:
                    self._failed.append(track.title)
            self._finish_track(result, track, detail, folder)

        if self.cb.on_finish:
            self.cb.on_finish(ok, skipped + resume_count, failed)
        return 1 if failed else 0

    def _finish_track(self, result: str, track: TrackInfo, detail: str, folder: str) -> None:
        if result == "ok":
            self._write_manifest(folder, track, detail)
            if self.cb.on_track_done:
                self.cb.on_track_done(track, detail)
        elif result == "skip":
            if self.cb.on_track_skip:
                self.cb.on_track_skip(track, detail)
        elif result == "fail":
            if self.cb.on_track_fail:
                self.cb.on_track_fail(track, detail)
            else:
                log.warning("faixa falhou: %s", detail)
