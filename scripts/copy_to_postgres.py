"""
내 PC의 SQLite DB(data/app.db)에 있는 레시피/재료를 PostgreSQL(Neon 등)로 한 번에 옮기는 스크립트.
배포 서버가 처음부터 빈 DB로 시작하지 않게, Render에 DATABASE_URL을 넣기 '전에' 한 번 실행.

실행 (프로젝트 맨 위 폴더에서):
    python scripts/copy_to_postgres.py "postgresql://...neon.tech/neondb?sslmode=require"

옵션:
    --with-users  : 회원/냉장고 데이터까지 옮김 (기본은 레시피와 재료만)
    --reset       : 옮길 곳(PostgreSQL)의 표를 모두 지우고 새로 만든 뒤 옮김 (되돌릴 수 없음!)
"""
import os
import sys

# scripts 폴더 안에서 실행해도 프로젝트 파일(models, database)과 data/app.db를 찾도록
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(PROJECT_ROOT)
sys.path.insert(0, PROJECT_ROOT)

from sqlalchemy import create_engine, inspect, select, func, text  # noqa: E402

from database import Base  # noqa: E402
import models  # noqa: E402,F401  (표 정의를 불러오기 위해 필요)

SOURCE_URL = "sqlite:///./data/app.db"

# 레시피와 재료 (모두가 같이 쓰는 데이터)
SHARED_TABLES = ["ingredients", "ingredient_aliases", "recipes", "recipe_ingredients"]
# 회원과 개인 데이터 (--with-users 일 때만)
USER_TABLES = ["users", "user_staples", "user_avoids", "pantry_items"]


def to_psycopg_url(url: str) -> str:
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = {a for a in sys.argv[1:] if a.startswith("--")}
    if not args:
        print('사용법: python scripts/copy_to_postgres.py "postgresql://..." [--with-users] [--reset]')
        return
    target_url = to_psycopg_url(args[0])
    if not target_url.startswith("postgresql"):
        print("옮길 곳 주소는 postgresql:// 로 시작해야 해요.")
        return

    source = create_engine(SOURCE_URL)
    target = create_engine(target_url)

    # 로그인 기능(users 표)을 넣은 뒤라면, 회원/냉장고까지 옮기지 않을 때 '누구의 레시피인지' 정보는 비움
    table_names = SHARED_TABLES + (USER_TABLES if "--with-users" in flags else [])
    tables = [Base.metadata.tables[name] for name in table_names]

    if "--reset" in flags:
        answer = input("PostgreSQL의 표를 모두 지우고 새로 만들어요. 계속할까요? (yes 입력): ")
        if answer.strip().lower() != "yes":
            print("취소했어요.")
            return
        Base.metadata.drop_all(target)

    Base.metadata.create_all(target)  # 표가 없으면 만듦

    # 이미 데이터가 있으면 멈춤 (두 번 실행해서 겹치지 않게)
    with target.connect() as conn:
        count = conn.execute(select(func.count()).select_from(Base.metadata.tables["recipes"])).scalar()
    if count:
        print(f"PostgreSQL에 이미 레시피가 {count}개 있어요. 처음부터 다시 옮기려면 --reset 을 붙여 주세요.")
        return

    source_columns = {name: {c["name"] for c in inspect(source).get_columns(name)}
                      for name in table_names if inspect(source).has_table(name)}

    with source.connect() as src, target.begin() as dst:
        for table in tables:
            if table.name not in source_columns:
                print(f"- {table.name}: 내 PC DB에 없는 표라서 건너뜀")
                continue
            # 내 PC DB에 있는 칸만 읽음 (예전 DB라 새 칸이 없을 수 있음)
            cols = [c for c in table.columns if c.name in source_columns[table.name]]
            rows = [dict(r) for r in src.execute(select(*cols)).mappings()]
            if table.name == "recipes" and "--with-users" not in flags:
                for r in rows:
                    r["created_by"] = None  # 회원을 옮기지 않으면 찾아온 사람 정보는 비움
            if rows:
                dst.execute(table.insert(), rows)
            print(f"- {table.name}: {len(rows)}줄 옮김")

        # PostgreSQL의 번호 자동 증가 값을 맞춤 (안 하면 다음에 새로 넣을 때 번호가 겹침)
        for table in tables:
            dst.execute(text(
                f"SELECT setval(pg_get_serial_sequence('{table.name}', 'id'), "
                f"COALESCE((SELECT MAX(id) FROM {table.name}), 0) + 1, false)"
            ))

    print("\n완료! 이제 Render의 Environment에 DATABASE_URL을 넣으면 이 DB를 써요.")


if __name__ == "__main__":
    main()
