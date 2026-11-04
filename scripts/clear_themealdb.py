import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database import SessionLocal
import models

db = SessionLocal()
recipes = db.query(models.Recipe).filter(models.Recipe.source == "TheMealDB").all()
for r in recipes:
    db.delete(r)  # 재료 연결은 cascade로 같이 삭제됨
db.commit()
print(f"{len(recipes)}개 삭제됨")
db.close()