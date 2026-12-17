from __future__ import annotations

import base64
from io import BytesIO
from urllib.parse import urlsplit

import httpx
from PIL import Image

from app.core.config import Settings
from app.core.errors import DomainError
from app.domain.generation_requests import GenerationSpec
from app.domain.model_gateway import GatewayFailure
from app.domain.service_models import matching_policy
from app.media.probe import inspect_image
from app.providers.media_submission import MediaImageInput
from app.providers.native_media import MediaConnection, NativeMediaProvider, media_kind
from app.providers.native_media_protocols import (
    IMAGE_PROBE_COUNTS,
    IMAGE_REFERENCE_PROTOCOLS,
    submission,
)


def probe_image_reference_capability(
    settings: Settings,
    connection: MediaConnection,
    *,
    transport: httpx.BaseTransport | None = None,
) -> int:
    """Submit a synthetic image through the saved native protocol and check its output."""
    configuration = connection.configuration
    protocol = configuration["protocol"]
    if protocol not in IMAGE_REFERENCE_PROTOCOLS:
        return 0

    provider = NativeMediaProvider(settings, connection, transport=transport)
    policy = matching_policy(settings.service_model_policies, configuration)
    count = policy.image_probe_references if policy else IMAGE_PROBE_COUNTS.get(protocol, 1)
    width, height = provider.capabilities.fit_size(1024, 1024)
    spec = GenerationSpec(
        provider=protocol,
        model=configuration["model"],
        model_config_version=configuration["configuration_version"],
        prompt=(
            "Generate a single clean 2D anime illustration matching "
            "the color palette of the reference images."
        ),
        negative_prompt="多格分镜，字幕，水印",
        prompt_version="image-reference-probe:2",
        output_spec={"width": width, "height": height, "format": "png"},
    )
    references = []
    for color in [(232, 168, 103), (120, 198, 132), (207, 113, 155)][:count]:
        with Image.new("RGB", (512, 512), (48, 70, 108)) as tile, BytesIO() as stream:
            tile.paste(color, (128, 128, 384, 384))
            tile.save(stream, format="PNG")
            references.append(MediaImageInput("reference_image", "image/png", stream.getvalue()))
    path, body, extra = submission(
        spec, tuple(references), max_reference_images=count, image_prompt=provider.image_prompt
    )

    try:
        # Use the finite native HTTP timeout for configuration probes.
        if protocol == "openai_image":
            value, _ = provider._submit_image_json(path, body, wait_for_response=False)
            if value is None:
                raise GatewayFailure("PROVIDER_UNAVAILABLE")
        else:
            value = provider._json("POST", path, body, extra, maximum=None)
        source, _ = provider._sources(value)[0]
        if source.startswith(("http://", "https://")):
            if len(source) > 8192 or urlsplit(source).fragment:
                return 0
            data, _, _ = provider._read("GET", source, download=True, maximum=None)
        else:
            data = base64.b64decode(source, validate=True)
        kind = media_kind(data, "")
        if kind not in {"image/png", "image/jpeg"}:
            return 0
        try:
            inspect_image(data, kind)
        except (OSError, Image.DecompressionBombError, Image.DecompressionBombWarning):
            return 0
        return count
    except GatewayFailure as exc:
        if exc.code in {"INPUT_INVALID", "PROVIDER_REJECTED", "INVALID_RESPONSE"}:
            return 0
        raise
    except DomainError as exc:
        if exc.code in {"INVALID_SERVICE_URL", "SERVICE_REDIRECT_BLOCKED"}:
            raise GatewayFailure(exc.code) from None
        return 0
    except httpx.HTTPError:
        raise GatewayFailure("PROVIDER_UNAVAILABLE") from None
    except (httpx.InvalidURL, IndexError, KeyError, TypeError, ValueError, AttributeError):
        return 0
