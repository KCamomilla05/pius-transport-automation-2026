"""M4 contract boundary: no financial records are loaded in the P1 profile."""
from .schemas import SettlementsReadInput
from .security import Session, ToolError


def settlements_read(args: SettlementsReadInput, session: Session) -> None:
    session.authorize("settlements_read")
    # Deny even if the higher layer were misconfigured; no M4 source in this build.
    raise ToolError("ACCESS_DENIED")
