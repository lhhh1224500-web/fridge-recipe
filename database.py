"""
DB 연결 설정.
지금은 SQLite로 시작. 나중에 사용자가 늘면 이 파일만 고쳐서
PostgreSQL 등으로 바꿀 수 있음 (SQLAlchemy를 쓰는 이유).
"""
import os
from dotenv import load_dotenv
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import sessionmaker, declarative_base

load_dotenv()

# DATABASE_URL 환경 변수가 있으면 그 DB(PostgreSQL 등)를, 없으면 SQLite 파일을 씀
# - 내 PC: .env에 안 넣으면 지금처럼 data/app.db
# - 배포 서버(Render 등): 설정 화면에서 DATABASE_URL을 넣으면 PostgreSQL
SQLALCHEMY_DATABASE_URL = os.getenv("DATABASE_URL") or "sqlite:///./data/app.db"
for prefix in ("postgres://", "postgresql://"):
    if SQLALCHEMY_DATABASE_URL.startswith(prefix):
        # Render 등이 주는 'postgres://...' 주소를 psycopg(PostgreSQL 연결 패키지)로 연결하게 바꿈
        SQLALCHEMY_DATABASE_URL = "postgresql+psycopg://" + SQLALCHEMY_DATABASE_URL[len(prefix):]

IS_SQLITE = SQLALCHEMY_DATABASE_URL.startswith("sqlite")
if IS_SQLITE:
    os.makedirs("data", exist_ok=True)  # SQLite 파일은 data/ 폴더 안에 생성됨

engine = create_engine(
    SQLALCHEMY_DATABASE_URL,
    # SQLite + FastAPI 조합에 필요 (다른 DB에는 넣으면 안 됨)
    connect_args={"check_same_thread": False} if IS_SQLITE else {},
    pool_pre_ping=True,  # 오래 쉬었다가 다시 쓸 때 끊긴 연결을 자동으로 다시 맺음
)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()


def get_db():
    """
    각 요청마다 DB 세션을 열고, 끝나면 자동으로 닫아주는 FastAPI 의존성 함수.
    라우터에서 `db: Session = Depends(get_db)` 형태로 사용.
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def add_missing_columns() -> set[str]:
    """
    create_all()은 '없는 표'만 만들고, 이미 있는 표에 새 칸은 추가하지 않음.
    그래서 나중에 추가한 칸은 여기서 직접 넣어줌. (기존 app.db를 지우지 않아도 됨)
    반환: 이번에 새로 추가한 칸 이름들 (예: {"ingredients.is_staple"})
    """
    false_default = "0" if IS_SQLITE else "false"  # SQLite는 0/1, PostgreSQL은 false/true
    new_columns = {
        # 표 이름: [(칸 이름, SQL 타입), ...]
        "users": [
            ("must_change_password", "BOOLEAN NOT NULL DEFAULT " + false_default),
            ("session_version", "INTEGER NOT NULL DEFAULT 0"),
        ],
        "ingredients": [
            ("category", "VARCHAR(30)"),
            ("is_staple", "BOOLEAN NOT NULL DEFAULT " + false_default),
        ],
        "pantry_items": [
            ("added_on", "DATE"),
            ("expires_on", "DATE"),
            ("user_id", "INTEGER"),
        ],
        "recipes": [
            ("source_url", "VARCHAR(500)"),
            ("source_links_json", "TEXT"),
            ("summary", "VARCHAR(200)"),
            ("created_by", "INTEGER"),
        ],
    }
    added = set()
    inspector = inspect(engine)  # SQLite, PostgreSQL 모두에서 표의 칸 목록을 읽을 수 있음
    with engine.begin() as conn:
        for table, columns in new_columns.items():
            if not inspector.has_table(table):
                continue
            existing = {col["name"] for col in inspector.get_columns(table)}
            for name, sql_type in columns:
                if name not in existing:
                    conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {sql_type}")
                    added.add(f"{table}.{name}")
    return added
