/**
 * localStorage 持久化工具与考生画像草稿（表单 ↔ 后端画像字段）转换。
 * 键名：art-mentor:profile / art-mentor:session
 */

import { FALLBACK_OPTIONS, STORAGE_KEYS } from '@/types'
import type { MetaOptions, StudentProfile } from '@/types'

/** 表单草稿：全部为字符串，便于 v-model 绑定 */
export interface ProfileDraft {
  /** 用户昵称（仅本地个性化展示，不随考生画像发送） */
  name: string
  /** 用户头像 data URL（仅本地展示） */
  avatar: string
  province: string
  category: string
  culture_score: string
  province_score: string
  rank: string
  preferred_majors: string
  preferred_cities: string
  priority: string
}

export interface SessionDraft {
  userId: string
  threadId: string
}

export const EMPTY_PROFILE_DRAFT: ProfileDraft = {
  name: '',
  avatar: '',
  province: '',
  category: '',
  culture_score: '',
  province_score: '',
  rank: '',
  preferred_majors: '',
  preferred_cities: '',
  priority: '',
}

function safeParse<T>(raw: string | null): T | null {
  if (!raw) return null
  try {
    return JSON.parse(raw) as T
  } catch {
    return null
  }
}

function toStringList(value: unknown): string {
  if (Array.isArray(value)) {
    return value
      .map((item) => String(item ?? '').trim())
      .filter(Boolean)
      .join('、')
  }
  if (typeof value === 'string') return value
  return ''
}

function toNumberString(value: unknown): string {
  if (typeof value === 'number' && Number.isFinite(value)) return String(value)
  if (typeof value === 'string') return value.trim()
  return ''
}

/** 后端画像 → 表单草稿 */
export function profileToDraft(profile: StudentProfile | null | undefined): ProfileDraft {
  if (!profile) return { ...EMPTY_PROFILE_DRAFT }
  return {
    name: typeof profile.name === 'string' ? profile.name : '',
    avatar: typeof profile.avatar === 'string' ? profile.avatar : '',
    province: typeof profile.province === 'string' ? profile.province : '',
    category: typeof profile.category === 'string' ? profile.category : '',
    culture_score: toNumberString(profile.culture_score),
    province_score: toNumberString(profile.province_score),
    rank: toNumberString(profile.rank),
    preferred_majors: toStringList(profile.preferred_majors),
    preferred_cities: toStringList(profile.preferred_cities),
    priority: typeof profile.priority === 'string' ? profile.priority : '',
  }
}

/** 把「视觉传达设计、环境设计」这类输入切成数组 */
export function splitList(value: string): string[] {
  return value
    .split(/[、,，;；/\s]+/)
    .map((item) => item.trim())
    .filter(Boolean)
}

function toNumberOrNull(value: string): number | null {
  const trimmed = value.trim()
  if (!trimmed) return null
  const parsed = Number(trimmed)
  return Number.isFinite(parsed) ? parsed : null
}

/** 表单草稿 → 后端画像（空字段不下发） */
export function draftToProfile(draft: ProfileDraft): StudentProfile {
  const profile: StudentProfile = {}
  if (draft.province.trim()) profile.province = draft.province.trim()
  if (draft.category.trim()) profile.category = draft.category.trim()
  const culture = toNumberOrNull(draft.culture_score)
  if (culture !== null) profile.culture_score = culture
  const provinceScore = toNumberOrNull(draft.province_score)
  if (provinceScore !== null) profile.province_score = provinceScore
  const rank = toNumberOrNull(draft.rank)
  if (rank !== null) profile.rank = rank
  const majors = splitList(draft.preferred_majors)
  if (majors.length > 0) profile.preferred_majors = majors
  const cities = splitList(draft.preferred_cities)
  if (cities.length > 0) profile.preferred_cities = cities
  if (draft.priority.trim()) profile.priority = draft.priority.trim()
  return profile
}

/**
 * 用后端识别出的画像**补齐**表单里还空着的字段。
 * 只填空、不覆盖用户已填写的内容，因此用户清空字段也不会被后端值反复回填。
 */
export function mergeProfileIntoDraft(
  draft: ProfileDraft,
  incoming: StudentProfile | null | undefined,
): ProfileDraft {
  const patch = profileToDraft(incoming)
  const merged: ProfileDraft = { ...draft }
  for (const key of Object.keys(patch) as Array<keyof ProfileDraft>) {
    if (!draft[key]?.trim() && patch[key]?.trim()) merged[key] = patch[key]
  }
  return merged
}

/* ------------------------------------------------------------------ */
/* localStorage                                                        */
/* ------------------------------------------------------------------ */

export function loadProfileDraft(): ProfileDraft {
  if (typeof localStorage === 'undefined') return { ...EMPTY_PROFILE_DRAFT }
  const stored = safeParse<Partial<ProfileDraft>>(localStorage.getItem(STORAGE_KEYS.profile))
  if (!stored) return { ...EMPTY_PROFILE_DRAFT }
  return { ...EMPTY_PROFILE_DRAFT, ...stored }
}

export function saveProfileDraft(draft: ProfileDraft): void {
  if (typeof localStorage === 'undefined') return
  try {
    localStorage.setItem(STORAGE_KEYS.profile, JSON.stringify(draft))
  } catch {
    /* 隐私模式或配额不足，忽略 */
  }
}

function newDeviceUserId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return `dev-${crypto.randomUUID().replace(/-/g, '').slice(0, 16)}`
  }
  return `dev-${Date.now().toString(36)}${Math.random().toString(36).slice(2, 10)}`
}

function newThreadId(): string {
  return `t-${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}`
}

export function loadSession(): SessionDraft {
  const fallback: SessionDraft = {
    userId: newDeviceUserId(),
    threadId: newThreadId(),
  }
  if (typeof localStorage === 'undefined') return fallback
  const stored = safeParse<Partial<SessionDraft>>(localStorage.getItem(STORAGE_KEYS.session))
  if (!stored) {
    saveSession(fallback)
    return fallback
  }
  const session: SessionDraft = {
    userId: typeof stored.userId === 'string' && stored.userId ? stored.userId : fallback.userId,
    threadId:
      typeof stored.threadId === 'string' && stored.threadId ? stored.threadId : fallback.threadId,
  }
  if (session.userId !== stored.userId || session.threadId !== stored.threadId) {
    saveSession(session)
  }
  return session
}

export function saveSession(session: SessionDraft): void {
  if (typeof localStorage === 'undefined') return
  try {
    localStorage.setItem(STORAGE_KEYS.session, JSON.stringify(session))
  } catch {
    /* 忽略 */
  }
}

/** 合并后端返回的选项与本地兜底，保证数组非空 */
export function mergeOptions(remote: Partial<MetaOptions> | null | undefined): MetaOptions {
  const pick = (value: unknown, fallback: string[]): string[] =>
    Array.isArray(value) && value.length > 0 ? value.map((item) => String(item)) : fallback
  return {
    provinces: pick(remote?.provinces, FALLBACK_OPTIONS.provinces),
    exam_categories: pick(remote?.exam_categories, FALLBACK_OPTIONS.exam_categories),
    stages: pick(remote?.stages, FALLBACK_OPTIONS.stages),
    priorities: pick(remote?.priorities, FALLBACK_OPTIONS.priorities),
    starter_prompts: pick(remote?.starter_prompts, FALLBACK_OPTIONS.starter_prompts),
  }
}
