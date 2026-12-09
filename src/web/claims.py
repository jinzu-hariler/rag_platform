"""Manual CRUD for the knowledge claim ledger; no cloud side effects."""
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from rag_agent.claim_management import ClaimChangedError, ClaimManager, ClaimNotFoundError
from rag_agent.maintenance import ClaimExtractionError
from web.tos_storage import same_origin

router = APIRouter(prefix="/api/claims", tags=["事实声明"], dependencies=[Depends(same_origin)])


class Change(BaseModel):
    reason: str = Field(min_length=1, max_length=1000)

    @field_validator("reason")
    @classmethod
    def reason_required(cls, value):
        if not value.strip():
            raise ValueError("请填写操作原因")
        return value.strip()


class Fields(Change):
    subject: str = Field(min_length=1, max_length=200)
    predicate: str = Field(min_length=1, max_length=240)
    object: str = Field(min_length=1, max_length=500)
    quote: str = Field(min_length=1, max_length=20000)
    claim_type: str = "fact"
    market: str | None = Field(None, max_length=200)
    platform: str | None = Field(None, max_length=200)
    objective: str | None = Field(None, max_length=200)
    valid_from: str | None = None
    valid_to: str | None = None
    notes: str = Field("", max_length=4000)


class CreateClaim(Fields):
    doc_id: str = Field(min_length=1, max_length=200)
    version_id: str = Field(min_length=1, max_length=240)


class ExistingClaim(Change):
    expected_revision: str = Field(min_length=64, max_length=64)


class UpdateClaim(Fields):
    expected_revision: str = Field(min_length=64, max_length=64)


def manager(request: Request):
    return ClaimManager(request.app.state.context.store)


def execute(request, operation, *, mutation=True):
    try:
        context = request.app.state.context
        if not mutation:
            return manager(request).detail(operation(manager(request)))
        # Scan startup uses this lock too; checking running alone would race it.
        with context.scan_lock:
            if context.scan_state().get("running"):
                raise ClaimChangedError("健康扫描正在运行，请等待完成后再维护声明")
            claim_id = operation(manager(request))
            context.cache.clear()
            return manager(request).detail(claim_id)
    except ClaimNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ClaimChangedError as exc:
        raise HTTPException(409, str(exc)) from exc
    except (ClaimExtractionError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/{claim_id}")
def detail(request: Request, claim_id: str):
    return execute(request, lambda service: claim_id, mutation=False)


@router.post("", status_code=201)
def create(request: Request, payload: CreateClaim):
    return execute(request, lambda service: service.create(payload.model_dump()))


@router.put("/{claim_id}")
def update(request: Request, claim_id: str, payload: UpdateClaim):
    return execute(request, lambda service: service.change(claim_id, "update", payload.model_dump()))


@router.delete("/{claim_id}")
def delete(request: Request, claim_id: str, payload: ExistingClaim):
    return execute(request, lambda service: service.change(claim_id, "delete", payload.model_dump()))


@router.post("/{claim_id}/restore")
def restore(request: Request, claim_id: str, payload: ExistingClaim):
    return execute(request, lambda service: service.change(claim_id, "restore", payload.model_dump()))
