import asyncio
import base64
import binascii
import hashlib
import json
import logging
import math
import os
import random
import struct
from collections import defaultdict
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx

from mi_fitness_mcp.adapters.base import DataAdapter, WorkoutSamplesUnavailableError
from mi_fitness_mcp.adapters.fds import (
    FDS_FILE_TYPE_GPS_TRACK,
    FDS_FILE_TYPE_SPORT_RECORD,
    SUPPORTED_RECORD_PROTO_TYPES,
    TYPE_CADENCE,
    TYPE_CALORIES,
    TYPE_DISTANCE,
    TYPE_HEIGHT_VALUE,
    TYPE_HR,
    TYPE_PACE,
    TYPE_SPEED,
    FdsParseError,
    build_fds_suffix,
    decrypt_fds_blob,
    fds_server_key,
    parse_gps_record,
    parse_sport_record,
)
from mi_fitness_mcp.auth import save_mi_fitness_token
from mi_fitness_mcp.models import (
    AbnormalHeartBeatEvent,
    BodyMeasurement,
    DailyActivity,
    GpsPoint,
    HeartRateSample,
    SleepSession,
    SleepStage,
    SpO2Sample,
    StressSample,
    Workout,
    WorkoutSample,
)

LOGIN_PREFIX = b"&&&START&&&"
# Export only identified health metrics from sport reports. Unmapped units and
# enumerations retain Xiaomi's field names and values.
WORKOUT_SOURCE_METRICS = frozenset({
    "aerobic_train_effect_level", "anaerobic_train_effect_level", "hrm_aerobic_duration",
    "hrm_anaerobic_duration", "hrm_extreme_duration", "hrm_fat_burning_duration",
    "hrm_warm_up_duration", "lower_limit_heartrate_zone_one", "lower_limit_heartrate_zone_two",
    "lower_limit_heartrate_zone_three", "lower_limit_heartrate_zone_four",
    "lower_limit_heartrate_zone_five", "max_speed", "peek_training_effect",
    "peek_training_effect_rating", "training_experience", "training_pressure",
    "training_status", "vitality",
})
# Routing candidates, NOT verified compatibility for the optional sleep report API.
KNOWN_REGIONS = ["ru", "cn", "de", "i2", "sg", "us"]
# 2000-01-01T00:00:00Z。time 字段缺失时旧代码 int(item.get("time", 0)) 会把
# 记录 id 塌缩成 ..._0、timestamp 塌缩到 1970；早于该时间的一律视为损坏记录。
MIN_VALID_TIMESTAMP = 946684800
AUTH_ERROR_MARKERS = (
    "authentication failed",
    "invalid credential",
    "invalid pass token",
    "invalid passtoken",
    "login required",
    "not logged in",
    "session expired",
    "unauthorized",
)
logger = logging.getLogger(__name__)


class MiFitnessAuthenticationError(RuntimeError):
    """The Xiaomi cloud session is no longer authenticated."""


def _is_authentication_error(code: Any, message: str) -> bool:
    normalized = message.casefold()
    return code in {401, 403, -6, -10001} or any(
        marker in normalized for marker in AUTH_ERROR_MARKERS
    )


def _read_login_payload(text: str) -> dict:
    if not text.startswith(LOGIN_PREFIX.decode()):
        raise MiFitnessAuthenticationError("unexpected Xiaomi login response")
    try:
        payload = json.loads(text[len(LOGIN_PREFIX) :])
    except ValueError:
        raise MiFitnessAuthenticationError("invalid Xiaomi login JSON response") from None
    if not isinstance(payload, dict):
        raise MiFitnessAuthenticationError("invalid Xiaomi login response shape")
    return payload


# The login response carries a redirect `location` chosen by the server. Only
# follow it to Xiaomi-owned HTTPS hosts (the flow ends on account.xiaomi.com);
# anything else would be an SSRF/credential-leak vector.
_LOGIN_REDIRECT_HOSTS = ("xiaomi.com", "mi.com")


def _is_allowed_login_redirect(url: str) -> bool:
    if not isinstance(url, str) or any(char.isspace() or ord(char) < 32 for char in url):
        return False
    try:
        parsed = urlparse(url)
        if (parsed.scheme != "https" or parsed.username is not None
                or parsed.password is not None or parsed.port not in (None, 443)):
            return False
        host = (parsed.hostname or "").lower()
    except ValueError:
        return False
    return host in _LOGIN_REDIRECT_HOSTS or host.endswith(
        tuple(f".{domain}" for domain in _LOGIN_REDIRECT_HOSTS)
    )


def _rc4_crypt(key: bytes, payload: bytes) -> bytes:
    s = list(range(256))
    j = 0
    key_len = len(key)
    for i in range(256):
        j = (j + s[i] + key[i % key_len]) % 256
        s[i], s[j] = s[j], s[i]
    i = 0
    j = 0

    def next_byte() -> int:
        nonlocal i, j
        i = (i + 1) % 256
        j = (j + s[i]) % 256
        s[i], s[j] = s[j], s[i]
        return s[(s[i] + s[j]) % 256]

    for _ in range(1024):
        next_byte()

    output = bytearray()
    for value in payload:
        output.append(value ^ next_byte())
    return bytes(output)


def _gen_nonce() -> bytes:
    raw = bytearray(os.urandom(8))
    raw.extend(struct.pack(">I", int(datetime.now().timestamp() // 60)))
    return bytes(raw)


def _gen_signed_nonce(ssecurity: bytes, nonce: bytes) -> bytes:
    return hashlib.sha256(ssecurity + nonce).digest()


def _gen_signature(method: str, path: str, values: dict[str, str], signed_nonce: bytes) -> str:
    base = method + "&" + path + "&data=" + values["data"]
    if "rc4_hash__" in values:
        base += "&rc4_hash__=" + values["rc4_hash__"]
    base += "&" + base64.b64encode(signed_nonce).decode()
    return base64.b64encode(hashlib.sha1(base.encode()).digest()).decode()


class MiFitnessCloudAdapter(DataAdapter):
    def __init__(
        self, user_id: str | None = None, pass_token: str | None = None, region: str = "cn"
    ):
        self.user_id = user_id
        self.pass_token = pass_token
        self.region = region
        self._cookies = ""
        self._ssecurity = b""
        self._client: httpx.AsyncClient | None = None
        self._connected = False
        self._available_types: list[str] = []
        self._connect_lock = asyncio.Lock()
        self.last_error: str | None = None
        self.last_health_check_at: datetime | None = None
        self.max_pages = 200
        self.request_retries = 3
        self.http_timeout = 20.0

    async def connect(self) -> bool:
        async with self._connect_lock:
            if not self.user_id or not self.pass_token:
                self.last_error = "Missing Mi Fitness credentials"
                self._connected = False
                return False
            await self._close_client()
            # 小米云是国内服务，永远直连：trust_env=False 让 httpx 忽略系统代理，
            # 避免 Windows 系统代理假死（代理进程退出但设置残留）时同步链路整体断连。
            self._client = httpx.AsyncClient(
                timeout=self.http_timeout, follow_redirects=False, trust_env=False
            )
            try:
                await self._login_with_token(self.user_id, self.pass_token)
                # Trust an explicitly configured region. Expensive cross-region discovery
                # made MCP startup exceed host initialization timeouts.
                if not self.region:
                    self.region = await self._discover_region("cn")
                self._available_types = await self._discover_data_types()
                self._connected = True
                self.last_error = None
                return True
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                logger.warning("Mi Fitness connection failed: %s", self.last_error)
                self._connected = False
                await self._close_client()
                return False

    async def health_check(self) -> bool:
        self.last_health_check_at = datetime.now(UTC)
        if not self.is_connected():
            return await self.connect()
        try:
            # A one-day query is small and verifies authentication and the data API.
            today = datetime.now(self._request_timezone()).date().isoformat()
            await self._fetch_key("steps", today, today)
            self.last_error = None
            return True
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            # Request handling already marks explicit HTTP authentication failures
            # disconnected. Keep a valid session on transient network/API failures.
            return False

    def is_connected(self) -> bool:
        return self._connected and self._client is not None

    def get_user_id(self) -> str | None:
        return self.user_id

    def get_available_data_types(self) -> list[str]:
        return self._available_types.copy()

    async def _close_client(self) -> None:
        if self._client:
            await self._client.aclose()
            self._client = None

    async def _login_with_token(self, user_id: str, pass_token: str) -> None:
        if not self._client:
            raise RuntimeError("client not initialized")

        response = await self._client.get(
            "https://account.xiaomi.com/pass/serviceLogin?_json=true&sid=miothealth",
            headers={"Cookie": f"userId={user_id}; passToken={pass_token}"},
        )
        response.raise_for_status()
        payload = _read_login_payload(response.text)
        required = ("passToken", "userId", "ssecurity", "location")
        missing = [key for key in required if not payload.get(key)]
        if missing:
            # Never include server-controlled descriptions or credential values in errors.
            raise MiFitnessAuthenticationError(
                "Xiaomi login response is missing required fields "
                f"({', '.join(missing)})"
            )
        if (
            not all(isinstance(payload[key], str) for key in ("passToken", "ssecurity"))
            or type(payload["userId"]) not in (str, int)
        ):
            raise MiFitnessAuthenticationError(
                "Xiaomi login response contains invalid authentication fields"
            )
        new_pass_token = payload["passToken"]
        new_user_id = str(payload["userId"])
        if any(char.isspace() or ord(char) < 32 or char == ";"
               for value in (new_pass_token, new_user_id) for char in value):
            raise MiFitnessAuthenticationError(
                "Xiaomi login response contains invalid authentication fields"
            )
        try:
            ssecurity = base64.b64decode(payload["ssecurity"], validate=True)
        except (ValueError, TypeError, binascii.Error):
            raise MiFitnessAuthenticationError(
                "Xiaomi login response contains invalid authentication fields"
            ) from None
        location = payload["location"]
        if not _is_allowed_login_redirect(location):
            raise MiFitnessAuthenticationError("Refusing untrusted login redirect location")
        # Validate the complete response before updating local state or keyring.
        # Preserve a valid rotated token even if the subsequent network request fails.
        rotated = new_pass_token != pass_token
        self.pass_token = new_pass_token
        self.user_id = new_user_id
        self._ssecurity = ssecurity

        if rotated:
            # 每次登录都会轮换 passToken，旧 token 很快失效；必须写回 keyring，
            # 否则下次启动仍拿旧 token 登录会直接失败。写失败只告警，不中断同步。
            try:
                save_mi_fitness_token(self.user_id, self.pass_token)
            except Exception:
                logger.warning("Failed to persist rotated passToken to keyring")

        try:
            redirect = await self._client.get(location)
            redirect.raise_for_status()
        except httpx.HTTPError:
            # HTTP exceptions may contain a credential-bearing redirect query string.
            raise MiFitnessAuthenticationError("Xiaomi login redirect request failed") from None
        cookie_parts = [value.split(";", 1)[0] for value in redirect.headers.get_list("set-cookie")]
        if not any(part.startswith("serviceToken=") and part != "serviceToken="
                   for part in cookie_parts):
            raise MiFitnessAuthenticationError("Xiaomi login response is missing serviceToken cookie")
        self._cookies = "; ".join(cookie_parts)

    async def _request(
        self, base_url: str, api_path: str, payload: dict, sign_path: str | None = None
    ) -> dict:
        """POST 一个 RC4 签名的云端请求并解密响应。

        sign_path 覆盖参与签名的路径：FDS 端点（/healthapp/service/...）
        按 @Secret(pathPrefix="healthapp/") 约定剥离前缀后签名。
        """
        if not self._client:
            raise RuntimeError("client not initialized")

        signature_path = sign_path or api_path
        last_error: Exception | None = None
        for attempt in range(self.request_retries):
            try:
                form = {"data": json.dumps(payload, separators=(",", ":"))}
                nonce = _gen_nonce()
                signed_nonce = _gen_signed_nonce(self._ssecurity, nonce)
                form["rc4_hash__"] = _gen_signature("POST", signature_path, form, signed_nonce)

                encrypted: dict[str, str] = {}
                for key, value in form.items():
                    encrypted[key] = base64.b64encode(
                        _rc4_crypt(signed_nonce, value.encode())
                    ).decode()

                encrypted["signature"] = _gen_signature(
                    "POST", signature_path, encrypted, signed_nonce
                )
                encrypted["_nonce"] = base64.b64encode(nonce).decode()

                response = await self._client.post(
                    base_url + api_path,
                    headers={
                        "Cookie": self._cookies,
                        "Content-Type": "application/x-www-form-urlencoded",
                    },
                    content=urlencode(encrypted),
                )
                response.raise_for_status()
                plaintext = _rc4_crypt(signed_nonce, base64.b64decode(response.text))
                body = json.loads(plaintext)
                if body.get("code") != 0:
                    message = str(body.get("message", "unknown mi fitness error"))
                    if _is_authentication_error(body.get("code"), message):
                        raise MiFitnessAuthenticationError(message)
                    raise RuntimeError(message)
                return body.get("result", {})
            except Exception as exc:
                last_error = exc
                retryable = isinstance(exc, (httpx.TimeoutException, httpx.NetworkError))
                authentication_error = isinstance(exc, MiFitnessAuthenticationError)
                if isinstance(exc, httpx.HTTPStatusError):
                    status = exc.response.status_code
                    authentication_error = status in (401, 403)
                    if not authentication_error:
                        retryable = status == 429 or status >= 500
                if authentication_error:
                    self._connected = False
                    if attempt < self.request_retries - 1 and self.user_id and self.pass_token:
                        try:
                            await self._login_with_token(self.user_id, self.pass_token)
                            self._connected = True
                            retryable = True
                        except Exception as login_exc:
                            self.last_error = f"Authentication refresh failed: {login_exc}"
                            retryable = False
                    else:
                        retryable = False
                if attempt == self.request_retries - 1 or not retryable:
                    break
                await asyncio.sleep(min(4.0, 0.5 * (2**attempt)) + random.random() * 0.1)
        if isinstance(last_error, MiFitnessAuthenticationError):
            raise last_error
        raise RuntimeError(f"Mi Fitness request failed: {last_error}") from last_error

    def _request_timezone(self, region: str | None = None) -> timezone:
        region_name = self.region if region is None else region
        if region_name in ("", "cn"):
            return timezone(timedelta(hours=8))
        return UTC

    def _date_range_to_timestamps(
        self, start_date: str, end_date: str, region: str | None = None
    ) -> tuple[int, int]:
        tz = self._request_timezone(region)
        start_dt = datetime.fromisoformat(start_date).replace(tzinfo=tz)
        end_dt = datetime.fromisoformat(end_date + "T23:59:59").replace(tzinfo=tz)
        return int(start_dt.timestamp()), int(end_dt.timestamp())

    async def _fetch_key(
        self, key: str, start_date: str, end_date: str, region: str | None = None
    ) -> list[dict]:
        region_name = region or self.region
        base_url = (
            "https://hlth.io.mi.com"
            if region_name in ("", "cn")
            else f"https://{region_name}.hlth.io.mi.com"
        )
        start_time, end_time = self._date_range_to_timestamps(start_date, end_date, region_name)
        next_key = None
        items: list[dict] = []

        seen_keys: set[str] = set()
        page = 0
        while True:
            page += 1
            if page > self.max_pages:
                raise RuntimeError("Mi Fitness pagination exceeded safety limit")
            payload = {
                "start_time": start_time,
                "end_time": end_time,
                "key": key,
            }
            if next_key:
                payload["next_key"] = next_key

            result = await self._request(base_url, "/app/v1/data/get_fitness_data_by_time", payload)
            items.extend(result.get("data_list", []))
            if not result.get("has_more") or not result.get("next_key"):
                break
            candidate = str(result.get("next_key"))
            if candidate in seen_keys:
                raise RuntimeError("Mi Fitness pagination cursor loop detected")
            seen_keys.add(candidate)
            next_key = candidate

        return items

    async def _fetch_daily_sleep_reports(self, start_date: str, end_date: str) -> list[dict]:
        """Read this account's daily reports, never the relatives API.

        Experimental contract/provenance: docs/issue-14-sleep-score-investigation.md.
        Reuse the existing authenticated/encrypted transport and region; no probes.
        """
        base_url = (
            "https://hlth.io.mi.com"
            if self.region in ("", "cn")
            else f"https://{self.region}.hlth.io.mi.com"
        )
        start_time, end_time = self._date_range_to_timestamps(start_date, end_date)
        records: list[dict] = []
        next_key = None
        seen_keys: set[str] = set()
        for _ in range(self.max_pages):
            payload = {
                "key": "sleep", "tag": "daily_report", "limit": 100,
                "start_time": start_time, "end_time": end_time,
            }
            if next_key is not None:
                payload["next_key"] = next_key
            result = await self._request(
                base_url, "/app/v1/data/get_aggregated_fitness_data_by_time", payload
            )
            if not isinstance(result, dict) or not isinstance(result.get("data_list"), list):
                raise ValueError("Invalid daily sleep report response")
            records.extend(result["data_list"])
            if not result.get("has_more"):
                return records
            candidate = result.get("next_key")
            if not isinstance(candidate, str) or not candidate or candidate in seen_keys:
                raise ValueError("Invalid daily sleep report pagination cursor")
            seen_keys.add(candidate)
            next_key = candidate
        raise RuntimeError("Daily sleep report pagination exceeded safety limit")

    @staticmethod
    def _sleep_score(payload: dict) -> int | None:
        # Xiaomi's report models can default missing scores to zero. Keep zero
        # unavailable, do not truncate fractional values or let a bad optional
        # score discard an otherwise valid sleep session.
        for name in ("score", "sleep_score"):
            value = payload.get(name)
            if isinstance(value, bool) or value is None:
                continue
            try:
                number = float(value)
                if number.is_integer() and 0 < number <= 100:
                    return int(number)
            except (ValueError, TypeError, OverflowError):
                pass
        return None

    @staticmethod
    def _sleep_source(value: Any) -> str | None:
        if value is None or str(value) in ("", "default"):
            return None
        return str(value)

    @staticmethod
    def _main_sleep_candidate(session: SleepSession) -> bool:
        return (
            not session.is_nap
            and 0 < session.duration_minutes <= 1440
            and 0 < (session.end_at - session.start_at).total_seconds() <= 86400
        )

    def _apply_daily_sleep_scores(
        self, sessions: list[tuple[SleepSession, str | None]], reports: list[dict]
    ) -> None:
        """Attach an upstream *daily* score to one unambiguous main session.

        Never distribute it across naps/devices. Segment boundaries, when
        present, are authoritative for matching; no date-only fallback on a
        mismatch. Conflicting report scores remain unavailable.
        """
        proposals: dict[int, set[int]] = defaultdict(set)
        for item in reports:
            try:
                if not isinstance(item, dict):
                    continue
                if item.get("key", "sleep") != "sleep" or item.get("tag", "daily_report") != "daily_report":
                    continue
                payload = self._parse_value(item)
                if not isinstance(payload, dict):
                    continue
                score = self._sleep_score(payload)
                if score is None:
                    continue
                default_offset = int(self._request_timezone().utcoffset(None).total_seconds())
                zone_offset = int(item.get("zone_offset", default_offset))
                report_day = self._timestamp_to_datetime(
                    self._check_timestamp(item.get("time")), zone_offset
                ).date()
                source = self._sleep_source(item.get("sid")) or self._sleep_source(payload.get("did"))
                candidates = [
                    index for index, (session, sid) in enumerate(sessions)
                    if self._main_sleep_candidate(session)
                    and session.end_at.date() == report_day
                    and (source is None or sid == source)
                ]
                segments = payload.get("segment_details", [])
                if not isinstance(segments, list):
                    continue
                if segments:
                    # A daily score represents the main (longest) segment,
                    # not whichever segment happens to be in this sync chunk.
                    boundaries = set()
                    for segment in segments:
                        start = self._check_timestamp(segment["bedtime"])
                        end = self._check_timestamp(segment["wake_up_time"])
                        if not 0 < end - start <= 86400:
                            raise ValueError("Invalid sleep report segment")
                        boundaries.add((start, end))
                    longest = max(end - start for start, end in boundaries)
                    main = [(start, end) for start, end in boundaries if end - start == longest]
                    if len(main) != 1:
                        continue
                    start, end = main[0]
                    candidates = [
                        index for index in candidates
                        if sessions[index][0].start_at.timestamp() == start
                        and sessions[index][0].end_at.timestamp() == end
                    ]
                elif candidates:
                    # Without boundaries, do not choose between devices. For
                    # one source, use a uniquely longest main sleep only.
                    if len({sessions[index][1] for index in candidates}) != 1:
                        continue
                    longest = max(sessions[index][0].duration_minutes for index in candidates)
                    candidates = [
                        index for index in candidates
                        if sessions[index][0].duration_minutes == longest
                    ]
                if len(candidates) == 1:
                    proposals[candidates[0]].add(score)
            except (ValueError, TypeError, KeyError, OverflowError, OSError):
                # No payload/identifiers in diagnostics, and one malformed
                # optional report must not discard other reports/sessions.
                continue
        for index, scores in proposals.items():
            session = sessions[index][0]
            if session.sleep_score is None and len(scores) == 1:
                session.sleep_score = next(iter(scores))
                session.sleep_score_source = "daily_report"

    async def _discover_region(self, preferred_region: str) -> str:
        candidates = [preferred_region] + [
            region for region in KNOWN_REGIONS if region != preferred_region
        ]
        for region in candidates:
            for key in ("weight", "steps", "heart_rate"):
                try:
                    result = await self._fetch_key(key, "2025-04-01", "2025-05-31", region=region)
                    if result:
                        return region
                except Exception:
                    continue
        return preferred_region

    async def _discover_data_types(self) -> list[str]:
        # 小米健康云没有可靠的能力发现接口。旧实现用固定历史区间探测，
        # 当该区间无数据时会导致自动同步静默跳过大部分指标。
        # 这里直接返回本适配器支持的全部数据类型；某类型无记录时同步 0 条即可，
        # 比漏掉近期数据更安全。
        return [
            "daily_activity",
            "heart_rate",
            "body_measurements",
            "sleep",
            "workouts",
            # 明细依赖 workouts 先行落库 FDS 元数据，故排在其后；
            # 已有明细的运动会被 SyncService 跳过，默认全量同步代价极小。
            "workout_detail",
            "spo2",
            "stress",
            "abnormal_heart_beat",
        ]

    def _record_datetime(self, item: dict) -> datetime:
        raw = item.get("time")
        try:
            timestamp = int(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"record has no valid time field: {raw!r}") from exc
        if timestamp < MIN_VALID_TIMESTAMP:
            raise ValueError(f"record time predates year 2000: {timestamp}")
        zone_offset = int(item.get("zone_offset", 0) or 0)
        tz = timezone(timedelta(seconds=zone_offset))
        return datetime.fromtimestamp(timestamp, tz=tz)

    def _try_record_datetime(self, item: dict) -> datetime | None:
        """Best-effort variant of _record_datetime for optional collected_at."""
        try:
            return self._record_datetime(item)
        except (ValueError, OverflowError, OSError):
            return None

    @staticmethod
    def _check_timestamp(value: Any) -> int:
        """Parse a payload timestamp and reject missing/pre-2000 values."""
        timestamp = int(value)
        if timestamp < MIN_VALID_TIMESTAMP:
            raise ValueError(f"timestamp predates year 2000: {timestamp}")
        return timestamp

    def _log_skipped(self, kind: str, count: int) -> None:
        if count:
            logger.warning(
                "%s: skipped %d malformed record(s) (missing/invalid time or payload)",
                kind,
                count,
            )

    def _parse_value(self, item: dict) -> dict[str, Any]:
        raw = item.get("value", "{}")
        if isinstance(raw, dict):
            return raw
        return json.loads(raw)

    def _timestamp_to_datetime(self, timestamp: Any, zone_offset: int = 0) -> datetime:
        tz = timezone(timedelta(seconds=int(zone_offset or 0)))
        return datetime.fromtimestamp(int(timestamp), tz=tz)

    async def _fetch_sport_records_by_time(
        self, start_date: str, end_date: str, region: str | None = None
    ) -> list[dict]:
        region_name = region or self.region
        base_url = (
            "https://hlth.io.mi.com"
            if region_name in ("", "cn")
            else f"https://{region_name}.hlth.io.mi.com"
        )
        start_time, end_time = self._date_range_to_timestamps(start_date, end_date, region_name)
        next_key = None
        items: list[dict] = []

        seen_keys: set[str] = set()
        page = 0
        while True:
            page += 1
            if page > self.max_pages:
                raise RuntimeError("Mi Fitness sport pagination exceeded safety limit")
            payload: dict[str, Any] = {
                "start_time": start_time,
                "end_time": end_time,
                "limit": 50,
            }
            if next_key:
                payload["next_key"] = next_key

            result = await self._request(
                base_url, "/app/v1/data/get_sport_records_by_time", payload
            )
            items.extend(result.get("sport_records", []))
            if not result.get("has_more") or not result.get("next_key"):
                break
            candidate = str(result.get("next_key"))
            if candidate in seen_keys:
                raise RuntimeError("Mi Fitness sport pagination cursor loop detected")
            seen_keys.add(candidate)
            next_key = candidate

        return items

    def _sleep_stage_name(self, state: Any) -> str:
        # Mi Fitness cloud `items[].state`: 2=deep, 3=light, 4=rem, 5=awake.
        # Community report #13 (2026-09-17) matched segment sums to top-level
        # sleep_deep/light/rem/awake_duration fields on four cn-region records.
        # Code 1 was not observed; its meaning remains unverified. It and other
        # unknown codes default to light; this fallback is not a verified stage.
        # The earlier table mislabeled deep, REM and awake (light was correct).
        mapping = {
            2: "deep",
            3: "light",
            4: "rem",
            5: "awake",
        }
        try:
            return mapping.get(int(state), "light")
        except Exception:
            return "light"

    def _optional_float(self, value: Any) -> float | None:
        if value is None:
            return None
        parsed = float(value)
        return None if parsed == 0 else parsed

    def _optional_int(self, value: Any) -> int | None:
        if value is None:
            return None
        parsed = int(float(value))
        return None if parsed == 0 else parsed

    def _strict_float(self, value: Any) -> float | None:
        """缺失/None 才返回 None；0 是合法测量值，保留。"""
        return None if value is None else float(value)

    def _strict_int(self, value: Any) -> int | None:
        """缺失/None 才返回 None；0 是合法测量值，保留。"""
        return None if value is None else int(float(value))

    async def iter_daily_activity(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> AsyncIterator[DailyActivity]:
        if not self.is_connected() or not start_date or not end_date:
            return
            yield

        records = await self._fetch_key("steps", start_date, end_date)
        # 2026-09-04 issue #11 修复：手机与手环/手表会对同一分钟各自上报步数切片，
        # 直接求和会双计（实测双设备日多出 +73~+208 步）。App 侧按时间线合并，
        # 这里按（日期, 分钟时间戳）取最大值去重，overlap 抑制量如实统计上报。
        per_minute: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
        skipped = 0
        overlap_suppressed_steps = 0
        for item in records:
            try:
                payload = self._parse_value(item)
                collected_at = self._record_datetime(item)
                steps = int(payload.get("steps", 0))
                distance_m = float(payload.get("distance", 0))
                calories = float(payload.get("calories", 0))
            except Exception as exc:
                skipped += 1
                logger.debug("Skipping malformed steps record: %s: %s", type(exc).__name__, exc)
                continue
            date_str = collected_at.strftime("%Y-%m-%d")
            # Xiaomi records from parallel devices can have different seconds within
            # one local minute. The payload is a minute slice, so use the local
            # minute rather than the full timestamp; otherwise those duplicates are
            # still summed (issue #12).
            minute_key = collected_at.strftime("%H:%M")
            candidate = {
                "steps": steps,
                "distance_m": distance_m,
                "calories": calories,
                "zone_name": item.get("zone_name"),
                "collected_at": collected_at,
            }
            existing = per_minute[date_str].get(minute_key)
            if existing is None:
                per_minute[date_str][minute_key] = candidate
            else:
                # Parallel records for one minute represent the same activity.
                # Retain one coherent source record, preferring the larger step
                # slice and then its distance/calorie values for deterministic ties.
                overlap_suppressed_steps += min(existing["steps"], steps)
                if (
                    candidate["steps"],
                    candidate["distance_m"],
                    candidate["calories"],
                ) > (
                    existing["steps"],
                    existing["distance_m"],
                    existing["calories"],
                ):
                    per_minute[date_str][minute_key] = candidate
        daily: dict[str, dict[str, Any]] = defaultdict(
            lambda: {
                "steps": 0,
                "distance_m": 0.0,
                "active_kcal": 0.0,
                "timezone": "UTC",
                "collected_at": None,
            }
        )
        for date_str, minutes in per_minute.items():
            for minute in minutes.values():
                daily[date_str]["steps"] += minute["steps"]
                daily[date_str]["distance_m"] += minute["distance_m"]
                daily[date_str]["active_kcal"] += minute["calories"]
                daily[date_str]["timezone"] = minute["zone_name"] or daily[date_str]["timezone"]
                if (
                    daily[date_str]["collected_at"] is None
                    or minute["collected_at"] > daily[date_str]["collected_at"]
                ):
                    daily[date_str]["collected_at"] = minute["collected_at"]
        if overlap_suppressed_steps:
            logger.info(
                "daily_activity: suppressed %d duplicate steps from parallel sources",
                overlap_suppressed_steps,
            )

        calorie_records = await self._fetch_key("calories", start_date, end_date)
        calorie_totals: dict[str, float] = defaultdict(float)
        for item in calorie_records:
            try:
                payload = self._parse_value(item)
                collected_at = self._record_datetime(item)
                calories = float(payload.get("calories", 0))
            except Exception as exc:
                skipped += 1
                logger.debug("Skipping malformed calories record: %s: %s", type(exc).__name__, exc)
                continue
            date_str = collected_at.strftime("%Y-%m-%d")
            calorie_totals[date_str] += calories
            daily[date_str]["timezone"] = item.get("zone_name") or daily[date_str]["timezone"]
            if (
                daily[date_str]["collected_at"] is None
                or collected_at > daily[date_str]["collected_at"]
            ):
                daily[date_str]["collected_at"] = collected_at

        for date_str, total in calorie_totals.items():
            daily[date_str]["active_kcal"] = total

        for date_str, values in sorted(daily.items()):
            try:
                activity = DailyActivity(
                    id=f"mi_fitness_activity_{date_str}",
                    provider="mi_fitness",
                    source_type="cloud_session",
                    user_id=self.user_id or "unknown",
                    timezone=str(values["timezone"]),
                    collected_at=values["collected_at"],
                    date=date_str,
                    steps=int(values["steps"]),
                    distance_m=float(values["distance_m"]),
                    active_kcal=float(values["active_kcal"]),
                )
            except Exception as exc:
                skipped += 1
                logger.debug(
                    "Skipping malformed daily_activity row: %s: %s", type(exc).__name__, exc
                )
                continue
            yield activity
        self._log_skipped("daily_activity", skipped)

    async def iter_sleep_sessions(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> AsyncIterator[SleepSession]:
        if not self.is_connected() or not start_date or not end_date:
            return
            yield

        records = await self._fetch_key("sleep", start_date, end_date)
        sessions: list[tuple[SleepSession, str | None]] = []
        skipped = 0
        for item in records:
            try:
                payload = self._parse_value(item)
                zone_offset = int(item.get("zone_offset", 0) or 0)
                sleep_start = (
                    payload.get("bedtime")
                    or payload.get("device_bedtime")
                    or payload.get("bed_timestamp")
                )
                sleep_end = (
                    payload.get("wake_up_time")
                    or payload.get("device_wake_up_time")
                    or payload.get("out_bed_timestamp")
                    or item.get("time")
                )
                if not sleep_start or not sleep_end:
                    continue
                sleep_start = self._check_timestamp(sleep_start)
                sleep_end = self._check_timestamp(sleep_end)

                start_at = self._timestamp_to_datetime(sleep_start, zone_offset)
                end_at = self._timestamp_to_datetime(sleep_end, zone_offset)
                duration_minutes = int(
                    payload.get("duration") or max(0, (sleep_end - sleep_start) // 60)
                )
                awake_minutes = int(
                    payload.get("awake_duration") or payload.get("sleep_awake_duration") or 0
                )
                asleep_minutes = max(0, duration_minutes - awake_minutes)

                stages: list[SleepStage] = []
                for segment in payload.get("items", []) or []:
                    try:
                        seg_start = int(segment.get("start_time", 0))
                        seg_end = int(segment.get("end_time", 0))
                        minutes = max(0, (seg_end - seg_start) // 60)
                        if minutes:
                            stages.append(
                                SleepStage(
                                    stage=self._sleep_stage_name(segment.get("state")),
                                    minutes=minutes,
                                    start_at=self._timestamp_to_datetime(seg_start, zone_offset),
                                    end_at=self._timestamp_to_datetime(seg_end, zone_offset),
                                )
                            )
                    except Exception:
                        continue

                sleep_id = f"{item.get('sid', self.user_id)}_{item.get('time') or sleep_end}"
                score = self._sleep_score(payload)
                session = SleepSession(
                    id=f"mi_fitness_sleep_{sleep_id}",
                    provider="mi_fitness",
                    source_type="cloud_session",
                    source_record_id=str(item.get("time", "")) or None,
                    user_id=self.user_id or "unknown",
                    timezone=item.get("zone_name") or "UTC",
                    # item 的 time 字段可能缺失；此时 collected_at 退化为睡眠结束时间。
                    collected_at=self._try_record_datetime(item) or end_at,
                    sleep_id=sleep_id,
                    start_at=start_at,
                    end_at=end_at,
                    duration_minutes=duration_minutes,
                    time_asleep_minutes=asleep_minutes,
                    time_awake_minutes=awake_minutes,
                    sleep_score=score,
                    sleep_score_source="sleep_record" if score is not None else None,
                    is_nap=str(payload.get("is_nap", False)).lower() in {"true", "1", "yes"},
                    stages=stages,
                )
            except Exception as exc:
                skipped += 1
                logger.debug("Skipping malformed sleep record: %s: %s", type(exc).__name__, exc)
                continue
            sessions.append((session, self._sleep_source(item.get("sid"))))
        self._log_skipped("sleep", skipped)

        missing = [
            session for session, _ in sessions
            if session.sleep_score is None and self._main_sleep_candidate(session)
        ]
        if missing:
            # Use wake dates (not request/start dates), with one day of padding
            # for account/report timezone differences and cross-midnight chunks.
            report_start = (min(s.end_at.date() for s in missing) - timedelta(days=1)).isoformat()
            report_end = (max(s.end_at.date() for s in missing) + timedelta(days=1)).isoformat()
            try:
                reports = await self._fetch_daily_sleep_reports(report_start, report_end)
                self._apply_daily_sleep_scores(sessions, reports)
            except Exception:
                # Cancellation (BaseException) still propagates. Report errors
                # are optional; never expose upstream messages or credentials.
                logger.warning("sleep: daily score lookup unavailable; retaining sleep sessions")
            unavailable = sum(session.sleep_score is None for session in missing)
            if unavailable:
                logger.warning(
                    "sleep: %d main session(s) have no unambiguous upstream score; "
                    "missing scores are not estimated", unavailable,
                )
        for session, _ in sessions:
            yield session

    async def iter_workouts(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> AsyncIterator[Workout]:
        if not self.is_connected() or not start_date or not end_date:
            return
            yield

        records = await self._fetch_sport_records_by_time(start_date, end_date)
        skipped = 0
        for item in records:
            try:
                payload = self._parse_value(item)
                zone_offset = int(item.get("zone_offset", 0) or 0)
                start_ts = payload.get("start_time") or item.get("time")
                end_ts = payload.get("end_time")
                duration_seconds = int(payload.get("duration", 0) or 0)
                if not end_ts and start_ts:
                    end_ts = int(start_ts) + duration_seconds
                if not start_ts or not end_ts:
                    continue
                start_ts = self._check_timestamp(start_ts)
                end_ts = self._check_timestamp(end_ts)

                start_at = self._timestamp_to_datetime(start_ts, zone_offset)
                end_at = self._timestamp_to_datetime(end_ts, zone_offset)
                duration_minutes = max(0, int(duration_seconds // 60))
                if duration_minutes == 0:
                    duration_minutes = max(0, (end_ts - start_ts) // 60)

                workout_id = (
                    f"{item.get('sid', self.user_id)}_{item.get('key', 'workout')}"
                    f"_{item.get('time') or start_ts}"
                )
                # Sport reports also use these shorter spellings for the same metrics.
                training_load = payload.get("training_load")
                if training_load is None:
                    training_load = payload.get("train_load")
                recovery_time = payload.get("recovery_time")
                if recovery_time is None:
                    recovery_time = payload.get("recover_time")
                workout = Workout(
                    id=f"mi_fitness_workout_{workout_id}",
                    provider="mi_fitness",
                    source_type="cloud_session",
                    source_record_id=str(item.get("time", "")) or None,
                    user_id=self.user_id or "unknown",
                    timezone=item.get("zone_name") or "UTC",
                    # item 的 time 字段可能缺失；此时 collected_at 退化为开始时间。
                    collected_at=self._try_record_datetime(item) or start_at,
                    workout_id=workout_id,
                    activity_type=str(
                        item.get("category")
                        or item.get("key")
                        or payload.get("sport_type")
                        or "workout"
                    ),
                    start_at=start_at,
                    end_at=end_at,
                    duration_minutes=duration_minutes,
                    distance_m=self._optional_float(payload.get("distance")),
                    calories_kcal=self._optional_float(
                        payload.get("calories") or payload.get("total_cal")
                    ),
                    avg_heart_rate_bpm=self._optional_int(payload.get("avg_hrm")),
                    max_heart_rate_bpm=self._optional_int(payload.get("max_hrm")),
                    avg_pace_sec_per_km=self._optional_float(payload.get("avg_pace")),
                    max_pace_sec_per_km=self._optional_float(payload.get("max_pace")),
                    total_steps=self._optional_int(
                        payload.get("steps") or payload.get("total_steps")
                    ),
                    # 运动报告补充汇总 + FDS 定位元数据（明细 blob 尚未拉取，
                    # 这些字段来自既有 get_sport_records_by_time 响应的 value）。
                    # 用严格解析：海拔 0 / 无氧训练效果 0 / version 0 都是合法值。
                    min_heart_rate_bpm=self._strict_int(payload.get("min_hrm")),
                    valid_duration_seconds=self._strict_int(payload.get("valid_duration")),
                    avg_cadence=self._strict_int(payload.get("avg_cadence")),
                    max_cadence=self._strict_int(payload.get("max_cadence")),
                    avg_stride=self._strict_int(payload.get("avg_stride")),
                    avg_speed_mps=self._strict_float(payload.get("avg_speed")),
                    min_pace_sec_per_km=self._strict_float(payload.get("min_pace")),
                    avg_height_m=self._strict_float(payload.get("avg_height")),
                    max_height_m=self._strict_float(payload.get("max_height")),
                    min_height_m=self._strict_float(payload.get("min_height")),
                    rise_height_m=self._strict_float(payload.get("rise_height")),
                    fall_height_m=self._strict_float(payload.get("fall_height")),
                    total_climbing_m=self._strict_float(payload.get("total_climbing")),
                    vo2max=self._strict_int(payload.get("vo2max")),
                    train_effect=self._strict_float(payload.get("train_effect")),
                    anaerobic_train_effect=self._strict_float(
                        payload.get("anaerobic_train_effect")
                    ),
                    training_load=self._strict_int(training_load),
                    recovery_time=self._strict_int(recovery_time),
                    avg_spo2_pct=self._strict_int(payload.get("avg_spo2")),
                    fds_sid=str(item["sid"]) if item.get("sid") is not None else None,
                    # FDS 数据 ID 必须用 proto_type（非 sport_type）与报告级 time；
                    # 见 docs/workout-detail-feasibility.md。
                    proto_type=self._strict_int(payload.get("proto_type")),
                    report_version=self._strict_int(payload.get("version")),
                    report_time=self._strict_int(
                        payload.get("time") or payload.get("timestamp")
                    ),
                    tz_in_15min=self._strict_int(
                        payload.get("timezone") or payload.get("time_zone")
                    ),
                    source_metrics={
                        key: value for key in WORKOUT_SOURCE_METRICS
                        if (value := payload.get(key)) is not None
                        and (type(value) is int or (type(value) is float and math.isfinite(value)))
                    } or None,
                )
            except Exception as exc:
                skipped += 1
                logger.debug("Skipping malformed workout record: %s: %s", type(exc).__name__, exc)
                continue
            yield workout
        self._log_skipped("workouts", skipped)

    async def fetch_workout_detail(
        self, workout: dict
    ) -> tuple[list[WorkoutSample], list[GpsPoint]]:
        """下载并解析单次运动的 FDS 明细：秒级样本（fileType=0）与 GPS 轨迹（fileType=2）。

        workout 为 workouts 表的一行（dict），需含 Phase 1 元数据：
        fds_sid / proto_type / report_version / report_time / tz_in_15min /
        workout_id / start_at。version<=0、proto_type 未支持或元数据缺失
        时返回空，不发起请求。
        """
        fds_sid = workout.get("fds_sid")
        proto_type = workout.get("proto_type")
        report_time = workout.get("report_time")
        tz_in_15min = workout.get("tz_in_15min")
        workout_id = workout.get("workout_id")
        if not (fds_sid and workout_id and proto_type is not None and report_time):
            return [], []
        if proto_type not in SUPPORTED_RECORD_PROTO_TYPES:
            logger.warning("Workout detail format is unsupported (proto_type=%s)", proto_type)
            return [], []
        if not workout.get("report_version"):
            # 上游行为：version<=0 的记录没有明细 blob，不发起请求。
            return [], []
        start_at = self._parse_workout_time(workout.get("start_at"))
        if start_at is None:
            return [], []

        # tz_in_15min 为 15 分钟步进偏移；FDS key 取低 8 位。
        tz_byte = int(tz_in_15min or 0) & 0xFF
        suffixes: dict[int, str] = {}
        items = []
        for file_type in (FDS_FILE_TYPE_SPORT_RECORD, FDS_FILE_TYPE_GPS_TRACK):
            suffix = build_fds_suffix(
                sid=str(fds_sid),
                timestamp=int(report_time),
                tz_in_15min=tz_byte,
                proto_type=int(proto_type),
                file_type=file_type,
            )
            suffixes[file_type] = suffix
            items.append({"timestamp": int(report_time), "suffix": suffix})

        result = await self._request(
            self._health_base_url(),
            "/healthapp/service/gen_download_url",
            {"did": str(fds_sid), "items": items},
            sign_path="/service/gen_download_url",
        )

        user_resolved = self.user_id or "unknown"
        base_fields = {
            "provider": "mi_fitness",
            "source_type": "cloud_session",
            "source_record_id": str(report_time),
            "user_id": user_resolved,
            # 明细样本统一存 UTC（_timestamp_to_datetime 默认偏移 0），
            # 与 workout 行的本地时区标记无关。
            "timezone": "UTC",
        }
        samples: list[WorkoutSample] = []
        gps_points: list[GpsPoint] = []
        sport_error: FdsParseError | None = None
        for file_type in (FDS_FILE_TYPE_SPORT_RECORD, FDS_FILE_TYPE_GPS_TRACK):
            entry = result.get(fds_server_key(suffixes[file_type], int(report_time)))
            if not isinstance(entry, dict) or not entry.get("url") or not entry.get("obj_key"):
                # 上游行为：obj_key 缺失即静默放弃该文件类型（如该运动无 GPS）。
                if file_type == FDS_FILE_TYPE_SPORT_RECORD:
                    logger.warning("Mi Fitness cloud did not return a sport detail file (proto_type=%s)", proto_type)
                continue
            try:
                decrypted = await self._download_fds_blob(entry["url"], entry["obj_key"])
                if file_type == FDS_FILE_TYPE_SPORT_RECORD:
                    for segment_start, records in parse_sport_record(
                        decrypted, int(proto_type), require_supported_version=True
                    ):
                        for index, record in enumerate(records):
                            epoch = segment_start + index
                            samples.append(
                                WorkoutSample(
                                    id=f"mi_fitness_sample_{user_resolved}_{workout_id}_{epoch - int(start_at.timestamp())}",
                                    **base_fields,
                                    workout_id=str(workout_id),
                                    offset_seconds=epoch - int(start_at.timestamp()),
                                    timestamp=self._timestamp_to_datetime(epoch),
                                    heart_rate_bpm=record.get(TYPE_HR) or None,
                                    source_channels=record,
                                    calories_kcal=(
                                        float(record[TYPE_CALORIES])
                                        if TYPE_CALORIES in record
                                        else None
                                    ),
                                    distance_m=(
                                        float(record[TYPE_DISTANCE])
                                        if TYPE_DISTANCE in record
                                        else None
                                    ),
                                    steps=None,
                                    cadence=record.get(TYPE_CADENCE),
                                    pace_sec_per_km=(
                                        float(record[TYPE_PACE])
                                        if TYPE_PACE in record
                                        else None
                                    ),
                                    # The scale of the cycling speed channel is unverified.
                                    speed_mps=(
                                        float(record[TYPE_SPEED])
                                        if TYPE_SPEED in record and proto_type != 23
                                        else None
                                    ),
                                    altitude_m=(
                                        float(record[TYPE_HEIGHT_VALUE])
                                        if TYPE_HEIGHT_VALUE in record
                                        else None
                                    ),
                                )
                            )
                    if not any(sample.heart_rate_bpm for sample in samples):
                        logger.warning("Sport detail file has no heart-rate samples (proto_type=%s)", proto_type)
                else:
                    for point in parse_gps_record(decrypted):
                        offset = point.timestamp - int(start_at.timestamp())
                        gps_points.append(
                            GpsPoint(
                                id=f"mi_fitness_gps_{user_resolved}_{workout_id}_{offset}",
                                **base_fields,
                                workout_id=str(workout_id),
                                offset_seconds=offset,
                                timestamp=self._timestamp_to_datetime(point.timestamp),
                                latitude=point.latitude,
                                longitude=point.longitude,
                                accuracy=point.accuracy,
                                speed_mps=point.speed_mps,
                                gps_source=point.gps_source,
                                altitude_m=point.altitude_m,
                                hdop=point.hdop,
                            )
                        )
            except FdsParseError as exc:
                logger.warning("FDS parse failed for %s: %s", workout_id, exc)
                if file_type == FDS_FILE_TYPE_GPS_TRACK:
                    raise
                sport_error = exc
        if sport_error is not None:
            if not gps_points:
                raise sport_error
            raise WorkoutSamplesUnavailableError(str(sport_error), gps_points) from sport_error
        return samples, gps_points

    def _health_base_url(self) -> str:
        return (
            "https://hlth.io.mi.com"
            if self.region in ("", "cn")
            else f"https://{self.region}.hlth.io.mi.com"
        )

    @staticmethod
    def _parse_workout_time(value: Any) -> datetime | None:
        if not value:
            return None
        try:
            if isinstance(value, datetime):
                return value
            parsed = datetime.fromisoformat(str(value))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        except ValueError:
            return None

    async def _download_fds_blob(self, url: str, obj_key: str) -> bytes:
        """下载预签名 blob（base64url 密文）并 AES 解密。"""
        if not self._client:
            raise RuntimeError("client not initialized")
        response = await self._client.get(url)
        response.raise_for_status()
        return decrypt_fds_blob(response.text, obj_key)

    async def iter_body_measurements(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> AsyncIterator[BodyMeasurement]:
        if not self.is_connected() or not start_date or not end_date:
            return
            yield

        records = await self._fetch_key("weight", start_date, end_date)
        skipped = 0
        for item in records:
            try:
                payload = self._parse_value(item)
                measured_at = self._record_datetime(item)
                # weight 缺失或为 0 的记录没有有效测量值, 直接跳过;
                # 否则 0 会触发 BodyMeasurement 的 gt=0 校验中断整个生成器。
                weight_kg = self._optional_float(payload.get("weight"))
                if weight_kg is None or not math.isfinite(weight_kg) or weight_kg <= 0:
                    continue
                try:
                    muscle_rate = self._optional_float(payload.get("muscle_rate"))
                except (TypeError, ValueError, OverflowError):
                    muscle_rate = None
                # Upstream muscle_rate is a percentage, not a mass in kilograms.
                muscle_mass_kg = (
                    weight_kg * (muscle_rate / 100.0)
                    if muscle_rate is not None and 0 < muscle_rate <= 100
                    else None
                )
                measurement = BodyMeasurement(
                    id=f"mi_fitness_weight_{int(item.get('time', 0))}",
                    provider="mi_fitness",
                    source_type="cloud_session",
                    user_id=self.user_id or "unknown",
                    timestamp=measured_at,
                    weight_kg=weight_kg,
                    # bmi=0 出现在"只称重"记录里, 与相邻字段一样按未测量处理,
                    # 否则 0 会触发 BodyMeasurement 的 gt=0 校验中断整个生成器。
                    bmi=self._optional_float(payload.get("bmi")),
                    body_fat_pct=self._optional_float(payload.get("body_fat_rate")),
                    muscle_mass_kg=muscle_mass_kg,
                    water_pct=self._optional_float(payload.get("moisture_rate")),
                    bone_mass_kg=self._optional_float(payload.get("bone_mass")),
                    visceral_fat_score=self._optional_int(payload.get("visceral_fat")),
                    basal_metabolism_kcal=self._optional_int(payload.get("basal_metabolism")),
                    metabolic_age=self._optional_int(payload.get("body_age")),
                )
            except Exception as exc:
                skipped += 1
                logger.debug("Skipping malformed weight record: %s: %s", type(exc).__name__, exc)
                continue
            yield measurement
        self._log_skipped("body_measurements", skipped)

    async def iter_heart_rate(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> AsyncIterator[HeartRateSample]:
        if not self.is_connected() or not start_date or not end_date:
            return
            yield

        records = await self._fetch_key("heart_rate", start_date, end_date)
        skipped = 0
        for item in records:
            try:
                payload = self._parse_value(item)
                timestamp = self._record_datetime(item)
                sample_type = "passive" if int(payload.get("type", 0)) == 0 else "active"
                sample = HeartRateSample(
                    id=f"mi_fitness_hr_{int(item.get('time', 0))}",
                    provider="mi_fitness",
                    source_type="cloud_session",
                    source_record_id=str(item.get("time", "")) or None,
                    user_id=self.user_id or "unknown",
                    timezone=item.get("zone_name") or "UTC",
                    collected_at=timestamp,
                    timestamp=timestamp,
                    bpm=int(payload.get("bpm", 0)),
                    sample_type=sample_type,
                )
            except Exception as exc:
                skipped += 1
                logger.debug(
                    "Skipping malformed heart_rate record: %s: %s", type(exc).__name__, exc
                )
                continue
            yield sample

        resting_records = await self._fetch_key("resting_heart_rate", start_date, end_date)
        for item in resting_records:
            try:
                payload = self._parse_value(item)
                timestamp_value = payload.get("date_time") or item.get("time")
                if timestamp_value is None:
                    raise ValueError("resting heart rate record has no timestamp")
                timestamp_value = self._check_timestamp(timestamp_value)
                timestamp = self._timestamp_to_datetime(
                    timestamp_value, int(item.get("zone_offset", 0) or 0)
                )
                sample = HeartRateSample(
                    id=f"mi_fitness_resting_hr_{timestamp_value}",
                    provider="mi_fitness",
                    source_type="cloud_session",
                    source_record_id=str(item.get("time", "")) or None,
                    user_id=self.user_id or "unknown",
                    timezone=item.get("zone_name") or "UTC",
                    collected_at=self._try_record_datetime(item) or timestamp,
                    timestamp=timestamp,
                    bpm=int(payload.get("bpm", 0)),
                    sample_type="resting",
                )
            except Exception as exc:
                skipped += 1
                logger.debug(
                    "Skipping malformed resting_heart_rate record: %s: %s",
                    type(exc).__name__,
                    exc,
                )
                continue
            yield sample
        self._log_skipped("heart_rate", skipped)

    def _stress_level(self, score: int) -> str:
        if score < 30:
            return "low"
        if score < 60:
            return "medium"
        return "high"

    async def iter_spo2(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> AsyncIterator[SpO2Sample]:
        if not self.is_connected() or not start_date or not end_date:
            return
            yield

        records = await self._fetch_key("spo2", start_date, end_date)
        skipped = 0
        for item in records:
            try:
                payload = self._parse_value(item)
                timestamp_value = payload.get("time") or item.get("time")
                spo2 = payload.get("spo2") or payload.get("value")
                if timestamp_value is None or spo2 is None:
                    continue
                timestamp_value = self._check_timestamp(timestamp_value)
                timestamp = self._timestamp_to_datetime(
                    timestamp_value, int(item.get("zone_offset", 0) or 0)
                )
                sample = SpO2Sample(
                    id=f"mi_fitness_spo2_{timestamp_value}",
                    provider="mi_fitness",
                    source_type="cloud_session",
                    source_record_id=str(item.get("time", "")) or None,
                    user_id=self.user_id or "unknown",
                    timezone=item.get("zone_name") or "UTC",
                    collected_at=self._try_record_datetime(item) or timestamp,
                    timestamp=timestamp,
                    spo2_pct=int(float(spo2)),
                )
            except Exception as exc:
                skipped += 1
                logger.debug("Skipping malformed spo2 record: %s: %s", type(exc).__name__, exc)
                continue
            yield sample
        self._log_skipped("spo2", skipped)

    async def iter_stress(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> AsyncIterator[StressSample]:
        if not self.is_connected() or not start_date or not end_date:
            return
            yield

        records = await self._fetch_key("stress", start_date, end_date)
        skipped = 0
        for item in records:
            try:
                payload = self._parse_value(item)
                timestamp_value = payload.get("time") or item.get("time")
                stress = payload.get("stress") or payload.get("score") or payload.get("value")
                if timestamp_value is None or stress is None:
                    continue
                timestamp_value = self._check_timestamp(timestamp_value)
                timestamp = self._timestamp_to_datetime(
                    timestamp_value, int(item.get("zone_offset", 0) or 0)
                )
                score = int(float(stress))
                sample = StressSample(
                    id=f"mi_fitness_stress_{timestamp_value}",
                    provider="mi_fitness",
                    source_type="cloud_session",
                    source_record_id=str(item.get("time", "")) or None,
                    user_id=self.user_id or "unknown",
                    timezone=item.get("zone_name") or "UTC",
                    collected_at=self._try_record_datetime(item) or timestamp,
                    timestamp=timestamp,
                    stress_score=score,
                    level=self._stress_level(score),
                )
            except Exception as exc:
                skipped += 1
                logger.debug("Skipping malformed stress record: %s: %s", type(exc).__name__, exc)
                continue
            yield sample
        self._log_skipped("stress", skipped)

    async def iter_abnormal_heart_beat(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> AsyncIterator[AbnormalHeartBeatEvent]:
        if not self.is_connected() or not start_date or not end_date:
            return
            yield

        records = await self._fetch_key("abnormal_heart_beat", start_date, end_date)
        skipped = 0
        for item in records:
            try:
                payload = self._parse_value(item)
                zone_offset = int(item.get("zone_offset", 0) or 0)
                start_ts = payload.get("start_time") or item.get("time")
                end_ts = payload.get("end_time") or start_ts
                if start_ts is None:
                    continue
                start_ts = self._check_timestamp(start_ts)
                end_ts = self._check_timestamp(end_ts)
                start_at = self._timestamp_to_datetime(start_ts, zone_offset)
                end_at = self._timestamp_to_datetime(end_ts, zone_offset)
                duration_seconds = max(0, end_ts - start_ts)
                event_id = f"{item.get('sid', self.user_id)}_{start_ts}"
                event = AbnormalHeartBeatEvent(
                    id=f"mi_fitness_abnormal_hr_{event_id}",
                    provider="mi_fitness",
                    source_type="cloud_session",
                    source_record_id=str(item.get("time", "")) or None,
                    user_id=self.user_id or "unknown",
                    timezone=item.get("zone_name") or "UTC",
                    collected_at=self._try_record_datetime(item) or start_at,
                    event_id=event_id,
                    start_at=start_at,
                    end_at=end_at,
                    duration_seconds=duration_seconds,
                )
            except Exception as exc:
                skipped += 1
                logger.debug(
                    "Skipping malformed abnormal_heart_beat record: %s: %s",
                    type(exc).__name__,
                    exc,
                )
                continue
            yield event
        self._log_skipped("abnormal_heart_beat", skipped)

    async def close(self) -> None:
        await self._close_client()
        self._connected = False
