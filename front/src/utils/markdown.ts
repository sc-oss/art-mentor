/**
 * 轻量 Markdown → HTML 渲染器，以及引用 ID（如 `[WEB1_1-1]`）渲染工具。
 *
 * 安全约定：所有文本都先经 escapeHtml 转义，再拼接我们自己生成的标签，
 * 因此不会出现注入（XSS）。渲染器不依赖任何第三方库。
 */

/** HTML 转义，防止 XSS */
export function escapeHtml(value: string): string {
  return String(value ?? '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;')
}

/** 引用 ID 形态，例如 WEB1_1-1 / LOC-1 / LOCAL_2 */
const CITE_ID_RE = /^[A-Za-z][A-Za-z0-9_-]*$/

const PLACEHOLDER_PREFIX = '@@MD_HTML_'

/** 判断方括号内容是否是引用 ID（而不是普通文本或 Markdown 链接文字） */
export function isCitationId(raw: string): boolean {
  const id = raw.trim()
  if (!id || id.length > 64) return false
  if (!CITE_ID_RE.test(id)) return false
  return /[0-9]/.test(id) || id.includes('-') || id.includes('_')
}

/**
 * 把 `[WEB1_1-1]` 这类引用 ID 渲染为可点击的上标
 * `<sup class="cite" data-cite="WEB1_1-1">`，点击后由父组件联动来源列表。
 * 入参必须是**已经 HTML 转义**的文本。
 */
export function renderCitations(html: string, options: { strip?: boolean } = {}): string {
  const toCite = (id: string): string =>
    `<sup class="cite" data-cite="${id}" role="button" tabindex="0" title="查看来源 ${id}">${id}</sup>`

  const rendered = html
    .replace(/\[([A-Za-z][A-Za-z0-9_-]{0,63})\](?!\()/g, (match, id: string) =>
      isCitationId(id) ? toCite(id.trim()) : match,
    )
    .replace(/【([A-Za-z][A-Za-z0-9_-]{0,63})】/g, (match, id: string) =>
      isCitationId(id) ? toCite(id.trim()) : match,
    )

  if (!options.strip) return rendered
  // 正文不再展示引用上标时，连同引用 ID 一起移除（来源列表已单列展示）
  return rendered
    .replace(/<sup class="cite"[^>]*>[^<]*<\/sup>/g, '')
    .replace(/\[([A-Za-z][A-Za-z0-9_-]{0,63})\](?!\()/g, (match, id: string) =>
      isCitationId(id) ? '' : match,
    )
    .replace(/【([A-Za-z][A-Za-z0-9_-]{0,63})】/g, (match, id: string) =>
      isCitationId(id) ? '' : match,
    )
}

/* ------------------------------------------------------------------ */
/* 行内排版                                                            */
/* ------------------------------------------------------------------ */

/** 行内排版：入参是原始（未转义）文本，本函数负责转义与排版 */
function inline(text: string, store: string[], citations = true): string {
  let out = escapeHtml(text)
  // 行内代码优先：内容已转义，整体占位避免被后续规则二次处理
  out = out.replace(/`([^`\n]+)`/g, (_m, code: string) => {
    const index = store.length
    store.push(`<code>${code}</code>`)
    return `${PLACEHOLDER_PREFIX}${index}@@`
  })
  // 链接：只允许 http/https，防止 javascript: 之类的伪协议
  out = out.replace(/!\[([^\]]*)\]\((https?:\/\/[^\s)]+)\)/g, (_m, alt: string, url: string) => {
    const index = store.length
    store.push(`<a href="${url}" target="_blank" rel="noreferrer noopener">${alt || '图片'}</a>`)
    return `${PLACEHOLDER_PREFIX}${index}@@`
  })
  out = out.replace(/\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g, (_m, label: string, url: string) => {
    const index = store.length
    store.push(`<a href="${url}" target="_blank" rel="noreferrer noopener">${label}</a>`)
    return `${PLACEHOLDER_PREFIX}${index}@@`
  })
  out = out.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>')
  out = out.replace(/__([^_\n]+)__/g, '<strong>$1</strong>')
  out = out.replace(/(^|[^*\w])\*([^*\n]+)\*(?=[^*\w]|$)/g, '$1<em>$2</em>')
  out = out.replace(/~~([^~\n]+)~~/g, '<del>$1</del>')
  return renderCitations(out, { strip: !citations })
}

/* ------------------------------------------------------------------ */
/* 块级解析                                                            */
/* ------------------------------------------------------------------ */

function isTableDivider(line: string): boolean {
  return /^\|?[\s:|-]*\|[\s:|-]*\|?$/.test(line) && line.includes('-')
}

function splitTableRow(line: string): string[] {
  let text = line.trim()
  if (text.startsWith('|')) text = text.slice(1)
  if (text.endsWith('|')) text = text.slice(0, -1)
  return text.split('|').map((cell) => cell.trim())
}

function alignmentOf(cell: string): string {
  const left = cell.startsWith(':')
  const right = cell.endsWith(':')
  if (left && right) return ' style="text-align:center"'
  if (right) return ' style="text-align:right"'
  return ''
}

export interface MarkdownOptions {
  /** 是否把 `[WEB1_1-1]` 渲染成可点击上标（默认 true） */
  citations?: boolean
}

/**
 * 把 Markdown 渲染为安全的 HTML。
 * 支持：标题、粗体、斜体、删除线、行内代码、代码块、有序/无序列表、引用、
 * 链接、图片、分隔线、表格，以及段落。
 */
export function markdownToHtml(markdown: string, options: MarkdownOptions = {}): string {
  const { citations = true } = options
  const store: string[] = []
  /** 需要整体转义、稍后还原的内容占位 */
  const stash = (html: string): string => {
    const index = store.length
    store.push(html)
    return `${PLACEHOLDER_PREFIX}${index}@@`
  }

  // 原始文本进入解析；所有文本都在 inline() / 代码块提取处转义（防 XSS）
  let text = String(markdown ?? '').replace(/\r\n/g, '\n')

  // 代码块：```lang\n...```（内容整体转义后占位）
  text = text.replace(/```([^\n`]*)\n?([\s\S]*?)```/g, (_m, lang: string, body: string) => {
    const language = escapeHtml(String(lang ?? '').trim())
    const label = language ? `<span class="code-lang">${language}</span>` : ''
    return stash(
      `<pre class="code-block">${label}<code>${escapeHtml(
        String(body ?? '').replace(/\n$/, ''),
      )}</code></pre>`,
    )
  })

  const lines = text.split('\n')
  const out: string[] = []
  let paragraph: string[] = []
  let listType: 'ul' | 'ol' | null = null

  const closeParagraph = () => {
    if (paragraph.length > 0) {
      out.push(`<p>${paragraph.join('<br>')}</p>`)
      paragraph = []
    }
  }
  const closeList = () => {
    if (listType) {
      out.push(`</${listType}>`)
      listType = null
    }
  }
  const openList = (type: 'ul' | 'ol') => {
    if (listType !== type) {
      closeList()
      out.push(`<${type}>`)
      listType = type
    }
  }
  const closeAll = () => {
    closeParagraph()
    closeList()
  }

  let index = 0
  while (index < lines.length) {
    const rawLine = lines[index] ?? ''
    const line = rawLine.trim()

    if (!line) {
      closeAll()
      index += 1
      continue
    }

    // 表格：当前行含 |，且下一行是分隔行
    const next = (lines[index + 1] ?? '').trim()
    if (line.includes('|') && next && isTableDivider(next)) {
      closeAll()
      const header = splitTableRow(line)
      const aligns = splitTableRow(next).map(alignmentOf)
      const rows: string[][] = []
      let cursor = index + 2
      while (cursor < lines.length) {
        const rowLine = (lines[cursor] ?? '').trim()
        if (!rowLine || !rowLine.includes('|')) break
        rows.push(splitTableRow(rowLine))
        cursor += 1
      }
      const head = header
        .map((cell, i) => `<th${aligns[i] ?? ''}>${inline(cell, store, citations)}</th>`)
        .join('')
      const body = rows
        .map(
          (row) =>
            `<tr>${row
              .map((cell, i) => `<td${aligns[i] ?? ''}>${inline(cell, store, citations)}</td>`)
              .join('')}</tr>`,
        )
        .join('')
      out.push(
        `<div class="table-wrap"><table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>`,
      )
      index = cursor
      continue
    }

    // 代码块占位行
    if (line.startsWith(PLACEHOLDER_PREFIX)) {
      closeAll()
      out.push(line)
      index += 1
      continue
    }

    // 分隔线
    if (/^(-{3,}|\*{3,}|_{3,})$/.test(line)) {
      closeAll()
      out.push('<hr>')
      index += 1
      continue
    }

    // 标题
    const heading = /^(#{1,6})\s+(.*)$/.exec(line)
    if (heading) {
      closeAll()
      const level = (heading[1] ?? '#').length
      out.push(`<h${level}>${inline((heading[2] ?? '').trim(), store, citations)}</h${level}>`)
      index += 1
      continue
    }

    // 引用
    if (line.startsWith('>')) {
      closeAll()
      const quote: string[] = []
      let cursor = index
      while (cursor < lines.length) {
        const quoteLine = (lines[cursor] ?? '').trim()
        if (!quoteLine.startsWith('>')) break
        quote.push(inline(quoteLine.replace(/^>\s?/, ''), store, citations))
        cursor += 1
      }
      out.push(`<blockquote>${quote.join('<br>')}</blockquote>`)
      index = cursor
      continue
    }

    // 无序列表
    const bullet = /^[-*+]\s+(.*)$/.exec(line)
    if (bullet) {
      closeParagraph()
      openList('ul')
      out.push(`<li>${inline((bullet[1] ?? '').trim(), store, citations)}</li>`)
      index += 1
      continue
    }

    // 有序列表
    const ordered = /^\d+[.)]\s+(.*)$/.exec(line)
    if (ordered) {
      closeParagraph()
      openList('ol')
      out.push(`<li>${inline((ordered[1] ?? '').trim(), store, citations)}</li>`)
      index += 1
      continue
    }

    // 连续普通行合并为一个段落（软换行渲染为 <br>）
    closeList()
    paragraph.push(inline(line, store, citations))
    index += 1
  }
  closeAll()

  let html = out.join('')

  // 还原占位内容（代码块 / 行内代码 / 链接）
  for (let pass = 0; pass < 4; pass += 1) {
    if (!html.includes(PLACEHOLDER_PREFIX)) break
    html = html.replace(
      new RegExp(`${PLACEHOLDER_PREFIX}(\\d+)@@`, 'g'),
      (_m, i: string) => store[Number(i)] ?? '',
    )
  }
  return html
}
