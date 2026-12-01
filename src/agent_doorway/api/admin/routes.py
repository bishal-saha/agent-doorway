"""Admin API routes. Each one calls a service-layer function, the same ones the CLI and the
console use; none touches the database directly."""

from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from agent_doorway.admin.admin_keys import AdminPrincipal
from agent_doorway.api.admin.auth import require_admin

router = APIRouter(prefix="/admin/api/v1", tags=["admin"])
Admin = Annotated[AdminPrincipal, Depends(require_admin)]


class WhoAmI(BaseModel):
    prefix: str
    name: str


@router.get("/whoami", response_model=WhoAmI)
async def whoami(admin: Admin) -> WhoAmI:
    """The admin key making the request."""
    return WhoAmI(prefix=admin.prefix, name=admin.name)
