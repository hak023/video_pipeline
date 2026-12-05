"""재생 중 브라우저가 받은 미디어 바이트를 CDP Network 이벤트로 저장한다.

기존 요청은 가로채거나 변경하지 않는다. CDP 스트림 연결이 실패하면 플레이어 프레임에서
별도의 범위 요청을 시도한다.
"""
from __future__ import annotations

import base64
import json
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from diagnostics import log_event, mask_text, mask_url, sanitize
from progress import log

MEDIA_EXTENSIONS = (".m3u8", ".mpd", ".mp4", ".m4v", ".webm", ".ts", ".m4s", ".aac")
MEDIA_TYPES = (
    "video/",
    "audio/",
    "application/vnd.apple.mpegurl",
    "application/x-mpegurl",
    "application/dash+xml",
    "video/mp2t",
    "application/mp2t",
)
_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
# Fetch interception pauses media responses. Keep the tap implementation available,
# but do not use it in the normal browser capture path.
ENABLE_CDP_MEDIA_TAP = False
BROWSER_FALLBACK_CHUNK_BYTES = 1024 * 1024
# 큰 응답의 getResponseBody 는 Chrome 이 본문 전체를 base64 JSON 한 덩어리로 만들어 브라우저와 CDP 를 오래 막는다.
CDP_BODY_MAX_BYTES = 16 * 1024 * 1024
# 직접 다운로드가 읽기 오류로 끊기면 받은 위치부터 이어 받는다.
DIRECT_RESUME_ATTEMPTS = 3
# 직접 다운로드가 아직 접속 중일 때 CDP 스트림을 미루는 한도.
# Chrome 은 응답이 커지면 스트림 시작 전 버퍼를 버리므로(실측 15MB 까지 유지, 30MB 에서 폐기) 그 전에 시작한다.
DEFER_PENDING_MAX_BYTES = 8 * 1024 * 1024
# 조립할 때 0 으로 채워 넘어가는 누락 구간의 최대 크기. 이보다 큰 구간이 남으면 조립하지 않는다.
ASSEMBLE_PAD_MAX_BYTES = 512 * 1024
# 누락 구간을 직접 요청할 때 한 번에 받는 크기.
GAP_FILL_CHUNK_BYTES = 10 * 1024 * 1024
# 같은 주소가 이 횟수만큼 실패하면 그 주소로는 더 요청하지 않는다. 아래 상태 코드는 한 번이면 충분하다.
GAP_FILL_URL_ATTEMPTS = 2
GAP_FILL_REJECTED_STATUS = (401, 403, 404, 410)
# 요청이나 본문 수신이 이 시간 안에 있었던 요청만 지금 받는 중으로 본다.
# 끝났다는 이벤트 없이 사라진 요청(프레임 재로드 등)을 수신 중으로 세지 않기 위해서다.
STREAM_ACTIVE_SECONDS = 30.0
# 누락 구간을 미디어 프레임 안에서 받을 때 한 번에 요청하는 크기와, 한 번 호출에 쓰는 시간.
# 프레임 안의 요청은 플레이어와 같은 서비스워커를 거치므로, 파이썬 직접 요청이 거절되는 서버에서도 받을 수 있다.
FRAME_FETCH_CHUNK_BYTES = 2 * 1024 * 1024
FRAME_FILL_SECONDS = 6.0
# 같은 주소의 프레임 요청이 이 횟수만큼 실패하면 그 주소로는 더 요청하지 않는다.
FRAME_FETCH_URL_ATTEMPTS = 2
# 한 호스트에서 서로 다른 주소가 이만큼 직접 요청을 거절하면, 그 호스트에는 직접 요청을 더 보내지 않는다.
DIRECT_REJECTED_URLS_PER_HOST = 2
# capture_trace 에 남기는 최근 이벤트 수.
TRACE_LIMIT = 400
# 이 시간 넘게 받던 요청이 취소되면 수신 중단(stream_cut)으로 기록한다. 화질 전환이나 seek 로 곧바로 취소되는 요청과 구분한다.
STREAM_CUT_MIN_SECONDS = 30.0
# 이 시간 안에 다른 캡처의 수신도 끊겼으면 같은 원인으로 본다.
SHARED_CUT_WINDOW_SECONDS = 5.0
SW_TRACE_LIMIT = 60
# 모든 캡처의 수신 중단 시각 (벽시계, 캡처 id). 같은 시각에 함께 끊겼는지 비교하는 데만 쓴다.
_STREAM_CUTS: list[tuple[float, int]] = []
_STREAM_CUTS_LOCK = threading.Lock()
# 네트워크 이벤트의 URL에는 fragment가 없다. 서비스워커가 fragment로 영상을 구분하면 그대로 돌려줘야 한다.
_MEDIA_FRAGMENT_JS = """(url) => {
    for (const el of document.querySelectorAll('video, audio, source')) {
        const src = el.currentSrc || el.src || '';
        const hash = src.indexOf('#');
        if (hash > 0 && src.slice(0, hash) === url) return src.slice(hash);
    }
    return '';
}"""
_BROWSER_RANGE_FETCH_JS = """async ([url, start, end]) => {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 15000);
    try {
        const response = await fetch(url, {
            headers: {Range: `bytes=${start}-${end}`},
            credentials: 'include',
            signal: controller.signal,
        });
        if (response.status !== 206) throw new Error(`Range response HTTP ${response.status}`);
        const contentRange = response.headers.get('content-range');
        if (!contentRange) throw new Error('Content-Range is not exposed');
        if (!response.body) throw new Error('Response body is unavailable');
        const reader = response.body.getReader();
        const chunks = [];
        let length = 0;
        while (true) {
            const part = await reader.read();
            if (part.done) break;
            length += part.value.length;
            if (length > end - start + 1) {
                controller.abort();
                throw new Error('Range response is larger than requested');
            }
            chunks.push(part.value);
        }
        let binary = '';
        for (const chunk of chunks) {
            for (let i = 0; i < chunk.length; i += 8192) {
                binary += String.fromCharCode(...chunk.subarray(i, i + 8192));
            }
        }
        return {status: response.status, content_range: contentRange, body: btoa(binary)};
    } finally {
        clearTimeout(timer);
    }
}"""


def is_media_target(url: str, content_type: str = "") -> bool:
    path = urlsplit(url).path.lower()
    ctype = (content_type or "").lower()
    return path.endswith(MEDIA_EXTENSIONS) or any(token in ctype for token in MEDIA_TYPES)


_PLAYBACK_HOSTS = ("storage.googleapis.com", "googlevideo.com")
_PLAYBACK_PATH_TOKENS = ("videoplayback", "mediastorage", "/hls/", "/dash/")


def looks_like_playback_request(url: str, resource_type: str = "", headers: Any = None) -> bool:
    """응답 본문을 보기 전에, 재생 요청으로 가로챌 후보인지 판정한다."""
    parts = urlsplit(url)
    path = parts.path.lower()
    host = (parts.netloc or "").lower().split("@")[-1]
    if is_media_target(url) or resource_type == "media" or any(token in path for token in _PLAYBACK_PATH_TOKENS):
        return True
    if any(host == item or host.endswith("." + item) for item in _PLAYBACK_HOSTS):
        return True
    return bool(_header(headers, "range"))


def should_save_media(
    url: str,
    status: int,
    content_type: str,
    body: bytes,
    resource_type: str = "",
) -> bool:
    """재생으로 실제 받은 본문만 저장한다. 403/빈 응답은 다시 받을 후보가 아니다.

    수동 재생은 Range 요청에 206으로 응답하는 경우가 있다. 그 본문도 저장한다.
    """
    if status not in (200, 206) or not body:
        return False
    return is_media_target(url, content_type) or resource_type == "media"


_BYTE_RANGE_RE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", re.IGNORECASE)
_REQUEST_RANGE_RE = re.compile(r"bytes\s*=\s*(\d+)-(\d*)", re.IGNORECASE)


def parse_byte_range(value: str) -> tuple[int, int, int | None] | None:
    """Content-Range를 반열림 구간 [start, end)와 전체 길이로 해석한다."""
    match = _BYTE_RANGE_RE.search(value or "")
    if not match:
        return None
    start, end = int(match.group(1)), int(match.group(2)) + 1
    if end <= start:
        return None
    total = None if match.group(3) == "*" else int(match.group(3))
    return start, end, total


def parse_request_range(value: str) -> tuple[int, int | None] | None:
    """Request Range 헤더(bytes=start-end)를 반열림 구간 [start, end)로 해석한다."""
    match = _REQUEST_RANGE_RE.search(value or "")
    if not match:
        return None
    start = int(match.group(1))
    end = int(match.group(2)) + 1 if match.group(2) else None
    return start, end


def request_range_from_response(value: str) -> str:
    parsed = parse_byte_range(value)
    if parsed:
        return f"bytes={parsed[0]}-{parsed[1] - 1}"
    if re.fullmatch(r"bytes=\d+-\d*", value, re.IGNORECASE):
        return value
    return ""


def clamp_byte_range(content_range: str, body_len: int) -> tuple[str, bool]:
    """헤더가 약속한 길이보다 짧게 읽은 본문은 그 길이까지만 받은 것으로 본다."""
    parsed = parse_byte_range(content_range)
    if parsed is None or body_len <= 0:
        return content_range, False
    start, end, total = parsed
    if body_len >= end - start:
        return content_range, False
    total_text = "*" if total is None else str(total)
    return f"bytes {start}-{start + body_len - 1}/{total_text}", True


def shift_byte_range(content_range: str, offset: int, content_length: str = "") -> str:
    """본문의 앞 offset 바이트를 받지 못했을 때, 받은 부분이 실제로 시작하는 위치의 Content-Range를 만든다.

    위치를 정할 수 없으면 빈 문자열을 돌려준다. 그 조각은 저장하면 안 된다.
    """
    parsed = parse_byte_range(content_range)
    if parsed is None:
        if not str(content_length).isdigit():
            return ""
        start, end, total = 0, int(content_length), int(content_length)
    else:
        start, end, total = parsed
    start += max(int(offset), 0)
    if start >= end:
        return ""
    return f"bytes {start}-{end - 1}/{'*' if total is None else total}"


def range_coverage(spans: list[tuple[int, int]], total: int | None) -> tuple[int, float | None]:
    """겹치는 구간을 합쳐 받은 바이트와, 아직 비어 있는 첫 위치의 비율을 돌려준다."""
    ordered = sorted((start, end) for start, end in spans if end > start)
    if not ordered:
        return 0, 0.0 if total else None
    merged: list[list[int]] = []
    for start, end in ordered:
        if not merged or start > merged[-1][1]:
            merged.append([start, end])
        else:
            merged[-1][1] = max(merged[-1][1], end)
    covered = 0
    for start, end in merged:
        lo = start
        hi = end if total is None else min(end, total)
        if total is not None and lo >= total:
            continue
        if hi > lo:
            covered += hi - lo
    cursor = 0
    gap_at: int | None = None
    for start, end in merged:
        if start > cursor:
            gap_at = cursor
            break
        cursor = max(cursor, end)
        if total is not None and cursor >= total:
            cursor = total
            break
    if gap_at is None and total is not None and cursor < total:
        gap_at = cursor
    gap_ratio = None if gap_at is None or not total else min(1.0, gap_at / total)
    return covered, gap_ratio


def find_gaps(spans: list[tuple[int, int]], total: int | None) -> list[tuple[int, int]]:
    """겹치는 구간들을 합친 뒤 비어 있는 [start, end) 갭 목록을 반환한다."""
    ordered = sorted((start, end) for start, end in spans if end > start)
    if not ordered:
        return [(0, total)] if total else []
    merged: list[list[int]] = []
    for start, end in ordered:
        if not merged or start > merged[-1][1]:
            merged.append([start, end])
        else:
            merged[-1][1] = max(merged[-1][1], end)
    gaps: list[tuple[int, int]] = []
    cursor = 0
    for start, end in merged:
        if start > cursor:
            gaps.append((cursor, start))
        cursor = max(cursor, end)
    if total is not None and cursor < total:
        gaps.append((cursor, total))
    return gaps


def missing_within(gaps: list[tuple[int, int]], start: int, end: int) -> int:
    """[start, end) 안에서 아직 비어 있는 바이트 수."""
    return sum(max(0, min(gap_end, end) - max(gap_start, start)) for gap_start, gap_end in gaps)


def media_group_key(url: str, total: int | None = None, content_type: str = "") -> str:
    """토큰/타임스탬프가 변경되어도 동일 영상의 패킷이면 같은 그룹으로 식별한다."""
    path = urlsplit(url).path
    name = Path(path).name or "media"
    stem = _NAME_RE.sub("_", name).strip("._")[:80] or "media"
    if total:
        return f"{stem}|{total}"
    return stem


def media_stem(url: str) -> str:
    """URL에서 토큰·쿼리를 제외한 파일명 stem만 반환한다. 그룹 병합 판단에 사용."""
    path = urlsplit(url).path
    name = Path(path).name or "media"
    return _NAME_RE.sub("_", name).strip("._")[:80] or "media"


def saved_media_name(url: str, index: int, content_range: str = "") -> str:
    """쿼리(일회용 토큰)는 파일명에 넣지 않는다. Range가 다르면 파일도 나눈다."""
    stem = Path(urlsplit(url).path).name or f"media_{index}"
    stem = _NAME_RE.sub("_", stem).strip("._")[:80] or f"media_{index}"
    tag = _NAME_RE.sub("_", content_range).strip("._")[:40]
    if tag:
        return f"{index:03d}_{tag}_{stem}"
    return f"{index:03d}_{stem}"


def _cdp_header(headers: Any, name: str) -> str:
    if isinstance(headers, list):
        wanted = name.lower()
        for item in headers:
            if str((item or {}).get("name") or "").lower() == wanted:
                return str((item or {}).get("value") or "")
        return ""
    return _header(headers, name)


def _cdp_resource_type(value: str) -> str:
    kind = (value or "").lower()
    return "media" if kind == "media" else kind


def _header(headers: Any, name: str) -> str:
    if not headers:
        return ""
    try:
        value = headers.get(name)
        if value is None:
            value = headers.get(name.lower())
        if value is None:
            value = headers.get(name.title())
    except Exception:
        return ""
    return str(value or "")


class PlaybackCapture:
    """재생 중 받은 미디어 본문을 저장한다.

    교차 출처 플레이어는 별도 CDP 세션이다. page.route 로 멈추지 않고 그 세션에서 본문을 읽는다.
    설치는 재생 클릭보다 먼저 해야 한다. 버튼 확인이 끝난 뒤에 켜면 이미 지나간 본문은 없다.
    """

    def __init__(self, out_dir: Path):
        self.out_dir = Path(out_dir)
        self.files: list[dict[str, Any]] = []
        self.skipped: list[dict[str, Any]] = []
        self.skipped_count = 0
        self.seen_count = 0
        self.request_count = 0
        self.response_count = 0
        self.seen_samples: list[dict[str, Any]] = []
        self.request_samples: list[dict[str, Any]] = []
        self.response_samples: list[dict[str, Any]] = []
        self.cache_disabled = False
        self.service_worker_bypassed = False
        self.route_installed = False
        self.route_error = ""
        self.cache_error = ""
        self.capture_mode = "cdp_network"
        self.cdp_sessions = 0
        self.cdp_responses = 0
        self.cdp_finished = 0
        self.frame_attach_skipped = 0
        self.frame_errors: list[str] = []
        self.media_seen = 0
        self.tap_bytes = 0
        self.stream_bytes = 0
        self.tap_inflight = 0
        self.tap_status = "disabled_nonblocking"
        self.tap_error = ""
        self.tap_sessions = 0
        self.tap_paused = 0
        self.tap_saved = 0
        self.stop_reason = ""
        self.last_range_received = ""
        self.chunks_attempted = 0
        self.tap_cancel = False
        self._direct_download_thread = None
        self._direct_download_url = ""
        self._direct_bytes = 0
        self._direct_total = 0
        self._direct_complete = False
        # "", pending, streaming, complete, failed
        self._direct_state = ""
        self._direct_lock = threading.Lock()
        self._direct_path = None
        self._io_lock = threading.Lock()
        self._trace_lock = threading.Lock()
        self._capture_trace: list[dict[str, Any]] = []
        self._trace_count = 0
        self._tap = None
        self._cdp_url = ""
        self._seen: set[str] = set()
        self._claimed: set[str] = set()
        self._page = None
        self._attached_ids: set[str] = set()
        self._dead_frames: set[str] = set()
        self._skipped_frame_url: dict[str, str] = {}
        self._chunk_paths: dict[tuple[int, str], Path] = {}
        self._cdp_sessions: list[Any] = []
        self._cdp_session_by_id: dict[int, Any] = {}
        self._cdp_meta: dict[tuple[int, str], dict[str, Any]] = {}
        self._cdp_queue: list[dict[str, Any]] = []
        self._stream_queue: list[tuple[int, str]] = []
        self._stream_attempted: set[tuple[int, str]] = set()
        # 직접 다운로드가 받는 동안 미룬 CDP 스트림. 직접 다운로드가 실패하면 그때 시작한다.
        self._stream_deferred: list[tuple[int, str]] = []
        # 브라우저는 받았지만 캡처하지 못한 구간 (url, start, end). 아무도 채우지 못하면 플레이어를 다시 불러온다.
        self._uncaptured: list[tuple[str, int, int]] = []
        # CDP 연결이 늦어 이미 한 번 다시 불러온 탭에서도, 놓친 구간을 위한 재로드는 따로 한 번 허용한다.
        self._uncaptured_reloaded = False
        self._pending_chunks: list[tuple[int, str, bytes]] = []
        self._response_queue: list[Any] = []
        self._media_frames: dict[str, Any] = {}
        self._browser_fallback_queue: list[dict[str, Any]] = []
        self._browser_fallback_urls: set[str] = set()
        self._browser_fallback_failed = False
        self._untracked_media: list[str] = []
        self._player_reloaded = False
        # 브라우저가 취소한 요청의 남은 범위. 재생 중 취소는 정상 동작이라 진단에만 쓴다.
        self._aborted_gaps: list[tuple[str, int, int]] = []
        self._captured_headers: dict[str, dict[str, str]] = {}
        # 누락 구간 직접 요청이 실패한 횟수. 거절된 주소로 같은 요청을 되풀이하지 않는다.
        self._gap_fill_failures: dict[str, int] = {}
        self._direct_fetch_status = 0
        # 영상별로 이미 조각으로 저장한 구간. 같은 바이트를 다시 받아도 파일을 또 만들지 않는다.
        self._stored_spans: dict[str, list[tuple[int, int]]] = {}
        # 주소별 fragment 와 전체 크기. 요청이 끝난 뒤에도 그 주소로 범위를 다시 요청할 때 쓴다.
        self._media_fragments: dict[str, str] = {}
        self._media_totals: dict[str, int] = {}
        # 미디어 프레임 안에서 보낸 범위 요청의 주소별 실패 횟수와, 성공한 요청 수·바이트.
        self._frame_fetch_failures: dict[str, int] = {}
        self.frame_fetch_ok = 0
        self.frame_fetch_bytes = 0
        # 직접 요청을 거절(403 등)한 주소를 호스트별로 모은다.
        self._direct_rejected: dict[str, set[str]] = {}
        # 서비스워커 버전·등록의 마지막 상태. 바뀔 때만 기록한다.
        self._sw_state: dict[str, dict[str, str]] = {}
        self._sw_registrations: dict[str, bool] = {}
        self._sw_traces = 0
        # 오래 받던 요청이 취소된 시각(벽시계).
        self._stream_cuts: list[float] = []
        self.event_counts: dict[str, int] = {}
        # 이전 실행이 남긴 조각 중 이어 쓰는 수.
        self.resumed_files = 0
        self.expected_total = 0
        self.capture_errors: list[str] = []
        self._pending_frames: list[Any] = []
        self._draining = False
        self._saved_logs = 0
        self._skipped_logs = 0

    def install(self, page, cdp_url: str = "") -> None:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self._page = page
        self._cdp_url = cdp_url or ""
        self._load_previous()
        # 라우트, Fetch interception, 캐시 우회는 설치하거나 변경하지 않는다.
        try:
            page.on("frameattached", self._on_frame_attached)
            page.on("framenavigated", self._on_frame_navigated)
            page.on("request", self._on_request)
            page.on("response", self._on_response)
            page.on("requestfinished", self._on_request_finished)
        except Exception as exc:
            log_event(
                "playback_capture",
                "listener_failed",
                f"요청/응답 관찰 설치 실패: {type(exc).__name__}",
                level="ERROR",
                capture_dir=str(self.out_dir),
            )
        self.attach_frames(page)
        if ENABLE_CDP_MEDIA_TAP:
            self._start_tap(page)
        log_event(
            "playback_capture",
            "installed",
            "재생 패킷 캡처를 재생 시작 전에 설치",
            capture_dir=str(self.out_dir),
            cache_disabled=self.cache_disabled,
            service_worker_bypassed=self.service_worker_bypassed,
            route_installed=self.route_installed,
            capture_mode=self.capture_mode,
            cdp_sessions=self.cdp_sessions,
        )

    def _load_previous(self) -> None:
        """이전 실행이 같은 폴더에 남긴 조각을 이어 쓴다.

        목록(playback_capture.json)에 있고, 파일이 그대로 있으며, 크기가 Content-Range 와 맞는 조각만 받는다.
        같은 파일인지는 기존 규칙(파일명과 전체 크기)으로 본다. 직접 다운로드 파일은 새 실행이 덮어쓰므로 뺀다.
        """
        if self.files:
            return
        try:
            previous = json.loads((self.out_dir / "playback_capture.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(previous, dict) or previous.get("complete"):
            return
        loaded = 0
        for item in previous.get("files") or []:
            if not isinstance(item, dict) or item.get("via") == "direct_stream" or item.get("status") != 206:
                continue
            url = str(item.get("url") or "")
            content_range = str(item.get("content_range") or "")
            parsed = parse_byte_range(content_range)
            name = Path(str(item.get("path") or "")).name
            if not url or parsed is None or not parsed[2] or not name:
                continue
            # 폴더가 옮겨졌을 수 있다. 이름만 쓰고 이 폴더 안에서 찾는다.
            path = self.out_dir / name
            try:
                size = path.stat().st_size
            except OSError:
                continue
            if size <= 0 or size != parsed[1] - parsed[0]:
                continue
            ctype = str(item.get("content_type") or "video/mp4")
            if not should_save_media(url, 206, ctype, b"x", "media"):
                continue
            span_key = media_group_key(url, parsed[2])
            stored = self._stored_spans.get(span_key, [])
            if any(start <= parsed[0] and parsed[1] <= end for start, end in stored):
                continue
            merged: list[tuple[int, int]] = []
            for start, end in sorted([*stored, (parsed[0], parsed[1])]):
                if merged and start <= merged[-1][1]:
                    merged[-1] = (merged[-1][0], max(merged[-1][1], end))
                else:
                    merged.append((start, end))
            self._stored_spans[span_key] = merged
            request_range = str(item.get("request_range") or "")
            self._seen.add(f"{url}|{request_range}|{content_range}|{size}")
            self.files.append({
                "url": url, "status": 206, "content_type": ctype, "content_range": content_range,
                "request_range": request_range, "path": str(path), "size": size,
                "truncated": bool(item.get("truncated")), "resumed": True,
            })
            self.expected_total = max(self.expected_total, parsed[2])
            loaded += 1
        if not loaded:
            return
        self.resumed_files = loaded
        progress = self.media_progress()
        self._trace("resume_loaded", files=loaded, covered=progress.get("covered"), total=progress.get("total"))
        log(f"  [재생 캡처] 이전 실행의 조각 {loaded}개를 이어 씁니다 "
            f"(본편 {progress.get('covered') or 0}/{progress.get('total') or 0} bytes).")

    def _start_tap(self, page) -> None:
        """페이지 세션이 못 읽는 교차 출처 미디어를 이 탭에서만 받는다."""
        if not self._cdp_url:
            self.tap_status = "no_endpoint"
            return
        target_id = self._page_target_id(page)
        from cdp_media_tap import MediaTap

        tap = MediaTap(self, self._cdp_url)
        tap.start(target_id)
        self._tap = tap
        self.tap_status = tap.status
        self.tap_error = tap.error
        self.tap_sessions = tap.sessions

    def _finish_tap(self, abort: bool = False) -> None:
        tap = self._tap
        if tap is None:
            return
        self._tap = None
        if abort:
            self.tap_cancel = True
        try:
            tap.finish(abort=abort)
        except Exception as exc:
            self.tap_error = self.tap_error or f"{type(exc).__name__}: {exc}"[:240]
        self.tap_status = tap.status or self.tap_status
        self.tap_error = tap.error or self.tap_error
        self.tap_sessions = tap.sessions
        self.tap_paused = tap.paused
        self.tap_saved = tap.saved

    def _page_target_id(self, page) -> str:
        context = getattr(page, "context", None)
        if context is None or not hasattr(context, "new_cdp_session"):
            self.tap_error = "no_cdp_context"
            return ""
        session = None
        try:
            session = context.new_cdp_session(page)
            info = session.send("Target.getTargetInfo")
            return str((info.get("targetInfo") or {}).get("targetId") or "")
        except Exception as exc:
            self.tap_error = f"{type(exc).__name__}: {exc}"[:240]
            return ""
        finally:
            if session is not None:
                try:
                    session.detach()
                except Exception:
                    pass

    def note_tap_bytes(self, size: int) -> None:
        if size > 0:
            self.tap_bytes += int(size)

    def temp_media_path(self, request_id: str) -> Path:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        safe_id = _NAME_RE.sub("_", request_id)[:40] or "request"
        return self.out_dir / f".tap_{safe_id}.bin"

    def accept_tap_file(
        self,
        url: str,
        status: int,
        content_type: str,
        content_range: str,
        request_range: str,
        path: Path,
        size: int,
        resource_type: str,
    ) -> str:
        """탭에서 받은 본문 파일을 조각으로 남긴다. 저장한 경로를 돌려준다."""
        content_range, truncated = clamp_byte_range(content_range, size)
        if not path.is_file() or size <= 0:
            return ""
        if not should_save_media(url, status, content_type, b"x", resource_type):
            try:
                path.unlink(missing_ok=True)
            except Exception:
                pass
            self._note_skipped(url, status, content_type, size, "not_media")
            return ""
        key = f"{url}|{request_range}|{content_range}|{size}|tap"
        with self._io_lock:
            if key in self._seen:
                try:
                    path.unlink(missing_ok=True)
                except Exception:
                    pass
                self._note_skipped(url, status, content_type, size, "duplicate")
                return ""
            self._seen.add(key)
            dest = self.out_dir / saved_media_name(url, len(self.files) + 1, content_range)
            path.replace(dest)
            item = {
                "url": url,
                "status": status,
                "content_type": content_type,
                "content_range": content_range,
                "request_range": request_range,
                "path": str(dest),
                "size": size,
                "truncated": truncated,
                "via": "tap",
            }
            self.files.append(item)
            if content_range:
                self.last_range_received = content_range
            elif request_range:
                self.last_range_received = request_range
        if self._saved_logs < 80:
            self._saved_logs += 1
            log_event(
                "playback_capture",
                "packet_saved",
                f"tap {status} {size} bytes {mask_url(url)}",
                media_url=url,
                status=status,
                bytes=size,
                content_type=content_type,
                content_range=content_range,
                request_range=request_range,
                output=dest.name,
            )
        return str(dest)

    def uninstall(self, page=None) -> None:
        self._stop_direct_download()
        self._finish_tap()
        page = page or self._page
        if page is None:
            return
        try:
            page.remove_listener("frameattached", self._on_frame_attached)
            page.remove_listener("framenavigated", self._on_frame_navigated)
            page.remove_listener("request", self._on_request)
            page.remove_listener("response", self._on_response)
            page.remove_listener("requestfinished", self._on_request_finished)
        except Exception:
            pass
        for session in self._cdp_sessions:
            try:
                session.detach()
            except Exception:
                pass
        self._cdp_sessions.clear()
        self._cdp_session_by_id.clear()
        self._cdp_meta.clear()
        self._cdp_queue.clear()
        self._stream_queue.clear()
        self._stream_deferred.clear()
        self._uncaptured.clear()
        self._stream_attempted.clear()
        self._pending_chunks.clear()
        self._response_queue.clear()
        self._media_frames.clear()
        self._browser_fallback_queue.clear()
        self._untracked_media.clear()
        for path in self._chunk_paths.values():
            try:
                path.unlink(missing_ok=True)
            except Exception:
                pass
        self._chunk_paths.clear()
        self._page = None

    def drain(self, *, allow_browser_fallback: bool = False) -> None:
        """이벤트 밖에서 CDP 명령과 파일 쓰기를 처리한다."""
        if self._draining:
            return
        self._draining = True
        try:
            streams = self._stream_deferred + self._stream_queue
            self._stream_deferred = []
            self._stream_queue = []
            for sid, request_id in streams:
                self._start_stream(sid, request_id)
            self._queue_reload_for_uncaptured()
            chunks = self._pending_chunks
            self._pending_chunks = []
            for sid, request_id, raw in chunks:
                self._write_chunk(sid, request_id, raw)
            queued = self._cdp_queue
            self._cdp_queue = []
            for item in queued:
                self._read_cdp_body(item)
            responses = self._response_queue
            self._response_queue = []
            for request in responses:
                try:
                    response = request.response()
                except Exception as exc:
                    self._note_skipped(request.url, 0, "", 0, f"response_error:{type(exc).__name__}")
                    continue
                if response is not None:
                    self._read_response_body(response)
            if allow_browser_fallback:
                self._drain_browser_fallback()
        finally:
            self._draining = False

    def discard(self) -> None:
        """download 버튼이 있어 패킷이 필요 없을 때 임시 파일을 지운다."""
        self._stop_direct_download()
        self._finish_tap(abort=True)
        for item in self.files:
            try:
                Path(item["path"]).unlink(missing_ok=True)
            except Exception:
                pass
        self.files.clear()
        self._stored_spans.clear()
        try:
            (self.out_dir / "playback_capture.json").unlink(missing_ok=True)
        except Exception:
            pass
        try:
            self.out_dir.rmdir()
        except Exception:
            pass
        log_event("playback_capture", "discarded", "download 버튼이 있어 임시 재생 패킷을 삭제", capture_dir=str(self.out_dir))

    def media_progress(self) -> dict[str, Any]:
        """가장 큰 본편이 0부터 끝까지 모였는지 본다. 광고처럼 작은 완성 파일은 끝으로 치지 않는다."""
        with self._io_lock:
            files = list(self.files)
        groups: dict[str, dict[str, Any]] = {}
        if (self._direct_bytes > 0 or self._direct_total > 0) and self._direct_download_url:
            with self._direct_lock:
                d_url = self._direct_download_url
                d_bytes = self._direct_bytes
                d_total = self._direct_total
                d_complete = self._direct_complete
            d_key = media_group_key(d_url, d_total, "video/mp4")
            groups[d_key] = {
                "key": d_key,
                "url": d_url,
                "urls": {d_url},
                "spans": [(0, d_bytes)] if d_bytes > 0 else [],
                "file_spans": [],
                "total": d_total,
                "status": 200 if d_complete else 206,
                "size": d_bytes,
                "item": {"url": d_url, "size": d_bytes, "status": 200 if d_complete else 206, "path": str(self._direct_path or "")},
                "items": [],
                "pending": not d_complete,
            }
        for item in files:
            url = str(item.get("url") or "")
            parsed = parse_byte_range(str(item.get("content_range") or ""))
            p_total = parsed[2] if parsed and parsed[2] else None
            key = media_group_key(url, p_total, str(item.get("content_type") or ""))
            group = groups.setdefault(key, {
                "key": key,
                "url": url,
                "urls": set(),
                "spans": [],
                "file_spans": [],
                "total": None,
                "status": 0,
                "size": 0,
                "item": item,
                "items": [],
            })
            group["urls"].add(url)
            group["url"] = url
            group["items"].append(item)
            group["size"] += int(item.get("size") or 0)
            status = int(item.get("status") or 0)
            if status == 200:
                group["status"] = 200
                group["total"] = int(item.get("size") or 0)
                group["spans"].append((0, group["total"]))
                group["file_spans"].append((0, group["total"]))
                group["item"] = item
                continue
            if parsed is None:
                continue
            start, end, total = parsed
            size = int(item.get("size") or 0)
            if size and end - start > size:
                end = start + size
            if end <= start:
                continue
            group["spans"].append((start, end))
            group["file_spans"].append((start, end))
            if total is not None:
                group["total"] = max(int(group["total"] or 0), total)
            if group["status"] != 200:
                group["status"] = status
                group["item"] = item
        # 파일명이 같은 그룹을 합친다. 전체 크기를 모르는 그룹과, 200 응답처럼 키에 크기가 빠진 그룹이 대상이다.
        # 크기가 다르면 다른 파일이다. 비슷하다고 합치면 서로 다른 영상의 바이트가 한 파일로 조립된다.
        merged_groups: list[dict[str, Any]] = []
        for grp in groups.values():
            stem = media_stem(grp["url"])
            t = grp.get("total") or 0
            matched = None
            for candidate in merged_groups:
                c_stem = media_stem(candidate["url"])
                if c_stem != stem:
                    continue
                c_t = candidate.get("total") or 0
                if t == 0 or c_t == 0 or t == c_t:
                    matched = candidate
                    break
            if matched is None:
                merged_groups.append(grp)
            else:
                c_t = matched.get("total") or 0
                if t > c_t:
                    matched["total"] = grp["total"]
                    matched["key"] = grp["key"]
                    matched["url"] = grp["url"]
                matched["urls"].update(grp.get("urls", set()))
                matched["spans"].extend(grp.get("spans", []))
                matched["file_spans"].extend(grp.get("file_spans", []))
                matched["size"] += grp.get("size", 0)
                matched["items"].extend(grp.get("items", []))
                if grp.get("status") == 200:
                    matched["status"] = 200
                elif matched.get("status") != 200 and grp.get("status"):
                    matched["status"] = grp["status"]
                if grp.get("pending") and not matched.get("pending"):
                    matched["pending"] = True
        groups = {g["key"]: g for g in merged_groups}
        extra = {
            "stream_bytes": self.stream_bytes,
            "expected_total": self.expected_total,
            "recovery_failed": self._browser_fallback_failed and not self._browser_fallback_queue,
            "errors": list(self.capture_errors),
        }
        if not groups:
            _, unplaced = self._other_streams(set(), "", 0)
            return {"complete": False, "covered": 0, "total": 0, "gap_ratio": None,
                    "file_count": 0, "url": "", "group_key": "", "gaps": [], "urls": [],
                    "live_covered": 0, "live_gaps": [], "live_complete": False,
                    "off_main_stream": False, "unplaced_stream": unplaced,
                    "main_stream_active": False, "replaying_main": False,
                    "aborted_gaps": list(self._aborted_gaps), **extra}
        def rank(group: dict[str, Any]) -> tuple[int, int]:
            return int(group["total"] or 0), int(group["size"] or 0)
        target_key, group = max(groups.items(), key=lambda pair: rank(pair[1]))
        total = int(group["total"] or 0)
        covered, gap_ratio = range_coverage(group["spans"], total or None)
        file_covered, file_gap = range_coverage(group["file_spans"], total or None)
        gaps = find_gaps(group["spans"], total or None)
        total_gap = sum(end - start for start, end in gaps)
        max_single_gap = max((end - start for start, end in gaps), default=0)
        
        # 완전 일치하거나, 누락 구간이 허용 범위(총 누락 1% 이하, 개별 갭 512KB 이하) 내인 경우
        tolerable = bool(
            total > 0
            and (covered / total >= 0.99)
            and max_single_gap <= ASSEMBLE_PAD_MAX_BYTES
        )
        complete = bool(total and (gap_ratio is None or tolerable) and (covered + total_gap >= total) and (
            not group.get("pending") or (file_covered + total_gap >= total)
        ))
        # 조각은 요청이 끝나야 저장된다. 수신 중인 요청이 받은 만큼을 더한 값이 지금 실제로 받은 범위다.
        live_spans = list(group["spans"])
        main_stem = media_stem(group["url"])
        for l_url, l_start, l_end, l_total in self._inflight_pieces():
            if l_url in group["urls"] or (total and l_total == total and media_stem(l_url) == main_stem):
                live_spans.append((l_start, l_end))
        live_covered, _ = range_coverage(live_spans, total or None)
        live_gaps = find_gaps(live_spans, total or None)
        off_main, unplaced = self._other_streams(group["urls"], main_stem, total)
        main_active, replaying = self._main_stream_state(group["urls"], main_stem, total, gaps)
        return {
            "complete": complete,
            "covered": covered,
            "total": total,
            "gap_ratio": gap_ratio,
            "file_count": len(files),
            "url": group["url"],
            "urls": list(group.get("urls", [])),
            "group_key": target_key,
            "gaps": gaps,
            "live_covered": live_covered,
            "live_gaps": live_gaps,
            # 허용 오차를 두지 않는다. 수신 중인 요청을 중간에 끊어 저장할지 정하는 값이라 남은 바이트가 없어야 한다.
            "live_complete": bool(total and not live_gaps),
            # 플레이어가 본편보다 작은 파일(낮은 화질)을 받고 있다. 그 바이트는 본편 수신이 아니다.
            "off_main_stream": off_main,
            # 본편인지 아직 알 수 없는 수신이 있다. 더 큰 파일이거나 위치·크기를 모르는 요청이다.
            "unplaced_stream": unplaced,
            # 본편을 받는 요청이 살아 있다. 살아 있는 동안에는 같은 구간을 따로 요청하지 않는다.
            "main_stream_active": main_active,
            # 그 요청이 이미 저장한 구간만 다시 받고 있다(이어 받기·플레이어 재로드 직후). 누락 구간으로 옮겨야 한다.
            "replaying_main": replaying,
            "aborted_gaps": list(self._aborted_gaps),
            **extra,
        }

    def _main_stream_state(self, urls: set[str], stem: str, total: int,
                           gaps: list[tuple[int, int]]) -> tuple[bool, bool]:
        """(본편을 받는 요청이 살아 있는지, 그 요청이 이미 저장한 구간만 다시 받고 있는지)."""
        now = time.monotonic()
        active = fresh = replayed = False
        for key, slot in list(self._cdp_meta.items()):
            seen = slot.get("data_at") or slot.get("request_at")
            if seen is None or now - seen > STREAM_ACTIVE_SECONDS:
                continue
            if int(slot.get("status") or 0) not in (200, 206):
                continue
            url = str(slot.get("url") or "")
            if not (url in urls or (total and self._slot_total(slot) == total and media_stem(url) == stem)):
                continue
            active = True
            path = self._chunk_paths.get(key)
            try:
                size = path.stat().st_size if path is not None else 0
            except OSError:
                size = 0
            piece = self._stream_piece(slot, size) if size else None
            if piece is None:
                continue
            if missing_within(gaps, piece[0], piece[1]) > 0:
                fresh = True
            else:
                replayed = True
        return active, replayed and not fresh

    @staticmethod
    def _slot_total(slot: dict[str, Any]) -> int:
        parsed = parse_byte_range(str(slot.get("content_range") or ""))
        if parsed is not None:
            return int(parsed[2] or 0)
        length = str(slot.get("content_length") or "")
        return int(length) if int(slot.get("status") or 0) == 200 and length.isdigit() else 0

    def _other_streams(self, urls: set[str], stem: str, total: int) -> tuple[bool, bool]:
        """본편 그룹 밖에서 수신이 이어지는지: (본편보다 작은 파일, 본편일 수도 있는 그 밖의 수신)."""
        now = time.monotonic()
        smaller = unplaced = False
        for key, slot in list(self._cdp_meta.items()):
            seen = slot.get("data_at") or slot.get("request_at")
            if seen is None or now - seen > STREAM_ACTIVE_SECONDS:
                continue
            url = str(slot.get("url") or "")
            status = int(slot.get("status") or 0)
            if not status:
                # 응답 전이다. 파일명이 다르면 플레이어가 다른 파일로 옮겨 가는 중일 수 있다.
                if media_stem(url) != stem:
                    unplaced = True
                continue
            if status not in (200, 206):
                continue
            slot_total = self._slot_total(slot)
            if url in urls or (total and slot_total == total and media_stem(url) == stem):
                # 본편이다. 위치를 알 수 없는 조각은 live 범위에 잡히지 않으므로 따로 알린다.
                path = self._chunk_paths.get(key)
                try:
                    size = path.stat().st_size if path is not None else 0
                except OSError:
                    size = 0
                if size and self._stream_piece(slot, size) is None:
                    unplaced = True
                continue
            if total and slot_total and slot_total < total:
                smaller = True
            else:
                unplaced = True
        return smaller, unplaced

    def _gap_fill_urls(self, progress: dict[str, Any]) -> list[str]:
        """누락 구간을 직접 요청할 주소. 거절된 주소는 뺀다."""
        # 가장 최근 주소부터 쓴다. 토큰이 바뀐 옛 주소를 전부 돌면 실패 한 번에 요청이 주소 수만큼 늘어난다.
        candidates: list[str] = []
        for url in [str(progress.get("url") or ""), *(progress.get("urls") or [])]:
            if (url and url not in candidates and self._gap_fill_failures.get(url, 0) < GAP_FILL_URL_ATTEMPTS
                    and not self._direct_refused(url)):
                candidates.append(url)
        return candidates[:2]

    def _note_direct_rejected(self, url: str) -> None:
        host = urlsplit(url).netloc.lower()
        if host:
            self._direct_rejected.setdefault(host, set()).add(url)

    def _direct_refused(self, url: str) -> bool:
        """이 주소로 직접 요청을 보내도 거절될 것이 분명한지.

        같은 호스트의 서로 다른 주소가 거듭 거절했으면 토큰이 아니라 요청 경로 자체를 막는 서버다.
        """
        rejected = self._direct_rejected.get(urlsplit(url).netloc.lower()) or set()
        return url in rejected or len(rejected) >= DIRECT_REJECTED_URLS_PER_HOST

    def _frame_fetch_urls(self, progress: dict[str, Any]) -> list[str]:
        """미디어 프레임 안에서 본편 범위를 요청할 주소. 가장 최근에 응답을 본 주소부터 쓴다."""
        total = int(progress.get("total") or 0)
        main = str(progress.get("url") or "")
        if not total or not main:
            return []
        stem = media_stem(main)
        known = {main, *(progress.get("urls") or [])}
        urls: list[str] = []
        for url in reversed(list(self._media_frames)):
            if self._frame_fetch_failures.get(url, 0) >= FRAME_FETCH_URL_ATTEMPTS:
                continue
            if url in known or (self._media_totals.get(url) == total and media_stem(url) == stem):
                urls.append(url)
        return urls[:2]

    def frame_fetch_usable(self) -> bool:
        """본편 범위를 미디어 프레임 안에서 요청해 볼 주소가 남아 있는지."""
        return bool(self._frame_fetch_urls(self.media_progress()))

    def _fetch_range_in_frame(self, url: str, start: int, end: int, total: int) -> bytes:
        """미디어 응답을 받은 프레임 안에서 [start, end) 범위를 요청한다. 실패하면 빈 바이트를 돌려준다."""
        frame = self._media_frames.get(url)
        if frame is None:
            return b""
        started = time.monotonic()
        fragment = self._media_fragments.get(url)
        try:
            if fragment is None:
                # 요청 시작을 보지 못한 주소다. 플레이어 DOM 에서 fragment 를 찾는다.
                found = frame.evaluate(_MEDIA_FRAGMENT_JS, url)
                fragment = found if isinstance(found, str) and found.startswith("#") else ""
                self._media_fragments[url] = fragment
            response = frame.evaluate(_BROWSER_RANGE_FETCH_JS, [url + fragment, start, end - 1])
            if not isinstance(response, dict) or response.get("status") != 206:
                raise ValueError("invalid browser Range response")
            parsed = parse_byte_range(str(response.get("content_range") or ""))
            body = base64.b64decode(response.get("body") or "", validate=True)
            if (parsed is None or parsed[:2] != (start, end) or (parsed[2] is not None and parsed[2] != total)
                    or len(body) != end - start):
                raise ValueError("browser Range response does not match the requested bytes")
        except Exception as exc:
            failures = self._frame_fetch_failures.get(url, 0) + 1
            self._frame_fetch_failures[url] = failures
            self._trace("frame_fetch_error", url=mask_url(url), request_range=f"bytes={start}-{end - 1}",
                        error_type=type(exc).__name__, error=mask_text(str(exc))[:300],
                        has_fragment=bool(fragment), failures=failures,
                        elapsed_ms=int((time.monotonic() - started) * 1000))
            return b""
        self._frame_fetch_failures.pop(url, None)
        self.frame_fetch_ok += 1
        self.frame_fetch_bytes += len(body)
        if self.frame_fetch_ok <= 3 or self.frame_fetch_ok % 50 == 0:
            self._trace("frame_fetch_chunk", url=mask_url(url), start=start, end=end, count=self.frame_fetch_ok,
                        elapsed_ms=int((time.monotonic() - started) * 1000))
        return body

    def gap_fill_exhausted(self) -> bool:
        """본편 주소가 모두 요청을 거절해 fill_gaps 가 더 할 일이 없는지."""
        progress = self.media_progress()
        return (bool(progress.get("url")) and not self._gap_fill_urls(progress)
                and not self._frame_fetch_urls(progress))

    def fill_gaps(self, max_bytes: int = 50 * 1024 * 1024, *, include_tail: bool = True,
                  final: bool = False, frame_only: bool = False) -> int:
        """가장 유력한 본편 그룹에 누락된 구간이 있으면 Range 요청으로 채운다.

        파이썬 직접 요청을 먼저 쓰고, 거절되면 미디어 프레임 안에서 요청한다(서비스워커를 거친다).
        include_tail=False 이면 마지막 갭은 건드리지 않는다. 재생 중에는 브라우저가 아직 받지 않은 뒷부분이다.
        final=True 이면 이번 한 번으로 전부 채울 수 있을 때만 요청한다. 캡처가 끝난 뒤에는 다음 기회가 없다.
        frame_only=True 이면 프레임 요청만 쓰고, 플레이어가 지금 받고 있는 구간은 건너뛴다.
        요청이 실패하면 그 자리에서 멈추고, 거절된 주소로는 다시 요청하지 않는다.
        """
        if self.direct_state() in ("pending", "streaming"):
            return 0
        progress = self.media_progress()
        total = int(progress.get("total") or 0)
        url = str(progress.get("url") or "")
        if not total or not url or progress.get("complete"):
            return 0
        gaps = [(start, end) for start, end in progress.get("live_gaps" if frame_only else "gaps") or []
                if end > start]
        if not include_tail:
            gaps = gaps[:-1]
        if not gaps:
            return 0
        if final and sum(end - start for start, end in gaps) > max_bytes:
            return 0

        candidate_urls = [] if frame_only else self._gap_fill_urls(progress)
        frame_urls = self._frame_fetch_urls(progress)
        if not candidate_urls and not frame_urls:
            return 0

        filled = 0
        total_filled = 0
        # 프레임 요청은 재생 탭의 렌더러에서 돈다. 한 번에 오래 붙잡지 않고 다음 호출에서 이어 받는다.
        frame_deadline = time.monotonic() + FRAME_FILL_SECONDS
        frame_used = False
        for start, end in gaps:
            sub_start = start
            while sub_start < end:
                if total_filled >= max_bytes:
                    return filled
                sub_end = sub_start
                body = b""
                success_url = ""
                via = ""
                if candidate_urls:
                    sub_end = min(sub_start + GAP_FILL_CHUNK_BYTES, end)
                    content_range = f"bytes {sub_start}-{sub_end - 1}/{total}"
                    for try_url in list(candidate_urls):
                        body = self._fetch_media_direct(try_url, content_range)
                        if body and len(body) == sub_end - sub_start:
                            success_url = try_url
                            break
                        rejected = self._direct_fetch_status in GAP_FILL_REJECTED_STATUS
                        failures = GAP_FILL_URL_ATTEMPTS if rejected else self._gap_fill_failures.get(try_url, 0) + 1
                        self._gap_fill_failures[try_url] = failures
                        if failures >= GAP_FILL_URL_ATTEMPTS:
                            candidate_urls.remove(try_url)
                if not success_url and frame_urls:
                    if frame_used and time.monotonic() >= frame_deadline:
                        return filled
                    frame_used = True
                    sub_end = min(sub_start + FRAME_FETCH_CHUNK_BYTES, end)
                    for try_url in list(frame_urls):
                        body = self._fetch_range_in_frame(try_url, sub_start, sub_end, total)
                        if body:
                            success_url = try_url
                            via = "frame"
                            break
                        if self._frame_fetch_failures.get(try_url, 0) >= FRAME_FETCH_URL_ATTEMPTS:
                            frame_urls.remove(try_url)

                if not success_url:
                    self._trace("gap_fill_stopped", start=sub_start, end=sub_end, filled=filled,
                                status=self._direct_fetch_status, urls_left=len(candidate_urls),
                                frame_urls_left=len(frame_urls))
                    if not candidate_urls and not frame_urls and not frame_only:
                        log("  [재생 패킷 복원] 직접 요청이 거절되어 누락 구간 직접 수신을 그만둡니다.")
                    return filled
                self._store(success_url, 206, "video/mp4", f"bytes {sub_start}-{sub_end - 1}/{total}",
                            f"bytes={sub_start}-{sub_end - 1}", body, "media", via=via)
                filled += 1
                total_filled += len(body)
                if not via:
                    log(f"  [재생 패킷 복원] 누락 구간({sub_start}-{sub_end - 1}, {sub_end - sub_start} bytes) 직접 수신 완료")
                sub_start = sub_end

        return filled

    @staticmethod
    def _stream_piece(slot: dict[str, Any], size: int) -> tuple[int, int, int | None] | None:
        """수신 중인 요청이 지금까지 받은 size 바이트가 파일의 어느 구간인지. 위치를 모르면 None."""
        status = int(slot.get("status") or 0)
        if size <= 0 or status not in (200, 206):
            return None
        offset = int(slot.get("stream_offset") or 0)
        parsed = parse_byte_range(str(slot.get("content_range") or ""))
        if parsed is not None:
            start, limit, total = parsed[0] + offset, parsed[1], parsed[2]
        else:
            length = str(slot.get("content_length") or "")
            if status != 200 or not length.isdigit():
                return None
            start, limit, total = offset, int(length), int(length)
        if start + size > limit:
            return None
        return start, start + size, total

    def _inflight_pieces(self) -> list[tuple[str, int, int, int | None]]:
        """아직 끝나지 않은 요청이 받아 둔 구간 (url, start, end, total)."""
        pieces = []
        for key, path in list(self._chunk_paths.items()):
            slot = self._cdp_meta.get(key)
            if not slot:
                continue
            try:
                size = path.stat().st_size
            except OSError:
                continue
            piece = self._stream_piece(slot, size)
            if piece is not None:
                pieces.append((str(slot.get("url") or ""), *piece))
        return pieces

    def checkpoint_streams(self) -> int:
        """수신 중인 요청이 지금까지 받은 부분을 조각으로 저장한다.

        조각은 요청이 끝나야 저장된다. 누락 구간으로 되돌아가 다시 받는 요청은 영상 끝까지 이어지므로,
        필요한 구간을 이미 지나갔어도 끝날 때까지는 받은 것으로 집계되지 않는다.
        이후 바이트는 저장한 위치 다음부터 이어진다.
        """
        chunks = self._pending_chunks
        self._pending_chunks = []
        for sid, request_id, raw in chunks:
            self._write_chunk(sid, request_id, raw)
        saved = 0
        for key, path in list(self._chunk_paths.items()):
            slot = self._cdp_meta.get(key)
            if not slot:
                continue
            url = str(slot.get("url") or "")
            if self._direct_covers(url):
                continue
            try:
                body = path.read_bytes()
            except OSError:
                continue
            piece = self._stream_piece(slot, len(body))
            if piece is None:
                continue
            start, end, total = piece
            ctype = str(slot.get("content_type") or "")
            request_range = str(slot.get("request_range") or "")
            resource_type = str(slot.get("resource_type") or "")
            if resource_type != "media" and not is_media_target(url, ctype) and looks_like_playback_request(
                    url, resource_type, {"range": request_range}):
                resource_type = "media"
            if not should_save_media(url, 206, ctype, body, resource_type):
                continue
            self._chunk_paths.pop(key, None)
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            slot["stream_offset"] = int(slot.get("stream_offset") or 0) + len(body)
            slot["checkpointed"] = True
            self._store(url, 206, ctype, f"bytes {start}-{end - 1}/{'*' if total is None else total}",
                        request_range, body, resource_type)
            self._trace("stream_checkpoint", session_id=key[0], request_id=key[1], url=mask_url(url),
                        start=start, end=end)
            saved += 1
        return saved

    def observed_media_urls(self) -> list[str]:
        return list(self._media_frames)

    def prepare_player_reload(self, reason: str = "") -> None:
        """플레이어 프레임을 다시 불러오기 직전에 부른다.

        이전 문서의 요청은 끝났다는 이벤트 없이 사라질 수 있다. 받아 둔 바이트를 먼저 조각으로 남기고,
        이전 문서에 묶여 있던 대기 작업은 버린다.
        """
        self.checkpoint_streams()
        self._untracked_media.clear()
        self._uncaptured.clear()
        self._stream_deferred.clear()
        self._browser_fallback_queue.clear()
        self._browser_fallback_failed = False
        self.note_event("player_frame_reload", reason=reason)

    def note_event(self, event: str, **fields: Any) -> None:
        """캡처 밖(재생 제어 쪽)에서 일어난 일을 capture_trace 에 남긴다. 다른 작업의 스레드에서도 부른다."""
        with self._trace_lock:
            self.event_counts[event] = self.event_counts.get(event, 0) + 1
        # 진단 로그의 인자 이름과 겹치는 키는 그대로 넘기면 호출이 실패한다.
        reserved = ("stage", "event", "message", "level", "capture_dir")
        self._trace(event, **{f"{key}_" if key in reserved else key: value for key, value in fields.items()})

    def media_frame(self, url: str):
        return self._media_frames.get(url)

    def assemble(self) -> dict[str, Any] | None:
        """전체 범위가 모인 본편만 하나의 mp4로 합친다."""
        self.fill_gaps(final=True)
        progress = self.media_progress()
        if not progress["complete"]:
            return None
        target_key = progress.get("group_key")
        total = int(progress["total"] or 0)
        url = progress.get("url") or ""
        target_urls = set(progress.get("urls") or ([url] if url else []))
        target_stem = media_stem(url) if url else ""
        pieces = []
        direct = None
        with self._io_lock:
            files = list(self.files)
        for item in files:
            p_url = str(item.get("url") or "")
            parsed = parse_byte_range(str(item.get("content_range") or ""))
            p_total = parsed[2] if parsed and parsed[2] else None
            key = media_group_key(p_url, p_total, str(item.get("content_type") or ""))
            is_match = False
            if target_key and key == target_key:
                is_match = True
            elif p_url in target_urls:
                is_match = True
            elif target_stem and media_stem(p_url) == target_stem:
                if not p_total or not total or p_total == total:
                    is_match = True
            if not is_match:
                continue
            if int(item.get("status") or 0) == 200:
                direct = item
                continue
            if parsed is None:
                continue
            pieces.append((parsed[0], parsed[1], item))
        if direct is not None and int(direct.get("size") or 0) >= total:
            return {"path": direct["path"], "size": direct["size"], "url": url}
        pieces.sort(key=lambda item: item[0])
        if not pieces:
            return None
        first_start = pieces[0][0]
        if first_start > ASSEMBLE_PAD_MAX_BYTES:
            return None
        stem = Path(urlsplit(url).path).name or "media.mp4"
        stem = _NAME_RE.sub("_", stem).strip("._")[:80] or "media.mp4"
        if not stem.lower().endswith(".mp4"):
            stem = f"{stem}.mp4"
        path = self.out_dir / f"full_{stem}"
        cursor = 0
        padded_bytes = 0
        try:
            with path.open("wb") as handle:
                for start, end, item in pieces:
                    if start > cursor:
                        gap_size = start - cursor
                        if gap_size <= ASSEMBLE_PAD_MAX_BYTES:
                            handle.write(b"\x00" * gap_size)
                            cursor = start
                            padded_bytes += gap_size
                        else:
                            path.unlink(missing_ok=True)
                            return None
                    body = Path(item["path"]).read_bytes()
                    if start + len(body) < end:
                        end = start + len(body)
                    if end <= start:
                        continue
                    if start < cursor:
                        skip = cursor - start
                        if skip >= len(body):
                            continue
                        body = body[skip:]
                    handle.write(body)
                    cursor += len(body)
                if total and cursor < total:
                    gap_size = total - cursor
                    if gap_size <= ASSEMBLE_PAD_MAX_BYTES:
                        handle.write(b"\x00" * gap_size)
                        cursor = total
                        padded_bytes += gap_size
                    else:
                        path.unlink(missing_ok=True)
                        return None
        except Exception:
            path.unlink(missing_ok=True)
            return None
        if total and (cursor < total or path.stat().st_size < total):
            path.unlink(missing_ok=True)
            return None
        if padded_bytes > 0:
            log(f"  [재생 패킷 복원] 미세 누락 총 {padded_bytes} bytes를 무음/널 패딩으로 채워 온전한 영상({path.stat().st_size} bytes)으로 완성했습니다.")
        return {"path": str(path), "size": path.stat().st_size, "url": url}

    def summary(self) -> dict[str, Any]:
        self._stop_direct_download()
        # 수신이 끝났다. 미뤄 둔 스트림을 이제 와서 시작하지 않는다.
        self._stream_deferred.clear()
        self._finish_tap()
        self.drain()
        # 끝나지 않은 요청이 받아 둔 바이트도 실제로 받은 것이다. 버리지 않고 조각으로 남긴다.
        self.checkpoint_streams()
        assembled = self.assemble()
        progress = self.media_progress()
        output_url = (assembled or {}).get("url") or ""
        output_content_type = next(
            (item.get("content_type") or "" for item in self.files if item.get("url") == output_url), ""
        )
        with self._trace_lock:
            capture_trace = list(self._capture_trace)
            trace_count = self._trace_count
            event_counts = dict(self.event_counts)
        gaps = [[start, end] for start, end in progress.get("gaps") or []]
        total = int(progress["total"] or 0)
        main_stem = media_stem(str(progress.get("url") or ""))
        # 이번 실행에서 재생으로 받아 본편에 들어간 바이트. 나머지 스트림 수신은 낮은 화질이거나 다시 받은 구간이다.
        main_stream_bytes = 0
        for item in self.files:
            parsed = parse_byte_range(str(item.get("content_range") or ""))
            if (not item.get("resumed") and not item.get("via") and parsed and total and parsed[2] == total
                    and media_stem(str(item.get("url") or "")) == main_stem):
                main_stream_bytes += int(item.get("size") or 0)
        with _STREAM_CUTS_LOCK:
            cuts = list(_STREAM_CUTS)
        stream_cuts = [{
            "at": datetime.fromtimestamp(at).astimezone().isoformat(timespec="milliseconds"),
            # 같은 시각에 수신이 끊긴 다른 캡처 수. 0 이 아니면 이 탭만의 문제가 아니다.
            "shared_with": len({owner for other, owner in cuts
                                if owner != id(self) and abs(other - at) <= SHARED_CUT_WINDOW_SECONDS}),
        } for at in self._stream_cuts[-50:]]
        hosts = self._frame_hosts()
        payload = {
            "ok": bool(self.files),
            "files": list(self.files),
            "skipped": list(self.skipped),
            "skipped_count": self.skipped_count,
            "seen_count": self.seen_count,
            "request_count": self.request_count,
            "response_count": self.response_count,
            "seen_samples": list(self.seen_samples),
            "request_samples": list(self.request_samples),
            "response_samples": list(self.response_samples),
            "cache_disabled": self.cache_disabled,
            "service_worker_bypassed": self.service_worker_bypassed,
            "route_installed": self.route_installed,
            "route_error": self.route_error,
            "cache_error": self.cache_error,
            "capture_errors": list(self.capture_errors),
            "capture_mode": self.capture_mode,
            "cdp_sessions": self.cdp_sessions,
            "cdp_responses": self.cdp_responses,
            "cdp_finished": self.cdp_finished,
            "frame_attach_skipped": self.frame_attach_skipped,
            "frame_errors": list(self.frame_errors),
            "media_seen": self.media_seen,
            "tap_status": self.tap_status,
            "tap_error": self.tap_error,
            "tap_sessions": self.tap_sessions,
            "tap_paused": self.tap_paused,
            "tap_saved": self.tap_saved,
            "tap_bytes": self.tap_bytes,
            "stream_bytes": self.stream_bytes,
            "stop_reason": self.stop_reason,
            "last_range_received": self.last_range_received,
            "chunks_attempted": self.chunks_attempted,
            "chunks_saved": len(self.files),
            "aborted_gaps": len(self._aborted_gaps),
            "bytes": sum(item["size"] for item in self.files),
            "covered": progress["covered"],
            "total": progress["total"],
            "complete": bool(assembled),
            # 완성하지 못했지만 조각은 남아 있다. 같은 폴더로 다시 실행하면 이 조각을 이어 쓴다.
            "partial": bool(self.files) and not assembled,
            "contiguous_bytes": gaps[0][0] if gaps else progress["covered"],
            "gaps": gaps[:20],
            "resumed_files": self.resumed_files,
            "frame_fetch_ok": self.frame_fetch_ok,
            "frame_fetch_bytes": self.frame_fetch_bytes,
            "metrics": {
                "covered_ratio": round(progress["covered"] / total, 4) if total else None,
                "wasted_stream_bytes": max(0, self.stream_bytes - main_stream_bytes),
                "stream_cuts": stream_cuts,
                "shared_stream_cuts": sum(1 for cut in stream_cuts if cut["shared_with"]),
                "events": event_counts,
            },
            "service_workers": [
                {"version_id": version_id, **state} for version_id, state in self._sw_state.items()
                if not hosts or state.get("host") in hosts
            ][:20],
            "output": (assembled or {}).get("path") or "",
            "output_content_type": output_content_type,
            "output_extension": Path(urlsplit(output_url).path).suffix.lower(),
            "capture_dir": str(self.out_dir),
            "capture_trace": capture_trace,
            "capture_trace_dropped": max(0, trace_count - len(capture_trace)),
        }
        try:
            self.out_dir.mkdir(parents=True, exist_ok=True)
            (self.out_dir / "playback_capture.json").write_text(
                json.dumps(sanitize(payload), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass
        log_event(
            "playback_capture",
            "summary",
            f"저장 {len(self.files)}개 / {payload['bytes']} bytes, 건너뜀 {self.skipped_count}개",
            capture_dir=str(self.out_dir),
            saved=len(self.files),
            skipped=self.skipped_count,
            bytes=payload["bytes"],
            seen=self.seen_count,
            requests=self.request_count,
            responses=self.response_count,
            cache_disabled=self.cache_disabled,
            route_installed=self.route_installed,
            capture_mode=self.capture_mode,
            cdp_sessions=self.cdp_sessions,
            cdp_responses=self.cdp_responses,
            cdp_finished=self.cdp_finished,
        )
        return payload

    def _note_error(self, detail: str) -> None:
        """cache_error는 첫 오류만 담는다. 중단 사유를 가리지 않게 서로 다른 오류를 함께 남긴다."""
        self.cache_error = self.cache_error or detail
        if detail not in self.capture_errors and len(self.capture_errors) < 8:
            self.capture_errors.append(detail)

    def _trace(self, event: str, **fields: Any) -> None:
        entry = sanitize({
            "timestamp": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "event": event,
            **fields,
        })
        with self._trace_lock:
            self._trace_count += 1
            count = self._trace_count
            self._capture_trace.append(entry)
            if len(self._capture_trace) > TRACE_LIMIT:
                self._capture_trace.pop(0)
        if count <= 200 or event.endswith("_error") or event.endswith("_failed"):
            log_event("playback_capture", f"trace_{event}", level="DEBUG",
                      capture_dir=str(self.out_dir), **fields)

    def _sample(self, bucket: list[dict[str, Any]], item: dict[str, Any], limit: int = 40, *, interesting: bool = False) -> None:
        """일반 요청은 앞부분만, 재생으로 보이는 요청은 밀려나지 않게 남긴다."""
        hits = sum(1 for saved in bucket if saved.get("interesting"))
        if interesting:
            if hits < limit:
                bucket.append(item)
            return
        plain = len(bucket) - hits
        if plain < 15:
            bucket.append(item)

    def _claim_key(self, url: str, request_range: str, content_range: str = "", request_id: str = "") -> str:
        """같은 URL의 다른 Range를 하나로 합치지 않는다. 요청 Range가 비어 있어도 본문 범위로 구분한다."""
        if request_id:
            return f"{url}|id:{request_id}"
        if content_range:
            return f"{url}|cr:{content_range}"
        if request_range:
            return f"{url}|rr:{request_range}"
        return ""

    def _on_frame_attached(self, frame) -> None:
        self._pending_frames.append(frame)

    def _on_frame_navigated(self, frame) -> None:
        self._pending_frames.append(frame)

    def attach_frames(self, page=None, frames=None) -> None:
        """페이지와 교차 출처 iframe에 Network 관찰을 붙인다. 이벤트 안에서는 호출하지 않는다."""
        page = page or self._page
        targets: list[Any] = []
        pending = self._pending_frames
        self._pending_frames = []
        targets.extend(pending)
        if frames is not None:
            targets.extend(frames)
        elif page is not None:
            targets.append(page)
            try:
                targets.extend(list(page.frames))
            except Exception:
                pass
        main = getattr(page, "main_frame", None) if page is not None else None
        for target in targets:
            if target is None or target is main:
                continue
            self._try_attach(target)

    def _frame_key(self, target) -> str:
        for owner in (target, getattr(target, "_impl_obj", None)):
            guid = getattr(owner, "_guid", None)
            if guid:
                return str(guid)
        return f"id:{id(target)}"

    def _try_attach(self, target) -> None:
        key = self._frame_key(target)
        if key in self._attached_ids or key in self._dead_frames:
            return
        url = str(getattr(target, "url", "") or "")
        if self._skipped_frame_url.get(key) == url:
            self.frame_attach_skipped += 1
            return
        context = getattr(target, "context", None)
        if context is None:
            page = getattr(target, "page", None)
            context = getattr(page, "context", None)
        if context is None or not hasattr(context, "new_cdp_session"):
            self._note_frame_error("no_cdp_context")
            return
        try:
            session = context.new_cdp_session(target)
        except Exception as exc:
            text = str(exc)
            if "separate CDP session" in text or "No target with given id" in text or "Frame has been detached" in text:
                self.frame_attach_skipped += 1
                if "separate CDP session" in text:
                    self._skipped_frame_url[key] = url
                else:
                    self._dead_frames.add(key)
                return
            self._note_frame_error(f"{type(exc).__name__}: {text[:120]}")
            return
        self._attached_ids.add(key)
        self._wire_session(session)

    def _note_frame_error(self, message: str) -> None:
        if len(self.frame_errors) < 12:
            self.frame_errors.append(message)
    def _wire_session(self, session) -> None:
        sid = id(session)
        self._cdp_sessions.append(session)
        self._cdp_session_by_id[sid] = session
        self.cdp_sessions += 1
        try:
            session.send("Network.enable")
        except Exception as exc:
            self._note_error(f"cdp_enable:{type(exc).__name__}")
            self._trace("cdp_enable_error", session_id=sid, error=mask_text(str(exc))[:300],
                        error_type=type(exc).__name__)
        session.on("Network.requestWillBeSent", lambda event, key=sid: self._on_cdp_request(key, event))
        session.on("Network.responseReceived", lambda event, key=sid: self._on_cdp_response(key, event))
        session.on("Network.dataReceived", lambda event, key=sid: self._on_cdp_data(key, event))
        session.on(
            "Network.loadingFinished",
            lambda event, sess=session, key=sid: self._on_cdp_finished(sess, key, event),
        )
        session.on("Network.loadingFailed", lambda event, key=sid: self._on_cdp_failed(key, event))
        # 서비스워커의 상태 변화만 관찰한다. 워커에 붙지 않고 동작도 바꾸지 않는다.
        try:
            session.send("ServiceWorker.enable")
        except Exception as exc:
            self._trace("sw_observe_error", session_id=sid, error_type=type(exc).__name__,
                        error=mask_text(str(exc))[:200])
        session.on("ServiceWorker.workerVersionUpdated", self._on_sw_versions)
        session.on("ServiceWorker.workerRegistrationUpdated", self._on_sw_registrations)

    def _frame_hosts(self) -> set[str]:
        """이 탭에 열려 있는 프레임의 호스트. 다른 사이트의 서비스워커를 기록에서 빼는 데 쓴다."""
        hosts: set[str] = set()
        page = self._page
        if page is None:
            return hosts
        try:
            for frame in list(page.frames):
                host = urlsplit(str(frame.url or "")).netloc.lower()
                if host:
                    hosts.add(host)
        except Exception:
            pass
        return hosts

    def _on_sw_versions(self, event: dict[str, Any]) -> None:
        """서비스워커가 멈추거나 교체되면 그 워커가 내주던 미디어 응답이 함께 끊긴다. 상태가 바뀔 때만 남긴다."""
        hosts: set[str] | None = None
        for version in event.get("versions") or []:
            version_id = str(version.get("versionId") or "")
            script = str(version.get("scriptURL") or "")
            if not version_id:
                continue
            parts = urlsplit(script)
            state = {
                "host": parts.netloc.lower(),
                "script": Path(parts.path).name[:80],
                "running": str(version.get("runningStatus") or ""),
                "status": str(version.get("status") or ""),
            }
            if self._sw_state.get(version_id) == state:
                continue
            self._sw_state[version_id] = state
            if hosts is None:
                hosts = self._frame_hosts()
            # 프레임이 열리기 전에는 어느 워커가 이 탭의 것인지 모른다. 상태만 기억하고 기록은 하지 않는다.
            if state["host"] in hosts and self._sw_traces < SW_TRACE_LIMIT:
                self._sw_traces += 1
                self._trace("sw_version", version_id=version_id, script=state["script"],
                            running=state["running"], status=state["status"])

    def _on_sw_registrations(self, event: dict[str, Any]) -> None:
        hosts: set[str] | None = None
        for registration in event.get("registrations") or []:
            registration_id = str(registration.get("registrationId") or "")
            deleted = bool(registration.get("isDeleted"))
            if not registration_id or self._sw_registrations.get(registration_id) == deleted:
                continue
            first = registration_id not in self._sw_registrations
            self._sw_registrations[registration_id] = deleted
            if first and not deleted:
                continue
            if hosts is None:
                hosts = self._frame_hosts()
            scope = str(registration.get("scopeURL") or "")
            if urlsplit(scope).netloc.lower() in hosts and self._sw_traces < SW_TRACE_LIMIT:
                self._sw_traces += 1
                self._trace("sw_registration", registration_id=registration_id, deleted=deleted,
                            scope=mask_url(scope))

    def _release_interception(self, session) -> None:
        """이전 page.route 가 Chrome에 남긴 요청 멈춤을 푼다. 캐시와 서비스워커는 건드리지 않는다."""
        for method, params in (
            ("Fetch.disable", {}),
            ("Network.setRequestInterception", {"patterns": []}),
        ):
            try:
                session.send(method, params)
            except Exception:
                continue

    def _meta_key(self, sid: int, request_id: str) -> tuple[int, str]:
        return sid, str(request_id or "")

    def _on_cdp_request(self, sid: int, event: dict[str, Any]) -> None:
        request = event.get("request") or {}
        url = str(request.get("url") or "")
        request_id = str(event.get("requestId") or "")
        if not url or not request_id:
            return
        headers = request.get("headers")
        slot = self._cdp_meta.setdefault(self._meta_key(sid, request_id), {})
        slot["url"] = url
        slot["method"] = str(request.get("method") or "").upper()
        slot["request_range"] = _cdp_header(headers, "range")
        slot["fragment"] = str(request.get("urlFragment") or "")
        slot["resource_type"] = _cdp_resource_type(str(event.get("type") or slot.get("resource_type") or ""))
        slot["headers"] = dict(headers or {})
        if (slot["method"] != "OPTIONS" and slot["resource_type"] != "preflight"
                and looks_like_playback_request(url, slot["resource_type"], headers)):
            slot["request_at"] = time.monotonic()
            self._media_fragments[url] = slot["fragment"]
            if isinstance(headers, dict) and headers:
                self._captured_headers[url] = dict(headers)
            self._trace("cdp_request", session_id=sid, request_id=request_id, url=mask_url(url),
                        method=slot["method"], resource_type=slot["resource_type"],
                        request_range=slot["request_range"], has_fragment=bool(slot["fragment"]))

    def _on_cdp_data(self, sid: int, event: dict[str, Any]) -> None:
        """이벤트에서는 청크만 큐에 넣고, 파일 쓰기는 drain에서 한다."""
        request_id = str(event.get("requestId") or "")
        slot = self._cdp_meta.get(self._meta_key(sid, request_id))
        if not request_id or slot is None:
            return
        if slot.get("method") == "OPTIONS" or slot.get("resource_type") == "preflight":
            return
        url = str(slot.get("url") or "")
        resource_type = str(slot.get("resource_type") or "")
        content_type = str(slot.get("content_type") or "")
        content_range = str(slot.get("content_range") or "")
        if not self._response_might_be_media(url, resource_type, content_type, content_range):
            if not looks_like_playback_request(
                url, resource_type, {"range": slot.get("request_range") or ""},
            ):
                return
        slot["data_at"] = time.monotonic()
        slot["data_events"] = int(slot.get("data_events") or 0) + 1
        slot["network_data_bytes"] = int(slot.get("network_data_bytes") or 0) + int(event.get("dataLength") or 0)
        encoded = event.get("data")
        if not encoded:
            # 스트림을 켜기 전에 지나간 바이트다. 켠 뒤의 이벤트에는 항상 data 가 실린다.
            slot["unstreamed_bytes"] = int(slot.get("unstreamed_bytes") or 0) + int(event.get("dataLength") or 0)
            return
        if not request_id:
            return
        try:
            raw = base64.b64decode(encoded) if event.get("base64Encoded", True) else str(encoded).encode("utf-8", "replace")
        except Exception:
            return
        if not raw:
            return
        slot["payload_bytes"] = int(slot.get("payload_bytes") or 0) + len(raw)
        self._pending_chunks.append((sid, request_id, raw))

    def _write_chunk(self, sid: int, request_id: str, raw: bytes) -> None:
        key = self._meta_key(sid, request_id)
        try:
            path = self._chunk_paths.get(key)
            if path is None:
                self.out_dir.mkdir(parents=True, exist_ok=True)
                safe_id = _NAME_RE.sub("_", request_id)[:40] or "request"
                path = self.out_dir / f".chunk_{sid}_{safe_id}.bin"
                self._chunk_paths[key] = path
            with path.open("ab") as handle:
                handle.write(raw)
            self.stream_bytes += len(raw)
        except Exception as exc:
            self._note_error(f"chunk_write:{type(exc).__name__}: {mask_text(str(exc))[:200]}")
            self._trace("chunk_write_error", session_id=sid, request_id=request_id,
                        error_type=type(exc).__name__, error=mask_text(str(exc))[:300])

    def _start_direct_media_download(
        self,
        url: str,
        content_range: str = "",
        content_type: str = "",
        headers: dict[str, str] | None = None,
    ) -> None:
        """포착된 본편 미디어 URL에 대해 백그라운드 직접 스트림 다운로드를 개시한다."""
        if self._page is None:
            return
        referer = str(getattr(self._page, "url", "") or "")
        with self._direct_lock:
            if self._direct_download_url:
                return
            self._direct_download_url = url
            self._direct_state = "pending"
            parsed = parse_byte_range(content_range)
            if parsed and parsed[2]:
                self._direct_total = parsed[2]
            dest = self.out_dir / "media_stream.mp4"
            self._direct_path = dest

        self._trace("direct_start", url=mask_url(url), content_range=content_range,
                    content_type=content_type, request_range="bytes=0-")
        thread = threading.Thread(
            target=self._run_direct_download,
            args=(url, content_range, content_type, dest, referer, headers),
            name="direct-media-downloader",
            daemon=True,
        )
        self._direct_download_thread = thread
        thread.start()

    def direct_state(self) -> str:
        with self._direct_lock:
            return self._direct_state

    def direct_url(self) -> str:
        with self._direct_lock:
            return self._direct_download_url

    def _direct_covers(self, url: str) -> bool:
        """직접 다운로드가 이 URL을 정상 수신 중이거나 다 받았으면 브라우저 쪽 본문은 필요 없다."""
        with self._direct_lock:
            return bool(url) and url == self._direct_download_url and self._direct_state in ("streaming", "complete")

    def _defers_stream(self, url: str, received: int) -> bool:
        """이 URL의 CDP 스트림을 지금 시작하지 않아도 되는지."""
        if not url:
            return False
        with self._direct_lock:
            if url != self._direct_download_url:
                return False
            state = self._direct_state
        if state in ("streaming", "complete"):
            return True
        # 접속 중에는 결과를 모른다. 실패해도 응답 처음부터 받을 수 있는 동안만 기다린다.
        return state == "pending" and received < DEFER_PENDING_MAX_BYTES

    def _stop_direct_download(self) -> None:
        thread = self._direct_download_thread
        if thread is None:
            return
        self.tap_cancel = True
        thread.join(timeout=20)
        if thread.is_alive():
            log_event("playback_capture", "direct_download_stop_failed",
                      "직접 다운로드 스레드가 종료되지 않았습니다.", level="ERROR", capture_dir=str(self.out_dir))
        else:
            self._direct_download_thread = None

    def _run_direct_download(
        self,
        url: str,
        content_range: str,
        content_type: str,
        dest: Path,
        referer: str,
        request_headers: dict[str, str] | None = None,
    ) -> None:
        total = self._direct_total
        parsed = parse_byte_range(content_range)
        if parsed and parsed[2]:
            total = parsed[2]
            with self._direct_lock:
                self._direct_total = total

        success = False
        headers_to_try: list[tuple[str, dict[str, str]]] = []

        # 전략 1: 브라우저가 실제 요청한 CDP 헤더 복제
        if request_headers:
            h1 = dict(request_headers)
            h1["Range"] = "bytes=0-"
            headers_to_try.append(("browser_headers", h1))

        # 전략 2: Referer / Origin 을 제외한 표준 헤더 (GCS 버킷 등 403 차단 방지)
        h2 = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Range": "bytes=0-",
            "Accept": "*/*",
            "Accept-Encoding": "identity",
        }
        headers_to_try.append(("no_referer", h2))

        # 전략 3: 페이지 Referer 포함
        if referer:
            h3 = dict(h2)
            h3["Referer"] = referer
            headers_to_try.append(("with_referer", h3))

        resp = None
        used_headers: dict[str, str] = {}
        refusals: list[Any] = []
        for strategy, hdrs in headers_to_try:
            if self.tap_cancel:
                break
            try:
                opened = self._open_direct(url, hdrs)
                if opened.status in (200, 206):
                    resp = opened
                    used_headers = hdrs
                    self._trace("direct_strategy_success", strategy=strategy, status=resp.status)
                    break
                opened.close()
            except Exception as exc:
                refusals.append(getattr(exc, "code", None))
                self._trace("direct_strategy_error", strategy=strategy, error=str(exc)[:200])
                continue
        if resp is None and refusals and all(code in GAP_FILL_REJECTED_STATUS for code in refusals):
            self._note_direct_rejected(url)

        if resp is not None:
            resumes = 0
            with dest.open("wb") as handle:
                while resp is not None:
                    start = self._direct_bytes
                    try:
                        with resp:
                            resp_range = resp.headers.get("Content-Range", "")
                            self._trace("direct_response", url=mask_url(url), status=resp.status,
                                        content_range=resp_range, content_length=resp.headers.get("Content-Length", ""),
                                        resume_from=start)
                            p = parse_byte_range(resp_range)
                            if start == 0:
                                if resp.status == 206 and (p is None or p[0] != 0):
                                    raise ValueError("direct response has an invalid Content-Range")
                            elif resp.status != 206 or p is None or p[0] != start:
                                raise ValueError("direct resume response has an invalid Content-Range")
                            if p and p[2]:
                                total = p[2]
                                with self._direct_lock:
                                    self._direct_total = total
                            elif not total:
                                cl = resp.headers.get("Content-Length", "")
                                if cl.isdigit():
                                    total = int(cl)
                                    with self._direct_lock:
                                        self._direct_total = total
                            with self._direct_lock:
                                self._direct_state = "streaming"

                            while True:
                                if self.tap_cancel:
                                    break
                                chunk = resp.read(256 * 1024)
                                if not chunk:
                                    break
                                handle.write(chunk)
                                with self._direct_lock:
                                    self._direct_bytes += len(chunk)
                                    self.last_range_received = f"bytes 0-{self._direct_bytes - 1}/{total or '*'}"
                            success = bool(
                                self._direct_bytes > 0 and not self.tap_cancel
                                and (resp.status != 206 or (p is not None and p[2] is not None))
                            )
                    except Exception as exc:
                        success = False
                        detail = f"direct_download_stream:{type(exc).__name__}: {mask_text(str(exc))[:200]}"
                        self._note_error(detail)
                        log_event("playback_capture", "direct_download_stream_error", detail, level="ERROR", capture_dir=str(self.out_dir))
                        self._trace("direct_stream_error", url=mask_url(url), error_type=type(exc).__name__,
                                    error=mask_text(str(exc))[:300])
                    resp = None
                    received = self._direct_bytes
                    if (self.tap_cancel or not total or received <= 0 or received >= total
                            or received <= start or resumes >= DIRECT_RESUME_ATTEMPTS):
                        break
                    # 끊긴 위치부터 이어 받는다. 그동안 브라우저 쪽 스트림은 계속 미뤄 둔다.
                    resumes += 1
                    handle.flush()
                    resume_headers = dict(used_headers)
                    resume_headers.pop("range", None)
                    resume_headers["Range"] = f"bytes={received}-"
                    try:
                        opened = self._open_direct(url, resume_headers)
                        if opened.status == 206:
                            resp = opened
                        else:
                            opened.close()
                            self._trace("direct_resume_error", url=mask_url(url), status=opened.status, attempt=resumes)
                    except Exception as exc:
                        self._trace("direct_resume_error", url=mask_url(url), error=mask_text(str(exc))[:200],
                                    attempt=resumes)
        else:
            success = False
            detail = "direct_download: 모든 요청 헤더 전략이 실패함(403 또는 연결 오류)"
            self._note_error(detail)
            log_event("playback_capture", "direct_download_error", detail, level="ERROR", capture_dir=str(self.out_dir))
            self._trace("direct_error", url=mask_url(url), error="all_strategies_failed")

        with self._direct_lock:
            final_bytes = self._direct_bytes
            final_total = self._direct_total or (final_bytes if success else 0)
            self._direct_total = final_total
            self._direct_complete = bool(success and final_total and final_bytes == final_total)
            self._direct_state = "complete" if self._direct_complete else "failed"
        self._trace("direct_finished", url=mask_url(url), bytes=final_bytes, total=final_total,
                    complete=self._direct_complete, cancelled=self.tap_cancel)

        if final_bytes > 0:
            with self._io_lock:
                item = {
                    "url": url,
                    "status": 200 if self._direct_complete else 206,
                    "content_type": content_type or "video/mp4",
                    "content_range": f"bytes 0-{final_bytes - 1}/{final_total or '*'}",
                    "request_range": "bytes=0-",
                    "path": str(dest),
                    "size": final_bytes,
                    "truncated": not self._direct_complete,
                    "via": "direct_stream",
                }
                if self._direct_complete:
                    self.files = [f for f in self.files if f.get("url") != url]
                self.files.append(item)

    @staticmethod
    def _open_direct(url: str, headers: dict[str, str]):
        import urllib.request

        req = urllib.request.Request(url)
        for k, v in headers.items():
            if k.lower() in ("host", "content-length"):
                continue
            req.add_header(k, v)
        return urllib.request.urlopen(req, timeout=10)

    def _fetch_media_direct(self, url: str, content_range: str = "", referer: str = "") -> bytes:
        """포착된 미디어 URL에 대해 브라우저 세션/헤더 기반으로 직접 본문을 수신한다."""
        import urllib.request
        range_header = request_range_from_response(content_range)
        self._direct_fetch_status = 0
        self._trace("fallback_start", url=mask_url(url), request_range=range_header,
                    content_range=content_range)
        if content_range and not range_header:
            log_event("playback_capture", "direct_range_error", "잘못된 Range 헤더", level="ERROR",
                      capture_dir=str(self.out_dir))
            self._trace("fallback_range_error", url=mask_url(url), content_range=content_range)
            return b""

        def validate(body: bytes, status: int, response_range: str) -> bytes:
            if range_header and status != 206:
                raise ValueError(f"Range 요청에 HTTP {status} 응답")
            expected = parse_byte_range(content_range)
            actual = parse_byte_range(response_range)
            if expected and len(body) != expected[1] - expected[0]:
                raise ValueError("Range 응답 본문 길이 불일치")
            if expected and actual and actual[:2] != expected[:2]:
                raise ValueError("Content-Range 응답 범위 불일치")
            return body

        headers_to_try: list[dict[str, str]] = []
        captured = self._captured_headers.get(url) or {}
        if captured:
            h_captured = {k: v for k, v in captured.items() if k.lower() not in ("content-length", "host", "accept-encoding")}
            if range_header:
                h_captured["Range"] = range_header
            headers_to_try.append(h_captured)

        h_clean = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Accept": "*/*",
        }
        if range_header:
            h_clean["Range"] = range_header
        headers_to_try.append(h_clean)

        if referer:
            h_ref = dict(h_clean)
            h_ref["Referer"] = referer
            headers_to_try.append(h_ref)

        for hdrs in headers_to_try:
            try:
                req = urllib.request.Request(url)
                for k, v in hdrs.items():
                    req.add_header(k, v)
                with urllib.request.urlopen(req, timeout=10) as resp:
                    body = validate(resp.read(), resp.status, resp.headers.get("Content-Range", ""))
                    self._direct_fetch_status = 0
                    self._trace("fallback_direct_finished", url=mask_url(url), status=resp.status, bytes=len(body))
                    return body
            except Exception as exc:
                code = getattr(exc, "code", None)
                if isinstance(code, int):
                    self._direct_fetch_status = code
                detail = f"direct_fetch:{type(exc).__name__}: {mask_text(str(exc))[:200]}"
                self._trace("fallback_direct_error", url=mask_url(url), error_type=type(exc).__name__,
                            error=mask_text(str(exc))[:300], status=getattr(exc, "code", None))
        if self._direct_fetch_status in GAP_FILL_REJECTED_STATUS:
            self._note_direct_rejected(url)

        # 파이썬 직접 연결 실패 시 브라우저 evaluate fetch 시도
        if self._page and not self._page.is_closed():
            page_url = str(getattr(self._page, "url", "") or "")
            media_netloc = urlsplit(url).netloc.lower()
            page_netloc = urlsplit(page_url).netloc.lower() if page_url else ""
            # GCS 등 cross-origin 스토리지 주소는 웹페이지 JS fetch 시 CORS 위반(MissingAllowOriginHeader)으로
            # 브라우저 렌더러를 멈추게 하므로 호출하지 않음
            if page_netloc and media_netloc and ("storage.googleapis.com" in media_netloc or "google" in media_netloc or page_netloc != media_netloc):
                self._trace("fallback_browser_skipped_cors", url=mask_url(url))
                return b""
            try:
                raw_b64 = self._page.evaluate(
                    """async ([targetUrl, rangeHeader]) => {
                            const controller = new AbortController();
                            const timer = setTimeout(() => controller.abort(), 3000);
                            try {
                                const opts = { credentials: 'include', signal: controller.signal };
                                if (rangeHeader) opts.headers = { 'Range': rangeHeader };
                                const r = await fetch(targetUrl, opts);
                                if (!r.ok) throw new Error(`HTTP ${r.status}`);
                                const buf = await r.arrayBuffer();
                                const arr = new Uint8Array(buf);
                                let binary = '';
                                const chunk = 8192;
                                for (let i = 0; i < arr.length; i += chunk) {
                                    binary += String.fromCharCode.apply(null, arr.subarray(i, i + chunk));
                                }
                                return {body: btoa(binary), status: r.status, range: r.headers.get('content-range') || ''};
                            } finally {
                                clearTimeout(timer);
                            }
                    }""",
                    [url, range_header],
                )
                if raw_b64 and raw_b64.get("body"):
                    body = validate(base64.b64decode(raw_b64["body"]), int(raw_b64["status"]), raw_b64["range"])
                    self._trace("fallback_browser_finished", url=mask_url(url), status=int(raw_b64["status"]),
                                content_range=raw_b64["range"], bytes=len(body))
                    return body
                self._trace("fallback_browser_empty", url=mask_url(url),
                            status=raw_b64.get("status") if raw_b64 else None)
            except Exception as exc:
                detail = f"browser_fetch:{type(exc).__name__}: {mask_text(str(exc))[:200]}"
                log_event("playback_capture", "browser_fetch_error", detail, level="ERROR",
                          capture_dir=str(self.out_dir))
                self._trace("fallback_browser_error", url=mask_url(url), error_type=type(exc).__name__,
                            error=mask_text(str(exc))[:300])
        else:
            self._trace("fallback_browser_unavailable", url=mask_url(url))
        return b""

    def _start_stream(self, sid: int, request_id: str) -> None:
        key = self._meta_key(sid, request_id)
        if key not in self._cdp_meta or key in self._stream_attempted:
            return
        slot = self._cdp_meta[key]
        url = str(slot.get("url") or "")
        if self._defers_stream(url, int(slot.get("network_data_bytes") or 0)):
            # 같은 바이트가 CDP 이벤트(base64)로 Chrome 브라우저 프로세스를 한 번 더 지나가지 않게 한다.
            # 요청이 끝나기 전에 직접 다운로드가 실패하면 다음 drain 에서 시작한다.
            slot["deferred"] = True
            self._stream_deferred.append((sid, request_id))
            return
        slot.pop("deferred", None)
        self._stream_attempted.add(key)
        session = self._cdp_session_by_id.get(sid)
        if session is None:
            return
        try:
            result = session.send("Network.streamResourceContent", {"requestId": request_id}) or {}
            buffered = result.get("bufferedData") or ""
            raw = base64.b64decode(buffered) if buffered else b""
            # 스트림을 켜기 전에 지나간 바이트(data 없는 dataReceived 의 합)보다 버퍼가 짧으면 Chrome 이 앞부분을 버린 것이다.
            # 이후 청크는 이미 받은 위치에서 이어지므로, 응답 처음에 놓으면 파일이 어긋난다.
            received = int(slot.get("unstreamed_bytes") or 0)
            if len(raw) < received:
                slot["stream_offset"] = received
                parsed = parse_byte_range(str(slot.get("content_range") or ""))
                start = parsed[0] if parsed else 0
                self._uncaptured.append((url, start, start + received))
                self._trace("cdp_stream_late", session_id=sid, request_id=request_id, url=mask_url(url),
                            received_before_stream=received, buffered_bytes=len(raw))
                raw = b""
            if raw:
                self._write_chunk(sid, request_id, raw)
            self._trace("cdp_stream_started", session_id=sid, request_id=request_id,
                        buffered_bytes=len(raw), stream_offset=int(slot.get("stream_offset") or 0))
        except Exception as exc:
            detail = f"stream_body:{type(exc).__name__}: {mask_text(str(exc))[:200]}"
            self._note_error(detail)
            log_event("playback_capture", "stream_body_error", detail, level="ERROR",
                      capture_dir=str(self.out_dir))
            slot = self._cdp_meta.get(key) or {}
            # 요청 시작을 보지 못한 세션은 그 본문을 받을 수 없다. 세션이 요청보다 늦게 붙은 경우다.
            tracked = "method" in slot
            self._trace("cdp_stream_error", session_id=sid, request_id=request_id,
                        error_type=type(exc).__name__, error=mask_text(str(exc))[:300],
                        request_tracked=tracked)
            self._queue_browser_fallback(slot)
            url = str(slot.get("url") or "")
            if not tracked and url and not self._player_reloaded and url not in self._untracked_media:
                self._untracked_media.append(url)

    def _queue_reload_for_uncaptured(self) -> None:
        """브라우저가 이미 지나간 구간이 비어 있고 직접 다운로드도 채우지 못하면 플레이어 재로드를 예약한다."""
        if self._uncaptured_reloaded or not self._uncaptured:
            return
        if self.direct_state() in ("pending", "streaming"):
            return
        progress = self.media_progress()
        if progress.get("complete"):
            self._uncaptured.clear()
            return
        if progress.get("unplaced_stream") or self.expected_total > int(progress.get("total") or 0):
            # 플레이어가 더 큰 파일(높은 화질)로 옮겨 갔거나 옮겨 가는 중이다. 그 파일이 본편이 되면
            # 이전 파일에서 놓친 구간은 필요 없다. 여기서 다시 불러오면 잘 받고 있는 요청을 끊는다.
            return
        main_url = str(progress.get("url") or "")
        gaps = progress.get("gaps") or []
        for url, start, end in self._uncaptured:
            if url != main_url:
                continue
            if any(max(gap_start, start) < min(gap_end, end) for gap_start, gap_end in gaps):
                self._uncaptured_reloaded = True
                self._player_reloaded = False
                if url not in self._untracked_media:
                    self._untracked_media.append(url)
                self._trace("uncaptured_range_reload", url=mask_url(url), start=start, end=end,
                            direct_state=self.direct_state())
                break

    def reload_untracked_player(self) -> bool:
        """캡처하지 못한 미디어 구간이 있으면 그 프레임을 한 번 다시 불러온다.

        CDP 연결 전에 시작된 요청이거나, 스트림을 늦게 시작해 앞부분을 놓친 요청이다.
        다시 불러온 뒤의 요청은 시작부터 관찰되므로 본문 스트림을 받을 수 있다.
        """
        if self._player_reloaded:
            return False
        for url in self._untracked_media:
            frame = self._media_frames.get(url)
            if frame is None:
                continue
            self._player_reloaded = True
            # 이전 문서의 요청은 끝났다는 이벤트 없이 사라질 수 있다. 받아 둔 만큼은 먼저 조각으로 남긴다.
            self.checkpoint_streams()
            try:
                frame.evaluate("() => { location.reload(); }")
            except Exception as exc:
                detail = f"player_reload:{type(exc).__name__}: {mask_text(str(exc))[:200]}"
                self._note_error(detail)
                self._trace("player_reload_error", url=mask_url(url), error=detail)
                log_event("playback_capture", "player_reload_error", detail, level="ERROR",
                          capture_dir=str(self.out_dir))
                return False
            # 다시 불러오면 이전 문서의 미디어 주소는 더 쓰이지 않는다.
            self._untracked_media.clear()
            self._uncaptured.clear()
            self._stream_deferred.clear()
            self._browser_fallback_queue.clear()
            self._browser_fallback_failed = False
            self._trace("player_reloaded", url=mask_url(url))
            return True
        return False

    def frame_observed(self, frame) -> bool:
        """문서를 연 프레임의 네트워크 이벤트를 받을 CDP 세션이 준비됐는지."""
        url = str(getattr(frame, "url", "") or "")
        if not url.startswith(("http://", "https://")):
            return False
        key = self._frame_key(frame)
        return key in self._attached_ids or self._skipped_frame_url.get(key) == url

    def _queue_browser_fallback(self, slot: dict[str, Any]) -> None:
        url = str(slot.get("url") or "")
        parsed = parse_byte_range(str(slot.get("content_range") or ""))
        if not url or url in self._browser_fallback_urls or parsed is None or not parsed[2]:
            return
        self._browser_fallback_urls.add(url)
        self._browser_fallback_queue.append({
            "url": url, "total": parsed[2], "offset": 0,
            "content_type": str(slot.get("content_type") or ""),
            # 요청 시작을 본 경우에만 fragment 유무가 확정된다. 모르면 플레이어 DOM에서 찾는다.
            "fragment": slot.get("fragment"),
        })
        self._trace("browser_stream_queued", url=mask_url(url), total=parsed[2])

    def _drain_browser_fallback(self) -> None:
        if self._browser_fallback_failed or not self._browser_fallback_queue:
            return
        item = self._browser_fallback_queue.pop(0)
        url = item["url"]
        progress = self.media_progress()
        if progress["complete"] and progress["url"] == url:
            return
        frame = self._media_frames.get(url)
        if frame is None:
            if not item.get("waiting_for_frame"):
                item["waiting_for_frame"] = True
                self._trace("browser_stream_waiting_for_frame", url=mask_url(url))
            self._browser_fallback_queue.append(item)
            return
        start = item["offset"]
        end = min(start + BROWSER_FALLBACK_CHUNK_BYTES, item["total"]) - 1
        try:
            if not item.get("resolved"):
                item["resolved"] = True
                if item["fragment"] is None:
                    item["fragment"] = ""
                    found = frame.evaluate(_MEDIA_FRAGMENT_JS, url)
                    if isinstance(found, str) and found.startswith("#"):
                        item["fragment"] = found
                # fragment 값에는 실제 영상 위치가 들어 있을 수 있어 유무만 남긴다.
                self._trace("browser_stream_source", url=mask_url(url), has_fragment=bool(item["fragment"]))
            response = frame.evaluate(_BROWSER_RANGE_FETCH_JS, [url + item["fragment"], start, end])
            if not isinstance(response, dict) or response.get("status") != 206:
                raise ValueError("invalid browser Range response")
            content_range = str(response.get("content_range") or "")
            parsed = parse_byte_range(content_range)
            body = base64.b64decode(response.get("body") or "", validate=True)
            if parsed != (start, end + 1, item["total"]) or len(body) != end - start + 1:
                raise ValueError("browser Range response does not match the requested bytes")
            self._store(url, 206, item["content_type"], content_range, f"bytes={start}-{end}", body, "media")
        except Exception as exc:
            detail = f"{type(exc).__name__}: {mask_text(str(exc))[:300]}"
            self._browser_fallback_failed = True
            self._browser_fallback_queue.clear()
            self._note_error(f"browser_stream:{detail.splitlines()[0][:200]}")
            self._trace("browser_stream_error", url=mask_url(url), request_range=f"bytes={start}-{end}",
                        error=detail, has_fragment=bool(item["fragment"]))
            log_event("playback_capture", "browser_stream_error", detail, level="ERROR",
                      capture_dir=str(self.out_dir), media_url=url)
            return
        self._trace("browser_stream_chunk", url=mask_url(url), content_range=content_range, bytes=len(body))
        item["offset"] = end + 1
        if item["offset"] < item["total"]:
            self._browser_fallback_queue.append(item)

    def _on_cdp_response(self, sid: int, event: dict[str, Any]) -> None:
        self.cdp_responses += 1
        self.response_count += 1
        response = event.get("response") or {}
        request_id = str(event.get("requestId") or "")
        url = str(response.get("url") or "")
        slot = self._cdp_meta.setdefault(self._meta_key(sid, request_id), {})
        slot["url"] = url or slot.get("url") or ""
        slot["status"] = int(response.get("status") or 0)
        headers = response.get("headers")
        slot["content_type"] = response.get("mimeType") or _cdp_header(headers, "content-type")
        slot["content_range"] = _cdp_header(headers, "content-range")
        slot["content_length"] = _cdp_header(headers, "content-length")
        slot["resource_type"] = _cdp_resource_type(str(event.get("type") or slot.get("resource_type") or ""))
        if slot.get("method") == "OPTIONS" or slot["resource_type"] == "preflight":
            return
        interesting = self._response_might_be_media(
            slot["url"], slot["resource_type"], slot["content_type"], slot["content_range"],
        ) or looks_like_playback_request(slot["url"], slot["resource_type"], {"range": slot.get("request_range", "")})
        if interesting:
            self.media_seen += 1
            known = parse_byte_range(slot["content_range"])
            if known and known[2]:
                self.expected_total = max(self.expected_total, known[2])
                self._media_totals[slot["url"]] = known[2]
            self._trace("cdp_response", session_id=sid, request_id=request_id, url=mask_url(slot["url"]),
                        status=slot["status"], resource_type=slot["resource_type"],
                        content_type=slot["content_type"], content_range=slot["content_range"],
                        content_length=slot["content_length"], request_range=slot.get("request_range") or "",
                        protocol=response.get("protocol") or "",
                        from_disk_cache=bool(response.get("fromDiskCache")),
                        from_service_worker=bool(response.get("fromServiceWorker")),
                        request_tracked="method" in slot)
        self._sample(self.response_samples, {
            "url": slot["url"],
            "status": slot["status"],
            "resource_type": slot["resource_type"],
            "content_type": slot["content_type"],
            "content_range": slot["content_range"],
            "range": slot.get("request_range") or "",
            "interesting": interesting,
            "via": "cdp",
        }, interesting=interesting)
        if interesting and request_id and slot["status"] in (200, 206):
            self._stream_queue.append((sid, request_id))
            if looks_like_playback_request(slot["url"], slot["resource_type"], {"range": slot.get("request_range", "")}):
                self._start_direct_media_download(
                    slot["url"],
                    slot.get("content_range") or "",
                    slot.get("content_type") or "",
                    headers=slot.get("headers"),
                )

    def _on_cdp_failed(self, sid: int, event: dict[str, Any]) -> None:
        request_id = str(event.get("requestId") or "")
        key = self._meta_key(sid, request_id)
        self._stream_attempted.discard(key)
        slot = self._cdp_meta.get(key) or {}
        if not slot:
            return
        if slot.get("method") == "OPTIONS" or slot.get("resource_type") == "preflight":
            return
        url = str(slot.get("url") or "")
        status = int(slot.get("status") or 0)
        ctype = str(slot.get("content_type") or "")
        content_range = str(slot.get("content_range") or "")
        request_range = str(slot.get("request_range") or "")
        resource_type = str(slot.get("resource_type") or "")
        if looks_like_playback_request(url, resource_type, {"range": request_range}):
            self._trace("cdp_loading_failed", session_id=sid, request_id=request_id, url=mask_url(url),
                        status=status, error=mask_text(str(event.get("errorText") or ""))[:300],
                        cancelled=bool(event.get("canceled")), blocked_reason=event.get("blockedReason") or "",
                        cors_error=event.get("corsErrorStatus") or {}, data_events=slot.get("data_events", 0),
                        network_data_bytes=slot.get("network_data_bytes", 0),
                        payload_bytes=slot.get("payload_bytes", 0))
        if status in (200, 206) and looks_like_playback_request(url, resource_type, {"range": request_range}):
            self._start_direct_media_download(
                url,
                content_range,
                ctype,
                headers=slot.get("headers"),
            )
        chunk = self._take_chunk(sid, request_id)
        offset = int(slot.get("stream_offset") or 0)
        if chunk and offset:
            content_range = shift_byte_range(content_range, offset, str(slot.get("content_length") or ""))
            if content_range:
                status = 206
            else:
                chunk = b""
        saved = False
        saved_bytes = 0
        if chunk and should_save_media(url, status or 206, ctype, chunk, resource_type):
            self._store(url, status or 206, ctype, content_range, request_range, chunk, resource_type)
            saved = True
            saved_bytes = len(chunk)

        is_aborted = bool(event.get("canceled")) or "net::ERR_ABORTED" in str(event.get("errorText") or "")
        if is_aborted and looks_like_playback_request(url, resource_type, {"range": request_range}):
            began = slot.get("request_at")
            if (began is not None and time.monotonic() - began >= STREAM_CUT_MIN_SECONDS
                    and int(slot.get("network_data_bytes") or 0) > 0):
                self._note_stream_cut(url, request_id)
            parsed = parse_byte_range(content_range)
            if parsed is not None:
                req_start, req_end, _ = parsed
            else:
                parsed_req = parse_request_range(request_range)
                req_start = parsed_req[0] if parsed_req else 0
                req_end = parsed_req[1] if parsed_req and parsed_req[1] else (self.expected_total or None)

            miss_start = (req_start or 0) + saved_bytes
            miss_end = req_end
            if miss_end is not None and miss_end > miss_start:
                # 브라우저는 seek 나 버퍼 정책으로 요청을 취소하고 남은 범위를 새 요청으로 다시 받는다.
                # 놓친 구간이 아니므로 _uncaptured 에 넣지 않는다. 넣으면 취소 한 번에 플레이어를 처음부터 다시 불러온다.
                gap = (url, miss_start, miss_end)
                if gap not in self._aborted_gaps:
                    self._aborted_gaps.append(gap)
                self._trace("cdp_aborted_gap", session_id=sid, failed_request_id=request_id, url=mask_url(url),
                            missing_start=miss_start, missing_end=miss_end, saved_bytes=saved_bytes)

        if saved:
            self._cdp_meta.pop(key, None)
            return
        if slot.get("deferred"):
            # 스트림을 미뤄 둔 채 끝난 요청이다. 브라우저가 받은 만큼은 캡처하지 못했다고 적어 둔다.
            received = int(slot.get("network_data_bytes") or 0)
            if received:
                parsed = parse_byte_range(str(slot.get("content_range") or ""))
                start = parsed[0] if parsed else 0
                self._uncaptured.append((url, start, start + received))
            if self._direct_covers(url):
                self._cdp_meta.pop(key, None)
                return
        if looks_like_playback_request(url, resource_type, {"range": request_range}):
            detail = ", ".join(
                f"{key}={event[key]}" for key in ("errorText", "canceled", "blockedReason", "corsErrorStatus")
                if key in event
            )
            self._note_skipped(url, status, ctype, 0, "cdp_loading_failed", detail)
        self._cdp_meta.pop(key, None)

    def _note_stream_cut(self, url: str, request_id: str) -> None:
        """오래 받던 요청이 취소됐다. 다른 캡처도 같은 시각에 끊겼는지 함께 남긴다."""
        now = time.time()
        with _STREAM_CUTS_LOCK:
            _STREAM_CUTS[:] = [cut for cut in _STREAM_CUTS if now - cut[0] <= 6 * 3600][-2000:]
            peers = len({owner for at, owner in _STREAM_CUTS
                         if owner != id(self) and abs(now - at) <= SHARED_CUT_WINDOW_SECONDS})
            _STREAM_CUTS.append((now, id(self)))
        self._stream_cuts.append(now)
        self._trace("stream_cut", request_id=request_id, url=mask_url(url), peers=peers)

    def _on_cdp_finished(self, session, sid: int, event: dict[str, Any]) -> None:
        self.cdp_finished += 1
        request_id = str(event.get("requestId") or "")
        key = self._meta_key(sid, request_id)
        self._stream_attempted.discard(key)
        slot = self._cdp_meta.pop(key, None)
        if not slot:
            return
        if slot.get("method") == "OPTIONS" or slot.get("resource_type") == "preflight":
            return
        url = str(slot.get("url") or "")
        status = int(slot.get("status") or 0)
        if self._response_might_be_media(url, slot.get("resource_type") or "",
                                         slot.get("content_type") or "", slot.get("content_range") or ""):
            self._trace("cdp_loading_finished", session_id=sid, request_id=request_id, url=mask_url(url),
                        status=status, encoded_data_length=event.get("encodedDataLength"),
                        data_events=slot.get("data_events", 0), network_data_bytes=slot.get("network_data_bytes", 0),
                        payload_bytes=slot.get("payload_bytes", 0))
        if status not in (200, 206):
            return
        ctype = str(slot.get("content_type") or "")
        content_range = str(slot.get("content_range") or "")
        content_length = str(slot.get("content_length") or "")
        request_range = str(slot.get("request_range") or "")
        resource_type = str(slot.get("resource_type") or "")
        if not self._response_might_be_media(url, resource_type, ctype, content_range):
            if not looks_like_playback_request(url, resource_type, {"range": request_range}):
                return
        claim = self._claim_key(url, "", "", request_id)
        if claim and claim in self._claimed:
            return
        if claim:
            self._claimed.add(claim)
        self._cdp_queue.append({
            "session": session,
            "request_id": request_id,
            "url": url,
            "status": status,
            "content_type": ctype,
            "content_range": content_range,
            "content_length": content_length,
            "request_range": request_range,
            "resource_type": resource_type,
            "claim": claim,
            "sid": sid,
            "stream_offset": int(slot.get("stream_offset") or 0),
            "deferred": bool(slot.get("deferred")),
            "checkpointed": bool(slot.get("checkpointed")),
        })

    def _on_request(self, request) -> None:
        self.request_count += 1
        try:
            url = request.url
            resource_type = getattr(request, "resource_type", "") or ""
            headers = getattr(request, "headers", None)
            request_range = _header(headers, "range")
        except Exception:
            return
        interesting = (
            str(getattr(request, "method", "")).upper() != "OPTIONS"
            and resource_type.lower() != "preflight"
            and looks_like_playback_request(url, resource_type, headers)
        )
        self._sample(self.request_samples, {
            "url": url,
            "method": getattr(request, "method", "") or "",
            "resource_type": resource_type,
            "range": request_range,
            "interesting": interesting,
        }, interesting=interesting)

    def _on_response(self, response) -> None:
        """응답 헤더만 기록한다. 본문은 응답 완료 뒤에만 읽는다."""
        self.response_count += 1
        try:
            request = response.request
            url = response.url
            status = int(response.status)
            resource_type = getattr(request, "resource_type", "") or ""
            ctype = _header(response.headers, "content-type")
            content_range = _header(response.headers, "content-range")
            request_range = _header(getattr(request, "headers", None), "range")
        except Exception:
            return
        interesting = (
            str(getattr(request, "method", "")).upper() != "OPTIONS"
            and resource_type.lower() != "preflight"
            and self._response_might_be_media(url, resource_type, ctype, content_range)
        )
        if interesting:
            self.media_seen += 1
            try:
                frame = request.frame
                # 다시 본 주소를 맨 뒤로 옮긴다. 범위를 다시 요청할 때 가장 최근 주소부터 쓴다.
                self._media_frames.pop(url, None)
                self._media_frames[url] = frame
            except Exception as exc:
                self._trace("media_frame_error", url=mask_url(url), error_type=type(exc).__name__,
                            error=mask_text(str(exc))[:300])
        self._sample(self.response_samples, {
            "url": url,
            "status": status,
            "resource_type": resource_type,
            "content_type": ctype,
            "content_range": content_range,
            "range": request_range,
            "interesting": interesting,
        }, interesting=interesting)
        if interesting and status in (200, 206) and looks_like_playback_request(url, resource_type, {"range": request_range}):
            self._start_direct_media_download(url, content_range or "", ctype or "")
    def _on_request_finished(self, request) -> None:
        """CDP가 없는 경우에만 완료된 응답 본문을 fallback으로 읽는다."""
        if self._cdp_sessions:
            return
        self._response_queue.append(request)

    def _take_chunk(self, sid: int | None, request_id: str) -> bytes:
        keys = [self._meta_key(sid, request_id)] if sid is not None else []
        keys.extend(key for key in self._chunk_paths if key[1] == request_id and key not in keys)
        body = b""
        for key in keys:
            path = self._chunk_paths.pop(key, None)
            if path is None or not path.is_file():
                continue
            try:
                raw = path.read_bytes()
            except Exception:
                raw = b""
            try:
                path.unlink(missing_ok=True)
            except Exception:
                pass
            if len(raw) > len(body):
                body = raw
        return body

    def _read_cdp_body(self, item: dict[str, Any]) -> None:
        self.chunks_attempted += 1
        session = item["session"]
        request_id = item["request_id"]
        url = item["url"]
        status = item["status"]
        ctype = item["content_type"]
        content_range = item["content_range"]
        content_length = item.get("content_length") or ""
        request_range = item["request_range"]
        resource_type = item["resource_type"]
        claim = item["claim"]
        body = self._take_chunk(item.get("sid"), request_id)
        if not body and item.get("checkpointed"):
            # 받은 바이트는 checkpoint_streams 가 이미 저장했다. 본문 전체를 다시 요청하지 않는다.
            self._claimed.discard(claim)
            return
        source = "stream" if body else ""
        expected_length = None
        parsed_range = parse_byte_range(content_range)
        if parsed_range is not None:
            expected_length = parsed_range[1] - parsed_range[0]
        elif content_length.isdigit():
            expected_length = int(content_length)
        error_name = ""
        error_detail = ""
        direct_covers = self._direct_covers(url)
        # 스트림을 늦게 시작해 본문 앞 offset 바이트가 없는 조각이다.
        offset = int(item.get("stream_offset") or 0)
        if body and offset and expected_length is not None and offset + len(body) > expected_length:
            self._trace("cdp_stream_misaligned", session_id=item.get("sid"), request_id=request_id,
                        url=mask_url(url), stream_offset=offset, streamed_bytes=len(body),
                        expected_bytes=expected_length)
            body = b""
            source = ""
        if not body or (expected_length is not None and offset + len(body) < expected_length):
            skip_reason = ""
            if direct_covers:
                skip_reason = "direct_stream"
            elif offset:
                # Chrome 이 이미 버린 본문이다. 다시 요청해도 받을 수 없다.
                skip_reason = "evicted"
            elif expected_length is not None and expected_length > CDP_BODY_MAX_BYTES:
                skip_reason = "too_large"
            if skip_reason:
                self._trace("cdp_body_skipped", session_id=item.get("sid"), request_id=request_id,
                            url=mask_url(url), reason=skip_reason, streamed_bytes=len(body),
                            expected_bytes=expected_length)
        else:
            skip_reason = "complete"
        if not skip_reason:
            started = time.monotonic()
            try:
                payload = session.send("Network.getResponseBody", {"requestId": request_id})
                raw = (payload or {}).get("body") or ""
                decoded = base64.b64decode(raw) if (payload or {}).get("base64Encoded") else raw.encode("utf-8", errors="replace")
                if len(decoded) > len(body):
                    body = decoded
                    source = "cdp_body"
            except Exception as exc:
                error_name = type(exc).__name__
                error_detail = str(exc)
                self._trace("cdp_body_error", session_id=item.get("sid"), request_id=request_id,
                            url=mask_url(url), error_type=error_name, error=mask_text(error_detail)[:300],
                            streamed_bytes=len(body), expected_bytes=expected_length,
                            elapsed_ms=int((time.monotonic() - started) * 1000))
                if "TargetClosed" in error_name or "target closed" in str(exc).lower():
                    self.stop_reason = self.stop_reason or "target_closed"
            elapsed = time.monotonic() - started
            if elapsed >= 2.0:
                log_event("playback_capture", "cdp_body_slow",
                          f"Network.getResponseBody {elapsed:.1f}s", level="WARNING",
                          capture_dir=str(self.out_dir), bytes=len(body), expected_bytes=expected_length)
        if not body and not direct_covers and looks_like_playback_request(url, resource_type, {"range": request_range}):
            if self._direct_refused(url):
                # 이 서버는 직접 요청을 거절한다. 같은 요청을 조각마다 되풀이하지 않는다.
                self._trace("fallback_skipped", session_id=item.get("sid"), request_id=request_id,
                            url=mask_url(url), reason="direct_rejected")
            else:
                body = self._fetch_media_direct(url, content_range or request_range,
                                                referer=str(getattr(self._page, "url", "") or ""))
            if body:
                source = "fallback"
        self._trace("cdp_body_result", session_id=item.get("sid"), request_id=request_id, url=mask_url(url),
                    status=status, source=source or "none", bytes=len(body), expected_bytes=expected_length)
        if not body:
            self._claimed.discard(claim)
            if (direct_covers or item.get("deferred")) and expected_length:
                start = parsed_range[0] if parsed_range else 0
                self._uncaptured.append((url, start, start + expected_length))
            if direct_covers:
                return
            self._note_skipped(url, status, ctype, 0, f"cdp_body_error:{error_name or 'empty'}", error_detail)
            return
        if offset and source == "stream":
            content_range = shift_byte_range(content_range, offset, content_length)
            if not content_range:
                self._claimed.discard(claim)
                self._note_skipped(url, status, ctype, len(body), "stream_misaligned")
                return
            status = 206
        if resource_type != "media" and looks_like_playback_request(url, resource_type, {"range": request_range}):
            resource_type = "media" if not is_media_target(url, ctype) else resource_type
        self._store(url, status, ctype, content_range, request_range, body, resource_type)

    def _read_response_body(self, response) -> None:
        try:
            request = response.request
            url = response.url
            status = int(response.status)
            resource_type = getattr(request, "resource_type", "") or ""
            ctype = _header(response.headers, "content-type")
            content_range = _header(response.headers, "content-range")
            request_range = _header(getattr(request, "headers", None), "range")
        except Exception:
            return
        if str(getattr(request, "method", "")).upper() == "OPTIONS" or resource_type.lower() == "preflight":
            return
        if status not in (200, 206) or not self._response_might_be_media(url, resource_type, ctype, content_range):
            return
        claims = [
            key for key in (self._claim_key(url, request_range), self._claim_key(url, "", content_range)) if key
        ]
        if any(key in self._claimed for key in claims):
            return
        try:
            self.chunks_attempted += 1
            body = response.body()
        except Exception as exc:
            err_name = type(exc).__name__
            if "TargetClosed" in err_name or "target closed" in str(exc).lower():
                self.stop_reason = self.stop_reason or "target_closed"
            self._note_skipped(url, status, ctype, 0, f"body_error:{err_name}")
            return
        self._claimed.update(claims)
        self._store(url, status, ctype, content_range, request_range, body, resource_type)

    def _response_might_be_media(self, url: str, resource_type: str, content_type: str, content_range: str) -> bool:
        if looks_like_playback_request(url, resource_type) or is_media_target(url, content_type):
            return True
        ctype = (content_type or "").lower()
        return bool(content_range) and ("octet-stream" in ctype or ctype.startswith("video/") or ctype.startswith("audio/"))

    def _note_skipped(self, url: str, status: int, content_type: str, size: int, reason: str,
                      detail: str = "") -> None:
        detail = mask_text(detail)[:300]
        self.skipped_count += 1
        if len(self.skipped) < 80:
            self.skipped.append({
                "url": url,
                "status": status,
                "content_type": content_type,
                "size": size,
                "reason": reason,
                "detail": detail,
            })
        if self._skipped_logs < 40:
            self._skipped_logs += 1
            log_event(
                "playback_capture",
                "packet_skipped",
                f"{reason} {detail} status={status} {size} bytes {mask_url(url)}",
                media_url=url,
                status=status,
                bytes=size,
                content_type=content_type,
                reason=reason,
                detail=detail,
            )

    def _store(
        self,
        url: str,
        status: int,
        ctype: str,
        content_range: str,
        request_range: str,
        body: bytes,
        resource_type: str,
        via: str = "",
    ) -> None:
        content_range, truncated = clamp_byte_range(content_range, len(body))
        key = f"{url}|{request_range}|{content_range}|{len(body)}"
        if key in self._seen:
            self._note_skipped(url, status, ctype, len(body), "duplicate")
            return
        if not should_save_media(url, status, ctype, body, resource_type):
            reason = "empty" if not body else f"status_{status}"
            if status in (200, 206) and body:
                reason = "not_media"
            self._note_skipped(url, status, ctype, len(body), reason)
            return
        # 이 조각이 파일의 어느 구간인지. 200 은 본문 전체다.
        parsed = parse_byte_range(content_range)
        span: tuple[int, int] | None = None
        span_key = ""
        if status == 200:
            span, span_key = (0, len(body)), media_group_key(url, len(body))
        elif parsed is not None and parsed[2]:
            span, span_key = (parsed[0], min(parsed[1], parsed[0] + len(body))), media_group_key(url, parsed[2])
        with self._io_lock:
            if key in self._seen:
                self._note_skipped(url, status, ctype, len(body), "duplicate")
                return
            stored = self._stored_spans.get(span_key, []) if span else []
            if span and any(start <= span[0] and span[1] <= end for start, end in stored):
                # 플레이어를 다시 불러오거나 되감으면 같은 바이트가 다른 토큰·범위로 또 온다. 파일을 늘리지 않는다.
                self._note_skipped(url, status, ctype, len(body), "already_covered")
                return
            self._seen.add(key)
            if span:
                merged: list[tuple[int, int]] = []
                for start, end in sorted([*stored, span]):
                    if merged and start <= merged[-1][1]:
                        merged[-1] = (merged[-1][0], max(merged[-1][1], end))
                    else:
                        merged.append((start, end))
                self._stored_spans[span_key] = merged
            path = self.out_dir / saved_media_name(url, len(self.files) + 1, content_range)
            path.write_bytes(body)
            item = {
                "url": url,
                "status": status,
                "content_type": ctype,
                "content_range": content_range,
                "request_range": request_range,
                "path": str(path),
                "size": len(body),
                "truncated": truncated,
            }
            if via:
                item["via"] = via
            self.files.append(item)
            if content_range:
                self.last_range_received = content_range
            elif request_range:
                self.last_range_received = request_range
        if self._saved_logs < 80:
            self._saved_logs += 1
            log_event(
                "playback_capture",
                "packet_saved",
                f"{status} {len(body)} bytes {mask_url(url)}",
                media_url=url,
                status=status,
                bytes=len(body),
                content_type=ctype,
                content_range=content_range,
                request_range=request_range,
                output=path.name,
            )

    def _handle(self, route) -> None:
        request = route.request
        url = request.url
        resource_type = getattr(request, "resource_type", "") or ""
        headers = getattr(request, "headers", None)
        request_range = _header(headers, "range")
        self.seen_count += 1
        interesting = looks_like_playback_request(url, resource_type, headers)
        self._sample(self.seen_samples, {
            "url": url,
            "resource_type": resource_type,
            "range": request_range,
            "interesting": interesting,
        }, interesting=interesting)
        if not looks_like_playback_request(url, resource_type, headers):
            route.continue_()
            return
        claim = self._claim_key(url, request_range)
        if claim:
            self._claimed.add(claim)
        fetched = None
        body = b""
        try:
            fetched = route.fetch()
            body = fetched.body()
            ctype = _header(fetched.headers, "content-type")
            content_range = _header(fetched.headers, "content-range")
            status = int(fetched.status)
        except Exception as exc:
            self._claimed.discard(claim)
            self._note_skipped(url, 0, "", 0, f"fetch_error:{type(exc).__name__}")
            try:
                route.continue_()
            except Exception:
                pass
            return
        try:
            range_claim = self._claim_key(url, "", content_range)
            if range_claim:
                self._claimed.add(range_claim)
            self._store(url, status, ctype, content_range, request_range, body, resource_type)
        except Exception as exc:
            self._note_skipped(url, status, ctype, len(body), f"write_error:{type(exc).__name__}")
        try:
            route.fulfill(response=fetched, body=body)
        except Exception:
            try:
                route.continue_()
            except Exception:
                pass


def capture_playback(page, out_dir: Path, play, *, timeout_ms: int = 8000) -> dict[str, Any]:
    """play()로 재생을 시작한 뒤, 그 사이에 도착한 미디어 본문을 out_dir에 저장한다."""
    capture = PlaybackCapture(out_dir)
    capture.install(page)
    try:
        play()
        waited = 0
        limit = max(0, timeout_ms)
        while waited < limit:
            interval = min(300, limit - waited)
            page.wait_for_timeout(interval)
            capture.drain()
            waited += interval
        return capture.summary()
    finally:
        capture.uninstall(page)
