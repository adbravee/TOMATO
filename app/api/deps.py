"""Request-scoped dependencies: DB session, current user, role guard."""
from typing import Annotated

from fastapi import Depends
from sqlmodel import Session

from app.core.security import get_current_user, require_role
from app.db.session import get_db


DbSession = Annotated[Session, Depends(get_db)]
CurrentUser = Annotated[dict, Depends(get_current_user)]

RequireCustomer = Depends(require_role(["customer", "admin"]))
RequireRestaurant = Depends(require_role(["restaurant", "admin"]))
RequireRider = Depends(require_role(["rider", "admin"]))
RequireAdmin = Depends(require_role(["admin"]))
