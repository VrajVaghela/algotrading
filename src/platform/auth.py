"""JWT auth helpers."""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from functools import wraps
from typing import Any, Callable, Optional

import jwt
from flask import g, jsonify, request
from sqlalchemy.orm import Session
from werkzeug.security import check_password_hash, generate_password_hash

from .db import User

JWT_SECRET = os.environ.get("JWT_SECRET", "algotrading-dev-secret-change-me")
JWT_ALG = "HS256"
TOKEN_HOURS = int(os.environ.get("JWT_HOURS", "72"))


def hash_password(password: str) -> str:
    return generate_password_hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    return check_password_hash(password_hash, password)


def create_token(user: User) -> str:
    payload = {
        "sub": user.id,
        "email": user.email,
        "exp": datetime.utcnow() + timedelta(hours=TOKEN_HOURS),
        "iat": datetime.utcnow(),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALG)


def decode_token(token: str) -> dict:
    return jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALG])


def register_user(db: Session, email: str, password: str, display_name: Optional[str] = None) -> User:
    email = email.strip().lower()
    if not email or not password or len(password) < 6:
        raise ValueError("Email and password (min 6 chars) required")
    if db.query(User).filter_by(email=email).first():
        raise ValueError("Email already registered")
    user = User(
        email=email,
        password_hash=hash_password(password),
        display_name=display_name or email.split("@")[0],
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def authenticate(db: Session, email: str, password: str) -> User:
    user = db.query(User).filter_by(email=email.strip().lower()).first()
    if not user or not verify_password(user.password_hash, password):
        raise ValueError("Invalid email or password")
    return user


def get_bearer_user(db: Session) -> Optional[User]:
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return None
    token = header.split(" ", 1)[1].strip()
    try:
        payload = decode_token(token)
        return db.query(User).filter_by(id=payload["sub"]).first()
    except Exception:
        return None


def require_auth(fn: Callable) -> Callable:
    @wraps(fn)
    def wrapper(*args: Any, **kwargs: Any):
        from .db import get_session

        db = get_session()
        try:
            user = get_bearer_user(db)
            if not user:
                return jsonify({"success": False, "error": "Authentication required"}), 401
            g.user = user
            g.db = db
            return fn(*args, **kwargs)
        finally:
            # Keep session open for handler; close after if handler didn't use g.db long-lived
            if not hasattr(g, "_keep_db"):
                db.close()

    return wrapper


def user_to_dict(user: User) -> dict:
    return {
        "id": user.id,
        "email": user.email,
        "display_name": user.display_name,
        "created_at": user.created_at.isoformat() if user.created_at else None,
    }
