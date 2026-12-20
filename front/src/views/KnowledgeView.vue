<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { RouterLink } from 'vue-router'

import {
  ApiError,
  adminLogin,
  adminLogout,
  deleteKnowledgeDocument,
  fetchAdminMe,
  fetchKnowledgeDocuments,
  fetchKnowledgeJobs,
  fetchKnowledgeStats,
  searchKnowledge,
  uploadKnowledge,
} from '@/api/client'
import type {
  KnowledgeDocumentItem,
  KnowledgeJob,
  KnowledgeSearchResult,
  KnowledgeStats,
} from '@/types'

/* ------------------------------------------------------------------ */
/* 常量与展示映射                                                       */
/* ------------------------------------------------------------------ */

const SOURCE_TYPES = [
  { value: 'official', label: '官方数据（参与按年份过滤）' },
  { value: 'policy', label: '政策文件' },
  { value: 'material', label: '方法资料' },
  { value: 'other', label: '其他' },
] as const

const DOC_TYPES = [
  { value: 'policy', label: '政策文件' },
  { value: 'method', label: '方法 / 攻略' },
  { value: 'data', label: '数据 / 摘要' },
  { value: 'guide', label: '流程指南' },
  { value: 'material', label: '其他资料' },
  { value: 'other', label: '其他' },
] as const

const SOURCE_TYPE_LABELS: Record<string, string> = {
  official: '官方数据',
  policy: '政策文件',
  material: '方法资料',
  other: '其他',
}
const DOC_TYPE_LABELS: Record<string, string> = {
  policy: '政策文件',
  method: '方法/攻略',
  data: '数据摘要',
  guide: '流程指南',
  material: '其他资料',
  other: '其他',
}
const STATUS_LABELS: Record<string, string> = {
  queued: '排队中',
  running: '处理中',
  done: '完成',
  failed: '失败',
}

const FILE_ACCEPT = '.md,.markdown,.txt'
const MAX_UPLOAD_BYTES = 5 * 1024 * 1024

/* ------------------------------------------------------------------ */
/* 页面状态                                                             */
/* ------------------------------------------------------------------ */

const stats = ref<KnowledgeStats | null>(null)
const statsError = ref('')
const jobs = ref<KnowledgeJob[]>([])
const jobsError = ref('')
const documents = ref<KnowledgeDocumentItem[]>([])
const docsError = ref('')
const docsLoading = ref(false)
const docQuery = ref('')

const uploading = ref(false)
const uploadError = ref('')
const uploadMessage = ref('')
const dragging = ref(false)
const selectedFile = ref<File | null>(null)
const fileInput = ref<HTMLInputElement | null>(null)

const uploadForm = reactive({
  title: '',
  source_type: 'official',
  year: new Date().getFullYear(),
  province: '',
  art_category: '',
  batch: '',
  doc_type: 'policy',
})

const searchQuery = ref('')
const searchK = ref(5)
const searching = ref(false)
const searchError = ref('')
const searchResults = ref<KnowledgeSearchResult[]>([])
const searchDone = ref(false)

const deletingId = ref('')

/* 管理员登录 */
const adminChecked = ref(false)
const adminUser = ref('')
const loginUsername = ref('admin')
const loginPassword = ref('')
const loginError = ref('')
const loggingIn = ref(false)

let pollTimer: number | null = null
let hadActive = false

/* ------------------------------------------------------------------ */
/* 计算属性                                                             */
/* ------------------------------------------------------------------ */

const activeJobs = computed(
  () => jobs.value.filter((job) => job.status === 'queued' || job.status === 'running').length,
)

const statCards = computed(() => {
  const s = stats.value
  if (!s) return []
  return [
    {
      label: '向量库',
      value: s.backend === 'qdrant' ? 'Qdrant' : '本地 SQLite',
      hint: `${s.engine || 'llamaindex'} · ${s.retrieval_mode || 'hybrid'}`,
    },
    {
      label: '文档 / 分块',
      value: `${s.documents} / ${s.chunks}`,
      hint: `${s.vectorized ?? 0} 块已向量化`,
    },
    {
      label: 'Qdrant points',
      value: String(s.qdrant_points ?? 0),
      hint: s.collection || '—',
    },
    {
      label: 'Embedding',
      value: s.embedding_ok ? '可用' : '不可用',
      hint: `${s.embedding_model} · ${s.dim} 维`,
    },
  ]
})

const filteredDocuments = computed(() => {
  const keyword = docQuery.value.trim().toLowerCase()
  if (!keyword) return documents.value
  return documents.value.filter((doc) => {
    const meta = doc.metadata || {}
    const haystack = [
      doc.doc_id,
      doc.title,
      doc.source,
      String(meta.original_filename ?? ''),
      String(meta.province ?? ''),
      String(meta.year ?? ''),
      String(meta.art_category ?? ''),
      String(meta.batch ?? ''),
    ]
      .join(' ')
      .toLowerCase()
    return haystack.includes(keyword)
  })
})

/* ------------------------------------------------------------------ */
/* 工具函数                                                             */
/* ------------------------------------------------------------------ */

function errorText(error: unknown): string {
  if (error instanceof ApiError) return error.message
  if (error instanceof Error) return error.message
  return String(error)
}

/** 接口返回 401 时清理管理员状态，让页面回到登录框。 */
function isAuthError(error: unknown): boolean {
  if (error instanceof ApiError && error.status === 401) {
    adminUser.value = ''
    loginError.value = '登录已失效，请重新登录'
    return true
  }
  return false
}

function sourceTypeLabel(value: unknown): string {
  const key = String(value ?? '')
  return SOURCE_TYPE_LABELS[key] ?? key ?? '—'
}

function docTypeLabel(value: unknown): string {
  const key = String(value ?? '')
  return DOC_TYPE_LABELS[key] ?? key ?? '—'
}

function statusLabel(value: string): string {
  return STATUS_LABELS[value] ?? value
}

function prettyTime(value: string): string {
  if (!value) return ''
  return value.replace('T', ' ').slice(0, 19)
}

function metaString(doc: KnowledgeDocumentItem, key: string): string {
  const value = doc.metadata?.[key]
  if (value === undefined || value === null || value === '') return '—'
  return String(value)
}

function docFileLabel(doc: KnowledgeDocumentItem): string {
  const original = doc.metadata?.original_filename
  if (typeof original === 'string' && original) return original
  return doc.source || doc.doc_id
}

function metadataSummary(metadata: Record<string, unknown>): string {
  const parts = [metadata.province, metadata.year, metadata.art_category, metadata.batch].filter(
    (value) => value !== undefined && value !== null && String(value) !== '',
  )
  return parts.length ? parts.map(String).join(' · ') : '—'
}

/* ------------------------------------------------------------------ */
/* 数据加载                                                             */
/* ------------------------------------------------------------------ */

async function loadStats(): Promise<void> {
  try {
    stats.value = await fetchKnowledgeStats()
    statsError.value = ''
  } catch (error) {
    if (isAuthError(error)) return
    statsError.value = errorText(error)
  }
}

async function loadJobs(): Promise<void> {
  try {
    jobs.value = await fetchKnowledgeJobs(20)
    jobsError.value = ''
  } catch (error) {
    if (isAuthError(error)) return
    jobsError.value = errorText(error)
  }
}

async function loadDocuments(): Promise<void> {
  docsLoading.value = true
  try {
    const response = await fetchKnowledgeDocuments()
    documents.value = response.documents
    docsError.value = ''
  } catch (error) {
    if (isAuthError(error)) return
    docsError.value = errorText(error)
  } finally {
    docsLoading.value = false
  }
}

async function refreshAll(): Promise<void> {
  await Promise.all([loadStats(), loadDocuments(), loadJobs()])
  hadActive = activeJobs.value > 0
}

async function tick(): Promise<void> {
  if (!adminUser.value) return
  await loadJobs()
  if (activeJobs.value > 0) {
    hadActive = true
    return
  }
  if (hadActive) {
    hadActive = false
    await Promise.all([loadDocuments(), loadStats()])
  }
}

/* ------------------------------------------------------------------ */
/* 文件选择与上传                                                       */
/* ------------------------------------------------------------------ */

function setFile(file: File | null): void {
  uploadError.value = ''
  if (!file) {
    selectedFile.value = null
    return
  }
  const lowerName = file.name.toLowerCase()
  if (!FILE_ACCEPT.split(',').some((ext) => lowerName.endsWith(ext))) {
    uploadError.value = '仅支持 .md / .markdown / .txt 文件'
    return
  }
  if (file.size > MAX_UPLOAD_BYTES) {
    uploadError.value = '文件过大（上限 5MB）'
    return
  }
  selectedFile.value = file
  uploadForm.title = file.name.replace(/\.[^.]+$/, '')
}

function pickFile(): void {
  fileInput.value?.click()
}

function handleFileChange(event: Event): void {
  const input = event.target as HTMLInputElement
  setFile(input.files?.[0] ?? null)
}

function handleDrop(event: DragEvent): void {
  dragging.value = false
  setFile(event.dataTransfer?.files?.[0] ?? null)
}

function clearFile(): void {
  selectedFile.value = null
  if (fileInput.value) fileInput.value.value = ''
}

async function submitUpload(): Promise<void> {
  uploadError.value = ''
  uploadMessage.value = ''
  if (!selectedFile.value) {
    uploadError.value = '请先选择文件'
    return
  }
  const title = uploadForm.title.trim()
  const province = uploadForm.province.trim()
  const artCategory = uploadForm.art_category.trim()
  const batch = uploadForm.batch.trim()
  const year = Number(uploadForm.year)
  if (!title || !province || !artCategory || !batch) {
    uploadError.value = '标题、省份、科类、批次均为必填'
    return
  }
  if (!Number.isInteger(year) || year < 2000 || year > 2100) {
    uploadError.value = '年份需在 2000~2100 之间'
    return
  }
  const formData = new FormData()
  formData.append('file', selectedFile.value)
  formData.append('title', title)
  formData.append('source_type', uploadForm.source_type)
  formData.append('year', String(year))
  formData.append('province', province)
  formData.append('art_category', artCategory)
  formData.append('batch', batch)
  formData.append('doc_type', uploadForm.doc_type)

  uploading.value = true
  try {
    const job = await uploadKnowledge(formData)
    uploadMessage.value = `已提交：${job.title}（doc_id: ${job.doc_id}）`
    hadActive = true
    clearFile()
    uploadForm.title = ''
    await loadJobs()
  } catch (error) {
    if (isAuthError(error)) return
    uploadError.value = errorText(error)
  } finally {
    uploading.value = false
  }
}

/* ------------------------------------------------------------------ */
/* 删除与检索测试                                                       */
/* ------------------------------------------------------------------ */

async function removeDocument(doc: KnowledgeDocumentItem): Promise<void> {
  const confirmed = window.confirm(
    `确定删除《${doc.title}》吗？\n\n` +
      `将删除本地分块与 Qdrant 向量；若源文件在 data/uploads 下也会一并删除。\n` +
      `已有语料（种子/湖南摘要）删除后需重新 --rebuild 才会恢复。\n\n` +
      `doc_id: ${doc.doc_id}`,
  )
  if (!confirmed) return
  deletingId.value = doc.doc_id
  docsError.value = ''
  try {
    await deleteKnowledgeDocument(doc.doc_id)
    await Promise.all([loadDocuments(), loadStats(), loadJobs()])
  } catch (error) {
    if (isAuthError(error)) return
    docsError.value = errorText(error)
  } finally {
    deletingId.value = ''
  }
}

async function runSearch(): Promise<void> {
  const query = searchQuery.value.trim()
  if (!query) {
    searchError.value = '请输入检索词'
    return
  }
  searching.value = true
  searchError.value = ''
  searchDone.value = false
  try {
    const response = await searchKnowledge(query, searchK.value)
    searchResults.value = response.results
    searchDone.value = true
  } catch (error) {
    if (isAuthError(error)) return
    searchError.value = errorText(error)
    searchResults.value = []
  } finally {
    searching.value = false
  }
}

/* ------------------------------------------------------------------ */
/* 管理员登录与生命周期                                                 */
/* ------------------------------------------------------------------ */

async function checkAuth(): Promise<void> {
  try {
    const me = await fetchAdminMe()
    if (me.authenticated) {
      adminUser.value = me.username || 'admin'
      loginError.value = ''
      await refreshAll()
    } else {
      adminUser.value = ''
    }
  } catch {
    adminUser.value = ''
  } finally {
    adminChecked.value = true
  }
}

async function handleLogin(): Promise<void> {
  loginError.value = ''
  const username = loginUsername.value.trim()
  if (!username || !loginPassword.value) {
    loginError.value = '请输入账号和密码'
    return
  }
  loggingIn.value = true
  try {
    const result = await adminLogin(username, loginPassword.value)
    adminUser.value = result.username || username
    loginPassword.value = ''
    await refreshAll()
  } catch (error) {
    loginError.value = errorText(error)
  } finally {
    loggingIn.value = false
  }
}

async function handleLogout(): Promise<void> {
  try {
    await adminLogout()
  } catch {
    /* 退出失败也清理本地登录态 */
  }
  adminUser.value = ''
  loginPassword.value = ''
  loginError.value = ''
  stats.value = null
  jobs.value = []
  documents.value = []
}

onMounted(async () => {
  await checkAuth()
  pollTimer = window.setInterval(() => {
    void tick()
  }, 2000)
})

onBeforeUnmount(() => {
  if (pollTimer !== null) {
    window.clearInterval(pollTimer)
    pollTimer = null
  }
})
</script>

<template>
  <div class="admin-shell">
    <header class="admin-header">
      <div>
        <p class="eyebrow">管理端</p>
        <h1>知识库管理</h1>
        <p class="sub">
          上传 md / txt 文档，自动切分、向量化并写入 RAG（本地 SQLite + Qdrant）。
          元数据全部必填；同名文件每次上传都会生成新的 doc_id，不覆盖旧版本。
        </p>
      </div>
      <nav class="admin-nav" aria-label="页面导航">
        <span v-if="adminUser" class="admin-user">管理员：{{ adminUser }}</span>
        <button v-if="adminUser" class="nav-btn" type="button" @click="handleLogout">
          退出登录
        </button>
        <RouterLink class="nav-link" to="/admin/knowledge">知识库</RouterLink>
        <RouterLink class="nav-link" to="/">返回用户端</RouterLink>
      </nav>
    </header>

    <p v-if="!adminChecked" class="login-hint">正在校验登录状态…</p>

    <section v-else-if="!adminUser" class="card login-card" aria-label="管理员登录">
      <header class="card-head">
        <h2>管理员登录</h2>
        <p>知识库上传、删除与检索管理仅限管理员访问，请使用账号密码登录。</p>
      </header>
      <form class="login-form" @submit.prevent="handleLogin">
        <label class="login-field">
          <span>账号</span>
          <input
            v-model.trim="loginUsername"
            type="text"
            autocomplete="username"
            autocapitalize="off"
            spellcheck="false"
            required
          />
        </label>
        <label class="login-field">
          <span>密码</span>
          <input
            v-model="loginPassword"
            type="password"
            autocomplete="current-password"
            required
          />
        </label>
        <p v-if="loginError" class="error-text">{{ loginError }}</p>
        <button class="login-submit" type="submit" :disabled="loggingIn">
          {{ loggingIn ? '登录中…' : '登录' }}
        </button>
      </form>
    </section>

    <section v-show="!!adminUser" class="stats-grid" aria-label="知识库状态">
      <article v-for="card in statCards" :key="card.label" class="stat-card">
        <p class="stat-label">{{ card.label }}</p>
        <strong class="stat-value">{{ card.value }}</strong>
        <p class="stat-hint">{{ card.hint }}</p>
      </article>
      <p v-if="statsError" class="error-text">状态获取失败：{{ statsError }}</p>
    </section>

    <div v-show="!!adminUser" class="admin-grid">
      <div class="left-col">
        <!-- 上传 -->
        <section class="card">
          <header class="card-head">
            <h2>上传文档</h2>
            <p>仅支持 .md / .markdown / .txt（UTF-8，≤ 5MB），每次上传生成新的 doc_id。</p>
          </header>

          <div
            class="dropzone"
            :class="{ dragging }"
            role="button"
            tabindex="0"
            @click="pickFile"
            @keydown.enter.prevent="pickFile"
            @dragover.prevent="dragging = true"
            @dragleave.prevent="dragging = false"
            @drop.prevent="handleDrop"
          >
            <input
              ref="fileInput"
              type="file"
              :accept="FILE_ACCEPT"
              hidden
              @change="handleFileChange"
            />
            <template v-if="selectedFile">
              <strong>{{ selectedFile.name }}</strong>
              <span>{{ (selectedFile.size / 1024).toFixed(1) }} KB · 点击可重新选择</span>
            </template>
            <template v-else>
              <strong>点击选择或拖拽文件到这里</strong>
              <span>支持 .md / .markdown / .txt</span>
            </template>
          </div>

          <form class="meta-form" @submit.prevent="submitUpload">
            <label class="full-row">
              标题 *
              <input
                v-model="uploadForm.title"
                type="text"
                required
                maxlength="200"
                placeholder="例如：湖南 2026 年艺术类投档线说明"
              />
            </label>
            <label>
              来源类型 *
              <select v-model="uploadForm.source_type" required>
                <option v-for="item in SOURCE_TYPES" :key="item.value" :value="item.value">
                  {{ item.label }}
                </option>
              </select>
            </label>
            <label>
              年份 *
              <input v-model.number="uploadForm.year" type="number" min="2000" max="2100" required />
            </label>
            <label>
              省份 *
              <input v-model="uploadForm.province" type="text" required placeholder="湖南 / 全国 / 通用" />
            </label>
            <label>
              科类 *
              <input
                v-model="uploadForm.art_category"
                type="text"
                required
                placeholder="美术与设计类 / 通用"
              />
            </label>
            <label>
              批次 *
              <input
                v-model="uploadForm.batch"
                type="text"
                required
                placeholder="本科提前批 / 本科批 / 高职专科批 / 通用"
              />
            </label>
            <label>
              文档类型 *
              <select v-model="uploadForm.doc_type" required>
                <option v-for="item in DOC_TYPES" :key="item.value" :value="item.value">
                  {{ item.label }}
                </option>
              </select>
            </label>
            <p class="form-hint full-row">
              只有「来源类型 = 官方数据」的文档会参与按年份过滤；通用资料请把省份/科类/批次填「通用」或「全国」。
            </p>
            <div class="form-actions full-row">
              <button class="primary-btn" type="submit" :disabled="uploading">
                {{ uploading ? '正在提交…' : '上传并入库' }}
              </button>
            </div>
            <p v-if="uploadError" class="error-text full-row">{{ uploadError }}</p>
            <p v-if="uploadMessage" class="ok-text full-row">{{ uploadMessage }}</p>
          </form>
        </section>

        <!-- 任务 -->
        <section class="card">
          <header class="card-head row">
            <div>
              <h2>上传任务</h2>
              <p>embedding 较慢，任务在后台串行执行；页面每 2 秒刷新。</p>
            </div>
            <span v-if="activeJobs > 0" class="status status-running">{{ activeJobs }} 个进行中</span>
          </header>
          <p v-if="jobsError" class="error-text">{{ jobsError }}</p>
          <p v-if="jobs.length === 0" class="empty">暂无任务</p>
          <ul v-else class="job-list">
            <li v-for="job in jobs" :key="job.job_id" class="job-item">
              <div class="job-head">
                <strong class="job-title">{{ job.title || job.file_name }}</strong>
                <span class="status" :class="`status-${job.status}`">{{ statusLabel(job.status) }}</span>
              </div>
              <p class="job-meta">
                {{ job.stage }} · {{ job.chunks }} 块 · {{ prettyTime(job.created_at) }}
              </p>
              <p class="job-meta mono">{{ job.doc_id }}</p>
              <p v-if="job.message" class="job-meta">{{ job.message }}</p>
              <p v-if="job.error" class="error-text">{{ job.error }}</p>
              <p v-if="job.warning" class="warn-text">{{ job.warning }}</p>
            </li>
          </ul>
        </section>
      </div>

      <div class="right-col">
        <!-- 文档列表 -->
        <section class="card">
          <header class="card-head row">
            <div>
              <h2>文档列表</h2>
              <p>共 {{ documents.length }} 篇（筛选后 {{ filteredDocuments.length }} 篇）</p>
            </div>
            <input
              v-model="docQuery"
              class="filter-input"
              type="search"
              placeholder="筛选标题 / doc_id / 年份 / 省份…"
            />
          </header>
          <p v-if="docsError" class="error-text">{{ docsError }}</p>
          <div class="table-wrap">
            <table class="doc-table">
              <thead>
                <tr>
                  <th>标题 / doc_id</th>
                  <th>元数据</th>
                  <th>分块</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="doc in filteredDocuments" :key="doc.doc_id">
                  <td>
                    <strong>{{ doc.title }}</strong>
                    <p class="mono">{{ doc.doc_id }}</p>
                    <p class="file-name">{{ docFileLabel(doc) }}</p>
                  </td>
                  <td>
                    <div class="tag-row">
                      <span class="tag">{{ sourceTypeLabel(metaString(doc, 'source_type')) }}</span>
                      <span class="tag">{{ metaString(doc, 'province') }}</span>
                      <span class="tag">{{ metaString(doc, 'year') }} 年</span>
                      <span class="tag">{{ metaString(doc, 'art_category') }}</span>
                      <span class="tag">{{ metaString(doc, 'batch') }}</span>
                    </div>
                    <p class="file-name">
                      {{ docTypeLabel(metaString(doc, 'doc_type')) }} ·
                      {{ doc.vectorized }}/{{ doc.chunks }} 已向量化
                    </p>
                  </td>
                  <td class="num-cell">{{ doc.chunks }}</td>
                  <td>
                    <button
                      class="danger-btn"
                      type="button"
                      :disabled="deletingId === doc.doc_id"
                      @click="removeDocument(doc)"
                    >
                      {{ deletingId === doc.doc_id ? '删除中…' : '删除' }}
                    </button>
                  </td>
                </tr>
                <tr v-if="!docsLoading && filteredDocuments.length === 0">
                  <td colspan="4" class="empty">没有匹配的文档</td>
                </tr>
              </tbody>
            </table>
            <p v-if="docsLoading" class="empty">加载中…</p>
          </div>
        </section>

        <!-- 检索测试 -->
        <section class="card">
          <header class="card-head">
            <h2>检索测试</h2>
            <p>走当前 RAG 链路：hybrid（向量 + BM25，RRF）→ 宽松元数据过滤 → 返回命中。</p>
          </header>
          <form class="search-form" @submit.prevent="runSearch">
            <input
              v-model="searchQuery"
              type="search"
              placeholder="例如：湖南 2026 美术 投档线"
              aria-label="检索词"
            />
            <select v-model.number="searchK" aria-label="返回数量">
              <option v-for="n in [3, 5, 8, 10]" :key="n" :value="n">top {{ n }}</option>
            </select>
            <button class="primary-btn" type="submit" :disabled="searching">
              {{ searching ? '检索中…' : '检索' }}
            </button>
          </form>
          <p v-if="searchError" class="error-text">{{ searchError }}</p>
          <ul v-if="searchResults.length" class="search-results">
            <li v-for="(item, index) in searchResults" :key="`${item.source_id}-${index}`">
              <div class="res-head">
                <strong>{{ item.title }}</strong>
                <span class="score">{{ item.score }}</span>
              </div>
              <p class="res-meta">{{ item.doc_id }} · {{ metadataSummary(item.metadata) }}</p>
              <p class="res-snippet">{{ item.snippet }}</p>
            </li>
          </ul>
          <p v-else-if="searchDone" class="empty">没有命中结果</p>
        </section>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* 全局 body 为了聊天页设置了 overflow: hidden；管理端这里必须自己成为滚动容器。
   用 position: fixed + inset: 0 + overflow-y: auto，页面内容超出视口时上下滚动。 */
.admin-shell {
  position: fixed;
  inset: 0;
  overflow-y: auto;
  overflow-x: hidden;
  -webkit-overflow-scrolling: touch;
  overscroll-behavior: contain;
  padding: 26px clamp(14px, 3vw, 44px) 64px;
  color: var(--text);
  scrollbar-width: thin;
  scrollbar-gutter: stable;
}

/* 内容限宽 1440 并居中，滚动条保持在视口最右侧 */
.admin-shell > * {
  max-width: 1440px;
  margin-left: auto;
  margin-right: auto;
}

.admin-header {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 18px;
  flex-wrap: wrap;
  margin-bottom: 20px;
}

.eyebrow {
  margin: 0 0 6px;
  font-size: 12px;
  font-weight: 700;
  letter-spacing: 0.12em;
  color: var(--coral-600);
}

.admin-header h1 {
  margin: 0;
  font-size: clamp(24px, 3vw, 32px);
  letter-spacing: -0.01em;
}

.admin-header .sub {
  margin: 8px 0 0;
  max-width: 720px;
  color: var(--text-soft);
  font-size: 13px;
  line-height: 1.7;
}

.admin-nav {
  display: flex;
  gap: 10px;
  flex-wrap: wrap;
}

.nav-link {
  display: inline-flex;
  align-items: center;
  padding: 10px 16px;
  border-radius: var(--radius-pill);
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text-soft);
  font-size: 13px;
  font-weight: 600;
  text-decoration: none;
  box-shadow: var(--shadow-soft);
  transition: var(--transition);
}

.nav-link:hover {
  border-color: var(--border-strong);
  color: var(--indigo-700);
}

.nav-link.router-link-exact-active {
  background: var(--indigo-600);
  border-color: transparent;
  color: #fff;
}

.stats-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
  gap: 14px;
  margin-bottom: 18px;
}

.stat-card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: 16px 18px;
  box-shadow: var(--shadow-soft);
}

.stat-label {
  margin: 0;
  font-size: 12px;
  color: var(--text-muted);
}

.stat-value {
  display: block;
  margin-top: 6px;
  font-size: 22px;
  letter-spacing: -0.01em;
}

.stat-hint {
  margin: 6px 0 0;
  font-size: 12px;
  color: var(--text-muted);
  word-break: break-all;
}

.admin-grid {
  display: grid;
  grid-template-columns: minmax(340px, 430px) minmax(0, 1fr);
  gap: 18px;
  align-items: start;
}

@media (max-width: 1080px) {
  .admin-grid {
    grid-template-columns: 1fr;
  }
}

.left-col,
.right-col {
  display: flex;
  flex-direction: column;
  gap: 18px;
  min-width: 0;
}

.card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  box-shadow: var(--shadow-card);
  padding: 20px;
}

.card-head h2 {
  margin: 0;
  font-size: 18px;
}

.card-head p {
  margin: 5px 0 0;
  color: var(--text-muted);
  font-size: 12px;
  line-height: 1.6;
}

.card-head.row {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  align-items: flex-start;
  flex-wrap: wrap;
}

.dropzone {
  margin-top: 14px;
  padding: 22px 16px;
  border: 1.5px dashed var(--border-strong);
  border-radius: var(--radius-sm);
  background: var(--surface-2);
  display: flex;
  flex-direction: column;
  gap: 6px;
  align-items: center;
  text-align: center;
  cursor: pointer;
  transition: var(--transition);
}

.dropzone:hover,
.dropzone.dragging {
  border-color: var(--indigo-500);
  background: var(--indigo-100);
}

.dropzone strong {
  font-size: 14px;
}

.dropzone span {
  font-size: 12px;
  color: var(--text-muted);
}

.meta-form {
  margin-top: 14px;
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 12px;
}

.meta-form .full-row {
  grid-column: 1 / -1;
}

.meta-form label {
  display: flex;
  flex-direction: column;
  gap: 6px;
  font-size: 12px;
  font-weight: 600;
  color: var(--text-soft);
}

.meta-form input,
.meta-form select,
.search-form input,
.search-form select,
.filter-input {
  font: inherit;
  font-weight: 400;
  padding: 9px 10px;
  border-radius: 10px;
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text);
}

.meta-form input:focus,
.meta-form select:focus,
.search-form input:focus,
.search-form select:focus,
.filter-input:focus {
  outline: 2px solid var(--indigo-200);
  border-color: var(--indigo-500);
}

.form-hint {
  margin: 0;
  font-size: 12px;
  color: var(--text-muted);
  line-height: 1.6;
}

.form-actions {
  display: flex;
  justify-content: flex-start;
}

.primary-btn {
  padding: 10px 18px;
  border: none;
  border-radius: var(--radius-pill);
  background: var(--indigo-600);
  color: #fff;
  font: inherit;
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
  box-shadow: var(--shadow-soft);
  transition: var(--transition);
}

.primary-btn:hover:not(:disabled) {
  background: var(--indigo-700);
}

.primary-btn:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.danger-btn {
  padding: 6px 12px;
  border-radius: 999px;
  border: 1px solid rgba(217, 63, 92, 0.35);
  background: var(--tone-chong-soft);
  color: var(--tone-danger);
  font: inherit;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  white-space: nowrap;
}

.danger-btn:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.error-text {
  margin: 0;
  color: var(--tone-danger);
  font-size: 12px;
  line-height: 1.6;
  word-break: break-word;
}

.ok-text {
  margin: 0;
  color: var(--tone-bao);
  font-size: 12px;
  line-height: 1.6;
  word-break: break-word;
}

.warn-text {
  margin: 0;
  color: var(--tone-wen);
  font-size: 12px;
  line-height: 1.6;
}

.empty {
  margin: 12px 0;
  text-align: center;
  color: var(--text-muted);
  font-size: 13px;
}

.job-list {
  list-style: none;
  margin: 14px 0 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 10px;
  max-height: 420px;
  overflow-y: auto;
}

.job-item {
  padding: 11px 12px;
  border: 1px solid var(--border);
  border-radius: 12px;
  background: var(--surface-2);
}

.job-head {
  display: flex;
  justify-content: space-between;
  gap: 10px;
  align-items: center;
}

.job-title {
  font-size: 13px;
  word-break: break-word;
}

.job-meta {
  margin: 4px 0 0;
  font-size: 12px;
  color: var(--text-muted);
  line-height: 1.5;
  word-break: break-word;
}

.status {
  flex: none;
  font-size: 11px;
  padding: 3px 9px;
  border-radius: 999px;
  background: var(--surface-3);
  color: var(--text-soft);
}

.status-done {
  background: var(--tone-bao-soft);
  color: var(--tone-bao);
}

.status-failed {
  background: var(--tone-chong-soft);
  color: var(--tone-danger);
}

.status-running,
.status-queued {
  background: var(--tone-wen-soft);
  color: var(--tone-wen);
}

.filter-input {
  min-width: 210px;
  max-width: 100%;
}

.table-wrap {
  margin-top: 14px;
  overflow: auto;
  max-height: 520px;
}

.doc-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}

.doc-table th {
  position: sticky;
  top: 0;
  z-index: 1;
  padding: 9px 10px;
  text-align: left;
  font-size: 12px;
  font-weight: 600;
  color: var(--text-muted);
  background: var(--surface);
  border-bottom: 1px solid var(--border);
  white-space: nowrap;
}

.doc-table td {
  padding: 11px 10px;
  vertical-align: top;
  border-bottom: 1px solid var(--border);
}

.doc-table tbody tr:last-child td {
  border-bottom: none;
}

.doc-table .num-cell {
  font-family: var(--font-mono);
  color: var(--text-soft);
}

.mono {
  margin: 4px 0 0;
  font-family: var(--font-mono);
  font-size: 11px;
  color: var(--text-muted);
  word-break: break-all;
  line-height: 1.5;
}

.file-name {
  margin: 4px 0 0;
  font-size: 12px;
  color: var(--text-muted);
  word-break: break-word;
  line-height: 1.5;
}

.tag-row {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

.tag {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 999px;
  background: var(--surface-3);
  color: var(--text-soft);
  font-size: 11px;
  white-space: nowrap;
}

.search-form {
  margin-top: 14px;
  display: flex;
  gap: 10px;
  flex-wrap: wrap;
}

.search-form input {
  flex: 1;
  min-width: 200px;
}

.search-results {
  list-style: none;
  margin: 14px 0 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.search-results li {
  padding: 12px;
  border: 1px solid var(--border);
  border-radius: 12px;
  background: var(--surface-2);
}

.res-head {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  align-items: baseline;
}

.res-head strong {
  font-size: 14px;
}

.score {
  flex: none;
  font-family: var(--font-mono);
  font-weight: 700;
  font-size: 12px;
  color: var(--indigo-600);
}

.res-meta {
  margin: 4px 0 0;
  font-size: 12px;
  color: var(--text-muted);
  word-break: break-all;
}

.res-snippet {
  margin: 6px 0 0;
  font-size: 13px;
  line-height: 1.65;
  color: var(--text-soft);
  white-space: pre-wrap;
  word-break: break-word;
}

.admin-user {
  display: inline-flex;
  align-items: center;
  font-size: 12px;
  color: var(--text-muted);
}

.nav-btn {
  display: inline-flex;
  align-items: center;
  padding: 10px 16px;
  border-radius: var(--radius-pill);
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text-soft);
  font: inherit;
  font-size: 13px;
  cursor: pointer;
}

.nav-btn:hover {
  border-color: var(--border-strong);
  color: var(--indigo-700);
}

.login-hint {
  margin: 28px 0;
  text-align: center;
  color: var(--text-muted);
  font-size: 13px;
}

.login-card {
  max-width: 460px;
  margin: 28px auto;
}

.login-form {
  display: flex;
  flex-direction: column;
  gap: 14px;
  margin-top: 18px;
}

.login-field {
  display: flex;
  flex-direction: column;
  gap: 6px;
  font-size: 13px;
  color: var(--text-soft);
}

.login-field input {
  width: 100%;
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface-2);
  color: var(--text);
  font: inherit;
  font-size: 14px;
}

.login-field input:focus {
  outline: 2px solid var(--indigo-300);
  outline-offset: 1px;
}

.login-submit {
  align-self: flex-start;
  padding: 10px 22px;
  border: none;
  border-radius: var(--radius-pill);
  background: var(--indigo-600);
  color: #fff;
  font: inherit;
  font-size: 14px;
  font-weight: 600;
  cursor: pointer;
}

.login-submit:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

@media (max-width: 640px) {
  .meta-form {
    grid-template-columns: 1fr;
  }
}
</style>
