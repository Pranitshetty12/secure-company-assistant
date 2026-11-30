"""Permission checks. Anything other than a definite yes is a no (S5)."""

from collections.abc import Iterable
from pathlib import Path
from typing import Any

import grpc
from authzed.api.v1 import (
    CheckBulkPermissionsRequest,
    CheckBulkPermissionsRequestItem,
    CheckPermissionResponse,
    Client,
    Consistency,
    DeleteRelationshipsRequest,
    LookupResourcesRequest,
    ObjectReference,
    ReadRelationshipsRequest,
    Relationship,
    RelationshipFilter,
    RelationshipUpdate,
    SubjectFilter,
    SubjectReference,
    WriteRelationshipsRequest,
    WriteSchemaRequest,
)
from authzed.api.v1.permission_service_pb2 import LOOKUP_PERMISSIONSHIP_HAS_PERMISSION

from .config import settings


class AuthzUnavailable(Exception):
    """Permissions could not be verified, so the caller must refuse."""


class _Stub(Client):
    def __init__(self) -> None:
        self.channel = grpc.aio.insecure_channel(settings.spicedb_addr)
        self.init_stubs(self.channel)  # type: ignore[attr-defined]


_client: Any = None
HAS = CheckPermissionResponse.PERMISSIONSHIP_HAS_PERMISSION
Rel = tuple[str, str, str, str, str, str]  # object type, id, relation, subject type, id, subject relation


def client() -> Any:
    global _client
    if _client is None:
        _client = _Stub()
    return _client


async def close() -> None:
    global _client
    if _client is not None:
        await _client.channel.close()
        _client = None


def _opts() -> dict[str, Any]:
    return {
        "metadata": (("authorization", f"Bearer {settings.spicedb_key}"),),
        "timeout": settings.authz_timeout_s,
    }


def _rel(r: Rel) -> Any:
    return Relationship(
        resource=ObjectReference(object_type=r[0], object_id=r[1]),
        relation=r[2],
        subject=SubjectReference(object=ObjectReference(object_type=r[3], object_id=r[4]), optional_relation=r[5]),
    )


async def check_all(user: str, items: Iterable[tuple[str, str, str]]) -> dict[tuple[str, str, str], bool]:
    """Check (type, id, permission) items for one user. Raises if any answer is not definite."""
    wanted = list(dict.fromkeys(items))
    if not wanted:
        return {}
    request = CheckBulkPermissionsRequest(
        consistency=Consistency(fully_consistent=True),
        items=[
            CheckBulkPermissionsRequestItem(
                resource=ObjectReference(object_type=t, object_id=i),
                permission=p,
                subject=SubjectReference(object=ObjectReference(object_type="user", object_id=user)),
            )
            for t, i, p in wanted
        ],
    )
    try:
        response = await client().CheckBulkPermissions(request, **_opts())
    except grpc.RpcError as exc:
        raise AuthzUnavailable(str(exc.code())) from exc
    if len(response.pairs) != len(wanted):
        raise AuthzUnavailable("incomplete permission response")
    result: dict[tuple[str, str, str], bool] = {}
    for key, pair in zip(wanted, response.pairs, strict=True):
        asked = (pair.request.resource.object_type, pair.request.resource.object_id, pair.request.permission)
        if pair.HasField("error") or asked != key:
            raise AuthzUnavailable("permission check failed")
        result[key] = pair.item.permissionship == HAS
    return result


async def can(user: str, kind: str, object_id: str, permission: str) -> bool:
    return (await check_all(user, [(kind, object_id, permission)]))[(kind, object_id, permission)]


async def can_read_all(user: str, doc_ids: Iterable[str]) -> bool:
    return all((await check_all(user, [("document", d, "read") for d in doc_ids])).values())


async def readable_docs(user: str) -> list[str]:
    """Candidate filter only. Callers must still run check_all on what they intend to use."""
    request = LookupResourcesRequest(
        consistency=Consistency(fully_consistent=True),
        resource_object_type="document",
        permission="read",
        subject=SubjectReference(object=ObjectReference(object_type="user", object_id=user)),
    )
    found: list[str] = []
    try:
        async for item in client().LookupResources(request, **_opts()):
            if item.permissionship == LOOKUP_PERMISSIONSHIP_HAS_PERMISSION:
                found.append(item.resource_object_id)
    except grpc.RpcError as exc:
        raise AuthzUnavailable(str(exc.code())) from exc
    return found


async def exists(r: Rel) -> bool:
    """Whether this exact relationship is stored now."""
    request = ReadRelationshipsRequest(
        consistency=Consistency(fully_consistent=True),
        relationship_filter=RelationshipFilter(
            resource_type=r[0],
            optional_resource_id=r[1],
            optional_relation=r[2],
            optional_subject_filter=SubjectFilter(
                subject_type=r[3],
                optional_subject_id=r[4],
                optional_relation=SubjectFilter.RelationFilter(relation=r[5]),
            ),
        ),
    )
    found = False
    try:
        async for _ in client().ReadRelationships(request, **_opts()):
            found = True
    except grpc.RpcError as exc:
        raise AuthzUnavailable(str(exc.code())) from exc
    return found


async def write(touch: Iterable[Rel] = (), delete: Iterable[Rel] = ()) -> str:
    """Do not call directly outside seeding: use fence.change_permissions."""
    updates = [
        RelationshipUpdate(operation=RelationshipUpdate.OPERATION_TOUCH, relationship=_rel(r)) for r in touch
    ] + [RelationshipUpdate(operation=RelationshipUpdate.OPERATION_DELETE, relationship=_rel(r)) for r in delete]
    try:
        response = await client().WriteRelationships(WriteRelationshipsRequest(updates=updates), **_opts())
    except grpc.RpcError as exc:
        raise AuthzUnavailable(str(exc.code())) from exc
    return str(response.written_at.token)


async def write_schema() -> None:
    text = Path(__file__).with_name("schema.zed").read_text("utf-8")
    await client().WriteSchema(WriteSchemaRequest(schema=text), **_opts())


async def wipe() -> None:
    for kind in ("document", "customer", "team"):
        await client().DeleteRelationships(
            DeleteRelationshipsRequest(relationship_filter=RelationshipFilter(resource_type=kind)), **_opts()
        )
