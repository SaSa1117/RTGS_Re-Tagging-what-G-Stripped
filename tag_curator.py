# RTGS (Re-Tagging-what-G-Stripped)
# Copyright (C) 2026 SaSa1117
# SPDX-License-Identifier: GPL-2.0-or-later

import csv
import ctypes
import difflib
import json
import queue
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from mutagen.id3 import ID3, ID3NoHeaderError, TIT2, TALB, TPE1, TRCK, TPOS
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4

try:
    import pygame
    PYGAME_AVAILABLE = True
except Exception:
    PYGAME_AVAILABLE = False

try:
    from translations import SUPPORTED_LANGUAGES, SUPPORTED_REGIONS, TRANSLATIONS
except Exception:
    SUPPORTED_LANGUAGES = [("ja", "日本語"), ("en", "English")]
    SUPPORTED_REGIONS = ["JP", "US", "GB", "DE", "FR", "KR", "TW"]
    TRANSLATIONS = {}


APP_SHORT_NAME = "RTGS"
APP_NAME = "RTGS (Re-Tagging-what-G-Stripped)"
APP_VERSION = "2.11"
REPO_URL = "https://github.com/SaSa1117/RTGS_Re-Tagging-what-G-Stripped"
STATE_FILENAME = ".tag_curator_state.json"
CONFIG_FILENAME = ".tag_curator_config.json"
ACOUSTID_REGISTER_URL = "https://acoustid.org/new-application"
DEFAULT_THRESHOLD_SEC = 0.09
DEFAULT_MIN_MATCH_PCT = 90.0

_DEFAULT_FALLBACK_JA = {
    "app.subtitle": "ID3タグ照合・確定ツール",
    "btn.select_csv": "1. CSVを指定",
    "btn.select_folder": "2. 音楽フォルダを指定",
    "btn.settings": "設定",
    "btn.about": "バージョン情報",
    "about_dlg.title": "バージョン情報・ライセンス",
    "about.app_license": "ライセンス: GNU GPL v2.0 以降 (GPL-2.0-or-later)",
    "about.notices_lbl": "サードパーティ ライセンス・著作権表示:",
    "about.open_folder": "ライセンス文書を開く",
    "btn.close": "閉じる",
    "btn.confirm": "確定",
    "btn.hold": "保留",
    "btn.batch": "一括確定",
    "btn.play": "> 再生",
    "btn.pause_stop": "|| 停止",
    "btn.stop": "停止",
    "btn.seek_fwd": ">> +15秒",
}

_BUILTIN_NOTICES_FALLBACK = f"""{APP_NAME} - Third-Party Software Notices
Source code: {REPO_URL}

1. Mutagen (GPL-2.0-or-later)
   Copyright (C) 2005 Joe Wreschnig, Michael Urman / 2012-2023 Christoph Reiter
   https://github.com/quodlibet/mutagen

2. Chromaprint / fpcalc.exe (MIT + FFmpeg LGPL-2.1-or-later)
   Copyright (C) 2010-2022 Lukáš Lalinský
   https://github.com/acoustid/chromaprint

3. FFmpeg (LGPL-2.1-or-later, statically linked in fpcalc.exe)
   Copyright (C) 2000-2026 the FFmpeg developers
   https://ffmpeg.org/

4. pygame-ce & SDL2 / SDL2_mixer (LGPL-2.1-or-later / zlib)
   Copyright (C) Pygame Community Edition Contributors
   https://github.com/pygame-community/pygame-ce

5. Python (PSF License Version 2) & Tcl/Tk (Tcl/Tk License)
   https://www.python.org/  |  https://www.tcl-lang.org/

6. External Services: MusicBrainz, AcoustID (non-commercial), Apple iTunes Search API
"""

_CURRENT_LANG = "ja"


def get_app_dir() -> Path:
    """スクリプトまたはPyInstallerバイナリの配置ディレクトリを返す"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def find_resource_path(rel_path: str) -> Path | None:
    """同梱リソース（app_dir および PyInstaller _MEIPASS）を検索する"""
    candidates = [get_app_dir() / rel_path]
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / rel_path)
    for p in candidates:
        if p.exists():
            return p
    return None


def get_appdata_config_path() -> Path:
    base = Path(os.environ.get("APPDATA") or Path.home())
    return base / "TagCurator" / CONFIG_FILENAME


def _is_dir_writable(dir_path: Path) -> bool:
    try:
        test_file = dir_path / f".write_test_{os.getpid()}.tmp"
        test_file.write_text("", encoding="utf-8")
        test_file.unlink()
        return True
    except Exception:
        return False


def detect_os_language_and_region() -> tuple[str, str]:
    """Windows OSの表示言語からデフォルトのUI言語と検索地域を推測する"""
    lang = "en"
    if os.name == "nt":
        try:
            lang_id = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            primary = lang_id & 0x03FF
            sub = (lang_id >> 10) & 0x3F
            if primary == 0x11:
                lang = "ja"
            elif primary == 0x04:
                lang = "zh_CN" if sub in (0x02, 0x04) else "zh_TW"
            elif primary == 0x12:
                lang = "ko"
            elif primary == 0x07:
                lang = "de"
            elif primary == 0x0C:
                lang = "fr"
            elif primary == 0x0A:
                lang = "es"
            elif primary == 0x09:
                lang = "en"
        except Exception:
            pass

    supported_codes = {code for code, _ in SUPPORTED_LANGUAGES}
    if lang not in supported_codes:
        lang = "en" if "en" in supported_codes else "ja"

    lang_to_region = {
        "ja": "JP",
        "en": "US",
        "zh_CN": "CN",
        "zh_TW": "TW",
        "ko": "KR",
        "de": "DE",
        "fr": "FR",
        "es": "ES",
    }
    region = lang_to_region.get(lang, "US")
    if region not in SUPPORTED_REGIONS and SUPPORTED_REGIONS:
        region = SUPPORTED_REGIONS[0]
    return lang, region


def set_active_language(lang_code: str):
    global _CURRENT_LANG
    supported_codes = {code for code, _ in SUPPORTED_LANGUAGES}
    _CURRENT_LANG = lang_code if lang_code in supported_codes else "en"


def get_active_language() -> str:
    return _CURRENT_LANG


def tr(key: str, **kwargs) -> str:
    """現在言語 -> en -> ja -> デフォルト辞書の順で翻訳文字列を返す"""
    text = None
    for lang in (_CURRENT_LANG, "en", "ja"):
        lang_dict = TRANSLATIONS.get(lang)
        if isinstance(lang_dict, dict) and key in lang_dict:
            text = lang_dict[key]
            break
    if text is None:
        text = _DEFAULT_FALLBACK_JA.get(key, key)
    if kwargs:
        try:
            return text.format(**kwargs)
        except Exception:
            return text
    return text


def find_fpcalc_path() -> Path | None:
    """同梱またはシステムPATH上の fpcalc.exe を検出する"""
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "fpcalc.exe")
            candidates.append(Path(meipass) / "fpcalc")
        candidates.append(Path(sys.executable).resolve().parent / "fpcalc.exe")
        candidates.append(Path(sys.executable).resolve().parent / "fpcalc")
    else:
        script_dir = Path(__file__).resolve().parent
        candidates.append(script_dir / "fpcalc.exe")
        candidates.append(script_dir / "fpcalc")

    for p in candidates:
        if p.is_file():
            return p

    found = shutil.which("fpcalc.exe") or shutil.which("fpcalc")
    return Path(found) if found else None


def load_app_config() -> dict:
    app_dir = get_app_dir()
    app_cfg = app_dir / CONFIG_FILENAME
    appdata_cfg = get_appdata_config_path()

    if not _is_dir_writable(app_dir) and appdata_cfg.exists():
        try:
            return json.loads(appdata_cfg.read_text(encoding="utf-8"))
        except Exception:
            pass

    for p in (app_cfg, appdata_cfg):
        if p.exists():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                pass
    return {}


def save_app_config(cfg: dict) -> tuple[bool, str | None]:
    """設定を保存し、(成功可否, エラーメッセージ) を返す"""
    payload = json.dumps(cfg, ensure_ascii=False, indent=2)
    app_cfg = get_app_dir() / CONFIG_FILENAME
    try:
        app_cfg.write_text(payload, encoding="utf-8")
        return True, None
    except Exception as first_err:
        appdata_cfg = get_appdata_config_path()
        try:
            appdata_cfg.parent.mkdir(parents=True, exist_ok=True)
            appdata_cfg.write_text(payload, encoding="utf-8")
            return True, None
        except Exception as second_err:
            return False, f"{first_err} / {second_err}"


def get_effective_settings() -> tuple[str, str, str]:
    """設定ファイルとOS判定から (language, region, acoustid_api_key) を返す"""
    cfg = load_app_config()
    def_lang, def_region = detect_os_language_and_region()

    lang = str(cfg.get("language") or def_lang).strip()
    supported_codes = {code for code, _ in SUPPORTED_LANGUAGES}
    if lang not in supported_codes:
        lang = def_lang

    region = str(cfg.get("region") or def_region).strip().upper()
    if region not in SUPPORTED_REGIONS:
        region = def_region

    api_key = str(cfg.get("acoustid_api_key") or "").strip()
    return lang, region, api_key


def parse_duration_to_sec(dur_str: str) -> float | None:
    if not dur_str:
        return None
    s = str(dur_str).strip()
    m = re.match(r"^(?:(\d+)h)?(?:(\d+)m)?([\d.]+)s$", s)
    if not m:
        return None
    h = float(m.group(1) or 0)
    mi = float(m.group(2) or 0)
    sec = float(m.group(3) or 0)
    return h * 3600.0 + mi * 60.0 + sec


def format_sec(sec: float | None) -> str:
    if sec is None or sec < 0:
        return "-"
    m, s = divmod(sec, 60)
    h, m = divmod(int(m), 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:06.3f}"
    return f"{m:02d}:{s:06.3f}"


def format_play_time(sec: float | None) -> str:
    if sec is None or sec < 0:
        return "00:00"
    total = int(sec)
    m, s = divmod(total, 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def normalize_text(text: str) -> str:
    if not text:
        return ""
    s = re.sub(r"\(\d+\)$", "", text.strip())
    s = unicodedata.normalize("NFKC", s).lower()
    s = re.sub(r"['\"／/:*?\"<>|_\-\s・～〜!！?？.．,、]+", "", s)
    return s


def calc_match_percent(norm_a: str, norm_b: str, min_fast_ratio: float = 0.0) -> float:
    if not norm_a or not norm_b:
        return 0.0
    if norm_a == norm_b:
        return 100.0
    sm = difflib.SequenceMatcher(None, norm_a, norm_b)
    if min_fast_ratio > 0.0 and sm.real_quick_ratio() < min_fast_ratio:
        return 0.0
    return round(sm.ratio() * 100.0, 1)


_LEGACY_MISSING_MAP = {
    "曲名": "title",
    "アルバム": "album",
    "アーティスト": "artist",
}


def format_missing_display(item: dict) -> str:
    parts: list[str] = []
    if item.get("read_error"):
        parts.append(tr("missing.read_error", err=item["read_error"]))
    for raw in item.get("missing") or []:
        key = _LEGACY_MISSING_MAP.get(raw, raw)
        if key in ("title", "album", "artist"):
            parts.append(tr(f"missing.{key}"))
        elif key == "read_error":
            if not item.get("read_error"):
                parts.append(tr("missing.read_error", err=""))
        else:
            parts.append(str(raw))
    return ", ".join(parts)


def read_audio_info(file_path: Path) -> dict:
    ext = file_path.suffix.lower()
    title = album = artist = ""
    length_sec = None
    had_id3 = False

    if ext == ".mp3":
        audio = MP3(str(file_path))
        length_sec = float(audio.info.length) if audio.info else None
        tags = audio.tags
        if tags:
            had_id3 = True
            title = str(tags["TIT2"].text[0]) if "TIT2" in tags and tags["TIT2"].text else ""
            album = str(tags["TALB"].text[0]) if "TALB" in tags and tags["TALB"].text else ""
            artist = str(tags["TPE1"].text[0]) if "TPE1" in tags and tags["TPE1"].text else ""
    elif ext in (".m4a", ".mp4"):
        audio = MP4(str(file_path))
        length_sec = float(audio.info.length) if audio.info else None
        tags = audio.tags or {}
        title = str(tags.get("\xa9nam", [""])[0]) if tags.get("\xa9nam") else ""
        album = str(tags.get("\xa9alb", [""])[0]) if tags.get("\xa9alb") else ""
        artist = str(tags.get("\xa9ART", [""])[0]) if tags.get("\xa9ART") else ""

    missing = []
    if not title.strip():
        missing.append("title")
    if not album.strip():
        missing.append("album")
    if not artist.strip():
        missing.append("artist")

    return {
        "path": str(file_path),
        "name": file_path.name,
        "stem": file_path.stem,
        "title": title.strip(),
        "album": album.strip(),
        "artist": artist.strip(),
        "length_sec": length_sec,
        "missing": missing,
        "snapshot": {
            "had_id3": had_id3,
            "title": title.strip(),
            "album": album.strip(),
            "artist": artist.strip(),
        },
    }


def write_audio_tags(file_path: Path, title: str, album: str, artist: str):
    ext = file_path.suffix.lower()
    if ext == ".mp3":
        try:
            id3 = ID3(str(file_path))
        except ID3NoHeaderError:
            id3 = ID3()
        id3["TIT2"] = TIT2(encoding=3, text=[title])
        id3["TALB"] = TALB(encoding=3, text=[album])
        id3["TPE1"] = TPE1(encoding=3, text=[artist])
        id3.save(str(file_path))
    elif ext in (".m4a", ".mp4"):
        audio = MP4(str(file_path))
        if audio.tags is None:
            audio.add_tags()
        audio.tags["\xa9nam"] = [title]
        audio.tags["\xa9alb"] = [album]
        audio.tags["\xa9ART"] = [artist]
        audio.save()


def restore_audio_tags(file_path: Path, snapshot: dict):
    ext = file_path.suffix.lower()
    if ext == ".mp3":
        try:
            id3 = ID3(str(file_path))
        except ID3NoHeaderError:
            return
        if not snapshot.get("had_id3", False):
            for frame in ("TIT2", "TALB", "TPE1"):
                if frame in id3:
                    del id3[frame]
            id3.save(str(file_path))
        else:
            for frame, key, cls in (("TIT2", "title", TIT2), ("TALB", "album", TALB), ("TPE1", "artist", TPE1)):
                val = snapshot.get(key, "")
                if val:
                    id3[frame] = cls(encoding=3, text=[val])
                elif frame in id3:
                    del id3[frame]
            id3.save(str(file_path))
    elif ext in (".m4a", ".mp4"):
        audio = MP4(str(file_path))
        if audio.tags is None:
            return
        for tag_key, snap_key in (("\xa9nam", "title"), ("\xa9alb", "album"), ("\xa9ART", "artist")):
            val = snapshot.get(snap_key, "")
            if val:
                audio.tags[tag_key] = [val]
            elif tag_key in audio.tags:
                del audio.tags[tag_key]
        audio.save()


def _has_valid_track_str(trck_str: str) -> bool:
    s = (trck_str or "").strip()
    if not s:
        return False
    m = re.match(r"^(\d+)", s)
    return bool(m and int(m.group(1)) > 0)


def read_track_audio_info(file_path: Path) -> dict:
    """曲名・アルバム・アーティストおよびトラック番号/ディスク番号の有無を読み取る"""
    ext = file_path.suffix.lower()
    title = album = artist = ""
    length_sec = None
    has_track = False
    track_disp = ""
    disc_disp = ""

    if ext == ".mp3":
        audio = MP3(str(file_path))
        length_sec = float(audio.info.length) if audio.info else None
        tags = audio.tags
        if tags:
            title = str(tags["TIT2"].text[0]) if "TIT2" in tags and tags["TIT2"].text else ""
            album = str(tags["TALB"].text[0]) if "TALB" in tags and tags["TALB"].text else ""
            artist = str(tags["TPE1"].text[0]) if "TPE1" in tags and tags["TPE1"].text else ""
            trck = str(tags["TRCK"].text[0]) if "TRCK" in tags and tags["TRCK"].text else ""
            tpos = str(tags["TPOS"].text[0]) if "TPOS" in tags and tags["TPOS"].text else ""
            has_track = _has_valid_track_str(trck)
            track_disp = trck.strip()
            disc_disp = tpos.strip()
    elif ext in (".m4a", ".mp4"):
        audio = MP4(str(file_path))
        length_sec = float(audio.info.length) if audio.info else None
        tags = audio.tags or {}
        title = str(tags.get("\xa9nam", [""])[0]) if tags.get("\xa9nam") else ""
        album = str(tags.get("\xa9alb", [""])[0]) if tags.get("\xa9alb") else ""
        artist = str(tags.get("\xa9ART", [""])[0]) if tags.get("\xa9ART") else ""
        trkn = tags.get("trkn")
        if trkn and isinstance(trkn[0], tuple) and len(trkn[0]) >= 1 and trkn[0][0] and trkn[0][0] > 0:
            has_track = True
            t_no = int(trkn[0][0])
            t_tot = int(trkn[0][1]) if len(trkn[0]) >= 2 and trkn[0][1] else 0
            track_disp = f"{t_no}/{t_tot}" if t_tot > 0 else str(t_no)
        disk = tags.get("disk")
        if disk and isinstance(disk[0], tuple) and len(disk[0]) >= 1 and disk[0][0] and disk[0][0] > 0:
            d_no = int(disk[0][0])
            d_tot = int(disk[0][1]) if len(disk[0]) >= 2 and disk[0][1] else 0
            disc_disp = f"{d_no}/{d_tot}" if d_tot > 0 else str(d_no)

    return {
        "path": str(file_path),
        "name": file_path.name,
        "title": title.strip(),
        "album": album.strip(),
        "artist": artist.strip(),
        "length_sec": length_sec,
        "has_track": has_track,
        "track_disp": track_disp,
        "disc_disp": disc_disp,
    }


def format_track_pair(num: int | None, total: int | None) -> str:
    if not num or num <= 0:
        return ""
    if total and total > 0:
        return f"{num}/{total}"
    return str(num)


def write_track_tags(
    file_path: Path,
    track_no: int,
    total_tracks: int | None = None,
    disc_no: int | None = None,
    total_discs: int | None = None,
):
    ext = file_path.suffix.lower()
    trck_str = format_track_pair(track_no, total_tracks)
    disc_str = format_track_pair(disc_no, total_discs) if disc_no and disc_no > 0 else ""

    if ext == ".mp3":
        try:
            id3 = ID3(str(file_path))
        except ID3NoHeaderError:
            id3 = ID3()
        id3["TRCK"] = TRCK(encoding=3, text=[trck_str])
        if disc_str:
            id3["TPOS"] = TPOS(encoding=3, text=[disc_str])
        id3.save(str(file_path))
    elif ext in (".m4a", ".mp4"):
        audio = MP4(str(file_path))
        if audio.tags is None:
            audio.add_tags()
        audio.tags["trkn"] = [(int(track_no), int(total_tracks) if total_tracks and total_tracks > 0 else 0)]
        if disc_no and disc_no > 0:
            audio.tags["disk"] = [(int(disc_no), int(total_discs) if total_discs and total_discs > 0 else 0)]
        audio.save()


def delete_track_tags(file_path: Path):
    ext = file_path.suffix.lower()
    if ext == ".mp3":
        try:
            id3 = ID3(str(file_path))
        except ID3NoHeaderError:
            return
        changed = False
        for frame in ("TRCK", "TPOS"):
            if frame in id3:
                del id3[frame]
                changed = True
        if changed:
            id3.save(str(file_path))
    elif ext in (".m4a", ".mp4"):
        audio = MP4(str(file_path))
        if audio.tags is None:
            return
        changed = False
        for key in ("trkn", "disk"):
            if key in audio.tags:
                del audio.tags[key]
                changed = True
        if changed:
            audio.save()


def _escape_lucene(text: str) -> str:
    return re.sub(r'([+\-&|!(){}\[\]^"~*?:\\/])', r"\\\1", text.strip())


_DISC_PATTERNS = [
    re.compile(r"[\[\(（【]\s*(?:disc|disk|cd)\s*[-_.\s#]*(\d+)(?:\s*/\s*\d+)?\s*[\]\)）】]", re.IGNORECASE),
    re.compile(r"(?:^|\s|[-_~～])(?:disc|disk|cd)\s*[-_.\s#]*(\d+)(?:\s*/\s*\d+)?\s*$", re.IGNORECASE),
]


def parse_album_and_disc(album: str) -> tuple[str, int | None]:
    if not album:
        return "", None
    s = unicodedata.normalize("NFKC", album).strip()
    disc_no: int | None = None
    for pat in _DISC_PATTERNS:
        m = pat.search(s)
        if m:
            try:
                disc_no = int(m.group(1))
            except ValueError:
                pass
            s = pat.sub(" ", s)
            break
    s = re.sub(r"\s+", " ", s).strip(" -_~～/・")
    return s or album.strip(), disc_no


def simplify_album_name(album: str) -> str:
    s = album.strip()
    s = re.sub(r"[\[\(（【][^\]\)）】]{2,}[\]\)）】]", " ", s)
    s = re.sub(r"\s*[-~～ー―]\s*[^-~～ー―]{2,}\s*[-~～ー―]?\s*$", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" -_~～/・")
    return s


class TrackMetadataFetcher:
    """
    MusicBrainz API（メイン）＋ iTunes Search API（補助）の2段構えで
    アルバム単位にトラック情報を取得・キャッシュする。
    """

    def __init__(
        self,
        stop_event: threading.Event,
        status_callback=None,
        multi_artist_albums: set[str] | None = None,
        acoustid_api_key: str = "",
        fpcalc_path: Path | None = None,
        preferred_country: str = "JP",
    ):
        self.stop_event = stop_event
        self.status_callback = status_callback
        self.multi_artist_albums: set[str] = multi_artist_albums or set()
        self.acoustid_api_key = (acoustid_api_key or "").strip()
        self.fpcalc_path = fpcalc_path
        self.preferred_country = (preferred_country or "JP").strip().upper()
        self.mb_cache: dict[tuple[str, str], list[dict]] = {}
        self.itunes_cache: dict[tuple[str, str], list[dict]] = {}
        self.mb_album_pool: dict[str, list[dict]] = {}
        self.itunes_album_pool: dict[str, list[dict]] = {}
        self._album_items_map: dict[str, list[dict]] = {}
        self._unified_release_map: dict[tuple[str, str], tuple[int, str | None]] = {}
        self._reverse_attempts: dict[str, int] = {}
        self._acoustid_attempts: dict[str, int] = {}
        self._last_mb_req = 0.0
        self._last_itunes_req = 0.0
        self._last_acoustid_req = 0.0

    def _notify(self, msg: str):
        if self.status_callback:
            try:
                self.status_callback(msg)
            except Exception:
                pass

    def _sleep_interruptible(self, seconds: float):
        end = time.monotonic() + seconds
        while not self.stop_event.is_set():
            rem = end - time.monotonic()
            if rem <= 0:
                break
            time.sleep(min(0.2, rem))

    def _add_tracks_to_pool(self, pool: dict[str, list[dict]], norm_clean_album: str, new_tracks: list[dict]):
        if not new_tracks:
            return
        existing = pool.setdefault(norm_clean_album, [])
        seen = {(t.get("release_id"), t.get("disc_no"), t.get("track_no"), t.get("norm_title")) for t in existing}
        for t in new_tracks:
            sig = (t.get("release_id"), t.get("disc_no"), t.get("track_no"), t.get("norm_title"))
            if sig not in seen:
                seen.add(sig)
                existing.append(t)

    def _http_get_json(self, url: str, service: str) -> dict | None:
        min_interval = 1.15 if service == "mb" else 3.1
        max_retries = 2
        headers = {
            "User-Agent": f"{APP_SHORT_NAME}/{APP_VERSION} ( {REPO_URL} )",
            "Accept": "application/json",
        }

        for attempt in range(max_retries + 1):
            if self.stop_event.is_set():
                return None

            last_t = self._last_mb_req if service == "mb" else self._last_itunes_req
            wait = min_interval - (time.monotonic() - last_t)
            if wait > 0:
                self._sleep_interruptible(wait)
            if self.stop_event.is_set():
                return None

            req = urllib.request.Request(url, headers=headers)
            try:
                now = time.monotonic()
                if service == "mb":
                    self._last_mb_req = now
                else:
                    self._last_itunes_req = now

                with urllib.request.urlopen(req, timeout=15) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw)
            except urllib.error.HTTPError as e:
                if e.code in (429, 503, 403) and attempt < max_retries:
                    backoff = (4.0 * (attempt + 1)) if service == "mb" else (12.0 * (attempt + 1))
                    label = "MusicBrainz" if service == "mb" else "iTunes"
                    self._notify(tr("fetcher.rate_limit", service=label, sec=int(backoff)))
                    self._sleep_interruptible(backoff)
                    continue
                return None
            except Exception:
                if attempt < max_retries:
                    self._sleep_interruptible(2.0)
                    continue
                return None
        return None

    def _fetch_mb_release_tracks(self, mbid: str) -> list[dict]:
        ldata = self._http_get_json(
            f"https://musicbrainz.org/ws/2/release/{mbid}?inc=recordings&fmt=json",
            service="mb",
        )
        if not ldata:
            return []
        rel_key = f"mb:{mbid}"
        tracks: list[dict] = []
        media_list = ldata.get("media") or []
        disc_count = len(media_list)
        for media in media_list:
            disc_no = int(media.get("position") or 1)
            m_tracks = media.get("tracks") or []
            track_count = int(media.get("track-count") or len(m_tracks) or 0)
            for tr_row in m_tracks:
                t_title = tr_row.get("title") or (tr_row.get("recording") or {}).get("title") or ""
                t_pos = tr_row.get("position")
                if not t_pos:
                    try:
                        t_pos = int(tr_row.get("number") or 0)
                    except ValueError:
                        t_pos = 0
                t_len = tr_row.get("length") or (tr_row.get("recording") or {}).get("length")
                if t_pos and t_title:
                    tracks.append(
                        {
                            "release_id": rel_key,
                            "title": t_title,
                            "norm_title": normalize_text(t_title),
                            "track_no": int(t_pos),
                            "track_count": track_count,
                            "disc_no": disc_no,
                            "disc_count": disc_count,
                            "dur_sec": (float(t_len) / 1000.0) if t_len else None,
                        }
                    )
        return tracks

    def _search_mb_album_tracks(self, clean_album: str, artist: str) -> list[dict]:
        norm_album = normalize_text(clean_album)
        norm_artist = normalize_text(artist)
        esc_album = _escape_lucene(clean_album)
        esc_artist = _escape_lucene(artist)
        simple_album = simplify_album_name(clean_album)
        esc_simple = _escape_lucene(simple_album)

        queries: list[str] = []
        if esc_album and esc_artist:
            queries.append(f'release:"{esc_album}" AND artist:"{esc_artist}"')
        if esc_album:
            queries.append(f'release:"{esc_album}"')
        if esc_simple and normalize_text(simple_album) != norm_album and len(normalize_text(simple_album)) >= 3:
            if esc_artist:
                queries.append(f'release:"{esc_simple}" AND artist:"{esc_artist}"')
            queries.append(f'release:({esc_simple})')
        if esc_album and esc_artist:
            queries.append(f'release:({esc_album}) AND artist:({esc_artist})')

        norm_simple = normalize_text(simple_album)
        scored = []
        for q in queries:
            if self.stop_event.is_set():
                return []
            params = urllib.parse.urlencode({"query": q, "fmt": "json", "limit": 12})
            data = self._http_get_json(f"https://musicbrainz.org/ws/2/release/?{params}", service="mb")
            releases = (data or {}).get("releases", [])
            if not releases:
                continue

            for rel in releases:
                mbid = rel.get("id")
                title = rel.get("title") or ""
                ac_list = rel.get("artist-credit") or []
                art_name = "".join((a.get("name") or "") for a in ac_list if isinstance(a, dict))
                if not mbid:
                    continue

                nt = normalize_text(title)
                alb_pct = calc_match_percent(norm_album, nt)
                if norm_simple and norm_simple != norm_album:
                    alb_pct = max(alb_pct, calc_match_percent(norm_simple, nt))
                if norm_album and nt and (norm_album in nt or nt in norm_album):
                    alb_pct = max(alb_pct, 88.0)
                elif norm_simple and nt and len(norm_simple) >= 4 and (norm_simple in nt or nt in norm_simple):
                    alb_pct = max(alb_pct, 84.0)

                art_pct = calc_match_percent(norm_artist, normalize_text(art_name)) if norm_artist else 50.0

                if alb_pct >= 60.0:
                    rel_country = (rel.get("country") or "").upper()
                    if rel_country == self.preferred_country:
                        region_bonus = 4.0
                    elif rel_country == "XW":
                        region_bonus = 1.5
                    else:
                        region_bonus = 0.0
                    t_cnt = int(rel.get("track-count") or 0)
                    track_bonus = min(3.0, t_cnt / 15.0)
                    score = alb_pct * 0.72 + art_pct * 0.28 + region_bonus + track_bonus
                    scored.append((score, alb_pct, art_pct, mbid))

            if scored:
                break

        if not scored:
            return []

        scored.sort(key=lambda x: (-x[0], -x[1], -x[2]))

        tracks: list[dict] = []
        seen_ids = set()
        for _, _, _, mbid in scored[:3]:
            if mbid in seen_ids or self.stop_event.is_set():
                continue
            seen_ids.add(mbid)
            tracks.extend(self._fetch_mb_release_tracks(mbid))
        return tracks

    def _get_mb_tracks_cached(self, clean_album: str, artist: str) -> list[dict]:
        key = (normalize_text(clean_album), normalize_text(artist))
        if key in self.mb_cache:
            return self.mb_cache[key]
        self._notify(tr("fetcher.mb_search", album=clean_album))
        tracks = self._search_mb_album_tracks(clean_album, artist)
        self.mb_cache[key] = tracks
        return tracks

    def _fetch_itunes_collection_tracks(self, cid: int, country: str) -> list[dict]:
        lookup_params = urllib.parse.urlencode({"id": cid, "entity": "song", "country": country})
        ldata = self._http_get_json(f"https://itunes.apple.com/lookup?{lookup_params}", service="itunes")
        rel_key = f"itunes:{country}:{cid}"
        tracks: list[dict] = []
        for row in (ldata or {}).get("results", []):
            if row.get("wrapperType") == "track" and row.get("trackNumber"):
                tracks.append(
                    {
                        "release_id": rel_key,
                        "title": row.get("trackName") or "",
                        "norm_title": normalize_text(row.get("trackName") or ""),
                        "track_no": int(row.get("trackNumber") or 0),
                        "track_count": int(row.get("trackCount") or 0),
                        "disc_no": int(row.get("discNumber") or 0),
                        "disc_count": int(row.get("discCount") or 0),
                        "dur_sec": (float(row["trackTimeMillis"]) / 1000.0) if row.get("trackTimeMillis") else None,
                    }
                )
        return tracks

    def _search_itunes_album_tracks(self, clean_album: str, artist: str, country: str) -> list[dict]:
        norm_album = normalize_text(clean_album)
        norm_artist = normalize_text(artist)
        simple_album = simplify_album_name(clean_album)
        norm_simple = normalize_text(simple_album)

        terms: list[str] = []
        if clean_album and artist:
            terms.append(f"{clean_album} {artist}".strip())
        if clean_album:
            terms.append(clean_album)
        if simple_album and norm_simple != norm_album and len(norm_simple) >= 3:
            terms.append(f"{simple_album} {artist}".strip() if artist else simple_album)

        scored = []
        for term in terms:
            if self.stop_event.is_set():
                return []
            params = urllib.parse.urlencode(
                {
                    "term": term,
                    "country": country,
                    "media": "music",
                    "entity": "album",
                    "limit": 10,
                }
            )
            data = self._http_get_json(f"https://itunes.apple.com/search?{params}", service="itunes")
            results = (data or {}).get("results", [])
            if not results:
                continue

            for r in results:
                cid = r.get("collectionId")
                cname = r.get("collectionName") or ""
                aname = r.get("artistName") or ""
                if not cid:
                    continue
                nc = normalize_text(cname)
                alb_pct = calc_match_percent(norm_album, nc)
                if norm_simple and norm_simple != norm_album:
                    alb_pct = max(alb_pct, calc_match_percent(norm_simple, nc))
                if norm_album and nc and (norm_album in nc or nc in norm_album):
                    alb_pct = max(alb_pct, 88.0)
                elif norm_simple and nc and len(norm_simple) >= 4 and (norm_simple in nc or nc in norm_simple):
                    alb_pct = max(alb_pct, 84.0)

                art_pct = calc_match_percent(norm_artist, normalize_text(aname)) if norm_artist else 50.0
                if alb_pct >= 60.0:
                    t_cnt = int(r.get("trackCount") or 0)
                    score = alb_pct * 0.72 + art_pct * 0.28 + min(3.0, t_cnt / 15.0)
                    scored.append((score, alb_pct, art_pct, cid))

            if scored:
                break

        if not scored:
            return []

        scored.sort(key=lambda x: (-x[0], -x[1], -x[2]))

        tracks: list[dict] = []
        seen_cids = set()
        for _, _, _, cid in scored[:3]:
            if cid in seen_cids or self.stop_event.is_set():
                continue
            seen_cids.add(cid)
            tracks.extend(self._fetch_itunes_collection_tracks(cid, country=country))
        return tracks

    def _itunes_country_sequence(self) -> list[str]:
        primary = self.preferred_country.lower()
        seq = [primary]
        if primary != "us":
            seq.append("us")
        return seq

    def _get_itunes_tracks_cached(self, clean_album: str, artist: str) -> list[dict]:
        key = (normalize_text(clean_album), normalize_text(artist))
        if key in self.itunes_cache:
            return self.itunes_cache[key]
        self._notify(tr("fetcher.itunes_search", album=clean_album))
        tracks: list[dict] = []
        for country in self._itunes_country_sequence():
            if self.stop_event.is_set():
                break
            tracks = self._search_itunes_album_tracks(clean_album, artist, country=country)
            if tracks:
                break
        self.itunes_cache[key] = tracks
        return tracks

    def _reverse_lookup_album_from_song(self, item: dict, clean_album: str, norm_clean_album: str) -> list[dict]:
        attempts = self._reverse_attempts.get(norm_clean_album, 0)
        if attempts >= 2 or self.stop_event.is_set():
            return []
        self._reverse_attempts[norm_clean_album] = attempts + 1

        self._notify(tr("fetcher.reverse_lookup", album=clean_album, title=item["title"]))
        norm_title = normalize_text(item["title"])
        norm_simple = normalize_text(simplify_album_name(clean_album))

        query = f"{item['title']} {item['artist']}".strip()
        for country in self._itunes_country_sequence():
            if self.stop_event.is_set():
                return []
            params = urllib.parse.urlencode(
                {
                    "term": query,
                    "country": country,
                    "media": "music",
                    "entity": "song",
                    "limit": 10,
                }
            )
            data = self._http_get_json(f"https://itunes.apple.com/search?{params}", service="itunes")
            cands = []
            for row in (data or {}).get("results", []):
                cid = row.get("collectionId")
                if not cid or not row.get("trackNumber"):
                    continue
                t_pct = calc_match_percent(norm_title, normalize_text(row.get("trackName") or ""))
                nc = normalize_text(row.get("collectionName") or "")
                a_pct = calc_match_percent(norm_clean_album, nc)
                if norm_simple and norm_simple != norm_clean_album:
                    a_pct = max(a_pct, calc_match_percent(norm_simple, nc))
                if norm_clean_album and nc and (norm_clean_album in nc or nc in norm_clean_album):
                    a_pct = max(a_pct, 85.0)
                if t_pct >= 82.0 and a_pct >= 55.0:
                    cands.append((-a_pct, -t_pct, cid))

            if cands and not self.stop_event.is_set():
                cands.sort()
                best_cid = cands[0][2]
                tracks = self._fetch_itunes_collection_tracks(best_cid, country=country)
                if tracks:
                    self._add_tracks_to_pool(self.itunes_album_pool, norm_clean_album, tracks)
                    return tracks

        if self.stop_event.is_set():
            return []
        esc_title = _escape_lucene(item["title"])
        esc_artist = _escape_lucene(item["artist"])
        if not esc_title:
            return []
        q = f'recording:"{esc_title}" AND artist:"{esc_artist}"' if esc_artist else f'recording:"{esc_title}"'
        mb_params = urllib.parse.urlencode({"query": q, "fmt": "json", "limit": 8})
        mb_data = self._http_get_json(f"https://musicbrainz.org/ws/2/recording/?{mb_params}", service="mb")
        mb_cands = []
        for rec in (mb_data or {}).get("recordings", []):
            t_pct = calc_match_percent(norm_title, normalize_text(rec.get("title") or ""))
            if t_pct < 82.0:
                continue
            for rel in rec.get("releases") or []:
                rid = rel.get("id")
                rtitle = rel.get("title") or ""
                if not rid:
                    continue
                nr = normalize_text(rtitle)
                a_pct = calc_match_percent(norm_clean_album, nr)
                if norm_simple and norm_simple != norm_clean_album:
                    a_pct = max(a_pct, calc_match_percent(norm_simple, nr))
                if norm_clean_album and nr and (norm_clean_album in nr or nr in norm_clean_album):
                    a_pct = max(a_pct, 85.0)
                if a_pct >= 55.0:
                    rel_country = (rel.get("country") or "").upper()
                    if rel_country == self.preferred_country:
                        region_bonus = 3.0
                    elif rel_country == "XW":
                        region_bonus = 1.0
                    else:
                        region_bonus = 0.0
                    mb_cands.append((-(a_pct + region_bonus), -t_pct, rid))

        if mb_cands and not self.stop_event.is_set():
            mb_cands.sort()
            best_rid = mb_cands[0][2]
            tracks = self._fetch_mb_release_tracks(best_rid)
            if tracks:
                self._add_tracks_to_pool(self.mb_album_pool, norm_clean_album, tracks)
                return tracks

        return []

    def _run_fpcalc(self, file_path: Path) -> tuple[int, str] | None:
        if not self.fpcalc_path or not self.fpcalc_path.is_file():
            return None
        kwargs = {
            "capture_output": True,
            "text": True,
            "timeout": 25,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        try:
            proc = subprocess.run([str(self.fpcalc_path), "-json", str(file_path)], **kwargs)
            if proc.returncode != 0 or not proc.stdout:
                return None
            data = json.loads(proc.stdout)
            dur = int(round(float(data.get("duration") or 0)))
            fp = str(data.get("fingerprint") or "").strip()
            if dur > 0 and fp:
                return dur, fp
        except Exception:
            pass
        return None

    def _http_post_acoustid(self, duration: int, fingerprint: str) -> dict | None:
        if self.stop_event.is_set() or not self.acoustid_api_key:
            return None
        wait = 0.4 - (time.monotonic() - self._last_acoustid_req)
        if wait > 0:
            self._sleep_interruptible(wait)
        if self.stop_event.is_set():
            return None

        payload = urllib.parse.urlencode(
            {
                "client": self.acoustid_api_key,
                "meta": "recordings releases releasegroups",
                "duration": str(duration),
                "fingerprint": fingerprint,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            "https://api.acoustid.org/v2/lookup",
            data=payload,
            headers={
                "User-Agent": f"{APP_SHORT_NAME}/{APP_VERSION} ( {REPO_URL} )",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        try:
            self._last_acoustid_req = time.monotonic()
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and parsed.get("status") != "ok":
                err_msg = str((parsed.get("error") or {}).get("message") or parsed.get("status") or "Unknown error")
                if "invalid api key" in err_msg.lower() or "api key" in err_msg.lower():
                    self._notify(tr("fetcher.acoustid_invalid_key"))
                else:
                    self._notify(tr("fetcher.acoustid_err", err=err_msg))
            return parsed
        except urllib.error.HTTPError as e:
            self._notify(tr("fetcher.acoustid_http_err", code=e.code))
            return None
        except Exception:
            return None

    def _acoustid_lookup_album(self, item: dict, clean_album: str, norm_clean_album: str) -> list[dict]:
        if not self.acoustid_api_key or not self.fpcalc_path or self.stop_event.is_set():
            return []
        attempts = self._acoustid_attempts.get(norm_clean_album, 0)
        if attempts >= 2:
            return []
        self._acoustid_attempts[norm_clean_album] = attempts + 1

        self._notify(tr("fetcher.acoustid_fp", album=clean_album, title=item["title"]))
        fp_res = self._run_fpcalc(Path(item["path"]))
        if not fp_res or self.stop_event.is_set():
            return []

        duration, fingerprint = fp_res
        self._notify(tr("fetcher.acoustid_match", album=clean_album, title=item["title"]))
        data = self._http_post_acoustid(duration, fingerprint)
        if not data or data.get("status") != "ok":
            return []

        norm_simple = normalize_text(simplify_album_name(clean_album))
        release_cands: dict[str, tuple[float, float]] = {}

        for res in data.get("results") or []:
            ac_score = float(res.get("score") or 0.0)
            if ac_score < 0.5:
                continue
            for rec in res.get("recordings") or []:
                for rg in rec.get("releasegroups") or []:
                    for rel in rg.get("releases") or []:
                        rid = rel.get("id")
                        rtitle = rel.get("title") or rg.get("title") or ""
                        if not rid:
                            continue
                        nr = normalize_text(rtitle)
                        a_pct = calc_match_percent(norm_clean_album, nr)
                        if norm_simple and norm_simple != norm_clean_album:
                            a_pct = max(a_pct, calc_match_percent(norm_simple, nr))
                        if norm_clean_album and nr and (norm_clean_album in nr or nr in norm_clean_album):
                            a_pct = max(a_pct, 88.0)
                        prev = release_cands.get(rid)
                        cand_val = (a_pct, ac_score)
                        if prev is None or cand_val > prev:
                            release_cands[rid] = cand_val
                for rel in rec.get("releases") or []:
                    rid = rel.get("id")
                    rtitle = rel.get("title") or ""
                    if not rid:
                        continue
                    nr = normalize_text(rtitle)
                    a_pct = calc_match_percent(norm_clean_album, nr)
                    if norm_simple and norm_simple != norm_clean_album:
                        a_pct = max(a_pct, calc_match_percent(norm_simple, nr))
                    if norm_clean_album and nr and (norm_clean_album in nr or nr in norm_clean_album):
                        a_pct = max(a_pct, 88.0)
                    prev = release_cands.get(rid)
                    cand_val = (a_pct, ac_score)
                    if prev is None or cand_val > prev:
                        release_cands[rid] = cand_val

        if not release_cands or self.stop_event.is_set():
            return []

        sorted_rels = sorted(release_cands.items(), key=lambda kv: (-kv[1][0], -kv[1][1]))
        tracks: list[dict] = []
        for rid, (a_pct, ac_score) in sorted_rels[:2]:
            if self.stop_event.is_set():
                break
            if a_pct < 45.0 and ac_score < 0.85:
                continue
            tracks.extend(self._fetch_mb_release_tracks(rid))

        if tracks:
            self._add_tracks_to_pool(self.mb_album_pool, norm_clean_album, tracks)
        return tracks

    def set_album_queue_context(self, work_queue: list[dict]):
        self._album_items_map = {}
        self._unified_release_map = {}
        for it in work_queue:
            clean_alb, _ = parse_album_and_disc(it["album"])
            na = normalize_text(clean_alb)
            if na:
                self._album_items_map.setdefault(na, []).append(it)

    def _score_track_candidate(self, item: dict, t: dict, preferred_disc: int | None = None) -> tuple | None:
        norm_title = normalize_text(item["title"])
        item_len = item.get("length_sec")
        nt = t["norm_title"]
        if not norm_title or not nt:
            return None
        if nt == norm_title:
            pct = 100.0
        else:
            pct = calc_match_percent(norm_title, nt)
            if pct < 80.0 and (norm_title in nt or nt in norm_title) and min(len(norm_title), len(nt)) >= 4:
                pct = max(pct, 84.0)
        if pct < 80.0:
            return None
        disc_penalty = 0 if (preferred_disc is None or t.get("disc_no") == preferred_disc) else 1
        diff = abs(t["dur_sec"] - item_len) if (t["dur_sec"] is not None and item_len is not None) else 999.0
        quality = pct + max(0.0, 15.0 - min(15.0, diff))
        return (disc_penalty, -pct, diff, quality)

    def _resolve_unified_release(self, pool_name: str, norm_clean_album: str, pool_tracks: list[dict]) -> str | None:
        cache_key = (pool_name, norm_clean_album)
        cached = self._unified_release_map.get(cache_key)
        if cached is not None and cached[0] == len(pool_tracks):
            return cached[1]

        album_items = self._album_items_map.get(norm_clean_album) or []
        if not album_items or not pool_tracks:
            return None

        release_hits: dict[str, int] = {}
        release_quality: dict[str, float] = {}

        for it in album_items:
            _, p_disc = parse_album_and_disc(it["album"])
            best_by_rel: dict[str, float] = {}
            for t in pool_tracks:
                rid = t.get("release_id")
                if not rid:
                    continue
                sc = self._score_track_candidate(it, t, p_disc)
                if sc is None:
                    continue
                q = sc[3] - sc[0] * 5.0
                if rid not in best_by_rel or q > best_by_rel[rid]:
                    best_by_rel[rid] = q
            for rid, q in best_by_rel.items():
                release_hits[rid] = release_hits.get(rid, 0) + 1
                release_quality[rid] = release_quality.get(rid, 0.0) + q

        if not release_hits:
            self._unified_release_map[cache_key] = (len(pool_tracks), None)
            return None

        best_rid = max(release_hits.keys(), key=lambda rid: (release_hits[rid], release_quality.get(rid, 0.0)))
        self._unified_release_map[cache_key] = (len(pool_tracks), best_rid)
        return best_rid

    def _match_track_in_list(
        self,
        item: dict,
        tracks: list[dict],
        preferred_disc: int | None = None,
        preferred_release_id: str | None = None,
    ) -> dict | None:
        if not tracks or not normalize_text(item["title"]):
            return None

        matched = []
        for t in tracks:
            sc = self._score_track_candidate(item, t, preferred_disc)
            if sc is None:
                continue
            rel_penalty = 0 if (not preferred_release_id or t.get("release_id") == preferred_release_id) else 1
            matched.append((rel_penalty, sc[0], sc[1], sc[2], t))

        if not matched:
            return None
        matched.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
        best = matched[0][4]
        return {
            "track_no": best["track_no"],
            "track_count": best["track_count"],
            "disc_no": best["disc_no"],
            "disc_count": best["disc_count"],
        }

    def _match_from_pool(
        self,
        item: dict,
        norm_clean_album: str,
        pool_name: str,
        pool: dict[str, list[dict]],
        preferred_disc: int | None,
    ) -> dict | None:
        tracks = pool.get(norm_clean_album)
        if not tracks:
            return None
        preferred_rid = self._resolve_unified_release(pool_name, norm_clean_album, tracks)
        return self._match_track_in_list(item, tracks, preferred_disc, preferred_release_id=preferred_rid)

    def find_track_info(self, item: dict) -> dict | None:
        clean_album, preferred_disc = parse_album_and_disc(item["album"])
        norm_clean_album = normalize_text(clean_album)

        hit = self._match_from_pool(item, norm_clean_album, "mb", self.mb_album_pool, preferred_disc)
        if hit:
            return hit
        hit = self._match_from_pool(item, norm_clean_album, "itunes", self.itunes_album_pool, preferred_disc)
        if hit:
            return hit

        effective_artist = "" if norm_clean_album in self.multi_artist_albums else item["artist"]

        mb_tracks = self._get_mb_tracks_cached(clean_album, effective_artist)
        if mb_tracks:
            self._add_tracks_to_pool(self.mb_album_pool, norm_clean_album, mb_tracks)
            hit = self._match_from_pool(item, norm_clean_album, "mb", self.mb_album_pool, preferred_disc)
            if hit:
                return hit

        if self.stop_event.is_set():
            return None

        itunes_tracks = self._get_itunes_tracks_cached(clean_album, effective_artist)
        if itunes_tracks:
            self._add_tracks_to_pool(self.itunes_album_pool, norm_clean_album, itunes_tracks)
            hit = self._match_from_pool(item, norm_clean_album, "itunes", self.itunes_album_pool, preferred_disc)
            if hit:
                return hit

        if self.stop_event.is_set():
            return None

        rev_tracks = self._reverse_lookup_album_from_song(item, clean_album, norm_clean_album)
        if rev_tracks:
            hit = (
                self._match_from_pool(item, norm_clean_album, "mb", self.mb_album_pool, preferred_disc)
                or self._match_from_pool(item, norm_clean_album, "itunes", self.itunes_album_pool, preferred_disc)
            )
            if hit:
                return hit

        if self.stop_event.is_set():
            return None

        ac_tracks = self._acoustid_lookup_album(item, clean_album, norm_clean_album)
        if ac_tracks:
            return self._match_from_pool(item, norm_clean_album, "mb", self.mb_album_pool, preferred_disc)

        return None


class AboutDialog(tk.Toplevel):
    """バージョン情報・サードパーティライセンス表示ダイアログ"""

    def __init__(self, parent: tk.Misc):
        super().__init__(parent)
        self.title(tr("about_dlg.title"))
        self.geometry("660x480")
        self.minsize(540, 380)
        self.transient(parent)
        self.grab_set()

        body = ttk.Frame(self, padding=14)
        body.pack(fill=tk.BOTH, expand=True)

        ttk.Label(
            body,
            text=f"{APP_NAME} v{APP_VERSION}",
            font=("", 11, "bold"),
        ).pack(anchor=tk.W, pady=(0, 2))

        ttk.Label(body, text="Copyright (C) 2026 SaSa1117").pack(anchor=tk.W, pady=(0, 2))
        ttk.Label(body, text=tr("app.subtitle")).pack(anchor=tk.W, pady=(0, 4))
        ttk.Label(body, text=tr("about.app_license")).pack(anchor=tk.W, pady=(0, 10))
        ttk.Label(body, text=tr("about.notices_lbl")).pack(anchor=tk.W, pady=(0, 4))

        text_frame = ttk.Frame(body)
        text_frame.pack(fill=tk.BOTH, expand=True, pady=(0, 10))

        self.txt_notices = tk.Text(text_frame, wrap=tk.WORD, height=16)
        scroll = ttk.Scrollbar(text_frame, orient=tk.VERTICAL, command=self.txt_notices.yview)
        self.txt_notices.configure(yscrollcommand=scroll.set)
        self.txt_notices.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)

        notices_path = find_resource_path("THIRD-PARTY-NOTICES.txt")
        if notices_path and notices_path.is_file():
            try:
                content = notices_path.read_text(encoding="utf-8", errors="replace")
            except Exception:
                content = _BUILTIN_NOTICES_FALLBACK
        else:
            content = _BUILTIN_NOTICES_FALLBACK

        self.txt_notices.insert("1.0", content)
        self.txt_notices.configure(state="disabled")

        btn_bar = ttk.Frame(body)
        btn_bar.pack(fill=tk.X)

        ttk.Button(btn_bar, text=tr("about.open_folder"), command=self._open_licenses_location).pack(side=tk.LEFT)
        ttk.Button(btn_bar, text=tr("btn.close"), command=self.destroy).pack(side=tk.RIGHT)

        self.bind("<Escape>", lambda e: self.destroy())
        self.protocol("WM_DELETE_WINDOW", self.destroy)

        self.update_idletasks()
        px = parent.winfo_rootx() + (parent.winfo_width() - self.winfo_width()) // 2
        py = parent.winfo_rooty() + (parent.winfo_height() - self.winfo_height()) // 2
        self.geometry(f"+{max(0, px)}+{max(0, py)}")

    def _open_licenses_location(self):
        target = (
            find_resource_path("licenses")
            or find_resource_path("THIRD-PARTY-NOTICES.txt")
            or find_resource_path("LICENSE.txt")
            or get_app_dir()
        )
        try:
            if target.is_file():
                target = target.parent
            os.startfile(str(target))
        except Exception:
            pass


class AcoustIDSettingsDialog(tk.Toplevel):
    """AcoustID アプリ用 APIキー（任意）の設定ダイアログ"""

    def __init__(self, parent: tk.Misc, current_key: str, fpcalc_path: Path | None):
        super().__init__(parent)
        self.title(tr("acoustid_dlg.title"))
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        self.result: str | None = None

        body = ttk.Frame(self, padding=16)
        body.pack(fill=tk.BOTH, expand=True)

        ttk.Label(body, text=tr("acoustid.desc1"), wraplength=460, justify=tk.LEFT).grid(
            row=0, column=0, columnspan=2, sticky=tk.W, pady=(0, 4)
        )
        ttk.Label(body, text=tr("acoustid.desc2"), foreground="#b71c1c", wraplength=460, justify=tk.LEFT).grid(
            row=1, column=0, columnspan=2, sticky=tk.W, pady=(0, 6)
        )
        ttk.Label(body, text=tr("acoustid.desc3"), foreground="#555555", wraplength=460, justify=tk.LEFT).grid(
            row=2, column=0, columnspan=2, sticky=tk.W, pady=(0, 10)
        )

        fp_text = tr("acoustid.fpcalc_ok", name=fpcalc_path.name) if fpcalc_path else tr("acoustid.fpcalc_ng")
        fp_color = "#1b5e20" if fpcalc_path else "#b71c1c"
        ttk.Label(body, text=fp_text, foreground=fp_color).grid(
            row=3, column=0, columnspan=2, sticky=tk.W, pady=(0, 10)
        )

        ttk.Label(body, text=tr("acoustid.api_key_lbl")).grid(row=4, column=0, sticky=tk.W, padx=(0, 8), pady=(0, 8))
        self.var_key = tk.StringVar(value=current_key)
        self.ent_key = ttk.Entry(body, textvariable=self.var_key, width=36)
        self.ent_key.grid(row=4, column=1, sticky=tk.EW, pady=(0, 8))

        link_bar = ttk.Frame(body)
        link_bar.grid(row=5, column=0, columnspan=2, sticky=tk.W, pady=(0, 12))
        ttk.Button(
            link_bar,
            text=tr("acoustid.register_btn"),
            command=lambda: webbrowser.open(ACOUSTID_REGISTER_URL),
        ).pack(side=tk.LEFT)

        btn_bar = ttk.Frame(body)
        btn_bar.grid(row=6, column=0, columnspan=2, sticky=tk.E)
        ttk.Button(btn_bar, text=tr("btn.save"), command=self._on_save).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(btn_bar, text=tr("btn.clear"), command=self._on_clear).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(btn_bar, text=tr("btn.cancel"), command=self._on_cancel).pack(side=tk.LEFT)

        self.bind("<Return>", lambda e: self._on_save())
        self.bind("<Escape>", lambda e: self._on_cancel())
        self.protocol("WM_DELETE_WINDOW", self._on_cancel)

        self.update_idletasks()
        px = parent.winfo_rootx() + (parent.winfo_width() - self.winfo_width()) // 2
        py = parent.winfo_rooty() + (parent.winfo_height() - self.winfo_height()) // 2
        self.geometry(f"+{max(0, px)}+{max(0, py)}")
        self.ent_key.focus_set()

    def _on_save(self):
        self.result = self.var_key.get().strip()
        self.destroy()

    def _on_clear(self):
        self.var_key.set("")

    def _on_cancel(self):
        self.result = None
        self.destroy()


class SettingsDialog(tk.Toplevel):
    """表示言語・検索する国と地域・AcoustID設定ダイアログ"""

    def __init__(self, parent: tk.Misc, current_lang: str, current_region: str, current_api_key: str):
        super().__init__(parent)
        self.title(tr("settings_dlg.title"))
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        self.initial_lang = current_lang
        self.initial_region = current_region
        self.api_key = current_api_key
        self.saved = False
        self.restart_required = False
        self.new_api_key = current_api_key

        body = ttk.Frame(self, padding=16)
        body.pack(fill=tk.BOTH, expand=True)

        ttk.Label(body, text=tr("settings.ui_lang")).grid(row=0, column=0, sticky=tk.W, padx=(0, 10), pady=(0, 10))
        self._lang_codes = [code for code, _ in SUPPORTED_LANGUAGES]
        lang_labels = [f"{name} ({code})" for code, name in SUPPORTED_LANGUAGES]
        self.cmb_lang = ttk.Combobox(body, values=lang_labels, state="readonly", width=28)
        lang_idx = self._lang_codes.index(current_lang) if current_lang in self._lang_codes else 0
        self.cmb_lang.current(lang_idx)
        self.cmb_lang.grid(row=0, column=1, sticky=tk.EW, pady=(0, 10))

        ttk.Label(body, text=tr("settings.search_region")).grid(row=1, column=0, sticky=tk.W, padx=(0, 10), pady=(0, 4))
        self._region_codes = list(SUPPORTED_REGIONS)
        region_labels = [f"{code} - {tr(f'region.{code}')}" for code in self._region_codes]
        self.cmb_region = ttk.Combobox(body, values=region_labels, state="readonly", width=28)
        reg_idx = self._region_codes.index(current_region) if current_region in self._region_codes else 0
        self.cmb_region.current(reg_idx)
        self.cmb_region.grid(row=1, column=1, sticky=tk.EW, pady=(0, 4))

        ttk.Label(body, text=tr("settings.region_hint"), foreground="#555555", wraplength=420, justify=tk.LEFT).grid(
            row=2, column=0, columnspan=2, sticky=tk.W, pady=(0, 12)
        )

        ttk.Label(body, text="AcoustID:").grid(row=3, column=0, sticky=tk.W, padx=(0, 10), pady=(0, 12))
        ac_frame = ttk.Frame(body)
        ac_frame.grid(row=3, column=1, sticky=tk.EW, pady=(0, 12))
        self.btn_acoustid = ttk.Button(ac_frame, text=self._acoustid_lbl(), command=self._open_acoustid)
        self.btn_acoustid.pack(side=tk.LEFT)

        btn_bar = ttk.Frame(body)
        btn_bar.grid(row=4, column=0, columnspan=2, sticky=tk.E)
        ttk.Button(btn_bar, text=tr("btn.save"), command=self._on_save).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(btn_bar, text=tr("btn.cancel"), command=self._on_cancel).pack(side=tk.LEFT)

        self.bind("<Return>", lambda e: self._on_save())
        self.bind("<Escape>", lambda e: self._on_cancel())
        self.protocol("WM_DELETE_WINDOW", self._on_cancel)

        self.update_idletasks()
        px = parent.winfo_rootx() + (parent.winfo_width() - self.winfo_width()) // 2
        py = parent.winfo_rooty() + (parent.winfo_height() - self.winfo_height()) // 2
        self.geometry(f"+{max(0, px)}+{max(0, py)}")

    def _acoustid_lbl(self) -> str:
        fp = find_fpcalc_path()
        return tr("btn.acoustid_on") if (self.api_key and fp) else tr("btn.acoustid_opt")

    def _open_acoustid(self):
        fp = find_fpcalc_path()
        dlg = AcoustIDSettingsDialog(self, self.api_key, fp)
        self.wait_window(dlg)
        if dlg.result is not None:
            self.api_key = dlg.result
            self.btn_acoustid.config(text=self._acoustid_lbl())

    def _on_save(self):
        sel_lang = self._lang_codes[self.cmb_lang.current()]
        sel_region = self._region_codes[self.cmb_region.current()]

        cfg = load_app_config()
        cfg["language"] = sel_lang
        cfg["region"] = sel_region
        cfg["acoustid_api_key"] = self.api_key

        ok, err = save_app_config(cfg)
        if not ok:
            messagebox.showerror(
                tr("msg.config_save_err_title"),
                tr("msg.config_save_err_body", err=err or "Unknown"),
                parent=self,
            )
            return

        self.saved = True
        self.new_api_key = self.api_key
        self.restart_required = (sel_lang != self.initial_lang or sel_region != self.initial_region)
        if self.restart_required:
            messagebox.showinfo(tr("settings.restart_notice_title"), tr("settings.restart_notice_body"), parent=self)
        self.destroy()

    def _on_cancel(self):
        self.saved = False
        self.destroy()


class TrackNumberWindow(tk.Toplevel):
    """アルバム名からインターネット経由でトラック番号を自動・手動付与する別画面"""

    def __init__(self, parent: tk.Tk, folder_path: Path, region: str):
        super().__init__(parent)
        self.title(f"{APP_SHORT_NAME} - {tr('track.title')}")
        self.geometry("1360x760")
        self.transient(parent)

        self.folder_path = folder_path
        self.region = (region or "JP").strip().upper()
        self.target_items: list[dict] = []
        self.confirmed_items: list[dict] = []
        self.failed_items: list[dict] = []

        self.is_scanning = False
        self.is_running = False
        self.stop_event = threading.Event()
        self.fetcher: TrackMetadataFetcher | None = None
        self.fpcalc_path: Path | None = find_fpcalc_path()
        _, _, self.acoustid_api_key = get_effective_settings()
        self._ui_queue: queue.Queue = queue.Queue()
        self._ui_pump_job: str | None = None
        self._closing = False

        self._build_ui()
        self._apply_min_size()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._start_ui_pump()
        self.start_scan()

    def _build_ui(self):
        self.top_bar = ttk.Frame(self, padding=8)
        self.top_bar.pack(fill=tk.X)

        self.lbl_folder = ttk.Label(
            self.top_bar,
            text=tr("track.folder_lbl", name=self.folder_path.name),
            relief=tk.SUNKEN,
            anchor=tk.W,
            padding=(6, 2),
        )
        self.lbl_folder.pack(side=tk.LEFT, padx=(0, 10))

        self.lbl_region = ttk.Label(
            self.top_bar,
            text=tr("track.region_lbl", region=self.region),
            relief=tk.SUNKEN,
            anchor=tk.W,
            padding=(6, 2),
        )
        self.lbl_region.pack(side=tk.LEFT, padx=(0, 10))

        self.btn_reload = ttk.Button(self.top_bar, text=tr("btn.rescan"), command=self.start_scan)
        self.btn_reload.pack(side=tk.LEFT, padx=(0, 8))

        self.btn_acoustid = ttk.Button(
            self.top_bar,
            text=self._acoustid_btn_label(),
            command=self.open_acoustid_settings,
        )
        self.btn_acoustid.pack(side=tk.LEFT, padx=(0, 10))

        self.progress = ttk.Progressbar(self.top_bar, mode="determinate", length=200)
        self.progress.pack(side=tk.LEFT, padx=(0, 10))

        main_pane = ttk.PanedWindow(self, orient=tk.HORIZONTAL)
        main_pane.pack(fill=tk.BOTH, expand=True, padx=8, pady=(0, 4))

        left_frame = ttk.LabelFrame(main_pane, text=tr("track.frame_left"), padding=6)
        main_pane.add(left_frame, weight=5)

        left_info_bar = ttk.Frame(left_frame)
        left_info_bar.pack(fill=tk.X, pady=(0, 4))
        self.lbl_left_count = ttk.Label(left_info_bar, text=tr("lbl.target_count", count=0))
        self.lbl_left_count.pack(side=tk.LEFT)

        left_tree_frame = ttk.Frame(left_frame)
        left_tree_frame.pack(fill=tk.BOTH, expand=True)

        left_cols = ("album", "title", "artist", "file")
        self.tree_left = ttk.Treeview(left_tree_frame, columns=left_cols, show="headings", selectmode="browse")
        self.tree_left.heading("album", text=tr("col.album"))
        self.tree_left.heading("title", text=tr("col.title"))
        self.tree_left.heading("artist", text=tr("col.artist"))
        self.tree_left.heading("file", text=tr("col.file"))
        self.tree_left.column("album", width=180, minwidth=100, anchor=tk.W)
        self.tree_left.column("title", width=175, minwidth=100, anchor=tk.W)
        self.tree_left.column("artist", width=130, minwidth=80, anchor=tk.W)
        self.tree_left.column("file", width=140, minwidth=90, anchor=tk.W)

        left_scroll = ttk.Scrollbar(left_tree_frame, orient=tk.VERTICAL, command=self.tree_left.yview)
        self.tree_left.configure(yscrollcommand=left_scroll.set)
        self.tree_left.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        left_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        right_frame = ttk.Frame(main_pane, padding=(6, 0, 0, 0))
        main_pane.add(right_frame, weight=6)

        done_frame = ttk.LabelFrame(right_frame, text=tr("track.frame_done"), padding=6)
        done_frame.pack(fill=tk.BOTH, expand=True)

        done_info_bar = ttk.Frame(done_frame)
        done_info_bar.pack(fill=tk.X, pady=(0, 4))
        self.lbl_done_count = ttk.Label(done_info_bar, text=tr("track.confirmed_count", count=0))
        self.lbl_done_count.pack(side=tk.LEFT)

        done_tree_frame = ttk.Frame(done_frame)
        done_tree_frame.pack(fill=tk.BOTH, expand=True)

        done_cols = ("title", "album", "artist", "track", "disc")
        self.tree_done = ttk.Treeview(done_tree_frame, columns=done_cols, show="headings", selectmode="browse")
        self.tree_done.heading("title", text=tr("col.title"))
        self.tree_done.heading("album", text=tr("col.album"))
        self.tree_done.heading("artist", text=tr("col.artist"))
        self.tree_done.heading("track", text=tr("col.track"))
        self.tree_done.heading("disc", text=tr("col.disc"))
        self.tree_done.column("title", width=180, minwidth=95, anchor=tk.W)
        self.tree_done.column("album", width=180, minwidth=95, anchor=tk.W)
        self.tree_done.column("artist", width=125, minwidth=80, anchor=tk.W)
        self.tree_done.column("track", width=72, minwidth=62, anchor=tk.CENTER)
        self.tree_done.column("disc", width=68, minwidth=58, anchor=tk.CENTER)

        done_scroll = ttk.Scrollbar(done_tree_frame, orient=tk.VERTICAL, command=self.tree_done.yview)
        self.tree_done.configure(yscrollcommand=done_scroll.set)
        self.tree_done.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        done_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        self.mid_bar = ttk.Frame(right_frame, padding=(2, 8))
        self.mid_bar.pack(fill=tk.X)

        self.btn_start = ttk.Button(self.mid_bar, text=tr("btn.start"), command=self.toggle_auto_fetch)
        self.btn_start.pack(side=tk.LEFT)

        spacer = ttk.Frame(self.mid_bar, width=24)
        spacer.pack(side=tk.LEFT, fill=tk.X, expand=True)

        self.btn_delete_track = ttk.Button(
            self.mid_bar,
            text=tr("btn.delete_track"),
            command=self.delete_selected_track_number,
        )
        self.btn_delete_track.pack(side=tk.RIGHT)

        fail_frame = ttk.LabelFrame(right_frame, text=tr("track.frame_fail"), padding=6)
        fail_frame.pack(fill=tk.BOTH, expand=True)

        fail_info_bar = ttk.Frame(fail_frame)
        fail_info_bar.pack(fill=tk.X, pady=(0, 4))
        self.lbl_fail_count = ttk.Label(fail_info_bar, text=tr("track.failed_count", count=0))
        self.lbl_fail_count.pack(side=tk.LEFT)

        fail_tree_frame = ttk.Frame(fail_frame)
        fail_tree_frame.pack(fill=tk.BOTH, expand=True)

        fail_cols = ("title", "album", "artist")
        self.tree_fail = ttk.Treeview(fail_tree_frame, columns=fail_cols, show="headings", selectmode="browse")
        self.tree_fail.heading("title", text=tr("col.title"))
        self.tree_fail.heading("album", text=tr("col.album"))
        self.tree_fail.heading("artist", text=tr("col.artist"))
        self.tree_fail.column("title", width=210, minwidth=100, anchor=tk.W)
        self.tree_fail.column("album", width=210, minwidth=100, anchor=tk.W)
        self.tree_fail.column("artist", width=150, minwidth=80, anchor=tk.W)

        fail_scroll = ttk.Scrollbar(fail_tree_frame, orient=tk.VERTICAL, command=self.tree_fail.yview)
        self.tree_fail.configure(yscrollcommand=fail_scroll.set)
        self.tree_fail.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        fail_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.tree_fail.bind("<<TreeviewSelect>>", self._on_fail_select)

        self.manual_bar = ttk.Frame(fail_frame, padding=(0, 8, 0, 0))
        self.manual_bar.pack(fill=tk.X)

        ttk.Label(self.manual_bar, text=tr("track.lbl_track")).pack(side=tk.LEFT, padx=(0, 3))
        self.var_track_no = tk.StringVar()
        self.ent_track_no = ttk.Entry(self.manual_bar, textvariable=self.var_track_no, width=5, justify=tk.RIGHT)
        self.ent_track_no.pack(side=tk.LEFT)

        ttk.Label(self.manual_bar, text=tr("track.lbl_total_tracks")).pack(side=tk.LEFT, padx=(4, 3))
        self.var_total_tracks = tk.StringVar()
        self.ent_total_tracks = ttk.Entry(self.manual_bar, textvariable=self.var_total_tracks, width=5, justify=tk.RIGHT)
        self.ent_total_tracks.pack(side=tk.LEFT, padx=(0, 12))

        ttk.Label(self.manual_bar, text=tr("track.lbl_disc")).pack(side=tk.LEFT, padx=(0, 3))
        self.var_disc_no = tk.StringVar()
        self.ent_disc_no = ttk.Entry(self.manual_bar, textvariable=self.var_disc_no, width=4, justify=tk.RIGHT)
        self.ent_disc_no.pack(side=tk.LEFT)

        ttk.Label(self.manual_bar, text=tr("track.lbl_total_discs")).pack(side=tk.LEFT, padx=(4, 3))
        self.var_total_discs = tk.StringVar()
        self.ent_total_discs = ttk.Entry(self.manual_bar, textvariable=self.var_total_discs, width=4, justify=tk.RIGHT)
        self.ent_total_discs.pack(side=tk.LEFT, padx=(0, 12))

        self.btn_manual_apply = ttk.Button(
            self.manual_bar,
            text=f"{tr('btn.manual_apply')} (Enter)",
            command=self.apply_manual_track,
        )
        self.btn_manual_apply.pack(side=tk.RIGHT)

        for ent in (self.ent_track_no, self.ent_total_tracks, self.ent_disc_no, self.ent_total_discs):
            ent.bind("<Return>", lambda e: self.apply_manual_track())

        status_bar = ttk.Frame(self, relief=tk.SUNKEN, padding=(8, 3))
        status_bar.pack(fill=tk.X, side=tk.BOTTOM)
        self.lbl_status = ttk.Label(status_bar, text=tr("track.status_wait"), anchor=tk.W)
        self.lbl_status.pack(fill=tk.X)

    def _start_ui_pump(self):
        if self._closing or self._ui_pump_job is not None:
            return
        self._ui_pump_job = self.after(30, self._drain_ui_queue)

    def _enqueue_ui(self, fn, *args, **kwargs):
        if not self._closing:
            self._ui_queue.put((fn, args, kwargs))

    def _drain_ui_queue(self):
        self._ui_pump_job = None
        if self._closing:
            return
        processed = 0
        while processed < 100:
            try:
                fn, args, kwargs = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            processed += 1
            try:
                if self.winfo_exists():
                    fn(*args, **kwargs)
            except Exception:
                pass
        if not self._closing:
            self._ui_pump_job = self.after(30, self._drain_ui_queue)

    def _acoustid_btn_label(self) -> str:
        if self.acoustid_api_key and self.fpcalc_path:
            return tr("btn.acoustid_on")
        return tr("btn.acoustid_opt")

    def open_acoustid_settings(self):
        if self.is_scanning or self.is_running:
            return
        self.fpcalc_path = find_fpcalc_path()
        dlg = AcoustIDSettingsDialog(self, self.acoustid_api_key, self.fpcalc_path)
        self.wait_window(dlg)
        if dlg.result is None:
            return
        self.acoustid_api_key = dlg.result
        cfg = load_app_config()
        cfg["acoustid_api_key"] = self.acoustid_api_key
        ok, err = save_app_config(cfg)
        if not ok:
            messagebox.showerror(
                tr("msg.config_save_err_title"),
                tr("msg.config_save_err_body", err=err or "Unknown"),
                parent=self,
            )
            return
        self.btn_acoustid.config(text=self._acoustid_btn_label())
        if self.acoustid_api_key and self.fpcalc_path:
            self.lbl_status.config(text=tr("track.status_acoustid_on"))
        elif self.acoustid_api_key and not self.fpcalc_path:
            self.lbl_status.config(text=tr("track.status_acoustid_nofp"))
        else:
            self.lbl_status.config(text=tr("track.status_acoustid_off"))

    def _apply_min_size(self):
        self.update_idletasks()
        right_min = max(self.manual_bar.winfo_reqwidth(), self.mid_bar.winfo_reqwidth(), 640) + 32
        raw_min_w = max(420 + right_min, self.top_bar.winfo_reqwidth() + 24, 1140)
        screen_w = max(960, self.winfo_screenwidth() - 80)
        min_w = min(raw_min_w, screen_w)
        self.minsize(min_w, 600)

    def start_scan(self):
        if self.is_scanning or self.is_running:
            return
        self.is_scanning = True
        self.stop_event.clear()
        self.btn_reload.config(state="disabled")
        self.btn_start.config(state="disabled")
        self.btn_delete_track.config(state="disabled")
        self.btn_manual_apply.config(state="disabled")
        self.progress["value"] = 0
        self.lbl_status.config(text=tr("track.status_loading"))

        threading.Thread(target=self._scan_worker, daemon=True).start()

    def _scan_worker(self):
        total = 0
        targets: list[dict] = []
        err_msg: str | None = None
        try:
            if not self.folder_path.exists() or not self.folder_path.is_dir():
                raise FileNotFoundError(tr("err.folder_not_found", path=str(self.folder_path)))
            audio_files = sorted(
                [p for p in self.folder_path.iterdir() if p.is_file() and p.suffix.lower() in (".mp3", ".m4a", ".mp4")]
            )
            total = len(audio_files)

            def _safe_read(fp: Path):
                try:
                    return read_track_audio_info(fp)
                except Exception:
                    return None

            done = 0
            with ThreadPoolExecutor(max_workers=8) as executor:
                futures = [executor.submit(_safe_read, fp) for fp in audio_files]
                for fut in as_completed(futures):
                    if self.stop_event.is_set() or self._closing:
                        break
                    info = fut.result()
                    if info and info["title"] and info["album"] and info["artist"] and not info["has_track"]:
                        targets.append(info)
                    done += 1
                    if done % 100 == 0 or done == total:
                        self._enqueue_ui(self._update_scan_progress, done, total)

            targets.sort(key=lambda x: (x["album"].lower(), x["title"].lower(), x["name"].lower()))
        except Exception as e:
            err_msg = str(e)
        finally:
            self._enqueue_ui(self._finish_scan, total, targets, err_msg)

    def _update_scan_progress(self, current: int, total: int):
        if total > 0:
            self.progress["value"] = (current / total) * 100
        self.lbl_status.config(text=tr("track.status_loading_prog", current=current, total=total))

    def _finish_scan(self, total: int, targets: list[dict], err_msg: str | None = None):
        self.is_scanning = False
        self.target_items = targets
        self.confirmed_items = []
        self.failed_items = []

        self._refresh_left_view()
        self._refresh_done_view()
        self._refresh_fail_view()

        self.progress["value"] = 100
        self.btn_reload.config(state="normal")
        self.btn_start.config(state="normal")
        self.btn_delete_track.config(state="normal")
        self.btn_manual_apply.config(state="normal")
        if err_msg:
            self.lbl_status.config(text=tr("track.status_scan_err", err=err_msg))
        else:
            self.lbl_status.config(text=tr("track.status_scan_done", total=total, count=len(targets)))

    def _refresh_left_view(self):
        self.tree_left.delete(*self.tree_left.get_children())
        for idx, item in enumerate(self.target_items):
            self.tree_left.insert(
                "",
                tk.END,
                iid=str(idx),
                values=(item["album"], item["title"], item["artist"], item["name"]),
            )
        self.lbl_left_count.config(text=tr("lbl.target_count", count=len(self.target_items)))

    def _refresh_done_view(self):
        self.tree_done.delete(*self.tree_done.get_children())
        for idx, item in enumerate(self.confirmed_items):
            self.tree_done.insert(
                "",
                tk.END,
                iid=str(idx),
                values=(item["title"], item["album"], item["artist"], item["track_disp"], item["disc_disp"]),
            )
        if self.confirmed_items:
            self.tree_done.see(str(len(self.confirmed_items) - 1))
        self.lbl_done_count.config(text=tr("track.confirmed_count", count=len(self.confirmed_items)))

    def _refresh_fail_view(self):
        self.tree_fail.delete(*self.tree_fail.get_children())
        for idx, item in enumerate(self.failed_items):
            self.tree_fail.insert(
                "",
                tk.END,
                iid=str(idx),
                values=(item["title"], item["album"], item["artist"]),
            )
        if self.failed_items:
            self.tree_fail.see(str(len(self.failed_items) - 1))
        self.lbl_fail_count.config(text=tr("track.failed_count", count=len(self.failed_items)))

    def toggle_auto_fetch(self):
        if self.is_scanning:
            return
        if self.is_running:
            self.stop_event.set()
            self.btn_start.config(state="disabled")
            self.lbl_status.config(text=tr("track.status_stopping"))
            return

        if not self.target_items:
            messagebox.showinfo(tr("msg.no_target_title"), tr("track.msg_no_left"), parent=self)
            return

        self.is_running = True
        self.stop_event.clear()
        self.btn_start.config(text=tr("btn.stop_short"))
        self.btn_reload.config(state="disabled")
        self.btn_delete_track.config(state="disabled")
        self.btn_manual_apply.config(state="disabled")
        self.progress["value"] = 0

        def _status_cb(msg: str):
            self._enqueue_ui(self.lbl_status.config, text=msg)

        work_queue = list(self.target_items)
        album_artists: dict[str, set[str]] = {}
        for it in work_queue:
            clean_alb, _ = parse_album_and_disc(it["album"])
            na = normalize_text(clean_alb)
            if na:
                album_artists.setdefault(na, set()).add(normalize_text(it["artist"]))
        multi_artist_albums = {na for na, arts in album_artists.items() if len(arts) >= 2}

        self.fpcalc_path = find_fpcalc_path()
        _, _, self.acoustid_api_key = get_effective_settings()
        self.fetcher = TrackMetadataFetcher(
            self.stop_event,
            status_callback=_status_cb,
            multi_artist_albums=multi_artist_albums,
            acoustid_api_key=self.acoustid_api_key,
            fpcalc_path=self.fpcalc_path,
            preferred_country=self.region,
        )
        self.fetcher.set_album_queue_context(work_queue)
        threading.Thread(target=self._auto_fetch_worker, args=(work_queue,), daemon=True).start()

    def _auto_fetch_worker(self, work_queue: list[dict]):
        total = len(work_queue)
        processed = 0
        ok_count = 0
        fail_count = 0
        err_msg: str | None = None

        try:
            for item in work_queue:
                if self.stop_event.is_set() or self._closing:
                    break

                self._enqueue_ui(
                    self.lbl_status.config,
                    text=tr(
                        "track.status_matching",
                        idx=processed + 1,
                        total=total,
                        album=item["album"],
                        title=item["title"],
                        ok=ok_count,
                        fail=fail_count,
                    ),
                )

                info = self.fetcher.find_track_info(item) if self.fetcher else None
                if self.stop_event.is_set() or self._closing:
                    break

                success = False
                track_disp = ""
                disc_disp = ""
                if info and info.get("track_no", 0) > 0:
                    t_no = info["track_no"]
                    t_tot = info.get("track_count") or None
                    d_no = info.get("disc_no") or None
                    d_tot = info.get("disc_count") or None
                    try:
                        write_track_tags(Path(item["path"]), t_no, t_tot, d_no, d_tot)
                        track_disp = format_track_pair(t_no, t_tot)
                        disc_disp = format_track_pair(d_no, d_tot) if d_no else ""
                        success = True
                    except Exception:
                        success = False

                processed += 1
                if success:
                    ok_count += 1
                else:
                    fail_count += 1

                self._enqueue_ui(
                    self._on_auto_fetch_step,
                    item["path"],
                    success,
                    track_disp,
                    disc_disp,
                    processed,
                    total,
                    ok_count,
                    fail_count,
                )
        except Exception as e:
            err_msg = str(e)
        finally:
            self._enqueue_ui(
                self._finish_auto_fetch,
                processed,
                total,
                ok_count,
                fail_count,
                self.stop_event.is_set(),
                err_msg,
            )

    def _on_auto_fetch_step(
        self,
        item_path: str,
        success: bool,
        track_disp: str,
        disc_disp: str,
        processed: int,
        total: int,
        ok_count: int,
        fail_count: int,
    ):
        found_idx = None
        for idx, it in enumerate(self.target_items):
            if it["path"] == item_path:
                found_idx = idx
                break
        if found_idx is None:
            return

        item = self.target_items.pop(found_idx)
        left_children = self.tree_left.get_children()
        if found_idx < len(left_children):
            self.tree_left.delete(left_children[found_idx])
        self.lbl_left_count.config(text=tr("lbl.target_count", count=len(self.target_items)))

        if success:
            item["has_track"] = True
            item["track_disp"] = track_disp
            item["disc_disp"] = disc_disp
            self.confirmed_items.append(item)
            new_iid = f"d_{len(self.confirmed_items) - 1}_{processed}"
            self.tree_done.insert(
                "",
                tk.END,
                iid=new_iid,
                values=(item["title"], item["album"], item["artist"], item["track_disp"], item["disc_disp"]),
            )
            self.tree_done.see(new_iid)
            self.lbl_done_count.config(text=tr("track.confirmed_count", count=len(self.confirmed_items)))
        else:
            self.failed_items.append(item)
            new_iid = f"f_{len(self.failed_items) - 1}_{processed}"
            self.tree_fail.insert(
                "",
                tk.END,
                iid=new_iid,
                values=(item["title"], item["album"], item["artist"]),
            )
            self.tree_fail.see(new_iid)
            self.lbl_fail_count.config(text=tr("track.failed_count", count=len(self.failed_items)))

        if total > 0:
            self.progress["value"] = (processed / total) * 100
        self.lbl_status.config(
            text=tr("track.status_step", processed=processed, total=total, ok=ok_count, fail=fail_count)
        )

    def _finish_auto_fetch(
        self,
        processed: int,
        total: int,
        ok_count: int,
        fail_count: int,
        was_stopped: bool,
        err_msg: str | None = None,
    ):
        self.is_running = False
        self.btn_start.config(text=tr("btn.start"), state="normal")
        self.btn_reload.config(state="normal")
        self.btn_delete_track.config(state="normal")
        self.btn_manual_apply.config(state="normal")

        self._refresh_left_view()
        self._refresh_done_view()
        self._refresh_fail_view()

        if err_msg:
            self.lbl_status.config(
                text=tr(
                    "track.status_err_done",
                    err=err_msg,
                    processed=processed,
                    total=total,
                    ok=ok_count,
                    fail=fail_count,
                )
            )
        else:
            key = "track.status_aborted" if was_stopped else "track.status_finished"
            self.lbl_status.config(
                text=tr(
                    key,
                    processed=processed,
                    total=total,
                    ok=ok_count,
                    fail=fail_count,
                    rem=len(self.target_items),
                )
            )

    def delete_selected_track_number(self):
        if self.is_scanning or self.is_running:
            return
        sel = self.tree_done.selection()
        if not sel:
            messagebox.showwarning(tr("msg.unselected_title"), tr("track.msg_select_done"), parent=self)
            return

        try:
            d_idx = int(sel[0])
        except ValueError:
            d_idx = self.tree_done.index(sel[0])

        if not (0 <= d_idx < len(self.confirmed_items)):
            return

        item = self.confirmed_items[d_idx]
        try:
            delete_track_tags(Path(item["path"]))
        except Exception as e:
            messagebox.showerror(tr("msg.del_err_title"), tr("track.msg_del_err", err=e), parent=self)
            return

        removed = self.confirmed_items.pop(d_idx)
        removed["has_track"] = False
        removed["track_disp"] = ""
        removed["disc_disp"] = ""
        self.target_items.append(removed)
        self.target_items.sort(key=lambda x: (x["album"].lower(), x["title"].lower(), x["name"].lower()))

        self._refresh_done_view()
        self._refresh_left_view()
        self.lbl_status.config(text=tr("track.status_deleted", title=removed["title"]))

    def _on_fail_select(self, event=None):
        sel = self.tree_fail.selection()
        if not sel:
            return
        self.ent_track_no.focus_set()
        self.ent_track_no.select_range(0, tk.END)

    def _parse_positive_int(self, text: str, allow_empty: bool = False) -> int | None:
        s = text.strip()
        if not s:
            if allow_empty:
                return None
            raise ValueError("empty")
        val = int(s)
        if val <= 0:
            raise ValueError("non-positive")
        return val

    def apply_manual_track(self):
        if self.is_scanning or self.is_running:
            return
        sel = self.tree_fail.selection()
        if not sel:
            messagebox.showwarning(tr("msg.unselected_title"), tr("track.msg_select_fail"), parent=self)
            return

        try:
            f_idx = int(sel[0])
        except ValueError:
            f_idx = self.tree_fail.index(sel[0])

        if not (0 <= f_idx < len(self.failed_items)):
            return

        try:
            track_no = self._parse_positive_int(self.var_track_no.get(), allow_empty=False)
        except ValueError:
            messagebox.showwarning(tr("msg.input_err_title"), tr("track.err_track_no"), parent=self)
            self.ent_track_no.focus_set()
            return

        try:
            total_tracks = self._parse_positive_int(self.var_total_tracks.get(), allow_empty=True)
        except ValueError:
            messagebox.showwarning(tr("msg.input_err_title"), tr("track.err_total_tracks"), parent=self)
            self.ent_total_tracks.focus_set()
            return

        if total_tracks is not None and track_no > total_tracks:
            messagebox.showwarning(tr("msg.input_err_title"), tr("track.err_track_gt_total"), parent=self)
            self.ent_track_no.focus_set()
            return

        try:
            disc_no = self._parse_positive_int(self.var_disc_no.get(), allow_empty=True)
        except ValueError:
            messagebox.showwarning(tr("msg.input_err_title"), tr("track.err_disc_no"), parent=self)
            self.ent_disc_no.focus_set()
            return

        try:
            total_discs = self._parse_positive_int(self.var_total_discs.get(), allow_empty=True)
        except ValueError:
            messagebox.showwarning(tr("msg.input_err_title"), tr("track.err_total_discs"), parent=self)
            self.ent_total_discs.focus_set()
            return

        if total_discs is not None and (disc_no is None or disc_no > total_discs):
            messagebox.showwarning(tr("msg.input_err_title"), tr("track.err_disc_mismatch"), parent=self)
            self.ent_disc_no.focus_set()
            return

        item = self.failed_items[f_idx]
        try:
            write_track_tags(Path(item["path"]), track_no, total_tracks, disc_no, total_discs)
        except Exception as e:
            messagebox.showerror(tr("msg.write_err_title"), tr("track.msg_write_err", err=e), parent=self)
            return

        moved = self.failed_items.pop(f_idx)
        moved["has_track"] = True
        moved["track_disp"] = format_track_pair(track_no, total_tracks)
        moved["disc_disp"] = format_track_pair(disc_no, total_discs) if disc_no else ""
        self.confirmed_items.append(moved)

        self._refresh_fail_view()
        self._refresh_done_view()

        self.var_track_no.set("")
        if self.failed_items:
            next_idx = min(f_idx, len(self.failed_items) - 1)
            self.tree_fail.selection_set(str(next_idx))
            self.tree_fail.focus(str(next_idx))
            self.tree_fail.see(str(next_idx))
            self.ent_track_no.focus_set()

        if moved["disc_disp"]:
            self.lbl_status.config(
                text=tr("track.status_manual_disc", title=moved["title"], track=moved["track_disp"], disc=moved["disc_disp"])
            )
        else:
            self.lbl_status.config(
                text=tr("track.status_manual", title=moved["title"], track=moved["track_disp"])
            )

    def _on_close(self):
        self._closing = True
        if self._ui_pump_job is not None:
            try:
                self.after_cancel(self._ui_pump_job)
            except Exception:
                pass
            self._ui_pump_job = None
        if self.is_running or self.is_scanning:
            self.stop_event.set()
        self.destroy()


class BatchConditionDialog(tk.Toplevel):
    """一括確定の条件（尺差・曲名の一致率）を指定するポップアップ"""

    def __init__(self, parent: tk.Tk, init_threshold: float, init_match_pct: float):
        super().__init__(parent)
        self.title(tr("batch_dlg.title"))
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        self.result: tuple[float, float] | None = None

        body = ttk.Frame(self, padding=16)
        body.pack(fill=tk.BOTH, expand=True)

        ttk.Label(body, text=tr("batch_dlg.duration_diff")).grid(row=0, column=0, sticky=tk.W, pady=(0, 8), padx=(0, 8))
        self.var_threshold = tk.StringVar(value=f"{init_threshold:g}")
        self.ent_threshold = ttk.Entry(body, textvariable=self.var_threshold, width=10, justify=tk.RIGHT)
        self.ent_threshold.grid(row=0, column=1, sticky=tk.W, pady=(0, 8))

        ttk.Label(body, text=tr("batch_dlg.title_match")).grid(row=1, column=0, sticky=tk.W, pady=(0, 12), padx=(0, 8))
        self.var_match = tk.StringVar(value=f"{init_match_pct:g}")
        self.ent_match = ttk.Entry(body, textvariable=self.var_match, width=10, justify=tk.RIGHT)
        self.ent_match.grid(row=1, column=1, sticky=tk.W, pady=(0, 12))

        btn_bar = ttk.Frame(body)
        btn_bar.grid(row=2, column=0, columnspan=2, sticky=tk.E)

        ttk.Button(btn_bar, text=tr("btn.run"), command=self._on_ok).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(btn_bar, text=tr("btn.cancel"), command=self._on_cancel).pack(side=tk.LEFT)

        self.bind("<Return>", lambda e: self._on_ok())
        self.bind("<Escape>", lambda e: self._on_cancel())
        self.protocol("WM_DELETE_WINDOW", self._on_cancel)

        self.update_idletasks()
        px = parent.winfo_rootx() + (parent.winfo_width() - self.winfo_width()) // 2
        py = parent.winfo_rooty() + (parent.winfo_height() - self.winfo_height()) // 2
        self.geometry(f"+{max(0, px)}+{max(0, py)}")
        self.ent_threshold.focus_set()
        self.ent_threshold.select_range(0, tk.END)

    def _on_ok(self):
        try:
            threshold = float(self.var_threshold.get().strip())
            if threshold <= 0:
                raise ValueError
        except ValueError:
            messagebox.showwarning(tr("msg.input_err_title"), tr("msg.invalid_threshold"), parent=self)
            return

        try:
            match_pct = float(self.var_match.get().strip())
            if not (0 <= match_pct <= 100):
                raise ValueError
        except ValueError:
            messagebox.showwarning(tr("msg.input_err_title"), tr("msg.invalid_match_pct"), parent=self)
            return

        self.result = (threshold, match_pct)
        self.destroy()

    def _on_cancel(self):
        self.result = None
        self.destroy()


class TagCuratorApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.ui_lang, self.search_region, self.acoustid_api_key = get_effective_settings()
        set_active_language(self.ui_lang)

        self.root.title(f"{APP_NAME} v{APP_VERSION} - {tr('app.subtitle')}")
        self.root.geometry("1380x780")

        style = ttk.Style()
        style.configure("TButton", padding=(10, 4))

        self.csv_rows: list[dict] = []
        self.folder_path: Path | None = None
        self.pending_items: list[dict] = []
        self.confirmed_items: list[dict] = []
        self.current_candidates: list[dict] = []
        self.filtered_candidates: list[dict] = []

        self.is_playing = False
        self.playing_path: Path | None = None
        self.play_offset_sec = 0.0
        self.current_track_duration = 0.0
        self._play_poll_job: str | None = None
        self._seek_dragging = False
        self._seek_trough_drag = False
        self._suppress_seek_cmd = False

        self.batch_running = False
        self.reset_all_running = False
        self.batch_threshold_sec = DEFAULT_THRESHOLD_SEC
        self.batch_min_match_pct = DEFAULT_MIN_MATCH_PCT
        self.batch_total = 0
        self.batch_remaining = 0
        self.batch_confirmed = 0
        self.batch_skipped = 0
        self._suppress_filter_trace = False

        self._highlight_targets: list[tuple[str, str, str, str]] = []
        self._highlight_labels: list[tk.Label] = []
        self._highlight_job: str | None = None

        self._interactive_widgets: list[tk.Widget] = []
        self._track_window: TrackNumberWindow | None = None
        self._app_ui_queue: queue.Queue = queue.Queue()
        self._app_ui_pump_job: str | None = None
        self._app_closing = False

        if PYGAME_AVAILABLE:
            try:
                pygame.mixer.init()
            except Exception:
                pass

        self._build_ui()
        self._apply_min_window_size()
        self._bind_shortcuts()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._start_app_ui_pump()

    def _start_app_ui_pump(self):
        if self._app_closing or self._app_ui_pump_job is not None:
            return
        self._app_ui_pump_job = self.root.after(30, self._drain_app_ui_queue)

    def _enqueue_app_ui(self, fn, *args, **kwargs):
        if not self._app_closing:
            self._app_ui_queue.put((fn, args, kwargs))

    def _drain_app_ui_queue(self):
        self._app_ui_pump_job = None
        if self._app_closing:
            return
        processed = 0
        while processed < 100:
            try:
                fn, args, kwargs = self._app_ui_queue.get_nowait()
            except queue.Empty:
                break
            processed += 1
            try:
                fn(*args, **kwargs)
            except Exception:
                pass
        if not self._app_closing:
            self._app_ui_pump_job = self.root.after(30, self._drain_app_ui_queue)

    def _build_ui(self):
        self.top_bar = ttk.Frame(self.root, padding=8)
        self.top_bar.pack(fill=tk.X)

        self.btn_csv = ttk.Button(self.top_bar, text=tr("btn.select_csv"), command=self.select_csv)
        self.btn_csv.pack(side=tk.LEFT, padx=(0, 6))
        self.lbl_csv = ttk.Label(self.top_bar, text=tr("lbl.csv_unselected"), width=30, relief=tk.SUNKEN, anchor=tk.W)
        self.lbl_csv.pack(side=tk.LEFT, padx=(0, 12))

        self.btn_folder = ttk.Button(self.top_bar, text=tr("btn.select_folder"), command=self.select_folder)
        self.btn_folder.pack(side=tk.LEFT, padx=(0, 6))
        self.lbl_folder = ttk.Label(self.top_bar, text=tr("lbl.folder_unselected"), width=32, relief=tk.SUNKEN, anchor=tk.W)
        self.lbl_folder.pack(side=tk.LEFT, padx=(0, 12))

        self.progress = ttk.Progressbar(self.top_bar, mode="determinate", length=160)
        self.progress.pack(side=tk.LEFT, padx=(0, 10))

        self.btn_about = ttk.Button(self.top_bar, text=tr("btn.about"), command=self.open_about_dialog)
        self.btn_about.pack(side=tk.RIGHT)

        self.btn_settings = ttk.Button(self.top_bar, text=tr("btn.settings"), command=self.open_settings_dialog)
        self.btn_settings.pack(side=tk.RIGHT, padx=(0, 6))

        main_pane = ttk.PanedWindow(self.root, orient=tk.HORIZONTAL)
        main_pane.pack(fill=tk.BOTH, expand=True, padx=8, pady=(0, 4))

        self.left_frame = ttk.LabelFrame(main_pane, text=tr("frame.pending"), padding=6)
        main_pane.add(self.left_frame, weight=5)

        left_top_bar = ttk.Frame(self.left_frame)
        left_top_bar.pack(fill=tk.X, pady=(0, 4))
        self.lbl_pending_count = ttk.Label(left_top_bar, text=tr("lbl.target_count", count=0))
        self.lbl_pending_count.pack(side=tk.LEFT)
        self.btn_select_top = ttk.Button(left_top_bar, text=tr("btn.select_top"), command=lambda: self._select_pending_at(0))
        self.btn_select_top.pack(side=tk.RIGHT)

        left_tree_frame = ttk.Frame(self.left_frame)
        left_tree_frame.pack(fill=tk.BOTH, expand=True)

        left_cols = ("file", "length", "missing")
        self.tree_pending = ttk.Treeview(left_tree_frame, columns=left_cols, show="headings", selectmode="browse")
        self.tree_pending.heading("file", text=tr("col.file"))
        self.tree_pending.heading("length", text=tr("col.length"))
        self.tree_pending.heading("missing", text=tr("col.missing"))
        self.tree_pending.column("file", width=265, minwidth=140, anchor=tk.W)
        self.tree_pending.column("length", width=85, minwidth=75, anchor=tk.CENTER)
        self.tree_pending.column("missing", width=145, minwidth=90, anchor=tk.W)

        left_scroll = ttk.Scrollbar(left_tree_frame, orient=tk.VERTICAL, command=self.tree_pending.yview)
        self.tree_pending.configure(yscrollcommand=left_scroll.set)
        self.tree_pending.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        left_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.tree_pending.bind("<<TreeviewSelect>>", self.on_pending_select)

        self.right_frame = ttk.Frame(main_pane, padding=(6, 0, 0, 0))
        main_pane.add(self.right_frame, weight=6)

        cand_frame = ttk.LabelFrame(self.right_frame, text=tr("frame.candidates"), padding=6)
        cand_frame.pack(fill=tk.BOTH, expand=True)

        filter_bar = ttk.Frame(cand_frame)
        filter_bar.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(filter_bar, text=tr("lbl.filter")).pack(side=tk.LEFT)
        self.var_filter = tk.StringVar()
        self.var_filter.trace_add("write", self._on_filter_var_write)
        self.ent_filter = ttk.Entry(filter_bar, textvariable=self.var_filter)
        self.ent_filter.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=6)
        self.btn_all_csv = ttk.Button(filter_bar, text=tr("btn.all_csv"), command=self.show_all_csv_candidates)
        self.btn_all_csv.pack(side=tk.RIGHT)

        cand_tree_frame = ttk.Frame(cand_frame)
        cand_tree_frame.pack(fill=tk.BOTH, expand=True)

        cand_cols = ("title", "album", "artist", "duration", "match", "diff")
        self.tree_cand = ttk.Treeview(cand_tree_frame, columns=cand_cols, show="headings", selectmode="browse")
        self.tree_cand.heading("title", text=tr("col.title"))
        self.tree_cand.heading("album", text=tr("col.album"))
        self.tree_cand.heading("artist", text=tr("col.artist"))
        self.tree_cand.heading("duration", text=tr("col.length"))
        self.tree_cand.heading("match", text=tr("col.match"))
        self.tree_cand.heading("diff", text=tr("col.diff"))
        self.tree_cand.column("title", width=185, minwidth=100, anchor=tk.W)
        self.tree_cand.column("album", width=185, minwidth=100, anchor=tk.W)
        self.tree_cand.column("artist", width=125, minwidth=80, anchor=tk.W)
        self.tree_cand.column("duration", width=85, minwidth=78, anchor=tk.CENTER)
        self.tree_cand.column("match", width=65, minwidth=58, anchor=tk.CENTER)
        self.tree_cand.column("diff", width=72, minwidth=65, anchor=tk.CENTER)

        self.cand_scroll = ttk.Scrollbar(cand_tree_frame, orient=tk.VERTICAL, command=self._on_cand_yview)
        self.tree_cand.configure(yscrollcommand=self._on_cand_yscroll)
        self.tree_cand.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.cand_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        for ev in ("<Configure>", "<MouseWheel>", "<ButtonRelease-1>", "<B1-Motion>", "<KeyRelease>"):
            self.tree_cand.bind(ev, lambda e: self._schedule_highlight_update(), add="+")

        self.action_bar = ttk.Frame(self.right_frame, padding=(2, 6))
        self.action_bar.pack(fill=tk.X)

        confirm_group = ttk.Frame(self.action_bar)
        confirm_group.pack(side=tk.LEFT, anchor=tk.N)

        self.btn_confirm = ttk.Button(confirm_group, text=f"{tr('btn.confirm')} (Enter)", command=self.confirm_selection)
        self.btn_confirm.pack(side=tk.LEFT, padx=(0, 6))

        self.btn_hold = ttk.Button(confirm_group, text=f"{tr('btn.hold')} (Esc)", command=self.cancel_to_bottom)
        self.btn_hold.pack(side=tk.LEFT, padx=(0, 6))

        self.btn_batch = ttk.Button(confirm_group, text=tr("btn.batch"), command=self.toggle_batch_auto_confirm)
        self.btn_batch.pack(side=tk.LEFT)

        spacer = ttk.Frame(self.action_bar, width=28)
        spacer.pack(side=tk.LEFT, fill=tk.X, expand=True)

        play_group = ttk.Frame(self.action_bar)
        play_group.pack(side=tk.RIGHT)

        play_btn_bar = ttk.Frame(play_group)
        play_btn_bar.pack(fill=tk.X)

        self.btn_play = ttk.Button(play_btn_bar, text=f"{tr('btn.play')} (Space)", command=self.toggle_play)
        self.btn_play.pack(side=tk.LEFT, padx=(0, 4))

        self.btn_stop = ttk.Button(play_btn_bar, text=tr("btn.stop"), command=self.stop_play)
        self.btn_stop.pack(side=tk.LEFT, padx=(0, 4))

        self.btn_seek = ttk.Button(play_btn_bar, text=tr("btn.seek_fwd"), command=lambda: self.seek_play(15.0))
        self.btn_seek.pack(side=tk.LEFT)

        seek_bar = ttk.Frame(play_group, padding=(0, 4, 0, 0))
        seek_bar.pack(fill=tk.X)

        self.var_seek = tk.DoubleVar(value=0.0)
        self.scale_seek = ttk.Scale(
            seek_bar,
            orient=tk.HORIZONTAL,
            from_=0.0,
            to=100.0,
            variable=self.var_seek,
            command=self._on_seek_scale_moved,
        )
        self.scale_seek.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        self.scale_seek.bind("<ButtonPress-1>", self._on_seek_press)
        self.scale_seek.bind("<B1-Motion>", self._on_seek_motion)
        self.scale_seek.bind("<ButtonRelease-1>", self._on_seek_release)

        self.lbl_seek_time = ttk.Label(seek_bar, text="00:00 / 00:00", width=13, anchor=tk.E)
        self.lbl_seek_time.pack(side=tk.RIGHT)

        done_frame = ttk.LabelFrame(self.right_frame, text=tr("frame.confirmed"), padding=6)
        done_frame.pack(fill=tk.BOTH, expand=True)

        done_tree_frame = ttk.Frame(done_frame)
        done_tree_frame.pack(fill=tk.BOTH, expand=True)

        done_cols = ("file", "title", "album", "artist")
        self.tree_done = ttk.Treeview(done_tree_frame, columns=done_cols, show="headings", selectmode="browse")
        self.tree_done.heading("file", text=tr("col.file"))
        self.tree_done.heading("title", text=tr("col.title"))
        self.tree_done.heading("album", text=tr("col.album"))
        self.tree_done.heading("artist", text=tr("col.artist"))
        self.tree_done.column("file", width=180, minwidth=100, anchor=tk.W)
        self.tree_done.column("title", width=170, minwidth=90, anchor=tk.W)
        self.tree_done.column("album", width=170, minwidth=90, anchor=tk.W)
        self.tree_done.column("artist", width=130, minwidth=80, anchor=tk.W)

        done_scroll = ttk.Scrollbar(done_tree_frame, orient=tk.VERTICAL, command=self.tree_done.yview)
        self.tree_done.configure(yscrollcommand=done_scroll.set)
        self.tree_done.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        done_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        self.done_btn_bar = ttk.Frame(done_frame, padding=(0, 6, 0, 0))
        self.done_btn_bar.pack(fill=tk.X)

        self.btn_reset_one = ttk.Button(self.done_btn_bar, text=tr("btn.reset_one"), command=self.reset_confirmed_item)
        self.btn_reset_one.pack(side=tk.LEFT, padx=(0, 10))

        self.btn_reset_all = ttk.Button(
            self.done_btn_bar, text=tr("btn.reset_all"), command=self.reset_all_confirmed_items
        )
        self.btn_reset_all.pack(side=tk.LEFT)

        self.btn_track_tool = ttk.Button(
            self.done_btn_bar, text=tr("btn.track_tool"), command=self.open_track_number_window
        )
        self.btn_track_tool.pack(side=tk.RIGHT)

        status_bar = ttk.Frame(self.root, relief=tk.SUNKEN, padding=(8, 3))
        status_bar.pack(fill=tk.X, side=tk.BOTTOM)
        self.lbl_status = ttk.Label(status_bar, text=tr("status.ready"), anchor=tk.W)
        self.lbl_status.pack(fill=tk.X)

        self._interactive_widgets = [
            self.btn_csv,
            self.btn_folder,
            self.btn_settings,
            self.btn_select_top,
            self.ent_filter,
            self.btn_all_csv,
            self.btn_confirm,
            self.btn_hold,
            self.btn_batch,
            self.btn_play,
            self.btn_stop,
            self.btn_seek,
            self.scale_seek,
            self.btn_reset_one,
            self.btn_reset_all,
            self.btn_track_tool,
        ]

    def _on_filter_var_write(self, *args):
        if not self._suppress_filter_trace:
            self.refresh_candidates_view()

    def open_about_dialog(self):
        dlg = AboutDialog(self.root)
        self.root.wait_window(dlg)

    def open_settings_dialog(self):
        if self.batch_running or self.reset_all_running:
            return
        if self._track_window is not None and self._track_window.winfo_exists():
            if self._track_window.is_scanning or self._track_window.is_running:
                messagebox.showwarning(tr("msg.busy_title"), tr("track.status_loading"), parent=self)
                return
        cur_lang, cur_region, cur_key = get_effective_settings()
        dlg = SettingsDialog(self.root, cur_lang, cur_region, cur_key)
        self.root.wait_window(dlg)
        if dlg.saved:
            self.acoustid_api_key = dlg.new_api_key
            if self._track_window is not None and self._track_window.winfo_exists():
                self._track_window.acoustid_api_key = dlg.new_api_key
                self._track_window.btn_acoustid.config(text=self._track_window._acoustid_btn_label())

    def open_track_number_window(self):
        if self.batch_running or self.reset_all_running:
            return
        if not self.folder_path or not self.folder_path.exists():
            messagebox.showwarning(tr("msg.folder_required_title"), tr("msg.folder_required_body"))
            return
        if self._track_window is not None and self._track_window.winfo_exists():
            self._track_window.lift()
            self._track_window.focus_force()
            return
        self._track_window = TrackNumberWindow(self.root, self.folder_path, self.search_region)

    def _apply_min_window_size(self):
        self.root.update_idletasks()
        right_min_w = max(self.action_bar.winfo_reqwidth(), self.done_btn_bar.winfo_reqwidth(), 720) + 32
        left_min_w = 420
        top_min_w = self.top_bar.winfo_reqwidth() + 24
        raw_min_w = max(left_min_w + right_min_w, top_min_w, 1200)
        screen_w = max(960, self.root.winfo_screenwidth() - 80)
        self.root.minsize(min(raw_min_w, screen_w), 620)

    def _set_ui_locked(self, locked: bool):
        state = "disabled" if locked else "normal"
        for w in self._interactive_widgets:
            try:
                w.configure(state=state)
            except Exception:
                pass
        self.root.configure(cursor="watch" if locked else "")

    def _bind_shortcuts(self):
        self.root.bind("<space>", self._on_space_key)
        self.root.bind("<Return>", self._on_enter_key)
        self.root.bind("<Escape>", self._on_esc_key)

    def _is_typing_in_entry(self) -> bool:
        return self.root.focus_get() == self.ent_filter

    def _on_space_key(self, event):
        if not self._is_typing_in_entry() and not self.batch_running and not self.reset_all_running:
            self.toggle_play()
            return "break"

    def _on_enter_key(self, event):
        if not self._is_typing_in_entry() and not self.batch_running and not self.reset_all_running:
            self.confirm_selection()
            return "break"

    def _on_esc_key(self, event):
        if not self._is_typing_in_entry() and not self.batch_running and not self.reset_all_running:
            self.cancel_to_bottom()
            return "break"

    def _on_cand_yview(self, *args):
        self.tree_cand.yview(*args)
        self._schedule_highlight_update()

    def _on_cand_yscroll(self, first, last):
        self.cand_scroll.set(first, last)
        self._schedule_highlight_update()

    def _clear_cand_highlights(self):
        self._highlight_targets = []
        for lbl in self._highlight_labels:
            try:
                lbl.destroy()
            except Exception:
                pass
        self._highlight_labels = []

    def _schedule_highlight_update(self):
        if self._highlight_job is not None:
            try:
                self.root.after_cancel(self._highlight_job)
            except Exception:
                pass
        self._highlight_job = self.root.after_idle(self._redraw_cand_highlights)

    def _redraw_cand_highlights(self):
        self._highlight_job = None
        for lbl in self._highlight_labels:
            try:
                lbl.destroy()
            except Exception:
                pass
        self._highlight_labels = []

        if not self._highlight_targets:
            return

        header_bottom = 0
        if self.tree_cand.identify_region(5, 1) == "heading":
            lo, hi = 1, 80
            while lo < hi:
                mid = (lo + hi) // 2
                if self.tree_cand.identify_region(5, mid) == "heading":
                    lo = mid + 1
                else:
                    hi = mid
            header_bottom = lo
        tree_h = self.tree_cand.winfo_height()

        for iid, col_id, text_val, anchor in self._highlight_targets:
            bbox = self.tree_cand.bbox(iid, column=col_id)
            if not bbox:
                continue
            x, y, w, h = bbox
            top_y = max(y + 1, header_bottom)
            bot_y = min(y + h - 1, tree_h - 1) if tree_h > 0 else (y + h - 1)
            vis_h = bot_y - top_y
            if w <= 2 or vis_h <= 2:
                continue
            lbl = tk.Label(
                self.tree_cand,
                text=text_val,
                bg="#ffcdd2",
                fg="#b71c1c",
                anchor=anchor,
                padx=4 if anchor == tk.W else 0,
            )
            lbl.place(x=x + 1, y=top_y, width=max(1, w - 2), height=vis_h)
            lbl.bind("<Button-1>", lambda e, target_iid=iid: self._select_cand_row(target_iid))
            self._highlight_labels.append(lbl)

    def _select_cand_row(self, iid: str):
        self.tree_cand.selection_set(iid)
        self.tree_cand.focus(iid)
        self.tree_cand.focus_set()

    def select_csv(self):
        if self.batch_running or self.reset_all_running:
            return
        path_str = filedialog.askopenfilename(
            title=tr("btn.select_csv"),
            filetypes=[("CSV", "*.csv"), ("All files", "*.*")],
        )
        if not path_str:
            return
        path = Path(path_str)
        rows = []
        used_enc = None
        for enc in ("utf-8-sig", "utf-8", "cp932"):
            try:
                with open(path, encoding=enc, newline="") as f:
                    reader = csv.DictReader(f)
                    temp = []
                    for r in reader:
                        title = (r.get("Song Title") or r.get("Title") or "").strip()
                        album = (r.get("Album Title") or r.get("Album") or "").strip()
                        a1 = (r.get("Artist Name 1") or r.get("Artist") or "").strip()
                        a2 = (r.get("Artist Name 2") or "").strip()
                        artist = a1 if a1 else a2
                        dur_raw = (r.get("Duration") or "").strip()
                        dur_sec = parse_duration_to_sec(dur_raw)
                        if title or album or artist:
                            temp.append({
                                "title": title,
                                "album": album,
                                "artist": artist,
                                "dur_raw": dur_raw,
                                "dur_sec": dur_sec,
                                "norm_title": normalize_text(title),
                            })
                    rows = temp
                    used_enc = enc
                    break
            except UnicodeDecodeError:
                continue

        if not used_enc:
            messagebox.showerror(tr("msg.err_title"), tr("msg.csv_encoding_err"))
            return

        self.csv_rows = rows
        self.lbl_csv.config(text=tr("lbl.csv_selected", name=path.name, count=len(rows)))
        self.lbl_status.config(text=tr("status.csv_loaded", enc=used_enc, count=len(rows)))
        if self.pending_items:
            self.on_pending_select()

    def select_folder(self):
        if self.batch_running or self.reset_all_running:
            return
        folder_str = filedialog.askdirectory(title=tr("btn.select_folder"))
        if not folder_str:
            return
        self.stop_play()
        self.folder_path = Path(folder_str)
        self.lbl_folder.config(text=tr("lbl.folder_scanning", name=self.folder_path.name))
        self.lbl_status.config(text=tr("status.analyzing_files"))
        self.progress["value"] = 0

        threading.Thread(target=self._scan_folder_worker, args=(self.folder_path,), daemon=True).start()

    def _scan_folder_worker(self, folder: Path):
        total = 0
        pending_list: list[dict] = []
        confirmed_list: list[dict] = []
        err_msg: str | None = None

        try:
            if not folder.exists() or not folder.is_dir():
                raise FileNotFoundError(tr("err.folder_not_found", path=str(folder)))
            audio_files = sorted(
                [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in (".mp3", ".m4a", ".mp4")]
            )
            total = len(audio_files)
            blank_map: dict[str, dict] = {}

            def _read_safe(fp: Path):
                try:
                    return read_audio_info(fp)
                except Exception as e:
                    return {
                        "path": str(fp),
                        "name": fp.name,
                        "stem": fp.stem,
                        "title": "",
                        "album": "",
                        "artist": "",
                        "length_sec": None,
                        "missing": ["read_error"],
                        "read_error": str(e),
                        "snapshot": {"had_id3": False, "title": "", "album": "", "artist": ""},
                    }

            done_count = 0
            with ThreadPoolExecutor(max_workers=8) as executor:
                futures = [executor.submit(_read_safe, fp) for fp in audio_files]
                for fut in as_completed(futures):
                    if self._app_closing:
                        break
                    info = fut.result()
                    if info["missing"]:
                        blank_map[info["name"]] = info
                    done_count += 1
                    if done_count % 100 == 0 or done_count == total:
                        self._enqueue_app_ui(self._update_scan_progress, done_count, total)

            state_file = folder / STATE_FILENAME
            if state_file.exists():
                try:
                    state = json.loads(state_file.read_text(encoding="utf-8"))
                    saved_order = state.get("pending_order", [])
                    for fname in saved_order:
                        if fname in blank_map:
                            pending_list.append(blank_map.pop(fname))
                    for fname in sorted(blank_map.keys()):
                        pending_list.append(blank_map[fname])
                    pending_names = {p["name"] for p in pending_list}
                    for c in state.get("confirmed_items", []):
                        if Path(c["path"]).exists() and c["name"] not in pending_names:
                            confirmed_list.append(c)
                except Exception:
                    pending_list = [blank_map[k] for k in sorted(blank_map.keys())]
            else:
                pending_list = [blank_map[k] for k in sorted(blank_map.keys())]
        except Exception as e:
            err_msg = str(e)
        finally:
            self._enqueue_app_ui(self._finish_folder_scan, folder, total, pending_list, confirmed_list, err_msg)

    def _update_scan_progress(self, current: int, total: int):
        if total > 0:
            self.progress["value"] = (current / total) * 100
        self.lbl_status.config(text=tr("status.analyzing_progress", current=current, total=total))

    def _finish_folder_scan(
        self,
        folder: Path,
        total: int,
        pending_list: list[dict],
        confirmed_list: list[dict],
        err_msg: str | None = None,
    ):
        self.pending_items = pending_list
        self.confirmed_items = confirmed_list
        self.progress["value"] = 100
        if err_msg:
            self.lbl_folder.config(text=tr("lbl.folder_error", name=folder.name))
            self.lbl_status.config(text=tr("status.folder_read_err", err=err_msg))
        else:
            self.lbl_folder.config(
                text=tr("lbl.folder_summary", name=folder.name, pending=len(pending_list), total=total)
            )
            self.lbl_status.config(
                text=tr("status.scan_done", pending=len(pending_list), confirmed=len(confirmed_list))
            )
        self.refresh_pending_view()
        self.refresh_done_view()
        if self.pending_items:
            self._select_pending_at(0)
        else:
            self._set_track_duration(0.0)
            self._clear_candidates()

    def _save_state(self):
        if not self.folder_path:
            return
        state = {
            "pending_order": [item["name"] for item in self.pending_items],
            "confirmed_items": self.confirmed_items,
        }
        try:
            (self.folder_path / STATE_FILENAME).write_text(
                json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception:
            pass

    def refresh_pending_view(self):
        self.tree_pending.delete(*self.tree_pending.get_children())
        for idx, item in enumerate(self.pending_items):
            self.tree_pending.insert(
                "",
                tk.END,
                iid=str(idx),
                values=(item["name"], format_sec(item["length_sec"]), format_missing_display(item)),
            )
        self.lbl_pending_count.config(text=tr("lbl.target_count", count=len(self.pending_items)))

    def refresh_done_view(self):
        self.tree_done.delete(*self.tree_done.get_children())
        for idx, item in enumerate(self.confirmed_items):
            self.tree_done.insert(
                "",
                tk.END,
                iid=str(idx),
                values=(item["name"], item["new_title"], item["new_album"], item["new_artist"]),
            )
        if self.confirmed_items:
            self.tree_done.see(str(len(self.confirmed_items) - 1))

    def _get_selected_pending_index(self) -> int | None:
        sel = self.tree_pending.selection()
        if not sel:
            return None
        try:
            idx = int(sel[0])
            return idx if 0 <= idx < len(self.pending_items) else None
        except ValueError:
            return None

    def on_pending_select(self, event=None):
        if self.batch_running or self.reset_all_running:
            return
        self.stop_play()
        idx = self._get_selected_pending_index()
        if idx is None:
            self._set_track_duration(0.0)
            self._clear_candidates()
            return
        item = self.pending_items[idx]
        self._set_track_duration(item.get("length_sec") or 0.0)
        if self.var_filter.get():
            self._suppress_filter_trace = True
            self.var_filter.set("")
            self._suppress_filter_trace = False
        self.current_candidates = self._find_candidates_for_item(item)
        self.refresh_candidates_view()

    def _find_candidates_for_item(self, item: dict) -> list[dict]:
        if not self.csv_rows:
            return []
        norm_stem = normalize_text(item["stem"])
        mp3_sec = item["length_sec"]

        scored = []
        for row in self.csv_rows:
            nt = row["norm_title"]
            diff_sec = abs(row["dur_sec"] - mp3_sec) if (mp3_sec is not None and row["dur_sec"] is not None) else None
            is_close_dur = (diff_sec is not None and diff_sec <= 3.0)

            is_exact = (nt == norm_stem and norm_stem != "")
            is_partial = (not is_exact and norm_stem != "" and (norm_stem in nt or nt in norm_stem))

            if is_exact:
                match_pct = 100.0
            elif is_partial or is_close_dur:
                match_pct = calc_match_percent(norm_stem, nt)
            else:
                match_pct = calc_match_percent(norm_stem, nt, min_fast_ratio=0.5)

            if is_exact or is_partial or match_pct >= 50.0 or is_close_dur:
                scored.append((-match_pct, diff_sec if diff_sec is not None else 9999.0, row, diff_sec, match_pct))

        scored.sort(key=lambda x: (x[0], x[1]))
        result = []
        for _, _, row, diff_sec, match_pct in scored[:120]:
            c = dict(row)
            c["match_pct"] = match_pct
            c["match_str"] = f"{match_pct:.0f}%"
            c["diff_sec"] = diff_sec
            c["diff_str"] = f"{diff_sec:.3f}s" if diff_sec is not None else "-"
            result.append(c)
        return result

    def show_all_csv_candidates(self):
        if self.batch_running or self.reset_all_running:
            return
        idx = self._get_selected_pending_index()
        item = self.pending_items[idx] if idx is not None else None
        mp3_sec = item["length_sec"] if item is not None else None
        norm_stem = normalize_text(item["stem"]) if item is not None else ""

        result = []
        for row in self.csv_rows:
            c = dict(row)
            match_pct = calc_match_percent(norm_stem, row["norm_title"]) if norm_stem else 0.0
            c["match_pct"] = match_pct
            c["match_str"] = f"{match_pct:.0f}%"
            if mp3_sec is not None and row["dur_sec"] is not None:
                d = abs(row["dur_sec"] - mp3_sec)
                c["diff_sec"] = d
                c["diff_str"] = f"{d:.3f}s"
            else:
                c["diff_sec"] = None
                c["diff_str"] = "-"
            result.append(c)
        self.current_candidates = result
        self.refresh_candidates_view()

    def _is_same_diff(self, c1: dict, c2: dict) -> bool:
        d1, d2 = c1.get("diff_sec"), c2.get("diff_sec")
        if d1 is None or d2 is None:
            return False
        return abs(d1 - d2) < 1e-6 or c1.get("diff_str") == c2.get("diff_str")

    def refresh_candidates_view(self):
        self._clear_cand_highlights()
        self.tree_cand.delete(*self.tree_cand.get_children())
        kw = self.var_filter.get().strip().lower()
        self.filtered_candidates = []

        for c in self.current_candidates:
            hay = f"{c['title']} {c['album']} {c['artist']}".lower()
            if kw and kw not in hay:
                continue
            self.filtered_candidates.append(c)
            if len(self.filtered_candidates) >= 300:
                break

        for idx, c in enumerate(self.filtered_candidates):
            dur_disp = format_sec(c["dur_sec"])
            self.tree_cand.insert(
                "",
                tk.END,
                iid=str(idx),
                values=(c["title"], c["album"], c["artist"], dur_disp, c["match_str"], c["diff_str"]),
            )

        if self.filtered_candidates:
            self.tree_cand.selection_set("0")
            top = self.filtered_candidates[0]
            min_match = self.batch_min_match_pct
            if top.get("diff_sec") is not None and top.get("match_pct", 0.0) >= min_match:
                conflict_indices = [
                    idx
                    for idx, c in enumerate(self.filtered_candidates)
                    if c.get("match_pct", 0.0) >= min_match and self._is_same_diff(top, c)
                ]
                if len(conflict_indices) >= 2:
                    targets = []
                    for idx in conflict_indices:
                        c = self.filtered_candidates[idx]
                        iid = str(idx)
                        targets.append((iid, "title", c["title"], tk.W))
                        targets.append((iid, "match", c["match_str"], tk.CENTER))
                        targets.append((iid, "diff", c["diff_str"], tk.CENTER))
                    self._highlight_targets = targets
                    self._schedule_highlight_update()

    def _clear_candidates(self):
        self._clear_cand_highlights()
        self.current_candidates = []
        self.filtered_candidates = []
        self.tree_cand.delete(*self.tree_cand.get_children())

    def _set_track_duration(self, duration_sec: float):
        self.current_track_duration = max(0.0, float(duration_sec or 0.0))
        self.scale_seek.configure(to=max(1.0, self.current_track_duration))
        self._set_seek_ui(0.0)

    def _set_seek_ui(self, pos_sec: float):
        clamped = max(0.0, pos_sec)
        if self.current_track_duration > 0:
            clamped = min(clamped, self.current_track_duration)
        else:
            clamped = 0.0
        self._suppress_seek_cmd = True
        try:
            self.var_seek.set(clamped)
        finally:
            self._suppress_seek_cmd = False
        self.lbl_seek_time.config(
            text=f"{format_play_time(clamped)} / {format_play_time(self.current_track_duration)}"
        )

    def _on_seek_scale_moved(self, val_str: str):
        if self._suppress_seek_cmd:
            return
        try:
            pos = float(val_str)
        except ValueError:
            return
        if self.current_track_duration > 0:
            pos = min(max(0.0, pos), self.current_track_duration)
        else:
            pos = 0.0
        self.lbl_seek_time.config(
            text=f"{format_play_time(pos)} / {format_play_time(self.current_track_duration)}"
        )

    def _set_seek_by_x(self, x: int):
        w = max(1, self.scale_seek.winfo_width())
        ratio = min(1.0, max(0.0, x / w))
        target = ratio * self.current_track_duration
        self._set_seek_ui(target)

    def _on_seek_press(self, event):
        if (
            str(self.scale_seek.cget("state")) == "disabled"
            or self.batch_running
            or self.reset_all_running
            or self._get_selected_pending_index() is None
            or self.current_track_duration <= 0
        ):
            return "break"
        self._seek_dragging = True
        part = str(self.scale_seek.identify(event.x, event.y))
        if "slider" not in part:
            self._seek_trough_drag = True
            self._set_seek_by_x(event.x)
            return "break"
        self._seek_trough_drag = False

    def _on_seek_motion(self, event):
        if not self._seek_dragging:
            return "break"
        if self._seek_trough_drag:
            self._set_seek_by_x(event.x)
            return "break"

    def _on_seek_release(self, event):
        if not self._seek_dragging:
            return
        was_trough = self._seek_trough_drag
        if was_trough:
            self._set_seek_by_x(event.x)
        target = float(self.var_seek.get())
        self._seek_dragging = False
        self._seek_trough_drag = False
        self.seek_to_sec(target)
        if was_trough:
            return "break"

    def _schedule_play_poll(self):
        if self._play_poll_job is not None:
            try:
                self.root.after_cancel(self._play_poll_job)
            except Exception:
                pass
        if not self._app_closing and self.is_playing and PYGAME_AVAILABLE:
            self._play_poll_job = self.root.after(200, self._poll_play_status)

    def _poll_play_status(self):
        self._play_poll_job = None
        if self._app_closing or not self.is_playing or not PYGAME_AVAILABLE:
            return
        try:
            if not pygame.mixer.music.get_busy():
                finished_name = self.playing_path.name if self.playing_path else ""
                self.stop_play()
                if finished_name:
                    self.lbl_status.config(text=tr("status.play_finished", name=finished_name))
                return
            if not self._seek_dragging:
                pos_ms = pygame.mixer.music.get_pos()
                current_sec = self.play_offset_sec + max(0.0, pos_ms / 1000.0)
                self._set_seek_ui(current_sec)
        except Exception:
            self.stop_play()
            return
        self._schedule_play_poll()

    def toggle_play(self):
        if self.batch_running or self.reset_all_running:
            return
        if self.is_playing and PYGAME_AVAILABLE:
            try:
                if not pygame.mixer.music.get_busy():
                    self.stop_play()
            except Exception:
                self.stop_play()

        idx = self._get_selected_pending_index()
        if idx is None:
            return
        fp = Path(self.pending_items[idx]["path"])

        if not PYGAME_AVAILABLE:
            os.startfile(str(fp))
            self.lbl_status.config(text=tr("status.opened_external", name=fp.name))
            return

        if self.is_playing and self.playing_path == fp:
            self.stop_play()
            return

        self.stop_play()
        try:
            pygame.mixer.music.load(str(fp))
            pygame.mixer.music.play()
            self.is_playing = True
            self.playing_path = fp
            self.play_offset_sec = 0.0
            self._set_seek_ui(0.0)
            self.btn_play.config(text=f"{tr('btn.pause_stop')} (Space)")
            self.lbl_status.config(text=tr("status.playing", name=fp.name))
            self._schedule_play_poll()
        except Exception:
            os.startfile(str(fp))
            self.lbl_status.config(text=tr("status.opened_external_limited", name=fp.name))

    def seek_to_sec(self, target_sec: float):
        if self.batch_running or self.reset_all_running:
            return
        idx = self._get_selected_pending_index()
        if idx is None:
            return
        fp = Path(self.pending_items[idx]["path"])
        target_sec = max(0.0, target_sec)

        if self.current_track_duration > 0 and target_sec >= self.current_track_duration:
            self.stop_play()
            self.lbl_status.config(text=tr("status.play_finished", name=fp.name))
            return

        if not PYGAME_AVAILABLE:
            self._set_seek_ui(0.0)
            return

        was_playing = self.is_playing and self.playing_path == fp
        try:
            if not was_playing:
                self.stop_play()
                pygame.mixer.music.load(str(fp))
            pygame.mixer.music.play(start=target_sec)
            if not pygame.mixer.music.get_busy():
                self.stop_play()
                self.lbl_status.config(text=tr("status.play_finished", name=fp.name))
                return
            self.is_playing = True
            self.playing_path = fp
            self.play_offset_sec = target_sec
            self.btn_play.config(text=f"{tr('btn.pause_stop')} (Space)")
            self._set_seek_ui(target_sec)
            self.lbl_status.config(text=tr("status.playing_from", pos=format_play_time(target_sec), name=fp.name))
            self._schedule_play_poll()
        except Exception:
            self.stop_play()
            if not was_playing:
                os.startfile(str(fp))
                self.lbl_status.config(text=tr("status.opened_external_limited", name=fp.name))

    def seek_play(self, delta_sec: float):
        if not PYGAME_AVAILABLE or not self.is_playing or not self.playing_path:
            return
        try:
            if not pygame.mixer.music.get_busy():
                self.stop_play()
                return
            pos_ms = pygame.mixer.music.get_pos()
            current_sec = self.play_offset_sec + max(0.0, pos_ms / 1000.0)
            self.seek_to_sec(current_sec + delta_sec)
        except Exception:
            self.stop_play()

    def stop_play(self):
        if self._play_poll_job is not None:
            try:
                self.root.after_cancel(self._play_poll_job)
            except Exception:
                pass
            self._play_poll_job = None
        if PYGAME_AVAILABLE:
            try:
                pygame.mixer.music.stop()
                pygame.mixer.music.unload()
            except Exception:
                pass
        self.is_playing = False
        self.playing_path = None
        self.play_offset_sec = 0.0
        self._seek_dragging = False
        self._seek_trough_drag = False
        self._set_seek_ui(0.0)
        self.btn_play.config(text=f"{tr('btn.play')} (Space)")

    def toggle_batch_auto_confirm(self):
        if self.reset_all_running:
            return
        if self.batch_running:
            self.batch_running = False
            self.lbl_status.config(text=tr("status.batch_stopping"))
            return

        if not self.csv_rows:
            messagebox.showwarning(tr("msg.csv_required_title"), tr("msg.csv_required_body"))
            return
        if not self.pending_items:
            messagebox.showinfo(tr("msg.no_target_title"), tr("msg.no_target_pending"))
            return

        dlg = BatchConditionDialog(self.root, self.batch_threshold_sec, self.batch_min_match_pct)
        self.root.wait_window(dlg)
        if dlg.result is None:
            return

        threshold, min_match_pct = dlg.result
        self.stop_play()
        self.batch_threshold_sec = threshold
        self.batch_min_match_pct = min_match_pct
        self.batch_running = True
        self.batch_total = len(self.pending_items)
        self.batch_remaining = self.batch_total
        self.batch_confirmed = 0
        self.batch_skipped = 0

        if self.var_filter.get():
            self._suppress_filter_trace = True
            self.var_filter.set("")
            self._suppress_filter_trace = False

        self._set_ui_locked(True)
        self.root.configure(cursor="")
        self.btn_batch.configure(state="normal", text=tr("btn.batch_stop"))
        self.progress["value"] = 0
        self.lbl_status.config(text=tr("status.batch_start", sec=f"{threshold:g}", pct=f"{min_match_pct:g}"))
        self.root.after(15, self._batch_step)

    def _batch_step(self):
        if not self.batch_running or self.batch_remaining <= 0 or not self.pending_items:
            self._finish_batch()
            return

        try:
            item = self.pending_items[0]
            if self.var_filter.get():
                self._suppress_filter_trace = True
                self.var_filter.set("")
                self._suppress_filter_trace = False
            self.current_candidates = self._find_candidates_for_item(item)
            self.refresh_candidates_view()

            top_cand = self.current_candidates[0] if self.current_candidates else None
            is_match = False
            if (
                top_cand is not None
                and top_cand.get("match_pct", 0.0) >= self.batch_min_match_pct
                and top_cand.get("diff_sec") is not None
                and top_cand["diff_sec"] < self.batch_threshold_sec
            ):
                same_diff_high_match_count = sum(
                    1
                    for c in self.current_candidates
                    if c.get("match_pct", 0.0) >= self.batch_min_match_pct and self._is_same_diff(top_cand, c)
                )
                if same_diff_high_match_count == 1:
                    is_match = True

            pending_children = self.tree_pending.get_children()
            first_pending_iid = pending_children[0] if pending_children else None

            if is_match:
                try:
                    write_audio_tags(Path(item["path"]), top_cand["title"], top_cand["album"], top_cand["artist"])
                    done_entry = dict(item)
                    done_entry["new_title"] = top_cand["title"]
                    done_entry["new_album"] = top_cand["album"]
                    done_entry["new_artist"] = top_cand["artist"]

                    self.pending_items.pop(0)
                    self.confirmed_items.append(done_entry)
                    self.batch_confirmed += 1

                    if first_pending_iid is not None:
                        self.tree_pending.delete(first_pending_iid)
                    new_done_iid = f"b_{len(self.confirmed_items) - 1}_{self.batch_confirmed}"
                    self.tree_done.insert(
                        "",
                        tk.END,
                        iid=new_done_iid,
                        values=(done_entry["name"], done_entry["new_title"], done_entry["new_album"], done_entry["new_artist"]),
                    )
                    self.tree_done.see(new_done_iid)
                except Exception:
                    moved = self.pending_items.pop(0)
                    self.pending_items.append(moved)
                    self.batch_skipped += 1
                    if first_pending_iid is not None:
                        self.tree_pending.move(first_pending_iid, "", tk.END)
            else:
                moved = self.pending_items.pop(0)
                self.pending_items.append(moved)
                self.batch_skipped += 1
                if first_pending_iid is not None:
                    self.tree_pending.move(first_pending_iid, "", tk.END)

            self.batch_remaining -= 1
            processed = self.batch_total - self.batch_remaining
            if self.batch_total > 0:
                self.progress["value"] = (processed / self.batch_total) * 100

            self.lbl_pending_count.config(text=tr("lbl.target_count", count=len(self.pending_items)))
            next_children = self.tree_pending.get_children()
            if next_children:
                self.tree_pending.selection_set(next_children[0])
                self.tree_pending.see(next_children[0])

            self.lbl_status.config(
                text=tr(
                    "status.batch_progress",
                    sec=f"{self.batch_threshold_sec:g}",
                    pct=f"{self.batch_min_match_pct:g}",
                    processed=processed,
                    total=self.batch_total,
                    ok=self.batch_confirmed,
                    skip=self.batch_skipped,
                )
            )

            if processed % 50 == 0:
                self._save_state()

            self.root.after(15, self._batch_step)
        except Exception:
            self.batch_running = False
            self._finish_batch()

    def _finish_batch(self):
        was_stopped = not self.batch_running and self.batch_remaining > 0
        self.batch_running = False
        self._set_ui_locked(False)
        self.btn_batch.config(text=tr("btn.batch"))
        self._save_state()
        self.refresh_pending_view()
        self.refresh_done_view()

        if self.pending_items:
            self._select_pending_at(0)
        else:
            self._set_track_duration(0.0)
            self._clear_candidates()

        key = "status.batch_stopped" if was_stopped else "status.batch_done"
        self.lbl_status.config(
            text=tr(key, ok=self.batch_confirmed, skip=self.batch_skipped, rem=len(self.pending_items))
        )

    def confirm_selection(self):
        if self.batch_running or self.reset_all_running:
            return
        p_idx = self._get_selected_pending_index()
        if p_idx is None:
            messagebox.showwarning(tr("msg.unselected_title"), tr("msg.select_pending_file"))
            return

        c_sel = self.tree_cand.selection()
        if not c_sel:
            messagebox.showwarning(tr("msg.cand_unselected_title"), tr("msg.select_candidate"))
            return

        c_idx = int(c_sel[0])
        chosen = self.filtered_candidates[c_idx]

        self.stop_play()
        item = self.pending_items[p_idx]

        try:
            write_audio_tags(Path(item["path"]), chosen["title"], chosen["album"], chosen["artist"])
        except Exception as e:
            messagebox.showerror(tr("msg.write_err_title"), tr("msg.id3_write_err", err=e))
            return

        done_entry = dict(item)
        done_entry["new_title"] = chosen["title"]
        done_entry["new_album"] = chosen["album"]
        done_entry["new_artist"] = chosen["artist"]

        self.pending_items.pop(p_idx)
        self.confirmed_items.append(done_entry)

        self.refresh_pending_view()
        self.refresh_done_view()
        self._save_state()
        self.lbl_status.config(
            text=tr("status.confirmed_item", name=item["name"], album=chosen["album"], rem=len(self.pending_items))
        )
        self._select_pending_at(min(p_idx, len(self.pending_items) - 1))

    def cancel_to_bottom(self):
        if self.batch_running or self.reset_all_running:
            return
        p_idx = self._get_selected_pending_index()
        if p_idx is None:
            return
        self.stop_play()
        item = self.pending_items.pop(p_idx)
        self.pending_items.append(item)
        self.refresh_pending_view()
        self._save_state()
        self.lbl_status.config(text=tr("status.held_item", name=item["name"]))
        self._select_pending_at(min(p_idx, len(self.pending_items) - 1))

    def reset_confirmed_item(self):
        if self.batch_running or self.reset_all_running:
            return
        sel = self.tree_done.selection()
        if not sel:
            messagebox.showwarning(tr("msg.unselected_title"), tr("msg.select_confirmed_reset"))
            return
        d_idx = int(sel[0])
        self.stop_play()
        done_entry = self.confirmed_items.pop(d_idx)

        try:
            fp = Path(done_entry["path"])
            restore_audio_tags(fp, done_entry["snapshot"])
            refreshed = read_audio_info(fp)
        except Exception as e:
            messagebox.showerror(tr("msg.reset_err_title"), tr("msg.reset_err_body", err=e))
            self.confirmed_items.insert(d_idx, done_entry)
            return

        self.pending_items.append(refreshed)
        self.refresh_done_view()
        self.refresh_pending_view()
        self._save_state()
        self.lbl_status.config(text=tr("status.reset_one_done", name=done_entry["name"]))

        if self._get_selected_pending_index() is None and self.pending_items:
            self._select_pending_at(len(self.pending_items) - 1)

    def reset_all_confirmed_items(self):
        if self.batch_running or self.reset_all_running:
            return
        if not self.confirmed_items:
            messagebox.showinfo(tr("msg.no_target_title"), tr("msg.no_confirmed_items"))
            return

        ok = messagebox.askyesno(
            tr("msg.reset_all_confirm_title"),
            tr("msg.reset_all_confirm_body", count=len(self.confirmed_items)),
        )
        if not ok:
            return

        self.stop_play()
        self.reset_all_running = True
        self._set_ui_locked(True)
        self.progress["value"] = 0
        self.lbl_status.config(text=tr("status.reset_all_progress", current=0, total=len(self.confirmed_items)))

        targets = list(self.confirmed_items)
        threading.Thread(target=self._reset_all_worker, args=(targets,), daemon=True).start()

    def _reset_all_worker(self, targets: list[dict]):
        total = len(targets)
        restored_results: list[dict | None] = [None] * total
        failed_entries: list[dict] = []
        err_msg: str | None = None

        try:
            def _reset_one(idx: int, entry: dict):
                fp = Path(entry["path"])
                restore_audio_tags(fp, entry["snapshot"])
                return idx, read_audio_info(fp)

            done_count = 0
            with ThreadPoolExecutor(max_workers=8) as executor:
                future_to_entry = {
                    executor.submit(_reset_one, i, entry): entry for i, entry in enumerate(targets)
                }
                for fut in as_completed(future_to_entry):
                    if self._app_closing:
                        break
                    entry = future_to_entry[fut]
                    try:
                        idx, refreshed = fut.result()
                        restored_results[idx] = refreshed
                    except Exception:
                        failed_entries.append(entry)
                    done_count += 1
                    if done_count % 20 == 0 or done_count == total:
                        self._enqueue_app_ui(self._update_reset_all_progress, done_count, total)
        except Exception as e:
            err_msg = str(e)
        finally:
            restored_list = [r for r in restored_results if r is not None]
            for idx, entry in enumerate(targets):
                if restored_results[idx] is None and entry not in failed_entries:
                    failed_entries.append(entry)
            self._enqueue_app_ui(self._finish_reset_all, restored_list, failed_entries, err_msg)

    def _update_reset_all_progress(self, current: int, total: int):
        if total > 0:
            self.progress["value"] = (current / total) * 100
        self.lbl_status.config(text=tr("status.reset_all_progress", current=current, total=total))

    def _finish_reset_all(
        self,
        restored_list: list[dict],
        failed_entries: list[dict],
        err_msg: str | None = None,
    ):
        self.pending_items.extend(restored_list)
        self.confirmed_items = failed_entries

        self.refresh_done_view()
        self.refresh_pending_view()
        self._save_state()

        self.progress["value"] = 100
        self.reset_all_running = False
        self._set_ui_locked(False)

        if self.pending_items:
            self._select_pending_at(0)
        else:
            self._set_track_duration(0.0)
            self._clear_candidates()

        if err_msg:
            self.lbl_status.config(
                text=tr("status.reset_all_err", err=err_msg, ok=len(restored_list), fail=len(failed_entries))
            )
            messagebox.showwarning(tr("msg.partial_err_title"), tr("msg.reset_all_err_body", err=err_msg))
        elif failed_entries:
            self.lbl_status.config(
                text=tr("status.reset_all_partial", ok=len(restored_list), fail=len(failed_entries))
            )
            messagebox.showwarning(tr("msg.partial_fail_title"), tr("msg.reset_all_partial_body", fail=len(failed_entries)))
        else:
            self.lbl_status.config(text=tr("status.reset_all_done", ok=len(restored_list)))

    def _select_pending_at(self, target_idx: int):
        if target_idx < 0 or not self.pending_items:
            self._set_track_duration(0.0)
            self._clear_candidates()
            return
        iid = str(target_idx)
        self.tree_pending.selection_set(iid)
        self.tree_pending.focus(iid)
        self.tree_pending.see(iid)
        self.on_pending_select()

    def _on_close(self):
        if self.reset_all_running:
            messagebox.showwarning(tr("msg.busy_title"), tr("msg.wait_reset_all"))
            return
        self._app_closing = True
        if self._app_ui_pump_job is not None:
            try:
                self.root.after_cancel(self._app_ui_pump_job)
            except Exception:
                pass
            self._app_ui_pump_job = None
        self.batch_running = False
        self.stop_play()
        self._save_state()
        if PYGAME_AVAILABLE:
            try:
                pygame.mixer.quit()
            except Exception:
                pass
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    app = TagCuratorApp(root)
    root.mainloop()