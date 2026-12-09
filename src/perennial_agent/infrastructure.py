"""Non-secret identities of the effective shared service namespaces."""
from __future__ import annotations

from .blobstores import FilesystemBlobStore, S3BlobStore
from .errors import ConfigurationError
from .providers import OpenAICompatible
from .qdrant import QdrantIndex


def describe(service, declared: str | None = None):
    from .blobcrypt import EncryptedBlobStore
    if isinstance(service, EncryptedBlobStore):
        return {**describe(service.inner, declared), "sealed": "v1"}
    if isinstance(service, FilesystemBlobStore):
        return {"kind": "filesystem", "root": str(service.root)}
    if isinstance(service, S3BlobStore):
        meta = getattr(service.client, "meta", None)
        if getattr(meta, "endpoint_url", None) is None:
            identity = declared or getattr(service, "infrastructure_identity", None)
            if not isinstance(identity, str) or not identity.strip():
                raise ConfigurationError("Injected S3 clients require an infrastructure_identity namespace")
            return {"kind": "s3-injected", "bucket": service.bucket, "prefix": service.prefix, "namespace": identity}
        return {"kind": "s3", "bucket": service.bucket, "prefix": service.prefix,
                "endpoint": getattr(meta, "endpoint_url", None),
                "region": getattr(meta, "region_name", None)}
    if isinstance(service, QdrantIndex):
        return {"kind": "qdrant", "endpoint": service.base,
                "collection": service.config.collection, "vector": service.vector_name}
    if isinstance(service, OpenAICompatible):
        return {"kind": "embedding", "endpoint": service.config.model_dump(mode="json", exclude={"api_key"})}
    identity = declared or getattr(service, "infrastructure_identity", None)
    if not isinstance(identity, str) or not identity.strip() or len(identity) > 256 or any(ord(c) < 32 for c in identity):
        raise ConfigurationError("Injected shared services require a stable infrastructure_identity namespace")
    return {"kind": "injected", "namespace": identity}
