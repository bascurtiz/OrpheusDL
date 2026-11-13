import logging, os
import sys
import shutil
import unicodedata
from dataclasses import asdict
from time import gmtime
import json
from enum import Enum
import uuid
import time
import random
import re
import platform
import inspect
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FuturesTimeoutError

# Lazy import ffmpeg to avoid circular import issues in PyInstaller bundles
ffmpeg = None
Error = None

def _ensure_ffmpeg_imported():
    """Lazily import ffmpeg module to avoid circular import issues."""
    global ffmpeg, Error
    if ffmpeg is None:
        import ffmpeg as _ffmpeg
        ffmpeg = _ffmpeg
        Error = _ffmpeg.Error

from orpheus.tagging import tag_file
from utils.models import *
from utils.utils import *
from utils.exceptions import *
from utils.download_errors import (
    catalog_summary_url,
    merge_album_exclusions,
    platform_album_url,
    platform_track_url,
)

# --- Modular Spotify Import ---
try:
    from modules.spotify.spotify_api import SpotifyRateLimitDetectedError, SpotifyConfigError
except ModuleNotFoundError:
    class SpotifyRateLimitDetectedError(Exception):
        pass
    class SpotifyConfigError(Exception):
        pass

# Platform colors from GUI (hex colors converted to closest ANSI equivalents)
PLATFORM_COLORS = {
    "tidal": "\033[96m",         # Bright cyan (#33ffe7 -> bright cyan)
    "apple music": "\033[91m",   # Bright red (#FA586A -> bright red)
    "beatport": "\033[92m",      # Bright green (#00ff89 -> bright green)
    "deezer": "\033[38;5;129m",        # Bright magenta (#a238ff -> bright magenta)
    "qobuz": "\033[34m",         # Blue (#0070ef -> blue)
    "soundcloud": "\033[38;5;208m",    # Bright yellow/orange (#ff5502 -> bright yellow as closest)
    "spotify": "\033[32m",       # Green (#1cc659 -> green)
    "napster": "\033[94m",       # Bright blue (#295EFF -> bright blue)
    "kkbox": "\033[36m",         # Cyan (#27B1D8 -> cyan)
    "idagio": "\033[35m",        # Magenta (#5C34FE -> magenta)
    "bugs": "\033[31m",          # Red (#FF3B28 -> red)
    "nugs": "\033[31m",          # Red (#C83B30 -> red)
    "youtube": "\033[91m",       # Bright Red (YouTube Brand Color)
    "amazon music": "\033[38;2;37;209;218m",  # Amazon Music brand (#25D1DA)
}

RESET_COLOR = "\033[0m"

# File extension used for each codec's final output container, derived from
# codec_data so the two can never disagree. Container mapping examples:
#   - MHA1 (360RA MPEG-H 3D Audio) -> .m4a, MHM1 (360RA) -> .mp4
#   - EAC3 / AC4 (Dolby Atmos) -> .m4a, AC3 (Dolby Digital) -> .ac3
#   - MQA -> .flac (stored in a FLAC container), HEAAC -> .m4a
# NONE is intentionally excluded: it is an error sentinel, not a real format,
# so it keeps the historical '.flac' default.
CODEC_EXTENSIONS = {
    codec: f'.{data.container.name}'
    for codec, data in codec_data.items()
    if codec != CodecEnum.NONE
}

DEFAULT_TRACK_EXTENSION = '.flac'

def get_colored_platform_name(service_name):
    """Get the platform name with appropriate ANSI color coding"""
    if not service_name:
        return "Unknown"
    
    # Normalize the service name to lowercase for matching
    normalized_name = service_name.lower()
    
    # Get the color for this platform
    color_code = PLATFORM_COLORS.get(normalized_name, "")
    
    # Return colored platform name
    if color_code:
        return f"{color_code}{service_name}{RESET_COLOR}"
    else:
        return service_name

def beauty_format_seconds(seconds: int) -> str:
    # Under 1 hour: M:SS (e.g. 3:34). 1 hour or more: H:MM:SS (e.g. 1:14:03).
    time_data = gmtime(seconds)
    if time_data.tm_hour > 0:
        return f"{time_data.tm_hour}:{time_data.tm_min:02d}:{time_data.tm_sec:02d}"
    return f"{time_data.tm_min}:{time_data.tm_sec:02d}"


def truncate_utf8_bytes(value: str, max_bytes: int) -> str:
    """Truncate a string to max UTF-8 bytes without splitting a multibyte sequence."""
    if max_bytes <= 0:
        return ''
    encoded = value.encode('utf-8')
    if len(encoded) <= max_bytes:
        return value
    return encoded[:max_bytes].decode('utf-8', 'ignore')


def truncate_utf8_bytes_keep_suffix(value: str, max_bytes: int) -> str:
    """
    Truncate to max UTF-8 bytes while preserving common release suffixes
    like "-TI-FLAC", "-QB-FLAC", "-SP-OGG" when present.
    """
    if max_bytes <= 0:
        return ''
    encoded_len = len(value.encode('utf-8'))
    if encoded_len <= max_bytes:
        return value

    # Preserve terminal marker chunks (e.g. -TI-FLAC) if possible.
    # Keep this conservative so arbitrary names are not over-processed.
    suffix_match = re.search(r'(-[A-Z0-9]{2,8}(?:-[A-Z0-9]{2,12}){1,3})$', value)
    if not suffix_match:
        return truncate_utf8_bytes(value, max_bytes)

    suffix = suffix_match.group(1)
    suffix_bytes = len(suffix.encode('utf-8'))
    if suffix_bytes >= max_bytes:
        return truncate_utf8_bytes(value, max_bytes)

    prefix = value[:-len(suffix)]
    prefix_budget = max_bytes - suffix_bytes
    trimmed_prefix = truncate_utf8_bytes(prefix, prefix_budget).rstrip(' .-_')
    if not trimmed_prefix:
        return truncate_utf8_bytes(value, max_bytes)
    return f'{trimmed_prefix}{suffix}'


def simplify_error_message(error_str: str) -> str:
    """Convert complex error messages into user-friendly one-liners"""
    error_lower = error_str.lower()
    
    # Track unavailable/not found errors
    if any(phrase in error_lower for phrase in ['track is unavailable', 'track unavailable', 'unavailable']):
        return "Not available (404)"
    
    # Specific decryption service connection errors (Apple Music gamdl/amdecrypt wrapper)
    if 'local decryption service' in error_lower or 'decryption agent' in error_lower or 'formatnotavailable' in error_lower:
        # Keep it exactly as is if it's the long descriptive version
        if ('could not connect' in error_lower and 'docker/wrapper' in error_lower) or \
           ('formatnotavailable' in error_lower):
            # If it's a raw FormatNotAvailable, convert it to the user-friendly one
            if 'formatnotavailable' in error_lower and 'docker/wrapper' not in error_lower:
                 return "Make sure wrapper is running and enabled to download ALAC format."
            
            # Strip any leading prefixes if they were added upstream
            if " - " in error_str: error_str = error_str.split(" - ", 1)[-1].strip()
            if error_str.startswith("Apple Music:"): error_str = error_str[12:].strip()
            return error_str
        return error_str

    # Apple Music ALAC license restriction (-1002) without wrapper
    if 'license exchange' in error_lower and '-1002' in error_str:
        return "Make sure wrapper is running and enabled to download ALAC format."
    if 'make sure wrapper is running and enabled to download alac format' in error_lower:
        return "Make sure wrapper is running and enabled to download ALAC format."
    if 'wrapper-v2 is running' in error_lower or 'wrapper is running but not logged in' in error_lower:
        if " - " in error_str:
            return error_str.split(" - ", 1)[-1].strip()
        return error_str

    # Known wrapper-v2 FairPlay decryption failure (Apple Music ALAC/lossless).
    # wrapper-v2 issue #12: the staged Apple Music .so files lack the
    # getPersistentKey symbol, so the CKC exchange fails with -42812 even when
    # login and playback succeed. Point the user at the documented lib swap fix.
    # "worker stdout closed" is the same failure: the wrapper worker raises
    # SVError (Fairplay -42812), aborts (fatal signal 6/SIGABRT) before it can
    # send the JSON error, and gamdl only sees the closed stdout.
    if ('fps decrypt failed' in error_lower or 'kdprocessresponseckc' in error_lower
            or 'getpersistentkey' in error_lower or 'worker stdout closed' in error_lower):
        return (
            "Wrapper decryption failed (FairPlay -42812). Known wrapper-v2 issue: the staged "
            "Apple Music libraries are missing the getPersistentKey symbol. Replace the .so "
            "files in rootfs/system/lib64/ with the ones from github.com/WorldObservationLog/"
            "wrapper, rebuild the Docker image from scratch, and log in again (wrapper-v2 "
            "issue #12)."
        )

    # JSON API error responses (e.g., Apple Music, Qobuz)
    try:
        if ('{' in error_str and '}' in error_str) or ('[' in error_str and ']' in error_str):
            import json
            import re
            
            # Find the JSON part
            json_match = re.search(r'(\{.*\}|\[.*\])', error_str, re.DOTALL)
            if json_match:
                data = json.loads(json_match.group(1))
                # Apple Music standard error format
                if isinstance(data, dict) and 'errors' in data and isinstance(data['errors'], list):
                    err = data['errors'][0]
                    title = err.get('title')
                    detail = err.get('detail')
                    if title and detail:
                        return f"{title}: {detail}"
                    return title or detail or "Apple Music API error"
                # Generic JSON error message
                if isinstance(data, dict):
                    return data.get('message') or data.get('error') or data.get('description') or error_str
    except:
        pass

    # JSON API error responses with 404 code (e.g., Qobuz)
    if '"code":404' in error_str or '"code": 404' in error_str:
        return "Not available (404)"
    
    # HTTP status code 404 in plain text
    if 'status code 404' in error_lower or 'error 404' in error_lower:
        return "Not available (404)"

    # Deezer specific errors
    if 'total_reco' in error_lower:
        return "Not available (404)"
    
    # Apple Music errors
    if 'apple music' in error_lower:
        # Preserve specific amdecrypt/decryption agent instructions (handled above now)
            
        if any(keyword in error_lower for keyword in ['ffmpeg', 'remux', 'processing', 'legacy remux']):
            return "Apple Music streaming error (FFmpeg required for processing)"
        
        if 'not authenticated' in error_lower or 'cookies.txt' in error_lower:
            return "Apple Music authentication required (provide cookies.txt or Media User Token)"

        # Surface the actual error for generic failures (format: "... - {actual_error}")
        if " - " in error_str:
            actual = error_str.split(" - ", 1)[-1].strip()
            # If it's a StopIteration codec error, prioritize this specific message
            if 'StopIteration' in actual:
                return "Apple Music error: Requested quality/codec unavailable"
            
            if 5 < len(actual) < 200:
                if actual.startswith("Apple Music:"):
                    return actual
                return f"Apple Music error: {actual}"
        
        # If no specific pattern matched, return the error if it's reasonably sized
        if len(error_str) < 500:
            if " - " in error_str and not error_str.split(" - ", 1)[-1].strip():
                return "Apple Music error: Download failed (unknown cause)"
            if error_str.startswith("Apple Music:") or "Use Wrapper" in error_str or "local decryption service" in error_str.lower():
                return error_str
            return f"Apple Music error: {error_str}"
                
        return "Apple Music error (see logs for details)"

    # Other HTTP status code errors (403, 500, etc.) - 404 is handled above
    import re
    status_match = re.search(r'(?:status code|http error)\s*(\d{3})', error_str, re.IGNORECASE)
    if status_match:
        return f"Request failed (status {status_match.group(1)})"

    # Missing executable (typically ffmpeg when settings point at a stale path)
    if is_missing_executable_error(error_str):
        if 'shaka' not in error_lower and 'packager' not in error_lower:
            return (
                "FFmpeg not found or misconfigured (required for this download). "
                "Install FFmpeg or set Settings > Global > Advanced > FFmpeg Path."
            )

    # Amazon Music / Shaka Packager
    if 'shaka packager' in error_lower and 'not found' in error_lower:
        return (
            "Shaka Packager executable not found but is required.\n"
            "Download it at: https://github.com/shaka-project/shaka-packager/releases/latest\n"
            "Place it in the same folder as orpheus.py (packager-win-x64.exe on Windows)."
        )
    if '3221225477' in error_str or '-1073741819' in error_str or 'access violation' in error_lower:
        if 'packager' in error_lower or 'shaka' in error_lower or 'key=' in error_lower:
            return (
                "Shaka Packager crashed while decrypting (exit 3221225477).\n"
                "Add mp4decrypt.exe from Bento4 next to the app (see bento4.com/downloads), "
                "or use a full Windows 10 install instead of Tiny10."
            )

    # SoundCloud HLS streaming errors
    if 'soundcloud' in error_lower and ('hls' in error_lower or 'hls_unexpected_error_in_try_block' in error_lower):
        if 'ffmpeg' in error_lower or 'url' in error_lower or 'hls_unexpected_error_in_try_block' in error_lower:
            return "SoundCloud streaming error (FFmpeg required for HLS streams)"
        return "SoundCloud streaming error"
    
    # Generic FFmpeg errors
    if 'ffmpeg' in error_lower and ('process failed' in error_lower or 'error opening' in error_lower):
        return "Audio processing error (FFmpeg)"
    
    # Network/URL errors
    if any(phrase in error_lower for phrase in ['url', 'network', 'connection', 'timeout']):
        return "Network/connection error"
    
    # File system errors
    if any(phrase in error_lower for phrase in ['no such file', 'permission denied', 'file not found']):
        return "File system error"
    
    # Authentication errors
    if any(phrase in error_lower for phrase in ['auth', 'login', 'credential', 'token']):
        return "Authentication error"
    
    # Rate limiting
    if any(phrase in error_lower for phrase in ['rate limit', 'too many requests', '429']):
        return "Rate limited - too many requests"
    
    # Generic fallback - try to extract the most relevant part
    if ':' in error_str:
        # Take the last part after the final colon, which is usually the most specific error
        parts = error_str.split(':')
        last_part = parts[-1].strip()
        if 10 < len(last_part) < 100:  # Reasonable length
            return last_part
    
    # If error is too long, truncate it
    if len(error_str) > 120:
        return error_str[:117] + "..."
    
    return error_str

# Helper function to serialize Enums for JSON
def json_enum_serializer(obj):
    if isinstance(obj, Enum):
        return obj.name
    # Let the default encoder raise TypeError for other unserializable types
    raise TypeError(f'Object of type {obj.__class__.__name__} is not JSON serializable')


def _format_path_template(template, tags, setting_name):
    """Format a user-configured path template with a friendly error for bad variables.

    A typo like setting Album Format to ``{track_number}. {artist} - {name}`` would
    otherwise surface as a bare ``KeyError: 'track_number'`` in the download log.
    """
    try:
        return template.format(**tags)
    except KeyError as e:
        unknown = e.args[0] if e.args else '?'
        known = sorted(str(k) for k, v in tags.items() if isinstance(v, (str, int, float, bool)))
        available = ', '.join(known) if known else 'none'
        raise ValueError(
            f"Unknown variable '{{{unknown}}}' in '{setting_name}'. "
            f"Available variables: {available}"
        ) from e
    except ValueError as e:
        raise ValueError(f"Invalid '{setting_name}' template: {e}") from e


class Downloader:
    def __init__(self, settings, module_controls, oprinter, path, third_party_modules=None, use_ansi_colors=True):
        self.global_settings = settings
        self.module_controls = module_controls
        self.oprinter = oprinter
        self.path = path
        self.service = None
        self.service_name = None
        self.download_mode = None
        self.third_party_modules = third_party_modules
        self.temp_dir = None  # Will be set by core.py
        self.indent_number = 0
        self.module_list = module_controls['module_list']
        self.module_settings = module_controls['module_settings']
        self.loaded_modules = module_controls['loaded_modules']
        self.load_module = module_controls['module_loader']
        self.full_settings = None  # Will be set by core.py
        self.use_ansi_colors = use_ansi_colors

        self.print = self.oprinter.oprint
        self.set_indent_number = self.oprinter.set_indent_number

        # PR #2: end-of-run download summary counters
        self.track_download_count = 0
        self.track_skipped_count = 0

        self.track_not_streamable_count = 0
        self.tracks_not_streamable = []

        self.track_download_failed_count = 0
        self.albums_with_failed_tracks = []

        self.total_download_time: float = 0

        self._download_error_log_path = None
        self._download_error_log_context = None
        self._download_error_count = 0
        self._discography_album_path_registry = {}
        self._discography_album_info_cache = {}

    def _skip_existing_files_enabled(self) -> bool:
        """When True, skip tracks whose target file already exists."""
        return bool(self.global_settings.get('general', {}).get('ignore_existing_files', False))

    def _reverify_existing_files_enabled(self) -> bool:
        """When True (and skip-if-exists is on), an existing file is only skipped
        if its duration matches the track's expected duration; mismatched (stale)
        files are removed and re-downloaded so their tags are refreshed."""
        return bool(self.global_settings.get('general', {}).get('reverify_existing_files', False))

    def _merge_same_name_albums_enabled(self) -> bool:
        """When True, same-name editions of an album merge into one folder during
        discography downloads (track conflicts are resolved by duration)."""
        return bool(self.global_settings.get('artist_downloading', {}).get('merge_same_name_albums', False))

    def _platform_folder_name(self) -> str:
        """Display name of the source platform (e.g. 'Apple Music'), used for per-platform subfolders."""
        raw = ''
        if self.service_name:
            ms = self.module_settings.get(self.service_name)
            raw = getattr(ms, 'service_name', None) or self.service_name
        elif getattr(self, 'service', None) is not None:
            raw = getattr(self.service, 'service_name', None) or ''
        name = str(raw or '').strip()
        return sanitise_name(name) if name else ''

    def _platform_base_path(self) -> str:
        """Top-level download base path, optionally nested under a per-platform folder."""
        if not self.global_settings.get('general', {}).get('create_platform_folder', False):
            return self.path
        folder = self._platform_folder_name()
        if not folder:
            return self.path
        return os.path.join(self.path, folder)

    def _prepare_track_download_path(self, track_location: str) -> None:
        """Remove an existing track file so a fresh download can overwrite it."""
        if self._skip_existing_files_enabled():
            return
        try:
            if track_location and os.path.isfile(track_location):
                os.remove(track_location)
        except OSError:
            pass

    def _force_remove_track_file(self, track_location: str) -> None:
        """Remove a stale/partial/untagged file so a retried track is always
        downloaded and tagged from scratch (issue #96). Ignores skip-if-exists."""
        try:
            if track_location and os.path.isfile(track_location):
                os.remove(track_location)
        except OSError:
            pass

    def _get_audio_duration_seconds(self, file_path: str):
        """Duration (seconds) of an existing audio file, or None if unreadable."""
        if not file_path or not os.path.isfile(file_path):
            return None
        try:
            import mutagen
            mf = mutagen.File(file_path)
            if mf is not None and getattr(mf, 'info', None) is not None:
                length = getattr(mf.info, 'length', None)
                if length:
                    return float(length)
        except Exception:
            pass
        return None

    def _existing_file_is_stale(self, track_location: str, track_info) -> bool:
        """With reverify-by-duration enabled, an existing file is stale when its
        audio duration doesn't match the track's expected duration (e.g. an
        untagged or wrong-version leftover from an older build).

        Stale files are removed so the track is downloaded and tagged fresh.
        Files with a matching duration (or whose duration can't be compared)
        keep the normal skip-if-exists behavior."""
        if not self._reverify_existing_files_enabled():
            return False
        if not track_info:
            return False
        expected = getattr(track_info, 'duration', None)
        if not expected:
            return False
        actual = self._get_audio_duration_seconds(track_location)
        if actual is None:
            return False  # unreadable / not audio -> don't guess, keep skip behavior
        try:
            # 2s tolerance: allows small container/codec padding differences
            return abs(float(actual) - float(expected)) > 2.0
        except (TypeError, ValueError):
            return False

    def _resolve_track_filename_conflict(self, track_location: str, track_info):
        """
        Resolve same-name track collisions when merging editions into one folder.

        Returns the path to download to, or None when the track is a duplicate that
        should be skipped (an existing file already holds the same duration).
        """
        if not self._merge_same_name_albums_enabled():
            return track_location
        if not track_location or not os.path.isfile(track_location):
            return track_location

        new_duration = getattr(track_info, 'duration', None)
        if new_duration is None:
            return track_location
        try:
            new_duration = float(new_duration)
        except (TypeError, ValueError):
            return track_location

        tolerance = 1.0  # seconds
        existing = self._get_audio_duration_seconds(track_location)
        if existing is None:
            return track_location
        if abs(existing - new_duration) <= tolerance:
            return None  # duplicate — skip

        # Different duration: find an available numbered variant, or skip when an
        # existing variant already holds this exact track.
        base, ext = os.path.splitext(track_location)
        n = 2
        while True:
            candidate = f'{base} ({n}){ext}'
            if not os.path.isfile(candidate):
                return candidate
            cand_duration = self._get_audio_duration_seconds(candidate)
            if cand_duration is not None and abs(cand_duration - new_duration) <= tolerance:
                return None  # a numbered variant already holds this track
            n += 1

    def _normalize_error_log_dir(self, output_dir: str) -> str:
        if not output_dir:
            output_dir = self._platform_base_path() or '.'
        output_dir = output_dir.replace('\\', '/')
        if not output_dir.endswith('/'):
            output_dir += '/'
        return output_dir

    def _init_download_error_log(self, output_dir: str, context_type: str, context_name: str, context_id: str):
        """Create/overwrite error.txt for a new album, playlist, or similar batch."""
        output_dir = self._normalize_error_log_dir(output_dir)
        self._download_error_log_path = os.path.join(output_dir, 'error.txt')
        self._download_error_log_context = {
            'type': context_type,
            'name': context_name or '',
            'id': context_id or '',
            'service': self.service_name or '',
        }
        self._download_error_count = 0
        header = self._build_download_error_log_header()
        try:
            os.makedirs(output_dir, exist_ok=True)
            with open(self._download_error_log_path, 'w', encoding='utf-8') as f:
                f.write(header)
        except OSError as exc:
            logging.warning('Could not initialize error log at %s: %s', self._download_error_log_path, exc)
            self._download_error_log_path = None

    def _ensure_download_error_log_target(self, output_dir: str):
        """Point error logging at a folder without resetting an active batch log."""
        output_dir = self._normalize_error_log_dir(output_dir)
        error_path = os.path.join(output_dir, 'error.txt')
        if self._download_error_log_path == error_path:
            return
        self._download_error_log_path = error_path
        if self._download_error_log_context is None:
            self._download_error_log_context = {
                'type': 'download',
                'name': '',
                'id': '',
                'service': self.service_name or '',
            }

    def _build_download_error_log_header(self) -> str:
        ctx = self._download_error_log_context or {}
        service = ctx.get('service') or self.service_name or 'unknown'
        context_type = ctx.get('type') or 'download'
        context_name = ctx.get('name') or ''
        context_id = ctx.get('id') or ''
        timestamp = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime())
        lines = [
            '# OrpheusDL — tracks not downloaded',
            f'# Generated: {timestamp}',
            f'# Service: {service}',
        ]
        if context_name or context_id:
            label = context_name
            if context_id:
                label = f'{label} ({context_id})' if label else str(context_id)
            lines.append(f'# {context_type.title()}: {label}')
        lines.append('#')
        return '\n'.join(lines) + '\n'

    def _format_track_error_log_line(
        self,
        reason: str,
        track_id=None,
        track_name=None,
        artists=None,
        track_index=None,
        number_of_tracks=None,
        track_number=None,
        disc_number=None,
        simplify_reason=True,
    ) -> str:
        position = ''
        if track_number and disc_number and int(disc_number) > 1:
            position = f'[disc {int(disc_number)} track {int(track_number)}] '
        elif track_number and number_of_tracks:
            position = f'[track {int(track_number)}/{int(number_of_tracks)}] '
        elif track_number:
            position = f'[track {int(track_number)}] '
        elif track_index and number_of_tracks:
            position = f'[{int(track_index):02d}/{int(number_of_tracks)}] '
        elif track_index:
            position = f'[{int(track_index)}] '
        elif track_number:
            position = f'[track {int(track_number)}] '

        artist_str = ''
        if artists:
            artist_str = ', '.join(str(a) for a in artists if a)
        elif artists is not None:
            artist_str = str(artists)

        title = track_name or 'Unknown track'
        if artist_str:
            title = f'{artist_str} - {title}'

        id_part = ''
        if track_id is not None and str(track_id).strip():
            id_part = f' (id={track_id})'
            track_url = platform_track_url(self.service_name, track_id)
            if track_url:
                id_part += f' | {track_url}'

        reason_text = str(reason).strip() if reason else 'Download failed'
        if simplify_reason:
            reason_text = simplify_error_message(reason_text)
        return f'{position}{title}{id_part}\n  Reason: {reason_text}'

    def _append_download_error_log_line(self, line: str):
        if not self._download_error_log_path:
            return
        try:
            log_dir = os.path.dirname(self._download_error_log_path)
            if log_dir:
                os.makedirs(log_dir, exist_ok=True)
            write_header = not os.path.exists(self._download_error_log_path)
            with open(self._download_error_log_path, 'a', encoding='utf-8') as f:
                if write_header:
                    f.write(self._build_download_error_log_header())
                f.write(line.rstrip() + '\n\n')
            self._download_error_count += 1
        except OSError as exc:
            logging.warning('Could not write to error log %s: %s', self._download_error_log_path, exc)

    def _log_track_download_error(
        self,
        reason: str,
        track_id=None,
        track_info: TrackInfo = None,
        track_name=None,
        artists=None,
        track_index=None,
        number_of_tracks=None,
        album_location: str = '',
    ):
        if album_location:
            self._ensure_download_error_log_target(album_location)
        elif self._platform_base_path():
            self._ensure_download_error_log_target(self._platform_base_path())

        if track_info is not None:
            track_name = track_name or track_info.name
            artists = artists if artists is not None else track_info.artists
            track_id = track_id if track_id is not None else getattr(track_info, 'id', None)
            if not reason and getattr(track_info, 'error', None):
                reason = track_info.error

        track_number = None
        disc_number = None
        if isinstance(track_info, TrackInfo) and track_info.tags:
            track_number = track_info.tags.track_number
            disc_number = track_info.tags.disc_number

        line = self._format_track_error_log_line(
            reason=reason,
            track_id=track_id,
            track_name=track_name,
            artists=artists,
            track_index=track_index,
            number_of_tracks=number_of_tracks,
            track_number=track_number,
            disc_number=disc_number,
            simplify_reason=True,
        )
        self._append_download_error_log_line(line)

    def _make_catalog_track_probe(self):
        """Optional callback to resolve metadata for guessed numeric catalog IDs."""
        service = self.service
        if not service:
            return None
        service_name = (self.service_name or '').lower()
        session = getattr(service, 'session', None)

        if service_name == 'tidal' and session and hasattr(session, 'get_track'):
            def probe(track_id: str):
                try:
                    return session.get_track(str(track_id))
                except Exception as exc:
                    return {'error': str(exc)}
            return probe

        if service_name == 'qobuz' and session and hasattr(session, 'get_track'):
            def probe(track_id: str):
                try:
                    return session.get_track(str(track_id))
                except Exception as exc:
                    return {'error': str(exc)}
            return probe

        if service_name == 'deezer' and session and hasattr(session, 'get_track'):
            def probe(track_id: str):
                try:
                    return session.get_track(str(track_id))
                except Exception as exc:
                    return {'error': str(exc)}
            return probe

        return None

    def _resolve_album_catalog_exclusions(self, album_info):
        return merge_album_exclusions(album_info, probe_callback=self._make_catalog_track_probe())

    def _log_catalog_track_gaps(
        self,
        expected_count: int,
        actual_count: int,
        excluded_tracks=None,
        album_location: str = '',
        context_id: str = '',
        context_type: str = 'album',
    ):
        logged_specific = 0
        if excluded_tracks:
            for item in excluded_tracks:
                if not isinstance(item, dict):
                    continue
                self._log_catalog_excluded_track(item, expected_count, album_location)
                logged_specific += 1

        if not expected_count or expected_count <= actual_count:
            return

        missing = expected_count - actual_count
        unexplained = missing - logged_specific
        if unexplained > 0 and logged_specific == 0:
            browse_url = catalog_summary_url(self.service_name, context_type, context_id)
            browse_hint = f' Check the {context_type} on {browse_url}' if browse_url else ''
            summary_reason = (
                f'Catalog reports {expected_count} tracks but only {actual_count} are in the download list.'
                f'{browse_hint} The missing track(s) were not exposed by the service API '
                f'(may be region-locked or delisted).'
            )
            self._log_track_download_error(
                reason=summary_reason,
                track_name='(could not resolve missing track — see entries above if any)',
                album_location=album_location,
            )

    def _log_catalog_excluded_track(self, item: dict, number_of_tracks=None, album_location: str = ''):
        if not isinstance(item, dict):
            return
        line = self._format_track_error_log_line(
            reason=item.get('reason') or 'Not included in download list',
            track_id=item.get('id'),
            track_name=item.get('name') or item.get('title'),
            artists=item.get('artists') or item.get('artist'),
            track_number=item.get('track_number'),
            disc_number=item.get('disc_number'),
            number_of_tracks=number_of_tracks,
            simplify_reason=False,
        )
        if album_location:
            self._ensure_download_error_log_target(album_location)
        elif self._platform_base_path():
            self._ensure_download_error_log_target(self._platform_base_path())
        self._append_download_error_log_line(line)

    def _finalize_download_error_log(self):
        """Remove error.txt when nothing was logged for this batch."""
        if not self._download_error_log_path:
            return
        if self._download_error_count > 0:
            return
        try:
            if os.path.isfile(self._download_error_log_path):
                with open(self._download_error_log_path, 'r', encoding='utf-8') as f:
                    body = f.read().strip()
                header_only = body.startswith('#') and 'Reason:' not in body
                if not body or header_only:
                    os.remove(self._download_error_log_path)
        except OSError:
            pass
        finally:
            self._download_error_log_path = None
            self._download_error_log_context = None

    def _fetch_metadata(self, track_info: TrackInfo):
        """Fetches lyrics and credits using either the main service or third-party modules."""
        # 1. Fetch Lyrics
        if self.global_settings.get('lyrics', {}).get('embed_lyrics', True) or self.global_settings.get('lyrics', {}).get('save_synced_lyrics', True):
            lyrics_module = self.third_party_modules.get(ModuleModes.lyrics) or self.third_party_modules.get('lyrics', 'default') if self.third_party_modules else 'default'
            lyrics_service = self.service if lyrics_module == 'default' else self.loaded_modules.get(str(lyrics_module).lower())
            
            if lyrics_service and hasattr(lyrics_service, 'get_track_lyrics'):
                try:
                    # Bridge ID if using a third-party module
                    fetch_id = track_info.id
                    fetch_extra_kwargs = track_info.lyrics_extra_kwargs
                    
                    if lyrics_module != 'default' and not self._same_module_name(lyrics_module, self.service_name):
                        self._metadata_print(f'Searching for lyrics on {lyrics_module}...')
                        search_results = self.search_by_tags(str(lyrics_module).lower(), track_info)
                        if search_results:
                            fetch_id = search_results[0].result_id
                            fetch_extra_kwargs = search_results[0].extra_kwargs
                        else:
                            self._metadata_print(f'Lyrics match not found on {lyrics_module}')
                            fetch_id = None

                    if fetch_id:
                        # Guard against slow/hanging lyrics providers so download completion is not blocked.
                        lyrics_timeout_sec = 12
                        executor = ThreadPoolExecutor(max_workers=1)
                        fetch_kwargs = self._prepare_track_fetch_kwargs(
                            fetch_id, fetch_extra_kwargs, lyrics_service.get_track_lyrics
                        )
                        future = executor.submit(lyrics_service.get_track_lyrics, fetch_id, **fetch_kwargs)
                        try:
                            lyrics_info = future.result(timeout=lyrics_timeout_sec)
                        except FuturesTimeoutError:
                            future.cancel()
                            self._metadata_print(f'Could not fetch lyrics: request timed out after {lyrics_timeout_sec}s')
                            lyrics_info = None
                        finally:
                            # Do not block shutdown on timed-out provider calls.
                            executor.shutdown(wait=False, cancel_futures=True)
                        if lyrics_info:
                            track_info.lyrics = lyrics_info.embedded
                            # Pass synced lyrics to the caller via an attribute for saving
                            track_info.synced_lyrics = lyrics_info.synced
                        else:
                            self._metadata_print('No lyrics available for this track')
                except Exception as e:
                    self._metadata_print(f'Could not fetch lyrics: {e}')

            # Fallback: if default/source lyrics are empty, try lrclib when available.
            if not getattr(track_info, 'lyrics', None) and not getattr(track_info, 'synced_lyrics', None):
                if lyrics_module == 'default' and 'lrclib' in self.module_list:
                    try:
                        lrclib_name = 'lrclib'
                        if lrclib_name not in self.loaded_modules:
                            self.load_module(lrclib_name)
                        lrclib_service = self.loaded_modules.get(lrclib_name)
                        if lrclib_service and hasattr(lrclib_service, 'get_track_lyrics'):
                            self._metadata_print('Searching for lyrics on lrclib...')
                            search_results = self.search_by_tags(lrclib_name, track_info)
                            if search_results:
                                fetch_id = search_results[0].result_id
                                fetch_extra_kwargs = search_results[0].extra_kwargs or {}
                                fetch_kwargs = self._prepare_track_fetch_kwargs(
                                    fetch_id, fetch_extra_kwargs, lrclib_service.get_track_lyrics
                                )
                                lyrics_info = lrclib_service.get_track_lyrics(fetch_id, **fetch_kwargs)
                                if lyrics_info:
                                    track_info.lyrics = lyrics_info.embedded
                                    track_info.synced_lyrics = lyrics_info.synced
                            else:
                                self._metadata_print('Lyrics match not found on lrclib')
                    except Exception as e:
                        self._metadata_print(f'Could not fetch fallback lyrics: {e}')

        # 2. Fetch Credits
        credits_module = self.third_party_modules.get(ModuleModes.credits) or self.third_party_modules.get('credits', 'default') if self.third_party_modules else 'default'
        credits_service = self.service if credits_module == 'default' else self.loaded_modules.get(str(credits_module).lower())
        
        if credits_service and hasattr(credits_service, 'get_track_credits'):
            try:
                # Bridge ID if using a third-party module
                fetch_id = track_info.id
                fetch_extra_kwargs = track_info.credits_extra_kwargs
                
                if credits_module != 'default' and not self._same_module_name(credits_module, self.service_name):
                    self.print(f'Searching for credits on {credits_module}...')
                    search_results = self.search_by_tags(str(credits_module).lower(), track_info)
                    if search_results:
                        fetch_id = search_results[0].result_id
                        fetch_extra_kwargs = search_results[0].extra_kwargs
                    else:
                        self.print(f'Credits match not found on {credits_module}')
                        fetch_id = None
                
                if fetch_id:
                    # Store credits_list directly on track_info for tagging
                    fetch_kwargs = self._prepare_track_fetch_kwargs(
                        fetch_id, fetch_extra_kwargs, credits_service.get_track_credits
                    )
                    track_info.credits_list = credits_service.get_track_credits(fetch_id, **fetch_kwargs)
                else:
                    track_info.credits_list = []
            except Exception as e:
                self.print(f'Could not fetch credits: {e}')
                track_info.credits_list = []
        else:
            track_info.credits_list = []

    @staticmethod
    def _same_module_name(module_a, module_b) -> bool:
        """Case-insensitive module name comparison (e.g. 'Tidal' vs 'tidal')."""
        return str(module_a or '').strip().lower() == str(module_b or '').strip().lower()

    @staticmethod
    def _credits_cache_value(cached) -> list | None:
        """Return a contributor list suitable for get_track_credits data[track_id], or None to use the API."""
        if cached is None:
            return None
        if isinstance(cached, list):
            return cached
        if isinstance(cached, dict):
            if 'credits' in cached:
                credits = cached.get('credits')
                return credits if isinstance(credits, list) else None
            # Search/GUI payloads are full track dicts, not contributor caches.
            if any(k in cached for k in ('title', 'album', 'artists', 'duration')):
                return None
        return None

    @staticmethod
    def _prepare_track_fetch_kwargs(fetch_id, fetch_extra_kwargs, method):
        """Normalize search/GUI extra_kwargs for get_track_lyrics / get_track_credits."""
        kwargs = dict(fetch_extra_kwargs or {})
        raw_result = kwargs.pop('raw_result', None)
        kwargs.pop('media_type', None)
        method_name = getattr(method, '__name__', '')

        try:
            sig = inspect.signature(method)
        except (TypeError, ValueError):
            return kwargs

        if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
            if method_name == 'get_track_credits':
                credits_value = Downloader._credits_cache_value(raw_result)
                if credits_value is not None:
                    tid = str(fetch_id) if fetch_id is not None else ''
                    if tid:
                        kwargs.setdefault('data', {})[tid] = credits_value
            elif raw_result is not None and isinstance(raw_result, dict):
                if method_name == 'get_track_lyrics':
                    kwargs.setdefault('track_data', raw_result)
                elif 'data' not in kwargs:
                    tid = str(fetch_id) if fetch_id is not None else ''
                    if tid:
                        kwargs['data'] = {tid: raw_result}
            return kwargs

        allowed = {
            name
            for name, p in sig.parameters.items()
            if name != 'self'
            and p.kind in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            )
        }
        if raw_result is not None and method_name == 'get_track_credits' and 'data' in allowed:
            credits_value = Downloader._credits_cache_value(raw_result)
            if credits_value is not None:
                data = kwargs.get('data')
                if not isinstance(data, dict):
                    data = {}
                tid = str(fetch_id) if fetch_id is not None else ''
                if tid and tid not in data:
                    data = dict(data)
                    data[tid] = credits_value
                    kwargs['data'] = data
        elif raw_result is not None and 'track_data' in allowed and isinstance(raw_result, dict):
            kwargs['track_data'] = raw_result
        elif raw_result is not None and 'data' in allowed:
            tid = str(fetch_id) if fetch_id is not None else ''
            if tid and tid not in kwargs.get('data', {}):
                data = kwargs.get('data')
                if not isinstance(data, dict):
                    data = {}
                data = dict(data)
                data[tid] = raw_result
                kwargs['data'] = data
        return {k: v for k, v in kwargs.items() if k in allowed}

    @staticmethod
    def _ensure_track_info_id(track_info: TrackInfo, track_id):
        """Populate TrackInfo.id when modules omit it (needed for lyrics/credits fetch)."""
        if not track_info:
            return track_info
        if getattr(track_info, 'id', None):
            return track_info
        if track_id is None:
            return track_info
        try:
            track_info.id = str(track_id)
        except Exception:
            pass
        return track_info

    def _metadata_print(self, message: str):
        """Avoid interleaved per-track metadata noise during concurrent downloads."""
        try:
            concurrent_downloads = int(self.global_settings.get('general', {}).get('concurrent_downloads', 1) or 1)
        except Exception:
            concurrent_downloads = 1
        if concurrent_downloads <= 1:
            self.print(message)

    @staticmethod
    def _album_quality_text_parts(quality_str) -> list:
        """Split album/catalog quality text; drop track-count and catalog-number noise."""
        if not quality_str:
            return []
        parts = []
        for part in re.split(r'\s*/\s*', str(quality_str)):
            piece = part.strip()
            if not piece:
                continue
            if re.search(r'\d+\s*tracks?\b', piece, re.I):
                continue
            if re.search(r'\bcat\s*:', piece, re.I):
                continue
            parts.append(piece)
        return parts

    @staticmethod
    def _format_album_quality_display(quality_str) -> str:
        """Human-readable album/catalog quality for download logs (not the global tier setting)."""
        if not quality_str:
            return ''
        text = str(quality_str).strip()
        parts = Downloader._album_quality_text_parts(text)
        if not parts:
            return text
        labels = []
        seen = set()
        for part in parts:
            upper = part.upper()
            label = None
            if 'ATMOS' in upper or '◗◖' in part:
                label = 'Atmos'
            elif '360' in upper and ('REALITY' in upper or 'RA' in upper):
                label = '360RA'
            elif 'HI-RES' in upper or '🅷' in part or 'ʜɪ' in part.lower():
                label = 'Hi-Res'
            elif 'FLAC' in upper:
                label = 'FLAC'
            elif 'OPUS' in upper:
                label = 'OPUS'
            elif 'IMMERSIVE' in upper:
                label = 'Immersive Audio'
            elif re.search(r'\d+(?:\.\d+)?\s*kHz', part, re.I):
                label = part.replace('/', ' / ').strip()
            if label and label.lower() not in seen:
                seen.add(label.lower())
                labels.append(label)
        return ' / '.join(labels) if labels else text

    @staticmethod
    def _album_quality_folder_suffix(quality_str) -> str:
        """Short folder disambiguation label (HI-RES, ATMOS, FLAC, …)."""
        if not quality_str:
            return ''
        parts = Downloader._album_quality_text_parts(quality_str)
        if not parts:
            return sanitise_name(str(quality_str))
        rank = {
            'ATMOS': 50,
            '360RA': 45,
            'IMMERSIVE': 40,
            'HI-RES': 35,
            'FLAC': 25,
            'OPUS': 15,
        }

        def _one_label(part: str) -> str:
            upper = part.upper()
            if 'ATMOS' in upper or '◗◖' in part:
                return 'ATMOS'
            if '360' in upper and ('REALITY' in upper or 'RA' in upper):
                return '360RA'
            if 'HI-RES' in upper or '🅷' in part:
                return 'HI-RES'
            if 'FLAC' in upper:
                return 'FLAC'
            if 'OPUS' in upper:
                return 'OPUS'
            if 'IMMERSIVE' in upper:
                return 'IMMERSIVE'
            if re.search(r'\d+(?:\.\d+)?\s*kHz', part, re.I):
                return sanitise_name(part.replace('/', ' '))
            return sanitise_name(part)

        best = ''
        best_score = -1
        for part in parts:
            label = _one_label(part)
            score = rank.get(label.upper(), 10)
            if score > best_score:
                best_score = score
                best = label
        # Render the chosen label with its icon so folder names match the search/quality display.
        display_map = {
            'ATMOS': '◗◖ ATMOS',
            '360RA': '360RA',
            'IMMERSIVE': 'Immersive Audio',
            'HI-RES': '🅷 HI-RES',
            'FLAC': 'FLAC',
            'OPUS': 'OPUS',
        }
        return sanitise_name(display_map.get(best.upper(), best))

    @staticmethod
    def _quality_path_label(quality_source) -> str:
        """
        Icon-badged, path-safe quality label for the {quality} folder tag.

        Prefers catalog/search labels like "🅷 HI-RES" / "◗◖ ATMOS" over bare codec
        strings (e.g. Tidal reports "FLAC" for Hi-Res albums).
        """
        if not quality_source:
            return ''
        text = str(quality_source).strip()
        if not text:
            return ''
        labels = []
        seen = set()
        for part in (Downloader._album_quality_text_parts(text) or [text]):
            pu = part.upper()
            if 'ATMOS' in pu or '◗◖' in part:
                label = '◗◖ ATMOS'
            elif re.search(r'HI[\s\-_]*RES', pu) or '🅷' in part or 'ʜɪ' in part.lower():
                label = '🅷 HI-RES'
            elif '360' in pu and ('REALITY' in pu or 'RA' in pu):
                label = '360RA'
            elif 'IMMERSIVE' in pu:
                label = 'Immersive Audio'
            elif 'FLAC' in pu:
                label = 'FLAC'
            elif 'OPUS' in pu:
                label = 'OPUS'
            else:
                label = part.strip()
            key = label.lower()
            if label and key not in seen:
                seen.add(key)
                labels.append(label)
        return sanitise_name(' '.join(labels))

    @staticmethod
    def _derive_track_quality_label(track_info) -> str:
        """
        Deterministic quality string derived purely from the resolved track_info
        (codec + bit depth + sample rate).

        Used as the {quality} source for single-track downloads so the folder name is
        identical no matter how the download was triggered (search row vs. pasted URL,
        first download vs. re-download). The transient search "Additional" badge
        (catalog_quality) is not always present, so relying on it produced inconsistent
        folders (e.g. "[🅷 HI-RES]" once, then "[FLAC]" on re-download).
        """
        codec = getattr(track_info, 'codec', None)
        if not codec:
            return ''
        info = codec_data.get(codec)
        if info is None:
            return codec.name
        if info.spatial:
            # Distinguish Sony 360RA (MPEG-H 3D Audio) from Dolby Atmos so folder
            # labels match the search UI: MHA1/MHM1 -> 360RA, EAC3/AC4 -> ATMOS.
            if codec in (CodecEnum.MHA1, CodecEnum.MHM1):
                return '360RA'
            return 'ATMOS'
        if info.lossless:
            bit_depth = getattr(track_info, 'bit_depth', None) or 16
            sample_rate = getattr(track_info, 'sample_rate', None) or 44.1
            try:
                hi_res = int(bit_depth) > 16 or float(sample_rate) > 48.0
            except (TypeError, ValueError):
                hi_res = False
            if hi_res:
                return 'HI-RES'
        return info.pretty_name or codec.name

    # kwargs the GUI attaches for display/logging only — never valid module info-method args
    _DISPLAY_ONLY_KWARGS = ('catalog_quality', 'display_quality', 'download_quality_override')

    @staticmethod
    def _filter_kwargs_for_method(method, kwargs) -> dict:
        """
        Drop GUI-only display kwargs (and any params the module's method can't accept)
        before calling get_album_info / get_track_info / get_playlist_info.

        Modules that accept **kwargs receive everything except the display-only keys.
        """
        if not kwargs:
            return {}
        cleaned = {
            k: v for k, v in kwargs.items()
            if k not in Downloader._DISPLAY_ONLY_KWARGS
        }
        try:
            sig = inspect.signature(method)
        except (TypeError, ValueError):
            return cleaned
        params = sig.parameters.values()
        if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params):
            return cleaned
        allowed = {
            name for name, p in sig.parameters.items()
            if name != 'self'
            and p.kind in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            )
        }
        return {k: v for k, v in cleaned.items() if k in allowed}

    def _get_display_quality(self, extra_kwargs=None, album_info=None):
        """Human-readable quality shown in logs (album/catalog first, then overrides, then global tier)."""
        if album_info and getattr(album_info, 'quality', None):
            catalog_display = self._format_album_quality_display(album_info.quality)
            if catalog_display:
                return catalog_display

        if isinstance(extra_kwargs, dict):
            catalog = extra_kwargs.get('catalog_quality') or extra_kwargs.get('display_quality')
            if catalog:
                catalog_display = self._format_album_quality_display(catalog)
                if catalog_display:
                    return catalog_display

        quality_setting = str(self.global_settings.get('general', {}).get('download_quality', 'high') or 'high').lower()
        if quality_setting == 'hifi':
            pretty_quality = 'HiFi'
        elif quality_setting == 'atmos':
            pretty_quality = 'Atmos'
        else:
            pretty_quality = quality_setting.capitalize()

        # Some GUI context-menu downloads override codec per request (e.g. Amazon HI-RES)
        # without changing the global quality setting.
        if self.service_name and self.service_name.lower() == 'amazonmusic' and isinstance(extra_kwargs, dict):
            max_q = str(extra_kwargs.get('max_track_quality_to_use', '') or '').upper()
            if max_q == 'UHD':
                return 'HiFi'
            if max_q == 'HD':
                return 'Lossless'
            song_codec = str(extra_kwargs.get('song_codec', '') or '').lower()
            if 'hi-res' in song_codec or 'hires' in song_codec:
                return 'HiFi'
            if 'atmos' in song_codec:
                return 'Atmos'
        return pretty_quality

    def _is_auth_or_credentials_error(self, exc):
        """True if the exception is auth/credentials-related (retrying would not help)."""
        if isinstance(exc, AuthenticationError):
            return True
        err_str = str(exc).lower()
        if 'credentials are' in err_str or 'credentials missing' in err_str or 'cookies.txt' in err_str:
            return True
        if 'not authenticated' in err_str or ('authentication' in err_str and 'required' in err_str):
            return True
        if 'credentials are required' in err_str:
            return True
        return False

    def _service_key(self):
        """Normalized service name for error messages (e.g. 'applemusic', 'deezer')."""
        return (self.service_name or '').lower().replace(' ', '') if hasattr(self, 'service_name') and self.service_name else 'service'

    def _normalize_service_error_message(self, msg):
        """Normalize known misleading backend messages for the active service mode."""
        service_key = self._service_key()
        normalized = str(msg).strip()

        # Librespot mode should not instruct users to configure Desktop API requirements.
        if service_key == 'spotify':
            lower_msg = normalized.lower()
            if "spotify download requirements missing" in lower_msg or (
                "spotify.dll" in lower_msg and "spotify-cookies.txt" in lower_msg
            ):
                return (
                    "Spotify authentication expired or was not completed for Librespot mode. "
                    "Complete the browser authorization prompt and retry."
                )

        return normalized

    def _print_info_error_and_fail(self, info_type, resource_id, exc_or_message, failed_entity, drop_level=1):
        """Print streamlined 'Could not get X info for id: service --> message' and then '=== x Entity failed ==='."""
        symbols = self._get_status_symbols()
        service_key = self._service_key()
        msg = self._normalize_service_error_message(exc_or_message)
        # Avoid double prefixing
        if msg.startswith(f"{service_key} --> "):
            msg = msg[len(f"{service_key} --> "):]
        
        # Apple Music / Beatport: Remove the prefix entirely if the message already identifies the service
        if (service_key == 'applemusic' and ('Apple Music' in msg or 'cookies.txt' in msg)) or \
           (service_key == 'beatport' and 'Beatport' in msg) or \
           (service_key == 'deezer' and 'Deezer' in msg) or \
           (service_key == 'qobuz' and 'Qobuz' in msg) or \
           (service_key == 'spotify' and 'Spotify' in msg):
            self.print(f'Could not get {info_type} info for {resource_id}: {msg}', drop_level=drop_level)
        elif service_key != 'service':
            self.print(f'Could not get {info_type} info for {resource_id}: {service_key} --> {msg}', drop_level=drop_level)
        else:
            self.print(f'Could not get {info_type} info for {resource_id}: {msg}', drop_level=drop_level)
        self.print(f'=== {symbols["error"]} {failed_entity} failed ===', drop_level=drop_level)

    def _ensure_can_download_or_abort(self, info_type, resource_id, failed_entity):
        """If the service has ensure_can_download(), call it. On auth/credentials error, print and return False; else return True. Re-raise other errors."""
        ensure_fn = getattr(self.service, 'ensure_can_download', None)
        if not callable(ensure_fn):
            return True
        try:
            ensure_fn()
            return True
        except Exception as e:
            if isinstance(e, SpotifyConfigError):
                raise
            if self._is_auth_or_credentials_error(e):
                self._print_info_error_and_fail(info_type, resource_id, e, failed_entity, drop_level=1)
                return False
            raise

    def _get_spotify_pause_seconds(self):
        """Get the Spotify pause duration from settings (seconds; may be fractional), with fallback."""
        try:
            if hasattr(self, 'full_settings') and self.full_settings and 'modules' in self.full_settings and 'spotify' in self.full_settings['modules']:
                spot = self.full_settings['modules']['spotify']
                raw = spot.get('download_pause_seconds')
                if raw is None or raw == '':
                    return 30.0
                return float(raw)
        except (KeyError, ValueError, TypeError):
            pass
        return 30.0

    def _get_youtube_pause_seconds(self):
        """Get the YouTube pause duration from settings, with fallback to default"""
        try:
            if hasattr(self, 'full_settings') and self.full_settings and 'modules' in self.full_settings and 'youtube' in self.full_settings['modules']:
                return int(self.full_settings['modules']['youtube'].get('download_pause_seconds', 5))
        except (KeyError, ValueError, TypeError):
            pass
        return 5  # Default fallback

    def _get_youtube_download_mode(self):
        """Get the YouTube download mode from settings"""
        try:
            if hasattr(self, 'full_settings') and self.full_settings and 'modules' in self.full_settings and 'youtube' in self.full_settings['modules']:
                return self.full_settings['modules']['youtube'].get('download_mode', 'sequential')
        except (KeyError, ValueError, TypeError):
            pass
        return 'sequential'  # Default fallback

    def _handle_spotify_rate_limit_pause(self, download_result, index, number_of_tracks, service_name_override=None):
        """Helper to handle the Spotify rate-limiting pause consistently.
        Only pauses if download was successful, not the last track, and service is Spotify.

        Librespot mode uses a fixed pause after every track to prevent rate limiting.
        """
        service_name = service_name_override if service_name_override else (self.service_name.lower() if hasattr(self, 'service_name') and self.service_name else "")
        if (service_name == 'spotify' and index < number_of_tracks and 
            download_result is not None and download_result != "RATE_LIMITED" and download_result != "SKIPPED"):
            pause_seconds = self._get_spotify_pause_seconds()
            if pause_seconds <= 0:
                return False
            self._sleep_with_countdown(pause_seconds, drop_level=1, with_padding=True)
            return True
        return False

    def _countdown_indent_prefix(self, drop_level=1):
        return ' ' * (self.oprinter.indent_number - drop_level * self.oprinter.multiplier)

    def _sleep_with_countdown(self, pause_seconds, drop_level=1, with_padding=False):
        """Sleep with a 1s countdown log updating the pause sentence on one line (TTY)."""
        try:
            pause_seconds = float(pause_seconds)
        except (TypeError, ValueError):
            return
        if pause_seconds <= 0:
            return

        if with_padding:
            print()

        use_inplace = sys.stdout.isatty() and self.oprinter.printing_enabled
        indent = self._countdown_indent_prefix(drop_level)
        if not use_inplace:
            remaining_int = int(max(1, pause_seconds + 0.999))
            sec_label = "second" if remaining_int == 1 else "seconds"
            self.print(f'Pausing {remaining_int} {sec_label} to prevent rate limiting...', drop_level=drop_level)
            time.sleep(pause_seconds)
            if with_padding:
                print()
            return

        end_time = time.time() + pause_seconds
        last_remaining = None
        last_line_len = 0
        while True:
            remaining = int(max(0, end_time - time.time()) + 0.999)
            if remaining <= 0:
                break
            if remaining != last_remaining:
                sec_label = "second" if remaining == 1 else "seconds"
                msg = f'Pausing {remaining} {sec_label} to prevent rate limiting...'
                if use_inplace:
                    line = indent + msg
                    pad = max(0, last_line_len - len(line))
                    sys.stdout.write('\r' + line + (' ' * pad))
                    sys.stdout.flush()
                    last_line_len = len(line)
                else:
                    self.print(msg, drop_level=drop_level)
                last_remaining = remaining
            time.sleep(min(1.0, max(0.05, end_time - time.time())))

        if use_inplace and last_line_len:
            sys.stdout.write('\r' + (' ' * last_line_len) + '\r')
            sys.stdout.flush()

        if with_padding:
            print()

    def _get_status_symbols(self):
        """Get platform-appropriate status symbols with universal colors"""
        # ANSI color codes that work across Windows, macOS, and Linux
        GREEN = '\033[92m'    # Green for success
        YELLOW = '\033[33m'   # Golden yellow for skip/warning (closer to #CCA700)
        RED = '\033[91m'      # Red for error
        GRAY = '\033[90m'     # Gray for status text
        RESET = '\033[0m'     # Reset to default color
        
        if not self.use_ansi_colors:
            return {
                'success': '✓',
                'skip': '▶',
                'error': '✗',
                'warning': '⚠',
                'gray_text': '',
                'yellow_text': '',
                'red_text': '',
                'reset': ''
            }
        
        # Use ASCII symbols for Windows Command Prompt compatibility
        if platform.system() == 'Windows':
            return {
                'success': f'{GREEN}+{RESET}',      # Green plus sign for success
                'skip': f'{YELLOW}>{RESET}',        # Yellow greater than for skip/already exists
                'error': f'{RED}x{RESET}',          # Red lowercase x for error/failed
                'warning': f'{YELLOW}!{RESET}',     # Yellow exclamation for warning/rate limited
                'gray_text': GRAY,                  # Gray for general status text
                'yellow_text': YELLOW,              # Yellow for "(already exists)" text
                'red_text': RED,                    # Red for "(failed)" text
                'reset': f'{RESET}'
            }
        else:
            # Use Unicode symbols for Unix/macOS terminals (better Unicode support)
            return {
                'success': f'{GREEN}✓{RESET}',      # Green check mark
                'skip': f'{YELLOW}▶{RESET}',        # Yellow play button
                'error': f'{RED}✗{RESET}',          # Red ballot X for error/failed
                'warning': f'{YELLOW}⚠{RESET}',     # Yellow warning sign
                'gray_text': GRAY,                  # Gray for general status text
                'yellow_text': YELLOW,              # Yellow for "(already exists)" text
                'red_text': RED,                    # Red for "(failed)" text
                'reset': f'{RESET}'
            }

    def create_temp_filename(self):
        """Create a temporary filename in the temp directory"""
        if not self.temp_dir:
            # If temp_dir is not set, create it in the current directory
            self.temp_dir = os.path.join(os.getcwd(), 'temp')
        os.makedirs(self.temp_dir, exist_ok=True)
        return os.path.join(self.temp_dir, str(uuid.uuid4()))

    def search_by_tags(self, module_name, track_info: TrackInfo):
        return self.loaded_modules[str(module_name).lower()].search(DownloadTypeEnum.track, f'{track_info.name} {" ".join(track_info.artists)}', track_info=track_info)

    @staticmethod
    def _was_actual_track_download(result):
        """True when a track download actually transferred data (not skip/rate-limit)."""
        return result is not None and result not in ("SKIPPED", "RATE_LIMITED", "ALREADY_EXISTS")

    def _apply_tidal_inter_track_pacing(self):
        """Apply TIDAL inter-track delay only before a real download (not skipped files)."""
        gate = getattr(self, '_active_tidal_gate', None)
        cfg = getattr(self, '_active_tidal_cfg', None)
        if not gate or not cfg:
            return
        if hasattr(gate, 'wait_for_slot'):
            gate.wait_for_slot()
            gate.arm_next_gap(cfg['delay_min'], cfg['delay_max'])
        else:
            gate.wait_turn(cfg['delay_min'], cfg['delay_max'])

    async def _apply_tidal_inter_track_pacing_async(self):
        """Async variant of _apply_tidal_inter_track_pacing."""
        import asyncio
        gate = getattr(self, '_active_tidal_gate', None)
        cfg = getattr(self, '_active_tidal_cfg', None)
        if not gate or not cfg:
            return
        if hasattr(gate, 'wait_for_slot'):
            await gate.wait_for_slot()
            arm_next = gate.arm_next_gap(cfg['delay_min'], cfg['delay_max'])
            if asyncio.iscoroutine(arm_next):
                await arm_next
        else:
            await gate.wait_turn(cfg['delay_min'], cfg['delay_max'])

    def _get_download_batch_throttle(self):
        """
        Return (tracks_per_batch, pause_seconds).

        Disabled when either value is <= 0 (default: both off via batch size 0).
        """
        general = self.global_settings.get('general', {}) or {}
        try:
            batch_size = int(general.get('throttle_batch_size', 0) or 0)
        except (TypeError, ValueError):
            batch_size = 0
        try:
            pause_seconds = float(general.get('throttle_pause_seconds', 30) or 0)
        except (TypeError, ValueError):
            pause_seconds = 0.0
        if batch_size <= 0 or pause_seconds <= 0:
            return 0, 0.0
        return batch_size, pause_seconds

    def _maybe_batch_throttle_after_track(self, track_index, number_of_tracks, drop_level=1):
        """
        Sequential helper: after every N tracks, pause before continuing.
        track_index is 1-based position in the current album/playlist.
        """
        batch_size, pause_seconds = self._get_download_batch_throttle()
        if not batch_size or not pause_seconds:
            return False
        if track_index <= 0 or track_index >= number_of_tracks:
            return False
        if track_index % batch_size != 0:
            return False
        remaining = int(max(1, pause_seconds + 0.999))
        sec_label = 'second' if remaining == 1 else 'seconds'
        self.print(
            f'Batch throttle: downloaded {track_index} tracks, pausing {remaining} {sec_label}...',
            drop_level=drop_level,
        )
        self._sleep_with_countdown(pause_seconds, drop_level=drop_level, with_padding=True)
        return True

    def _download_tracks_possibly_throttled(
        self,
        track_list,
        download_args_list,
        concurrent_downloads,
        performance_summary_indent=0,
    ):
        """
        Download tracks, optionally in batches with a pause between batches.

        When throttle_batch_size/pause are set, tracks are downloaded in chunks so
        concurrent workers cannot keep hammering the API across the whole playlist.
        """
        batch_size, pause_seconds = self._get_download_batch_throttle()
        total = len(track_list)
        if not batch_size or not pause_seconds or total <= batch_size:
            return self._concurrent_download_tracks(
                track_list, download_args_list, concurrent_downloads, performance_summary_indent
            )

        all_results = []
        num_batches = (total + batch_size - 1) // batch_size
        for batch_num, start in enumerate(range(0, total, batch_size), start=1):
            end = min(start + batch_size, total)
            batch_tracks = track_list[start:end]
            batch_args = download_args_list[start:end]
            self.print(
                f'Batch {batch_num}/{num_batches}: tracks {start + 1}-{end} of {total}',
                drop_level=performance_summary_indent,
            )
            batch_results = self._concurrent_download_tracks(
                batch_tracks, batch_args, concurrent_downloads, performance_summary_indent
            )
            for original_index, result, error in batch_results:
                # Remap batch-local indices to the full track list.
                all_results.append((start + original_index, result, error))
            if end < total:
                remaining = int(max(1, pause_seconds + 0.999))
                sec_label = 'second' if remaining == 1 else 'seconds'
                self.print(
                    f'Batch throttle: pausing {remaining} {sec_label} before next batch...',
                    drop_level=performance_summary_indent,
                )
                self._sleep_with_countdown(
                    pause_seconds, drop_level=performance_summary_indent, with_padding=True
                )
        return all_results

    def _concurrent_download_tracks(self, track_list, download_args_list, concurrent_downloads, performance_summary_indent=0):
        """Helper method to download tracks concurrently using asyncio + aiohttp"""
        if concurrent_downloads <= 1:
            # Fallback to sequential download if concurrent_downloads is 1 or less
            self.print("Using sequential downloads (sync)")
            results = []
            tidal_cfg = None
            tidal_gate = None
            if hasattr(self, 'service_name') and self.service_name:
                from utils.tidal_throttle import resolve_tidal_throttle, TidalInterTrackGateSync
                tidal_cfg = resolve_tidal_throttle(
                    getattr(self, 'full_settings', None), self.service_name
                )
                if tidal_cfg:
                    tidal_gate = TidalInterTrackGateSync()
            self._active_tidal_gate = tidal_gate
            self._active_tidal_cfg = tidal_cfg
            try:
                fallback_start_time = time.time()
                for i, (track_info, args) in enumerate(zip(track_list, download_args_list)):
                    try:
                        result = self.download_track(**args)
                        results.append((i, result, None))
                    except Exception as e:
                        results.append((i, None, e))
                self.total_download_time = time.time() - fallback_start_time
            finally:
                self._active_tidal_gate = None
                self._active_tidal_cfg = None
            return results
        
        # Use asyncio + aiohttp for concurrent downloads
        import asyncio
        import time
        from utils.utils import create_aiohttp_session, download_file_async
        
        # Store original print method
        original_print = self.print
        total_tracks = len(track_list)
        results = [None] * total_tracks
        
        # Performance tracking
        start_time = time.time()
        total_bytes_downloaded = 0
        download_times = []
        concurrent_active = 0
        max_concurrent_seen = 0
        
        tidal_cfg = None
        tidal_start_gate = None
        tidal_rpm = None
        if hasattr(self, 'service_name') and self.service_name:
            from utils.tidal_throttle import (
                resolve_tidal_throttle,
                TidalInterTrackGateAsync,
                RequestsPerMinuteLimiterAsync,
            )
            tidal_cfg = resolve_tidal_throttle(
                getattr(self, 'full_settings', None), self.service_name
            )
            if tidal_cfg:
                tidal_start_gate = TidalInterTrackGateAsync()
                if tidal_cfg.get('rpm', 0) > 0:
                    tidal_rpm = RequestsPerMinuteLimiterAsync(tidal_cfg['rpm'])
        self._active_tidal_gate = tidal_start_gate
        self._active_tidal_cfg = tidal_cfg
        
        async def download_worker_async(session, index, args):
            """Async worker function to download a single track - OPTIMIZED VERSION"""
            nonlocal concurrent_active, max_concurrent_seen, total_bytes_downloaded
            
            # Track concurrency
            concurrent_active += 1
            max_concurrent_seen = max(max_concurrent_seen, concurrent_active)
            
            track_start_time = time.time()
            bytes_downloaded = 0
            
            try:
                # Get track info ONCE and pass it to the download function
                track_id = args['track_id']
                
                # Extract display ID for logging to avoid printing full dictionary
                display_track_id = track_id
                if isinstance(track_id, dict):
                    display_track_id = track_id.get('id', 'Unknown')
                elif hasattr(track_id, 'id'): # Handle object with id attribute
                     display_track_id = getattr(track_id, 'id', 'Unknown')
                elif isinstance(track_id, str):
                    # Handle stringified dictionary
                    if track_id.strip().startswith('{') or "%7B" in track_id:
                        import ast
                        import urllib.parse
                        try:
                            clean_id = track_id
                            if "%7B" in clean_id:
                                clean_id = urllib.parse.unquote(clean_id)
                            
                            if clean_id.strip().startswith('{'):
                                 try:
                                     potential_data = ast.literal_eval(clean_id)
                                     if isinstance(potential_data, dict) and 'id' in potential_data:
                                         display_track_id = potential_data.get('id')
                                 except (ValueError, SyntaxError):
                                     # Fallback: simple string extraction
                                     if "'id': '" in clean_id:
                                         start = clean_id.find("'id': '") + 7
                                         end = clean_id.find("'", start)
                                         if start > 6 and end > start:
                                             display_track_id = clean_id[start:end]
                        except:
                            pass
                
                track_name = f"Track {display_track_id}"
                
                # Get track info and download info (API calls) - DO THIS ONCE PER TRACK IN THREAD POOL
                try:
                    quality_tier = QualityEnum[self.global_settings['general']['download_quality'].upper()]
                    codec_options = CodecOptions(
                        spatial_codecs = self.global_settings['codecs']['spatial_codecs'],
                        proprietary_codecs = self.global_settings['codecs']['proprietary_codecs'],
                    )
                    
                    # CRITICAL FIX: Move API calls to thread pool to avoid blocking event loop
                    loop = asyncio.get_event_loop()
                    
                    # SINGLE API CALL: Get track info once - IN THREAD POOL
                    # Create a wrapper function to handle the extra_kwargs properly
                    def get_track_info_wrapper():
                        return self.service.get_track_info(track_id, quality_tier, codec_options, **args.get('extra_kwargs', {}))
                    
                    if tidal_rpm is not None:
                        await tidal_rpm.acquire()
                    track_info = await loop.run_in_executor(None, get_track_info_wrapper)
                    track_info = self._ensure_track_info_id(track_info, track_id)
                    file_sep = resolve_filename_separator(self.global_settings.get('formatting'))
                    track_name = f"{file_sep.join(track_info.artists)} - {track_info.name}"
                    self._apply_track_index_to_tags(
                        track_info,
                        args.get('track_index', 0),
                        args.get('number_of_tracks', 0),
                    )

                    # PR #4: M3U-only mode - record track in playlist file without downloading audio
                    m3u_only = self.global_settings['playlist'].get('m3u_only', False)
                    is_playlist_ctx = hasattr(self, 'download_mode') and self.download_mode is DownloadTypeEnum.playlist
                    if m3u_only and is_playlist_ctx:
                        track_location = self._create_track_location(args.get('album_location', ''), track_info, extra_kwargs=args.get('extra_kwargs', {}))
                        m3u_path = args.get('m3u_playlist')
                        if m3u_path:
                            await loop.run_in_executor(None, self._add_track_m3u_playlist, m3u_path, track_info, track_location)
                        return (index, track_name, "SKIPPED", None, None, 0, 0)

                    # Check if file already exists BEFORE getting download info (for temp file modules like Deezer)
                    if self._skip_existing_files_enabled() and track_info:
                        track_location = self._create_track_location(args.get('album_location', ''), track_info, extra_kwargs=args.get('extra_kwargs', {}))
                        if await loop.run_in_executor(None, os.path.isfile, track_location):
                            # PR #4: skipped tracks must still appear in the M3U
                            m3u_path = args.get('m3u_playlist')
                            if m3u_path:
                                await loop.run_in_executor(None, self._add_track_m3u_playlist, m3u_path, track_info, track_location)
                            return (index, track_name, "SKIPPED", None, None, 0, 0)

                    await self._apply_tidal_inter_track_pacing_async()
                    
                    # SINGLE API CALL: Get download info once - IN THREAD POOL
                    def get_download_info_wrapper():
                        # Check if track_info has download_extra_kwargs (like Qobuz, TIDAL, Deezer)
                        if hasattr(track_info, 'download_extra_kwargs') and track_info.download_extra_kwargs:
                            return self.service.get_track_download(**track_info.download_extra_kwargs)
                        else:
                            # Try the full signature first (for modules that support it)
                            try:
                                return self.service.get_track_download(track_id, quality_tier, codec_options, **args.get('extra_kwargs', {}))
                            except TypeError:
                                # Fallback for modules with simpler signatures
                                return self.service.get_track_download(track_id, quality_tier)
                                
                    if tidal_rpm is not None:
                        await tidal_rpm.acquire()
                    download_info = await loop.run_in_executor(None, get_download_info_wrapper)
                    
                except Exception as e:
                    error_msg = str(e)
                    track_name = f"Track {display_track_id}"
                    return (index, track_name, f"Could not get track/download info: {error_msg}", None, Exception(f"Could not get track/download info for {display_track_id}: {error_msg}"), 0, 0)

                # Pass both track_info and download_info to avoid double API calls
                result = await self._download_track_async(
                    session, 
                    track_info=track_info, 
                    download_info=download_info,
                    **args, 
                    verbose=False
                )

                track_duration = time.time() - track_start_time

                # Handle the return format from _download_track_async
                if isinstance(result, tuple):
                    # New format: (file_location, bytes_downloaded)
                    file_location, bytes_downloaded = result
                    if file_location is None:
                        # Track already existed or failed
                        if bytes_downloaded == 0:
                            return (index, track_name, "ERROR", None, Exception("Download failed"), 0, track_duration)
                        else:
                            return (index, track_name, "ERROR", None, Exception("Download failed"), 0, track_duration)
                    else:
                        # Successfully downloaded
                        return (index, track_name, None, file_location, None, bytes_downloaded, track_duration)
                else:
                    # Old format compatibility - estimate download size
                    if result is None:
                        # Track download failed - report as error
                        return (index, track_name, "ERROR", None, Exception("Download failed"), 0, track_duration)
                    elif result == "ALREADY_EXISTS":
                        # Track already existed - report as skipped
                        return (index, track_name, "SKIPPED", None, None, 0, track_duration)
                    elif result == "RATE_LIMITED":
                        # Rate limited - report as rate limited
                        return (index, track_name, "RATE_LIMITED", "RATE_LIMITED", None, 0, track_duration)
                    elif isinstance(result, str) and result not in ["ALREADY_EXISTS", "RATE_LIMITED"]:
                        # Specific error messages - pass them through as status
                        return (index, track_name, result, None, Exception(result), 0, track_duration)
                    else:
                        # Successfully downloaded - estimate 8MB
                        bytes_downloaded = 8 * 1024 * 1024  # 8MB estimate
                        return (index, track_name, None, result, None, bytes_downloaded, track_duration)

            except Exception as e:
                track_duration = time.time() - track_start_time
                # Extract display ID again in catch block to be safe
                safe_display_id = args.get('track_id', 'Unknown')
                if isinstance(safe_display_id, dict):
                    safe_display_id = safe_display_id.get('id', 'Unknown')
                elif hasattr(safe_display_id, 'id'):
                     safe_display_id = getattr(safe_display_id, 'id', 'Unknown')
                return (index, f"Track {safe_display_id}", e, None, e, 0, track_duration)
            finally:
                concurrent_active -= 1
        
        async def run_concurrent_downloads():
            """Main async function to coordinate downloads"""
            nonlocal total_bytes_downloaded
            
            # Disable progress bars globally if the setting is disabled
            from utils.utils import set_progress_bars_enabled
            progress_bar_setting = self.global_settings['general'].get('progress_bar', False)
            set_progress_bars_enabled(progress_bar_setting)
            
            async with create_aiohttp_session() as session:
                # Create semaphore to limit concurrent downloads
                semaphore = asyncio.Semaphore(concurrent_downloads)
                
                async def bounded_download(index, args):
                    async with semaphore:
                        return await download_worker_async(session, index, args)
                
                # Create tasks for all downloads
                tasks = [bounded_download(i, args) for i, args in enumerate(download_args_list)]
                
                # Progress tracking
                symbols = self._get_status_symbols()
                completed_count = 0
                total_digits = len(str(total_tracks))
                
                # Process downloads as they complete (OUT OF ORDER!)
                results_temp = []
                
                for coro in asyncio.as_completed(tasks):
                    try:
                        result = await coro
                        index, track_name, status, download_result, error, bytes_dl, duration = result
                        
                        completed_count += 1
                        total_bytes_downloaded += bytes_dl
                        if duration > 0:
                            download_times.append(duration)
                        
                        # Display progress with sequential numbering for user-friendly tracking
                        track_number = completed_count  # Use sequential numbering (1-based)
                        
                        if status == "SKIPPED":
                            self.print(f"{track_number:0{total_digits}d}/{total_tracks} {symbols['skip']} {track_name} {symbols['yellow_text']}(already exists){symbols['reset']}", drop_level=performance_summary_indent)
                        elif status == "RATE_LIMITED":
                            self.print(f"{track_number:0{total_digits}d}/{total_tracks} {symbols['warning']} {track_name} (rate limited)", drop_level=performance_summary_indent)
                        elif status is not None:
                            # Error case
                            if isinstance(status, str) and status.startswith("Could not get track info: "):
                                error_msg = status.replace("Could not get track info: ", "")
                            elif isinstance(status, str) and status.startswith("Could not get track/download info: "):
                                error_msg = status.replace("Could not get track/download info: ", "")
                            else:
                                error_msg = str(status)
                            simplified_error = simplify_error_message(error_msg)
                            self.print(
                                f"{track_number:0{total_digits}d}/{total_tracks} {symbols['error']} {track_name}: "
                                f"{simplified_error} {symbols['red_text']}(failed){symbols['reset']}",
                                drop_level=performance_summary_indent,
                            )
                            args_for_log = download_args_list[index] if index < len(download_args_list) else {}
                            self._log_track_download_error(
                                reason=simplified_error,
                                track_id=args_for_log.get('track_id'),
                                track_name=track_name,
                                track_index=args_for_log.get('track_index') or track_number,
                                number_of_tracks=total_tracks,
                                album_location=args_for_log.get('album_location', ''),
                            )
                        else:
                            # Success
                            self.print(f"{track_number:0{total_digits}d}/{total_tracks} {symbols['success']} {track_name}", drop_level=performance_summary_indent)
                        
                        # Flush output to ensure immediate display in GUI
                        import sys
                        if hasattr(sys.stdout, 'flush'):
                            sys.stdout.flush()
                        
                        # Store result for final processing
                        results_temp.append((index, download_result, error))
                        
                    except Exception as e:
                        completed_count += 1
                        simplified_error = simplify_error_message(str(e))
                        self.print(f"???/{total_tracks} {symbols['error']} Track (unknown): {simplified_error} {symbols['red_text']}(failed){symbols['reset']}", drop_level=performance_summary_indent)
                        self._log_track_download_error(
                            reason=simplified_error,
                            track_name='Unknown track',
                            number_of_tracks=total_tracks,
                            album_location=(download_args_list[0].get('album_location', '') if download_args_list else ''),
                        )
                        # Flush output to ensure immediate display in GUI
                        import sys
                        if hasattr(sys.stdout, 'flush'):
                            sys.stdout.flush()
                        results_temp.append((len(results_temp), None, e))
                
                return results_temp
        
        # Run the async downloads with Windows compatibility
        try:
            import platform
            
            self.print(f"Using {concurrent_downloads} concurrent downloads for {total_tracks} tracks", drop_level=performance_summary_indent)
            
            if platform.system() == 'Windows':
                # For Windows, set the event loop policy to avoid SelectorEventLoop issues
                asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
            if hasattr(asyncio, 'run'):
                # Python 3.7+
                results_temp = asyncio.run(run_concurrent_downloads())
            else:
                # Python 3.6 compatibility
                if platform.system() == 'Windows':
                    loop = asyncio.ProactorEventLoop()
                else:
                    loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                try:
                    results_temp = loop.run_until_complete(run_concurrent_downloads())
                finally:
                    loop.close()
                    
        except Exception as e:
            original_print(f"❌ Error in async downloads: {e}", drop_level=1)
            original_print("🔄 Falling back to sync downloads")
            # Fallback to sequential downloads
            results = []
            for i, (track_info, args) in enumerate(zip(track_list, download_args_list)):
                try:
                    result = self.download_track(**args)
                    results.append((i, result, None))
                except Exception as e:
                    results.append((i, None, e))
            return results
        finally:
            self._active_tidal_gate = None
            self._active_tidal_cfg = None
        
        # Performance summary
        total_time = time.time() - start_time
        self.total_download_time = total_time
        if total_time > 0:
            avg_concurrent = len(download_times) / total_time if download_times else 0
            total_mb = total_bytes_downloaded / (1024 * 1024)
            overall_speed_mbps = (total_mb / total_time) * 8 if total_time > 0 else 0
            avg_track_time = sum(download_times) / len(download_times) if download_times else 0
            
            # Format time as minutes:seconds
            minutes = int(total_time // 60)
            seconds = total_time % 60
            if minutes > 0:
                time_str = f"{minutes}m {seconds:.1f}s"
            else:
                time_str = f"{seconds:.1f}s"
            
            # performance metrics removed for cleaner log output as requested
            pass
            # if total_mb > 0:
            #     original_print(f"Download speed: {overall_speed_mbps:.0f} Mbps", drop_level=performance_summary_indent)
            #     original_print(f"Download time: {time_str}", drop_level=performance_summary_indent)
            # else:
            #     # Don't assume tracks already existed - they might have failed
            #     original_print(f"Download time: {time_str}", drop_level=performance_summary_indent)
        
        # Convert results to expected format
        for index, download_result, error in results_temp:
            if index < len(results):
                results[index] = (index, download_result, error)
        
        # Count actual results for final summary
        actual_downloaded = sum(1 for r in results if r and r[2] is None and r[1] is not None)  # Newly downloaded
        actual_already_existed = sum(1 for r in results if r and r[2] is None and r[1] is None)  # Already existed
        actual_failed = sum(1 for r in results if r and r[2] is not None)  # Failed with error

        # PR #2: accumulate batch-level counters (concurrent mode only; the per-track
        # success/skip/error counters in download_track cover sequential mode)
        self.track_download_count += actual_downloaded
        self.track_skipped_count += actual_already_existed
        self.track_download_failed_count += actual_failed
        
        # Show final summary only when there are failures
        if actual_failed > 0:
            # Check if most failures are SoundCloud FFmpeg-related
            ffmpeg_errors = sum(1 for r in results if r and r[2] is not None and 
                              isinstance(r[2], Exception) and 
                              'FFmpeg required for HLS streams' in str(r[2]))
            
            if actual_downloaded > 0 and actual_already_existed > 0:
                original_print(f"Summary: {actual_downloaded} downloaded, {actual_already_existed} already existed, {actual_failed} failed.", drop_level=performance_summary_indent)
            elif actual_downloaded > 0:
                original_print(f"Summary: {actual_downloaded} downloaded, {actual_failed} failed.", drop_level=performance_summary_indent)
            elif actual_already_existed > 0:
                original_print(f"Summary: {actual_already_existed} already existed, {actual_failed} failed.", drop_level=performance_summary_indent)
            else:
                original_print(f"Summary: {actual_failed} failed.", drop_level=performance_summary_indent)
            
            # Add helpful FFmpeg message if many SoundCloud HLS errors occurred
            if ffmpeg_errors > 0 and ffmpeg_errors >= actual_failed * 0.8:  # 80% or more are FFmpeg errors
                original_print("", drop_level=performance_summary_indent)  # Blank line
                original_print("NOTE: Most failures are due to missing FFmpeg.", drop_level=performance_summary_indent)
                original_print("SoundCloud requires FFmpeg for HLS stream processing.", drop_level=performance_summary_indent)
                original_print("Please install FFmpeg or configure it in Settings > Global > Advanced.", drop_level=performance_summary_indent)
        
        return results


    def _add_track_m3u_playlist(self, m3u_playlist: str, track_info: TrackInfo, track_location: str):
        if self.global_settings['playlist']['extended_m3u']:
            with open(m3u_playlist, 'a', encoding='utf-8') as f:
                # if no duration exists default to -1
                duration = track_info.duration if track_info.duration else -1
                # write the extended track header
                f.write(f'#EXTINF:{duration}, {track_info.artists[0]} - {track_info.name}\n')

        with open(m3u_playlist, 'a', encoding='utf-8') as f:
            if self.global_settings['playlist']['paths_m3u'] == "absolute":
                # add the absolute paths to the playlist
                f.write(f'{os.path.abspath(track_location)}\n')
            else:
                # add the relative paths to the playlist by subtracting the track_location with the m3u_path
                f.write(f'{os.path.relpath(track_location, os.path.dirname(m3u_playlist))}\n')

            # add an extra new line to the extended format
            f.write('\n') if self.global_settings['playlist']['extended_m3u'] else None

    def download_playlist(self, playlist_id, custom_module=None, extra_kwargs=None):
        import time
        playlist_start_time = time.time()  # Track total playlist download time
        
        self.set_indent_number(1)

        service_name_lower = ""
        if hasattr(self, 'service_name') and self.service_name:
            service_name_lower = self.service_name.lower()

        # Prepare kwargs for get_playlist_info, making a copy to modify
        kwargs_for_playlist_info = {}
        if extra_kwargs:
            kwargs_for_playlist_info.update(extra_kwargs)

        # Strip GUI-only display kwargs (e.g. catalog_quality) the module's signature can't accept
        kwargs_for_playlist_info = self._filter_kwargs_for_method(
            self.service.get_playlist_info, kwargs_for_playlist_info
        )

        if service_name_lower == 'beatport':
            if 'data' in kwargs_for_playlist_info:
                logging.debug(f"Removing 'data' from extra_kwargs for {self.service_name}.get_playlist_info as it is unexpected.")
                kwargs_for_playlist_info.pop('data', None)

        if not self._ensure_can_download_or_abort('playlist', playlist_id, 'Playlist'):
            return []

        try:
            playlist_info: PlaylistInfo = self.service.get_playlist_info(playlist_id, **kwargs_for_playlist_info)
        except Exception as e:
            if isinstance(e, SpotifyConfigError):
                raise
            if self._is_auth_or_credentials_error(e):
                self._print_info_error_and_fail('playlist', playlist_id, e, 'Playlist', drop_level=1)
            else:
                normalized_msg = self._normalize_service_error_message(e)
                self.print(f'Could not get playlist info for {playlist_id}: {simplify_error_message(normalized_msg)}', drop_level=1)
                symbols = self._get_status_symbols()
                self.print(f'=== {symbols["error"]} Playlist failed ===', drop_level=1)
            return []

        if not playlist_info:
            logging.warning(f"Could not retrieve playlist info for {playlist_id} from {self.service_name}. Skipping playlist.")
            return []

        # PR #4: M3U-only mode generates the playlist file without downloading audio
        m3u_only_mode = self.global_settings['playlist'].get('m3u_only', False)
        if m3u_only_mode:
            self.print(f'=== Generating M3U for playlist {playlist_info.name} ({playlist_id}) ===', drop_level=1)
        else:
            self.print(f'=== Downloading playlist {playlist_info.name} ({playlist_id}) ===', drop_level=1)
        self.print(f'Playlist creator: {playlist_info.creator}')
        if playlist_info.release_year: self.print(f'Playlist creation year: {playlist_info.release_year}')
        if playlist_info.duration: self.print(f'Duration: {beauty_format_seconds(playlist_info.duration)}')
        number_of_tracks = len(playlist_info.tracks)
        self.print(f'Number of tracks: {number_of_tracks!s}')
        
        # Sanitize and shorten playlist name for filesystem
        safe_playlist_name = sanitise_name(playlist_info.name)
        if len(safe_playlist_name) > 50: # Truncate long names
            safe_playlist_name = safe_playlist_name[:50]

        playlist_tags = {k: sanitise_name(v) for k, v in asdict(playlist_info).items()}
        playlist_tags['name'] = safe_playlist_name # Use the safe name for path formatting
        playlist_tags['explicit'] = ' 🅴' if playlist_info.explicit else ''
        playlist_tags['platform'] = self._platform_folder_name()
        playlist_path_formatted_name = _format_path_template(
            self.global_settings['formatting']['playlist_format'], playlist_tags, 'Playlist folder format'
        )
        playlist_path_raw = os.path.join(self._platform_base_path(), playlist_path_formatted_name)
        # fix path byte limit
        playlist_path = fix_byte_limit(playlist_path_raw)
        if (
            os.path.normpath(playlist_path) != os.path.normpath(playlist_path_raw)
            and self.global_settings.get('advanced', {}).get('debug_mode', False)
        ):
            self.print('⚠ Path too long, playlist folder name was truncated for filesystem safety.')
        playlist_path += '/'
        os.makedirs(playlist_path, exist_ok=True)

        # PR #4: playlist sync - skip existing tracks and detect tracks removed from
        # the playlist since the previous sync (optionally deleting orphaned files).
        sync_mode = self.global_settings['playlist'].get('sync', False)
        sync_remove_orphaned = self.global_settings['playlist'].get('sync_remove_orphaned', False)
        sync_manifest_path = os.path.join(playlist_path, '.orpheus_sync.json')
        old_manifest = {}
        if sync_mode and os.path.isfile(sync_manifest_path):
            try:
                with open(sync_manifest_path, 'r', encoding='utf-8') as _f:
                    old_manifest = json.load(_f).get('tracks', {})
            except Exception:
                old_manifest = {}

        def _get_clean_track_id(track_id_or_info):
            if isinstance(track_id_or_info, dict):
                return str(track_id_or_info.get('id', ''))
            if hasattr(track_id_or_info, 'id'):
                return str(track_id_or_info.id)
            return str(track_id_or_info)

        if sync_mode:
            current_id_set = {_get_clean_track_id(t) for t in playlist_info.tracks}
            removed_ids = set(old_manifest.keys()) - current_id_set
            if removed_ids:
                print()
                self.print(f'{len(removed_ids)} track(s) no longer in playlist:', drop_level=1)
                for rid in removed_ids:
                    rel_path = old_manifest.get(rid)
                    if rel_path:
                        full_path = os.path.join(playlist_path, rel_path)
                        if sync_remove_orphaned:
                            if os.path.isfile(full_path):
                                os.remove(full_path)
                                self.print(f'  Deleted: {rel_path}', drop_level=1)
                            else:
                                self.print(f'  Already gone: {rel_path}', drop_level=1)
                        else:
                            status = '(on disk)' if os.path.isfile(full_path) else '(not found on disk)'
                            self.print(f'  {rel_path} {status}', drop_level=1)
                    else:
                        self.print(f'  Track {rid} removed (path unknown)', drop_level=1)
        sync_new_entries = {}  # track_id -> relative_path, populated during download loop

        self._init_download_error_log(playlist_path, 'playlist', playlist_info.name, playlist_id)
        expected_playlist_tracks = playlist_info.num_tracks_from_api or playlist_info.num_tracks
        playlist_exclusions = getattr(playlist_info, 'excluded_tracks', None) or []
        self._log_catalog_track_gaps(
            expected_playlist_tracks,
            number_of_tracks,
            playlist_exclusions,
            playlist_path,
            context_id=playlist_id,
            context_type='playlist',
        )
        
        if playlist_info.cover_url:
            self.print('Downloading playlist cover')
            download_file(playlist_info.cover_url, f'{playlist_path}cover.{playlist_info.cover_type.name}', artwork_settings=self._get_artwork_settings(is_external=True))
        
        colored_platform = get_colored_platform_name(self.module_settings[self.service_name].service_name)
        self.print(f'Platform: {colored_platform}')
        
        # Display selected quality (global + per-request overrides)
        pretty_quality = self._get_display_quality(extra_kwargs)
        self.print(f'Quality: {pretty_quality}')
        
        if playlist_info.animated_cover_url and self.global_settings['covers']['save_animated_cover']:
            self.print('Downloading animated playlist cover')
            download_file(playlist_info.animated_cover_url, playlist_path + 'cover.mp4', enable_progress_bar=self.global_settings['general'].get('progress_bar', False))
        
        if playlist_info.description:
            with open(playlist_path + 'description.txt', 'w', encoding='utf-8') as f: f.write(playlist_info.description)

        m3u_playlist_path = None
        if self.global_settings['playlist']['save_m3u']:
            if self.global_settings['playlist']['paths_m3u'] not in {"absolute", "relative"}:
                raise ValueError(f'Invalid value for paths_m3u: "{self.global_settings["playlist"]["paths_m3u"]}",'
                                 f' must be either "absolute" or "relative"')

            m3u_playlist_path = os.path.join(playlist_path, f'{safe_playlist_name}.m3u')

            # create empty file
            with open(m3u_playlist_path, 'w', encoding='utf-8') as f:
                f.write('')

            # if extended format add the header
            if self.global_settings['playlist']['extended_m3u']:
                with open(m3u_playlist_path, 'a', encoding='utf-8') as f:
                    f.write('#EXTM3U\n\n')

        tracks_errored = set()
        rate_limited_tracks = [] # Initialize list for deferred tracks
        if custom_module:
            supported_modes = self.module_settings[custom_module].module_supported_modes 
            if ModuleModes.download not in supported_modes and ModuleModes.playlist not in supported_modes:
                raise Exception(f'Module "{custom_module}" cannot be used to download a playlist') # TODO: replace with ModuleDoesNotSupportAbility
            self.print(f'Service used for downloading: {self.module_settings[custom_module].service_name}')
            original_service = str(self.service_name)
            self.load_module(custom_module)
            for index, track_id in enumerate(playlist_info.tracks, start=1):
                self.set_indent_number(2)
                print()
                self.print(f'Track {index}/{number_of_tracks}', drop_level=1)
                quality_tier = QualityEnum[self.global_settings['general']['download_quality'].upper()]
                codec_options = CodecOptions(
                    spatial_codecs = self.global_settings['codecs']['spatial_codecs'],
                    proprietary_codecs = self.global_settings['codecs']['proprietary_codecs'],
                )
                track_info: TrackInfo = self.loaded_modules[original_service].get_track_info(track_id, quality_tier, codec_options, **playlist_info.track_extra_kwargs)
                
                self.service = self.loaded_modules[custom_module]
                self.service_name = custom_module
                results = self.search_by_tags(custom_module, track_info)
                track_id_new = results[0].result_id if len(results) else None
                
                if track_id_new:
                    self.download_track(track_id_new, album_location=playlist_path, track_index=index, number_of_tracks=number_of_tracks, indent_level=2, m3u_playlist=m3u_playlist_path, extra_kwargs=results[0].extra_kwargs)
                else:
                    tracks_errored.add(f'{track_info.name} - {track_info.artists[0]}')
                    self._log_track_download_error(
                        reason='Track not found on alternate download service',
                        track_id=track_id,
                        track_info=track_info,
                        track_index=index,
                        number_of_tracks=number_of_tracks,
                        album_location=playlist_path,
                    )
                    if ModuleModes.download in self.module_settings[original_service].module_supported_modes:
                        self.service = self.loaded_modules[original_service]
                        self.service_name = original_service
                        self.print(f'Track {track_info.name} not found, using the original service as a fallback', drop_level=1)
                        self.download_track(track_id, album_location=playlist_path, track_index=index, number_of_tracks=number_of_tracks, indent_level=2, m3u_playlist=m3u_playlist_path, extra_kwargs=playlist_info.track_extra_kwargs)
                    else:
                        self.print(f'Track {track_info.name} not found, skipping')
                self._maybe_batch_throttle_after_track(index, number_of_tracks, drop_level=1)
        else:
            # Get concurrent downloads setting
            concurrent_downloads = self.global_settings['general'].get('concurrent_downloads', 1)
            
            # Force sequential downloads for specific modules or when concurrent_downloads is 1
            service_name_lower = ""
            if hasattr(self, 'service_name') and self.service_name:
                service_name_lower = self.service_name.lower()
            
            # Check if sequential downloads should be forced
            force_sequential = False
            sequential_reason = ""
            
            if concurrent_downloads == 1:
                force_sequential = True
                sequential_reason = "concurrent_downloads setting is 1"
            elif service_name_lower == 'spotify':
                force_sequential = True
                sequential_reason = "Spotify (rate limiting protection)"
            elif service_name_lower == 'youtube' and self._get_youtube_download_mode() == 'sequential':
                force_sequential = True
                sequential_reason = "YouTube (rate limiting protection)"
            elif service_name_lower == 'applemusic':
                force_sequential = True
                sequential_reason = "Apple Music"
            
            if force_sequential:
                concurrent_downloads = 1
                print()  # Add blank line before sequential downloads message
                self.print(f"Using sequential downloads for {sequential_reason}")
            
            if concurrent_downloads > 1 and len(playlist_info.tracks) > 1:
                # Prepare download arguments for all tracks
                download_args_list = []
                for index, track_id_or_info in enumerate(playlist_info.tracks, start=1):
                    actual_track_id_str_for_download = track_id_or_info.id if isinstance(track_id_or_info, TrackInfo) else str(track_id_or_info)
                    
                    download_args = {
                        'track_id': actual_track_id_str_for_download,
                        'album_location': playlist_path,
                        'track_index': index,
                        'number_of_tracks': number_of_tracks,
                        'indent_level': 1,
                        'm3u_playlist': m3u_playlist_path,
                        'extra_kwargs': playlist_info.track_extra_kwargs
                    }
                    download_args_list.append(download_args)
                
                # Download tracks concurrently (with optional batch throttle)
                results = self._download_tracks_possibly_throttled(playlist_info.tracks, download_args_list, concurrent_downloads, performance_summary_indent=0)
                
                # Process results - only collect rate-limited tracks for retry
                # (Errors are already reported by concurrent download progress monitor)
                for index, (original_index, result, error) in enumerate(results):
                    if error and result == "RATE_LIMITED":
                        actual_track_id_str_for_download = download_args_list[original_index]['track_id']
                        rate_limited_tracks.append({
                            'id': actual_track_id_str_for_download,
                            'extra_kwargs': playlist_info.track_extra_kwargs,
                            'original_index': original_index + 1
                        })
                    elif result == "RATE_LIMITED":
                        actual_track_id_str_for_download = download_args_list[original_index]['track_id']
                        rate_limited_tracks.append({
                            'id': actual_track_id_str_for_download,
                            'extra_kwargs': playlist_info.track_extra_kwargs,
                            'original_index': original_index + 1
                        })

                    # PR #4: record the track's on-disk location in the sync manifest
                    if sync_mode and original_index < len(playlist_info.tracks):
                        clean_id = _get_clean_track_id(playlist_info.tracks[original_index])
                        is_skipped = (result is None and error is None)
                        if isinstance(result, str) and os.path.isfile(result):
                            sync_new_entries[clean_id] = os.path.relpath(result, playlist_path)
                        elif is_skipped and clean_id in old_manifest:
                            sync_new_entries[clean_id] = old_manifest[clean_id]
                        elif is_skipped:
                            sync_new_entries[clean_id] = None
            else:
                # Fallback to sequential downloads
                for index, track_id_or_info in enumerate(playlist_info.tracks, start=1):
                    self.set_indent_number(2)
                    print() # Add spacing between track attempts
                    # Only show "Pass 1" for Spotify (which has retry passes)
                    pass_indicator = " (Pass 1)" if service_name_lower == 'spotify' else ""
                    self.print(f'Track {index}/{number_of_tracks}{pass_indicator}', drop_level=1)
                    
                    # Determine the actual track ID string to use for download_track
                    actual_track_id_str_for_download = track_id_or_info.id if isinstance(track_id_or_info, TrackInfo) else str(track_id_or_info)
                    
                    download_result = self.download_track(
                        actual_track_id_str_for_download,
                        album_location=playlist_path,
                        track_index=index,
                        number_of_tracks=number_of_tracks,
                        indent_level=1,
                        m3u_playlist=m3u_playlist_path,
                        extra_kwargs=playlist_info.track_extra_kwargs
                    )

                    # PR #4: record the track's on-disk location in the sync manifest
                    if sync_mode:
                        clean_id = _get_clean_track_id(track_id_or_info)
                        if isinstance(download_result, str) and download_result not in ("SKIPPED", "RATE_LIMITED") and os.path.isfile(download_result):
                            sync_new_entries[clean_id] = os.path.relpath(download_result, playlist_path)
                        elif download_result == "SKIPPED" and clean_id in old_manifest:
                            sync_new_entries[clean_id] = old_manifest[clean_id]
                        elif download_result == "SKIPPED":
                            sync_new_entries[clean_id] = None  # file exists but path unknown (first sync)

                    # Add pause between downloads for Spotify/YouTube to prevent rate limiting
                    # Only pause if track was actually downloaded (not skipped) and not the last track
                    if self._handle_spotify_rate_limit_pause(download_result, index, number_of_tracks, service_name_override=service_name_lower):
                        pass # Pause handled by helper
                    elif (service_name_lower == 'youtube' and index < number_of_tracks and 
                        download_result is not None and download_result != "RATE_LIMITED" and download_result != "SKIPPED"):
                        pause_seconds = self._get_youtube_pause_seconds()
                        self._sleep_with_countdown(pause_seconds, drop_level=1, with_padding=True)
                    else:
                        self._maybe_batch_throttle_after_track(index, number_of_tracks, drop_level=1)
                    
                    if download_result == "RATE_LIMITED":
                        logging.info(f"Deferring track {actual_track_id_str_for_download} due to rate limit.")
                        rate_limited_tracks.append({
                            'id': actual_track_id_str_for_download, # Store the string ID
                            'extra_kwargs': playlist_info.track_extra_kwargs,
                            'original_index': index
                        })

        # --- Second Pass for Rate-Limited Tracks --- 
        if rate_limited_tracks:
            self.set_indent_number(1)
            print() # Spacing
            if service_name_lower == 'applemusic':
                self.print(f"--- Retrying {len(rate_limited_tracks)} failed tracks ---", drop_level=1)
                self.print("Using sequential downloads for Apple Music retries", drop_level=1)
            else:
                self.print(f"--- Retrying {len(rate_limited_tracks)} rate-limited tracks ---", drop_level=1)
            for i, retry_item in enumerate(rate_limited_tracks):
                self.set_indent_number(2)
                print() # Spacing
                self.print(f'Track {retry_item["original_index"]}/{number_of_tracks} (Retry Pass)', drop_level=1)
                # retry_item['id'] is already a string ID
                self.download_track(
                    retry_item['id'],
                    album_location=playlist_path,
                    track_index=retry_item["original_index"],
                    number_of_tracks=number_of_tracks,
                    indent_level=1,
                    m3u_playlist=m3u_playlist_path, # Pass M3U path again
                    extra_kwargs=retry_item['extra_kwargs'],
                    force_redownload=True
                )
                # Add pause between retry tracks (except for the last one)
                if i < len(rate_limited_tracks) - 1:
                    print()
                    if service_name_lower == 'applemusic':
                        self.print("Pausing 2 seconds before retry...", drop_level=1)
                        time.sleep(2)
                    else:
                        self.print("Pausing 30 seconds to prevent rate limiting...", drop_level=1)
                        time.sleep(30)
                # Note: M3U handling for retried tracks still needs consideration
        else:
            # Only show rate limiting message for Spotify (where it's relevant)
            if service_name_lower == 'spotify':
                print()  # Add blank line before message
                self.print("No tracks were deferred due to rate limiting.")
                print()  # Add blank line after message

        # PR #4: persist the sync manifest (track_id -> relative path)
        if sync_mode:
            try:
                with open(sync_manifest_path, 'w', encoding='utf-8') as _f:
                    json.dump({'tracks': sync_new_entries}, _f, indent=2, ensure_ascii=False)
            except Exception as _e:
                logging.warning(f'Could not save sync manifest: {_e}')

        # --- Final Summary ---
        self.set_indent_number(1)
        
        symbols = self._get_status_symbols()
        self.print(f'=== {symbols["success"]} Playlist completed ===', drop_level=1)
        # Add 2 empty lines after playlist completion for visual separation
        print()
        print()
        if tracks_errored: logging.debug('Permanently failed tracks (non-rate-limit): ' + ', '.join(tracks_errored))
        if self._download_error_count > 0:
            self.print(
                f'{self._download_error_count} track issue(s) logged to error.txt in the playlist folder',
                drop_level=1,
            )
        self._finalize_download_error_log()

    @staticmethod
    def _get_artist_initials_from_name(album_info: AlbumInfo) -> str:
        artist = (album_info.artist or '').strip()
        if not artist:
            return '#'

        # Skip leading "The " for sorting initials (e.g. "The Beatles" -> B)
        initial = artist
        lower = artist.lower()
        if lower.startswith('the '):
            initial = artist[4:].strip()
        elif lower == 'the':
            initial = ''
        if not initial:
            return '#'

        # Unicode fix
        ch = unicodedata.normalize('NFKD', initial[0]).encode('ascii', 'ignore').decode('utf-8')
        if not ch:
            return '#'

        return ch.upper() if ch.isalpha() else '#'

    @staticmethod
    def _compact_path_tag(value: str, max_len: int = 100) -> str:
        """
        Compact very long path tag values while keeping them human-readable.
        Primarily targets long track/album names with "(feat. ...)" suffixes.
        """
        if not value:
            return ''

        compact = str(value)
        # Remove bracketed feat/ft segments: "(feat. ...)" or "[ft ...]"
        compact = re.sub(r'\s*[\(\[]\s*(?:feat|ft)\.?\s+[^)\]]*[\)\]]\s*', ' ', compact, flags=re.IGNORECASE)
        # Remove trailing inline feat/ft segments
        compact = re.sub(r'\s+(?:feat|ft)\.?\s+.*$', '', compact, flags=re.IGNORECASE)
        compact = re.sub(r'\s+', ' ', compact).strip(' .-_')

        if not compact:
            compact = str(value).strip()

        if len(compact) > max_len:
            compact = compact[:max_len].rstrip(' .-_')

        return compact

    def _playlist_album_group_folder(self, track_tags: dict) -> str:
        """
        Build an Artist - Album subfolder name for playlist downloads when group_by_album is on.
        """
        if not isinstance(track_tags, dict):
            return ''
        artist = (
            str(track_tags.get('album_artist') or '').strip()
            or str(track_tags.get('artist') or '').strip()
            or 'Unknown Artist'
        )
        album = str(track_tags.get('album') or '').strip() or 'Unknown Album'
        folder = f'{artist} - {album}'
        folder = re.sub(r'\s+', ' ', folder).strip(' .-_\u2026')
        folder = self._compact_path_tag(folder, max_len=120)
        folder = truncate_utf8_bytes_keep_suffix(folder, 120).rstrip(' .-_\u2026')
        return folder or 'Unknown Album'

    @staticmethod
    def _sanitize_formatted_folder_path(formatted: str) -> str:
        """
        Normalize user album/playlist folder templates for filesystem safety.

        When {quality} is empty, templates like "{album_artist} {quality}/{name}" leave
        "Artist /Album" (trailing space before '/'), which breaks directory creation on Windows.
        """
        if not formatted:
            return ''
        path = str(formatted).replace('\\', '/').strip()
        path = re.sub(r' +/', '/', path)
        path = re.sub(r'/+', '/', path)
        segments = []
        for segment in path.split('/'):
            segment = segment.strip()
            if not segment:
                continue
            # Windows rejects trailing spaces/periods (and Unicode ellipsis) in folder names.
            segment = segment.rstrip(' .-_\u2026')
            if segment:
                segments.append(segment)
        return '/'.join(segments)

    def _resolve_album_format_template(self, use_discography_format: bool = False) -> str:
        formatting = self.global_settings.get('formatting', {})
        if use_discography_format:
            if 'discography_format' in formatting:
                return formatting['discography_format'] or formatting.get('album_format', '{name}')
            return '{name}'
        return formatting.get('album_format', '{name}')

    def _path_is_nested_discography_container(self, path: str) -> bool:
        """True when albums download under an artist/label folder (not the root output path)."""
        if not path:
            return False
        base = (self._platform_base_path() or '').rstrip('/\\')
        nested = path.rstrip('/\\')
        if not base or not nested:
            return False
        return os.path.normpath(nested) != os.path.normpath(base)

    def _reset_discography_album_path_registry(self) -> None:
        """Clear per-discography album folder registry (artist/label downloads)."""
        self._discography_album_path_registry = {}
        self._discography_album_info_cache = {}

    # --- Discography edition grouping / quality priority (issue #116) ---

    _VERSION_DISCRIMINANTS = (
        'club remix', 'radio remix', 'extended mix', 'instrumental',
        'deluxe', 'extended', 'anniversary', 'remaster', 'remastered',
        'expanded', 'bonus', 'remix', 'live', 'acoustic', 'unplugged',
        'karaoke', 'edit', 'version',
    )

    @staticmethod
    def _is_atmos_quality_text(quality_str) -> bool:
        if not quality_str:
            return False
        text = str(quality_str)
        pu = text.upper()
        return (
            'ATMOS' in pu
            or '◗◖' in text
            or 'DOLBY' in pu
            or ('SPATIAL' in pu and 'FLAC' not in pu)
            or 'E-AC-3' in pu
            or 'AC-4' in pu
            or 'MPEG-H' in pu
        )

    @classmethod
    def _is_hires_quality_text(cls, quality_str) -> bool:
        if not quality_str:
            return False
        text = str(quality_str)
        pu = text.upper()
        if cls._is_atmos_quality_text(text):
            # Atmos+Hi-Res badges: treat as Atmos for ranking (lower than stereo Hi-Res)
            if not re.search(r'HI[\s\-_]*RES|🅷|ʜɪ', text, re.I):
                return False
            # Dual-badge catalogs still count as having hi-res capability for non-Atmos stereo pick
        if re.search(r'HI[\s\-_]*RES', pu) or '🅷' in text or 'ʜɪ' in text.lower():
            return True
        # Sample-rate hints (e.g. "96kHz", "24bit/96")
        if re.search(r'(?:2[0-9]|3[0-2])\s*bit', text, re.I) and re.search(r'(?:48\.?0*|88\.?2*|96|176|192)\s*k', text, re.I):
            return True
        if re.search(r'(?:88\.?2*|96|176|192)\s*kHz', text, re.I):
            return True
        return False

    @classmethod
    def _is_atmos_album(cls, album_info: AlbumInfo) -> bool:
        """True when the catalog edition is Atmos-primary (no clear stereo Hi-Res/FLAC signal)."""
        quality = getattr(album_info, 'quality', None) or ''
        if not cls._is_atmos_quality_text(quality):
            return False
        # Dual-tagged stereo+Atmos catalog rows remain downloadable as stereo when Atmos is off
        if cls._is_hires_quality_text(quality):
            return False
        pu = str(quality).upper()
        if 'FLAC' in pu or 'LOSSLESS' in pu or 'ALAC' in pu:
            return False
        return True

    @classmethod
    def _album_quality_rank(cls, album_info: AlbumInfo) -> int:
        """Higher is better: Hi-Res=3, FLAC/Lossless=2, Atmos=1, unknown=2."""
        quality = getattr(album_info, 'quality', None) or ''
        if cls._is_atmos_album(album_info):
            return 1
        if cls._is_hires_quality_text(quality):
            return 3
        if quality:
            return 2
        return 2

    @classmethod
    def _normalize_album_group_key(cls, album_info: AlbumInfo, explicit_mode: str = 'prefer_explicit') -> tuple:
        """
        Group key for duplicate edition detection.
        Different version discriminants (Deluxe, Club Remix, …) stay separate.
        When explicit_mode is 'both', explicit and clean are separate groups.
        """
        name = (getattr(album_info, 'name', None) or '').strip()
        # Strip explicit/clean markers from title for grouping
        base = re.sub(r'[\(\[\{]?\s*(explicit|clean|non[\s\-]?explicit)\s*[\)\]\}]?', '', name, flags=re.I)
        base = base.lower()
        base = unicodedata.normalize('NFKD', base)
        base = ''.join(c for c in base if not unicodedata.combining(c))
        base = re.sub(r'[^\w\s]', ' ', base)
        base = re.sub(r'\s+', ' ', base).strip()

        version = 'standard'
        for token in cls._VERSION_DISCRIMINANTS:
            if re.search(rf'\b{re.escape(token)}\b', name, flags=re.I):
                version = token
                break

        upc = str(getattr(album_info, 'upc', None) or '').strip()
        # UPC is not part of the group key — editions of the same album often differ or
        # one side lacks UPC. Version discriminant already separates remixes/deluxe.

        explicit_part = ''
        if explicit_mode == 'both':
            explicit_part = 'explicit' if getattr(album_info, 'explicit', False) else 'clean'

        return (base, version, explicit_part)

    @classmethod
    def _normalize_album_merge_key(cls, album_info: AlbumInfo, explicit_mode: str = 'prefer_explicit') -> tuple:
        """
        Merge group key: base name with parenthetical/bracket suffixes (version hints
        like '(Radio Remix)' or '[Deluxe]') and explicit markers stripped, so multiple
        editions of the same release collapse into one group for merge_same_name_albums.
        """
        name = (getattr(album_info, 'name', None) or '').strip()
        # Drop parenthetical/bracket content entirely for merge grouping
        name = re.sub(r'[\(\[\{][^\)\]\}]*[\)\]\}]', ' ', name)
        base = re.sub(r'[\s]*(explicit|clean|non[\s\-]?explicit)[\s]*', ' ', name, flags=re.I)
        base = base.lower()
        base = unicodedata.normalize('NFKD', base)
        base = ''.join(c for c in base if not unicodedata.combining(c))
        base = re.sub(r'[^\w\s]', ' ', base)
        base = re.sub(r'\s+', ' ', base).strip()

        explicit_part = ''
        if explicit_mode == 'both':
            explicit_part = 'explicit' if getattr(album_info, 'explicit', False) else 'clean'

        return (base, explicit_part)

    def _fetch_album_info_for_discography(self, album_id: str, extra_kwargs=None):
        """Fetch AlbumInfo, preferring the discography cache."""
        album_id_str = str(album_id)
        cached = self._discography_album_info_cache.get(album_id_str)
        if cached is not None:
            return cached
        try:
            album_info_kwargs = self._filter_kwargs_for_method(
                self.service.get_album_info, extra_kwargs or {}
            )
            album_info = self.service.get_album_info(album_id_str, **album_info_kwargs)
        except Exception as e:
            if isinstance(e, SpotifyConfigError):
                raise
            logging.debug(f"Discography pre-scan: could not get album info for {album_id_str}: {e}")
            return None
        if album_info:
            self._discography_album_info_cache[album_id_str] = album_info
        return album_info

    def _discography_album_release_year(self, album_id) -> int:
        """Release year of a discography album from the pre-scan cache (0 when unknown)."""
        info = self._discography_album_info_cache.get(str(album_id))
        return int(getattr(info, 'release_year', 0) or 0)

    def _track_isrc_fallback(self, track_id, extra_kwargs=None):
        """Guarded service track-info request used when ISRC is not embedded in cached data."""
        try:
            quality_tier = QualityEnum[self.global_settings['general']['download_quality'].upper()]
            codec_options = CodecOptions(
                spatial_codecs=self.global_settings['codecs']['spatial_codecs'],
                proprietary_codecs=self.global_settings['codecs']['proprietary_codecs'],
            )
            track_info_kwargs = self._filter_kwargs_for_method(self.service.get_track_info, extra_kwargs or {})
            info = self.service.get_track_info(track_id, quality_tier, codec_options, **track_info_kwargs)
            if info and getattr(info, 'tags', None):
                return info.tags.isrc
        except Exception:
            pass
        return None

    def _track_isrc_from_album(self, album_info, track_id):
        """Best-effort ISRC lookup for a track of an already-fetched album.

        Reads ISRC from embedded raw track data when the module provides it
        (e.g. Qobuz/Beatport expose it through track_extra_kwargs['data']);
        falls back to a guarded service track-info request.
        """
        raw = getattr(album_info, 'track_extra_kwargs', None) or {}
        if isinstance(raw, dict):
            data_map = raw.get('data') if isinstance(raw.get('data'), dict) else raw
            key = str(track_id) if not isinstance(track_id, str) else track_id
            entry = data_map.get(key)
            if isinstance(entry, dict) and entry.get('isrc'):
                return entry['isrc']
        if hasattr(track_id, 'tags') and getattr(track_id, 'tags', None):
            isrc = getattr(track_id.tags, 'isrc', None)
            if isrc:
                return isrc
        return self._track_isrc_fallback(track_id, getattr(album_info, 'track_extra_kwargs', None))

    def _track_isrc(self, track_id, extra_kwargs=None):
        """Best-effort ISRC lookup for a standalone track, with a guarded service fallback."""
        if hasattr(track_id, 'tags') and getattr(track_id, 'tags', None):
            isrc = getattr(track_id.tags, 'isrc', None)
            if isrc:
                return isrc
        if isinstance(extra_kwargs, dict):
            data_map = extra_kwargs.get('data') if isinstance(extra_kwargs.get('data'), dict) else extra_kwargs
            key = str(track_id) if not isinstance(track_id, str) else track_id
            entry = data_map.get(key)
            if isinstance(entry, dict) and entry.get('isrc'):
                return entry['isrc']
        return self._track_isrc_fallback(track_id, extra_kwargs)

    def _service_display_name(self) -> str:
        """Human-readable service name for provenance tags (e.g. 'Qobuz', 'Spotify')."""
        try:
            return self.module_settings[self.service_name].service_name
        except Exception:
            return self.service_name or ''

    def print_download_summary(self):
        """PR #2: print an end-of-run summary of counts and failed albums."""
        minutes = int(self.total_download_time // 60)
        seconds = self.total_download_time % 60
        if self.total_download_time > 0:
            time_str = f"{minutes}m {seconds:.1f}s"
        else:
            time_str = f"{seconds:.1f}s"
        print()
        print("=== TOTAL COUNTS ===")
        print(f"=== Download time: {time_str}")
        print(f'=== {self.track_download_count} tracks downloaded ===')
        print(f'=== {self.track_skipped_count} tracks skipped ===')
        print()

        if (self.track_not_streamable_count > 0) or (self.track_download_failed_count > 0) or (len(self.albums_with_failed_tracks) > 0):
            albums_set = set(self.albums_with_failed_tracks)
            print("=== ERRORS ===")
            if self.track_not_streamable_count > 0:
                print(f'=== {self.track_not_streamable_count} tracks not streamable ===')
            if (self.track_download_failed_count > 0) or albums_set:
                print(f'=== {self.track_download_failed_count} tracks failed on {len(albums_set)} albums ===')
                for album in albums_set:
                    album_url = platform_album_url(getattr(self, 'service_name', None), album)
                    print(f'   {album_url if album_url else album}')
            print()
        else:
            print("=== NO ERRORS ===")
            print()

    def _select_discography_albums(self, album_items, extra_kwargs=None) -> list:
        """
        Pre-scan artist/label albums: filter Atmos/explicit, optionally pick highest-quality
        edition per group. Returns ordered list of album ID strings to download.
        """
        artist_settings = self.global_settings.get('artist_downloading') or {}
        codecs_settings = self.global_settings.get('codecs') or {}
        download_quality = str(
            self.global_settings.get('general', {}).get('download_quality', 'hifi') or 'hifi'
        ).lower()
        # "Include Dolby Atmos" only pulls Atmos-only editions when the user is
        # actually requesting the Atmos stream tier. At lossless/lossy tiers these
        # rows have no stereo lossless master and would silently fall back to AAC,
        # so they're always skipped unless Atmos itself is requested.
        include_atmos = download_quality == 'atmos' and bool(codecs_settings.get('include_dolby_atmos', False))
        prefer_highest = bool(artist_settings.get('prefer_highest_quality_edition', True))
        merge_enabled = self._merge_same_name_albums_enabled()
        explicit_mode = str(artist_settings.get('explicit_content', 'prefer_explicit') or 'prefer_explicit').lower()
        if explicit_mode not in ('prefer_explicit', 'non_explicit_only', 'both'):
            explicit_mode = 'prefer_explicit'

        # Normalize album items → list of IDs
        album_ids = []
        for album_item in album_items or []:
            if isinstance(album_item, (str, int)):
                album_ids.append(str(album_item))
            elif isinstance(album_item, dict) and album_item.get('id') is not None:
                album_ids.append(str(album_item['id']))
            elif hasattr(album_item, 'id') and getattr(album_item, 'id', None) is not None:
                album_ids.append(str(album_item.id))
            else:
                self.print(f"Skipping unrecognized album item in discography: {album_item}")

        if not album_ids:
            return []

        # Always apply Atmos skip + explicit filters; quality ranking when prefer_highest
        self.print('Scanning discography editions for quality / Atmos / explicit preferences...')

        entries = []  # {id, info, rank, atmos, explicit, group_key, name}
        for album_id in album_ids:
            info = self._fetch_album_info_for_discography(album_id, extra_kwargs)
            if not info:
                # Keep unknown albums when we cannot classify (avoid silent drops)
                entries.append({
                    'id': album_id,
                    'info': None,
                    'rank': 2,
                    'atmos': False,
                    'explicit': False,
                    'group_key': (f'__unknown_{album_id}', 'standard', ''),
                    'merge_key': (f'__unknown_{album_id}', ''),
                    'name': album_id,
                })
                continue
            is_atmos = self._is_atmos_album(info)
            if is_atmos and not include_atmos:
                # Atmos-only skip: if quality text is atmos (possibly dual-tagged), skip when Atmos off
                reason = 'Include Dolby Atmos is off' if download_quality == 'atmos' else 'Dolby Atmos quality not selected'
                self.print(
                    f'Skipping Atmos edition ({reason}): '
                    f'{info.name or album_id} ({album_id})',
                    drop_level=1,
                )
                continue
            entries.append({
                'id': album_id,
                'info': info,
                'rank': self._album_quality_rank(info),
                'atmos': is_atmos,
                'explicit': bool(getattr(info, 'explicit', False)),
                'group_key': self._normalize_album_group_key(info, explicit_mode),
                'merge_key': self._normalize_album_merge_key(info, explicit_mode),
                'name': info.name or album_id,
            })

        if not prefer_highest:
            # Still honor explicit-only filters without quality dedup
            selected = []
            for e in entries:
                if explicit_mode == 'non_explicit_only' and e['explicit']:
                    self.print(
                        f'Skipping explicit edition (non_explicit_only): {e["name"]} ({e["id"]})',
                        drop_level=1,
                    )
                    continue
                selected.append(e['id'])
            return selected

        # Group by key (merge key when merge_same_name_albums is enabled, so Club
        # Remix / Radio Remix / Deluxe editions of the same release collapse together).
        group_attr = 'merge_key' if merge_enabled else 'group_key'
        groups = {}
        for e in entries:
            groups.setdefault(e[group_attr], []).append(e)

        selected_ids = []
        for group_key, members in groups.items():
            # Explicit filtering within group
            if explicit_mode == 'non_explicit_only':
                clean = [m for m in members if not m['explicit']]
                if not clean:
                    for m in members:
                        self.print(
                            f'Skipping explicit-only album (non_explicit_only): {m["name"]} ({m["id"]})',
                            drop_level=1,
                        )
                    continue
                members = clean
            elif explicit_mode == 'prefer_explicit':
                explicit_members = [m for m in members if m['explicit']]
                clean_members = [m for m in members if not m['explicit']]
                if explicit_members and clean_members:
                    for m in clean_members:
                        self.print(
                            f'Skipping clean edition (prefer_explicit): {m["name"]} ({m["id"]})',
                            drop_level=1,
                        )
                    members = explicit_members
                elif explicit_members:
                    members = explicit_members
                else:
                    members = clean_members
            # 'both': group_key already separates explicit/clean

            if not members:
                continue

            best_rank = max(m['rank'] for m in members)
            if merge_enabled:
                # Merge every edition at the best rank into one folder; the track
                # conflict resolver dedups/renames files at download time.
                best_names = [m['name'] for m in members if m['rank'] == best_rank]
                for m in members:
                    if m['rank'] < best_rank:
                        preview = ', '.join(best_names[:2]) or '? '
                        self.print(
                            f'Preferring {self._rank_label(best_rank)} edition(s) '
                            f'({preview}) over {self._rank_label(m["rank"])} "{m["name"]}"',
                            drop_level=1,
                        )
                selected_ids.extend(m['id'] for m in members if m['rank'] == best_rank)
                continue

            # Prefer non-Atmos when ranks equal and Atmos is optional lowest priority
            # Rank: Hi-Res=3 > FLAC=2 > Atmos=1
            best = max(members, key=lambda m: (m['rank'], 0 if m['atmos'] else 1))
            for m in members:
                if m['id'] == best['id']:
                    continue
                reason = (
                    f'Preferring {self._rank_label(best["rank"])} edition '
                    f'"{best["name"]}" over {self._rank_label(m["rank"])} "{m["name"]}"'
                )
                self.print(reason, drop_level=1)
            selected_ids.append(best['id'])

        return selected_ids

    @staticmethod
    def _rank_label(rank: int) -> str:
        return {3: 'Hi-Res', 2: 'FLAC', 1: 'Atmos'}.get(rank, 'unknown')

    def _disambiguate_discography_album_path(
        self,
        album_path: str,
        album_path_formatted_name: str,
        base_path: str,
        album_id: str,
        album_info: AlbumInfo,
        quality_source: str = '',
    ) -> str:
        """Use a distinct folder when multiple catalog albums share the same formatted name."""
        registry = self._discography_album_path_registry
        norm_key = os.path.normpath(album_path.rstrip('/\\'))
        album_id_str = str(album_id)

        if self._merge_same_name_albums_enabled():
            # Merge same-name editions into one folder; per-track conflicts are
            # resolved by duration at download time.
            registry[norm_key] = album_id_str
            return album_path

        claimed_id = registry.get(norm_key)
        path_available = claimed_id in (None, album_id_str)

        if path_available:
            registry[norm_key] = album_id_str
            return album_path

        suffixes = []
        # Avoid double-appending quality when the template already includes {quality}
        # (e.g. "ALBUM [FLAC]" → "ALBUM [FLAC] [FLAC]"). Prefer version / catalog / ID.
        formatted_upper = (album_path_formatted_name or '').upper()
        quality_already_in_name = bool(
            re.search(r'\[?\s*(FLAC|HI[\s\-_]*RES|ATMOS|OPUS|AAC|MP3|LOSSLESS)\s*\]?', formatted_upper)
            or '🅷' in (album_path_formatted_name or '')
            or '◗◖' in (album_path_formatted_name or '')
        )
        if not quality_already_in_name:
            quality_for_suffix = quality_source or (album_info.quality if album_info else '')
            if quality_for_suffix:
                quality_suffix = self._album_quality_folder_suffix(quality_for_suffix)
                if quality_suffix:
                    suffixes.append(quality_suffix)
        album_name = (album_info.name if album_info else '') or ''
        for hint in (
            'Club Remix', 'Radio Remix', 'Deluxe', 'Extended', 'Anniversary',
            'Remaster', 'Expanded', 'Bonus', 'Remix', 'Live', 'Acoustic',
        ):
            if re.search(rf'\b{re.escape(hint)}\b', album_name, flags=re.IGNORECASE):
                suffixes.append(hint)
                break
        if album_info and album_info.catalog_number:
            suffixes.append(str(album_info.catalog_number))
        suffixes.append(album_id_str)

        for suffix in suffixes:
            # sanitise only the suffix text — keep the separating space (sanitise_name strips it)
            extra = ' [' + sanitise_name(str(suffix)) + ']'
            candidate_name = (album_path_formatted_name + extra).strip()
            candidate_raw = os.path.join(base_path, candidate_name)
            candidate = fix_byte_limit(candidate_raw) + '/'
            candidate_key = os.path.normpath(candidate.rstrip('/\\'))
            if candidate_key == norm_key:
                continue
            claimed = registry.get(candidate_key)
            if claimed not in (None, album_id_str):
                continue
            registry[candidate_key] = album_id_str
            folder_name = os.path.basename(candidate.rstrip('/\\'))
            self.print(
                f'⚠ Multiple album editions share the same name — saving to: {folder_name}',
                drop_level=1,
            )
            return candidate

        registry[norm_key] = album_id_str
        return album_path

    def _resolve_album_quality_source(self, album_info: AlbumInfo, extra_kwargs=None) -> str:
        """
        Quality string for folder naming — reflects the *downloaded/requested* stream tier,
        not the catalog/search badge (issue #116).

        Caps catalog capability by general.download_quality:
        - user chose lossless → label FLAC even if catalog is Hi-Res
        - user chose hifi + album is Hi-Res → HI-RES
        - Atmos stream request → ATMOS
        """
        download_quality = str(
            self.global_settings.get('general', {}).get('download_quality', 'hifi') or 'hifi'
        ).lower()
        catalog = ''
        if isinstance(extra_kwargs, dict):
            catalog = str(
                extra_kwargs.get('catalog_quality')
                or extra_kwargs.get('display_quality')
                or ''
            ).strip()
        if not catalog and album_info and album_info.quality:
            catalog = str(album_info.quality)

        if download_quality == 'atmos':
            return 'ATMOS'

        album_is_hires = self._is_hires_quality_text(catalog) if catalog else False

        # Apple Music has no stereo lossless master for Atmos-only or lossy-only
        # catalog rows, so requesting lossless/hifi actually falls back to AAC.
        apple_lossy_only = False
        if album_info and str(getattr(self, 'service_name', '') or '').lower() in ('applemusic', 'apple music'):
            album_q = str(getattr(album_info, 'quality', '') or '').strip()
            apple_lossy_only = self._is_atmos_album(album_info) or not album_q

        if download_quality in ('high', 'medium', 'low', 'minimum'):
            # Lossy tiers — use a simple label from the setting
            return download_quality.upper() if download_quality != 'minimum' else 'LOW'

        if download_quality == 'lossless':
            if apple_lossy_only:
                return 'AAC'
            # Requested CD lossless even if catalog is Hi-Res
            return 'FLAC'

        # hifi (or unknown): use best the album can provide under this request.
        # "Include Dolby Atmos" only controls which discography edition is picked,
        # not the requested stream tier, so an Atmos-tagged catalog row must still
        # resolve to its stereo/lossless label when the user did not request Atmos.
        if apple_lossy_only:
            return 'AAC'
        if album_is_hires:
            return 'HI-RES'
        if catalog:
            # Prefer derived path label parts from catalog but without upgrading past request
            if self._is_atmos_quality_text(catalog) and not album_is_hires:
                return 'FLAC'  # stereo fallback label when not treating as atmos edition
            return catalog
        return 'FLAC'

    def _create_album_location(
        self,
        path: str,
        album_id: str,
        album_info: AlbumInfo,
        use_discography_format: bool = False,
        extra_kwargs=None,
    ) -> str:
        # Clean up album tags and add special explicit and additional formats
        album_tags = {
            k: (v if k in ('album_artist', 'tracks') else sanitise_name(v))
            for k, v in asdict(album_info).items()
        }
        album_tags['id'] = str(album_id)
        file_sep = resolve_filename_separator(self.global_settings.get('formatting'))
        quality_source = self._resolve_album_quality_source(album_info, extra_kwargs)
        quality_label = self._quality_path_label(quality_source)
        album_tags['quality'] = f'[{quality_label}]' if quality_label else ''
        album_tags['explicit'] = ' 🅴' if album_info.explicit else ''
        album_tags['artist_initials'] = self._get_artist_initials_from_name(album_info)
        album_tags['name'] = self._compact_path_tag(album_tags.get('name', ''))
        
        # Add additional formatting tags if they exist
        aa_formatted = format_album_artist_tag(
            album_info.album_artist or album_info.artist,
            file_sep,
        )
        if aa_formatted:
            album_tags['album_artist'] = sanitise_name(aa_formatted)
        else:
            album_tags['album_artist'] = album_tags['artist']
        album_tags['label'] = sanitise_name(album_info.label) if album_info.label else ''
        album_tags['catalog_number'] = sanitise_name(album_info.catalog_number) if album_info.catalog_number else ''
        album_tags['platform'] = self._platform_folder_name()

        album_format_template = self._resolve_album_format_template(use_discography_format)
        album_format_setting = 'Discography folder format' if use_discography_format else 'Album folder format'
        album_path_formatted_name = self._sanitize_formatted_folder_path(
            _format_path_template(album_format_template, album_tags, album_format_setting)
        )
        album_path_raw = os.path.join(path, album_path_formatted_name)
        # fix path byte limit
        album_path = fix_byte_limit(album_path_raw)
        if (
            os.path.normpath(album_path) != os.path.normpath(album_path_raw)
            and self.global_settings.get('advanced', {}).get('debug_mode', False)
        ):
            self.print('⚠ Path too long, album folder name was truncated for filesystem safety.')
        album_path += '/'

        album_path = self._disambiguate_discography_album_path(
            album_path,
            album_path_formatted_name,
            path,
            album_id,
            album_info,
            quality_source=quality_source,
        )
        os.makedirs(album_path, exist_ok=True)

        return album_path

    def _compute_disc_track_totals(self, tracks: list) -> dict:
        """Count tracks per disc when the album track list includes disc metadata."""
        totals = {}
        for item in tracks:
            tags = getattr(item, 'tags', None)
            disc = getattr(tags, 'disc_number', None) if tags else None
            if disc:
                totals[disc] = totals.get(disc, 0) + 1
        return totals if len(totals) > 1 else {}

    def _apply_album_context_to_track(self, track_info: TrackInfo, extra_kwargs: dict) -> None:
        """Keep album artist consistent across every track in an album download."""
        if not track_info or not getattr(track_info, 'tags', None):
            return
        album_artist = (extra_kwargs or {}).get('album_artist')
        if not album_artist:
            return
        meta_sep = self.global_settings['formatting'].get('metadata_separator', ', ')
        track_info.tags.album_artist = format_album_artist_tag(album_artist, meta_sep)

    def _apply_track_index_to_tags(self, track_info: TrackInfo, track_index: int, number_of_tracks: int) -> None:
        """Map download index to tags. Playlists/albums can opt into sequential numbering via settings."""
        if not track_index:
            return
        is_playlist_download = (
            hasattr(self, 'download_mode') and self.download_mode is DownloadTypeEnum.playlist
        )
        use_playlist_position = self.global_settings['formatting'].get('use_playlist_position', False)
        use_album_position = self.global_settings['formatting'].get('use_album_position', False)

        if is_playlist_download:
            track_info.tags.playlist_position = track_index
            if track_info.tags.extra_tags is None:
                track_info.tags.extra_tags = {}
            if number_of_tracks:
                # Mutagen Vorbis/FLAC comment fields are string-based; storing ints can break tagger.save()
                track_info.tags.extra_tags['_playlist_total_tracks'] = str(number_of_tracks)
            if use_playlist_position:
                track_info.tags.track_number = track_index
                if number_of_tracks:
                    track_info.tags.total_tracks = number_of_tracks
            return

        if use_album_position:
            track_info.tags.track_number = track_index
            if number_of_tracks:
                track_info.tags.total_tracks = number_of_tracks
            return

        # Preserve platform-provided per-disc track numbers for album downloads.
        if not track_info.tags.track_number:
            track_info.tags.track_number = track_index

        disc_totals = getattr(self, '_current_disc_track_totals', None) or {}
        disc_number = track_info.tags.disc_number
        if disc_number and disc_number in disc_totals:
            track_info.tags.total_tracks = disc_totals[disc_number]
        elif not track_info.tags.total_tracks and number_of_tracks:
            track_info.tags.total_tracks = number_of_tracks

    def _create_track_location(self, album_location: str, track_info: TrackInfo, override_codec=None, extra_kwargs=None) -> str:
        """Create the full file path for a track. Use override_codec (e.g. from download_info.different_codec) for the file extension when the downloaded file is in a different container."""
        # Clean up track tags and add special formats
        # Filter asdict to only include top-level strings for basic formatting, then explicitly handle complex fields
        raw_tags = asdict(track_info)
        track_tags = {k: sanitise_name(v) for k, v in raw_tags.items() if isinstance(v, (str, int, float, bool))}
        track_tags['explicit'] = ' 🅴' if track_info.explicit else ''
        track_tags['platform'] = self._platform_folder_name()
        
        # Add commonly used format variables
        file_sep = resolve_filename_separator(self.global_settings.get('formatting'))
        track_tags['artist'] = file_sep.join([sanitise_name(artist) for artist in track_info.artists]) if track_info.artists else ''
        # Ensure album_artist is a string and falls back to joined track artist if missing
        if track_info.tags.album_artist:
            track_tags['album_artist'] = sanitise_name(
                format_album_artist_tag(track_info.tags.album_artist, file_sep)
            )
        else:
            track_tags['album_artist'] = track_tags['artist']
        
        # Add commonly used tag fields from track_info.tags
        track_tags['isrc'] = sanitise_name(track_info.tags.isrc) if track_info.tags.isrc else ''
        track_tags['upc'] = sanitise_name(track_info.tags.upc) if track_info.tags.upc else ''
        track_tags['composer'] = sanitise_name(track_info.tags.composer) if track_info.tags.composer else ''
        track_tags['label'] = sanitise_name(track_info.tags.label) if track_info.tags.label else ''
        track_tags['catalog_number'] = sanitise_name(track_info.tags.catalog_number) if track_info.tags.catalog_number else ''
        track_tags['release_date'] = track_info.tags.release_date if track_info.tags.release_date else ''
        # Align formatting {release_year} with canonical release_date metadata when present.
        # This avoids folder names showing a reissue year while embedded tags show original date.
        if track_info.tags.release_date:
            match = re.match(r'^\s*(\d{4})', str(track_info.tags.release_date))
            if match:
                track_tags['release_year'] = match.group(1)
        track_tags['genres'] = file_sep.join(map(str, track_info.tags.genres)) if track_info.tags.genres else ''
        
        # Add all documented format variables from GUI with default values
        track_tags['track_number'] = str(track_info.tags.track_number) if track_info.tags.track_number else ''
        track_tags['total_tracks'] = str(track_info.tags.total_tracks) if track_info.tags.total_tracks else ''
        playlist_pos = track_info.tags.playlist_position
        playlist_pos_str = str(playlist_pos) if playlist_pos else ''
        if playlist_pos and self.global_settings['formatting']['enable_zfill']:
            playlist_total = (track_info.tags.extra_tags or {}).get('_playlist_total_tracks')
            playlist_pos_str = zfill_number(playlist_pos, playlist_total)
        track_tags['playlist_position'] = playlist_pos_str
        track_tags['disc_number'] = str(track_info.tags.disc_number) if track_info.tags.disc_number else ''
        track_tags['total_discs'] = str(track_info.tags.total_discs) if track_info.tags.total_discs else ''
        track_tags['quality'] = track_info.codec.name if track_info.codec else ''
        # Podcasts/episodes often omit track artists; fall back to show (album_artist/album) for folder sorting.
        artist_for_initials = (
            track_tags['artist']
            or track_tags['album_artist']
            or track_tags.get('album', '')
        )
        track_tags['artist_initials'] = self._get_artist_initials_from_name(
            AlbumInfo(name='', artist=artist_for_initials, tracks=[], release_year=0)
        )
        track_tags['name'] = self._compact_path_tag(track_tags.get('name', ''))

        # Add aliases for GUI format compatibility (required by default format strings)
        track_tags['track_name'] = track_tags.get('name', track_info.name if track_info.name else '')
        track_tags['track_artist'] = track_tags.get('artist', '')
        
        # Handle track/disc number formatting with zero-fill if enabled
        if self.global_settings['formatting']['enable_zfill']:
            if track_info.tags.track_number:
                track_tags['track_number'] = zfill_number(
                    track_info.tags.track_number, track_info.tags.total_tracks
                )
            if track_info.tags.disc_number:
                track_tags['disc_number'] = zfill_number(
                    track_info.tags.disc_number, track_info.tags.total_discs
                )
            if track_info.tags.total_tracks:
                track_tags['total_tracks'] = zfill_number(
                    track_info.tags.total_tracks, track_info.tags.total_tracks
                )
            if track_info.tags.total_discs:
                track_tags['total_discs'] = zfill_number(
                    track_info.tags.total_discs, track_info.tags.total_discs
                )
        
        # Get the appropriate format string
        # Better detection for single track downloads
        is_single_track_download = (
            album_location == self.path or  # Original condition (CLI and proper single tracks)
            album_location == self._platform_base_path() or  # Single track under a per-platform folder
            (hasattr(self, 'download_mode') and self.download_mode is DownloadTypeEnum.track)  # Track download mode
        )
        
        if is_single_track_download:
            format_string = self.global_settings['formatting']['single_full_path_format']
            format_setting_name = 'Single track filename'
            # For single tracks, {quality} should mirror the album folder style
            # (e.g. "[🅷 HI-RES]" / "[◗◖ ATMOS]"). Derive the label from the resolved
            # track_info so it is deterministic across downloads; only fall back to the
            # transient search badge when track_info can't tell us (it isn't always set
            # on re-downloads, which previously caused "[🅷 HI-RES]" -> "[FLAC]" drift).
            catalog_quality = ''
            if isinstance(extra_kwargs, dict):
                catalog_quality = extra_kwargs.get('catalog_quality') or extra_kwargs.get('display_quality') or ''
            quality_source = self._derive_track_quality_label(track_info) or catalog_quality
            quality_label = self._quality_path_label(quality_source)
            track_tags['quality'] = f'[{quality_label}]' if quality_label else ''
        else:  # Track in album/playlist
            playlist_format = (self.global_settings.get('formatting', {}).get('playlist_track_filename_format') or '').strip()
            is_playlist_download = (
                hasattr(self, 'download_mode') and self.download_mode is DownloadTypeEnum.playlist
            )
            if is_playlist_download and playlist_format:
                format_string = playlist_format
                format_setting_name = 'Playlist track filename'
            else:
                format_string = self.global_settings['formatting']['track_filename_format']
                format_setting_name = 'Track filename'

        # Keep both artist and title visible for very long single-track paths.
        if is_single_track_download and '{artist}' in format_string and '{name}' in format_string:
            min_artist_bytes = 24
            min_name_bytes = 24
            max_artist_bytes = 88
            max_name_bytes = 96

            track_tags['artist'] = truncate_utf8_bytes(track_tags.get('artist', ''), max_artist_bytes).rstrip(' .-_')
            track_tags['name'] = truncate_utf8_bytes(track_tags.get('name', ''), max_name_bytes).rstrip(' .-_')
            if not track_tags['artist']:
                track_tags['artist'] = 'Unknown Artist'
            if not track_tags['name']:
                track_tags['name'] = 'Unknown Title'

            # Iteratively rebalance by shrinking the longer field until key path components fit.
            for _ in range(512):
                candidate_rel = _format_path_template(format_string, track_tags, format_setting_name).replace('\\', '/')
                candidate_dir, candidate_name = os.path.split(candidate_rel)

                dir_segments_ok = all(
                    len(segment.encode('utf-8')) <= 120
                    for segment in candidate_dir.split('/')
                    if segment
                )
                filename_component_ok = len(candidate_name.encode('utf-8')) <= 150
                projected_total_ok = len(os.path.abspath(os.path.join(album_location, candidate_rel + '.flac'))) <= 220

                if dir_segments_ok and filename_component_ok and projected_total_ok:
                    break

                artist_bytes = len(track_tags['artist'].encode('utf-8'))
                name_bytes = len(track_tags['name'].encode('utf-8'))
                can_shrink_artist = artist_bytes > min_artist_bytes
                can_shrink_name = name_bytes > min_name_bytes

                if not can_shrink_artist and not can_shrink_name:
                    break

                if can_shrink_artist and (not can_shrink_name or artist_bytes >= name_bytes):
                    track_tags['artist'] = truncate_utf8_bytes(track_tags['artist'], artist_bytes - 1).rstrip(' .-_')
                    if not track_tags['artist']:
                        track_tags['artist'] = 'Unknown Artist'
                else:
                    track_tags['name'] = truncate_utf8_bytes(track_tags['name'], name_bytes - 1).rstrip(' .-_')
                    if not track_tags['name']:
                        track_tags['name'] = 'Unknown Title'

            # Keep aliases in sync after balancing.
            track_tags['track_name'] = track_tags.get('name', '')
            track_tags['track_artist'] = track_tags.get('artist', '')
        
        # Format the filename
        track_filename = _format_path_template(format_string, track_tags, format_setting_name)

        # Playlist option: nest tracks under Artist - Album inside the playlist folder.
        is_playlist_download = (
            hasattr(self, 'download_mode') and self.download_mode is DownloadTypeEnum.playlist
        )
        if (
            is_playlist_download
            and not is_single_track_download
            and self.global_settings.get('playlist', {}).get('group_by_album', False)
        ):
            album_subfolder = self._playlist_album_group_folder(track_tags)
            if album_subfolder:
                track_filename = f'{album_subfolder}/{track_filename}'

        # For nested folder segments (single-track templates or playlist album groups),
        # truncate each directory segment to stay within Windows component limits.
        if '/' in track_filename or '\\' in track_filename:
            track_filename = track_filename.replace('\\', '/')
            rel_dir, rel_name = os.path.split(track_filename)
            if rel_dir:
                dir_was_truncated = False
                safe_segments = []
                for segment in rel_dir.split('/'):
                    if not segment:
                        continue
                    # Avoid early hard-cut here; preserve suffix tokens (e.g. -TI-FLAC) first.
                    compact_segment = self._compact_path_tag(segment, max_len=400)
                    # Keep each folder component comfortably below Windows per-component limits.
                    compact_segment = truncate_utf8_bytes_keep_suffix(compact_segment, 120).rstrip(' .-_')
                    if not compact_segment:
                        compact_segment = 'untitled'
                    if compact_segment != segment:
                        dir_was_truncated = True
                    safe_segments.append(compact_segment)

                safe_dir = '/'.join(safe_segments)
                track_filename = f'{safe_dir}/{rel_name}' if rel_name else safe_dir

                if dir_was_truncated and self.global_settings.get('advanced', {}).get('debug_mode', False):
                    self.print('⚠ Path too long, folder name was truncated for filesystem safety.')
        
        # Add file extension based on codec (or override when e.g. Tidal remuxes Atmos to M4A)
        # AC4/EAC3 (Dolby Atmos): use .m4a so output is always M4A (MPEG-4 audio) per Tidal convention.
        # MHM1 (Sony 360RA): .mp4, MHA1 (360RA): .m4a.
        codec_for_ext = override_codec if override_codec is not None else track_info.codec
        extension = CODEC_EXTENSIONS.get(codec_for_ext, DEFAULT_TRACK_EXTENSION)
        track_filename += extension
        
        # Combine with album location
        track_location_raw = os.path.join(album_location, track_filename)
        
        # Fix byte limit
        track_location = fix_byte_limit(track_location_raw)
        if (
            os.path.normpath(track_location) != os.path.normpath(track_location_raw)
            and self.global_settings.get('advanced', {}).get('debug_mode', False)
        ):
            self.print('⚠ Path too long, track filename was truncated for filesystem safety.')
        
        return track_location

    def _download_album_files(self, album_path: str, album_info: AlbumInfo):
        if album_info.cover_url and self.global_settings['covers']['save_external']:
            download_file(album_info.cover_url, f'{album_path}cover.{album_info.cover_type.name}', artwork_settings=self._get_artwork_settings(is_external=True))

        if album_info.animated_cover_url and self.global_settings['covers']['save_animated_cover']:
            self.print('Downloading animated album cover')
            download_file(album_info.animated_cover_url, album_path + 'cover.mp4', enable_progress_bar=self.global_settings['general'].get('progress_bar', True))

        if album_info.description:
            with open(album_path + 'description.txt', 'w', encoding='utf-8') as f:
                f.write(album_info.description)  # Also add support for this with singles maybe?

    def download_album(self, album_id, artist_name='', path=None, indent_level=1, extra_kwargs=None, artist_album_index=None, artist_album_count=None):
        # Set indent
        self.set_indent_number(indent_level)
        d_print = self.oprinter.oprint
        symbols = self._get_status_symbols()

        if not self._ensure_can_download_or_abort('album', album_id, 'Album'):
            return []

        # Get album info - use indent level 1 to match album details
        self.set_indent_number(1)
        self.print(f'Fetching data. Please wait...')
        try:
            album_id_str = str(album_id)
            album_info = self._discography_album_info_cache.get(album_id_str)
            if album_info is None:
                album_info_kwargs = self._filter_kwargs_for_method(self.service.get_album_info, extra_kwargs)
                album_info: AlbumInfo = self.service.get_album_info(album_id, **album_info_kwargs)
                if album_info:
                    self._discography_album_info_cache[album_id_str] = album_info
        except Exception as e:
            if isinstance(e, SpotifyConfigError):
                raise
            if self._is_auth_or_credentials_error(e):
                self._print_info_error_and_fail('album', album_id, e, 'Album', drop_level=1)
            else:
                normalized_msg = self._normalize_service_error_message(e)
                self.print(f'Could not get album info for {album_id}: {simplify_error_message(normalized_msg)}', drop_level=1)
                symbols = self._get_status_symbols()
                self.print(f'=== {symbols["error"]} Album failed ===', drop_level=1)
                # PR #2: remember the album so the final summary can link to it
                self.albums_with_failed_tracks.append(str(album_id))
            return []

        if not album_info:
            logging.warning(f"Could not retrieve album info for {album_id} from {self.service_name}. Skipping album.")
            return []

        # PR #2: optional album-artist filter (artist downloads pass the artist name so
        # albums where the artist is only a performer/credited guest are skipped)
        album_artist_to_filter = (extra_kwargs or {}).pop('album_artist_to_filter', None)
        if album_artist_to_filter:
            album_artists = album_info.album_artist
            if not isinstance(album_artists, list):
                album_artists = [album_artists] if album_artists else []
            if album_artists and album_artist_to_filter.lower() not in [a.lower() for a in album_artists if a]:
                self.print(f'Album {album_info.id} does not have {album_artist_to_filter} as an album artist', drop_level=1)
                return []

        number_of_tracks = len(album_info.tracks)
        self._current_disc_track_totals = self._compute_disc_track_totals(album_info.tracks)

        path = self._platform_base_path() if not path else path
        use_discography_format = self._path_is_nested_discography_container(path)

        # Collaboration albums during discography downloads (issue #116): when enabled,
        # albums whose album artist differs from the discography artist are placed under
        # a folder named after the album's actual artist instead of the discography artist.
        # This changes the parent path (not a tag), so it works for any format template.
        if (
            use_discography_format
            and self.global_settings.get('formatting', {}).get('use_album_artist_for_discography', False)
            and getattr(album_info, 'artist', None)
        ):
            discography_artist_folder = os.path.basename(path.rstrip('/\\'))
            album_artist_folder = sanitise_name(str(album_info.artist))
            if album_artist_folder.lower() != discography_artist_folder.lower():
                new_base = os.path.dirname(path.rstrip('/\\'))
                redirected = os.path.join(new_base, album_artist_folder) + '/'
                if os.path.normpath(redirected.rstrip('/\\')) != os.path.normpath(path.rstrip('/\\')):
                    path = redirected
                    os.makedirs(path, exist_ok=True)

        if number_of_tracks > 1 or self.global_settings['formatting']['force_album_format']:
            # Creates the album_location folders
            album_path = self._create_album_location(
                path, album_id, album_info,
                use_discography_format=use_discography_format,
                extra_kwargs=extra_kwargs,
            )

            self._init_download_error_log(album_path, 'album', album_info.name, album_id)
            catalog_exclusions = self._resolve_album_catalog_exclusions(album_info)
            self._log_catalog_track_gaps(
                getattr(album_info, 'expected_track_count', None),
                number_of_tracks,
                catalog_exclusions,
                album_path,
                context_id=album_id,
            )
        
            if self.download_mode is DownloadTypeEnum.album:
                self.set_indent_number(1)
                self.print(f'=== Downloading album {album_info.name} ({album_id}) ===', drop_level=1)
            elif self.download_mode is DownloadTypeEnum.artist:
                self.set_indent_number(1)
                self.print(f'=== Downloading album {album_info.name} ({album_id}) ===', drop_level=1)
            self.print(f'Artist: {album_info.artist}')
            self.print(f'Album Artist: {album_info.album_artist}')
            if album_info.release_year: self.print(f'Year: {album_info.release_year}')
            if album_info.duration: self.print(f'Duration: {beauty_format_seconds(album_info.duration)}')
            self.print(f'Number of tracks: {number_of_tracks!s}')
            colored_platform = get_colored_platform_name(self.module_settings[self.service_name].service_name)
            self.print(f'Platform: {colored_platform}')

            # Display album/catalog quality when known (matches search Additional column)
            pretty_quality = self._get_display_quality(extra_kwargs, album_info=album_info)
            self.print(f'Quality: {pretty_quality}')

            if album_info.booklet_url and not os.path.exists(album_path + 'Booklet.pdf'):
                self.print('Downloading booklet')
                download_file(album_info.booklet_url, album_path + 'Booklet.pdf')
            
            cover_temp_location = download_to_temp(album_info.all_track_cover_jpg_url) if album_info.all_track_cover_jpg_url else ''

            # Download booklet, animated album cover and album cover if present
            self._download_album_files(album_path, album_info)

            # Get concurrent downloads setting
            concurrent_downloads = self.global_settings['general'].get('concurrent_downloads', 1)
            
            # Force sequential downloads for specific modules or when concurrent_downloads is 1
            service_name_lower = ""
            if hasattr(self, 'service_name') and self.service_name:
                service_name_lower = self.service_name.lower()
            
            # Check if sequential downloads should be forced
            force_sequential = False
            sequential_reason = ""
            
            if concurrent_downloads == 1:
                force_sequential = True
                sequential_reason = "concurrent_downloads setting is 1"
            elif service_name_lower == 'spotify':
                force_sequential = True
                sequential_reason = "Spotify (rate limiting protection)"
            elif service_name_lower == 'youtube' and self._is_youtube_sequential_enabled():
                force_sequential = True
                sequential_reason = "YouTube (rate limiting protection)"
            elif service_name_lower == 'applemusic':
                force_sequential = True
                sequential_reason = "Apple Music"
            
            if force_sequential:
                concurrent_downloads = 1
                self.print(f"Using sequential downloads for {sequential_reason}")
            
            if concurrent_downloads > 1 and number_of_tracks > 1:
                # Prepare download arguments for all tracks
                download_args_list = []
                for index, track_item in enumerate(album_info.tracks, start=1):
                    track_id_to_download = track_item.id if hasattr(track_item, 'id') else track_item
                    
                    # For artist downloads, check if we're processing album tracks (indent_level > 1) or individual tracks
                    # For regular album downloads, use indent level 1 (8 spaces) for track content
                    if self.download_mode is DownloadTypeEnum.artist:
                        # If indent_level > 1, we're processing album tracks within artist download, use level 1 (8 spaces)
                        # If indent_level == 1, we're processing individual artist tracks, use level 0 (no indent)
                        track_content_indent = 1 if indent_level > 1 else 0
                    else:
                        track_content_indent = 1
                    download_args = {
                        'track_id': track_id_to_download,
                        'album_location': album_path,
                        'track_index': index,
                        'number_of_tracks': number_of_tracks,
                        'main_artist': artist_name,
                        'cover_temp_location': cover_temp_location,
                        'indent_level': track_content_indent,
                        'extra_kwargs': album_info.track_extra_kwargs
                    }
                    download_args_list.append(download_args)
                
                # Download tracks concurrently (with optional batch throttle)
                results = self._download_tracks_possibly_throttled(album_info.tracks, download_args_list, concurrent_downloads, performance_summary_indent=0)
                
                # PR #2: record the album whenever any of its tracks failed
                for _orig_index, _track_result, _track_error in results:
                    if isinstance(_track_error, Exception):
                        self.albums_with_failed_tracks.append(album_info.id or str(album_id))
                
                # Process results and collect rate-limited tracks
                # (Errors are already reported by concurrent download progress monitor)
                rate_limited_tracks = []
                for index, (original_index, result, error) in enumerate(results):
                    if error and result == "RATE_LIMITED":
                        track_item = album_info.tracks[original_index]
                        track_id_to_download = track_item.id if hasattr(track_item, 'id') else track_item
                        rate_limited_tracks.append({
                            'id': track_id_to_download,
                            'extra_kwargs': album_info.track_extra_kwargs,
                            'original_index': original_index + 1,
                            'track_item': track_item
                        })
                    elif result == "RATE_LIMITED":
                        track_item = album_info.tracks[original_index]
                        track_id_to_download = track_item.id if hasattr(track_item, 'id') else track_item
                        rate_limited_tracks.append({
                            'id': track_id_to_download,
                            'extra_kwargs': album_info.track_extra_kwargs,
                            'original_index': original_index + 1,
                            'track_item': track_item
                        })
                
                # Retry rate-limited tracks for Spotify and Apple Music
                if rate_limited_tracks and service_name_lower in ['spotify', 'applemusic']:
                    self.set_indent_number(indent_level + 1)
                    print()  # Add spacing before retry section
                    if service_name_lower == 'applemusic':
                        self.print(f'{len(rate_limited_tracks)} tracks failed with temporary errors. Retrying...', drop_level=1)
                        self.print("Using sequential downloads for Apple Music retries", drop_level=1)
                    else:
                        self.print(f'{len(rate_limited_tracks)} tracks deferred due to rate limiting. Retrying...', drop_level=1)
                    
                    for i, retry_item in enumerate(rate_limited_tracks):
                        # For artist downloads, keep track headers at level 2; for regular albums, use level 1
                        track_indent_level = 2 if self.download_mode is DownloadTypeEnum.artist else 1
                        self.set_indent_number(track_indent_level)
                        print()  # Spacing
                        # Track headers should be indented (8 spaces) in regular album downloads, no drop for artist downloads
                        drop_level_for_retry_track = 1 if self.download_mode is DownloadTypeEnum.artist else 0
                        self.print(f'Track {retry_item["original_index"]}/{number_of_tracks} (Retry Pass)', drop_level=drop_level_for_retry_track)
                        # For artist downloads, check if we're processing album tracks (indent_level > 1) or individual tracks  
                        # For regular album downloads, use indent level 1 (8 spaces) for track content
                        if self.download_mode is DownloadTypeEnum.artist:
                            # If indent_level > 1, we're processing album tracks within artist download, use level 1 (8 spaces)
                            # If indent_level == 1, we're processing individual artist tracks, use level 0 (no indent)
                            track_content_indent = 1 if indent_level > 1 else 0
                        else:
                            track_content_indent = 1
                        self.download_track(
                            retry_item['id'],
                            album_location=album_path,
                            track_index=retry_item["original_index"],
                            number_of_tracks=number_of_tracks,
                            main_artist=artist_name,
                            cover_temp_location=cover_temp_location,
                            indent_level=track_content_indent,
                            extra_kwargs=retry_item['extra_kwargs'],
                            force_redownload=True
                        )
                        # Add pause between retry tracks (except for the last one)
                        if i < len(rate_limited_tracks) - 1:
                            print()
                            if service_name_lower == 'applemusic':
                                self.print("Pausing 2 seconds before retry...", drop_level=1)
                                time.sleep(2)
                            else:
                                self.print("Pausing 30 seconds to prevent rate limiting...", drop_level=1)
                                time.sleep(30)
                else:
                    # Only show rate limiting message for Spotify (where it's relevant)
                    if service_name_lower == 'spotify':
                        # Force rate limiting message to have exactly 8 spaces indentation
                        current_indent = self.indent_number
                        self.set_indent_number(1)
                        self.print("No tracks were deferred due to rate limiting.")
                        self.set_indent_number(current_indent)
                        print()  # Add blank line after message
            else:
                # Fallback to sequential downloads
                rate_limited_tracks = []  # Initialize list for deferred tracks
                
                for index, track_item in enumerate(album_info.tracks, start=1):
                    # For artist downloads, keep track headers at level 2; for regular albums, use level 1
                    track_indent_level = 2 if self.download_mode is DownloadTypeEnum.artist else 1
                    self.set_indent_number(track_indent_level)
                    # Track headers should be indented (8 spaces) in regular album downloads, no drop for artist downloads
                    drop_level_for_track = 1 if self.download_mode is DownloadTypeEnum.artist else 0
                    # Only show "Pass 1" for Spotify (which has retry passes)
                    pass_indicator = " (Pass 1)" if service_name_lower == 'spotify' else ""
                    self.print(f'Track {index}/{number_of_tracks}{pass_indicator}', drop_level=drop_level_for_track)
                    track_id_to_download = track_item.id if hasattr(track_item, 'id') else track_item # Check for .id attribute
                    # For artist downloads, check if we're processing album tracks (indent_level > 1) or individual tracks
                    # For regular album downloads, use indent level 1 (8 spaces) for track content
                    if self.download_mode is DownloadTypeEnum.artist:
                        # If indent_level > 1, we're processing album tracks within artist download, use level 1 (8 spaces)
                        # If indent_level == 1, we're processing individual artist tracks, use level 0 (no indent)
                        track_content_indent = 1 if indent_level > 1 else 0
                    else:
                        track_content_indent = 1
                    download_result = self.download_track(track_id_to_download, album_location=album_path, track_index=index, number_of_tracks=number_of_tracks, main_artist=artist_name, cover_temp_location=cover_temp_location, indent_level=track_content_indent, extra_kwargs=album_info.track_extra_kwargs)
                    
                    # Add pause between downloads for Spotify/YouTube to prevent rate limiting
                    # Only pause if track was actually downloaded (not skipped) and not the last track
                    if self._handle_spotify_rate_limit_pause(download_result, index, number_of_tracks, service_name_override=service_name_lower):
                        print()  # Add blank line after pause message for consistent spacing with playlists
                    elif (service_name_lower == 'youtube' and index < number_of_tracks and 
                        download_result is not None and download_result != "RATE_LIMITED" and download_result != "SKIPPED"):
                        pause_seconds = self._get_youtube_pause_seconds()
                        self._sleep_with_countdown(pause_seconds, drop_level=1, with_padding=True)
                    else:
                        self._maybe_batch_throttle_after_track(index, number_of_tracks, drop_level=1)
                    
                    # Collect rate-limited tracks for retry
                    if download_result == "RATE_LIMITED":
                        logging.info(f"Deferring album track {track_id_to_download} due to rate limit.")
                        rate_limited_tracks.append({
                            'id': track_id_to_download,
                            'extra_kwargs': album_info.track_extra_kwargs,
                            'original_index': index,
                            'track_item': track_item
                        })
                
                # Retry rate-limited tracks for Spotify and Apple Music
                if rate_limited_tracks and service_name_lower in ['spotify', 'applemusic']:
                    self.set_indent_number(indent_level + 1)
                    print()  # Add spacing before retry section
                    if service_name_lower == 'applemusic':
                        self.print(f'{len(rate_limited_tracks)} tracks failed with temporary errors. Retrying...', drop_level=1)
                        self.print("Using sequential downloads for Apple Music retries", drop_level=1)
                    else:
                        self.print(f'{len(rate_limited_tracks)} tracks deferred due to rate limiting. Retrying...', drop_level=1)
                    
                    for i, retry_item in enumerate(rate_limited_tracks):
                        # For artist downloads, keep track headers at level 2; for regular albums, use level 1
                        track_indent_level = 2 if self.download_mode is DownloadTypeEnum.artist else 1
                        self.set_indent_number(track_indent_level)
                        print()  # Spacing
                        # Track headers should be indented (8 spaces) in regular album downloads, no drop for artist downloads
                        drop_level_for_retry_track_seq = 1 if self.download_mode is DownloadTypeEnum.artist else 0
                        self.print(f'Track {retry_item["original_index"]}/{number_of_tracks} (Retry Pass)', drop_level=drop_level_for_retry_track_seq)
                        # For artist downloads, check if we're processing album tracks (indent_level > 1) or individual tracks
                        # For regular album downloads, use indent level 1 (8 spaces) for track content
                        if self.download_mode is DownloadTypeEnum.artist:
                            # If indent_level > 1, we're processing album tracks within artist download, use level 1 (8 spaces)
                            # If indent_level == 1, we're processing individual artist tracks, use level 0 (no indent)
                            track_content_indent = 1 if indent_level > 1 else 0
                        else:
                            track_content_indent = 1
                        self.download_track(
                            retry_item['id'],
                            album_location=album_path,
                            track_index=retry_item["original_index"],
                            number_of_tracks=number_of_tracks,
                            main_artist=artist_name,
                            cover_temp_location=cover_temp_location,
                            indent_level=track_content_indent,
                            extra_kwargs=retry_item['extra_kwargs'],
                            force_redownload=True
                        )
                        # Add pause between retry tracks (except for the last one)
                        if i < len(rate_limited_tracks) - 1:
                            print()
                            if service_name_lower == 'applemusic':
                                self.print("Pausing 2 seconds before retry...", drop_level=1)
                                time.sleep(2)
                            else:
                                self.print("Pausing 30 seconds to prevent rate limiting...", drop_level=1)
                                time.sleep(30)
                else:
                    # Only show rate limiting message for Spotify (where it's relevant)
                    if service_name_lower == 'spotify':
                        # Force rate limiting message to have exactly 8 spaces indentation
                        current_indent = self.indent_number
                        self.set_indent_number(1)
                        self.print("No tracks were deferred due to rate limiting.")
                        self.set_indent_number(current_indent)
                        print()  # Add blank line after message

            # For artist downloads, align album completion with album start message
            if self.download_mode is DownloadTypeEnum.artist:
                self.set_indent_number(1)  # Same as album start for artist downloads
            else:
                self.set_indent_number(indent_level)
            symbols = self._get_status_symbols()
            self.print(f'=== {symbols["success"]} Album completed ===', drop_level=1)
            # Add 2 empty lines after album completion for visual separation
            print()
            print()
            if cover_temp_location: silentremove(cover_temp_location)
            if self._download_error_count > 0:
                self.print(
                    f'{self._download_error_count} track issue(s) logged to error.txt in the album folder',
                    drop_level=1,
                )
            self._finalize_download_error_log()
        elif number_of_tracks == 1:
            # Single-track albums go directly to track download without album header or completion message.
            # Pass album_info so download_track can save external album files in the exact resolved track folder.
            service_name_lower = ""
            if hasattr(self, 'service_name') and self.service_name:
                service_name_lower = self.service_name.lower()
            single_track_item = album_info.tracks[0]
            track_id_to_download = single_track_item.id if hasattr(single_track_item, 'id') else single_track_item # Check for .id attribute
            download_result = self.download_track(
                track_id_to_download,
                album_location=path,
                number_of_tracks=1,
                main_artist=artist_name,
                indent_level=indent_level,
                extra_kwargs=album_info.track_extra_kwargs,
                album_info_for_single=album_info
            )
            # Artist discography: single-track albums skip the in-album pause loop above.
            if (
                self.download_mode is DownloadTypeEnum.artist
                and service_name_lower == 'spotify'
                and artist_album_index is not None
                and artist_album_count is not None
                and artist_album_index < artist_album_count
            ):
                if self._handle_spotify_rate_limit_pause(
                    download_result,
                    artist_album_index,
                    artist_album_count,
                    service_name_override=service_name_lower,
                ):
                    print()

        self._current_disc_track_totals = {}
        return album_info.tracks

    def download_artist(self, artist_id, extra_kwargs=None):        
        # Start with a copy of extra_kwargs if provided, or an empty dict
        prepared_kwargs = {} 
        if extra_kwargs:
            prepared_kwargs.update(extra_kwargs)

        service_name_lower = ""
        if hasattr(self, 'service_name') and self.service_name:
            service_name_lower = self.service_name.lower()

        # Specific kwarg handling for Beatport for the 'data' key
        if service_name_lower == 'beatport':
            if 'data' in prepared_kwargs:
                logging.debug(f"Popping 'data' kwarg for {self.service_name}.get_artist_info as it is unexpected.")
                prepared_kwargs.pop('data', None)

        # Determine the value for fetching credited albums from global settings        
        fetch_credited_albums_value = False
        if (
            'artist_downloading' in self.global_settings and
            isinstance(self.global_settings['artist_downloading'], dict) and
            'return_credited_albums' in self.global_settings['artist_downloading']
        ):
            fetch_credited_albums_value = self.global_settings['artist_downloading']['return_credited_albums']

        if not self._ensure_can_download_or_abort('artist', artist_id, 'Artist'):
            return

        # Call get_artist_info based on service-specific signature requirements
        try:
            if service_name_lower in ['deezer', 'qobuz', 'soundcloud', 'tidal', 'beatport', 'amazonmusic']:
                # These services require 'get_credited_albums' (the boolean value) as the second positional argument.            
                artist_info: ArtistInfo = self.service.get_artist_info(artist_id, fetch_credited_albums_value, **prepared_kwargs)
            elif service_name_lower == 'spotify':
                # Spotify handles 'return_credited_albums' as a keyword argument.
                prepared_kwargs['return_credited_albums'] = fetch_credited_albums_value
                artist_info: ArtistInfo = self.service.get_artist_info(artist_id, **prepared_kwargs)
            else:
                # For any other unhandled services.
                # Assume they don't need 'get_credited_albums' positionally or as a specific keyword.
                # This branch may need refinement if other services show different signature needs.
                artist_info: ArtistInfo = self.service.get_artist_info(artist_id, **prepared_kwargs)
        except Exception as e:
            if isinstance(e, SpotifyConfigError):
                raise
            if self._is_auth_or_credentials_error(e):
                self._print_info_error_and_fail('artist', artist_id, e, 'Artist', drop_level=1)
            else:
                normalized_msg = self._normalize_service_error_message(e)
                self.print(f'Could not get artist info for {artist_id}: {self._service_key()} --> {simplify_error_message(normalized_msg)}', drop_level=1)
                symbols = self._get_status_symbols()
                self.print(f"=== {symbols['error']} Artist failed ===", drop_level=1)
            return

        # Check if artist_info is None (some services return None instead of raising, e.g. Spotify when not authenticated)
        if artist_info is None:
            self._print_info_error_and_fail(
                'artist', artist_id,
                'Service returned no data. Check credentials in Settings.',
                'Artist', drop_level=1
            )
            return

        artist_name = artist_info.name

        self.set_indent_number(1)

        number_of_albums = len(artist_info.albums)
        number_of_tracks = len(artist_info.tracks)

        self.print(f'=== Downloading artist {artist_name} ===', drop_level=1)
        if number_of_albums: self.print(f'Number of albums: {number_of_albums!s}')
        if number_of_tracks: self.print(f'Number of tracks: {number_of_tracks!s}')
        colored_platform = get_colored_platform_name(self.module_settings[self.service_name].service_name)
        self.print(f'Platform: {colored_platform}')

        # Display selected quality (global + per-request overrides)
        pretty_quality = self._get_display_quality(extra_kwargs)
        self.print(f'Quality: {pretty_quality}')
        artist_path = os.path.join(self._platform_base_path(), sanitise_name(artist_name)) + '/'
        
        # Create the artist directory if it doesn't exist
        os.makedirs(artist_path, exist_ok=True)
        self._reset_discography_album_path_registry()

        tracks_downloaded = []
        selected_album_ids = self._select_discography_albums(
            artist_info.albums,
            extra_kwargs=artist_info.album_extra_kwargs,
        )
        number_of_albums = len(selected_album_ids)
        if number_of_albums != len(artist_info.albums or []):
            self.print(f'Albums after edition filter: {number_of_albums!s}')

        # PR #2: order the discography newest-first so duplicate singles/editions
        # resolve to the most recent release when filtering by ISRC below.
        selected_album_ids = sorted(
            selected_album_ids,
            key=lambda album_id: self._discography_album_release_year(album_id),
            reverse=True,
        )

        isrc_list = []  # ISRCs already seen across album tracks
        skip_album_is_single_that_exists = False
        for index, album_id_to_process in enumerate(selected_album_ids, start=1):
            # Ensure consistent indentation for Album headers (8 spaces)
            self.set_indent_number(1)
            self.print(f'Album {index}/{number_of_albums}')

            # Pre-scan this album's tracks for ISRC-based duplicate filtering:
            # a single-track album whose ISRC was already seen is skipped (the
            # same song is already covered by an album downloaded earlier).
            album_info = self._discography_album_info_cache.get(str(album_id_to_process))
            album_tracks = getattr(album_info, 'tracks', None) or [] if album_info else []
            album_has_single_track = len(album_tracks) == 1
            for track in album_tracks:
                isrc = self._track_isrc_from_album(album_info, track) if album_info else None
                if not isrc:
                    continue
                if album_has_single_track and isrc in isrc_list:
                    skip_album_is_single_that_exists = True
                else:
                    isrc_list.append(isrc)

            artist_info.album_extra_kwargs.update({'album_artist_to_filter': artist_info.name})
            if not skip_album_is_single_that_exists:
                tracks_downloaded += self.download_album(
                    album_id_to_process, # This is now guaranteed to be a string ID
                    artist_name=artist_name,
                    path=artist_path,
                    indent_level=2,
                    extra_kwargs=artist_info.album_extra_kwargs, # General extra_kwargs from artist level
                    artist_album_index=index,
                    artist_album_count=number_of_albums,
                )
            else:
                self.print(f"Skipping single-track album {album_id_to_process} as its track already exists in the artist's downloads.", drop_level=2)
                skip_album_is_single_that_exists = False  # Reset for next album

        self.set_indent_number(2)
        skip_tracks = self.global_settings['artist_downloading']['separate_tracks_skip_downloaded']

        # PR #2: skip separate artist tracks whose ISRC already appears in a
        # downloaded album (catches the same song under different IDs, which the
        # old track-ID membership check could not). The ID check is kept as a
        # fallback for when an ISRC is unavailable.
        tracks_to_download = []
        for artist_track in artist_info.tracks:
            track_isrc = self._track_isrc(artist_track, artist_info.track_extra_kwargs)
            is_duplicate = (artist_track in tracks_downloaded) or (bool(track_isrc) and track_isrc in isrc_list)
            if (not is_duplicate and skip_tracks) or not skip_tracks:
                tracks_to_download.append(artist_track)
            else:
                self.print(f"Track {artist_track} will NOT be downloaded, it already exists in downloaded albums (ISRC: {track_isrc}).", drop_level=2)
        
        # Apple Music returns "top songs" on artist endpoints, which can duplicate
        # tracks already covered by album downloads. Keep artist mode album-only.
        if service_name_lower == 'applemusic':
            tracks_to_download = []
        number_of_tracks_new = len(tracks_to_download)
        
        if number_of_tracks_new > 0:
            
            # Get concurrent downloads setting
            concurrent_downloads = self.global_settings['general'].get('concurrent_downloads', 1)
            
            # Force sequential downloads for Spotify due to rate limiting
            # Limit Apple Music to 3 concurrent downloads for I/O stability
            service_name_lower = ""
            if hasattr(self, 'service_name') and self.service_name:
                service_name_lower = self.service_name.lower()
            
            if service_name_lower == 'spotify':
                concurrent_downloads = 1
                print()  # Add blank line before sequential downloads message
                self.print("Using sequential downloads for Spotify (rate limiting protection)", drop_level=1)
            elif service_name_lower == 'youtube' and self._get_youtube_download_mode() == 'sequential':
                concurrent_downloads = 1
                print()  # Add blank line before sequential downloads message
                self.print("Using sequential downloads for YouTube (rate limiting protection)", drop_level=1)
            elif service_name_lower == 'applemusic':
                concurrent_downloads = 1
                print()  # Add blank line before sequential downloads message
                self.print("Using sequential downloads for Apple Music", drop_level=1)
            
            if concurrent_downloads > 1 and number_of_tracks_new > 1:
                
                # Prepare download arguments for all tracks
                download_args_list = []
                for index, track_id in enumerate(tracks_to_download, start=1):
                    download_args = {
                        'track_id': track_id,
                        'album_location': artist_path,
                        'main_artist': artist_name,
                        'number_of_tracks': 1,  # Each track is individual for artist downloads
                        'indent_level': 1,
                        'extra_kwargs': artist_info.track_extra_kwargs
                    }
                    download_args_list.append(download_args)
                
                # Download tracks concurrently (with optional batch throttle)
                results = self._download_tracks_possibly_throttled(tracks_to_download, download_args_list, concurrent_downloads, performance_summary_indent=1)
                
                # Process results and collect rate-limited tracks
                # (Errors are already reported by concurrent download progress monitor)
                rate_limited_tracks = []
                for index, (original_index, result, error) in enumerate(results):
                    if error and result == "RATE_LIMITED":
                        track_id = tracks_to_download[original_index]
                        rate_limited_tracks.append({
                            'id': track_id,
                            'extra_kwargs': artist_info.track_extra_kwargs,
                            'original_index': original_index + 1
                        })
                    elif result == "RATE_LIMITED":
                        track_id = tracks_to_download[original_index]
                        rate_limited_tracks.append({
                            'id': track_id,
                            'extra_kwargs': artist_info.track_extra_kwargs,
                            'original_index': original_index + 1
                        })
                
                # Retry rate-limited tracks for Spotify and Apple Music
                if rate_limited_tracks and service_name_lower in ['spotify', 'applemusic']:
                    print()  # Add spacing before retry section
                    self.print(f'{len(rate_limited_tracks)} tracks deferred due to rate limiting. Retrying...', drop_level=1)
                    
                    for i, retry_item in enumerate(rate_limited_tracks):
                        print()  # Spacing
                        self.print(f'Track {retry_item["original_index"]}/{number_of_tracks_new} (Retry Pass)', drop_level=1)
                        self.download_track(
                            retry_item['id'],
                            album_location=artist_path,
                            main_artist=artist_name,
                            number_of_tracks=1,
                            indent_level=1,
                            extra_kwargs=retry_item['extra_kwargs'],
                            force_redownload=True
                        )
                        # Add 30-second pause between retry tracks (except for the last one)
                        if i < len(rate_limited_tracks) - 1:
                            print()
                            self.print("Pausing 30 seconds to prevent rate limiting...", drop_level=1)
                            time.sleep(30)
                else:
                    # Only show rate limiting message for Spotify (where it's relevant)
                    if service_name_lower == 'spotify':
                        self.print("        No tracks were deferred due to rate limiting.")
            else:
                # Fallback to sequential downloads
                rate_limited_tracks = []  # Initialize list for deferred tracks
                
                for index, track_id in enumerate(tracks_to_download, start=1):
                    print()  # Add blank line before each track in artist downloads
                    # Only show "Pass 1" for Spotify (which has retry passes)
                    pass_indicator = " (Pass 1)" if service_name_lower == 'spotify' else ""
                    self.print(f'Track {index}/{number_of_tracks_new}{pass_indicator}', drop_level=1)
                    download_result = self.download_track(track_id, album_location=artist_path, main_artist=artist_name, number_of_tracks=1, indent_level=1, extra_kwargs=artist_info.track_extra_kwargs)
                    
                    # Add pause between downloads for Spotify/YouTube to prevent rate limiting
                    # Only pause if track was actually downloaded (not skipped) and not the last track
                    if self._handle_spotify_rate_limit_pause(download_result, index, number_of_tracks_new, service_name_override=service_name_lower):
                        print()  # Add blank line after pause message for consistent spacing
                    elif (service_name_lower == 'youtube' and index < number_of_tracks_new and 
                        download_result is not None and download_result != "RATE_LIMITED" and download_result != "SKIPPED"):
                        pause_seconds = self._get_youtube_pause_seconds()
                        self._sleep_with_countdown(pause_seconds, drop_level=1, with_padding=True)
                    else:
                        self._maybe_batch_throttle_after_track(index, number_of_tracks_new, drop_level=1)
                    
                    # Collect rate-limited tracks for retry
                    if download_result == "RATE_LIMITED":
                        logging.info(f"Deferring artist track {track_id} due to rate limit.")
                        rate_limited_tracks.append({
                            'id': track_id,
                            'extra_kwargs': artist_info.track_extra_kwargs,
                            'original_index': index
                        })
                
                # Retry rate-limited tracks for Spotify
                if rate_limited_tracks and service_name_lower == 'spotify':
                    print()  # Add spacing before retry section
                    self.print(f'{len(rate_limited_tracks)} tracks deferred due to rate limiting. Retrying...', drop_level=1)
                    
                    for i, retry_item in enumerate(rate_limited_tracks):
                        print()  # Spacing
                        self.print(f'Track {retry_item["original_index"]}/{number_of_tracks_new} (Retry Pass)', drop_level=1)
                        self.download_track(
                            retry_item['id'],
                            album_location=artist_path,
                            main_artist=artist_name,
                            number_of_tracks=1,
                            indent_level=1,
                            extra_kwargs=retry_item['extra_kwargs'],
                            force_redownload=True
                        )
                        # Add 30-second pause between retry tracks (except for the last one)
                        if i < len(rate_limited_tracks) - 1:
                            print()
                            self.print("Pausing 30 seconds to prevent rate limiting...", drop_level=1)
                            time.sleep(30)
                else:
                    # Only show rate limiting message for Spotify (where it's relevant)
                    if service_name_lower == 'spotify':
                        print()  # Add blank line before message
                        self.print("        No tracks were deferred due to rate limiting.")
                        # Don't add blank line after message - let track completion handle spacing

        self.set_indent_number(1)
        tracks_skipped = number_of_tracks - number_of_tracks_new
        if tracks_skipped > 0: self.print(f'Tracks skipped: {tracks_skipped!s}', drop_level=1)
        symbols = self._get_status_symbols()
        self.print(f'=== {symbols["success"]} Artist completed ===', drop_level=1)
        # Add 2 empty lines after artist completion for visual separation
        print()
        print()

    def download_label(self, label_id, extra_kwargs=None):
        """Download all releases and tracks for a label (Beatport). Uses same flow as artist."""
        prepared_kwargs = {}
        if extra_kwargs:
            prepared_kwargs.update(extra_kwargs)

        if not hasattr(self.service, 'get_label_info'):
            self.print(f"Label downloads are not supported for {self.service_name}.", drop_level=1)
            symbols = self._get_status_symbols()
            self.print(f"=== {symbols['error']} Label failed ===", drop_level=1)
            return

        try:
            label_info: ArtistInfo = self.service.get_label_info(label_id, **prepared_kwargs)
        except Exception as e:
            self.print(f"Failed to retrieve label info for ID {label_id}: {e}", drop_level=1)
            symbols = self._get_status_symbols()
            self.print(f"=== {symbols['error']} Label failed ===", drop_level=1)
            return

        if label_info is None:
            self._print_info_error_and_fail(
                'label', label_id,
                'Service returned no data. Check credentials in Settings.',
                'Label', drop_level=1
            )
            return

        label_name = label_info.name
        number_of_albums = len(label_info.albums or [])
        number_of_tracks = len(label_info.tracks or [])
        symbols = self._get_status_symbols()

        self.set_indent_number(1)
        self.print(f'=== Downloading label {label_name} ({label_id}) ===', drop_level=1)
        if number_of_albums:
            self.print(f'Number of releases: {number_of_albums!s}')
        if number_of_tracks:
            self.print(f'Number of tracks: {number_of_tracks!s}')
        colored_platform = get_colored_platform_name(self.module_settings[self.service_name].service_name)
        self.print(f'Platform: {colored_platform}')

        # Display selected quality (global + per-request overrides)
        pretty_quality = self._get_display_quality(extra_kwargs)
        self.print(f'Quality: {pretty_quality}')
        label_path = os.path.join(self._platform_base_path(), sanitise_name(label_name)) + '/'
        os.makedirs(label_path, exist_ok=True)
        self._reset_discography_album_path_registry()

        tracks_downloaded = []
        selected_album_ids = self._select_discography_albums(
            label_info.albums or [],
            extra_kwargs=label_info.album_extra_kwargs or {},
        )
        number_of_albums = len(selected_album_ids)
        if number_of_albums != len(label_info.albums or []):
            self.print(f'Releases after edition filter: {number_of_albums!s}')

        for index, album_id_to_process in enumerate(selected_album_ids, start=1):
            self.set_indent_number(1)
            self.print(f'Release {index}/{number_of_albums}')
            tracks_downloaded += self.download_album(
                album_id_to_process,
                artist_name=label_name,
                path=label_path,
                indent_level=2,
                extra_kwargs=label_info.album_extra_kwargs or {}
            )

        self.set_indent_number(2)
        skip_tracks = self.global_settings.get('artist_downloading', {}).get('separate_tracks_skip_downloaded', True)
        tracks_to_download = [i for i in (label_info.tracks or []) if (i not in tracks_downloaded and skip_tracks) or not skip_tracks]
        number_of_tracks_new = len(tracks_to_download)

        if number_of_tracks_new > 0:
            for index, track_id in enumerate(tracks_to_download, start=1):
                print()
                self.print(f'Track {index}/{number_of_tracks_new}', drop_level=1)
                self.download_track(track_id, album_location=label_path, main_artist=label_name, number_of_tracks=1, indent_level=1, extra_kwargs=label_info.track_extra_kwargs or {})

        self.set_indent_number(1)
        tracks_skipped = number_of_tracks - number_of_tracks_new
        if tracks_skipped > 0:
            self.print(f'Tracks skipped: {tracks_skipped!s}', drop_level=1)
        self.print(f'=== {symbols["success"]} Label completed ===', drop_level=1)
        print()
        print()

    async def _download_track_async(self, session, track_id=None, track_info=None, download_info=None, album_location='', main_artist='', track_index=0, number_of_tracks=0, cover_temp_location='', indent_level=1, m3u_playlist=None, extra_kwargs={}, verbose=True, force_redownload=False):
        """Async version of download_track for use with concurrent downloads - OPTIMIZED VERSION"""
        import os
        import shutil
        from utils.utils import download_file_async
        from utils.models import QualityEnum, CodecOptions, DownloadEnum, ContainerEnum, CodecEnum
        from orpheus.tagging import tag_file
        import asyncio
        
        # If track_info and download_info are not provided, fetch them (fallback for compatibility)
        if track_info is None or download_info is None:
            if track_id is None:
                return None
                
            # Get event loop for async file operations
            loop = asyncio.get_event_loop()
                
            # Check if track already exists
            if self._skip_existing_files_enabled() and album_location == '' and await loop.run_in_executor(None, os.path.isfile, track_id):
                return None
                
            # Get track info and download info (fallback - should not be used in optimized path)
            try:
                quality_tier = QualityEnum[self.global_settings['general']['download_quality'].upper()]
                codec_options = CodecOptions(
                    spatial_codecs = self.global_settings['codecs']['spatial_codecs'],
                    proprietary_codecs = self.global_settings['codecs']['proprietary_codecs'],
                )
                
                # Move fallback API calls to thread pool too
                loop = asyncio.get_event_loop()
                
                def get_track_info_fallback():
                    return self.service.get_track_info(track_id, quality_tier, codec_options, **extra_kwargs)
                
                def get_download_info_fallback(track_info_for_download):
                    # Check if track_info has download_extra_kwargs (like Qobuz, TIDAL)
                    if hasattr(track_info_for_download, 'download_extra_kwargs') and track_info_for_download.download_extra_kwargs:
                        return self.service.get_track_download(**track_info_for_download.download_extra_kwargs)
                    else:
                        # Try the full signature first (for modules that support it)
                        try:
                            return self.service.get_track_download(track_id, quality_tier, codec_options, **extra_kwargs)
                        except TypeError:
                            # Fallback for modules with simpler signatures
                            return self.service.get_track_download(track_id, quality_tier)
                
                # First get track info
                track_info = await loop.run_in_executor(None, get_track_info_fallback)
                track_info = self._ensure_track_info_id(track_info, track_id)
                self._apply_album_context_to_track(track_info, extra_kwargs)
                
                self._apply_track_index_to_tags(track_info, track_index, number_of_tracks)

                # Check if file already exists BEFORE getting download info (for temp file modules like Deezer)
                if self._skip_existing_files_enabled() and track_info:
                    track_location = self._create_track_location(album_location, track_info, extra_kwargs=extra_kwargs)
                    if await loop.run_in_executor(None, os.path.isfile, track_location):
                        # Re-verify by duration: remove stale/untagged leftovers so they
                        # are downloaded and tagged fresh instead of skipped forever.
                        if await loop.run_in_executor(None, self._existing_file_is_stale, track_location, track_info):
                            await loop.run_in_executor(None, self._force_remove_track_file, track_location)
                        else:
                            return "ALREADY_EXISTS"
                
                # Then get download info using the track_info
                download_info = await loop.run_in_executor(None, get_download_info_fallback, track_info)
            except Exception as e:
                return None
                
        if not track_info or not download_info:
            return None
            
        # Extract track_id from track_info if not provided
        if track_id is None:
            track_id = track_info.id

        self._apply_track_index_to_tags(track_info, track_index, number_of_tracks)
            
        # Check if track already exists (for backward compatibility) - use thread pool for file checks
        loop = asyncio.get_event_loop()
        if self._skip_existing_files_enabled() and album_location == '' and await loop.run_in_executor(None, os.path.isfile, track_id):
            return "ALREADY_EXISTS"
            
        # Create track location (use different_codec if module converted e.g. Tidal Atmos -> FLAC)
        track_location = self._create_track_location(
            album_location, track_info,
            override_codec=getattr(download_info, 'different_codec', None),
            extra_kwargs=extra_kwargs
        )
        # Retried tracks (issue #96): remove any stale/partial/untagged file from the
        # previous failed attempt so the retry always downloads and tags from scratch.
        if force_redownload:
            await loop.run_in_executor(None, self._force_remove_track_file, track_location)
        # Merge-mode dedup: skip duplicate same-duration tracks, rename different-duration ones.
        resolved_location = self._resolve_track_filename_conflict(track_location, track_info)
        if resolved_location is None:
            return "ALREADY_EXISTS"
        track_location = resolved_location
        # Ensure parent directory exists for custom single path formats that include subfolders.
        track_parent_dir = os.path.dirname(track_location)
        if track_parent_dir:
            await loop.run_in_executor(None, lambda: os.makedirs(track_parent_dir, exist_ok=True))

        # Check if file already exists - use thread pool for file checks
        if self._skip_existing_files_enabled() and await loop.run_in_executor(None, os.path.isfile, track_location):
            # Re-verify by duration: remove stale/untagged leftovers so they get
            # downloaded and tagged fresh instead of being skipped forever.
            if await loop.run_in_executor(None, self._existing_file_is_stale, track_location, track_info):
                await loop.run_in_executor(None, self._force_remove_track_file, track_location)
            else:
                return "ALREADY_EXISTS"

        if not self._skip_existing_files_enabled():
            await loop.run_in_executor(None, self._prepare_track_download_path, track_location)
            
        # Download the audio file
        try:
            if download_info.download_type is DownloadEnum.URL:
                result_tuple = await download_file_async(
                    session,
                    download_info.file_url,
                    track_location,
                    headers=download_info.file_url_headers,
                    enable_progress_bar=False,  # Disable progress bar for concurrent downloads
                    indent_level=0,
                    skip_if_exists=self._skip_existing_files_enabled(),
                )
                # Extract file location and bytes downloaded
                if isinstance(result_tuple, tuple):
                    final_location, bytes_downloaded = result_tuple
                else:
                    # Fallback for old return format
                    final_location = result_tuple
                    bytes_downloaded = 0
            else:
                # For non-URL downloads, fall back to synchronous method using thread pool
                loop = asyncio.get_event_loop()
                await loop.run_in_executor(None, self._prepare_track_download_path, track_location)
                final_location = await loop.run_in_executor(None, shutil.move, download_info.temp_file_path, track_location)
                # Get file size for non-URL downloads using thread pool
                try:
                    bytes_downloaded = await loop.run_in_executor(None, os.path.getsize, final_location)
                except OSError:
                    bytes_downloaded = 0
        except Exception as e:
            return None
            
        if not final_location:
            return None
            
        # Validate file size to catch corrupted downloads - use thread pool for file operations
        try:
            loop = asyncio.get_event_loop()
            file_size = await loop.run_in_executor(None, os.path.getsize, final_location)
            min_file_size = 100 * 1024  # 100KB threshold
            
            if file_size < min_file_size:
                try:
                    await loop.run_in_executor(None, os.remove, final_location)
                except:
                    pass
                return None
        except OSError:
            pass  # Continue if size check fails
            
        # Download artwork asynchronously only if needed (for embedding or external saving)
        artwork_path = ''
        needs_artwork = (self.global_settings['covers']['embed_cover'] or 
                        self.global_settings['covers']['save_external'])
        
        if track_info.cover_url and needs_artwork:
            try:
                artwork_path = self.create_temp_filename()
                artwork_result = await download_file_async(
                    session,
                    track_info.cover_url, 
                    artwork_path, 
                    artwork_settings=self._get_artwork_settings(),
                    enable_progress_bar=False,
                    indent_level=0
                )
                # Handle new return format for artwork download
                if isinstance(artwork_result, tuple):
                    artwork_path, _ = artwork_result  # We don't need bytes for artwork
                else:
                    artwork_path = artwork_result
            except Exception:
                artwork_path = ''  # Continue without artwork if download fails
        
        # Do conversion BEFORE tagging (like old version) - run in thread pool
        loop = asyncio.get_event_loop()
        conversion_result = await loop.run_in_executor(
            None,
            self._convert_file_if_needed,
            final_location,
            track_info,
            lambda msg: None  # Dummy print function for async context
        )
        converted_location, old_track_location, old_container = conversion_result
        if converted_location and converted_location != final_location:
            final_location = converted_location
                
        # Tag file using thread pool to avoid blocking async event loop (after conversion)
        try:
            # Fetch additional metadata (lyrics, credits)
            await loop.run_in_executor(None, self._fetch_metadata, track_info)

            # Determine container from actual file extension (after potential conversion)
            file_extension = os.path.splitext(final_location)[1].lower()
            container_map = {
                '.flac': ContainerEnum.flac,
                '.mp3': ContainerEnum.mp3,
                '.m4a': ContainerEnum.m4a,
                '.opus': ContainerEnum.opus,
                '.ogg': ContainerEnum.ogg,
                '.wav': ContainerEnum.wav,
                '.aiff': ContainerEnum.aiff,
                '.ac4': ContainerEnum.ac4,
                '.ac3': ContainerEnum.ac3,
                '.eac3': ContainerEnum.eac3,
                '.mp4': ContainerEnum.mp4,
                '.webm': ContainerEnum.webm
            }
            container = container_map.get(file_extension, ContainerEnum.flac)
            
            
            # Get embedded lyrics based on settings:
            # prefer synced lyrics when explicitly enabled, otherwise use plain lyrics.
            lyrics_settings = self.global_settings.get('lyrics', {})
            if lyrics_settings.get('embed_lyrics', True):
                if lyrics_settings.get('embed_synced_lyrics', False):
                    embedded_lyrics = (
                        getattr(track_info, 'synced_lyrics', None)
                        or getattr(track_info, 'lyrics', None)
                        or ''
                    )
                else:
                    embedded_lyrics = getattr(track_info, 'lyrics', None) or ''
            else:
                embedded_lyrics = ''
            
            # Get credits list (populated by _fetch_metadata if found)
            credits_list = getattr(track_info, 'credits_list', [])
            
            # Check if container supports tagging
            tagging_supported_containers = [ContainerEnum.flac, ContainerEnum.mp3, ContainerEnum.m4a, ContainerEnum.ogg, ContainerEnum.opus, ContainerEnum.webm]
            
            if container in tagging_supported_containers:
                # Tag the converted file - only pass artwork_path if embed_cover is enabled
                embed_artwork_path = artwork_path if self.global_settings['covers']['embed_cover'] else None
                meta_sep = self.global_settings['formatting'].get('metadata_separator', ', ')
                split_meta = self.global_settings['formatting'].get('split_metadata', False)
                enable_zfill = self.global_settings['formatting'].get('enable_zfill', False)
                tag_file(final_location, embed_artwork_path, track_info, credits_list, embedded_lyrics, container, metadata_separator=meta_sep, split_metadata=split_meta, enable_zfill=enable_zfill, service_name=self._service_display_name())
            else:
                pass  # Skip tagging for unsupported containers like WAV

            # Save synced lyrics (or plain lyrics fallback) as .lrc if enabled
            if self.global_settings.get('lyrics', {}).get('save_synced_lyrics', True):
                synced_lyrics = getattr(track_info, 'synced_lyrics', None)
                # Fallback to plain lyrics if synced ones are missing, so the user gets a file as expected
                lyrics_to_save = synced_lyrics or getattr(track_info, 'lyrics', None)
                if lyrics_to_save:
                    lrc_path = os.path.splitext(final_location)[0] + '.lrc'
                    try:
                        def save_lrc():
                            with open(lrc_path, 'w', encoding='utf-8') as f:
                                f.write(lyrics_to_save)
                        await loop.run_in_executor(None, save_lrc)
                    except Exception:
                        pass # Silently fail for lyrics saving
            
            # Also tag the original file if it was kept (matching old version exactly)
            if old_track_location and old_container:
                if old_container in tagging_supported_containers:
                    embed_artwork_path = artwork_path if self.global_settings['covers']['embed_cover'] else None
                    meta_sep = self.global_settings['formatting'].get('metadata_separator', ', ')
                    split_meta = self.global_settings['formatting'].get('split_metadata', False)
                    tag_file(old_track_location, embed_artwork_path, track_info, credits_list, embedded_lyrics, old_container, metadata_separator=meta_sep, split_metadata=split_meta, enable_zfill=enable_zfill, service_name=self._service_display_name())
                else:
                    pass  # Skip tagging for unsupported containers
            
            # Run m3u playlist addition in thread pool too if needed
            if m3u_playlist:
                await loop.run_in_executor(
                    None,
                    self._add_track_m3u_playlist,
                    m3u_playlist,
                    track_info,
                    final_location
                )
                
            # Clean up temporary artwork file
            if artwork_path and os.path.exists(artwork_path):
                try:
                    os.remove(artwork_path)
                except OSError:
                    pass  # Ignore cleanup errors
            
            # Return tuple with file location and bytes downloaded
            return (final_location, bytes_downloaded)
        except Exception:
            # Clean up temporary artwork file even on failure
            if artwork_path and os.path.exists(artwork_path):
                try:
                    os.remove(artwork_path)
                except OSError:
                    pass  # Ignore cleanup errors
            
            return None  # Return None to indicate failure

    def download_track(self, track_id, album_location='', main_artist='', track_index=0, number_of_tracks=0, cover_temp_location='', indent_level=1, m3u_playlist=None, extra_kwargs={}, verbose=True, album_info_for_single=None, force_redownload=False):
        self.set_indent_number(indent_level)
        # Aliasing for convenience.
        d_print = self.oprinter.oprint
        symbols = self._get_status_symbols()
        track_info: TrackInfo = None
        download_info: TrackDownloadInfo = None
        temp_filename = None

        # Extract display ID for logging to avoid printing full dictionary
        display_track_id = track_id
        if isinstance(track_id, dict):
            display_track_id = track_id.get('id', 'Unknown')
        elif hasattr(track_id, 'id'): # Handle object with id attribute
             display_track_id = getattr(track_id, 'id', 'Unknown')
        elif isinstance(track_id, str):
            # Handle stringified dictionary
            if track_id.strip().startswith('{') or "%7B" in track_id:
                import ast
                import urllib.parse
                try:
                    clean_id = track_id
                    if "%7B" in clean_id:
                        clean_id = urllib.parse.unquote(clean_id)
                    
                    if clean_id.strip().startswith('{'):
                         try:
                             potential_data = ast.literal_eval(clean_id)
                             if isinstance(potential_data, dict) and 'id' in potential_data:
                                 display_track_id = potential_data.get('id')
                         except (ValueError, SyntaxError):
                             # Fallback: simple string extraction
                             if "'id': '" in clean_id:
                                 start = clean_id.find("'id': '") + 7
                                 end = clean_id.find("'", start)
                                 if start > 6 and end > start:
                                     display_track_id = clean_id[start:end]
                except:
                    pass

        # Removed: blank line before single track downloads - only add blank line after completion

        # Use a dummy print function when not verbose
        d_print = self.print if verbose else lambda *args, **kwargs: None
        
        # Helper function to return with consistent blank line
        def return_with_blank_line(value, failure_reason=None):
            if value is None or value == "This song is unavailable.":
                reason = failure_reason
                if not reason and track_info is not None and getattr(track_info, 'error', None):
                    reason = track_info.error
                if not reason and value == "This song is unavailable.":
                    reason = "Not available (unstreamable, removed, or region-locked)"
                if not reason:
                    reason = "Download failed"
                self._log_track_download_error(
                    reason=reason,
                    track_id=display_track_id,
                    track_info=track_info,
                    track_index=track_index or None,
                    number_of_tracks=number_of_tracks or None,
                    album_location=album_location,
                )
            # Add blank line after track completion if we're in a multi-track context (album/artist/playlist)
            # Add 2 blank lines for standalone track downloads and single-track albums
            is_standalone_track_download = (hasattr(self, 'download_mode') and 
                                          self.download_mode is DownloadTypeEnum.track and
                                          track_index == 0 and number_of_tracks == 0)
            is_single_track_album = (hasattr(self, 'download_mode') and 
                                   self.download_mode is DownloadTypeEnum.album and 
                                   number_of_tracks == 1)
            is_artist_download = (hasattr(self, 'download_mode') and 
                                self.download_mode is DownloadTypeEnum.artist)
            is_individual_track_in_artist = (is_artist_download and number_of_tracks == 1)
            is_multi_track_download = (hasattr(self, 'download_mode') and 
                                     self.download_mode is DownloadTypeEnum.track and
                                     number_of_tracks > 1)
            is_playlist_download = (hasattr(self, 'download_mode') and 
                                  self.download_mode is DownloadTypeEnum.playlist)
            
            if verbose:
                if (is_standalone_track_download or is_single_track_album or 
                    is_individual_track_in_artist or is_multi_track_download):
                    # Standalone track, single-track album, individual track in artist download, 
                    # or track in multi-track download: add 2 blank lines for better visual separation
                    print()
                    print()
                elif number_of_tracks > 1:
                    if is_playlist_download:
                        # Playlist downloads: add only 1 blank line since playlist logic already adds 1
                        print()
                    else:
                        # Album downloads: add 2 blank lines for better visual separation
                        print()
                        print()
            return value

        # Ensure we can download before proceeding (triggers authentication if needed)
        if not self._ensure_can_download_or_abort('track', track_id, 'Track'):
            return return_with_blank_line(None)

        quality_tier = QualityEnum[self.global_settings['general']['download_quality'].upper()]
        codec_options = CodecOptions(
            spatial_codecs=self.global_settings['codecs']['spatial_codecs'],
            proprietary_codecs=self.global_settings['codecs']['proprietary_codecs'],
        )

        # Initialize header_drop_level with default value before try block (needed for exception handlers)
        header_drop_level = 1

        # Get track info with retry mechanism for OAuth race conditions
        # Sometimes the first request fails because OAuth authorization hasn't completed yet
        # Auth/credentials errors are not retried - fail immediately with clear message
        max_retries = 3
        retry_delay = 2  # seconds
        track_info: TrackInfo = None
        last_exception = None

        for attempt in range(max_retries):
            try:
                # Ensure extra_kwargs is always a dictionary
                safe_extra_kwargs = extra_kwargs if extra_kwargs is not None else {}
                track_info_kwargs = self._filter_kwargs_for_method(self.service.get_track_info, safe_extra_kwargs)
                track_info = self.service.get_track_info(track_id, quality_tier, codec_options, **track_info_kwargs)
                track_info = self._ensure_track_info_id(track_info, track_id)
                self._apply_album_context_to_track(track_info, safe_extra_kwargs)

                # PR #2: count failed tracks (not-streamable vs other failures).
                # Printing/failing is handled by the existing error checks below.
                if track_info.error:
                    if "is not streamable" in track_info.error:
                        self.track_not_streamable_count += 1
                        self.tracks_not_streamable.append(track_info.album_id)
                    else:
                        self.track_download_failed_count += 1
                        self.albums_with_failed_tracks.append(track_info.album_id)

                # If we got track info, break out of retry loop
                if track_info is not None:
                    break

                # Track info is None - might be OAuth race condition, retry after delay
                if attempt < max_retries - 1:
                    self.print(f'[Retry {attempt + 1}/{max_retries}] Track info unavailable for {display_track_id}, retrying in {retry_delay}s...')
                    time.sleep(retry_delay)

            except Exception as e:
                last_exception = e
                if isinstance(e, SpotifyConfigError):
                    raise
                if isinstance(e, SpotifyRateLimitDetectedError):
                    self.print(f'Could not get track info for {display_track_id}: {e}')
                    symbols = self._get_status_symbols()
                    d_print(f'=== {symbols["error"]} Track failed ===', drop_level=header_drop_level)
                    return return_with_blank_line("RATE_LIMITED")

                # Auth/credentials errors: do not retry, show message immediately
                if self._is_auth_or_credentials_error(e):
                    service_key = self._service_key()
                    msg = self._normalize_service_error_message(e)
                    if msg.startswith(f"{service_key} --> "):
                        msg = msg[len(f"{service_key} --> "):]
                    
                    if (service_key == 'applemusic' and ('Apple Music' in msg or 'cookies.txt' in msg)) or \
                       (service_key == 'beatport' and 'Beatport' in msg) or \
                       (service_key == 'deezer' and 'Deezer' in msg) or \
                       (service_key == 'qobuz' and 'Qobuz' in msg) or \
                       (service_key == 'spotify' and 'Spotify' in msg):
                        self.print(f'Could not get track info for {display_track_id}: {msg}')
                    else:
                        self.print(f'Could not get track info for {display_track_id}: {service_key} --> {msg}')
                    
                    symbols = self._get_status_symbols()
                    d_print(f'=== {symbols["error"]} Track failed ===', drop_level=header_drop_level)
                    return return_with_blank_line(None, failure_reason=msg)

                # For other exceptions, retry if we have attempts left
                if attempt < max_retries - 1:
                    err_short = type(last_exception).__name__
                    self.print(f'[Retry {attempt + 1}/{max_retries}] Error for {display_track_id} ({err_short}), retrying in {retry_delay}s...')
                    time.sleep(retry_delay)
                else:
                    service_key = self._service_key()
                    msg = self._normalize_service_error_message(e)
                    if msg.startswith(f"{service_key} --> "):
                        msg = msg[len(f"{service_key} --> "):]
                        
                    if (service_key == 'applemusic' and ('Apple Music' in msg or 'cookies.txt' in msg)) or \
                       (service_key == 'beatport' and 'Beatport' in msg) or \
                       (service_key == 'deezer' and 'Deezer' in msg) or \
                       (service_key == 'qobuz' and 'Qobuz' in msg) or \
                       (service_key == 'spotify' and 'Spotify' in msg):
                        self.print(f'Could not get track info for {display_track_id}: {msg}')
                    else:
                        self.print(f'Could not get track info for {display_track_id}: {service_key} --> {msg}')
                        
                    symbols = self._get_status_symbols()
                    d_print(f'=== {symbols["error"]} Track failed ===', drop_level=header_drop_level)
                    return return_with_blank_line(None, failure_reason=msg)

        # Check if track_info is still None after all retries
        if track_info is not None and attempt > 0:
            self.print(f'[Retry succeeded] Got track info for {display_track_id} on attempt {attempt + 1}/{max_retries}')
        if track_info is None:
            self.print(f'Track info is None for {display_track_id}. Track may be unavailable or not found.')
            symbols = self._get_status_symbols()
            d_print(f'=== {symbols["error"]} Track failed ===', drop_level=header_drop_level)
            retry_reason = f'Track info could not be retrieved: {last_exception}' if last_exception else 'Track info could not be retrieved'
            return return_with_blank_line(None, failure_reason=retry_reason)

        # Check if the service reported the track as unavailable (e.g. geo-restricted, credentials missing)
        track_error = getattr(track_info, 'error', None)
        if track_error and isinstance(track_error, str) and track_error.strip():
            err_lower = track_error.lower()
            is_credentials_error = (
                'credentials are missing' in err_lower or 'login required' in err_lower
                or 'cookies.txt' in err_lower or 'credentials are required' in err_lower
            )
            service_key = self._service_key()
            if is_credentials_error and service_key != 'service':
                msg = self._normalize_service_error_message(track_error)
                if msg.startswith(f"{service_key} --> "):
                    msg = msg[len(f"{service_key} --> "):]
                
                if (service_key == 'applemusic' and ('Apple Music' in msg or 'cookies.txt' in msg)) or \
                   (service_key == 'beatport' and 'Beatport' in msg) or \
                   (service_key == 'deezer' and 'Deezer' in msg) or \
                   (service_key == 'qobuz' and 'Qobuz' in msg) or \
                   (service_key == 'spotify' and 'Spotify' in msg):
                    self.print(f'Could not get track info for {display_track_id}: {msg}')
                else:
                    self.print(f'Could not get track info for {display_track_id}: {service_key} --> {msg}')
            else:
                self.print(f'Track unavailable: {track_error}')
            symbols = self._get_status_symbols()
            d_print(f'=== {symbols["error"]} Track failed ===', drop_level=header_drop_level)
            return return_with_blank_line(None, failure_reason=track_error)

        # For single track downloads, use no indentation for headers but keep indentation for details
        # For multi-track contexts (albums, playlists, artists), use drop_level=1 to align with "Track X/Y" line
        # For single-track albums within artist downloads, use drop_level to remove all indentation
        header_drop_level = 1
        details_indent_adjustment = 0

        # Check if this is a standalone single track download (not part of an album)
        is_standalone_track = (hasattr(self, 'download_mode') and self.download_mode is DownloadTypeEnum.track)

        if number_of_tracks == 1 and not is_standalone_track:
            # This is a single-track album within artist/album downloads, so remove all indentation for track header
            # and ensure track details have exactly 1 level of indentation (8 spaces)
            header_drop_level = indent_level  # Drop back to level 0 (no indentation)
            details_indent_adjustment = 1 - indent_level  # Ensure exactly 1 level of indentation for details
            # Debug: Force 1 level of indentation for single-track album details
            if indent_level == 0:
                details_indent_adjustment = 1  # Force 1 level if starting from 0
        elif is_standalone_track:
            # This is a standalone single track download - use no indentation for header but add indentation for details
            header_drop_level = indent_level  # Drop back to level 0 (no indentation) for header
            details_indent_adjustment = 1 - indent_level  # Ensure exactly 1 level of indentation for details
        elif number_of_tracks > 1:
            # This is a multi-track context (album/artist/playlist) - ensure track details have exactly 1 level of indentation
            details_indent_adjustment = 1 - indent_level  # Adjust to get exactly 1 level of indentation

        d_print(f'=== Downloading track {track_info.name} ({display_track_id}) ===', drop_level=header_drop_level)

        # Temporarily adjust indent level for track details in single-track albums
        if details_indent_adjustment != 0:
            self.set_indent_number(indent_level + details_indent_adjustment)
        
        # Format and display track information in a user-friendly way
        # Artist display matching search results (standardized separator: , )
        if track_info.artists:
            # Always use a comma and space for the console output for better readability
            artists_display = ", ".join(map(str, track_info.artists))
            # Just show the artist list without IDs, matching user preference
            d_print(f'Artist: {artists_display}')
        
        # Release year
        if track_info.release_year:
            d_print(f'Release year: {track_info.release_year}')
        
        # Duration in formatted time
        if track_info.duration:
            formatted_duration = beauty_format_seconds(track_info.duration)
            d_print(f'Duration: {formatted_duration}')
        
        # Platform/Service name
        if self.service_name and hasattr(self.module_settings[self.service_name], 'service_name'):
            colored_platform = get_colored_platform_name(self.module_settings[self.service_name].service_name)
            d_print(f'Platform: {colored_platform}')
        
        # Codec with combined quality information
        codec_info = []
        if track_info.codec:
            codec_name = track_info.codec.name if hasattr(track_info.codec, 'name') else str(track_info.codec).replace('CodecEnum.', '')

            # For Atmos, show uniform information as requested
            if codec_name == 'EAC3':
                codec_info.append('Codec: Dolby Atmos (EAC3 JOC)')
                codec_info.append('bitrate: 768kbps')
                codec_info.append('channels: 5.1')
                codec_info.append('sample rate: 48kHz')
            else:
                # For other services and non-Atmos codecs, use actual track info
                codec_info.append(f'Codec: {codec_name}')

                if track_info.bitrate:
                    codec_info.append(f'bitrate: {track_info.bitrate}kbps')
                if track_info.bit_depth:
                    codec_info.append(f'bit depth: {track_info.bit_depth}bit')
                if track_info.sample_rate:
                    codec_info.append(f'sample rate: {track_info.sample_rate}kHz')

            d_print(', '.join(codec_info))

        # Playlist index vs album track number (see formatting.use_playlist_position)
        self._apply_track_index_to_tags(track_info, track_index, number_of_tracks)

        # Create track location
        if not album_location:
            # For single track downloads, use the base path
            album_location = self._platform_base_path()
        track_location = self._create_track_location(album_location, track_info, extra_kwargs=extra_kwargs)

        # Retried tracks (issue #96): remove any stale/partial/untagged file from the
        # previous failed attempt so the retry always downloads and tags from scratch.
        if force_redownload:
            self._force_remove_track_file(track_location)

        # Merge-mode dedup: when merging same-name editions, skip tracks that already
        # exist with the same duration and rename same-name/different-duration tracks.
        resolved_location = self._resolve_track_filename_conflict(track_location, track_info)
        if resolved_location is None:
            d_print('Track already exists (duplicate edition)')
            if m3u_playlist:
                self._add_track_m3u_playlist(m3u_playlist, track_info, track_location)
            if details_indent_adjustment != 0:
                self.set_indent_number(indent_level)
            symbols = self._get_status_symbols()
            d_print(f'=== {symbols["skip"]} Track skipped ===', drop_level=header_drop_level)
            self.track_skipped_count += 1
            return return_with_blank_line("SKIPPED")
        track_location = resolved_location

        # Ensure parent directory exists for custom single path formats that include subfolders.
        track_parent_dir = os.path.dirname(track_location)
        if track_parent_dir:
            os.makedirs(track_parent_dir, exist_ok=True)

        # Single-track album downloads should save external album files in the same folder as the track.
        if album_info_for_single and track_parent_dir:
            single_album_path = track_parent_dir if track_parent_dir.endswith('/') else track_parent_dir + '/'
            if album_info_for_single.booklet_url and not os.path.exists(single_album_path + 'Booklet.pdf'):
                self.print('Downloading booklet')
                download_file(album_info_for_single.booklet_url, single_album_path + 'Booklet.pdf')
            self._download_album_files(single_album_path, album_info_for_single)


        # PR #4: M3U-only mode - generate playlist file without downloading audio
        m3u_only = self.global_settings['playlist'].get('m3u_only', False)
        is_playlist_ctx = hasattr(self, 'download_mode') and self.download_mode is DownloadTypeEnum.playlist
        if m3u_only and is_playlist_ctx:
            if m3u_playlist:
                self._add_track_m3u_playlist(m3u_playlist, track_info, track_location)
            if details_indent_adjustment != 0:
                self.set_indent_number(indent_level)
            symbols = self._get_status_symbols()
            d_print(f'=== {symbols["skip"]} M3U only ===', drop_level=header_drop_level)
            return return_with_blank_line("SKIPPED")

        if self._skip_existing_files_enabled() and os.path.exists(track_location):
            if self._existing_file_is_stale(track_location, track_info):
                # Re-verify by duration: a stale/untagged leftover (e.g. from an older
                # version) is removed and re-downloaded below so its tags are refreshed.
                d_print('Existing file duration mismatch - re-downloading to refresh tags')
                self._force_remove_track_file(track_location)
            else:
                d_print(f'Track file already exists')
                # PR #4: skipped tracks must still appear in the M3U
                if m3u_playlist:
                    self._add_track_m3u_playlist(m3u_playlist, track_info, track_location)

                # Restore original indent level if it was adjusted before printing completion message
                if details_indent_adjustment != 0:
                    self.set_indent_number(indent_level)
                
                symbols = self._get_status_symbols()
                d_print(f'=== {symbols["skip"]} Track skipped ===', drop_level=header_drop_level)
                self.track_skipped_count += 1

                return return_with_blank_line("SKIPPED")

        # Audio is downloaded below - lyrics now handled after tagging to ensure they are fetched

        # Download audio
        try:
            # Check if track_info has download_extra_kwargs (like TIDAL)
            if hasattr(track_info, 'download_extra_kwargs') and track_info.download_extra_kwargs:
                download_info: TrackDownloadInfo = self.service.get_track_download(**track_info.download_extra_kwargs)
            else:
                # Try the full signature first (for modules that support it)
                # Ensure extra_kwargs is always a dictionary
                safe_extra_kwargs = extra_kwargs if extra_kwargs is not None else {}
                download_kwargs = self._filter_kwargs_for_method(self.service.get_track_download, safe_extra_kwargs)
                download_info: TrackDownloadInfo = self.service.get_track_download(track_id, quality_tier, codec_options, **download_kwargs)
        except SpotifyRateLimitDetectedError as e:
            d_print(f'Rate limit detected for {display_track_id}')
            symbols = self._get_status_symbols()
            d_print(f'=== {symbols["error"]} Track failed ===', drop_level=header_drop_level)
            # Restore original indent level if it was adjusted
            if details_indent_adjustment != 0:
                self.set_indent_number(indent_level)
            return return_with_blank_line("RATE_LIMITED")
        except Exception as e:
            # Check for Apple Music errors that should be retried
            error_str = str(e)
            if (self.service_name.lower() == 'applemusic' and
                (('failureType":"5002"' in error_str or '"failureType": "5002"' in error_str) or
                 ('status code 404' in error_str and 'Resource Not Found' in error_str))):
                if 'status code 404' in error_str:
                    d_print(f'Apple Music error: Track not found (404)')
                    # Return specific error message for Apple Music 404 (track unavailable)
                    symbols = self._get_status_symbols()
                    d_print(f'=== {symbols["error"]} Track failed ===', drop_level=header_drop_level)
                    # Restore original indent level if it was adjusted
                    if details_indent_adjustment != 0:
                        self.set_indent_number(indent_level)
                    return return_with_blank_line("This song is unavailable.")
                else:
                    d_print(f'Apple Music temporary error (5002)')
                    symbols = self._get_status_symbols()
                    d_print(f'=== {symbols["error"]} Track failed ===', drop_level=header_drop_level)
                    # Restore original indent level if it was adjusted
                    if details_indent_adjustment != 0:
                        self.set_indent_number(indent_level)
                    return return_with_blank_line("RATE_LIMITED")  # Reuse the rate limit retry mechanism
            # Check for rate limit in error message as a fallback
            elif "Rate limit suspected" in error_str:
                d_print(f'Rate limit detected for {display_track_id} (message-based detection)')
                symbols = self._get_status_symbols()
                d_print(f'=== {symbols["error"]} Track failed ===', drop_level=header_drop_level)
                # Restore original indent level if it was adjusted
                if details_indent_adjustment != 0:
                    self.set_indent_number(indent_level)
                return return_with_blank_line("RATE_LIMITED")
            # If it's a TypeError, try the fallback approach
            if isinstance(e, TypeError):
                # Fallback for modules with simpler signatures
                # Most get_track_download methods only accept track_id and quality_tier
                try:
                    download_info: TrackDownloadInfo = self.service.get_track_download(track_id, quality_tier)
                except SpotifyRateLimitDetectedError as fallback_e:
                    d_print(f'Rate limit detected for {display_track_id}')
                    symbols = self._get_status_symbols()
                    d_print(f'=== {symbols["error"]} Track failed ===', drop_level=header_drop_level)
                    # Restore original indent level if it was adjusted
                    if details_indent_adjustment != 0:
                        self.set_indent_number(indent_level)
                    return return_with_blank_line("RATE_LIMITED")
                except Exception as fallback_e:
                    # Check if this is a rate limit error even in the fallback
                    if isinstance(fallback_e, SpotifyRateLimitDetectedError):
                        d_print(f'Rate limit detected for {display_track_id}')
                        symbols = self._get_status_symbols()
                        d_print(f'=== {symbols["error"]} Track failed ===', drop_level=header_drop_level)
                        # Restore original indent level if it was adjusted
                        if details_indent_adjustment != 0:
                            self.set_indent_number(indent_level)
                        return return_with_blank_line("RATE_LIMITED")
                    # Check for Apple Music errors that should be retried
                    fallback_error_str = str(fallback_e)
                    if (self.service_name.lower() == 'applemusic' and
                        (('failureType":"5002"' in fallback_error_str or '"failureType": "5002"' in fallback_error_str) or
                         ('status code 404' in fallback_error_str and 'Resource Not Found' in fallback_error_str))):
                        if 'status code 404' in fallback_error_str:
                            d_print(f'Apple Music error: Track not found (404)')
                            # Return specific error message for Apple Music 404 (track unavailable)
                            symbols = self._get_status_symbols()
                            d_print(f'=== {symbols["error"]} Track failed ===', drop_level=header_drop_level)
                            # Restore original indent level if it was adjusted
                            if details_indent_adjustment != 0:
                                self.set_indent_number(indent_level)
                            return return_with_blank_line("This song is unavailable.")
                        else:
                            d_print(f'Apple Music temporary error (5002)')
                            symbols = self._get_status_symbols()
                            d_print(f'=== {symbols["error"]} Track failed ===', drop_level=header_drop_level)
                            # Restore original indent level if it was adjusted
                            if details_indent_adjustment != 0:
                                self.set_indent_number(indent_level)
                            return return_with_blank_line("RATE_LIMITED")  # Reuse the rate limit retry mechanism
                    # Also check for rate limit in error message as a fallback
                    elif "Rate limit suspected" in fallback_error_str:
                        d_print(f'Rate limit detected for {display_track_id} (message-based detection)')
                        symbols = self._get_status_symbols()
                        d_print(f'=== {symbols["error"]} Track failed ===', drop_level=header_drop_level)
                        # Restore original indent level if it was adjusted
                        if details_indent_adjustment != 0:
                            self.set_indent_number(indent_level)
                        return return_with_blank_line("RATE_LIMITED")
                    # Extract a concise error message
                    error_msg = str(fallback_e)
                    if 'status code 404' in error_msg:
                        d_print(f'Track not found (404)')
                        # Return specific error message for 404 (track unavailable)
                        symbols = self._get_status_symbols()
                        d_print(f'=== {symbols["error"]} Track failed ===', drop_level=header_drop_level)
                        # Restore original indent level if it was adjusted
                        if details_indent_adjustment != 0:
                            self.set_indent_number(indent_level)
                        return return_with_blank_line("This song is unavailable.")
                    elif 'status code' in error_msg:
                        # Extract just the status code
                        import re
                        status_match = re.search(r'status code (\d+)', error_msg)
                        if status_match:
                            d_print(f'Request failed (status {status_match.group(1)})')
                        else:
                            d_print(f'Request failed')
                    else:
                        simplified_error = simplify_error_message(error_msg)
                        if getattr(self, 'full_settings', {}).get('global', {}).get('advanced', {}).get('debug_mode'):
                            d_print(f'Original error: {error_msg}')
                        if simplified_error.startswith("Apple Music:") or "local decryption service" in simplified_error.lower() or "Use Wrapper" in simplified_error:
                            d_print(simplified_error)
                        else:
                            d_print(f'Download failed: {simplified_error}')
                    symbols = self._get_status_symbols()
                    d_print(f'=== {symbols["error"]} Track failed ===', drop_level=header_drop_level)
                    # Restore original indent level if it was adjusted
                    if details_indent_adjustment != 0:
                        self.set_indent_number(indent_level)
                    return return_with_blank_line(None, failure_reason=error_msg)
            else:
                # For non-TypeError exceptions, extract concise error message
                error_msg = str(e)
                if 'status code 404' in error_msg:
                    d_print(f'Track not found (404)')
                    # Return specific error message for 404 (track unavailable)
                    symbols = self._get_status_symbols()
                    d_print(f'=== {symbols["error"]} Track failed ===', drop_level=header_drop_level)
                    # Restore original indent level if it was adjusted
                    if details_indent_adjustment != 0:
                        self.set_indent_number(indent_level)
                    return return_with_blank_line("This song is unavailable.")
                elif 'status code' in error_msg:
                    # Extract just the status code
                    import re
                    status_match = re.search(r'status code (\d+)', error_msg)
                    if status_match:
                        d_print(f'Request failed (status {status_match.group(1)})')
                    else:
                        d_print(f'Request failed')
                else:
                    simplified_error = simplify_error_message(error_msg)
                    if getattr(self, 'full_settings', {}).get('global', {}).get('advanced', {}).get('debug_mode'):
                        d_print(f'Original error: {error_msg}')
                    if simplified_error.startswith("Apple Music:") or "local decryption service" in simplified_error.lower() or "Use Wrapper" in simplified_error:
                        d_print(simplified_error)
                    else:
                        d_print(f'Download failed: {simplified_error}')
                symbols = self._get_status_symbols()
                d_print(f'=== {symbols["error"]} Track failed ===', drop_level=header_drop_level)
                # Restore original indent level if it was adjusted
                if details_indent_adjustment != 0:
                    self.set_indent_number(indent_level)
                return return_with_blank_line(None, failure_reason=error_msg)
        if not download_info:
            d_print(f'No download info available')
            symbols = self._get_status_symbols()
            d_print(f'=== {symbols["error"]} Track failed ===', drop_level=header_drop_level)
            # Restore original indent level if it was adjusted
            if details_indent_adjustment != 0:
                self.set_indent_number(indent_level)
            return return_with_blank_line(None, failure_reason='No download info available')

        # Use actual container when module converts (e.g. Tidal Atmos AC4 -> FLAC)
        if getattr(download_info, 'different_codec', None):
            track_location = self._create_track_location(album_location, track_info, override_codec=download_info.different_codec, extra_kwargs=extra_kwargs)
            if force_redownload:
                self._force_remove_track_file(track_location)
            resolved_location = self._resolve_track_filename_conflict(track_location, track_info)
            if resolved_location is None:
                d_print('Track already exists (duplicate edition)')
                if m3u_playlist:
                    self._add_track_m3u_playlist(m3u_playlist, track_info, track_location)
                if details_indent_adjustment != 0:
                    self.set_indent_number(indent_level)
                symbols = self._get_status_symbols()
                d_print(f'=== {symbols["skip"]} Track skipped ===', drop_level=header_drop_level)
                self.track_skipped_count += 1
                return return_with_blank_line("SKIPPED")
            track_location = resolved_location
            if self._skip_existing_files_enabled() and os.path.exists(track_location):
                if self._existing_file_is_stale(track_location, track_info):
                    d_print('Existing file duration mismatch - re-downloading to refresh tags')
                    self._force_remove_track_file(track_location)
                else:
                    d_print(f'Track file already exists')
                    # PR #4: skipped tracks must still appear in the M3U
                    if m3u_playlist:
                        self._add_track_m3u_playlist(m3u_playlist, track_info, track_location)
                    if details_indent_adjustment != 0:
                        self.set_indent_number(indent_level)
                    symbols = self._get_status_symbols()
                    d_print(f'=== {symbols["skip"]} Track skipped ===', drop_level=header_drop_level)
                    self.track_skipped_count += 1
                    return return_with_blank_line("SKIPPED")

        self._prepare_track_download_path(track_location)

        self._apply_tidal_inter_track_pacing()
        d_print('Downloading audio...')
        try:
            final_location = download_file(
                download_info.file_url,
                track_location,
                headers=download_info.file_url_headers,
                enable_progress_bar=self.global_settings['general'].get('progress_bar', False) and verbose,
                indent_level=self.indent_number,
                skip_if_exists=self._skip_existing_files_enabled(),
            ) if download_info.download_type is DownloadEnum.URL else shutil.move(download_info.temp_file_path, track_location)
            
            
        except Exception as download_e:
            d_print(f'Download failed with exception: {download_e}')
            symbols = self._get_status_symbols()
            d_print(f'=== {symbols["error"]} Track failed ===', drop_level=header_drop_level)
            # Restore original indent level if it was adjusted
            if details_indent_adjustment != 0:
                self.set_indent_number(indent_level)
            return return_with_blank_line(None, failure_reason=str(download_e))

        if not final_location:
            d_print(f'Failed to download track {track_id}')
            symbols = self._get_status_symbols()
            d_print(f'=== {symbols["error"]} Track failed ===', drop_level=header_drop_level)
            # Restore original indent level if it was adjusted
            if details_indent_adjustment != 0:
                self.set_indent_number(indent_level)
            return return_with_blank_line(None, failure_reason='Download produced no file')

        # Validate file size to catch corrupted downloads (fixed 100KB threshold)
        try:
            file_size = os.path.getsize(final_location)
            min_file_size = 100 * 1024  # 100KB threshold

            if file_size < min_file_size:
                d_print(f'Downloaded file is suspiciously small ({file_size:,} bytes, expected >{min_file_size:,} bytes)')
                d_print(f'File likely corrupted at source - removing incomplete download')

                # Remove the corrupted file
                try:
                    os.remove(final_location)
                except:
                    pass

                # Restore original indent level if it was adjusted before printing completion message
                if details_indent_adjustment != 0:
                    self.set_indent_number(indent_level)

                symbols = self._get_status_symbols()
                d_print(f'=== {symbols["error"]} Track failed (corrupted source) ===', drop_level=header_drop_level)
                return return_with_blank_line(None, failure_reason=f'Downloaded file suspiciously small ({file_size:,} bytes)')

        except OSError as e:
            d_print(f'Could not check file size: {e}')
            # Continue with download process even if size check fails

        # Download artwork only if needed (for embedding or external saving)
        artwork_path = ''
        needs_artwork = (self.global_settings['covers']['embed_cover'] or 
                        self.global_settings['covers']['save_external'])
        
        if track_info.cover_url and needs_artwork:
            d_print('Downloading artwork...')
            try:
                artwork_path = self.create_temp_filename()
                download_file(track_info.cover_url, artwork_path, artwork_settings=self._get_artwork_settings(), indent_level=self.indent_number)
            except Exception:
                artwork_path = ''  # Continue without artwork if download fails

        # Do conversion BEFORE tagging (like old version)
        conversion_result = self._convert_file_if_needed(final_location, track_info, d_print)
        converted_location, old_track_location, old_container = conversion_result
        if converted_location and converted_location != final_location:
            final_location = converted_location

        # Tag file based on old version logic
        try:
            # Fetch additional metadata (lyrics, credits)
            self._fetch_metadata(track_info)

            # Determine container from actual file extension (after potential conversion)
            file_extension = os.path.splitext(final_location)[1].lower()
            container_map = {
                '.flac': ContainerEnum.flac,
                '.mp3': ContainerEnum.mp3,
                '.m4a': ContainerEnum.m4a,
                '.opus': ContainerEnum.opus,
                '.ogg': ContainerEnum.ogg,
                '.wav': ContainerEnum.wav,
                '.aiff': ContainerEnum.aiff,
                '.ac4': ContainerEnum.ac4,
                '.ac3': ContainerEnum.ac3,
                '.eac3': ContainerEnum.eac3,
                '.mp4': ContainerEnum.mp4,
                '.webm': ContainerEnum.webm
            }
            container = container_map.get(file_extension, ContainerEnum.flac)
            
            
            # Get embedded lyrics based on settings:
            # prefer synced lyrics when explicitly enabled, otherwise use plain lyrics.
            lyrics_settings = self.global_settings.get('lyrics', {})
            if lyrics_settings.get('embed_lyrics', True):
                if lyrics_settings.get('embed_synced_lyrics', False):
                    embedded_lyrics = (
                        getattr(track_info, 'synced_lyrics', None)
                        or getattr(track_info, 'lyrics', None)
                        or ''
                    )
                else:
                    embedded_lyrics = getattr(track_info, 'lyrics', None) or ''
            else:
                embedded_lyrics = ''
            
            # Get credits list (populated by _fetch_metadata if found)
            credits_list = getattr(track_info, 'credits_list', [])
            
            # Check if container supports tagging
            tagging_supported_containers = [ContainerEnum.flac, ContainerEnum.mp3, ContainerEnum.m4a, ContainerEnum.ogg, ContainerEnum.opus, ContainerEnum.webm]
            
            if container in tagging_supported_containers:
                # Tag the converted file - only pass artwork_path if embed_cover is enabled
                embed_artwork_path = artwork_path if self.global_settings['covers']['embed_cover'] else None
                meta_sep = self.global_settings['formatting'].get('metadata_separator', ', ')
                split_meta = self.global_settings['formatting'].get('split_metadata', False)
                enable_zfill = self.global_settings['formatting'].get('enable_zfill', False)
                tag_file(final_location, embed_artwork_path, track_info, credits_list, embedded_lyrics, container, metadata_separator=meta_sep, split_metadata=split_meta, enable_zfill=enable_zfill, service_name=self._service_display_name())
            else:
                pass  # Skip tagging for unsupported containers like WAV

            # Save synced lyrics (or plain lyrics fallback) as .lrc if enabled
            if self.global_settings.get('lyrics', {}).get('save_synced_lyrics', True):
                synced_lyrics = getattr(track_info, 'synced_lyrics', None)
                # Fallback to plain lyrics if synced ones are missing, so the user gets a file as expected
                lyrics_to_save = synced_lyrics or getattr(track_info, 'lyrics', None)
                if lyrics_to_save:
                    lrc_path = os.path.splitext(final_location)[0] + '.lrc'
                    try:
                        with open(lrc_path, 'w', encoding='utf-8') as f:
                            f.write(lyrics_to_save)
                    except Exception:
                        pass # Silently fail for lyrics saving
            
            # Also tag the original file if it was kept (matching old version exactly)
            if old_track_location and old_container:
                if old_container in tagging_supported_containers:
                    embed_artwork_path = artwork_path if self.global_settings['covers']['embed_cover'] else None
                    meta_sep = self.global_settings['formatting'].get('metadata_separator', ', ')
                    split_meta = self.global_settings['formatting'].get('split_metadata', False)
                    tag_file(old_track_location, embed_artwork_path, track_info, credits_list, embedded_lyrics, old_container, metadata_separator=meta_sep, split_metadata=split_meta, enable_zfill=enable_zfill, service_name=self._service_display_name())
                else:
                    pass  # Skip tagging for unsupported containers
            
            if m3u_playlist:
                self._add_track_m3u_playlist(m3u_playlist, track_info, final_location)

            # Restore original indent level if it was adjusted before printing completion message
            if details_indent_adjustment != 0:
                self.set_indent_number(indent_level)

            symbols = self._get_status_symbols()
            d_print(f'=== {symbols["success"]} Track completed ===', drop_level=header_drop_level)
            self.track_download_count += 1

            # Clean up temporary artwork file
            if artwork_path and os.path.exists(artwork_path):
                try:
                    os.remove(artwork_path)
                except OSError:
                    pass  # Ignore cleanup errors

            return return_with_blank_line(final_location)
        except Exception as e:
            # If tagging fails, treat it as a failed download for concurrent download tracking
            d_print(f'Tagging failed: {e}')
            
            # Restore original indent level if it was adjusted before printing completion message
            if details_indent_adjustment != 0:
                self.set_indent_number(indent_level)
            
            symbols = self._get_status_symbols()
            d_print(f'=== {symbols["error"]} Track failed ===', drop_level=header_drop_level)

            # Clean up temporary artwork file even on failure
            if artwork_path and os.path.exists(artwork_path):
                try:
                    os.remove(artwork_path)
                except OSError:
                    pass  # Ignore cleanup errors

            return return_with_blank_line(None, failure_reason=f'Tagging failed: {e}')  # Return None to indicate failure for concurrent download tracking

    def _convert_file_if_needed(self, file_path, track_info, d_print):
        """Convert file based on codec_conversions settings - based on old working version"""
        try:
            # Parse the conversion table entry-by-entry so one bad row can't disable the rest.
            try:
                raw_conversions = self.global_settings['codec_conversion']['codec_conversions']
            except (KeyError, TypeError):
                raw_conversions = None

            conversions = {}
            if raw_conversions is None:
                return (file_path, None, None)  # Not configured — nothing to convert
            if not isinstance(raw_conversions, dict):
                print('        Warning: codec_conversions setting is not a dictionary, skipping conversions')
                return (file_path, None, None)

            valid_names = ', '.join(e.name.lower() for e in CodecEnum if e.name != 'NONE')
            for source_codec, target_codec in raw_conversions.items():
                try:
                    conversions[CodecEnum[str(source_codec).upper()]] = CodecEnum[str(target_codec).upper()]
                except KeyError:
                    bad = source_codec if str(source_codec).upper() not in CodecEnum.__members__ else target_codec
                    print(f'        Warning: ignoring invalid codec conversion "{source_codec} -> {target_codec}": '
                          f'"{bad}" is not a recognized codec (valid: {valid_names})')

            if not conversions:
                return (file_path, None, None)  # Return tuple like old version
            
            
            # Use track_info.codec (which is already a CodecEnum) to check for conversions
            codec = track_info.codec
            
            if codec not in conversions:
                return (file_path, None, None)  # Return tuple like old version
            
            new_codec = conversions[codec]
            if codec == new_codec:
                return (file_path, None, None)  # No conversion needed
            
            # Get codec data for old and new codecs
            old_codec_data = codec_data[codec]
            new_codec_data = codec_data[new_codec]
            
            # Always print conversion status, even when verbose=False
            print(f'        Converting {old_codec_data.pretty_name} to {new_codec_data.pretty_name}...')
            
            # Check for spatial formats (skip conversion)
            if old_codec_data.spatial or new_codec_data.spatial:
                print('        Warning: converting spatial formats is not allowed, skipping')
                return (file_path, None, None)
            
            # Check for undesirable conversions (fixed logic but matching old version behavior)
            enable_undesirable = self.global_settings.get('codec_conversion', {}).get('enable_undesirable_conversions', False)
            if not old_codec_data.lossless and new_codec_data.lossless and not enable_undesirable:
                print('        Warning: Undesirable lossy-to-lossless conversion detected, skipping')
                return (file_path, None, None)
            # Note: lossy-to-lossy conversions are allowed by default (old version had a bug that made this always allowed)
            
            # Warn about undesirable conversions but continue (matching old version)
            if not old_codec_data.lossless and new_codec_data.lossless:
                print('        Warning: Undesirable lossy-to-lossless conversion')
            elif not old_codec_data.lossless and not new_codec_data.lossless:
                print('        Warning: Undesirable lossy-to-lossy conversion')
            
            # Get conversion flags
            try:
                conversion_flags = {CodecEnum[k.upper()]:v for k,v in self.global_settings['codec_conversion']['conversion_flags'].items()}
            except:
                conversion_flags = {}
                print('        Warning: conversion_flags setting is invalid, using defaults')
            
            conv_flags = conversion_flags[new_codec] if new_codec in conversion_flags else {}
            
            # Create temp file and final output path (matching old version exactly)
            temp_track_location = f'{self.create_temp_filename()}.{new_codec_data.container.name}'
            file_path_without_ext = os.path.splitext(file_path)[0]
            new_track_location = f'{file_path_without_ext}.{new_codec_data.container.name}'
            

            
            # Build FFmpeg stream (matching old version exactly)
            import ffmpeg
            from ffmpeg import Error
            import re
            import shutil
            
            # Get custom ffmpeg path from settings
            ffmpeg_path = self.global_settings.get('codec_conversion', {}).get('ffmpeg_path', 'ffmpeg')
            if not ffmpeg_path or ffmpeg_path.strip() == '':
                ffmpeg_path = 'ffmpeg'
            
            import platform
            import subprocess as sp
            
            # Helper to test if an ffmpeg path works
            def test_ffmpeg(path):
                try:
                    result = sp.run([path, '-version'], capture_output=True, timeout=3)
                    return result.returncode == 0
                except:
                    return False
            
            # Try the configured path first, then fallbacks on macOS
            original_ffmpeg_path = ffmpeg_path
            if platform.system() == 'Darwin':
                if not test_ffmpeg(ffmpeg_path):
                    # Try common macOS ffmpeg locations as fallback
                    fallback_paths = [
                        '/usr/local/bin/ffmpeg',      # Homebrew Intel
                        '/opt/homebrew/bin/ffmpeg',   # Homebrew Apple Silicon
                        'ffmpeg'                       # System PATH
                    ]
                    for fallback in fallback_paths:
                        if fallback != ffmpeg_path and test_ffmpeg(fallback):
                            print(f'        [FFmpeg] Using fallback: {fallback}')
                            ffmpeg_path = fallback
                            break
            
            # Debug: print the ffmpeg path being used
            if self.global_settings.get('advanced', {}).get('debug_mode', False):
                print(f'        [Debug] Using FFmpeg path: {ffmpeg_path}')
            
            stream = ffmpeg.input(file_path, hide_banner=None, y=None)
            
            try:
                # Map codec names to FFmpeg codec names
                ffmpeg_codec_map = {
                    'wav': 'pcm_s16le',  # WAV needs PCM codec
                    'flac': 'flac',
                    'mp3': 'mp3',
                    'aac': 'aac',
                    'vorbis': 'vorbis',
                    'alac': 'alac',
                    'opus': 'opus'
                }
                ffmpeg_codec = ffmpeg_codec_map.get(new_codec.name.lower(), new_codec.name.lower())
                
                # Use the old version's approach: audio codec + ignore video streams
                stream.output(
                    temp_track_location,
                    acodec=ffmpeg_codec,
                    vn=None,  # Ignore video stream (this is key!)
                    **conv_flags,
                    loglevel='error'
                ).run(cmd=ffmpeg_path, capture_stdout=True, capture_stderr=True)
            except Error as e:
                error_msg = e.stderr.decode('utf-8')
                # Handle experimental encoder fallback (from old version)
                encoder = re.search(r"(?<=non experimental encoder ')[^']+", error_msg)
                if encoder:
                    try:
                        stream.output(
                            temp_track_location,
                            acodec=encoder.group(0),
                            vn=None,  # Ignore video stream here as well
                            **conv_flags,
                            loglevel='error'
                        ).run(cmd=ffmpeg_path, capture_stdout=True, capture_stderr=True)
                    except Error as e2:
                        raise Exception(f'ffmpeg error converting to {ffmpeg_codec}:\n{e2.stderr.decode("utf-8")}')
                else:
                    raise Exception(f'ffmpeg error converting to {ffmpeg_codec}:\n{error_msg}')
            
            # Handle file management (matching old version exactly)
            keep_original = self.global_settings.get('codec_conversion', {}).get('conversion_keep_original', False)
            old_track_location, old_container = None, None
            
            # Remove original if output path is the same (matching old version logic)
            if file_path == new_track_location:
                silentremove(file_path)
                # just needed so it won't get deleted
                file_path = temp_track_location
            
            # Move temp file to final location
            shutil.move(temp_track_location, new_track_location)
            silentremove(temp_track_location)
            
            # Handle keeping original (matching old version exactly)
            if keep_original:
                old_track_location = file_path
                old_container = codec_data[codec].container  # Original container
            else:
                silentremove(file_path)
            
            print(f'        ✅ Conversion completed: {os.path.basename(new_track_location)}')
            
            # Return tuple: (new_location, old_location_if_kept, old_container_if_kept)
            return (new_track_location, old_track_location, old_container)
            
        except Exception as e:
            # Check if it's an FFmpeg-related error and provide user-friendly message
            error_str = str(e)
            if any(indicator in error_str.lower() for indicator in [
                'winerror 2', 'errno 2', 'no such file or directory', 
                'het systeem kan het opgegeven bestand niet vinden',
                'file not found', 'ffmpeg', 'executable not found',
                'operation not permitted', 'permission denied'
            ]):
                print(f'        ❌ Conversion error: FFmpeg was not found or is misconfigured. This is required for audio conversion.')
                print(f'        💡 Solution: Install FFmpeg or set the path in Settings > Global > Advanced > FFmpeg Path')
                import platform
                if platform.system() == 'Darwin':
                    print(f'        💡 macOS: Install via Homebrew: brew install ffmpeg')
                elif platform.system() == 'Linux':
                    print(f'        💡 Linux: Install via package manager:')
                    print(f'           Ubuntu/Debian: sudo apt install ffmpeg')
                    print(f'           Fedora: sudo dnf install ffmpeg')
                    print(f'           Arch: sudo pacman -S ffmpeg')
            else:
                print(f'        ❌ Conversion error: {e}')
            return (file_path, None, None)  # Return tuple like old version

    def _get_artwork_settings(self, module_name = None, is_external = False):
        if not module_name:
            module_name = self.service_name
        covers = self.global_settings.get('covers', {})
        save_original = bool(covers.get('save_original_cover_size', False))
        return {
            # PR #2: modules that explicitly declare needs_cover_resize always get
            # resized covers; otherwise honor the save_original_cover_size setting.
            'should_resize': (not save_original) or ModuleFlags.needs_cover_resize in self.module_settings[module_name].flags,
            'resolution': self.global_settings['covers']['external_resolution'] if is_external else self.global_settings['covers']['main_resolution'],
            'compression': self.global_settings['covers']['external_compression'] if is_external else self.global_settings['covers']['main_compression'],
            'format': self.global_settings['covers']['external_format'] if is_external else 'jpg'
        }
