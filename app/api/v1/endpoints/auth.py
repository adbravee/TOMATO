"""Auth: register, login, JWT issue."""
from fastapi import APIRouter, Depends, HTTPException, status
from sqlmodel import Session, select

from app.api.deps import DbSession
from app.core.config import get_settings
from app.core.security import create_access_token, decode_token, get_current_user, hash_password, verify_password
from app.models.rider import Rider
from app.models.user import User
from app.schemas.auth import TokenOut, UserLogin, UserRegister

router = APIRouter()


@router.post("/auth/register", response_model=TokenOut, status_code=status.HTTP_201_CREATED)
def register(payload: UserRegister, db: DbSession):
    existing = db.exec(select(User).where(User.email == payload.email)).first()
    if existing:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="email already registered")
    user = User(
        email=payload.email,
        password_hash=hash_password(payload.password),
        role=payload.role,
    )
    db.add(user)
    db.flush()
    # Rider gets a profile row so /riders/:id endpoints can resolve by id
    if payload.role == "rider":
        db.add(Rider(id=user.id, user_id=user.id, capacity=2))
    db.commit()
    db.refresh(user)
    token = create_access_token(str(user.id), user.role)
    return TokenOut(access_token=token, role=user.role)


@router.post("/auth/login", response_model=TokenOut)
def login(payload: UserLogin, db: DbSession):
    user = db.exec(select(User).where(User.email == payload.email)).first()
    if not user or not verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid credentials")
    token = create_access_token(str(user.id), user.role)
    return TokenOut(access_token=token, role=user.role)


@router.get("/auth/me")
def me(user=Depends(get_current_user)):
    return user
