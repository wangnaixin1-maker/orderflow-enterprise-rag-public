from sqlalchemy import select, Select
from sqlalchemy.orm import Session
from app.database import engine
from app.models import User
from app.security import verify_password


def authenticate_user(
    session: Session,
    username: str,
    password: str,
) -> User:
    db_user=Select(User).where(User.username==username)
    db_result=session.scalar(db_user)
    if db_result is None:
        raise ValueError("用户名或密码错误")
    db_hash=verify_password(password, db_result.hashed_password)
    if db_hash == False:
        raise ValueError("用户名或密码错误")
    return db_result

if __name__ == "__main__":
    with Session(engine) as session:
        user = authenticate_user(session, "staff0031", "OrderFlow-demo-2026")
        print(user.id, user.username, user.role)
        try:
            authenticate_user(session,"staff0031","wrong-password")
        except ValueError as e:
            print("用户名或密码错误")
        try:
            authenticate_user(session,"not_exist_2026","OrderFlow-demo-2026")
        except ValueError as e:
            print(e)
