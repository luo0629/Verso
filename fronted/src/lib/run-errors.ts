export const artCorrectionErrors: Readonly<Record<string, string>> = {
  ART_RETRY_MISSING_EVIDENCE: "美术方案已自动修正 3 次，仍缺少必要的设计依据。",
  ART_RETRY_CONSTRAINT_CONFLICT:
    "美术方案已自动修正 3 次，仍与项目的设计要求冲突。",
  ART_RETRY_LOW_CONFIDENCE:
    "美术方案已自动修正 3 次，仍无法根据现有资料确定可靠的设计。",
  ART_RETRY_USER_DECISION:
    "美术方案已自动修正 3 次，仍有超出自动制作范围的选择需要确认。",
};

export const directorSceneErrors: Readonly<Record<string, string>> = {
  DIRECTOR_PLAN_DURATION: "分镜计划的场景时长与目标时长不符。",
  DIRECTOR_PLAN_SCOPE: "分镜计划与原剧本、场景顺序或目标时长不符。",
  DIRECTOR_PLAN_EVIDENCE: "分镜计划引用的剧本、视觉规范或制作资料不完整。",
  DIRECTOR_ASSEMBLY_INVALID: "已完成的场景在合并分镜时校验失败。",
  DIRECTOR_REVISION_INVALID: "整稿复核时分镜数据校验失败。",
  DIRECTOR_PUBLICATION_INVALID: "分镜在交付前未通过最终校验。",
  DIRECTOR_REVISION_EXHAUSTED:
    "分镜自动修订后仍有未解决的问题，已保留完成的场景。",
  DIRECTOR_ISSUES_UNRESOLVED: "导演未能自动解决分镜中的问题。",
  DIRECTOR_CHECK_FAILED: "分镜复核仍有未解决的问题。",
  DIRECTOR_FRAGMENT_SCOPE: "分镜与原计划、场景或引用的资料不一致。",
  DIRECTOR_FRAGMENT_PLAN: "分镜与本次导演计划不一致。",
  DIRECTOR_FRAGMENT_SCENE_ID: "分镜对应的场景与剧本不一致。",
  DIRECTOR_FRAGMENT_SCENE_NO: "分镜的场景顺序与剧本不一致。",
  DIRECTOR_FRAGMENT_EVIDENCE: "分镜引用的资料与原计划不一致。",
  DIRECTOR_FRAGMENT_DURATION: "本场镜头总时长与导演计划不一致。",
  DIRECTOR_FRAGMENT_REFERENCE: "本场分镜中的台词、角色或素材与剧本不一致。",
  DIRECTOR_EVIDENCE_RANGE: "分镜已自动修正 3 次，仍引用了计划以外的资料。",
  DIRECTOR_EVIDENCE_DUPLICATE: "分镜已自动修正 3 次，仍有重复的资料引用。",
  DIRECTOR_EVIDENCE_MISSING: "分镜已自动修正 3 次，仍缺少本场的制作依据。",
  DIRECTOR_SCENE_DIALOGUE: "分镜已自动修正 3 次，仍混入了其他场景的台词。",
  DIRECTOR_SCENE_CONTENT: "分镜已自动修正 3 次，镜头内容仍不符合制作要求。",
};

const messages: Readonly<Record<string, string>> = {
  ...artCorrectionErrors,
  ...directorSceneErrors,
  ACCOUNT_BALANCE_INSUFFICIENT: "账户余额不足",
  AGENT_MODEL_CALL_LIMIT:
    "此次自动处理已达到循环次数上限，请查看已保存的执行记录。",
  WORKFLOW_RECOVERY_LIMIT: "自动恢复已达到次数上限，可以手动恢复原操作。",
  ART_CONCEPT_INPUT_CHANGED: "概念图能力、配置或输入已变化，请核对后新建任务。",
  ART_CONCEPT_UNRESOLVED: "原概念图结果尚未确认，请先核验原任务。",
  ART_CONCEPT_ROUND_LIMIT: "概念图自动探索已达到轮次上限。",
  SHORT_DRAMA_SPECIALIST_BLOCKED:
    "该阶段需要人工确认或补充信息，请查看原任务了解详情。",
  SHORT_DRAMA_TTS_FAILED:
    "自动配音未能生成可用结果，请查看原任务并核对语音模型配置。",
  SHORT_DRAMA_TTS_UNCERTAIN: "自动配音结果尚未确认，请查看原任务核验后继续。",
  AUDIO_RESULT_NOT_READY: "配音结果缺少正式素材回执，请查看原任务。",
  SHORT_DRAMA_VISUAL_RETRY_EXHAUSTED:
    "镜头素材在自动返工次数内未通过审查，请查看镜头任务。",
  VIDEO_OUTPUT_MISMATCH:
    "返回的视频尺寸、时长或帧率不符合镜头的生成规格。请查看原任务，核对所选视频模型支持的规格后重新制作。",
  INVALID_MEDIA_OUTPUT:
    "供应商返回的媒体文件无法解码或超出可用范围。请查看原任务，必要时更换模型后重新制作。",
  INVALID_VIDEO: "返回的视频缺少有效的 MP4 文件检查记录。请查看原任务。",
  INVALID_IMAGE: "返回的图片无法通过文件检查。请查看原任务。",
  MEDIA_CHECK_REQUIRED: "素材缺少有效的媒体检查记录。请查看原任务。",
  MEDIA_IMPORT_INTERRUPTED: "上一次本地媒体处理已中断",
  MEDIA_VALIDATION_TIMEOUT: "本地媒体校验超时",
  MEDIA_VALIDATION_BUSY: "本地媒体处理繁忙",
  MEDIA_VALIDATION_UNAVAILABLE: "本地媒体校验暂时不可用",
  MEDIA_MEMORY_LIMIT: "本地媒体处理内存不足",
  MEDIA_RESOURCE_LIMIT: "本地媒体校验进程被系统终止",
  MEDIA_FILE_CORRUPTED: "生成的媒体文件损坏",
  MEDIA_FORMAT_UNSUPPORTED: "生成的媒体格式暂不支持",
  MEDIA_OUTPUT_INVALID: "生成的媒体未通过本地校验",
  MEDIA_DOWNLOAD_FAILED: "生成结果下载失败",
  MEDIA_STORAGE_FAILED: "本地素材存储失败",
  MEDIA_STORAGE_UNAVAILABLE: "本地素材存储不可用",
  ART_CONCEPT_CANDIDATE_LIMIT: "概念图候选总数量已达到启动时冻结的上限。",
  ART_CONCEPT_MEDIA_MISSING:
    "原生成任务缺少可读取的候选图片，请核验媒体导入记录。",
  ART_CONCEPT_REFERENCE_LOCKED: "候选已经锁定，请重新核对精确版本和审核内容。",
  GATEWAY_INVALID_RESPONSE: "模型返回的内容不完整或格式有误，无法继续制作。",
  GATEWAY_QUOTA_EXHAUSTED:
    "模型供应商的使用额度已耗尽，请在供应商平台查看额度。",
  GATEWAY_PROVIDER_RATE_LIMITED: "模型供应商请求过于频繁，请稍后重试任务。",
  GATEWAY_PROVIDER_AUTHENTICATION_FAILED:
    "模型供应商密钥无效或已失效，请在模型服务设置中更新密钥后重试。",
  GATEWAY_PROVIDER_ACCESS_DENIED:
    "模型供应商拒绝访问，请检查所选模型的使用权限和服务配置。",
  GATEWAY_RECONCILIATION_REQUIRED:
    "模型调用结果尚未确认，请先核验原调用结果后再继续。",
};

export function runErrorMessage(code: string): string {
  return messages[code] ?? `错误代码：${code}。请检查服务配置和执行记录。`;
}
