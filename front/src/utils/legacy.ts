/**
 * 旧版回答清理（仅用于展示历史消息，不影响新回答）。
 *
 * 旧版本 finalize 会把证据审计、冲稳/保逐条院校、下一步补充信息、参考资料
 * 全部写进正文，与下方「志愿建议」卡片重复，且引用本地知识库内容。
 * 新版本已改为精简的「成绩分析 + 志愿建议概览」，这里对历史里的旧回答做兼容：
 *   * 删除「参考资料」整节；
 *   * 删除「下一步要补充的信息」/「还需要你补充」整节；
 *   * 删除正文中「暂不推荐」的冲/稳/保旧段落（卡片仍在 MessageBubble 下方渲染）；
 *   * 去掉审计提示句（含 [{"type":"信息缺口"...}] 的那句）与 [LOC]/[WEB] 引用标记。
 */

const LEGACY_MARKERS = ['## 参考资料', '下一步要补充的信息', '依据审计提示', '暂不推荐', '[LOC', '[WEB']

interface Section {
  heading: string
  raw: string
}

export interface SplitDisclaimer {
  /** 正文（不含合规提示） */
  content: string
  /** 合规提示文本（已去掉标题/引用符号，保留 Markdown 加粗等） */
  disclaimer: string
  /** 原回答中的小标题，如「数据与合规提示」；没有则为空 */
  disclaimerTitle: string
}

/**
 * 把「数据与合规提示」从正文尾部拆出来：
 *   * 旧回答：`### 数据与合规提示` 整节；
 *   * 新回答：结尾的引用块 `> 分数、位次与投档线仅供参考……`。
 * 这样前端可以把提示渲染到推荐卡片的最下方。
 */
export function splitDisclaimer(raw: string): SplitDisclaimer {
  const text = raw ?? ''
  if (!text.trim()) return { content: '', disclaimer: '', disclaimerTitle: '' }

  // 1) 旧的「### 数据与合规提示」小节
  const headingMatch = /(^|\n)#{1,4}\s*(数据与合规提示|合规提示)\s*(?:\n|$)/.exec(text)
  if (headingMatch) {
    const headingStart = headingMatch.index + (headingMatch[1] ? headingMatch[1].length : 0)
    const content = text.slice(0, headingStart).trim()
    const afterHeading = text.slice(headingMatch.index + headingMatch[0].length)
    const nextHeading = afterHeading.search(/\n#{1,4}\s/)
    const disclaimer = (nextHeading >= 0 ? afterHeading.slice(0, nextHeading) : afterHeading).trim()
    return {
      content,
      disclaimer,
      disclaimerTitle: headingMatch[2] ?? '数据与合规提示',
    }
  }

  // 2) 新回答：结尾引用块
  const quoteMatch = /\n+((?:>[^\n]*(?:\n|$))+)\s*$/.exec(text)
  if (quoteMatch) {
    const block = quoteMatch[1] ?? ''
    if (block.includes('不构成录取承诺') || block.includes('仅供参考')) {
      const content = text.slice(0, quoteMatch.index).trim()
      const disclaimer = block
        .split('\n')
        .map((line) => line.replace(/^>\s?/, ''))
        .join('\n')
        .trim()
      return { content, disclaimer, disclaimerTitle: '' }
    }
  }

  return { content: text, disclaimer: '', disclaimerTitle: '' }
}

export function isLegacyAnswer(text: string): boolean {
  return LEGACY_MARKERS.some((marker) => text.includes(marker))
}

function splitSections(text: string): { preamble: string; sections: Section[] } {
  const lines = text.split(/\r?\n/)
  const sections: Section[] = []
  const preamble: string[] = []
  let heading = ''
  let buffer: string[] = []
  let inSection = false

  const flush = () => {
    if (inSection) sections.push({ heading, raw: buffer.join('\n') })
  }

  for (const line of lines) {
    const match = /^(#{1,4})\s+(.+)$/.exec(line.trim())
    if (match) {
      flush()
      inSection = true
      heading = (match[2] ?? '').trim()
      buffer = [line]
    } else if (inSection) {
      buffer.push(line)
    } else {
      preamble.push(line)
    }
  }
  flush()
  return { preamble: preamble.join('\n'), sections }
}

function isUnwantedSection(section: Section): boolean {
  const { heading, raw } = section
  if (heading.includes('参考资料')) return true
  if (heading.includes('下一步要补充的信息') || heading.includes('还需要你补充')) return true
  // 旧版正文里的「冲/稳/保」逐条列表（与下方卡片重复）；只清理自相矛盾的「暂不推荐」旧段落
  if (/^(冲|稳|保)/.test(heading) && (raw.includes('暂不推荐') || raw.includes('无合法证据支撑'))) {
    return true
  }
  return false
}

function stripAuditParagraphs(text: string): string {
  const paragraphs = text.split(/\n{2,}/)
  const kept: string[] = []
  for (const paragraph of paragraphs) {
    if (!paragraph.includes('依据审计提示')) {
      if (!paragraph.includes('暂不推荐')) kept.push(paragraph)
      continue
    }
    // 保留审计句之前的内容（例如「综合成绩 308.5 分，已过控制线」），从「——/依据审计提示」起截断
    const markers = ['——', '依据审计提示', '但该双控线', '**但该双控线']
    let cut = paragraph.length
    for (const marker of markers) {
      const index = paragraph.indexOf(marker)
      if (index >= 0 && index < cut) cut = index
    }
    let head = paragraph.slice(0, cut).trim()
    head = head.replace(/[，,；;：:、\-\s]+$/, '')
    if (head) {
      kept.push(/[。.!！?？]$/.test(head) ? head : `${head}。`)
    }
  }
  return kept.join('\n\n')
}

/** 去掉回复里的内部证据编号（WEB1_1-2 / LOC1_1-1），旧历史消息也一并清理 */
export function stripCitationIds(raw: string): string {
  let text = raw ?? ''
  text = text.replace(
    /[（(\[【]?\s*(?:WEB|LOC)[0-9A-Za-z_-]+(?:\s*[、,，/]\s*(?:WEB|LOC)[0-9A-Za-z_-]+)*\s*[）)\]】]?/g,
    '',
  )
  text = text.replace(/[（(]\s*[、,，/]*\s*[）)]/g, '')
  text = text.replace(/[ \t]+([，。！？；：,.!?;:])/g, '$1')
  text = text.replace(/[ \t]{2,}/g, ' ')
  return text
}

export function sanitizeLegacyAnswer(raw: string): string {
  const original = raw ?? ''
  const text = stripCitationIds(original)
  if (!isLegacyAnswer(original)) return text

  // 1) 先去掉「参考资料」到文末
  let output = text.replace(/\n*#{1,4}\s*参考资料[\s\S]*$/, '')
  // 2) 按标题切段，丢弃旧版冗余小节
  const { preamble, sections } = splitSections(output)
  output = [preamble, ...sections.filter((section) => !isUnwantedSection(section)).map((s) => s.raw)]
    .filter((part) => part.trim())
    .join('\n\n')
  // 3) 截断审计提示句 + 丢弃残留「暂不推荐」段落
  output = stripAuditParagraphs(output)
  // 4) 去掉引用标记
  output = output.replace(/\s*\[(?:LOC|WEB)[^\]]*\]/g, '')
  return output.replace(/\n{3,}/g, '\n\n').trim()
}
