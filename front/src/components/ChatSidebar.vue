<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'

import { fetchOptions } from '@/api/client'
import { FALLBACK_OPTIONS } from '@/types'
import type { MetaOptions } from '@/types'
import type { ProfileDraft } from '@/utils/storage'

const props = defineProps<{
  draft: ProfileDraft
  streaming: boolean
  /** 移动端抽屉是否展开（桌面端始终显示） */
  open: boolean
}>()

const emit = defineEmits<{
  (e: 'update:draft', draft: ProfileDraft): void
  (e: 'save-profile'): void
  (e: 'new-chat'): void
  (e: 'reset-thread'): void
  (e: 'close'): void
}>()

const options = ref<MetaOptions>({ ...FALLBACK_OPTIONS })
const optionsFallback = ref(false)
const savedFlag = ref(false)
const profileOpen = ref(false)
const avatarError = ref('')

let savedTimer: number | null = null

const field =
  <K extends keyof ProfileDraft>(key: K) =>
  (event: Event) => {
    const target = event.target as HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement
    emit('update:draft', { ...props.draft, [key]: target.value })
  }

/** 画像填写完成度 */
const filledCount = computed(() => {
  const draft = props.draft
  const values = [
    draft.province,
    draft.category,
    draft.culture_score,
    draft.province_score,
    draft.rank,
    draft.preferred_majors,
    draft.preferred_cities,
    draft.priority,
  ]
  return values.filter((value) => value.trim()).length
})

const avatarInitials = computed(() => {
  const name = props.draft.name.trim()
  return (name ? name.slice(0, 1) : props.draft.province.slice(0, 1)) || '你'
})

const profileTitle = computed(() => {
  const name = props.draft.name.trim()
  if (name) return name
  const { province, category } = props.draft
  return province && category ? `${province} · ${category}` : '完善个人资料'
})

const scoreLine = computed(() => {
  const culture = props.draft.culture_score || '—'
  const art = props.draft.province_score || '—'
  return `文化 ${culture} · 统考 ${art}`
})

async function loadMeta() {
  try {
    const remote = await fetchOptions()
    options.value = {
      provinces: remote.provinces?.length ? remote.provinces : FALLBACK_OPTIONS.provinces,
      exam_categories: remote.exam_categories?.length
        ? remote.exam_categories
        : FALLBACK_OPTIONS.exam_categories,
      stages: remote.stages?.length ? remote.stages : FALLBACK_OPTIONS.stages,
      priorities: remote.priorities?.length ? remote.priorities : FALLBACK_OPTIONS.priorities,
      starter_prompts: remote.starter_prompts?.length
        ? remote.starter_prompts
        : FALLBACK_OPTIONS.starter_prompts,
    }
    optionsFallback.value = false
  } catch {
    options.value = { ...FALLBACK_OPTIONS }
    optionsFallback.value = true
  }
}

function openProfile() {
  profileOpen.value = true
}

function closeProfile() {
  profileOpen.value = false
}

function handleSave() {
  emit('save-profile')
  profileOpen.value = false
  savedFlag.value = true
  if (savedTimer !== null) window.clearTimeout(savedTimer)
  savedTimer = window.setTimeout(() => {
    savedFlag.value = false
  }, 2200)
}

function readAvatarFile(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onerror = () => reject(new Error('读取图片失败'))
    reader.onload = () => {
      const image = new Image()
      image.onerror = () => reject(new Error('无法解析这张图片'))
      image.onload = () => {
        const width = image.naturalWidth || image.width
        const height = image.naturalHeight || image.height
        const side = Math.min(width, height)
        if (!side) {
          reject(new Error('图片尺寸无效'))
          return
        }
        const size = 256
        const canvas = document.createElement('canvas')
        canvas.width = size
        canvas.height = size
        const context = canvas.getContext('2d')
        if (!context) {
          reject(new Error('当前浏览器不支持图片处理'))
          return
        }
        const sx = (width - side) / 2
        const sy = (height - side) / 2
        context.fillStyle = '#ffffff'
        context.fillRect(0, 0, size, size)
        context.drawImage(image, sx, sy, side, side, 0, 0, size, size)
        resolve(canvas.toDataURL('image/jpeg', 0.86))
      }
      image.src = String(reader.result || '')
    }
    reader.readAsDataURL(file)
  })
}

async function handleAvatarChange(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  avatarError.value = ''
  if (!file) return
  if (!['image/png', 'image/jpeg', 'image/webp'].includes(file.type)) {
    avatarError.value = '仅支持 JPG / PNG / WebP 图片'
    return
  }
  if (file.size > 2 * 1024 * 1024) {
    avatarError.value = '图片不能超过 2MB'
    return
  }
  try {
    const avatar = await readAvatarFile(file)
    emit('update:draft', { ...props.draft, avatar })
  } catch (error) {
    avatarError.value = error instanceof Error ? error.message : '头像处理失败'
  }
}

function clearAvatar() {
  avatarError.value = ''
  emit('update:draft', { ...props.draft, avatar: '' })
}

function onKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape' && profileOpen.value) {
    closeProfile()
  }
}

onMounted(() => {
  void loadMeta()
  window.addEventListener('keydown', onKeydown)
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKeydown)
  if (savedTimer !== null) window.clearTimeout(savedTimer)
})
</script>

<template>
  <aside class="rm-sidebar" :class="{ open }" aria-label="会话与考生画像侧栏">
    <!-- 顶栏：品牌 + 关闭（移动端） -->
    <div class="rm-sidebar-head">
      <div class="rm-brand">
        <span class="rm-brand-mark" aria-hidden="true">鲸</span>
        <div class="rm-brand-text">
          <strong>鲸导师</strong>
          <span>Whale Mentor</span>
        </div>
      </div>
      <button
        class="rm-icon-btn rm-sidebar-close"
        type="button"
        aria-label="收起侧栏"
        @click="emit('close')"
      >
        ×
      </button>
    </div>

    <button
      class="rm-new-btn"
      type="button"
      aria-label="新建会话"
      :disabled="streaming"
      @click="emit('new-chat')"
    >
      <span class="rm-plus" aria-hidden="true">＋</span>
      新对话
    </button>

    <div class="rm-sidebar-body">
      <p class="rm-section-label">当前会话</p>
      <div class="rm-session-item">
        <span class="rm-session-dot" aria-hidden="true"></span>
        <span class="rm-session-name">志愿填报会话</span>
      </div>
      <button
        class="rm-text-btn"
        type="button"
        aria-label="清空当前会话记忆"
        :disabled="streaming"
        @click="emit('reset-thread')"
      >
        清空当前会话
      </button>
    </div>

    <!-- 左下角：考生画像入口 -->
    <div class="rm-sidebar-foot">
      <button
        class="rm-profile-card"
        type="button"
        aria-label="编辑个人资料与考生画像"
        @click="openProfile"
      >
        <span class="rm-avatar" aria-hidden="true">
          <img v-if="draft.avatar" :src="draft.avatar" alt="" />
          <template v-else>{{ avatarInitials }}</template>
        </span>
        <span class="rm-profile-text">
          <strong>{{ profileTitle }}</strong>
          <span>{{ scoreLine }}</span>
        </span>
        <span class="rm-profile-edit">{{ savedFlag ? '已保存' : '编辑' }}</span>
      </button>
      <p class="rm-foot-hint">{{ filledCount }}/8 项已填写 · 点击编辑资料</p>
    </div>
  </aside>

  <!-- 画像编辑：弹窗（桌面居中 / 移动端底部抽屉） -->
  <Teleport to="body">
    <div v-if="profileOpen" class="rm-modal-mask" @click.self="closeProfile">
      <div
        class="rm-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="rm-profile-title"
      >
        <header class="rm-modal-head">
          <div>
            <h2 id="rm-profile-title">个人资料与考生画像</h2>
            <p>头像、昵称与画像保存在本机浏览器；考生画像会随每次提问发送给后端。</p>
          </div>
          <button class="rm-icon-btn" type="button" aria-label="关闭画像弹窗" @click="closeProfile">
            ×
          </button>
        </header>

        <div class="rm-modal-body">
          <div class="rm-identity">
            <div class="rm-avatar-preview" aria-hidden="true">
              <img v-if="draft.avatar" :src="draft.avatar" alt="" />
              <span v-else>{{ avatarInitials }}</span>
            </div>
            <div class="rm-identity-fields">
              <label class="rm-field" for="pf-name">
                昵称
                <input
                  id="pf-name"
                  class="rm-input"
                  type="text"
                  maxlength="24"
                  placeholder="怎么称呼你？如 小林"
                  :value="draft.name"
                  aria-label="昵称"
                  @input="field('name')($event)"
                />
              </label>
              <div class="rm-avatar-actions">
                <label class="rm-upload-btn" for="pf-avatar">上传头像</label>
                <input
                  id="pf-avatar"
                  class="rm-file-input"
                  type="file"
                  accept="image/png,image/jpeg,image/webp"
                  @change="handleAvatarChange"
                />
                <button
                  v-if="draft.avatar"
                  class="rm-link-btn"
                  type="button"
                  @click="clearAvatar"
                >
                  移除头像
                </button>
                <span class="rm-avatar-hint">JPG / PNG / WebP，不超过 2MB</span>
              </div>
              <p v-if="avatarError" class="rm-error">{{ avatarError }}</p>
            </div>
          </div>

          <div class="rm-form-row">
            <label class="rm-field" for="pf-province">
              省份
              <select
                id="pf-province"
                class="rm-select"
                :value="draft.province"
                aria-label="考生所在省份"
                @change="field('province')($event)"
              >
                <option value="">请选择</option>
                <option v-for="item in options.provinces" :key="item" :value="item">{{ item }}</option>
              </select>
            </label>
            <label class="rm-field" for="pf-category">
              科类
              <select
                id="pf-category"
                class="rm-select"
                :value="draft.category"
                aria-label="考生科类"
                @change="field('category')($event)"
              >
                <option value="">请选择</option>
                <option v-for="item in options.exam_categories" :key="item" :value="item">
                  {{ item }}
                </option>
              </select>
            </label>
          </div>

          <div class="rm-form-row">
            <label class="rm-field" for="pf-culture">
              文化分
              <input
                id="pf-culture"
                class="rm-input"
                type="number"
                inputmode="numeric"
                min="0"
                max="750"
                placeholder="如 480"
                :value="draft.culture_score"
                aria-label="文化课分数"
                @input="field('culture_score')($event)"
              />
            </label>
            <label class="rm-field" for="pf-province-score">
              统考分
              <input
                id="pf-province-score"
                class="rm-input"
                type="number"
                inputmode="numeric"
                min="0"
                placeholder="如 235"
                :value="draft.province_score"
                aria-label="省统考分数"
                @input="field('province_score')($event)"
              />
            </label>
          </div>

          <label class="rm-field" for="pf-rank">
            全省位次
            <input
              id="pf-rank"
              class="rm-input"
              type="number"
              inputmode="numeric"
              min="1"
              placeholder="如 12000（位次越准，梯度越稳）"
              :value="draft.rank"
              aria-label="全省位次"
              @input="field('rank')($event)"
            />
          </label>

          <label class="rm-field" for="pf-majors">
            意向专业
            <input
              id="pf-majors"
              class="rm-input"
              type="text"
              placeholder="多个用、分隔，如 视觉传达设计、环境设计"
              :value="draft.preferred_majors"
              aria-label="意向专业"
              @input="field('preferred_majors')($event)"
            />
          </label>

          <label class="rm-field" for="pf-cities">
            意向城市
            <input
              id="pf-cities"
              class="rm-input"
              type="text"
              placeholder="多个用、分隔，如 杭州、成都"
              :value="draft.preferred_cities"
              aria-label="意向城市"
              @input="field('preferred_cities')($event)"
            />
          </label>

          <label class="rm-field" for="pf-priority">
            优先策略
            <select
              id="pf-priority"
              class="rm-select"
              :value="draft.priority"
              aria-label="志愿填报优先策略"
              @change="field('priority')($event)"
            >
              <option value="">请选择</option>
              <option v-for="item in options.priorities" :key="item" :value="item">{{ item }}</option>
            </select>
          </label>

          <p class="rm-hint">
            头像、昵称与画像会保存在本机（localStorage）；考生画像随每次提问自动发送给后端，可随时修改。
            <template v-if="optionsFallback">（未连上后端，选项使用内置默认值）</template>
          </p>
        </div>

        <footer class="rm-modal-foot">
          <button class="rm-primary-btn" type="button" @click="handleSave">保存资料</button>
        </footer>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
/* ------------------------------------------------------------------ */
/* 侧栏（桌面常驻 / 移动端抽屉）                                         */
/* ------------------------------------------------------------------ */
.rm-sidebar {
  flex: 0 0 268px;
  width: 268px;
  height: 100%;
  min-height: 0;
  display: flex;
  flex-direction: column;
  padding: 14px 12px 12px;
  border-right: 1px solid var(--border);
  background: var(--surface-2);
}

.rm-sidebar-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 2px 4px 12px;
}

.rm-brand {
  display: flex;
  align-items: center;
  gap: 9px;
  min-width: 0;
}

.rm-brand-mark {
  width: 30px;
  height: 30px;
  flex: 0 0 auto;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: 9px;
  background: linear-gradient(135deg, var(--indigo-600), #6a4bd0);
  color: #fff;
  font-size: 14px;
  font-weight: 800;
}

.rm-brand-text {
  display: flex;
  flex-direction: column;
  line-height: 1.25;
  min-width: 0;
}

.rm-brand-text strong {
  font-size: 14px;
  font-weight: 700;
  white-space: nowrap;
}

.rm-brand-text span {
  font-size: 11px;
  color: var(--text-muted);
}

.rm-icon-btn {
  width: 32px;
  height: 32px;
  flex: 0 0 auto;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border: 1px solid transparent;
  border-radius: 9px;
  background: transparent;
  color: var(--text-soft);
  font-size: 20px;
  line-height: 1;
  cursor: pointer;
}

.rm-icon-btn:hover {
  background: var(--surface);
  border-color: var(--border);
}

.rm-sidebar-close {
  display: none;
}

.rm-new-btn {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: 12px;
  background: var(--surface);
  color: var(--text);
  font: inherit;
  font-size: 13.5px;
  font-weight: 600;
  cursor: pointer;
  box-shadow: var(--shadow-soft);
  transition: var(--transition);
}

.rm-new-btn:hover:not(:disabled) {
  border-color: var(--border-strong);
  background: var(--indigo-100);
}

.rm-new-btn:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}

.rm-plus {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 20px;
  height: 20px;
  border-radius: 6px;
  background: var(--surface-3);
  color: var(--indigo-600);
  font-size: 14px;
  font-weight: 700;
}

.rm-sidebar-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 16px 4px 8px;
  scrollbar-width: thin;
}

.rm-section-label {
  margin: 0 0 8px;
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.08em;
  color: var(--text-muted);
}

.rm-session-item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 9px 10px;
  border-radius: 10px;
  background: var(--surface);
  border: 1px solid var(--border);
  font-size: 13px;
  font-weight: 600;
}

.rm-session-dot {
  width: 7px;
  height: 7px;
  flex: 0 0 auto;
  border-radius: 50%;
  background: var(--indigo-500);
}

.rm-session-name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.rm-text-btn {
  margin-top: 10px;
  padding: 0;
  border: none;
  background: transparent;
  color: var(--text-muted);
  font: inherit;
  font-size: 12px;
  cursor: pointer;
  text-decoration: underline;
  text-underline-offset: 3px;
}

.rm-text-btn:hover:not(:disabled) {
  color: var(--indigo-700);
}

.rm-text-btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

/* 左下角画像入口 */
.rm-sidebar-foot {
  flex: 0 0 auto;
  padding-top: 8px;
  border-top: 1px solid var(--border);
}

.rm-profile-card {
  display: flex;
  align-items: center;
  gap: 9px;
  width: 100%;
  padding: 9px 10px;
  border: 1px solid var(--border);
  border-radius: 12px;
  background: var(--surface);
  color: var(--text);
  font: inherit;
  text-align: left;
  cursor: pointer;
  transition: var(--transition);
}

.rm-profile-card:hover {
  border-color: var(--border-strong);
  box-shadow: var(--shadow-soft);
}

.rm-avatar {
  width: 34px;
  height: 34px;
  flex: 0 0 auto;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: 50%;
  overflow: hidden;
  background: linear-gradient(135deg, var(--indigo-600), #6a4bd0);
  color: #fff;
  font-size: 14px;
  font-weight: 700;
}

.rm-avatar img {
  width: 100%;
  height: 100%;
  display: block;
  object-fit: cover;
}

.rm-profile-text {
  min-width: 0;
  flex: 1;
  display: flex;
  flex-direction: column;
  line-height: 1.35;
}

.rm-profile-text strong {
  font-size: 12.5px;
  font-weight: 650;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.rm-profile-text span {
  font-size: 11px;
  color: var(--text-muted);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.rm-profile-edit {
  flex: none;
  font-size: 11px;
  color: var(--indigo-600);
  font-weight: 600;
}

.rm-foot-hint {
  margin: 6px 2px 0;
  font-size: 11px;
  color: var(--text-muted);
}

/* ------------------------------------------------------------------ */
/* 画像弹窗                                                             */
/* ------------------------------------------------------------------ */
.rm-modal-mask {
  position: fixed;
  inset: 0;
  z-index: 60;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 18px;
  background: rgba(16, 19, 42, 0.46);
  backdrop-filter: blur(2px);
}

.rm-modal {
  width: 100%;
  max-width: 520px;
  max-height: min(86vh, 720px);
  display: flex;
  flex-direction: column;
  border: 1px solid var(--border);
  border-radius: 20px;
  background: var(--surface);
  box-shadow: var(--shadow-card);
  overflow: hidden;
}

.rm-modal-head {
  flex: 0 0 auto;
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  padding: 18px 18px 12px;
}

.rm-modal-head h2 {
  margin: 0;
  font-size: 18px;
}

.rm-modal-head p {
  margin: 5px 0 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-muted);
}

.rm-modal-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 4px 18px 14px;
  display: flex;
  flex-direction: column;
  gap: 11px;
  scrollbar-width: thin;
}

.rm-identity {
  display: flex;
  align-items: flex-start;
  gap: 14px;
  padding: 12px;
  border: 1px solid var(--border);
  border-radius: 14px;
  background: var(--surface-2);
}

.rm-avatar-preview {
  width: 64px;
  height: 64px;
  flex: 0 0 auto;
  display: flex;
  align-items: center;
  justify-content: center;
  border-radius: 50%;
  overflow: hidden;
  background: linear-gradient(135deg, var(--indigo-600), #6a4bd0);
  color: #fff;
  font-size: 24px;
  font-weight: 700;
}

.rm-avatar-preview img {
  width: 100%;
  height: 100%;
  display: block;
  object-fit: cover;
}

.rm-identity-fields {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.rm-avatar-actions {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  font-size: 12px;
}

.rm-file-input {
  display: none;
}

.rm-upload-btn {
  display: inline-flex;
  align-items: center;
  padding: 6px 12px;
  border: 1px solid var(--border);
  border-radius: 999px;
  background: var(--surface);
  color: var(--indigo-600);
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  transition: var(--transition);
}

.rm-upload-btn:hover {
  border-color: var(--border-strong);
  color: var(--indigo-700);
}

.rm-link-btn {
  padding: 0;
  border: none;
  background: transparent;
  color: var(--text-muted);
  font: inherit;
  font-size: 12px;
  cursor: pointer;
  text-decoration: underline;
  text-underline-offset: 2px;
}

.rm-link-btn:hover {
  color: var(--tone-danger);
}

.rm-avatar-hint {
  color: var(--text-muted);
  font-size: 11px;
}

.rm-error {
  margin: 0;
  color: var(--tone-danger);
  font-size: 12px;
}

.rm-form-row {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 10px;
}

.rm-field {
  display: flex;
  flex-direction: column;
  gap: 5px;
  font-size: 12px;
  font-weight: 600;
  color: var(--text-soft);
  min-width: 0;
}

.rm-input,
.rm-select {
  width: 100%;
  font: inherit;
  font-weight: 400;
  font-size: 13.5px;
  padding: 9px 10px;
  border: 1px solid var(--border);
  border-radius: 10px;
  background: var(--surface);
  color: var(--text);
}

.rm-input:focus,
.rm-select:focus {
  outline: 2px solid var(--indigo-200);
  border-color: var(--indigo-500);
}

.rm-hint {
  margin: 2px 0 0;
  font-size: 11.5px;
  line-height: 1.6;
  color: var(--text-muted);
}

.rm-modal-foot {
  flex: 0 0 auto;
  display: flex;
  justify-content: flex-end;
  padding: 12px 18px calc(16px + env(safe-area-inset-bottom));
  border-top: 1px solid var(--border);
  background: var(--surface);
}

.rm-primary-btn {
  padding: 10px 22px;
  border: none;
  border-radius: 999px;
  background: var(--indigo-600);
  color: #fff;
  font: inherit;
  font-size: 13.5px;
  font-weight: 600;
  cursor: pointer;
  box-shadow: var(--shadow-soft);
  transition: var(--transition);
}

.rm-primary-btn:hover {
  background: var(--indigo-700);
}

/* ------------------------------------------------------------------ */
/* 移动端：抽屉                                                         */
/* ------------------------------------------------------------------ */
@media (max-width: 900px) {
  .rm-sidebar {
    position: fixed;
    top: 0;
    bottom: 0;
    left: 0;
    z-index: 40;
    width: min(310px, 86vw);
    height: 100%;
    padding-top: calc(14px + env(safe-area-inset-top));
    padding-bottom: calc(12px + env(safe-area-inset-bottom));
    transform: translateX(-104%);
    transition: transform 0.24s ease;
    box-shadow: var(--shadow-card);
  }

  .rm-sidebar.open {
    transform: translateX(0);
  }

  .rm-sidebar-close {
    display: inline-flex;
  }

  .rm-modal-mask {
    align-items: flex-end;
    padding: 0;
  }

  .rm-modal {
    max-width: none;
    max-height: 88dvh;
    border-radius: 22px 22px 0 0;
    border-bottom: none;
  }
}

@media (max-width: 420px) {
  .rm-form-row {
    grid-template-columns: 1fr;
  }
}
</style>
