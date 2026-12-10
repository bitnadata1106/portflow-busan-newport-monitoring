"""
PostgreSQL 연결 도우미.

.env에 있는 접속 정보로 psycopg 연결을 만든다. 비밀번호는 코드에 쓰지 않는다.
  - etl    : bronze·silver 적재용 (portflow_etl)
  - reader : gold 조회용 (portflow_reader)
"""
from __future__ import annotations

import os
from pathlib import Path

import psycopg
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

_ROLE_ENV = {
    "etl": ("PG_ETL_USER", "PG_ETL_PASSWORD"),
    "reader": ("PG_READER_USER", "PG_READER_PASSWORD"),
}


def connect(role: str = "etl", autocommit: bool = True) -> psycopg.Connection:
    """역할 이름(etl/reader)으로 DB에 연결한다.

    autocommit=True: 문장마다 바로 반영된다. 여러 문장을 묶어야 할 때는
    `with conn.transaction():` 블록을 써서 명시적으로 트랜잭션을 연다.
    """
    if role not in _ROLE_ENV:
        raise ValueError(f"알 수 없는 역할: {role} (가능: {', '.join(_ROLE_ENV)})")
    user_key, pw_key = _ROLE_ENV[role]

    required = ("PG_HOST", "PG_PORT", "PG_DB", user_key, pw_key)
    missing = [k for k in required if not os.environ.get(k)]
    if missing:
        raise RuntimeError(f".env에 값이 없습니다: {', '.join(missing)}")

    return psycopg.connect(
        host=os.environ["PG_HOST"],
        port=os.environ["PG_PORT"],
        dbname=os.environ["PG_DB"],
        user=os.environ[user_key],
        password=os.environ[pw_key],
        application_name=f"portflow_{role}",
        autocommit=autocommit,
    )
