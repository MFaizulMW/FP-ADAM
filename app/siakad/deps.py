import hmac
from dataclasses import dataclass

from fastapi import Depends, Header, Query
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .config import settings
from .security import decode_token
from .services import DomainError

bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class User:
    id: int
    role: str
    username: str


async def current_user(cred: HTTPAuthorizationCredentials | None = Depends(bearer)) -> User:
    if cred is None:
        raise DomainError(401, "Butuh header Authorization: Bearer <token> (dapatkan dari /api/auth/login)")
    data = decode_token(cred.credentials)
    if not data:
        raise DomainError(401, "Token tidak valid atau kedaluwarsa")
    return User(id=data["uid"], role=data["role"], username=data["sub"])


def require_role(*roles: str):
    async def dep(user: User = Depends(current_user)) -> User:
        if user.role not in roles:
            raise DomainError(403, f"Endpoint ini hanya untuk {' / '.join(roles)}")
        return user

    return dep


async def require_admin(
    x_admin_token: str | None = Header(default=None, description="Token admin (env ADMIN_TOKEN)"),
    token: str | None = Query(default=None, include_in_schema=False),
) -> None:
    supplied = x_admin_token or token
    if not supplied or not hmac.compare_digest(supplied, settings.admin_token):
        raise DomainError(401, "Header X-Admin-Token salah atau tidak ada")
