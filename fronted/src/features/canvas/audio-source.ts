import { isResourceId } from "@/lib/routes";
import type { GraphNode } from "@/types/api";

export function canvasAudioSource(projectId: string, node: GraphNode) {
  const {
    preview_kind: previewKind,
    asset_id: assetId,
    media_file_id: fileId,
    resource_id: versionId,
    checksum,
  } = node;
  if (
    previewKind !== "AUDIO" ||
    !assetId ||
    !fileId ||
    !versionId ||
    ![projectId, assetId, fileId, versionId].every(isResourceId) ||
    !checksum ||
    !/^[a-f0-9]{64}$/i.test(checksum)
  )
    return null;

  return { fileId, expectedSha256: checksum, expectedVersionId: versionId };
}
