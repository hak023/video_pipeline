# `chn26112410` 스트림 다운로드 실패 원인 분석 리포트

- **분석 일시**: 2026-12-02
- **대상 실행 ID**: `20261202_005704_7e113a`
- **분석 데이터**:
  - `out/chn26112410_222613d2_playback/playback_capture.json`
  - `logs/runs/20261202_005704_7e113a/playback_222613d2.json`
  - `logs/runs/20261202_005704_7e113a/run.log`
- **관련 소스**: `openx_handoff.py`, `playback_capture.py`

---

## 1. 핵심 요약

본편 고화질 파일(`708585486.mp4`, 총 `708,585,486` bytes, 재생 시간 21분 15초)을 전체의 **87.2% (`617,709,568` bytes)**까지 수신한 상태에서 `net::ERR_ABORTED`로 스트림이 중단되었고, 직후 **플레이어가 저화질 파일(`120608744.mp4`)로 자동 전환**되었습니다.  
이후 `fill_gaps()`의 직접 HTTP Range 요청은 서버의 `403 Forbidden` 응답으로 차단되었고, 브라우저 `seek` 재수신 역시 **저화질 소스가 활성화된 상태에서 1회만 실행된 뒤 `tail_pending` 조건에 의해 후속 시도가 막히면서** 남은 구간(`617,709,568 ~ 708,585,486`, 약 86.7 MB)을 끝내 채우지 못하고 `stalled`로 최종 실패했습니다.

---

## 2. 캡처 파일 및 구간 현황

| 항목 | 내용 |
| :--- | :--- |
| **본편 파일 (`708585486.mp4`)** | 전체 크기 `708,585,486` bytes (`21:15`) |
| **조각 1 (`001_..._708585486.mp4`)** | `bytes 0-298450943/708585486` (`298,450,944` bytes, `truncated=true`) |
| **조각 2 (`002_..._708585486.mp4`)** | `bytes 285245440-617709567/708585486` (`332,464,128` bytes, `truncated=true`) |
| **조각 3 (`003_..._120608744.mp4`)** | `bytes 102694912-120608743/120608744` (`17,913,832` bytes, 저화질 파일 끝부분) |
| **본편 확보 범위 (`covered`)** | `0 ~ 617,709,567` (`617,709,568 / 708,585,486` bytes, **87.2%**) |
| **미수신 갭 (`Gap`)** | `617,709,568 ~ 708,585,486` (`90,875,918` bytes, **마지막 12.8%**) |
| **건너뜀 (`skipped`)** | `cdp_loading_failed` (`net::ERR_ABORTED`, `canceled=True`) 총 5건 (`aborted_gaps`: 6건) |
| **최종 상태** | `stop_reason: "stalled"`, `complete: false` |

---

## 3. 타임라인 및 연쇄 실패 원인

### ① 초기 직접 다운로드 403 차단 (`01:04:58`)
- `01:04:58.101`: 첫 번째 본편 요청(`request_id: 45088.64`, `.../oau25qnu8qo/708585486.mp4`, `Range: bytes=0-`) 시작.
- `01:04:58.650 ~ 01:04:58.846`: 파이썬 직접 다운로드(`direct_download`)가 `no_referer`, `with_referer` 두 전략 모두 **`HTTP Error 403: Forbidden`**으로 실패(`cache_error: "direct_download: 모든 요청 헤더 전략이 실패함(403 또는 연결 오류)"`)하여 브라우저 CDP 스트리밍 캡처에만 의존하게 됨.

### ② 1차 중단 및 동일 화질 재연결 (`01:13:35 ~ 01:13:56`)
- `01:13:35.835`: `45088.64`가 `298,450,944` bytes 수신 지점에서 `net::ERR_ABORTED (canceled=True)`로 종료됨.
- `01:13:36.977`: 플레이어가 새 URL 토큰(`.../1796141615895/27poee9phoo/708585486.mp4`)으로 재요청(`45088.68` 취소 후 `45088.74`에서 `Range: bytes=285245440-`)을 시작하면서 동일 화질(`708585486.mp4`) 수신이 이어짐 (`01:23:29`까지 `617,709,567` 지점 확보).

### ③ 2차 중단 후 저화질(`120608744.mp4`)로 자동 다운그레이드 (`01:23:29 ~ 01:26:38`)
- `01:23:29.988`: `45088.74`가 `net::ERR_ABORTED (canceled=True)`로 재차 중단됨.
  - 같은 시각(`01:23:31 ~ 01:23:32`), 동시 실행 중이던 다른 스트림(`3572152234.mp4`, `798931839.mp4`)들도 일제히 `ERR_ABORTED` 후 저화질 파일로 전환됨.
- `01:23:32.076`: 플레이어가 고화질 `708585486.mp4`의 남은 뒷부분(`617MB~708MB`)을 재요청하는 대신, **저화질 파일 `o9cvqo0sqkk/120608744.mp4` (`bytes=102694912-120608743/120608744`)** 로 전환하여 마지막 `17,913,832` bytes만 받고 `01:26:37.381`에 수신을 완료함.
- **화질 고정(`_lock_highest_quality`)이 전환을 막지 못한 이유** (`openx_handoff.py`):
  - `_capture_until_full()`에서 초기 시도 후 `quality_locked = True`가 되면 루프 내 `_lock_highest_quality(page)` 호출이 중단됨(`QUALITY_LOCK_MAX_TRIES` / `quality_locked` 체크).
  - 스트림 오류 또는 서비스 워커(`sw.import.v3.js:activated`) 복구 과정에서 플레이어 내부 소스가 저화질 MP4 URL로 변경될 때 `jw.on('levelsChanged')` 이벤트 훅만으로는 고화질(`708585486.mp4`)로 원복하지 못함.
- `playback_capture.py`의 그룹 병합(`media_progress()`)은 파일 크기가 같은(`t == c_t`) 경우에만 병합하므로, `708,585,486` bytes 파일과 `120,608,744` bytes 파일은 정상적으로 분리됨.

### ④ `fill_gaps()` 직접 Range 복구 실패 (`01:26:41 ~ 01:26:42`)
- `01:26:41.683 ~ 01:26:42.425`: `fill_gaps()`가 누락 구간(`bytes=617709568-628195327`)을 후보 URL 2개(`27poee9phoo/708585486.mp4`, `oau25qnu8qo/708585486.mp4`)로 직접 요청했으나 모두 **`HTTP Error 403: Forbidden`**으로 거절됨(`gap_fill_stopped`, `status: 403`).
- 브라우저 컨텍스트 내 `fetch` 폴백은 `storage.googleapis.com`의 교차 출처(CORS) 제약으로 건너뜀(`fallback_browser_skipped_cors`).

### ⑤ 저화질 상태에서 `seek` 실행 및 `tail_pending` 조건으로 후속 `seek` 차단 (`01:26:42 ~ 01:28:09`)
- `01:26:42`: `120608744.mp4`가 파일 끝(`120,608,743`)까지 재생되면서 `_player_playback_ended(page)`가 `True`가 되자 `_GapSeeker.step()`이 호출되어 **`1111.1초` 지점으로 seek** (`누락 구간(617,709,568~708,585,486) 재수신 유도: 1111.1초 지점으로 이동`).
- **원인 A — 저화질 소스 상태에서 seek 실행**: `_SEEK_PLAYER_JS`(`openx_handoff.py`)가 seek 직전에 고화질 복원/검증을 수행하지 않았기 때문에, 브라우저는 당시 활성화된 **저화질 `120608744.mp4` (`bytes=0-`, `105054208-`, `1671168-`, `105152512-`)** 만 재요청했고 고화질 `708585486.mp4`는 1바이트도 요청되지 않음(`capture_trace` `01:26:42.444 ~ 01:26:44.856`).
- **원인 B — `tail_pending` 조건에 의한 재시도 차단**: `1111.1초`로 이동한 직후 `<video>.ended`가 해제되면서 `playback_ended`가 다시 `False`가 됨. 이때 본편의 유일한 갭 `(617709568, 708585486)`은 끝 오프셋이 `total`과 같아 `_GapSeeker.step()`의 아래 조건에 걸려 이후 90초 동안 후속 seek(10초 preroll 재시도 포함)가 한 번도 실행되지 못하고 `01:28:09`에 `stalled`로 종료됨:
  ```python
  tail_pending = bool(gaps) and total > 0 and gaps[-1][1] >= total
  if tail_pending and not playback_ended:
      return False
  ```

---

## 4. 코드 개선 권장 사항

1. **본편 화질 이탈 감지 및 `seek` 전 고화질 강제 복원 (`openx_handoff.py`)**
   - `_seek_player_to_gap()` 실행 직전 `_lock_highest_quality(page)`를 재호출하여 플레이어가 저화질로 내려가 있을 경우 최고 화질 소스로 복귀한 뒤 `seek`하도록 개선.
   - 캡처 중 본편(`total` 최대 그룹)과 다른 크기의 미디어 파일이 수신되거나 저화질 재생이 감지되면 `quality_locked`를 해제해 화질 고정을 다시 적용.
2. **`_GapSeeker.step()`의 `tail_pending` 판정 보완 (`openx_handoff.py`)**
   - 이미 한 번 이상 `seek` 복구가 시작된 상태(`self.attempts > 0`)에서는 `seek` 직후 `playback_ended`가 일시적으로 `False`로 돌아가더라도, 남은 tail 갭에 대한 재시도(`GAP_SEEK_PREROLL_SECONDS`의 다음 오프셋 등)가 `tail_pending` 조건에 의해 차단되지 않도록 예외 처리 추가.
