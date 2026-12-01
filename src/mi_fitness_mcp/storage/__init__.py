"""SQLite storage layer for Mi Fitness MCP."""

import json
import os
import sqlite3
from contextlib import contextmanager, suppress
from datetime import datetime
from pathlib import Path
from typing import Any

from mi_fitness_mcp.models import (
    AbnormalHeartBeatEvent,
    BodyMeasurement,
    DailyActivity,
    GpsPoint,
    HeartRateSample,
    SleepSession,
    SpO2Sample,
    StressSample,
    Workout,
    WorkoutSample,
)


def _chmod_private(path: Path, mode: int) -> None:
    """Restrict permissions on POSIX (Windows relies on ACLs instead)."""
    if os.name == "nt":
        return
    # filesystems without chmod support (e.g. FAT) — best effort
    with suppress(OSError):
        os.chmod(path, mode)


class Database:
    """SQLite database manager."""

    def __init__(self, db_path: Path | str):
        """Initialize database.

        Args:
            db_path: Path to SQLite database file
        """
        self.db_path = Path(db_path)
        self._init_db()

    def _init_db(self) -> None:
        """Initialize database schema."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        _chmod_private(self.db_path.parent, 0o700)

        with self._get_connection() as conn:
            # 日常活动表
            conn.execute("""
                CREATE TABLE IF NOT EXISTS daily_activity (
                    id TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    source_record_id TEXT,
                    user_id TEXT NOT NULL,
                    device_id TEXT,
                    timezone TEXT DEFAULT 'UTC',
                    collected_at TIMESTAMP,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    date TEXT NOT NULL,
                    steps INTEGER NOT NULL DEFAULT 0,
                    distance_m REAL NOT NULL DEFAULT 0,
                    active_kcal REAL NOT NULL DEFAULT 0,
                    total_kcal REAL,
                    floors INTEGER,
                    active_minutes INTEGER,
                    UNIQUE(user_id, date, device_id)
                )
            """)

            # 睡眠记录表
            conn.execute("""
                CREATE TABLE IF NOT EXISTS sleep_sessions (
                    id TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    source_record_id TEXT,
                    user_id TEXT NOT NULL,
                    device_id TEXT,
                    timezone TEXT DEFAULT 'UTC',
                    collected_at TIMESTAMP,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    sleep_id TEXT NOT NULL,
                    start_at TIMESTAMP NOT NULL,
                    end_at TIMESTAMP NOT NULL,
                    duration_minutes INTEGER NOT NULL,
                    time_asleep_minutes INTEGER NOT NULL,
                    time_awake_minutes INTEGER NOT NULL,
                    sleep_score INTEGER,
                    is_nap BOOLEAN DEFAULT FALSE,
                    stages TEXT,  -- JSON array of sleep stages
                    sleep_score_source TEXT,
                    UNIQUE(user_id, sleep_id)
                )
            """)

            # Additive migration: old caches keep their scores with unknown
            # provenance until re-sync; never infer their original endpoint.
            sleep_columns = {row[1] for row in conn.execute("PRAGMA table_info(sleep_sessions)")}
            if "sleep_score_source" not in sleep_columns:
                conn.execute("ALTER TABLE sleep_sessions ADD COLUMN sleep_score_source TEXT")

            # 运动记录表
            conn.execute("""
                CREATE TABLE IF NOT EXISTS workouts (
                    id TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    source_record_id TEXT,
                    user_id TEXT NOT NULL,
                    device_id TEXT,
                    timezone TEXT DEFAULT 'UTC',
                    collected_at TIMESTAMP,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    workout_id TEXT NOT NULL,
                    activity_type TEXT NOT NULL,
                    start_at TIMESTAMP NOT NULL,
                    end_at TIMESTAMP NOT NULL,
                    duration_minutes INTEGER NOT NULL,
                    distance_m REAL,
                    calories_kcal REAL,
                    avg_heart_rate_bpm INTEGER,
                    max_heart_rate_bpm INTEGER,
                    avg_pace_sec_per_km REAL,
                    max_pace_sec_per_km REAL,
                    total_steps INTEGER,
                    min_heart_rate_bpm INTEGER,
                    valid_duration_seconds INTEGER,
                    avg_cadence INTEGER,
                    max_cadence INTEGER,
                    avg_stride INTEGER,
                    avg_speed_mps REAL,
                    min_pace_sec_per_km REAL,
                    avg_height_m REAL,
                    max_height_m REAL,
                    min_height_m REAL,
                    rise_height_m REAL,
                    fall_height_m REAL,
                    total_climbing_m REAL,
                    vo2max INTEGER,
                    train_effect REAL,
                    anaerobic_train_effect REAL,
                    training_load INTEGER,
                    recovery_time INTEGER,
                    avg_spo2_pct INTEGER,
                    fds_sid TEXT,
                    proto_type INTEGER,
                    report_version INTEGER,
                    report_time INTEGER,
                    tz_in_15min INTEGER,
                    source_metrics TEXT,
                    UNIQUE(user_id, workout_id)
                )
            """)

            # 运动明细汇总与 FDS 定位元数据（docs/workout-detail-feasibility.md
            # Phase 1）：老库增量补列，缺失值待下次同步 workouts 后填充。
            workout_columns = {row[1] for row in conn.execute("PRAGMA table_info(workouts)")}
            for column_name, column_ddl in (
                ("min_heart_rate_bpm", "INTEGER"),
                ("valid_duration_seconds", "INTEGER"),
                ("avg_cadence", "INTEGER"),
                ("max_cadence", "INTEGER"),
                ("avg_stride", "INTEGER"),
                ("avg_speed_mps", "REAL"),
                ("min_pace_sec_per_km", "REAL"),
                ("avg_height_m", "REAL"),
                ("max_height_m", "REAL"),
                ("min_height_m", "REAL"),
                ("rise_height_m", "REAL"),
                ("fall_height_m", "REAL"),
                ("total_climbing_m", "REAL"),
                ("vo2max", "INTEGER"),
                ("train_effect", "REAL"),
                ("anaerobic_train_effect", "REAL"),
                ("training_load", "INTEGER"),
                ("recovery_time", "INTEGER"),
                ("avg_spo2_pct", "INTEGER"),
                ("fds_sid", "TEXT"),
                ("proto_type", "INTEGER"),
                ("report_version", "INTEGER"),
                ("report_time", "INTEGER"),
                ("tz_in_15min", "INTEGER"),
                ("source_metrics", "TEXT"),
            ):
                if column_name not in workout_columns:
                    conn.execute(f"ALTER TABLE workouts ADD COLUMN {column_name} {column_ddl}")

            # 运动秒级样本表（FDS fileType=0，docs/workout-detail-feasibility.md Phase 2）
            conn.execute("""
                CREATE TABLE IF NOT EXISTS workout_detail_samples (
                    id TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    source_record_id TEXT,
                    user_id TEXT NOT NULL,
                    device_id TEXT,
                    timezone TEXT DEFAULT 'UTC',
                    collected_at TIMESTAMP,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    workout_id TEXT NOT NULL,
                    offset_seconds INTEGER NOT NULL,
                    timestamp TIMESTAMP NOT NULL,
                    heart_rate_bpm INTEGER,
                    calories_kcal REAL,
                    distance_m REAL,
                    steps INTEGER,
                    cadence INTEGER,
                    pace_sec_per_km REAL,
                    speed_mps REAL,
                    altitude_m REAL,
                    source_channels TEXT,
                    UNIQUE(user_id, workout_id, offset_seconds)
                )
            """)

            # proto 22（户外计步类）解析引入的通道：早期 Phase 2 建表
            # 没有这 4 列，增量补列。
            detail_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(workout_detail_samples)")
            }
            for column_name, column_ddl in (
                ("cadence", "INTEGER"),
                ("pace_sec_per_km", "REAL"),
                ("speed_mps", "REAL"),
                ("altitude_m", "REAL"),
                ("source_channels", "TEXT"),
            ):
                if column_name not in detail_columns:
                    conn.execute(
                        f"ALTER TABLE workout_detail_samples ADD COLUMN {column_name} {column_ddl}"
                    )

            # 运动 GPS 轨迹点表（FDS fileType=2）
            conn.execute("""
                CREATE TABLE IF NOT EXISTS workout_gps_points (
                    id TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    source_record_id TEXT,
                    user_id TEXT NOT NULL,
                    device_id TEXT,
                    timezone TEXT DEFAULT 'UTC',
                    collected_at TIMESTAMP,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    workout_id TEXT NOT NULL,
                    offset_seconds INTEGER NOT NULL,
                    timestamp TIMESTAMP NOT NULL,
                    latitude REAL NOT NULL,
                    longitude REAL NOT NULL,
                    accuracy REAL,
                    speed_mps REAL,
                    gps_source INTEGER,
                    altitude_m REAL,
                    hdop REAL,
                    UNIQUE(user_id, workout_id, offset_seconds)
                )
            """)

            # 身体测量表
            conn.execute("""
                CREATE TABLE IF NOT EXISTS body_measurements (
                    id TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    source_record_id TEXT,
                    user_id TEXT NOT NULL,
                    device_id TEXT,
                    timezone TEXT DEFAULT 'UTC',
                    collected_at TIMESTAMP,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    timestamp TIMESTAMP NOT NULL,
                    weight_kg REAL NOT NULL,
                    bmi REAL,
                    body_fat_pct REAL,
                    muscle_mass_kg REAL,
                    water_pct REAL,
                    bone_mass_kg REAL,
                    visceral_fat_score INTEGER,
                    basal_metabolism_kcal INTEGER,
                    metabolic_age INTEGER,
                    UNIQUE(user_id, timestamp, device_id)
                )
            """)

            conn.execute("""
                CREATE TABLE IF NOT EXISTS heart_rate_samples (
                    id TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    source_record_id TEXT,
                    user_id TEXT NOT NULL,
                    device_id TEXT,
                    timezone TEXT DEFAULT 'UTC',
                    collected_at TIMESTAMP,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    timestamp TIMESTAMP NOT NULL,
                    bpm INTEGER NOT NULL,
                    sample_type TEXT NOT NULL,
                    UNIQUE(user_id, timestamp, sample_type)
                )
            """)

            conn.execute("""
                CREATE TABLE IF NOT EXISTS spo2_samples (
                    id TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    source_record_id TEXT,
                    user_id TEXT NOT NULL,
                    device_id TEXT,
                    timezone TEXT DEFAULT 'UTC',
                    collected_at TIMESTAMP,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    timestamp TIMESTAMP NOT NULL,
                    spo2_pct INTEGER NOT NULL,
                    UNIQUE(user_id, timestamp)
                )
            """)

            conn.execute("""
                CREATE TABLE IF NOT EXISTS stress_samples (
                    id TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    source_record_id TEXT,
                    user_id TEXT NOT NULL,
                    device_id TEXT,
                    timezone TEXT DEFAULT 'UTC',
                    collected_at TIMESTAMP,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    timestamp TIMESTAMP NOT NULL,
                    stress_score INTEGER NOT NULL,
                    level TEXT NOT NULL,
                    UNIQUE(user_id, timestamp)
                )
            """)

            conn.execute("""
                CREATE TABLE IF NOT EXISTS abnormal_heart_beat_events (
                    id TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    source_record_id TEXT,
                    user_id TEXT NOT NULL,
                    device_id TEXT,
                    timezone TEXT DEFAULT 'UTC',
                    collected_at TIMESTAMP,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    event_id TEXT NOT NULL,
                    start_at TIMESTAMP NOT NULL,
                    end_at TIMESTAMP NOT NULL,
                    duration_seconds INTEGER NOT NULL,
                    UNIQUE(user_id, event_id)
                )
            """)

            # 同步状态表
            conn.execute("""
                CREATE TABLE IF NOT EXISTS sync_state (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    data_type TEXT NOT NULL UNIQUE,
                    last_sync_at TIMESTAMP,
                    last_record_timestamp TIMESTAMP,
                    records_count INTEGER DEFAULT 0
                )
            """)

            # 创建索引以提升查询性能
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_activity_user_date
                ON daily_activity(user_id, date)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_sleep_user_start
                ON sleep_sessions(user_id, start_at)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_workouts_user_start
                ON workouts(user_id, start_at)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_measurements_user_ts
                ON body_measurements(user_id, timestamp)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_heart_rate_user_ts
                ON heart_rate_samples(user_id, timestamp)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_spo2_user_ts
                ON spo2_samples(user_id, timestamp)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_stress_user_ts
                ON stress_samples(user_id, timestamp)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_abnormal_hr_user_start
                ON abnormal_heart_beat_events(user_id, start_at)
            """)

            conn.commit()

        # The database holds sensitive health data: owner-only on POSIX.
        _chmod_private(self.db_path, 0o600)

    @contextmanager
    def _get_connection(self):
        """Get database connection with row factory."""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def insert_daily_activity(self, activity: DailyActivity) -> bool:
        """Insert or update daily activity record.

        Returns:
            True if record was inserted, False if updated
        """
        with self._get_connection() as conn:
            existed = (
                conn.execute(
                    "SELECT 1 FROM daily_activity WHERE id = ?",
                    (activity.id,),
                ).fetchone()
                is not None
            )
            conn.execute(
                """
                INSERT INTO daily_activity (
                    id, provider, source_type, source_record_id, user_id, device_id,
                    timezone, collected_at, date, steps, distance_m, active_kcal,
                    total_kcal, floors, active_minutes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    timezone = excluded.timezone,
                    collected_at = excluded.collected_at,
                    steps = excluded.steps,
                    distance_m = excluded.distance_m,
                    active_kcal = excluded.active_kcal,
                    total_kcal = excluded.total_kcal,
                    floors = excluded.floors,
                    active_minutes = excluded.active_minutes,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    activity.id,
                    activity.provider,
                    activity.source_type,
                    activity.source_record_id,
                    activity.user_id,
                    activity.device_id,
                    activity.timezone,
                    activity.collected_at.isoformat() if activity.collected_at else None,
                    activity.date,
                    activity.steps,
                    activity.distance_m,
                    activity.active_kcal,
                    activity.total_kcal,
                    activity.floors,
                    activity.active_minutes,
                ),
            )
            conn.commit()
            return not existed

    def insert_sleep_session(self, sleep: SleepSession) -> bool:
        """Insert or update sleep session record."""
        with self._get_connection() as conn:
            existed = (
                conn.execute(
                    "SELECT 1 FROM sleep_sessions WHERE user_id = ? AND sleep_id = ?",
                    (sleep.user_id, sleep.sleep_id),
                ).fetchone()
                is not None
            )
            conn.execute(
                """
                INSERT INTO sleep_sessions (
                    id, provider, source_type, source_record_id, user_id, device_id,
                    timezone, collected_at, sleep_id, start_at, end_at, duration_minutes,
                    time_asleep_minutes, time_awake_minutes, sleep_score, is_nap, stages, sleep_score_source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, sleep_id) DO UPDATE SET
                    start_at = excluded.start_at,
                    end_at = excluded.end_at,
                    duration_minutes = excluded.duration_minutes,
                    time_asleep_minutes = excluded.time_asleep_minutes,
                    time_awake_minutes = excluded.time_awake_minutes,
                    sleep_score = CASE
                        WHEN excluded.sleep_score IS NOT NULL THEN excluded.sleep_score
                        WHEN sleep_sessions.start_at = excluded.start_at
                         AND sleep_sessions.end_at = excluded.end_at
                         AND sleep_sessions.is_nap = excluded.is_nap
                        THEN sleep_sessions.sleep_score ELSE NULL END,
                    sleep_score_source = CASE
                        WHEN excluded.sleep_score IS NOT NULL THEN excluded.sleep_score_source
                        WHEN sleep_sessions.start_at = excluded.start_at
                         AND sleep_sessions.end_at = excluded.end_at
                         AND sleep_sessions.is_nap = excluded.is_nap
                        THEN sleep_sessions.sleep_score_source ELSE NULL END,
                    is_nap = excluded.is_nap,
                    stages = excluded.stages,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    sleep.id,
                    sleep.provider,
                    sleep.source_type,
                    sleep.source_record_id,
                    sleep.user_id,
                    sleep.device_id,
                    sleep.timezone,
                    sleep.collected_at.isoformat() if sleep.collected_at else None,
                    sleep.sleep_id,
                    sleep.start_at.isoformat(),
                    sleep.end_at.isoformat(),
                    sleep.duration_minutes,
                    sleep.time_asleep_minutes,
                    sleep.time_awake_minutes,
                    sleep.sleep_score,
                    sleep.is_nap,
                    json.dumps([s.model_dump(mode="json", exclude_none=True) for s in sleep.stages]),
                    sleep.sleep_score_source,
                ),
            )
            conn.commit()
            return not existed

    def insert_workout(self, workout: Workout) -> bool:
        """Insert or update workout record."""
        with self._get_connection() as conn:
            existed = (
                conn.execute(
                    "SELECT 1 FROM workouts WHERE user_id = ? AND workout_id = ?",
                    (workout.user_id, workout.workout_id),
                ).fetchone()
                is not None
            )
            conn.execute(
                """
                INSERT INTO workouts (
                    id, provider, source_type, source_record_id, user_id, device_id,
                    timezone, collected_at, workout_id, activity_type, start_at, end_at,
                    duration_minutes, distance_m, calories_kcal, avg_heart_rate_bpm,
                    max_heart_rate_bpm, avg_pace_sec_per_km, max_pace_sec_per_km, total_steps,
                    min_heart_rate_bpm, valid_duration_seconds, avg_cadence, max_cadence,
                    avg_stride, avg_speed_mps, min_pace_sec_per_km, avg_height_m,
                    max_height_m, min_height_m, rise_height_m, fall_height_m,
                    total_climbing_m, vo2max, train_effect, anaerobic_train_effect,
                    training_load, recovery_time, avg_spo2_pct, fds_sid, proto_type,
                    report_version, report_time, tz_in_15min, source_metrics
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                          ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                          ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, workout_id) DO UPDATE SET
                    activity_type = excluded.activity_type,
                    end_at = excluded.end_at,
                    duration_minutes = excluded.duration_minutes,
                    distance_m = excluded.distance_m,
                    calories_kcal = excluded.calories_kcal,
                    avg_heart_rate_bpm = excluded.avg_heart_rate_bpm,
                    max_heart_rate_bpm = excluded.max_heart_rate_bpm,
                    avg_pace_sec_per_km = excluded.avg_pace_sec_per_km,
                    max_pace_sec_per_km = excluded.max_pace_sec_per_km,
                    total_steps = excluded.total_steps,
                    min_heart_rate_bpm = excluded.min_heart_rate_bpm,
                    valid_duration_seconds = excluded.valid_duration_seconds,
                    avg_cadence = excluded.avg_cadence,
                    max_cadence = excluded.max_cadence,
                    avg_stride = excluded.avg_stride,
                    avg_speed_mps = excluded.avg_speed_mps,
                    min_pace_sec_per_km = excluded.min_pace_sec_per_km,
                    avg_height_m = excluded.avg_height_m,
                    max_height_m = excluded.max_height_m,
                    min_height_m = excluded.min_height_m,
                    rise_height_m = excluded.rise_height_m,
                    fall_height_m = excluded.fall_height_m,
                    total_climbing_m = excluded.total_climbing_m,
                    vo2max = excluded.vo2max,
                    train_effect = excluded.train_effect,
                    anaerobic_train_effect = excluded.anaerobic_train_effect,
                    training_load = excluded.training_load,
                    recovery_time = excluded.recovery_time,
                    avg_spo2_pct = excluded.avg_spo2_pct,
                    fds_sid = excluded.fds_sid,
                    proto_type = excluded.proto_type,
                    report_version = excluded.report_version,
                    report_time = excluded.report_time,
                    tz_in_15min = excluded.tz_in_15min,
                    source_metrics = excluded.source_metrics,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    workout.id,
                    workout.provider,
                    workout.source_type,
                    workout.source_record_id,
                    workout.user_id,
                    workout.device_id,
                    workout.timezone,
                    workout.collected_at.isoformat() if workout.collected_at else None,
                    workout.workout_id,
                    workout.activity_type,
                    workout.start_at.isoformat(),
                    workout.end_at.isoformat(),
                    workout.duration_minutes,
                    workout.distance_m,
                    workout.calories_kcal,
                    workout.avg_heart_rate_bpm,
                    workout.max_heart_rate_bpm,
                    workout.avg_pace_sec_per_km,
                    workout.max_pace_sec_per_km,
                    workout.total_steps,
                    workout.min_heart_rate_bpm,
                    workout.valid_duration_seconds,
                    workout.avg_cadence,
                    workout.max_cadence,
                    workout.avg_stride,
                    workout.avg_speed_mps,
                    workout.min_pace_sec_per_km,
                    workout.avg_height_m,
                    workout.max_height_m,
                    workout.min_height_m,
                    workout.rise_height_m,
                    workout.fall_height_m,
                    workout.total_climbing_m,
                    workout.vo2max,
                    workout.train_effect,
                    workout.anaerobic_train_effect,
                    workout.training_load,
                    workout.recovery_time,
                    workout.avg_spo2_pct,
                    workout.fds_sid,
                    workout.proto_type,
                    workout.report_version,
                    workout.report_time,
                    workout.tz_in_15min,
                    json.dumps(workout.source_metrics, sort_keys=True) if workout.source_metrics else None,
                ),
            )
            conn.commit()
            return not existed

    @staticmethod
    def _workout_child_base(record: WorkoutSample | GpsPoint) -> tuple:
        return (
            record.id,
            record.provider,
            record.source_type,
            record.source_record_id,
            record.user_id,
            record.device_id,
            record.timezone,
            record.collected_at.isoformat() if record.collected_at else None,
            record.workout_id,
            record.offset_seconds,
            record.timestamp.isoformat(),
        )

    def query_workout_detail_samples(self, user_id: str, workout_id: str) -> list[dict[str, Any]]:
        """All per-second detail samples of one workout, ordered by offset."""
        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM workout_detail_samples
                WHERE user_id = ? AND workout_id = ?
                ORDER BY offset_seconds
                """,
                (user_id, workout_id),
            ).fetchall()
            return [dict(row) for row in rows]

    def workout_detail_counts(self, user_id: str, workout_id: str) -> tuple[int, int]:
        """该运动已有的明细行数：(samples, gps_points)。用于增量跳过。"""
        with self._get_connection() as conn:
            samples = conn.execute(
                "SELECT COUNT(*) FROM workout_detail_samples WHERE user_id = ? AND workout_id = ?",
                (user_id, workout_id),
            ).fetchone()[0]
            gps = conn.execute(
                "SELECT COUNT(*) FROM workout_gps_points WHERE user_id = ? AND workout_id = ?",
                (user_id, workout_id),
            ).fetchone()[0]
        return samples, gps

    def has_workout_detail_heart_rate(self, user_id: str, workout_id: str) -> bool:
        with self._get_connection() as conn:
            return conn.execute(
                """
                SELECT 1 FROM workout_detail_samples
                WHERE user_id = ? AND workout_id = ? AND heart_rate_bpm > 0
                LIMIT 1
                """,
                (user_id, workout_id),
            ).fetchone() is not None

    def insert_workout_detail_samples(self, records: list[WorkoutSample]) -> tuple[int, int]:
        """Batch-upsert per-second samples of one workout. Returns (added, updated)."""
        if not records:
            return 0, 0
        count_sql = (
            "SELECT COUNT(*) FROM workout_detail_samples WHERE user_id = ? AND workout_id = ?"
        )
        with self._get_connection() as conn:
            before = conn.execute(
                count_sql, (records[0].user_id, records[0].workout_id)
            ).fetchone()[0]
            conn.executemany(
                """
                INSERT INTO workout_detail_samples (
                    id, provider, source_type, source_record_id, user_id, device_id,
                    timezone, collected_at, workout_id, offset_seconds, timestamp,
                    heart_rate_bpm, calories_kcal, distance_m, steps,
                    cadence, pace_sec_per_km, speed_mps, altitude_m, source_channels
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, workout_id, offset_seconds) DO UPDATE SET
                    timestamp = excluded.timestamp,
                    heart_rate_bpm = excluded.heart_rate_bpm,
                    calories_kcal = excluded.calories_kcal,
                    distance_m = excluded.distance_m,
                    steps = excluded.steps,
                    cadence = excluded.cadence,
                    pace_sec_per_km = excluded.pace_sec_per_km,
                    speed_mps = excluded.speed_mps,
                    altitude_m = excluded.altitude_m,
                    source_channels = excluded.source_channels,
                    updated_at = CURRENT_TIMESTAMP
                """,
                [
                    self._workout_child_base(record)
                    + (
                        record.heart_rate_bpm,
                        record.calories_kcal,
                        record.distance_m,
                        record.steps,
                        record.cadence,
                        record.pace_sec_per_km,
                        record.speed_mps,
                        record.altitude_m,
                        json.dumps(record.source_channels, sort_keys=True) if record.source_channels else None,
                    )
                    for record in records
                ],
            )
            conn.commit()
            after = conn.execute(count_sql, (records[0].user_id, records[0].workout_id)).fetchone()[
                0
            ]
        added = max(0, after - before)
        return added, max(0, len(records) - added)

    def insert_workout_gps_points(self, records: list[GpsPoint]) -> tuple[int, int]:
        """Batch-upsert GPS track points of one workout. Returns (added, updated)."""
        if not records:
            return 0, 0
        count_sql = "SELECT COUNT(*) FROM workout_gps_points WHERE user_id = ? AND workout_id = ?"
        with self._get_connection() as conn:
            before = conn.execute(
                count_sql, (records[0].user_id, records[0].workout_id)
            ).fetchone()[0]
            conn.executemany(
                """
                INSERT INTO workout_gps_points (
                    id, provider, source_type, source_record_id, user_id, device_id,
                    timezone, collected_at, workout_id, offset_seconds, timestamp,
                    latitude, longitude, accuracy, speed_mps, gps_source, altitude_m, hdop
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, workout_id, offset_seconds) DO UPDATE SET
                    timestamp = excluded.timestamp,
                    latitude = excluded.latitude,
                    longitude = excluded.longitude,
                    accuracy = excluded.accuracy,
                    speed_mps = excluded.speed_mps,
                    gps_source = excluded.gps_source,
                    altitude_m = excluded.altitude_m,
                    hdop = excluded.hdop,
                    updated_at = CURRENT_TIMESTAMP
                """,
                [
                    self._workout_child_base(record)
                    + (
                        record.latitude,
                        record.longitude,
                        record.accuracy,
                        record.speed_mps,
                        record.gps_source,
                        record.altitude_m,
                        record.hdop,
                    )
                    for record in records
                ],
            )
            conn.commit()
            after = conn.execute(count_sql, (records[0].user_id, records[0].workout_id)).fetchone()[
                0
            ]
        added = max(0, after - before)
        return added, max(0, len(records) - added)

    def insert_body_measurement(self, measurement: BodyMeasurement) -> bool:
        """Insert or update body measurement record."""
        with self._get_connection() as conn:
            existed = (
                conn.execute(
                    "SELECT 1 FROM body_measurements WHERE id = ?",
                    (measurement.id,),
                ).fetchone()
                is not None
            )
            conn.execute(
                """
                INSERT INTO body_measurements (
                    id, provider, source_type, source_record_id, user_id, device_id,
                    timezone, collected_at, timestamp, weight_kg, bmi, body_fat_pct,
                    muscle_mass_kg, water_pct, bone_mass_kg, visceral_fat_score,
                    basal_metabolism_kcal, metabolic_age
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    weight_kg = excluded.weight_kg,
                    bmi = excluded.bmi,
                    body_fat_pct = excluded.body_fat_pct,
                    muscle_mass_kg = excluded.muscle_mass_kg,
                    water_pct = excluded.water_pct,
                    bone_mass_kg = excluded.bone_mass_kg,
                    visceral_fat_score = excluded.visceral_fat_score,
                    basal_metabolism_kcal = excluded.basal_metabolism_kcal,
                    metabolic_age = excluded.metabolic_age,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    measurement.id,
                    measurement.provider,
                    measurement.source_type,
                    measurement.source_record_id,
                    measurement.user_id,
                    measurement.device_id,
                    measurement.timezone,
                    measurement.collected_at.isoformat() if measurement.collected_at else None,
                    measurement.timestamp.isoformat(),
                    measurement.weight_kg,
                    measurement.bmi,
                    measurement.body_fat_pct,
                    measurement.muscle_mass_kg,
                    measurement.water_pct,
                    measurement.bone_mass_kg,
                    measurement.visceral_fat_score,
                    measurement.basal_metabolism_kcal,
                    measurement.metabolic_age,
                ),
            )
            conn.commit()
            return not existed

    def insert_heart_rate_sample(self, sample: HeartRateSample) -> bool:
        with self._get_connection() as conn:
            existed = (
                conn.execute(
                    "SELECT 1 FROM heart_rate_samples WHERE id = ?",
                    (sample.id,),
                ).fetchone()
                is not None
            )
            conn.execute(
                """
                INSERT INTO heart_rate_samples (
                    id, provider, source_type, source_record_id, user_id, device_id,
                    timezone, collected_at, timestamp, bpm, sample_type
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    timezone = excluded.timezone,
                    collected_at = excluded.collected_at,
                    timestamp = excluded.timestamp,
                    bpm = excluded.bpm,
                    sample_type = excluded.sample_type,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    sample.id,
                    sample.provider,
                    sample.source_type,
                    sample.source_record_id,
                    sample.user_id,
                    sample.device_id,
                    sample.timezone,
                    sample.collected_at.isoformat() if sample.collected_at else None,
                    sample.timestamp.isoformat(),
                    sample.bpm,
                    sample.sample_type,
                ),
            )
            conn.commit()
            return not existed

    def insert_heart_rate_samples(self, samples: list[HeartRateSample]) -> int:
        """Bulk insert or update heart rate samples in a single transaction.

        Returns:
            Number of samples written
        """
        rows = [
            (
                sample.id,
                sample.provider,
                sample.source_type,
                sample.source_record_id,
                sample.user_id,
                sample.device_id,
                sample.timezone,
                sample.collected_at.isoformat() if sample.collected_at else None,
                sample.timestamp.isoformat(),
                sample.bpm,
                sample.sample_type,
            )
            for sample in samples
        ]
        with self._get_connection() as conn:
            conn.executemany(
                """
                INSERT INTO heart_rate_samples (
                    id, provider, source_type, source_record_id, user_id, device_id,
                    timezone, collected_at, timestamp, bpm, sample_type
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    timezone = excluded.timezone,
                    collected_at = excluded.collected_at,
                    timestamp = excluded.timestamp,
                    bpm = excluded.bpm,
                    sample_type = excluded.sample_type,
                    updated_at = CURRENT_TIMESTAMP
                """,
                rows,
            )
            conn.commit()
            return len(rows)

    def insert_spo2_sample(self, sample: SpO2Sample) -> bool:
        with self._get_connection() as conn:
            existed = (
                conn.execute(
                    "SELECT 1 FROM spo2_samples WHERE id = ?",
                    (sample.id,),
                ).fetchone()
                is not None
            )
            conn.execute(
                """
                INSERT INTO spo2_samples (
                    id, provider, source_type, source_record_id, user_id, device_id,
                    timezone, collected_at, timestamp, spo2_pct
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    timezone = excluded.timezone,
                    collected_at = excluded.collected_at,
                    timestamp = excluded.timestamp,
                    spo2_pct = excluded.spo2_pct,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    sample.id,
                    sample.provider,
                    sample.source_type,
                    sample.source_record_id,
                    sample.user_id,
                    sample.device_id,
                    sample.timezone,
                    sample.collected_at.isoformat() if sample.collected_at else None,
                    sample.timestamp.isoformat(),
                    sample.spo2_pct,
                ),
            )
            conn.commit()
            return not existed

    def insert_stress_sample(self, sample: StressSample) -> bool:
        with self._get_connection() as conn:
            existed = (
                conn.execute(
                    "SELECT 1 FROM stress_samples WHERE id = ?",
                    (sample.id,),
                ).fetchone()
                is not None
            )
            conn.execute(
                """
                INSERT INTO stress_samples (
                    id, provider, source_type, source_record_id, user_id, device_id,
                    timezone, collected_at, timestamp, stress_score, level
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    timezone = excluded.timezone,
                    collected_at = excluded.collected_at,
                    timestamp = excluded.timestamp,
                    stress_score = excluded.stress_score,
                    level = excluded.level,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    sample.id,
                    sample.provider,
                    sample.source_type,
                    sample.source_record_id,
                    sample.user_id,
                    sample.device_id,
                    sample.timezone,
                    sample.collected_at.isoformat() if sample.collected_at else None,
                    sample.timestamp.isoformat(),
                    sample.stress_score,
                    sample.level,
                ),
            )
            conn.commit()
            return not existed

    def insert_abnormal_heart_beat_event(self, event: AbnormalHeartBeatEvent) -> bool:
        with self._get_connection() as conn:
            existed = (
                conn.execute(
                    "SELECT 1 FROM abnormal_heart_beat_events WHERE user_id = ? AND event_id = ?",
                    (event.user_id, event.event_id),
                ).fetchone()
                is not None
            )
            conn.execute(
                """
                INSERT INTO abnormal_heart_beat_events (
                    id, provider, source_type, source_record_id, user_id, device_id,
                    timezone, collected_at, event_id, start_at, end_at, duration_seconds
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, event_id) DO UPDATE SET
                    timezone = excluded.timezone,
                    collected_at = excluded.collected_at,
                    start_at = excluded.start_at,
                    end_at = excluded.end_at,
                    duration_seconds = excluded.duration_seconds,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    event.id,
                    event.provider,
                    event.source_type,
                    event.source_record_id,
                    event.user_id,
                    event.device_id,
                    event.timezone,
                    event.collected_at.isoformat() if event.collected_at else None,
                    event.event_id,
                    event.start_at.isoformat(),
                    event.end_at.isoformat(),
                    event.duration_seconds,
                ),
            )
            conn.commit()
            return not existed

    def update_sync_state(self, data_type: str, last_record_ts: datetime | None = None) -> None:
        """Update sync state for a data type."""
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO sync_state (data_type, last_sync_at, last_record_timestamp)
                VALUES (?, CURRENT_TIMESTAMP, ?)
                ON CONFLICT(data_type) DO UPDATE SET
                    last_sync_at = CURRENT_TIMESTAMP,
                    last_record_timestamp = excluded.last_record_timestamp
                """,
                (data_type, last_record_ts.isoformat() if last_record_ts else None),
            )
            conn.commit()

    def get_sync_state(self, data_type: str) -> dict[str, Any] | None:
        """Get sync state for a data type."""
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM sync_state WHERE data_type = ?",
                (data_type,),
            ).fetchone()
            return dict(row) if row else None

    def query_daily_activity(
        self,
        user_id: str,
        start_date: str,
        end_date: str,
    ) -> list[dict[str, Any]]:
        """Query daily activity records."""
        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM daily_activity
                WHERE user_id = ? AND date >= ? AND date <= ?
                ORDER BY date
                """,
                (user_id, start_date, end_date),
            ).fetchall()
            return [dict(row) for row in rows]

    def query_sleep_sessions(
        self,
        user_id: str,
        start_date: str,
        end_date: str,
    ) -> list[dict[str, Any]]:
        """Query sleep session records."""
        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM sleep_sessions
                WHERE user_id = ?
                AND substr(start_at, 1, 10) >= ? AND substr(start_at, 1, 10) <= ?
                ORDER BY start_at
                """,
                (user_id, start_date, end_date),
            ).fetchall()
            return [dict(row) for row in rows]

    def query_sleep_sessions_by_end_date(
        self,
        user_id: str,
        start_date: str,
        end_date: str,
    ) -> list[dict[str, Any]]:
        """Query sleep sessions by the local date on which they ended."""
        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM sleep_sessions
                WHERE user_id = ?
                AND substr(end_at, 1, 10) >= ? AND substr(end_at, 1, 10) <= ?
                ORDER BY end_at, start_at
                """,
                (user_id, start_date, end_date),
            ).fetchall()
            return [dict(row) for row in rows]

    def query_workouts(
        self,
        user_id: str,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> list[dict[str, Any]]:
        """Query workout records; dates optional (None = open-ended)."""
        clauses = ["user_id = ?"]
        params: list[str] = [user_id]
        if start_date:
            clauses.append("substr(start_at, 1, 10) >= ?")
            params.append(start_date)
        if end_date:
            clauses.append("substr(start_at, 1, 10) <= ?")
            params.append(end_date)
        with self._get_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM workouts
                WHERE {" AND ".join(clauses)}
                ORDER BY start_at
                """,
                params,
            ).fetchall()
            return [dict(row) for row in rows]

    def get_workout(self, user_id: str, workout_id: str) -> dict[str, Any] | None:
        """Get a single workout by its provider workout_id."""
        with self._get_connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM workouts
                WHERE user_id = ? AND workout_id = ?
                """,
                (user_id, workout_id),
            ).fetchone()
            return dict(row) if row else None

    def query_heart_rate_samples_range(
        self,
        user_id: str,
        start_at: str,
        end_at: str,
        sample_type: str | None = None,
    ) -> list[dict[str, Any]]:
        """Query heart rate samples inside an exact timestamp window (ISO strings)."""
        sql = """
            SELECT * FROM heart_rate_samples
            WHERE user_id = ? AND timestamp >= ? AND timestamp <= ?
        """
        params: list[Any] = [user_id, start_at, end_at]
        if sample_type:
            sql += " AND sample_type = ?"
            params.append(sample_type)
        sql += " ORDER BY timestamp"
        with self._get_connection() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [dict(row) for row in rows]

    def query_heart_rate_buckets(
        self,
        user_id: str,
        start_at: str,
        end_at: str,
        bucket_seconds: int,
        sample_type: str | None = None,
    ) -> list[dict[str, Any]]:
        """Aggregate heart rate samples into fixed time buckets in SQLite.

        Returns one row per bucket with avg/min/max bpm and the raw sample count,
        so callers do not need to load the full-resolution series.
        """
        sql = """
            SELECT
                datetime(
                    unixepoch(?) + CAST((unixepoch(timestamp) - unixepoch(?)) / ? AS INTEGER) * ?,
                    'unixepoch'
                ) AS bucket_start,
                AVG(bpm) AS avg_bpm,
                MIN(bpm) AS min_bpm,
                MAX(bpm) AS max_bpm,
                COUNT(*) AS sample_count
            FROM heart_rate_samples
            WHERE user_id = ? AND timestamp >= ? AND timestamp <= ?
        """
        params: list[Any] = [
            start_at,
            start_at,
            bucket_seconds,
            bucket_seconds,
            user_id,
            start_at,
            end_at,
        ]
        if sample_type:
            sql += " AND sample_type = ?"
            params.append(sample_type)
        sql += " GROUP BY bucket_start ORDER BY bucket_start"
        with self._get_connection() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [dict(row) for row in rows]

    def query_body_measurements(
        self,
        user_id: str,
        start_date: str,
        end_date: str,
    ) -> list[dict[str, Any]]:
        """Query body measurement records."""
        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM body_measurements
                WHERE user_id = ?
                AND substr(timestamp, 1, 10) >= ? AND substr(timestamp, 1, 10) <= ?
                ORDER BY timestamp
                """,
                (user_id, start_date, end_date),
            ).fetchall()
            return [dict(row) for row in rows]

    def query_heart_rate_samples(
        self,
        user_id: str,
        start_date: str,
        end_date: str,
        sample_type: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        sql = """
            SELECT * FROM heart_rate_samples
            WHERE user_id = ?
            AND substr(timestamp, 1, 10) >= ? AND substr(timestamp, 1, 10) <= ?
        """
        params: list[Any] = [user_id, start_date, end_date]
        if sample_type:
            sql += " AND sample_type = ?"
            params.append(sample_type)
        sql += " ORDER BY timestamp, id"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        elif offset:
            sql += " LIMIT -1 OFFSET ?"
            params.append(offset)
        with self._get_connection() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [dict(row) for row in rows]

    def query_spo2_samples(
        self,
        user_id: str,
        start_date: str,
        end_date: str,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        sql = """
            SELECT * FROM spo2_samples
            WHERE user_id = ?
            AND substr(timestamp, 1, 10) >= ? AND substr(timestamp, 1, 10) <= ?
            ORDER BY timestamp, id
        """
        params: list[Any] = [user_id, start_date, end_date]
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        elif offset:
            sql += " LIMIT -1 OFFSET ?"
            params.append(offset)
        with self._get_connection() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [dict(row) for row in rows]

    def query_stress_samples(
        self,
        user_id: str,
        start_date: str,
        end_date: str,
        level: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        sql = """
            SELECT * FROM stress_samples
            WHERE user_id = ?
            AND substr(timestamp, 1, 10) >= ? AND substr(timestamp, 1, 10) <= ?
        """
        params: list[Any] = [user_id, start_date, end_date]
        if level:
            sql += " AND level = ?"
            params.append(level)
        sql += " ORDER BY timestamp, id"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        elif offset:
            sql += " LIMIT -1 OFFSET ?"
            params.append(offset)
        with self._get_connection() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [dict(row) for row in rows]

    def query_abnormal_heart_beat_events(
        self,
        user_id: str,
        start_date: str,
        end_date: str,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        sql = """
            SELECT * FROM abnormal_heart_beat_events
            WHERE user_id = ?
            AND substr(start_at, 1, 10) >= ? AND substr(start_at, 1, 10) <= ?
            ORDER BY start_at, id
        """
        params: list[Any] = [user_id, start_date, end_date]
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        elif offset:
            sql += " LIMIT -1 OFFSET ?"
            params.append(offset)
        with self._get_connection() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [dict(row) for row in rows]

    def get_data_coverage(self, user_id: str) -> list[dict[str, Any]]:
        """Get data coverage statistics."""
        with self._get_connection() as conn:
            results = []

            # 日常活动覆盖范围
            row = conn.execute(
                """
                SELECT
                    MIN(date) as first_date,
                    MAX(date) as last_date,
                    COUNT(DISTINCT date) as days_with_data
                FROM daily_activity
                WHERE user_id = ?
                """,
                (user_id,),
            ).fetchone()
            if row and row["first_date"]:
                results.append(
                    {
                        "data_type": "daily_activity",
                        **dict(row),
                    }
                )

            # 睡眠覆盖范围
            row = conn.execute(
                """
                SELECT
                    MIN(substr(start_at, 1, 10)) as first_date,
                    MAX(substr(start_at, 1, 10)) as last_date,
                    COUNT(DISTINCT substr(start_at, 1, 10)) as days_with_data
                FROM sleep_sessions
                WHERE user_id = ?
                """,
                (user_id,),
            ).fetchone()
            if row and row["first_date"]:
                results.append(
                    {
                        "data_type": "sleep",
                        **dict(row),
                    }
                )

            # 运动记录覆盖范围
            row = conn.execute(
                """
                SELECT
                    MIN(substr(start_at, 1, 10)) as first_date,
                    MAX(substr(start_at, 1, 10)) as last_date,
                    COUNT(DISTINCT substr(start_at, 1, 10)) as days_with_data
                FROM workouts
                WHERE user_id = ?
                """,
                (user_id,),
            ).fetchone()
            if row and row["first_date"]:
                results.append(
                    {
                        "data_type": "workouts",
                        **dict(row),
                    }
                )

            # 身体测量覆盖范围
            row = conn.execute(
                """
                SELECT
                    MIN(substr(timestamp, 1, 10)) as first_date,
                    MAX(substr(timestamp, 1, 10)) as last_date,
                    COUNT(DISTINCT substr(timestamp, 1, 10)) as days_with_data
                FROM body_measurements
                WHERE user_id = ?
                """,
                (user_id,),
            ).fetchone()
            if row and row["first_date"]:
                results.append(
                    {
                        "data_type": "body_measurements",
                        **dict(row),
                    }
                )

            row = conn.execute(
                """
                SELECT
                    MIN(substr(timestamp, 1, 10)) as first_date,
                    MAX(substr(timestamp, 1, 10)) as last_date,
                    COUNT(DISTINCT substr(timestamp, 1, 10)) as days_with_data
                FROM heart_rate_samples
                WHERE user_id = ?
                """,
                (user_id,),
            ).fetchone()
            if row and row["first_date"]:
                results.append(
                    {
                        "data_type": "heart_rate",
                        **dict(row),
                    }
                )

            for data_type, table_name, date_expr in [
                ("spo2", "spo2_samples", "timestamp"),
                ("stress", "stress_samples", "timestamp"),
                ("abnormal_heart_beat", "abnormal_heart_beat_events", "start_at"),
                ("workout_detail", "workout_detail_samples", "timestamp"),
                ("workout_gps", "workout_gps_points", "timestamp"),
            ]:
                row = conn.execute(
                    f"""
                    SELECT
                        MIN(date({date_expr})) as first_date,
                        MAX(date({date_expr})) as last_date,
                        COUNT(DISTINCT date({date_expr})) as days_with_data
                    FROM {table_name}
                    WHERE user_id = ?
                    """,
                    (user_id,),
                ).fetchone()
                if row and row["first_date"]:
                    results.append({"data_type": data_type, **dict(row)})

            return results
