from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import re
import os
import shutil
import sys
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from crawler import build_page_url, crawl_page, is_date_in_range, parse_post_date
from discover import DiscoverNavigationError, discover_videos, probe_duration, select_best
from download import (
    DEFAULT_STALL_TIMEOUT,
    DEFAULT_TOTAL_TIMEOUT,
    disable_quickedit,
    download,
    sanitize_filename,
)
from diagnostics import (
    DEFAULT_RETAIN, diag_context, get_diagnostics, init_diagnostics, log_event, log_exception, mask_text,
    mask_url,
    sanitize,
    attach_page_diagnostics,
)
from media_tools import get_browser_launch_kwargs, get_context_kwargs, probe_duration_size
from playwright.sync_api import sync_playwright
from history import HistoryManager, normalize_url
from progress import ProgressBoard, log, set_board
from verify import verify
from ad_blacklist import blacklist
from openx_handoff import (
    DEFAULT_STREAMING_MAX_DURATION_SECONDS,
    MAX_CONCURRENT_HANDOFFS,
    MAX_OPEN_DOWNLOAD_PAGES,
    is_openx_access_denied,
    open_download_handoff,
)

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "out"
LOG_DIR = ROOT / "logs"
# history 는 다운로드 폴더(out/) 밖에 둔다: out/ 을 정리·이동해도 기록이 사라지지 않도록.
HISTORY_DIR = ROOT / "history_data"

CANCEL = threading.Event()            # Ctrl+C 시 모든 워커에 중단 신호
BACKOFF = (5, 15, 30)                 # 재시도 대기(초). 여기에 0~3초 jitter 가산
MAX_CONCURRENT_BROWSERS = 3           # Chromium 동시 실행 수 (메모리/차단 방지)
MEDIA_EXTS = {".mp4", ".mkv", ".webm", ".m4a", ".ts", ".mov"}
DONE_STATES = {"ok", "skipped", "skipped_short", "skipped_long", "skipped_unconfirmed"}
MAX_CANDIDATES_TRIED = 3              # 한 영상에서 후보 URL을 최대 몇 개까지 시도할지


MIN_FREE_BYTES = 3 * 1024 ** 3        # 다운로드 시작 전 최소 여유 공간. 가혹한 환경에서 광고/대용량 스트림으로 디스크가 차는 것 방지
LOCK_PATH = ROOT / "main.lock"        # 단일 실행 보장용 락 파일
_lock_fh = None                       # 프로세스가 끝날 때까지 락 핸들 유지 (GC로 닫히면 락이 풀림)

def _env_info() -> dict[str, str]:
    """원격 진단용 환경 버전 (summary.json meta). 실패해도 실행에는 영향 없음."""
    import platform
    import subprocess
    info: dict[str, str] = {"python": platform.python_version(), "os": platform.platform()}
    for mod in ("playwright", "yt_dlp"):
        try:
            from importlib.metadata import version
            info[mod] = version(mod.replace("_", "-"))
        except Exception:
            info[mod] = "?"
    try:
        from media_tools import resolve_ffmpeg
        ff = resolve_ffmpeg()
        out = subprocess.run([str(ff), "-version"], capture_output=True, text=True, timeout=10).stdout if ff else ""
        info["ffmpeg"] = (out.splitlines() or ["?"])[0][:60]
    except Exception:
        info["ffmpeg"] = "?"
    return info


def _free_space_problem(out_dir: Path) -> str | None:
    try:
        free = shutil.disk_usage(out_dir).free
    except OSError:
        return None
    if free < MIN_FREE_BYTES:
        return f"디스크 여유 공간 부족: {free / 1024 ** 3:.1f}GB < {MIN_FREE_BYTES / 1024 ** 3:.0f}GB ({out_dir})"
    return None


# ------------------------------------------------------------------ library (파일명 매칭)
def _stem_key(stem: str) -> str:
    return unicodedata.normalize("NFC", stem).strip().lower()


class Library:
    """이미 받아 둔 파일(다른 폴더로 옮긴 것 포함)을 파일명으로 찾는 보조 인덱스.

    history 가 유실/이동되었거나 글의 URL이 바뀐 경우의 안전망이다.
    같은 제목의 다른 영상도 같은 것으로 간주되므로 옵션(--match-name/--library)으로만 켠다.
    """

    def __init__(self, dirs: list[Path]):
        self._stems: dict[str, Path] = {}
        for d in dirs:
            if not d.is_dir():
                continue
            for f in d.rglob("*"):
                if f.is_file() and f.suffix.lower() in MEDIA_EXTS:
                    self._stems.setdefault(_stem_key(f.stem), f)

    def __len__(self) -> int:
        return len(self._stems)

    def find(self, name: str) -> Path | None:
        return self._stems.get(_stem_key(sanitize_filename(name)))


@dataclass
class Options:
    workers: int = 5
    attempts: int = 3                 # 총 시도 횟수 (최초 1회 + 재시도 2회)
    total_timeout: int = DEFAULT_TOTAL_TIMEOUT
    stall_timeout: int = DEFAULT_STALL_TIMEOUT
    require_file: bool = False        # False(기본): history 기록만 신뢰 → 파일을 옮겨도 재다운로드 안 함
    skip_under: float = 60.0          # 이 길이(초) 이하의 영상은 다운로드하지 않음 (0 = 끄기)
    streaming_max_duration_seconds: float = DEFAULT_STREAMING_MAX_DURATION_SECONDS
    history_dir: Path = HISTORY_DIR
    cooldown_hours: float = 0.0       # 0 = 끄기. 같은 글이 cooldown_after 회 이상 실패했으면 이 시간 동안 재탐색 보류
    cooldown_after: int = 2
    library: Library | None = field(default=None, repr=False)
    allow_pending: bool = False       # fail-closed: 본편 확인(MAIN) 안 된 PENDING 후보 다운로드 허용 여부
    passive_embed: bool = False       # 진단 모드: 임베드 탐색 시 라우팅/스크립트 주입 비활성화
    max_url_age: float = 300.0        # 후보 URL 발급 시각(경로 접두사 epoch-ms)이 이 초보다 오래됐으면 재탐색 (0 = 끄기)
    max_open_download_pages: int = MAX_OPEN_DOWNLOAD_PAGES  # 사용자 Chrome에 남겨 둘 download 탭 상한
    background: bool = False          # 스트리밍 다운로드 시 Chrome 창을 최소화하여 PC 작업 방해 방지


# ------------------------------------------------------------------ names
_names_lock = threading.Lock()
_names_claimed: dict[str, str] = {}      # 소문자 파일명(확장자 제외) → 항목 키. 이번 실행에서 한 번 쓴 이름은 다른 항목이 쓰지 못한다
_INDEX_SUFFIX_RE = re.compile(r" \(\d{2,3}\)$")
MAX_NAME_LEN = 120
PATH_BUDGET = 240                         # Windows MAX_PATH(260) - yt-dlp 임시 접미사(.f137.mp4.part-FragNNN 등) 여유


def _name_limit(out_dir: Path) -> int:
    """폴더 경로가 길면 파일명 상한을 줄여 임시 파일까지 MAX_PATH 를 넘지 않게 한다."""
    try:
        used = len(str(out_dir.resolve())) + 1
    except OSError:
        used = len(str(out_dir)) + 1
    return max(40, min(MAX_NAME_LEN, PATH_BUDGET - used - 30))


def _reserve_name(name: str, url: str, out_dir: Path, force: bool, prev_output: str | Path | None = None) -> str:
    """파일명(확장자 제외)을 정한다. 서로 다른 항목이 같은 파일을 쓰지 않도록 보장한다.

    - 끝의 ' (NN)'(여러 영상 글의 순번)은 제목이 길어 잘려도 보존한다.
    - 비교는 대소문자를 무시한다 (Windows 는 'Movie' 와 'movie' 가 같은 파일).
    - 같은 이름이 이번 실행에서 다른 항목에 쓰였거나 폴더에 이미 있으면 URL 해시(' [abc123]')를 덧붙인다.
    - --force 는 '같은 항목이 이전에 받은 파일(prev_output)'만 덮어쓴다. 다른 글/영상의 파일은 덮어쓰지 않는다.
    """
    limit = _name_limit(out_dir)
    m = _INDEX_SUFFIX_RE.search(name)
    suffix = m.group(0) if m else ""
    head = sanitize_filename(name[: m.start()] if m else name, max_len=max(10, limit - len(suffix)))
    base = head + suffix
    key = normalize_url(url)
    prev_stem = (
        Path(prev_output).stem.lower()
        if prev_output and Path(prev_output).resolve().parent == out_dir.resolve() else None
    )
    existing = {f.stem.lower() for f in out_dir.iterdir() if f.is_file()} if out_dir.is_dir() else set()

    def free(cand: str) -> bool:
        low = cand.lower()
        owner = _names_claimed.get(low)
        if owner is not None and owner != key:
            return False
        if low in existing and not (force and prev_stem == low):
            return False
        return True

    with _names_lock:
        cand = base
        if not free(cand):
            h = hashlib.sha1(key.encode("utf-8")).hexdigest()[:6]
            room = max(10, limit - len(suffix) - 9)
            cand = f"{head[:room].rstrip(' .')}{suffix} [{h}]"
            n = 2
            while not free(cand):     # 해시까지 충돌하는 극히 드문 경우
                cand = f"{head[:room].rstrip(' .')}{suffix} [{h}-{n}]"
                n += 1
        _names_claimed[cand.lower()] = key
        return cand


# ------------------------------------------------------------------ item pipeline
def _load_targets(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    return cfg.get("targets") or []


def _load_config(path: Path) -> float:
    with path.open(encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    if not isinstance(cfg, dict) or "streaming_max_duration_seconds" not in cfg:
        raise ValueError("config에 streaming_max_duration_seconds가 필요합니다")
    value = cfg["streaming_max_duration_seconds"]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("streaming_max_duration_seconds는 0 이상의 유한한 숫자여야 합니다")
    try:
        seconds = float(value)
    except OverflowError as exc:
        raise ValueError("streaming_max_duration_seconds는 0 이상의 유한한 숫자여야 합니다") from exc
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError("streaming_max_duration_seconds는 0 이상의 유한한 숫자여야 합니다")
    return seconds


def _meta_num(meta: Any, key: str) -> float | None:
    try:
        if isinstance(meta, dict) and meta.get(key) is not None:
            return float(meta[key])
    except (TypeError, ValueError):
        pass
    return None


def _discover_groups(t, url, proxy, headless, attempt, browser_sem, passive: bool = False):
    # 재시도할수록 플레이어 로딩 대기시간을 늘림
    wait_ms = int(t.get("wait_ms", 6000) * (1 + 0.5 * (attempt - 1)))
    with (browser_sem or nullcontext()):
        return discover_videos(
            url,
            wait_ms=wait_ms,
            click_selector=t.get("click_selector"),
            proxy=proxy,
            headless=headless,
            passive=passive,
        )


def _mark_short(res, history, item_url, item_name, post_date, dur, opts) -> dict:
    reason = f"short video ({dur:.0f}s <= {opts.skip_under:.0f}s)"
    res.update(status="skipped_short", duration=dur, reason=reason)
    log(f"  [SHORT SKIP] {item_name}: {dur:.0f}초")
    if history:
        history.record_skipped(item_url, item_name, reason, post_date=post_date, duration=dur)
    return res


def _url_age_sec(cand: dict) -> float | None:
    """후보 URL 발급 시각(경로 접두사 epoch-ms) 이후 경과 초. 타임스탬프가 없으면 None(만료 검사 대상 아님)."""
    ts = cand.get("url_timestamp")
    if not ts:
        return None
    try:
        return max(0.0, (time.time() * 1000 - float(ts)) / 1000.0)
    except (TypeError, ValueError):
        return None


def _rediscover_candidates(group: dict, *, t: dict, url: str, proxy: str | None, headless: bool,
                           browser_sem, opts, attempt: int) -> list[dict] | None:
    """같은 임베드를 다시 열어 새 미디어 URL 을 얻는다. 얻지 못하면 None."""
    embed = group.get("embed_url")
    log(f"  [재탐색] {t.get('name') or url}: URL 만료/세션 만료 의심 → "
        f"같은 임베드({mask_text(embed) if embed else '없음'}) 재탐색")
    try:
        with get_diagnostics().stage("media_discovery"):
            groups = _discover_groups(t, url, proxy, headless, attempt, browser_sem, passive=opts.passive_embed)
    except Exception as e:
        log_event("media_discovery", "rediscover_failed", f"재탐색 오류: {mask_text(str(e))}",
                  level="WARNING", page_url=url)
        return None
    if not groups:
        log_event("media_discovery", "rediscover_empty", "재탐색 결과 후보 없음", level="WARNING", page_url=url)
        return None
    ng = None
    if embed:
        ng = next((g for g in groups if g.get("embed_url") == embed), None)
    if ng is None:
        ng = next((g for g in groups if g.get("index") == group.get("index")), None)
    if ng is None and len(groups) == 1:
        ng = groups[0]
    if ng is None:
        log("  [재탐색] 같은 임베드의 새 그룹을 찾지 못함")
        return None
    old_urls = {c.get("url") for c in (group.get("candidates") or [])}
    fresh = [c for c in (ng.get("candidates") or []) if c.get("url") and c["url"] not in old_urls]
    if not fresh:
        log("  [재탐색] 새 URL 이 없음(같은 후보 반복) → 재시도 생략")
        return None
    log_event("media_discovery", "rediscover_fresh", f"재탐색으로 새 후보 {len(fresh)}개 확보",
              page_url=url, group_id=ng.get("group_id"))
    return fresh


def _playback_capture_dir(out_dir: Path, item_name: str, item_url: str) -> Path:
    digest = hashlib.sha1(item_url.encode("utf-8", "replace")).hexdigest()[:8]
    safe = sanitize_filename(item_name) or "item"
    return Path(out_dir) / f"{safe}_{digest}_playback"


def _playback_extension(playback: dict) -> str:
    content_type = str(playback.get("output_content_type") or "").split(";", 1)[0].strip().lower()
    extensions = {
        "video/mp4": ".mp4", "audio/mp4": ".m4a",
        "video/webm": ".webm", "audio/webm": ".webm",
        "video/mp2t": ".ts", "application/mp2t": ".ts",
        "video/quicktime": ".mov", "video/x-matroska": ".mkv",
    }
    extension = str(playback.get("output_extension") or "")
    return extensions.get(content_type) or (extension if extension in MEDIA_EXTS else ".mp4")


def _log_playback(item_name: str, playback: dict | None, item_url: str = "") -> None:
    """재생 패킷 결과를 콘솔과 실행 진단 JSON에 남긴다. 서명 URL은 진단 쪽에서 마스킹된다."""
    playback = playback or {}
    files = playback.get("files") or []
    skipped = playback.get("skipped") or []
    log(
        f"  [재생 캡처] {item_name}: 저장 {len(files)}개 / {playback.get('bytes') or 0} bytes, "
        f"건너뜀 {playback.get('skipped_count', len(skipped))}개, "
        f"cdp 세션 {playback.get('cdp_sessions', 0)} / cdp 응답 {playback.get('cdp_responses', 0)} / "
        f"request {playback.get('request_count', 0)} / response {playback.get('response_count', 0)}"
    )
    log(
        f"    관찰: cache_disabled={playback.get('cache_disabled')} "
        f"service_worker_bypassed={playback.get('service_worker_bypassed')} "
        f"capture_mode={playback.get('capture_mode') or '-'} "
        f"frame_errors={','.join(playback.get('frame_errors') or []) or '-'} "
        f"cache_error={' | '.join(playback.get('capture_errors') or []) or playback.get('cache_error') or '-'}"
    )
    for item in files[:12]:
        log(
            f"    - {Path(item.get('path') or '').name} status={item.get('status')} "
            f"{item.get('content_type') or ''} {item.get('size') or 0} bytes "
            f"range={item.get('content_range') or item.get('request_range') or '-'}"
        )
    if len(files) > 12:
        log(f"    - ... 외 {len(files) - 12}개. 전체 목록은 playback_capture.json")
    reasons: dict[str, int] = {}
    for item in skipped:
        key = str(item.get("reason") or "?")
        reasons[key] = reasons.get(key, 0) + 1
    if reasons:
        log("    건너뜀 사유: " + ", ".join(f"{key}={count}" for key, count in reasons.items()))
    for item in (entry for entry in skipped if entry.get("detail")):
        log(f"    오류 상세: {item.get('reason') or '?'}: {mask_text(str(item['detail']))}")
    shown = 0
    for sample in playback.get("response_samples") or []:
        if shown >= 8:
            break
        if not sample.get("interesting") and shown >= 3:
            continue
        log(
            f"    응답 status={sample.get('status')} type={sample.get('resource_type') or '-'} "
            f"{sample.get('content_type') or ''} {mask_url(sample.get('url') or '')}"
        )
        shown += 1
    capture_dir = playback.get("capture_dir")
    if capture_dir:
        log(f"    디렉터리: {capture_dir}")
        log(f"    목록: {Path(capture_dir) / 'playback_capture.json'}")
    diag = get_diagnostics()
    if item_url and diag.enabled:
        digest = hashlib.sha1(item_url.encode("utf-8", "replace")).hexdigest()[:8]
        rel = f"playback_{digest}.json"
        diag.write_json(rel, playback)
        log(f"    진단: {diag.dir / rel}")


def _finish_with_openx_handoff(
    res: dict, group: dict, item_name: str, prior_reason: str, page_url: str = "",
    history=None, item_url: str = "", post_date: str | None = None, out_dir: Path | None = None,
    browser_sem=None, max_open_download_pages: int = MAX_OPEN_DOWNLOAD_PAGES,
    minimize_window: bool = False, force: bool = False, prev_output: str | Path | None = None,
    max_duration_seconds: float = DEFAULT_STREAMING_MAX_DURATION_SECONDS,
) -> dict:
    """403 이면 30초 안에 download 버튼을 확인한다.

    Download Now 와 Turnstile 은 누르거나 우회하지 않는다.
    스트리밍 fallback이 비활성화되어 있으면 버튼이 없을 때 다운로드 불가로 처리한다.
    """
    embed = group.get("embed_url") or ""
    out_dir = Path(out_dir or OUT_DIR)
    capture_dir = _playback_capture_dir(out_dir, item_name, item_url or page_url or embed)
    log(f"  [403 인수] {item_name}: download 버튼은 30초만 확인합니다")
    # 탐색 슬롯(최대 3)을 스트리밍 동안 잡으면 재생 탭이 3개를 넘지 못한다.
    # browser_sem 은 탐색에만 쓰고, 스트리밍 동시 수는 Chrome 슬롯이 정한다.
    outcome = open_download_handoff(
        embed, page_url=page_url, capture_dir=capture_dir,
        max_open_download_pages=max_open_download_pages,
        max_concurrent_handoffs=MAX_CONCURRENT_HANDOFFS,
        minimize_window=minimize_window,
        cancel_event=CANCEL,
        max_duration_seconds=max_duration_seconds,
    )
    playback = outcome.get("playback") or {}
    if outcome.get("ok") and outcome.get("no_download_button"):
        def skip_long(duration: float) -> dict:
            reason = f"스트리밍 영상 길이 {duration:.1f}초가 상한 {max_duration_seconds:.1f}초 이상입니다."
            res.update(status="skipped_long", fatal=True, reason=reason, duration=duration,
                       handoff=True, no_download_button=True, playback=playback)
            if history and item_url:
                history.record_skipped(item_url, item_name, reason, post_date=post_date,
                                       duration=duration, status="skipped_long")
            log(f"  [LONG SKIP] {item_name}: {reason}")
            log_event("download", "streaming_skipped_long", reason, page_url=embed, duration=duration)
            get_diagnostics().download(status="SKIPPED_LONG", reason=reason, duration=duration, playback=True)
            return res

        observed_duration = outcome.get("duration")
        if outcome.get("skipped_long") and isinstance(observed_duration, (int, float)):
            _log_playback(item_name, playback, item_url or page_url)
            return skip_long(float(observed_duration))
        files = playback.get("files") or []
        if files and not playback.get("complete"):
            _log_playback(item_name, playback, item_url or page_url)
            reason = (
                "403 이후 download 버튼이 없고, 재생으로 받은 본편이 아직 전체가 아닙니다. "
                f"{playback.get('covered') or 0}/{playback.get('total') or 0} bytes, 조각 {len(files)}개. "
                "부분 파일은 완료로 기록하지 않습니다. 받은 조각은 캡처 폴더에 남기며, 다시 실행하면 그 뒤부터 이어 받습니다."
            )
            res.update(status="failed", fatal=True, reason=reason, handoff=True, no_download_button=True, playback=playback)
            log(f"  [403 인수 실패] {item_name}: {reason}")
            log_event("download", "playback_capture_partial", reason, level="ERROR", page_url=embed)
            get_diagnostics().fail("download", reason)
            return res
        if not files:
            _log_playback(item_name, playback, item_url or page_url)
            reason = (
                "403 이후 임베드에 download 버튼이 없고, 재생 패킷도 저장되지 않았습니다. "
                f"route {playback.get('seen_count', 0)}건, request {playback.get('request_count', 0)}건, "
                f"response {playback.get('response_count', 0)}건. "
                "완료로 기록하지 않습니다. playback_capture.json 의 response_samples 를 확인한 뒤 다시 실행하세요."
            )
            if (outcome.get("player_init") or {}).get("status") == "stuck":
                reason += (
                    " 플레이어가 로더에서 멈춰 만들어지지 않았고, 저장소 초기화 후에도 같았습니다. "
                    "events.jsonl 의 player_init_still_stuck 을 확인하세요."
                )
            res.update(status="failed", fatal=True, reason=reason, handoff=True, no_download_button=True, playback=playback)
            log(f"  [403 인수 실패] {item_name}: {reason}")
            log_event("download", "playback_capture_empty", reason, level="ERROR", page_url=embed)
            get_diagnostics().fail("download", reason)
            return res
        output = playback.get("output") or ""
        source = Path(output) if output else None
        try:
            output_size = source.stat().st_size if source and source.is_file() else 0
        except OSError as exc:
            _log_playback(item_name, playback, item_url or page_url)
            reason = f"완료된 재생 파일을 확인하지 못했습니다: {mask_text(str(exc))}"
            res.update(status="failed", fatal=True, reason=reason, handoff=True, no_download_button=True, playback=playback)
            log(f"  [403 인수 실패] {item_name}: {reason}")
            log_event("download", "playback_save_failed", reason, level="ERROR", page_url=embed)
            get_diagnostics().fail("download", reason)
            return res
        total = int(playback.get("total") or 0)
        if not output_size or (total and output_size < total):
            _log_playback(item_name, playback, item_url or page_url)
            reason = (
                "403 이후 download 버튼이 없고, 저장된 파일이 없거나 Content-Range 전체보다 짧습니다. "
                f"파일 {output_size}/{total} bytes. 헤더만으로 완료 처리하지 않습니다. {output}"
            )
            res.update(status="failed", fatal=True, reason=reason, handoff=True, no_download_button=True, playback=playback)
            log(f"  [403 인수 실패] {item_name}: {reason}")
            log_event("download", "playback_capture_partial", reason, level="ERROR", page_url=embed)
            get_diagnostics().fail("download", reason)
            return res
        if max_duration_seconds > 0:
            try:
                assert source is not None
                metadata = probe_duration_size(source)
            except OSError as exc:
                metadata = None
                log_event("playback_capture", "duration_probe_failed", mask_text(str(exc)), level="WARNING")
            duration = metadata[0] if metadata else observed_duration
            if isinstance(duration, (int, float)) and math.isfinite(duration) and duration > 0:
                if duration >= max_duration_seconds:
                    _log_playback(item_name, playback, item_url or page_url)
                    return skip_long(float(duration))
            else:
                log("  [재생 캡처] 영상 길이를 확인하지 못해 제한을 적용하지 못했습니다.")
                log_event("playback_capture", "duration_unknown",
                          "영상 길이를 확인하지 못해 제한을 적용하지 못했습니다.", level="WARNING")
        try:
            previous_in_out = (
                prev_output if prev_output and Path(prev_output).resolve().parent == out_dir.resolve() else None
            )
            safe_name = _reserve_name(item_name, item_url or page_url or embed, out_dir, force, previous_in_out)
            destination = out_dir / f"{safe_name}{_playback_extension(playback)}"
            replace_previous = bool(
                force and previous_in_out and Path(previous_in_out).resolve() == destination.resolve()
                and destination.is_file()
            )
            if destination.exists() and not replace_previous:
                safe_name = _reserve_name(item_name, item_url or page_url or embed, out_dir, False)
                destination = out_dir / f"{safe_name}{_playback_extension(playback)}"
            if not replace_previous:
                with destination.open("xb"):
                    pass
            try:
                assert source is not None
                source.replace(destination)
            except OSError:
                if not replace_previous:
                    destination.unlink(missing_ok=True)
                raise
        except OSError as exc:
            _log_playback(item_name, playback, item_url or page_url)
            reason = f"완료된 재생 파일을 out 폴더에 저장하지 못했습니다: {mask_text(str(exc))}"
            res.update(status="failed", fatal=True, reason=reason, handoff=True, no_download_button=True, playback=playback)
            log(f"  [403 인수 실패] {item_name}: {reason}")
            log_event("download", "playback_save_failed", reason, level="ERROR", page_url=embed)
            get_diagnostics().fail("download", reason)
            return res
        for item in files:
            if item.get("path") == output:
                item["path"] = str(destination)
        output = str(destination)
        playback["output"] = output
        try:
            (capture_dir / "playback_capture.json").write_text(
                json.dumps(sanitize(playback), ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except OSError as exc:
            log_event("playback_capture", "manifest_update_failed", mask_text(str(exc)),
                      level="WARNING", capture_dir=str(capture_dir))
        _log_playback(item_name, playback, item_url or page_url)
        reason = (
            f"403 이후 download 버튼이 없어 본편 전체를 저장했습니다. "
            f"{playback.get('covered') or playback.get('bytes') or 0} bytes. {output}"
        )
        res.update(
            status="ok",
            fatal=True,
            reason=reason,
            output=output,
            download_page=None,
            handoff=True,
            no_download_button=True,
            playback=playback,
        )
        if history and item_url:
            history.record_success(
                item_url, item_name, output,
                post_date=post_date,
                size=int(playback.get("total") or playback.get("bytes") or 0) or None,
                extra={
                    "handoff": True,
                    "no_download_button": True,
                    "playback_dir": str(capture_dir),
                    "playback_files": len(files),
                    "playback_bytes": playback.get("bytes") or 0,
                },
            )
        log(f"  [403 인수 완료] {item_name}: {reason}")
        log_event("download", "playback_capture_saved", reason, page_url=embed, output=output)
        get_diagnostics().download(
            status="SUCCESS", reason=reason, output=output, handoff=True, playback=True,
        )
        return res
    if outcome.get("ok"):
        if outcome.get("reused"):
            reason = (
                "403 이후 같은 download 페이지가 이미 열려 있습니다. "
                "이후는 Tampermonkey가 처리하므로 완료로 기록하고 종료합니다. "
                f"{outcome.get('download_page')}"
            )
        else:
            reason = (
                "403 이후 download 페이지로 연결했습니다. "
                "이후는 Tampermonkey가 처리하므로 완료로 기록하고 종료합니다. "
                f"{outcome.get('download_page')}"
            )
        res.update(
            status="ok",
            fatal=True,
            reason=reason,
            output=outcome.get("download_page") or "",
            download_page=outcome.get("download_page"),
            handoff=True,
        )
        if history and item_url:
            history.record_success(
                item_url, item_name, outcome.get("download_page") or "",
                post_date=post_date,
                extra={"handoff": True, "no_download_button": False},
            )
        log(f"  [403 인수 완료] {item_name}: {reason}")
        log_event("download", "openx_handoff", reason, page_url=embed, download_page=outcome.get("download_page"))
        get_diagnostics().download(status="SUCCESS", reason=reason, output=outcome.get("download_page") or "", handoff=True)
        return res
    fail = str(outcome.get("reason") or "download 페이지 연결 실패")
    reason = f"{prior_reason} | {fail}"
    if playback:
        _log_playback(item_name, playback, item_url or page_url)
    res.update(
        status="failed",
        fatal=True,
        reason=reason[:500],
        no_download_button=bool(outcome.get("no_download_button")),
        playback=playback or None,
    )
    log(f"  [403 인수 실패] {item_name}: {fail}")
    log_event("download", "openx_handoff_failed", fail, level="ERROR", page_url=embed)
    get_diagnostics().fail("download", reason)
    return res


def _rediscover_and_download(group, *, item_url, item_name, out_dir, proxy, opts, history, post_date, force,
                             on_progress, t, url, name, headless, browser_sem, attempt, prev_output) -> dict | None:
    """만료된 URL 로 추정되는 실패 후 같은 글을 재탐색해 새 후보로 한 번만 재시도한다.
    결과 dict(status 포함) 또는 시도할 새 후보가 없으면 None."""
    fresh = _rediscover_candidates(group, t=t, url=url, proxy=proxy, headless=headless,
                                   browser_sem=browser_sem, opts=opts, attempt=attempt)
    if not fresh:
        return None
    res: dict[str, Any] = {}
    for cand in fresh[:MAX_CANDIDATES_TRIED]:
        if CANCEL.is_set():
            return {"status": "cancelled"}
        cls = cand.get("classification") or "PENDING"
        r = _download_candidate(cand, item_url=item_url, item_name=item_name, out_dir=out_dir,
                                proxy=proxy, opts=opts, force=force, on_progress=on_progress,
                                group_id=group.get("group_id"), prev_output=prev_output)
        st = r.pop("status")
        res.update(r)
        if st == "ok":
            res["status"] = "ok"
            if not group.get("low_confidence"):
                blacklist.record_main(cand.get("url", ""), page_url=url)
            if history:
                size = _meta_num(res.get("meta"), "size")
                history.record_success(url=item_url, name=item_name, output_file=res["output"],
                                       post_date=post_date, duration=res.get("duration"),
                                       size=int(size) if size is not None else None,
                                       extra={"low_confidence": True, "classification": cls}
                                       if group.get("low_confidence") else None)
            return res
        if st == "cancelled":
            res["status"] = "cancelled"
            return res
        if is_openx_access_denied(str(r.get("reason") or "")):
            res["status"] = "failed"
            return res
        log(f"  [재탐색 후보 실패] {item_name}: {str(r.get('reason'))[:110]} → 다음 새 후보 시도")
    res["status"] = "failed"
    res.setdefault("reason", "all rediscover candidates failed")
    return res


def _process_item(
    *, group, n, url, name, out_dir, proxy, opts, history, post_date, force, board, slot,
    target: dict | None = None, headless: bool = True, browser_sem=None, attempt: int = 1,
) -> dict:
    """페이지 안의 동영상 1개를 처리 (이미 완료/길이 스킵/다운로드/검증/기록)."""
    idx = group["index"]
    # 영상이 1개뿐인 글은 기존 history 와 호환되도록 글 URL 그대로, 여러 개면 #vNN 으로 구분
    item_url = url if n == 1 else f"{url}#v{idx:02d}"
    item_name = name if n == 1 else f"{name} ({idx:02d})"
    label = name if n == 1 else f"{name} {idx}/{n}"
    res: dict[str, Any] = {"index": idx, "name": item_name, "url": item_url}

    if history and not force and history.is_downloaded(item_url):
        res.update(status="skipped", reason="already_downloaded")
        return res

    if opts.library and not force and n > 1:
        hit = opts.library.find(item_name)
        if hit:
            log(f"  [SKIP] 기존 파일과 이름 일치: {item_name}")
            if history:
                history.record_success(item_url, item_name, str(hit), post_date=post_date,
                                       extra={"matched_by": "filename"})
            res.update(status="skipped", reason="exists_in_library", output=str(hit))
            return res

    cands = group.get("candidates") or []
    ordered = list(cands)   # discover_videos 가 판별·그룹화·정렬을 마친 후보 (광고로 판별된 후보는 제외됨)
    diag = get_diagnostics()
    if not ordered:
        ad_excluded = group.get("ad_excluded") or 0
        if ad_excluded:
            res.update(status="no_main_found", candidates=0, ad_excluded=ad_excluded,
                       reason=f"본편으로 볼 후보 없음: 발견된 {ad_excluded}개 후보가 모두 광고로 판별됨",
                       fatal=True)
        else:
            res.update(status="no_media_found", reason="no_media_found", candidates=0, fatal=True)
        diag.fail("classification" if ad_excluded else "media_discovery", res["reason"])
        if group.get("debug"):
            res["debug"] = group["debug"]     # 이동 결과/거절된 요청/프레임 목록 (원인 진단용)
            log(f"  [진단] {item_name}: 본편 후보를 찾지 못함({res['status']}) → 실행 로그(candidates.json)와 report 의 debug 확인 "
                f"(헤드리스 차단 의심 시 --headful 로 재시도)")
        return res
    res["candidates"] = len(cands)
    if group.get("group_id"):
        res["group_id"] = group["group_id"]

    # 광고 회피 fail-closed: 본편(MAIN) 근거가 없는 PENDING 후보는 기본적으로 자동 다운로드하지 않는다
    has_main_candidate = any(c.get("classification") == "MAIN" for c in ordered)
    allow_pending = getattr(opts, "allow_pending", False)
    if not has_main_candidate and not allow_pending:
        res.update(
            status="skipped_unconfirmed",
            reason="fail-closed: 본편 근거(MAIN)가 없는 PENDING 후보는 광고 오인 방지를 위해 자동 다운로드하지 않습니다 (--allow-pending 옵션으로 허용 가능)",
            fatal=True,
        )
        log(f"  [보호] {item_name}: 광고 방지(fail-closed) - 본편 근거(MAIN)가 확인되지 않아 자동 다운로드를 건너뜁니다 (후보 {len(ordered)}개는 PENDING)")
        log_event(
            "download",
            "skipped_unconfirmed_pending",
            "fail-closed: 본편 미확인(PENDING) 후보 자동 다운로드 차단",
            level="WARNING",
            candidate_count=len(ordered),
            group_id=group.get("group_id"),
        )
        diag.download(
            candidate_id=ordered[0].get("candidate_id") if ordered else None,
            group_id=group.get("group_id"),
            status="SKIPPED_UNCONFIRMED_PENDING",
            reason="fail-closed_pending",
        )
        return res

    if group.get("low_confidence"):
        res["low_confidence"] = True
        log(f"  [주의] {item_name}: 본편 근거가 약한 후보(PENDING)를 사용합니다 (--allow-pending 활성화됨)")

    on_progress = None
    if board is not None:
        def on_progress(pct, speed, eta, size, _l=label, _s=slot):
            board.update(_s, _l, pct, size)
        board.update(slot, label, "시작", 0)

    target = target or {"name": name, "page_url": url}
    prev_output = history.previous_output(item_url) if (history and force) else None
    rediscover_used = False

    # URL 신선도 확인: 발급 시각이 max_url_age 초보다 오래된 후보면 재탐색으로 갱신한다(세션 바인딩 URL 대응).
    if opts.max_url_age > 0:
        ages = [a for a in (_url_age_sec(c) for c in ordered) if a is not None]
        oldest = min(ages, default=None)
        if oldest is not None and oldest > opts.max_url_age:
            log(f"  [URL 만료] {item_name}: 후보 URL 발급 후 {oldest:.0f}초 경과(>--max-url-age {opts.max_url_age:.0f}s)")
            rr = _rediscover_and_download(
                group, item_url=item_url, item_name=item_name, out_dir=out_dir, proxy=proxy, opts=opts,
                history=history, post_date=post_date, force=force, on_progress=on_progress, t=target,
                url=url, name=name, headless=headless, browser_sem=browser_sem, attempt=attempt,
                prev_output=prev_output)
            rediscover_used = True
            if rr is not None:
                if rr.get("status") == "ok":
                    return rr
                res.update(rr)
                return res
            log("  [URL 만료] 재탐색으로 새 후보를 얻지 못해 기존 후보로 계속 시도")

    # 후보를 우선순위대로 시도: 앞 후보가 403 등으로 실패하면 다음 후보로 (광고/만료 URL 대비)
    short_seen: list[tuple[float, str]] = []     # (길이, 판별 결과)
    failed_any = False
    n_attempted = n_dead = 0
    for n_cand, cand in enumerate(ordered[:MAX_CANDIDATES_TRIED], 1):
        if CANCEL.is_set():
            res["status"] = "cancelled"
            return res
        cls = cand.get("classification") or "PENDING"
        res.update(selected_content_type=cand.get("content_type"), source=cand["url"])

        # 1분 이하 영상은 받지 않음(사용자 옵션) - 이 후보만 건너뛰고 다음 후보 확인.
        # 길이만으로 광고 확정/블랙리스트 등록은 하지 않는다: 본편 근거가 없는 짧은 영상만 '약한 증거'로 남긴다.
        if opts.skip_under > 0:
            dur = probe_duration(cand, proxy=proxy)
            if dur is None:
                dur = cand.get("dom_duration")   # 플레이어(DOM)가 알려준 길이
            if dur is not None and dur <= opts.skip_under:
                short_seen.append((dur, cls))
                if cls != "MAIN":
                    blacklist.observe_ad(cand.get("url", ""), reason="short_unclassified", page_url=url)
                log_event("download", "candidate_skipped_short", f"짧은 영상 건너뜀 ({dur:.0f}s, {cls})",
                          candidate_id=cand.get("candidate_id"), duration=dur, classification=cls)
                get_diagnostics().download(candidate_id=cand.get("candidate_id"), group_id=group.get("group_id"),
                                           url=cand.get("url"), status="SKIPPED_SHORT", duration=dur, classification=cls)
                continue

        r = _download_candidate(cand, item_url=item_url, item_name=item_name, out_dir=out_dir,
                                proxy=proxy, opts=opts, force=force, on_progress=on_progress,
                                group_id=group.get("group_id"),
                                prev_output=prev_output)
        st = r.pop("status")
        n_attempted += 1
        is_dead = r.pop("dead", False)
        if is_dead:
            n_dead += 1
        res.update(r)


        # 제공자 계정/billing 오류는 광고 근거가 아니다. URL/세션 만료일 수 있으므로 재탐색해 새 URL 로 한 번만 재시도한다.
        if "UserProjectAccountProblem" in str(r.get("reason", "")):
            if not rediscover_used:
                rediscover_used = True
                rr = _rediscover_and_download(
                    group, item_url=item_url, item_name=item_name, out_dir=out_dir, proxy=proxy, opts=opts,
                    history=history, post_date=post_date, force=force, on_progress=on_progress, t=target,
                    url=url, name=name, headless=headless, browser_sem=browser_sem, attempt=attempt,
                    prev_output=prev_output)
                if rr is not None and not (
                    rr.get("status") == "failed" and is_openx_access_denied(str(rr.get("reason") or ""))
                ):
                    return rr
                if rr is not None:
                    res.update(rr)
                log("  [billing 오류] 재탐색으로 새 후보를 얻지 못해 download 페이지 인수를 시도합니다")
            reason = (
                "provider_configuration_error: 미디어 제공자가 "
                "billing 계정 오류(UserProjectAccountProblem)를 반환했습니다."
            )
            log_event(
                "download",
                "provider_configuration_error",
                reason,
                level="ERROR",
                candidate_id=cand.get("candidate_id"),
                group_id=group.get("group_id"),
            )
            return _finish_with_openx_handoff(
                res, group, item_name, reason, page_url=url,
                history=history, item_url=item_url, post_date=post_date, out_dir=out_dir,
                browser_sem=browser_sem, max_open_download_pages=opts.max_open_download_pages,
                minimize_window=opts.background, force=force, prev_output=prev_output,
                max_duration_seconds=opts.streaming_max_duration_seconds,
            )


        if st == "ok":
            res["status"] = "ok"
            if not group.get("low_confidence"):
                blacklist.record_main(cand.get("url", ""), page_url=url)   # 근거 약한 후보는 '본편 확인'으로 치지 않는다
            if history:
                size = _meta_num(res.get("meta"), "size")
                history.record_success(
                    url=item_url, name=item_name, output_file=res["output"],
                    post_date=post_date, duration=res.get("duration"),
                    size=int(size) if size is not None else None,
                    extra={"low_confidence": True, "classification": cls} if group.get("low_confidence") else None,
                )
            return res
        if st == "cancelled":
            res["status"] = "cancelled"
            return res
        if st == "short":
            short_seen.append((r.get("duration") or 0.0, cls))
            if cls != "MAIN":
                blacklist.observe_ad(cand.get("url", ""), reason="short_unclassified", page_url=url)
            continue
        failed_any = True
        if is_openx_access_denied(str(r.get("reason") or "")):
            return _finish_with_openx_handoff(
                res, group, item_name, str(r.get("reason") or "HTTP 403"), page_url=url,
                history=history, item_url=item_url, post_date=post_date, out_dir=out_dir,
                browser_sem=browser_sem, max_open_download_pages=opts.max_open_download_pages,
                minimize_window=opts.background, force=force, prev_output=prev_output,
                max_duration_seconds=opts.streaming_max_duration_seconds,
            )
        if r.get("fatal"):
            res.update(status="failed", fatal=True)
            return res
        if n_cand < min(len(ordered), MAX_CANDIDATES_TRIED):
            log(f"  [후보 실패] {item_name}: {str(r.get('reason'))[:110]} → 다음 후보 시도")

    # 모든 후보를 소진
    if short_seen and not failed_any:
        if any(c == "MAIN" for _, c in short_seen):
            return _mark_short(res, history, item_url, item_name, post_date, max(d for d, _ in short_seen), opts)
        # 본편 근거가 없는 짧은 영상뿐: 광고만 잡힌 것일 수 있으므로 '완료'로 기록하지 않아 다음 실행에서 다시 탐색한다.
        longest = max(d for d, _ in short_seen)
        res.update(status="no_main_found", duration=longest, fatal=True,    # 길이는 재시도해도 같으므로 반복하지 않는다
                   reason=(f"본편 미검출: 짧은 미분류 영상만 발견({longest:.0f}s <= {opts.skip_under:.0f}s) - 광고 가능성. "
                           f"실제로 짧은 본편이면 --skip-under 0 (또는 더 작은 값)으로 다시 실행"))
        diag.fail("classification", res["reason"])
        log(f"  [본편 미검출] {item_name}: 짧은 영상({longest:.0f}초)만 발견되어 완료 처리하지 않음")
        return res
    res["status"] = "failed"
    res.setdefault("reason", "all candidates failed")

    all_tried_candidates_dead = (
        n_attempted > 0
        and n_dead == n_attempted
        and n_attempted >= min(len(ordered), MAX_CANDIDATES_TRIED)
    )
    if all_tried_candidates_dead:
        res["reason"] = "non_retryable_candidates: 모든 시도 후보가 제공 불가 상태였습니다. " + str(res["reason"])
        res["fatal"] = True
    diag.fail("download", str(res["reason"]))
    return res


def _short_reason(dl_log: str) -> str:
    """로그 앞부분(Extracting URL...)이 아니라 실제 ERROR 줄과 진단 정보를 사유로 사용."""
    lines = [ln.strip() for ln in dl_log.splitlines() if ln.strip()]
    if not lines:
        return "download_failed"
    head = lines[0] if lines[0].startswith(("[DEAD", "[DIAG", "[STALLED", "[TIMEOUT", "[SIZE", "[SECURITY")) else ""
    errs = [ln for ln in lines if ln.startswith("ERROR")]
    body = errs[-1] if errs else lines[-1]
    # 히스토리/보고서에 저장되는 사유이므로 yt-dlp 오류 줄에 들어 있는 서명 URL 을 먼저 마스킹한 뒤 자른다
    return mask_text(f"{head} {body}" if head and head != body else body)[:300]


def _download_candidate(cand, *, item_url, item_name, out_dir, proxy, opts, force, on_progress,
                        group_id=None, prev_output=None) -> dict:
    """후보 1개 다운로드 + 검증. status: ok | short | failed | cancelled.
    시도 결과(헤더 프로필별/엔진별)와 검증 정보는 downloads.json 에 기록한다."""
    r: dict[str, Any] = {}
    diag = get_diagnostics()
    safe_name = _reserve_name(item_name, item_url, out_dir, force, prev_output)
    attempts: list[dict[str, Any]] = []
    rec: dict[str, Any] = {"candidate_id": cand.get("candidate_id"), "group_id": group_id, "url": cand.get("url"),
                           "url_timestamp": cand.get("url_timestamp"), "url_age_sec": _url_age_sec(cand),
                           "classification": cand.get("classification"), "item_name": item_name}
    t0 = time.monotonic()
    low_space = _free_space_problem(out_dir)
    if low_space:      # 이 문제는 재시도해도 해결되지 않으므로 fatal
        r.update(status="failed", reason=low_space, fatal=True)
        diag.download(**rec, status="FAILED", reason=low_space)
        log_event("download", "low_disk_space", low_space, level="ERROR", candidate_id=cand.get("candidate_id"))
        diag.fail("download", low_space)
        return r
    try:
        with diag.stage("download"):
            ok, dl_log = download(
                cand,
                out_dir=str(out_dir),
                name=safe_name,
                proxy=proxy,
                total_timeout=opts.total_timeout,
                stall_timeout=opts.stall_timeout,
                show_progress=on_progress is None,
                on_progress=on_progress,
                cancel=CANCEL,
                attempt_log=attempts,
            )
        rec.update(attempts=attempts, elapsed_sec=round(time.monotonic() - t0, 1), download_log_tail=dl_log[-800:])
        r["download_log_tail"] = dl_log
        if dl_log.startswith("[CANCELLED"):
            r["status"] = "cancelled"
            diag.download(**rec, status="CANCELLED")
            return r
        if not ok:
            r.update(status="failed", reason=_short_reason(dl_log))
            if dl_log.startswith("[DEAD"):
                r["dead"] = True       # 서버가 제공 불가라고 답함 (폐기된 URL)
            if dl_log.startswith("[SECURITY]"):
                r["fatal"] = True      # 재시도해도 소용없음
            diag.download(**rec, status="FAILED", reason=r["reason"])
            log_event("download", "download_failed", f"다운로드 실패: {r['reason'][:150]}", level="WARNING",
                      candidate_id=cand.get("candidate_id"))
            return r

        media_files = [
            f for f in out_dir.iterdir()
            if f.is_file() and f.stem == safe_name and f.suffix.lower() in MEDIA_EXTS
        ]
        if not media_files:
            r.update(status="failed", reason="output_missing")
            diag.download(**rec, status="DOWNLOAD_INVALID", reason="output_missing")
            return r

        v_ok, meta = verify(media_files[0])
        r.update(output=str(media_files[0]), meta=meta)
        rec["verify"] = meta
        if not v_ok:
            try:
                media_files[0].unlink()      # 손상 파일 제거 후 재시도
            except OSError:
                pass
            r.pop("output", None)
            r.update(status="failed", reason=f"DOWNLOAD_INVALID: {meta}")
            diag.download(**rec, status="DOWNLOAD_INVALID", reason=str(meta))
            log_event("download", "download_invalid", f"검증 실패(DOWNLOAD_INVALID): {meta}", level="WARNING",
                      candidate_id=cand.get("candidate_id"))
            return r

        d = _meta_num(meta, "duration")
        r["duration"] = d
        # 사전 확인으로 길이를 알 수 없었던 경우: 받은 뒤 길이 재확인
        if opts.skip_under > 0 and d is not None and 0 < d <= opts.skip_under:
            try:
                media_files[0].unlink()
            except OSError:
                pass
            r.pop("output", None)
            r.update(status="short", duration=d)
            diag.download(**rec, status="SKIPPED_SHORT", duration=d)
            return r

        r["status"] = "ok"
        diag.download(**rec, status="SUCCESS", output=media_files[0].name, duration=d)
        log_event("download", "download_ok", f"다운로드·검증 성공: {media_files[0].name}",
                  candidate_id=cand.get("candidate_id"), duration=d)
        return r
    except Exception as e:
        log_exception("download", e, candidate_id=cand.get("candidate_id"))
        diag.download(**rec, status="ERROR", reason=f"{type(e).__name__}: {e}")
        raise


def _backoff(attempt: int, name: str, reason: str, limit: int) -> bool:
    """재시도 대기. 중단 요청이 오면 True."""
    delay = BACKOFF[min(attempt - 1, len(BACKOFF) - 1)] + random.uniform(0, 3)
    log(f"  [RETRY {attempt}/{limit - 1}] {name}: {str(reason)[:80]} → {delay:.0f}초 후 재시도")
    return CANCEL.wait(delay)


def run_target(
    t: dict,
    out_dir: Path,
    history: HistoryManager | None = None,
    proxy: str | None = None,
    headless: bool = True,
    force: bool = False,
    opts: Options | None = None,
    board: ProgressBoard | None = None,
    slot: int = 0,
    browser_sem: threading.Semaphore | None = None,
) -> dict:
    """게시글 1개 처리. 안에 동영상이 여러 개면 순차(sequential)로 하나씩 처리한다."""
    opts = opts or Options()
    url = t["page_url"]
    name = t.get("name") or sanitize_filename(url)
    post_date = t.get("date")
    proxy = proxy or t.get("proxy")
    entry: dict[str, Any] = {"name": name, "url": url, "license": t.get("license")}

    # --- 글 단위 중복 검사(날짜 무관, URL 기준) + 진행중 선점
    if history:
        if not force and history.is_downloaded(url):
            log(f"  [SKIP] 이미 다운로드 완료: {name}")
            entry.update(status="skipped", reason="already_downloaded")
            return entry
        if not force and opts.cooldown_hours > 0 and history.in_cooldown(url, opts.cooldown_hours, opts.cooldown_after):
            log(f"  [SKIP] 반복 실패로 {opts.cooldown_hours:g}시간 보류 중: {name} (--force 로 무시)")
            log_event("target", "cooldown_skip", "반복 실패 보류로 건너뜀", page_url=url,
                      cooldown_hours=opts.cooldown_hours, cooldown_after=opts.cooldown_after)
            entry.update(status="skipped", reason="cooldown")
            return entry
            log(f"  [SKIP] 다른 작업에서 진행 중: {name}")
            entry.update(status="skipped", reason="in_progress")
            return entry

    try:
        # --- (옵션) 파일명으로 기존 파일 확인: history 유실/URL 변경 대비 안전망
        if opts.library and not force:
            hit = opts.library.find(name)
            if hit:
                log(f"  [SKIP] 기존 파일과 이름 일치: {name}")
                if history:
                    history.record_success(url, name, str(hit), post_date=post_date,
                                           extra={"matched_by": "filename"})
                entry.update(status="skipped", reason="exists_in_library", output=str(hit))
                return entry

        results: dict[int, dict] = {}
        finished: set[int] = set()
        n_total = 0
        last_error = "no_media_found"

        for attempt in range(1, opts.attempts + 1):
            if CANCEL.is_set():
                break
            entry["attempts"] = attempt
            if board is not None:
                board.update(slot, name, "탐색" if attempt == 1 else f"재시도{attempt}", 0)

            groups = None
            nav_fatal = False
            try:
                with get_diagnostics().stage("media_discovery"):
                    groups = _discover_groups(t, url, proxy, headless, attempt, browser_sem, passive=opts.passive_embed)
            except DiscoverNavigationError as e:
                last_error = mask_text(f"navigation: {e}")
                nav_fatal = getattr(e, "status", None) in (404, 410, 451)   # 재시도 무의미
                log_event("navigation", "navigation_error", f"탐색 중 페이지 이동 실패(시도 {attempt}): {e}",
                          level="WARNING", page_url=url, status=getattr(e, "status", None), fatal=nav_fatal)
                get_diagnostics().fail("navigation", last_error)
            except Exception as e:
                last_error = mask_text(str(e))
                log_exception("media_discovery", e, page_url=url, attempt=attempt)
                get_diagnostics().fail("media_discovery", f"{type(e).__name__}: {last_error}")

            if not groups:   # None(탐색 오류) 또는 [](동영상 없음)
                if groups is not None:
                    last_error = "no_media_found"
                    log_event("media_discovery", "no_media_found", f"미디어를 찾지 못함(시도 {attempt}/{opts.attempts})",
                              level="WARNING", page_url=url)
                limit = min(2, opts.attempts) if groups is not None else opts.attempts
                if nav_fatal or attempt >= limit or _backoff(attempt, name, last_error, limit):
                    break
                continue

            n_total = len(groups)
            if n_total > 1:
                log(f"  → 영상 {n_total}개 순차 처리: {name}")
            for g in groups:                      # ← 순차 처리
                if CANCEL.is_set():
                    break
                idx = g["index"]
                if idx in finished:               # 이전 시도에서 이미 끝난 항목은 건너뜀
                    continue
                with diag_context(item=idx):
                    res = _process_item(
                        group=g, n=n_total, url=url, name=name, out_dir=out_dir, proxy=proxy,
                        opts=opts, history=history, post_date=post_date, force=force,
                        board=board, slot=slot,
                        target=t, headless=headless, browser_sem=browser_sem, attempt=attempt,
                    )
                results[idx] = res
                if res["status"] in DONE_STATES or res.get("fatal"):
                    finished.add(idx)
                elif res["status"] == "cancelled":
                    break

            pending = [g for g in groups if g["index"] not in finished]
            if not pending or CANCEL.is_set() or attempt >= opts.attempts:
                break
            why = next((results[g["index"]].get("reason") for g in pending if g["index"] in results), "failed")
            if _backoff(attempt, name, why or "failed", opts.attempts):
                break

        # ------------------------------------------------ 결과 집계
        items = [results[i] for i in sorted(results)]
        entry["videos"] = n_total

        if not items:
            status = "cancelled" if CANCEL.is_set() else (
                "no_media_found" if last_error == "no_media_found" else "failed")
            entry.update(status=status, error=last_error)
            if history and status != "cancelled":
                history.record_failed(url, name, last_error, post_date=post_date)
                log(f"  [FAIL] {name}: {last_error[:120]}")
            return entry

        if n_total == 1 and len(items) == 1:
            entry.update({k: v for k, v in items[0].items()
                          if k not in ("index", "name", "url", "status", "fatal")})
        else:
            entry["items"] = items

        good = [r for r in items if r["status"] in DONE_STATES]
        ok_items = [r for r in items if r["status"] == "ok"]
        bad = [r for r in items if r["status"] not in DONE_STATES]
        incomplete = len(items) < n_total

        if CANCEL.is_set() and (bad or incomplete):
            status = "cancelled"
        elif bad or incomplete:
            status = "partial" if good else (bad[0]["status"] if bad else "failed")
            if history:
                for r in bad:
                    if r["status"] != "cancelled":
                        history.record_failed(r["url"], r["name"],
                                              r.get("reason") or r["status"], post_date=post_date)
            for r in bad:
                log(f"  [FAIL] {r['name']}: {str(r.get('reason') or r['status'])[:120]}")
        else:
            if ok_items:
                status = "ok"
            elif all(r["status"] == "skipped_short" for r in items):
                status = "skipped_short"
            elif all(r["status"] == "skipped_long" for r in items):
                status = "skipped_long"
            else:
                status = "skipped"
            # 여러 영상 글: 전부 처리되면 글 단위 기록을 남겨 다음 실행에서 탐색 자체를 생략
            if n_total > 1 and history:
                if any(r["status"] in ("ok", "skipped") for r in items):
                    first_out = next((r.get("output") for r in ok_items if r.get("output")), "")
                    history.record_success(url, name, first_out or "", post_date=post_date,
                                           extra={"videos": n_total})
                else:
                    any_long = any(r["status"] == "skipped_long" for r in items)
                    history.record_skipped(
                        url, name, "all videos skipped by duration limits" if any_long else "all videos are short",
                        post_date=post_date, status="skipped_long" if any_long else "skipped_short",
                    )
        entry["status"] = status
        return entry
    finally:
        if history:
            history.release(url)


# ------------------------------------------------------------------ batch
def _run_batch(
    targets: list[dict],
    history: HistoryManager,
    proxy: str | None,
    headless: bool,
    force: bool,
    opts: Options,
) -> list[dict]:
    if not targets:
        return []
    results: list[dict | None] = [None] * len(targets)
    browser_slots = max(1, min(opts.workers, MAX_CONCURRENT_BROWSERS))
    sem = threading.Semaphore(browser_slots)
    log(
        f"동시 처리 상한: 게시글 {opts.workers}개, 탐색 브라우저 {browser_slots}개, "
        f"Chrome 스트리밍 {min(max(1, opts.workers), MAX_CONCURRENT_HANDOFFS)}개 (수신 확인 후 순차 시작), "
        f"download 탭 {opts.max_open_download_pages}개"
    )
    board = ProgressBoard(len(targets))
    set_board(board)
    board.start()

    def work(i: int, t: dict) -> tuple[int, dict]:
        # 동시 접속 폭주(ERR_CONNECTION_RESET 유발) 방지: 첫 배치는 시차를 두고 시작
        if i < opts.workers and CANCEL.wait(i * 1.5):
            return i, {"name": t.get("name"), "url": t.get("page_url"), "status": "cancelled"}
        with diag_context(target=t.get("name"), page_url=t.get("page_url")):
            log_event("target", "target_start", f"대상 처리 시작: {t.get('name')}", level="DEBUG")
            try:
                res = run_target(
                    t, OUT_DIR, history=history, proxy=proxy, headless=headless, force=force,
                    opts=opts, board=board, slot=i, browser_sem=sem,
                )
            except Exception as e:
                log_exception("target", e)
                res = {"name": t.get("name"), "url": t.get("page_url"), "status": "error",
                       "error": f"{type(e).__name__}: {e}"}
            log_event("target", "target_end", f"대상 처리 종료: {res.get('status')}", level="INFO",
                      status=res.get("status"), reason=res.get("reason") or res.get("error"))
        board.finish(i, res.get("status", "error"))
        CANCEL.wait(random.uniform(1, 3))  # 사이트 부하 완화
        return i, res

    ex = ThreadPoolExecutor(max_workers=max(1, opts.workers))
    futs = [ex.submit(work, i, t) for i, t in enumerate(targets)]
    try:
        while not all(f.done() for f in futs):
            if CANCEL.wait(0.3):
                break
    except KeyboardInterrupt:
        CANCEL.set()
        log("\n[중단] Ctrl+C 감지 - 진행 중인 작업을 정리합니다...")
        log_event("run", "user_interrupt", "사용자 중단(Ctrl+C)", level="WARNING")
        for f in futs:
            f.cancel()
    finally:
        ex.shutdown(wait=True)
        board.stop()
        set_board(None)

    for f in futs:
        if f.cancelled():
            continue
        try:
            i, res = f.result()
            results[i] = res
        except Exception as e:
            log_exception("batch", e)
    return [r for r in results if r]


def _print_summary(report: list[dict]) -> None:
    counts: dict[str, int] = {}
    for r in report:
        counts[r.get("status", "?")] = counts.get(r.get("status", "?"), 0) + 1
    log("결과 요약: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))


def _write_report(report: list[dict], path: Path) -> None:
    """보고서는 쿠키/요청 헤더를 제외하고 URL 의 인증 값을 마스킹해서 저장한다. 같은 내용을 실행 로그에도 복사."""
    clean = sanitize(report)
    with path.open("w", encoding="utf-8") as f:
        json.dump(clean, f, ensure_ascii=False, indent=2)
    get_diagnostics().write_json(path.name, clean)


# ------------------------------------------------------------------ history setup
def _migrate_history_location(dst: Path) -> None:
    """예전 위치(out/history)의 기록을 out/ 밖의 history_data/ 로 병합 이전."""
    old = OUT_DIR / "history"
    if not old.is_dir() or old.resolve() == dst.resolve():
        return
    dst.mkdir(parents=True, exist_ok=True)
    for f in old.glob("*.json"):
        try:
            src = json.loads(f.read_text(encoding="utf-8")) or {}
            tgt_path = dst / f.name
            tgt = json.loads(tgt_path.read_text(encoding="utf-8")) if tgt_path.is_file() else {}
            for k, v in src.items():
                tgt.setdefault(k, v)
            tmp = tgt_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(tgt, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(tgt_path)
        except Exception as e:
            log(f"[History Migration Warning] {f.name}: {e} → 원본을 그대로 둡니다.")
            log_exception("history", e)
            return
    backup = OUT_DIR / f"history.migrated-{datetime.now():%Y%m%d%H%M%S}"
    old.rename(backup)
    log(f"[History] out/history → {dst} 로 이전 완료 (원본 백업: {backup.name})")


def _open_history(opts: Options) -> HistoryManager:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    _migrate_history_location(opts.history_dir)
    h = HistoryManager(opts.history_dir, require_file=opts.require_file,
                       legacy_file=OUT_DIR / "history.json")
    st = h.get_stats()
    log(f"[History] {opts.history_dir} - 기록 {st['entries_count']}건 / 파일 {st['dates_count']}개 "
        f"(파일 존재 확인: {'ON' if opts.require_file else 'OFF'})")
    if st["entries_count"] == 0:
        n_media = sum(1 for f in OUT_DIR.glob("*") if f.is_file() and f.suffix.lower() in MEDIA_EXTS)
        if n_media:
            log(f"[History 경고] 기록이 0건인데 {OUT_DIR} 에 미디어 파일이 {n_media}개 있습니다.\n"
                f"  → 이전 history 폴더를 {opts.history_dir} 로 복사하거나, "
                f"--match-name / --library 로 기존 파일명을 기준으로 건너뛰세요.")
    return h


def run_targets(
    targets_path: Path | None = None,
    only_name: str | None = None,
    proxy: str | None = None,
    headless: bool = True,
    force: bool = False,
    opts: Options | None = None,
) -> list[dict]:
    opts = opts or Options()
    targets_path = targets_path or ROOT / "targets.yaml"
    history = _open_history(opts)

    targets = _load_targets(targets_path)
    if only_name:
        targets = [t for t in targets if t["name"] == only_name]
        if not targets:
            raise SystemExit(f"targets.yaml에 '{only_name}' 대상이 없습니다.")

    report = _run_batch(targets, history, proxy, headless, force, opts)

    report_path = OUT_DIR / "report.json"
    _write_report(report, report_path)
    _print_summary(report)
    log(f"Report: {report_path}")
    return report


def run_crawl_and_download(
    base_url: str,
    start_page: int = 1,
    end_page: int = 1,
    since_date: str | None = None,
    until_date: str | None = None,
    include_undated: bool = True,
    proxy: str | None = None,
    headless: bool = True,
    force: bool = False,
    max_posts: int | None = None,
    wait_ms: int = 8000,
    click_selector: str | None = None,
    opts: Options | None = None,
) -> list[dict]:
    opts = opts or Options()
    history = _open_history(opts)

    since_dt = parse_post_date(since_date) if since_date else None
    until_dt = parse_post_date(until_date) if until_date else None

    log("=== [배치 크롤링 및 다운로드 시작] ===")
    log(f"기준 URL: {base_url}")
    log(f"페이지 범위: {start_page} ~ {end_page} / 동시 다운로드: {opts.workers} / 시도: {opts.attempts}"
        f" / {opts.skip_under:.0f}초 이하 영상 스킵")
    if since_dt:
        log(f"날짜 필터: >= {since_dt.isoformat()}")
    if until_dt:
        log(f"날짜 필터: <= {until_dt.isoformat()}")
    if proxy:
        log("프록시 사용")

    total_candidates: list[dict[str, Any]] = []
    seen_keys: set[str] = set()   # 페이지 밀림/사이드바 위젯으로 인한 중복 후보 제거

    for page_num in range(start_page, end_page + 1):
        target_page_url = build_page_url(base_url, page_num)
        log(f"\n[Crawl Page {page_num}/{end_page}] {target_page_url}")
        with get_diagnostics().stage("crawl"):
            posts = crawl_page(target_page_url, proxy=proxy, headless=headless)
        log(f"  → 발견된 게시글 수: {len(posts)}")
        if not posts:
            log("  → 게시글을 발견하지 못했거나 페이지 접근에 실패했습니다.")
            get_diagnostics().fail("crawl", f"게시글 없음 또는 접근 실패: {mask_text(target_page_url)}")

        for p in posts:
            key = normalize_url(p["url"])
            if key in seen_keys:
                continue
            seen_keys.add(key)

            if not is_date_in_range(p.get("date_obj"), since=since_dt, until=until_dt,
                                    include_undated=include_undated):
                log(f"  [DATE SKIP] 날짜 조건 불일치 ({p.get('date')}): {p['title']}")
                continue

            # 날짜와 무관하게 URL 기준으로 중복 판정
            if not force and history.is_downloaded(p["url"]):
                log(f"  [DUP SKIP] 이미 다운로드 완료됨: {p['title']} ({p.get('date')})")
                continue

            total_candidates.append(p)
            if max_posts and len(total_candidates) >= max_posts:
                log(f"\n최대 다운로드 대상 개수({max_posts}개)에 도달했습니다.")
                break

        if max_posts and len(total_candidates) >= max_posts:
            break
        time.sleep(2)

    log(f"\n=== 다운로드 대상 선별 완료 (총 {len(total_candidates)}개) ===")

    default_click = (
        "iframe >> video, .plyr__control--overlaid, "
        "button[aria-label*='Play'], .vjs-big-play-button"
    )
    targets = [
        {
            "name": sanitize_filename(post["title"]),
            "page_url": post["url"],
            "date": post.get("date"),
            "wait_ms": wait_ms,
            "click_selector": click_selector or default_click,
        }
        for post in total_candidates
    ]

    report = _run_batch(targets, history, proxy, headless, force, opts)

    report_path = OUT_DIR / "report_crawl.json"
    _write_report(report, report_path)
    _print_summary(report)
    log(f"Crawl Report: {report_path}")
    return report


# ------------------------------------------------------------------ run status
def _summarize_report(report: list[dict] | None) -> tuple[str, str | None, str | None]:
    """보고서에서 실행 전체 상태(OK/PARTIAL/FAILED/CANCELLED/ERROR)와 첫 실패 단계·사유를 도출."""
    if CANCEL.is_set():
        return "CANCELLED", "run", "사용자 중단"
    if not report:
        return "OK", None, None
    stage_of = {"no_media_found": "media_discovery", "no_main_found": "classification", "error": "exception",
                "failed": "download", "partial": "download"}
    good = {"ok", "skipped", "skipped_short", "skipped_long"}
    bad = [r for r in report if r.get("status") not in good]
    if not bad:
        return "OK", None, None
    first = bad[0]
    reason = first.get("reason") or first.get("error")
    if not reason:
        sub = next((it for it in first.get("items", []) if it.get("status") not in good), None)
        reason = (sub or {}).get("reason") or first.get("status")
    stage = stage_of.get(first.get("status"), "download")
    if str(reason).startswith("navigation"):
        stage = "navigation"
    has_ok = any(r.get("status") in good for r in report)
    status = "ERROR" if all(r.get("status") == "error" for r in report) else ("PARTIAL" if has_ok else "FAILED")
    return status, stage, mask_text(str(reason))[:300]


# ------------------------------------------------------------------ CLI
def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="비디오 자동 탐색 및 일괄 다운로드 파이프라인")

    parser.add_argument("--config", type=Path, default=ROOT / "config.yaml",
                        help="공통 설정 파일 경로 (기본값: config.yaml)")
    parser.add_argument("--targets", type=Path, default=ROOT / "targets.yaml",
                        help="targets.yaml 설정 파일 경로 (기본값: targets.yaml)")
    parser.add_argument("--only", metavar="NAME", help="특정 target name만 실행")
    parser.add_argument("--url", metavar="POST_URL", help="글 1개만 바로 처리하고 결과(debug 포함)를 출력 (테스트/재시도용)")
    parser.add_argument("--discover-only", action="store_true",
                        help="미디어 다운로드 없이 스트림 URL만 탐색/확인")
    parser.add_argument("--manual-playback", action="store_true",
                        help="--url 페이지를 실제 브라우저로 열어 사용자가 직접 재생하고 네트워크/플레이어 로그 수집 (다운로드 안 함)")

    parser.add_argument("--crawl", metavar="URL",
                        help="일괄 다운로드할 카탈로그 기본 URL (예: https://s28.testonline.co)")
    parser.add_argument("--start-page", type=int, default=1, help="순회 시작 페이지 (기본값: 1)")
    parser.add_argument("--end-page", type=int, default=1, help="순회 종료 페이지 (기본값: 1)")
    parser.add_argument("--since", metavar="YYYY-MM-DD", help="지정 날짜 이후(포함) 게시글만")
    parser.add_argument("--until", metavar="YYYY-MM-DD", help="지정 날짜 이전(포함) 게시글만")
    parser.add_argument("--max-posts", type=int, help="다운로드할 최대 게시글 개수")

    parser.add_argument("--proxy", metavar="PROXY_URL", help="HTTP/SOCKS5 프록시 URL")
    parser.add_argument("--headful", action="store_true", help="브라우저 창을 띄워 실행")
    parser.add_argument("--background", action="store_true", help="스트리밍 다운로드 시 Chrome 창을 최소화하여 PC 작업을 방해하지 않도록 합니다")
    parser.add_argument("--force", action="store_true", help="중복 검사를 무시하고 강제 재다운로드")

    parser.add_argument("--workers", type=int, default=5, help="동시에 처리할 게시글 수 (기본값: 5, Chrome 스트리밍은 최대 5개)")
    parser.add_argument(
        "--max-download-pages", type=int, default=MAX_OPEN_DOWNLOAD_PAGES,
        help=f"사용자 Chrome에 남겨 둘 download 탭 상한 (기본값: {MAX_OPEN_DOWNLOAD_PAGES}). 넘으면 새 탭을 열지 않습니다",
    )
    parser.add_argument("--attempts", type=int, default=3, help="항목당 총 시도 횟수 (기본값: 3)")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TOTAL_TIMEOUT,
                        help="파일당 최대 소요 시간(초)")
    parser.add_argument("--stall-timeout", type=int, default=DEFAULT_STALL_TIMEOUT,
                        help="진행이 없을 때 중단하는 시간(초)")
    parser.add_argument("--skip-under", type=float, default=60.0, metavar="SEC",
                        help="이 길이(초) 이하의 영상은 건너뜀 (기본값: 60, 0이면 끄기)")

    parser.add_argument("--history-dir", type=Path, default=HISTORY_DIR,
                        help=f"history 저장 폴더 (기본값: {HISTORY_DIR.name}/, out/ 밖)")
    parser.add_argument("--verify-files", action="store_true",
                        help="history에 기록된 파일이 실제로 존재할 때만 '다운로드됨'으로 간주 (기본: history만 신뢰)")
    parser.add_argument("--match-name", action="store_true",
                        help="파일명이 같은 기존 파일(out/)이 있으면 건너뜀 (history 유실/URL 변경 대비)")
    parser.add_argument("--library", type=Path, action="append", metavar="DIR",
                        help="옮겨 둔 파일이 있는 폴더(여러 번 지정 가능). 파일명 일치 시 건너뜀")

    parser.add_argument("--cooldown-hours", type=float, default=0.0, metavar="H",
                        help="같은 글이 반복 실패(--cooldown-after 회 이상)하면 H시간 동안 재탐색을 보류 (기본값: 0=끄기)")
    parser.add_argument("--cooldown-after", type=int, default=2, metavar="N",
                        help="--cooldown-hours 적용 기준이 되는 누적 실패 횟수 (기본값: 2)")
    parser.add_argument("--allow-pending", action="store_true",
                        help="본편 근거가 약한 PENDING 후보도 다운로드 시도 (기본값: False, 광고 오인 방지 fail-closed)")
    parser.add_argument("--passive-embed", action="store_true",
                        help="임베드 탐색의 라우팅/스크립트 주입을 끔 (--discover-only와 함께 사용하면 다운로드 없이 진단)")
    parser.add_argument("--max-url-age", type=float, default=300.0, metavar="SEC",
                        help="미디어 URL 발급 시각(URL 경로 접두사 epoch-ms)이 이 초보다 오래됐으면 같은 글을 재탐색해 새 URL로 교체 (기본값: 300, 0이면 끄기)")
    parser.add_argument("--log-retain", type=int, default=DEFAULT_RETAIN, metavar="N",
                        help=f"logs/runs 에 보관할 최근 실행 수 (기본값: {DEFAULT_RETAIN}, 0이면 정리 안 함)")
    return parser


def _name_from_url(url: str) -> str:
    """--url 용 기본 이름: 경로 마지막 조각(영상 확장자는 제거: x.m3u8 → x). 없으면 'video'."""
    from urllib.parse import unquote, urlparse
    slug = unquote(urlparse(url).path.strip("/").split("/")[-1]) or "video"
    stem, dot, ext = slug.rpartition(".")
    if dot and stem and ext.lower() in {"m3u8", "mpd", "mp4", "mkv", "webm", "mov", "ts", "html", "htm", "php"}:
        slug = stem
    return sanitize_filename(slug)



def _manual_playback(url: str, proxy: str | None = None) -> None:
    """CDP 브라우저에서 사용자가 직접 재생/다운로드하는 동안 네트워크 증거를 수집한다."""
    from urllib.parse import parse_qsl, urlsplit, urlunsplit, urlencode

    diag = get_diagnostics()
    observed: dict[str, dict[str, Any]] = {}
    request_records: dict[int, dict[str, Any]] = {}
    downloads: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    lock = threading.RLock()
    finished = threading.Event()
    response_count = 0
    max_events = 2000

    safe_query_keys = {
        "userproject", "alt", "generation", "ifgenerationmatch",
        "prettyprint", "response-content-type", "response-content-disposition",
    }
    sensitive_key_re = re.compile(
        r"(token|signature|credential|authorization|auth|secret|password|api.?key|"
        r"access.?key|expires|policy|key.?pair|jwt)", re.I
    )

    def safe_url(raw_url: str) -> str:
        try:
            p = urlsplit(raw_url)
            pairs = []
            for key, value in parse_qsl(p.query, keep_blank_values=True):
                lk = key.lower()
                if lk in safe_query_keys:
                    pairs.append((key, value))
                elif sensitive_key_re.search(lk):
                    pairs.append((key, "[REDACTED]"))
                else:
                    pairs.append((key, "[OMITTED]"))
            return urlunsplit((p.scheme, p.netloc, p.path, urlencode(pairs), ""))
        except Exception:
            return mask_text(raw_url)

    request_header_allow = {
        "user-agent", "referer", "origin", "accept", "accept-language",
        "range", "if-range", "if-none-match", "if-modified-since",
        "sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform",
        "sec-fetch-dest", "sec-fetch-mode", "sec-fetch-site", "x-goog-user-project",
    }
    response_header_allow = {
        "content-type", "content-length", "content-range", "accept-ranges",
        "content-disposition", "cache-control", "etag", "last-modified",
        "x-goog-generation", "x-goog-metageneration", "x-goog-hash",
        "x-goog-stored-content-length", "x-goog-stored-content-encoding", "x-goog-storage-class",
    }

    def pick_headers(raw: dict, allowed: set[str]) -> dict[str, str]:
        return {
            str(k).lower(): str(v)[:2000]
            for k, v in (raw or {}).items()
            if str(k).lower() in allowed
        }

    def is_media_or_download(raw_url: str, content_type: str = "", response_headers: dict | None = None) -> bool:
        try:
            parsed = urlsplit(raw_url)
            path, host = parsed.path.lower(), (parsed.hostname or "").lower()
        except Exception:
            path, host = raw_url.lower(), ""
        ct = (content_type or "").lower()
        cd = ((response_headers or {}).get("content-disposition") or "").lower()
        return (
            path.endswith((".mp4", ".m3u8", ".mpd", ".webm", ".m4v", ".ts", ".mov", ".mkv"))
            or any(x in ct for x in ("video/", "mpegurl", "dash+xml"))
            or "attachment" in cd
            or ("storage.googleapis.com" in host and (ct in ("application/octet-stream", "") or "video" in ct))
        )

    def persist(event: dict | None = None) -> None:
        with lock:
            if event:
                events.append(event)
                if len(events) > max_events:
                    del events[:len(events) - max_events]
            payload = {
                "page_url": url,
                "captured_at": datetime.now().astimezone().isoformat(),
                "response_event_count": response_count,
                "responses": list(observed.values()),
                "downloads": list(downloads),
                "network_events": list(events),
                "note": "Cookie/Authorization 및 서명 URL 인증 쿼리 값은 저장하지 않음. userProject와 Range 관련 정보는 보존.",
            }
        diag.write_json("manual_playback.json", payload)

    def event_record(kind: str, **fields) -> None:
        persist({
            "event": kind,
            "observed_at": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            **fields,
        })

    def on_request(req) -> None:
        try:
            raw_headers = req.all_headers()
        except Exception:
            raw_headers = {}
        try:
            frame_url = req.frame.url
        except Exception:
            frame_url = ""
        rec = {
            "url": safe_url(req.url),
            "method": req.method,
            "resource_type": req.resource_type,
            "request_headers": pick_headers(raw_headers, request_header_allow),
            "frame_url": safe_url(frame_url) if frame_url else "",
            "is_navigation_request": req.is_navigation_request(),
        }
        request_records[id(req)] = rec
        if is_media_or_download(req.url):
            event_record("media_request", **rec)

    def on_response(resp) -> None:
        nonlocal response_count
        try:
            req = resp.request
            try:
                req_headers_raw = req.all_headers()
            except Exception:
                req_headers_raw = {}
            try:
                resp_headers_raw = resp.headers
            except Exception:
                resp_headers_raw = {}
            req_headers = pick_headers(req_headers_raw, request_header_allow)
            resp_headers = pick_headers(resp_headers_raw, response_header_allow)
            is_media = is_media_or_download(resp.url, resp_headers.get("content-type", ""), resp_headers)
            if not is_media:
                if resp.status >= 400:
                    try:
                        frame_url = resp.frame.url
                    except Exception:
                        frame_url = ""
                    error = {
                        "url": safe_url(resp.url),
                        "status": resp.status,
                        "status_text": resp.status_text,
                        "content_type": resp_headers.get("content-type"),
                        "response_headers": resp_headers,
                        "request_headers": req_headers,
                        "request_method": req.method,
                        "resource_type": req.resource_type,
                        "frame_url": safe_url(frame_url) if frame_url else "",
                        "observed_at": datetime.now().astimezone().isoformat(timespec="milliseconds"),
                    }
                    event_record("http_error_response", **error)
                    diag.event(
                        "manual_playback", "http_error_response",
                        f"브라우저 HTTP 오류 응답 {resp.status}",
                        level="WARNING",
                        response_url=error["url"],
                        content_type=error["content_type"],
                        request_method=req.method,
                        resource_type=req.resource_type,
                    )
                return
            try:
                frame_url = resp.frame.url
            except Exception:
                frame_url = ""
            item = {
                "url": safe_url(resp.url),
                "status": resp.status,
                "status_text": resp.status_text,
                "content_type": resp_headers.get("content-type"),
                "content_length": resp_headers.get("content-length"),
                "content_range": resp_headers.get("content-range"),
                "accept_ranges": resp_headers.get("accept-ranges"),
                "content_disposition": resp_headers.get("content-disposition"),
                "response_headers": resp_headers,
                "request_headers": req_headers,
                "request_method": req.method,
                "resource_type": req.resource_type,
                "frame_url": safe_url(frame_url) if frame_url else "",
                "observed_at": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            }
            key = item["url"] + "|" + str(item["status"]) + "|" + str(item.get("content_range") or "")
            with lock:
                observed[key] = item
                response_count += 1
            event_record("media_response", **item)
            diag.event(
                "manual_playback", "media_response",
                f"브라우저 미디어/다운로드 응답 HTTP {resp.status}",
                level="INFO" if resp.status < 400 else "WARNING",
                media_url=item["url"], content_type=item.get("content_type"),
                content_range=item.get("content_range"),
                content_disposition=item.get("content_disposition"),
                request_method=req.method,
                x_goog_user_project=req_headers.get("x-goog-user-project"),
            )
        except Exception as exc:
            log_exception("manual_playback_response", exc, page_url=url)

    def on_request_failed(req) -> None:
        try:
            if is_media_or_download(req.url):
                event_record(
                    "media_request_failed", url=safe_url(req.url), method=req.method,
                    resource_type=req.resource_type, failure=str(req.failure)[:1000],
                    request_headers=pick_headers(req.all_headers(), request_header_allow),
                )
        except Exception as exc:
            log_exception("manual_playback_request_failed", exc, page_url=url)

    def on_download(download_obj) -> None:
        try:
            item = {
                "url": safe_url(download_obj.url),
                "suggested_filename": download_obj.suggested_filename,
                "page_url": safe_url(download_obj.page.url),
                "observed_at": datetime.now().astimezone().isoformat(timespec="milliseconds"),
                "save_path": None,
                "failure": None,
            }
            with lock:
                downloads.append(item)
            event_record("browser_download", **item)
        except Exception as exc:
            log_exception("manual_playback_download", exc, page_url=url)

    def attach_page(target_page) -> None:
        try:
            target_page.on("request", on_request)
            target_page.on("response", on_response)
            target_page.on("requestfailed", on_request_failed)
            target_page.on("download", on_download)
            target_page.on("pageerror", lambda exc: event_record(
                "page_error", page_url=safe_url(target_page.url), error=str(exc)[:1000]))
            target_page.on("console", lambda msg: event_record(
                "console_error", page_url=safe_url(target_page.url), message=msg.text[:1000])
                if msg.type == "error" else None)
            event_record("page_attached", page_url=safe_url(target_page.url))
        except Exception as exc:
            log_exception("manual_playback_attach_page", exc, page_url=url)

    snapshot_js = r"""() => {
      const out = {url: location.href, title: document.title,
        readyState: document.readyState, jwplayers: [], videos: [], sources: []};
      try {
        if (typeof jwplayer === 'function') {
          document.querySelectorAll('.jwplayer,[id^="jwplayer"],#player').forEach((el, i) => {
            try {
              const p = jwplayer(el.id || undefined);
              const pl = p && p.getPlaylist ? (p.getPlaylist() || []) : [];
              out.jwplayers.push({id: el.id || ('player-' + i),
                state: p && p.getState ? p.getState() : null,
                position: p && p.getPosition ? p.getPosition() : null,
                duration: p && p.getDuration ? p.getDuration() : null,
                playlist: pl.map((x, n) => ({index:n, title:x.title || null,
                  duration:x.duration || null,
                  sources:(x.allSources || x.sources || []).map(y => ({
                    file:y.file || null, type:y.type || null, label:y.label || null}))}))});
            } catch(e) { out.jwplayers.push({error:String(e)}); }
          });
        }
      } catch(e) { out.jw_error = String(e); }
      document.querySelectorAll('video').forEach((v, i) => out.videos.push({
        index:i, src:v.currentSrc || v.src || null, readyState:v.readyState,
        networkState:v.networkState, paused:v.paused, currentTime:v.currentTime,
        duration:Number.isFinite(v.duration) ? v.duration : null,
        videoWidth:v.videoWidth, videoHeight:v.videoHeight,
        error:v.error ? {code:v.error.code, message:v.error.message} : null}));
      document.querySelectorAll('source').forEach((x, i) =>
        out.sources.push({index:i, src:x.src || x.getAttribute('src'), type:x.type || null}));
      return out;
    }"""

    def wait_for_enter() -> None:
        try:
            input("\n브라우저에서 직접 재생/다운로드를 수행한 뒤 이 콘솔에서 Enter를 누르세요: ")
        except (EOFError, KeyboardInterrupt):
            pass
        finally:
            finished.set()

    log_event("manual_playback", "started",
              "사용자 직접 재생/다운로드 진단 시작 (자동 클릭/다운로드 없음)", page_url=url)
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp("http://127.0.0.1:9222")
        if not browser.contexts:
            raise RuntimeError("CDP 연결은 되었지만 Chrome browser context를 찾지 못했습니다.")
        context = browser.contexts[0]
        context.on("page", attach_page)
        page = context.new_page()
        attach_page(page)
        attach_page_diagnostics(page, "manual")
        try:
            response = page.goto(url, wait_until="domcontentloaded", timeout=45000)
            diag.note_page(url)
            diag.note_frames([frame.url for frame in page.frames])
            log_event("manual_playback", "page_loaded", "수동 재생 페이지 로드",
                      page_url=url, status=response.status if response else None,
                      final_url=safe_url(page.url))
            print("\n[수동 재생/다운로드 진단]")
            print("1. 열린 Chrome에서 동영상을 직접 재생하세요.")
            print("2. 다운로드 버튼이 있다면 직접 눌러 다운로드를 시도하세요.")
            print("3. 다운로드가 시작되거나 실패한 뒤 이 콘솔에서 Enter를 누르세요.")
            print("4. Cookie/Authorization 및 서명 URL 인증 값은 저장하지 않습니다.")
            threading.Thread(target=wait_for_enter, daemon=True).start()
            while not finished.is_set():
                page.wait_for_timeout(250)
            page.wait_for_timeout(1200)

            frame_snapshots = []
            for index, frame in enumerate(page.frames):
                try:
                    data = frame.evaluate(snapshot_js)
                    data["frame_index"] = index
                    data["frame_url"] = safe_url(frame.url)
                    frame_snapshots.append(data)
                except Exception as exc:
                    frame_snapshots.append({
                        "frame_index": index, "frame_url": safe_url(frame.url),
                        "snapshot_error": f"{type(exc).__name__}: {str(exc)[:250]}",
                    })
            persist({
                "event": "final_snapshot",
                "observed_at": datetime.now().astimezone().isoformat(timespec="milliseconds"),
                "frames": frame_snapshots,
            })
            with lock:
                responses = list(observed.values())
                download_snapshot = list(downloads)
            ok_count = sum(1 for x in responses if x.get("status") in (200, 206))
            error_count = sum(1 for x in responses if x.get("status", 0) >= 400)
            log_event("manual_playback", "completed", "수동 재생/다운로드 진단 완료",
                      page_url=url, unique_media_responses=len(responses),
                      successful_media_responses=ok_count, error_media_responses=error_count,
                      browser_download_events=len(download_snapshot))
            print(
                f"\n[수집 완료] 미디어 응답 {len(responses)}개 / 정상(200·206) {ok_count}개 / "
                f"오류 {error_count}개 / 브라우저 다운로드 이벤트 {len(download_snapshot)}개"
            )
            print(f"[로그] {diag.dir / 'manual_playback.json'}")
        except Exception as exc:
            log_exception("manual_playback", exc, page_url=url)
            raise
        finally:
            # CDP로 연결한 Chrome은 사용자의 브라우저이므로 browser.close()를 호출하지 않는다.
            # sync_playwright 종료 시 연결만 정리한다.
            pass


def _dispatch(args: argparse.Namespace, opts: Options, headless: bool) -> list[dict] | None:
    if args.manual_playback:
        if not args.url:
            raise ValueError('--manual-playback 옵션은 --url 과 함께 사용해야 합니다.')
        _manual_playback(args.url, proxy=args.proxy)
        return None

    if args.url:
        t = {
            "name": _name_from_url(args.url), "page_url": args.url, "wait_ms": 8000,
            "click_selector": "iframe >> video, .plyr__control--overlaid, button[aria-label*='Play'], .vjs-big-play-button",
        }

        if args.discover_only:
            groups = discover_videos(
                t["page_url"],
                wait_ms=t["wait_ms"],
                click_selector=t["click_selector"],
                proxy=args.proxy,
                headless=headless,
                passive=opts.passive_embed,
            )
            print(json.dumps(sanitize(groups), ensure_ascii=False, indent=2))
            return None

        history = _open_history(opts)
        report = _run_batch([t], history, args.proxy, headless, args.force, opts)
        print(json.dumps(sanitize(report), ensure_ascii=False, indent=2))
        return report

    if args.crawl:
        return run_crawl_and_download(
            base_url=args.crawl,
            start_page=args.start_page,
            end_page=args.end_page,
            since_date=args.since,
            until_date=args.until,
            proxy=args.proxy,
            headless=headless,
            force=args.force,
            max_posts=args.max_posts,
            opts=opts,
        )

    if args.discover_only:
        for t in _load_targets(args.targets):
            if args.only and t["name"] != args.only:
                continue
            log(f"\n=== Discovering: {t['name']} ===")
            with diag_context(target=t["name"], page_url=t["page_url"]):
                try:
                    groups = discover_videos(
                        t["page_url"],
                        wait_ms=t.get("wait_ms", 6000),
                        click_selector=t.get("click_selector"),
                        proxy=args.proxy or t.get("proxy"),
                        headless=headless,
                        passive=opts.passive_embed,
                    )
                except DiscoverNavigationError as e:
                    log(f"  [Navigation Error] {e}")
                    log_event("navigation", "navigation_error", str(e), level="WARNING", status=getattr(e, "status", None))
                    continue
            log(f"  영상 {len(groups)}개")
            for g in groups:
                best = select_best(g["candidates"], proxy=args.proxy or t.get("proxy"))
                dur = probe_duration(best, proxy=args.proxy or t.get("proxy")) if best else None
                dur_s = f"{dur:.0f}s" if dur is not None else "길이 미확인"
                extra = " (근거 약함)" if g.get("low_confidence") else ""
                log(f"  #{g['index']:02d} {dur_s}{extra}\t{mask_text(best['url']) if best else None}")
        return None

    return run_targets(
        targets_path=args.targets,
        only_name=args.only,
        proxy=args.proxy,
        headless=headless,
        force=args.force,
        opts=opts,
    )

def _try_lock(fh) -> bool:
    """락 획득 시도 (논블로킹). 이미 다른 프로세스가 잡고 있으면 False."""
    try:
        fh.seek(0)
        if sys.platform == "win32":
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def wait_for_other_instance(poll: float = 2.0, report_every: float = 60.0) -> None:
    """다른 main.py 가 실행 중이면 끝날 때까지 대기한 뒤 락을 잡는다.

    락은 프로세스 종료 시(정상/예외/강제 종료 모두) OS 가 자동으로 해제한다.
    대기 중 Ctrl+C 를 누르면 실행하지 않고 종료한다.
    """
    global _lock_fh
    fh = open(LOCK_PATH, "a+b")
    if fh.seek(0, os.SEEK_END) == 0:      # Windows msvcrt.locking 은 1바이트 이상 있는 파일이 안전
        fh.write(b"\0")
        fh.flush()

    started = last_report = time.monotonic()
    waiting = False
    try:
        while not _try_lock(fh):
            now = time.monotonic()
            if not waiting:
                log("[대기] 다른 main.py 가 실행 중입니다. 종료될 때까지 기다립니다... (Ctrl+C 로 취소)")
                waiting = True
            elif now - last_report >= report_every:
                log(f"[대기] 아직 다른 main.py 가 실행 중입니다. ({int(now - started)}초 경과)")
                last_report = now
            time.sleep(poll)
    except KeyboardInterrupt:
        fh.close()
        log("\n[중단] 대기 중 사용자 요청으로 종료합니다.")
        sys.exit(130)

    if waiting:
        log(f"[대기 종료] 이전 실행이 끝났습니다. ({int(time.monotonic() - started)}초 대기) 실행을 시작합니다.")
    _lock_fh = fh

def main() -> None:
    disable_quickedit()  # Windows 콘솔 클릭 시 멈춤 방지
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    parser = _build_parser()
    args = parser.parse_args()
    try:
        streaming_max_duration_seconds = _load_config(args.config)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        parser.error(f"설정 파일 오류: {exc}")
    headless = not args.headful

    wait_for_other_instance()          # ← 추가: 이미 실행 중이면 여기서 대기

    # 진단 세션은 기본 활성화: 성공/실패/예외/중단 어떤 경로로 끝나도 summary.json 이 남는다.
    diag = init_diagnostics(LOG_DIR, retain=args.log_retain, meta={
        "mode": "manual_playback" if args.manual_playback else "url" if args.url else "crawl" if args.crawl else "discover_only" if args.discover_only else "targets",
        "workers": args.workers, "attempts": args.attempts, "skip_under": args.skip_under,
        "streaming_max_duration_seconds": streaming_max_duration_seconds,
        "max_download_pages": args.max_download_pages,
        "headless": headless, "proxy": bool(args.proxy), "force": args.force, "env": _env_info(),
    })
    diag.add_snapshot("blacklist.json", blacklist.snapshot)
    log(f"[진단] 실행 ID {diag.run_id} → 로그: {diag.dir}")

    status, f_stage, f_reason = "OK", None, None
    report: list[dict] | None = None
    try:
        library = None
        if args.match_name or args.library:
            library = Library([OUT_DIR, *(args.library or [])])
            log(f"[Library] 파일명 매칭용 {len(library)}개 파일 인덱싱")

        opts = Options(
            workers=max(1, args.workers),
            attempts=max(1, args.attempts),
            total_timeout=args.timeout,
            stall_timeout=args.stall_timeout,
            require_file=args.verify_files,
            skip_under=max(0.0, args.skip_under),
            streaming_max_duration_seconds=streaming_max_duration_seconds,
            cooldown_hours=max(0.0, args.cooldown_hours),
            cooldown_after=max(1, args.cooldown_after),
            history_dir=args.history_dir,
            library=library,
            allow_pending=args.allow_pending,
            passive_embed=args.passive_embed,
            max_url_age=args.max_url_age,
            max_open_download_pages=max(0, args.max_download_pages),
            background=args.background,
        )
        report = _dispatch(args, opts, headless)
        status, f_stage, f_reason = _summarize_report(report)
    except KeyboardInterrupt:
        CANCEL.set()
        status, f_stage, f_reason = "CANCELLED", "run", "사용자 중단(Ctrl+C)"
        log_event("run", "user_interrupt", "사용자 중단(Ctrl+C)", level="WARNING")
        log("\n[중단] 사용자 요청으로 종료합니다.")
    except SystemExit as e:
        status, f_stage, f_reason = ("OK", None, None) if e.code in (None, 0) else ("FAILED", "startup", str(e.code))
        raise
    except Exception as e:
        status, f_stage, f_reason = "ERROR", "exception", f"{type(e).__name__}: {e}"
        log_exception("run", e)
        raise
    finally:
        diag.finalize(status, f_stage, f_reason)
        print(f"[진단] 실행 상태: {status} / 로그 폴더: {diag.dir}", flush=True)
        if diag.zip_path:
            print(f"[진단] 전달용 ZIP: {diag.zip_path}", flush=True)


if __name__ == "__main__":
    main()