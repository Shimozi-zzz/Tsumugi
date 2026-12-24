import type {
  AppSettings,
  AppVersionInfo,
  AssetApplyPayload,
  AssetApplyResponse,
  AssetSearchResponse,
  AssetSearchStreamChunk,
  AssetSearchStreamDone,
  AssetSearchStreamMeta,
  BackupItem,
  BangumiMeResponse,
  BangumiSyncPayload,
  BangumiSyncResponse,
  BatchImportItemPayload,
  BatchImportStreamChunk,
  BatchImportStreamDone,
  BatchImportStreamMeta,
  BatchScanCandidate,
  ClearThumbsResponse,
  CollectionItem,
  CollectionItemInput,
  CollectionType,
  ConvertWebpResponse,
  DownloadTasksResponse,
  ExternalDetectResponse,
  ExternalDuplicateStrategy,
  ExternalExecuteResponse,
  ExternalImportSource,
  ExternalScanResponse,
  Game,
  GameCreatePayload,
  GameNote,
  GameUpdatePayload,
  HealthInfo,
  JourneyCollageResponse,
  LibraryBackupExportResponse,
  LibraryBackupRestoreResponse,
  MediaSaveMode,
  MetadataDetailResponse,
  MetadataSearchResponse,
  MetadataSourceKey,
  MusicSearchResponse,
  NoteType,
  PathBrowseResponse,
  PathValidateResponse,
  PickerAssetType,
  PlaySession,
  RandomBackdropResponse,
  RunningStatus,
  ScrapedGameItem,
  ScraperAggregateResponse,
  ScraperCategory,
  ScraperEnrichResponse,
  ScraperEnrichStreamChunk,
  ScraperEnrichStreamDone,
  ScraperEnrichStreamMeta,
  ScraperImportPayload,
  ScraperSearchResponse,
  ScraperSearchStreamChunk,
  ScraperSearchStreamDone,
  ScraperSearchStreamMeta,
  ScraperSettingsResponse,
  ScraperSettingsUpdatePayload,
  ScraperSourceDescriptor,
  ScraperTestResponse,
  ScreenshotItem,
  SnapshotRestoreResponse,
  StorageCleanupResponse,
  StorageUsageResponse,
  TimeLedgerResponse,
  UpdateCheckResponse,
} from '@/types'
import { consumeSseBlocks, parseSseBlock } from '@/utils/scraperStreamHelpers'

export class ApiError extends Error {
  status: number
  code?: string
  constructor(message: string, status: number, code?: string) {
    super(message)
    this.status = status
    this.code = code
  }
}

async function request<T>(url: string, options: RequestInit = {}): Promise<T> {
  const isFormData = options.body instanceof FormData
  const headers: Record<string, string> = {}
  if (!isFormData) {
    headers['Content-Type'] = 'application/json'
  }
  if (options.headers) {
    Object.assign(headers, options.headers)
  }

  const res = await fetch(url, { ...options, headers })
  if (!res.ok) {
    let detail = `请求失败 (${res.status})`
    let code: string | undefined
    try {
      const errBody = await res.json()
      if (typeof errBody?.code === 'string') {
        code = errBody.code
      }
      if (errBody?.detail) {
        detail = typeof errBody.detail === 'string' ? errBody.detail : JSON.stringify(errBody.detail)
      }
    } catch {
      // ignore json parse failure
    }
    throw new ApiError(detail, res.status, code)
  }
  return (await res.json()) as T
}

export interface SseStreamHandlers<TMeta, TChunk, TDone> {
  onMeta?: (data: TMeta) => void
  onChunk?: (data: TChunk) => void
  onDone?: (data: TDone) => void
}

async function streamSse<TMeta, TChunk, TDone>(
  url: string,
  options: RequestInit,
  handlers: SseStreamHandlers<TMeta, TChunk, TDone>,
): Promise<void> {
  const isFormData = options.body instanceof FormData
  const headers: Record<string, string> = {
    Accept: 'text/event-stream',
  }
  if (options.body && !isFormData) {
    headers['Content-Type'] = 'application/json'
  }
  if (options.headers) {
    Object.assign(headers, options.headers)
  }

  const res = await fetch(url, { ...options, headers })
  if (!res.ok) {
    let detail = `请求失败 (${res.status})`
    let code: string | undefined
    try {
      const errBody = await res.json()
      if (typeof errBody?.code === 'string') {
        code = errBody.code
      }
      if (errBody?.detail) {
        detail = typeof errBody.detail === 'string' ? errBody.detail : JSON.stringify(errBody.detail)
      }
    } catch {
      // ignore
    }
    throw new ApiError(detail, res.status, code)
  }

  if (!res.body) {
    throw new Error('浏览器不支持流式响应读取')
  }

  const reader = res.body.getReader()
  const decoder = new TextDecoder('utf-8')
  let buffer = ''

  const dispatchBlock = (rawBlock: string) => {
    const parsed = parseSseBlock(rawBlock)
    if (!parsed) return
    if (parsed.event === 'meta') {
      handlers.onMeta?.(parsed.data as TMeta)
    } else if (parsed.event === 'chunk') {
      handlers.onChunk?.(parsed.data as TChunk)
    } else if (parsed.event === 'done') {
      handlers.onDone?.(parsed.data as TDone)
    }
  }

  try {
    while (true) {
      const { value, done } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      const { blocks, rest } = consumeSseBlocks(buffer)
      buffer = rest
      for (const block of blocks) {
        dispatchBlock(block)
      }
    }
    buffer += decoder.decode()
    if (buffer.trim()) {
      dispatchBlock(buffer)
    }
  } finally {
    reader.releaseLock()
  }
}

export function assetUrl(relOrUrl?: string | null, cacheBust?: string | number): string {
  if (!relOrUrl) return ''
  const trimmed = relOrUrl.trim()
  if (!trimmed) return ''
  if (trimmed.startsWith('http://') || trimmed.startsWith('https://') || trimmed.startsWith('/static/')) {
    return trimmed
  }
  const clean = trimmed.replace(/^\/+/, '')
  const base = `/static/data/${clean}`
  return cacheBust ? `${base}?v=${cacheBust}` : base
}

export function thumbUrl(path: string, width: number | 'sm' | 'md' = 'sm', cacheBust?: string | number): string {
  const sizeParam =
    width === 'sm' || width === 'md'
      ? `size=${width}`
      : `width=${width}`
  const base = `/api/media/thumb?path=${encodeURIComponent(path)}&${sizeParam}`
  return cacheBust ? `${base}&v=${cacheBust}` : base
}

export function mediaThumbUrl(
  relOrUrl?: string | null,
  size: 'sm' | 'md' = 'sm',
  cacheBust?: string | number,
): string {
  if (!relOrUrl) return ''
  const trimmed = relOrUrl.trim()
  if (!trimmed) return ''
  if (trimmed.startsWith('http://') || trimmed.startsWith('https://') || trimmed.startsWith('data:')) {
    return trimmed
  }
  const clean = trimmed
    .split('#', 1)[0]
    .split('?', 1)[0]
    .replace(/^\/?static\/data\//, '')
    .replace(/^\/+/, '')
  if (!clean) return ''
  const base = `/api/media/thumb?path=${encodeURIComponent(clean)}&size=${size}`
  return cacheBust ? `${base}&v=${cacheBust}` : base
}

export function fallbackToOriginalImage(event: Event, originalSrc?: string | null): void {
  const img = event.target as HTMLImageElement | null
  if (!img || img.dataset.thumbFallbackDone === '1') return
  img.dataset.thumbFallbackDone = '1'
  const fallback = (originalSrc || '').trim()
  if (fallback && img.getAttribute('src') !== fallback) {
    img.src = fallback
  }
}

export function rawImageUrl(path: string): string {
  return `/api/media/raw?path=${encodeURIComponent(path)}`
}

export function audioUrl(path: string, cacheBust?: string | number): string {
  const base = `/api/media/audio?path=${encodeURIComponent(path)}`
  return cacheBust ? `${base}&v=${cacheBust}` : base
}

export function videoUrl(path: string, cacheBust?: string | number): string {
  const base = `/api/media/video?path=${encodeURIComponent(path)}`
  return cacheBust ? `${base}&v=${cacheBust}` : base
}

export function videoStreamUrl(url: string): string {
  return `/api/media/video-stream?url=${encodeURIComponent(url)}`
}

export function mediaProxyUrl(url: string): string {
  return `/api/media/proxy?url=${encodeURIComponent(url)}`
}

export function musicPreviewUrl(url: string): string {
  return `/api/scraper/music/preview?url=${encodeURIComponent(url)}`
}

export function assetProxyUrl(url: string, retryNonce?: number | string): string {
  const base = `/api/scraper/assets/proxy?url=${encodeURIComponent(url)}`
  return retryNonce ? `${base}&_r=${encodeURIComponent(String(retryNonce))}` : base
}

export function isDesktopBridgeAvailable(): boolean {
  return Boolean(window.pywebview?.api)
}

export async function pickNativeFile(title?: string, fileTypes?: string[]): Promise<string | null> {
  const fn = window.pywebview?.api?.pick_file
  if (!fn) return null
  try {
    return (await fn(title, fileTypes)) || ''
  } catch {
    return null
  }
}

export async function pickNativeFolder(title?: string): Promise<string | null> {
  const fn = window.pywebview?.api?.pick_folder
  if (!fn) return null
  try {
    return (await fn(title)) || ''
  } catch {
    return null
  }
}

export async function pickBackupSavePath(defaultName?: string): Promise<string | null> {
  const fn = window.pywebview?.api?.select_backup_save_path
  if (!fn) return null
  try {
    return (await fn(defaultName)) || ''
  } catch {
    return null
  }
}

export async function pickBackupOpenPath(): Promise<string | null> {
  const fn = window.pywebview?.api?.select_backup_open_path
  if (!fn) return null
  try {
    return (await fn()) || ''
  } catch {
    return null
  }
}

function _parseDownloadFilename(contentDisposition: string | null, fallback: string): string {
  if (!contentDisposition) return fallback
  const utf8Match = contentDisposition.match(/filename\*=UTF-8''([^;\n]+)/i)
  if (utf8Match?.[1]) {
    try {
      return decodeURIComponent(utf8Match[1].trim().replace(/^["']|["']$/g, ''))
    } catch {
      // ignore malformed encoding
    }
  }
  const plainMatch = contentDisposition.match(/filename=([^;\n]+)/i)
  if (plainMatch?.[1]) {
    return plainMatch[1].trim().replace(/^["']|["']$/g, '') || fallback
  }
  return fallback
}

export const systemApi = {
  health: () => request<HealthInfo>('/api/health'),
  version: () => request<AppVersionInfo>('/api/system/version'),
  checkUpdate: () => request<UpdateCheckResponse>('/api/system/check-update'),
  storage: () => request<StorageUsageResponse>('/api/system/storage'),
  cleanupStorage: () =>
    request<StorageCleanupResponse>('/api/system/storage/cleanup', { method: 'POST' }),
  convertWebp: () =>
    request<ConvertWebpResponse>('/api/system/storage/convert-webp', { method: 'POST' }),
  clearThumbs: () =>
    request<ClearThumbsResponse>('/api/system/cache/clear-thumbs', { method: 'POST' }),
  exportBackupToPath: (includeVideos: boolean, targetPath: string) =>
    request<LibraryBackupExportResponse>('/api/system/backup/export', {
      method: 'POST',
      body: JSON.stringify({ include_videos: includeVideos, target_path: targetPath }),
    }),
  downloadBackupZip: async (includeVideos: boolean): Promise<{ filename: string; size_bytes: number }> => {
    const res = await fetch('/api/system/backup/export', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ include_videos: includeVideos }),
    })
    if (!res.ok) {
      let detail = `导出备份失败 (${res.status})`
      try {
        const body = await res.json()
        if (body?.detail) detail = String(body.detail)
      } catch {
        // ignore
      }
      throw new ApiError(detail, res.status)
    }
    const blob = await res.blob()
    const now = new Date()
    const pad = (n: number) => String(n).padStart(2, '0')
    const fallbackName = `Tsumugi-Backup-${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}-${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}.zip`
    const filename = _parseDownloadFilename(res.headers.get('content-disposition'), fallbackName)
    const blobUrl = URL.createObjectURL(blob)
    try {
      const a = document.createElement('a')
      a.href = blobUrl
      a.download = filename
      document.body.appendChild(a)
      a.click()
      document.body.removeChild(a)
    } finally {
      window.setTimeout(() => URL.revokeObjectURL(blobUrl), 1500)
    }
    return { filename, size_bytes: blob.size }
  },
  restoreBackupFromPath: (sourcePath: string) =>
    request<LibraryBackupRestoreResponse>('/api/system/backup/restore', {
      method: 'POST',
      body: JSON.stringify({ source_path: sourcePath }),
    }),
  restoreBackupFromFile: (file: File) => {
    const form = new FormData()
    form.append('file', file)
    return request<LibraryBackupRestoreResponse>('/api/system/backup/restore', {
      method: 'POST',
      body: form,
    })
  },
  restoreSnapshot: (filename: string) =>
    request<SnapshotRestoreResponse>('/api/system/backup/restore-snapshot', {
      method: 'POST',
      body: JSON.stringify({ filename }),
    }),
  sourceLinks: () => request<Record<string, string>>('/api/system/source-links'),
  getScraperSettings: () => request<ScraperSettingsResponse>('/api/system/scraper-settings'),
  updateScraperSettings: (payload: ScraperSettingsUpdatePayload) =>
    request<ScraperSettingsResponse>('/api/system/scraper-settings', {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
}

export const tasksApi = {
  downloads: (gameId?: number) => {
    const qs = gameId != null ? `?game_id=${encodeURIComponent(String(gameId))}` : ''
    return request<DownloadTasksResponse>(`/api/tasks/downloads${qs}`)
  },
}

export const gamesApi = {
  list: (params?: { status?: string; collection_id?: number; tag?: string; q?: string; compact?: boolean }) => {
    const qs = new URLSearchParams()
    if (params?.status && params.status !== 'all') qs.set('status', params.status)
    if (params?.collection_id != null) qs.set('collection_id', String(params.collection_id))
    if (params?.tag) qs.set('tag', params.tag)
    if (params?.q) qs.set('q', params.q)
    if (params?.compact) qs.set('compact', 'true')
    const suffix = qs.toString() ? `?${qs.toString()}` : ''
    return request<Game[]>(`/api/games${suffix}`)
  },
  get: (id: number, recordActive = true) =>
    request<Game>(`/api/games/${id}?record_active=${recordActive ? 'true' : 'false'}`),
  create: (payload: GameCreatePayload) =>
    request<Game>('/api/games', { method: 'POST', body: JSON.stringify(payload) }),
  update: (id: number, payload: GameUpdatePayload) =>
    request<Game>(`/api/games/${id}`, { method: 'PATCH', body: JSON.stringify(payload) }),
  remove: (id: number) =>
    request<{ status: string; game_id: number }>(`/api/games/${id}`, { method: 'DELETE' }),
  launch: (id: number) =>
    request<{
      game_id: number
      title: string
      status: string
      mode: string
      target: string
      pid: number
      message: string
      tracker: RunningStatus
    }>(`/api/games/${id}/launch`, { method: 'POST' }),
  sessions: (id: number, limit = 20) =>
    request<PlaySession[]>(`/api/games/${id}/sessions?limit=${limit}`),
  syncBangumi: (id: number, payloadOrId?: string | BangumiSyncPayload) => {
    const body: BangumiSyncPayload =
      typeof payloadOrId === 'string'
        ? payloadOrId
          ? { bangumi_id: payloadOrId }
          : {}
        : payloadOrId || {}
    return request<BangumiSyncResponse>(`/api/games/${id}/sync/bangumi`, {
      method: 'POST',
      body: JSON.stringify(body),
    })
  },
  updateRating: (
    id: number,
    payload: {
      rating_overall?: number | null
      rating_dimensions?: Record<string, number | null> | null
      short_review?: string | null
      clear?: boolean
    },
  ) =>
    request<Game>(`/api/games/${id}/rating`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  listNotes: (id: number, noteType?: NoteType) => {
    const qs = noteType ? `?note_type=${encodeURIComponent(noteType)}` : ''
    return request<GameNote[]>(`/api/games/${id}/notes${qs}`)
  },
  createNote: (
    id: number,
    payload: { note_type?: NoteType; title?: string; content_md?: string; is_pinned?: boolean },
  ) =>
    request<GameNote>(`/api/games/${id}/notes`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  updateNote: (
    id: number,
    noteId: number,
    payload: { note_type?: NoteType; title?: string; content_md?: string; is_pinned?: boolean },
  ) =>
    request<GameNote>(`/api/games/${id}/notes/${noteId}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
  deleteNote: (id: number, noteId: number) =>
    request<{ status: string; note_id: number; game_id: number }>(
      `/api/games/${id}/notes/${noteId}`,
      { method: 'DELETE' },
    ),
  fetchNotesMarkdown: async (id: number, noteId?: number): Promise<string> => {
    const qs = noteId != null ? `?note_id=${encodeURIComponent(String(noteId))}` : ''
    const res = await fetch(`/api/games/${id}/notes/export${qs}`)
    if (!res.ok) {
      let detail = `导出 Markdown 失败 (${res.status})`
      try {
        const body = await res.json()
        if (body?.detail) detail = String(body.detail)
      } catch {
        // ignore
      }
      throw new ApiError(detail, res.status)
    }
    return await res.text()
  },
  downloadNotesMarkdown: async (
    id: number,
    noteId?: number,
    fallbackTitle = 'tsumugi-notes',
  ): Promise<{ filename: string; size_bytes: number }> => {
    const qs = noteId != null ? `?note_id=${encodeURIComponent(String(noteId))}` : ''
    const res = await fetch(`/api/games/${id}/notes/export${qs}`)
    if (!res.ok) {
      let detail = `导出 Markdown 失败 (${res.status})`
      try {
        const body = await res.json()
        if (body?.detail) detail = String(body.detail)
      } catch {
        // ignore
      }
      throw new ApiError(detail, res.status)
    }
    const blob = await res.blob()
    const safeFallback = `${fallbackTitle.replace(/[<>:"/\\|?*]+/g, '_').trim() || `tsumugi-game-${id}`}.md`
    const filename = _parseDownloadFilename(res.headers.get('content-disposition'), safeFallback)
    const blobUrl = URL.createObjectURL(blob)
    try {
      const a = document.createElement('a')
      a.href = blobUrl
      a.download = filename
      document.body.appendChild(a)
      a.click()
      document.body.removeChild(a)
    } finally {
      window.setTimeout(() => URL.revokeObjectURL(blobUrl), 1500)
    }
    return { filename, size_bytes: blob.size }
  },
}

export const settingsApi = {
  getAll: () => request<AppSettings>('/api/settings'),
  update: <K extends keyof AppSettings>(key: K, value: AppSettings[K]) =>
    request<{ key: string; value: AppSettings[K] }>(`/api/settings/${String(key)}`, {
      method: 'PUT',
      body: JSON.stringify({ value }),
    }),
}

export const mediaApi = {
  upload: (
    gameId: number,
    assetType: 'cover' | 'logo' | 'hero' | 'custom_spine' | 'pv' | 'bgm',
    file: File,
  ) => {
    const form = new FormData()
    form.append('file', file)
    return request<{ game_id: number; asset_type: string; path: string; thumb_path?: string }>(
      `/api/media/upload/${gameId}?asset_type=${assetType}`,
      { method: 'POST', body: form },
    )
  },
  dropLocalCache: (gameId: number, assetType: 'pv' | 'bgm') =>
    request<Game>(`/api/media/drop-local-cache/${gameId}?asset_type=${assetType}`, {
      method: 'POST',
    }),
  cacheRemote: (gameId: number, assetType: 'pv' | 'bgm') =>
    request<AssetApplyResponse>(`/api/media/cache-remote/${gameId}?asset_type=${assetType}`, {
      method: 'POST',
    }),
  screenshots: (gameId: number) =>
    request<{ game_id: number; items: ScreenshotItem[] }>(`/api/media/screenshots/${gameId}`),
  randomBackdrop: (excludeNsfw = true) =>
    request<RandomBackdropResponse>(
      `/api/media/random-backdrop?exclude_nsfw=${excludeNsfw ? 'true' : 'false'}`,
    ),
  openFolder: (gameId: number, target: 'save' | 'screenshot' | 'game') =>
    request<{ opened: boolean; path: string; adapter: string }>(
      `/api/media/open-folder/${gameId}?target=${target}`,
      { method: 'POST' },
    ),
  searchPv: (
    q: string,
    opts?: { source?: string; steam_appid?: string; alt_title?: string },
  ) => {
    const qs = new URLSearchParams()
    qs.set('q', q)
    qs.set('source', opts?.source || 'auto')
    if (opts?.steam_appid) qs.set('steam_appid', opts.steam_appid)
    if (opts?.alt_title) qs.set('alt_title', opts.alt_title)
    return request<AssetSearchResponse>(`/api/media/search-pv?${qs.toString()}`)
  },
}

export const scraperApi = {
  sources: () =>
    request<{
      sources: ScraperSourceDescriptor[]
      sgdb_configured: boolean
      igdb_configured: boolean
      touchgal_configured?: boolean
    }>('/api/scraper/sources'),
  testSource: (
    source: string,
    overrides?: Partial<{
      ymgal_client_id: string
      ymgal_client_secret: string
      kungal_base_url: string
      kungal_token: string
      miogal_base_url: string
      bangumi_token: string
      touchgal_api_key: string
      steamgriddb_api_key: string
      igdb_client_id: string
      igdb_client_secret: string
    }>,
  ) =>
    request<ScraperTestResponse>(`/api/scraper/test/${encodeURIComponent(source)}`, {
      method: 'POST',
      body: JSON.stringify(overrides || {}),
    }),
  search: (
    q: string,
    sourceOrOpts:
      | string
      | {
          category?: ScraperCategory
          sources?: string[]
          limit?: number
        } = 'aggregated',
    limit = 15,
  ) => {
    const qs = new URLSearchParams()
    qs.set('q', q)
    if (typeof sourceOrOpts === 'string') {
      qs.set('source', sourceOrOpts)
      qs.set('limit', String(limit))
    } else {
      if (sourceOrOpts.category) qs.set('category', sourceOrOpts.category)
      if (sourceOrOpts.sources && sourceOrOpts.sources.length > 0) {
        for (const s of sourceOrOpts.sources) {
          qs.append('sources', s)
        }
      }
      qs.set('limit', String(sourceOrOpts.limit ?? limit))
    }
    return request<ScraperSearchResponse>(`/api/scraper/search?${qs.toString()}`)
  },
  searchStream: (
    q: string,
    sourceOrOpts:
      | string
      | {
          category?: ScraperCategory
          sources?: string[]
          limit?: number
        } = 'aggregated',
    handlers: SseStreamHandlers<ScraperSearchStreamMeta, ScraperSearchStreamChunk, ScraperSearchStreamDone>,
    signal?: AbortSignal,
    limit = 15,
  ) => {
    const qs = new URLSearchParams()
    qs.set('q', q)
    if (typeof sourceOrOpts === 'string') {
      qs.set('source', sourceOrOpts)
      qs.set('limit', String(limit))
    } else {
      if (sourceOrOpts.category) qs.set('category', sourceOrOpts.category)
      if (sourceOrOpts.sources && sourceOrOpts.sources.length > 0) {
        for (const s of sourceOrOpts.sources) {
          qs.append('sources', s)
        }
      }
      qs.set('limit', String(sourceOrOpts.limit ?? limit))
    }
    return streamSse<ScraperSearchStreamMeta, ScraperSearchStreamChunk, ScraperSearchStreamDone>(
      `/api/scraper/search/stream?${qs.toString()}`,
      { method: 'GET', signal },
      handlers,
    )
  },
  detail: (source: string, externalId: string) =>
    request<ScrapedGameItem>(
      `/api/scraper/detail/${encodeURIComponent(source)}/${encodeURIComponent(externalId)}`,
    ),
  enrich: (payload: {
    title: string
    original_title?: string
    aliases?: string[]
    release_date?: string
    source?: string
    source_id?: string
    external_ids?: Record<string, string>
    target_sources?: string[]
    mode?: 'all' | 'description' | 'covers'
  }) =>
    request<ScraperEnrichResponse>('/api/scraper/enrich', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  enrichStream: (
    payload: {
      title: string
      original_title?: string
      aliases?: string[]
      release_date?: string
      source?: string
      source_id?: string
      external_ids?: Record<string, string>
      target_sources?: string[]
      mode?: 'all' | 'description' | 'covers'
    },
    handlers: SseStreamHandlers<ScraperEnrichStreamMeta, ScraperEnrichStreamChunk, ScraperEnrichStreamDone>,
    signal?: AbortSignal,
  ) =>
    streamSse<ScraperEnrichStreamMeta, ScraperEnrichStreamChunk, ScraperEnrichStreamDone>(
      '/api/scraper/enrich/stream',
      {
        method: 'POST',
        body: JSON.stringify(payload),
        signal,
      },
      handlers,
    ),
  aggregate: (keyword: string, externalIds: Record<string, string> = {}, preferredSource = '') =>
    request<ScraperAggregateResponse>('/api/scraper/aggregate', {
      method: 'POST',
      body: JSON.stringify({
        keyword,
        external_ids: externalIds,
        preferred_source: preferredSource,
      }),
    }),
  importGame: (payload: ScraperImportPayload) =>
    request<Game>('/api/scraper/import', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  refresh: (gameId: number) =>
    request<Game>(`/api/scraper/refresh/${gameId}`, { method: 'POST' }),
  searchMusic: (q: string, opts?: { source?: string; alt_title?: string }) => {
    const qs = new URLSearchParams()
    qs.set('q', q)
    if (opts?.source) qs.set('source', opts.source)
    if (opts?.alt_title) qs.set('alt_title', opts.alt_title)
    return request<MusicSearchResponse>(`/api/scraper/music/search?${qs.toString()}`)
  },
  downloadMusic: (
    gameId: number,
    payload: {
      source_url?: string
      preview_url?: string
      mode?: MediaSaveMode
      async_mode?: boolean
    },
  ) =>
    request<{
      game_id: number
      bgm_path: string
      bgm_remote_url?: string
      bgm_mode?: string
      download_task?: DownloadTasksResponse['items'][number]
    }>(`/api/scraper/music/download/${gameId}`, {
      method: 'POST',
      body: JSON.stringify({
        source_url: payload.source_url || '',
        preview_url: payload.preview_url || '',
        mode: payload.mode || 'download',
        async_mode: Boolean(payload.async_mode),
      }),
    }),
  searchAssets: (
    assetType: PickerAssetType,
    q: string,
    source = 'all',
    opts?: { steam_appid?: string; alt_title?: string },
  ) => {
    const qs = new URLSearchParams()
    qs.set('asset_type', assetType)
    qs.set('q', q)
    qs.set('source', source)
    if (opts?.steam_appid) qs.set('steam_appid', opts.steam_appid)
    if (opts?.alt_title) qs.set('alt_title', opts.alt_title)
    return request<AssetSearchResponse>(`/api/scraper/assets/search?${qs.toString()}`)
  },
  searchAssetsStream: (
    assetType: PickerAssetType,
    q: string,
    source = 'all',
    opts: { steam_appid?: string; alt_title?: string } | undefined,
    handlers: SseStreamHandlers<AssetSearchStreamMeta, AssetSearchStreamChunk, AssetSearchStreamDone>,
    signal?: AbortSignal,
  ) => {
    const qs = new URLSearchParams()
    qs.set('asset_type', assetType)
    qs.set('q', q)
    qs.set('source', source)
    if (opts?.steam_appid) qs.set('steam_appid', opts.steam_appid)
    if (opts?.alt_title) qs.set('alt_title', opts.alt_title)
    return streamSse<AssetSearchStreamMeta, AssetSearchStreamChunk, AssetSearchStreamDone>(
      `/api/scraper/assets/search/stream?${qs.toString()}`,
      { method: 'GET', signal },
      handlers,
    )
  },
  applyAsset: (gameId: number, payload: AssetApplyPayload) =>
    request<AssetApplyResponse>(`/api/scraper/assets/apply/${gameId}`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  verifyBangumiMe: (token?: string) => {
    const cleaned = (token || '').trim()
    const qs = cleaned ? `?token=${encodeURIComponent(cleaned)}` : ''
    return request<BangumiMeResponse>(`/api/scraper/bangumi/me${qs}`)
  },
  searchMetadata: (q: string, source: MetadataSourceKey, limit = 10) =>
    request<MetadataSearchResponse>(
      `/api/scraper/metadata/search?q=${encodeURIComponent(q)}&source=${encodeURIComponent(source)}&limit=${limit}`,
    ),
  detailMetadata: (source: MetadataSourceKey, externalId: string) =>
    request<MetadataDetailResponse>(
      `/api/scraper/metadata/detail?source=${encodeURIComponent(source)}&external_id=${encodeURIComponent(externalId)}`,
    ),
}

export const libraryApi = {
  running: () => request<RunningStatus>('/api/library/running'),
  stopRunning: (terminateProcess = false) =>
    request<{
      stopped: boolean
      game_id?: number
      title?: string
      session_seconds?: number
      total_seconds?: number
      message: string
    }>('/api/library/running/stop', {
      method: 'POST',
      body: JSON.stringify({ terminate_process: terminateProcess }),
    }),
  scanDirectory: (rootDir: string) =>
    request<{ root_dir: string; count: number; items: BatchScanCandidate[] }>(
      '/api/library/scan-directory',
      { method: 'POST', body: JSON.stringify({ root_dir: rootDir }) },
    ),
  batchImport: (items: BatchImportItemPayload[], autoScrape = true) =>
    request<{ imported_count: number; imported_ids: number[]; errors: { title: string; error: string }[] }>(
      '/api/library/batch-import',
      { method: 'POST', body: JSON.stringify({ items, auto_scrape: autoScrape }) },
    ),
  batchImportStream: (
    items: BatchImportItemPayload[],
    autoScrape = true,
    handlers: SseStreamHandlers<BatchImportStreamMeta, BatchImportStreamChunk, BatchImportStreamDone>,
    signal?: AbortSignal,
  ) =>
    streamSse<BatchImportStreamMeta, BatchImportStreamChunk, BatchImportStreamDone>(
      '/api/library/batch-import/stream',
      {
        method: 'POST',
        body: JSON.stringify({ items, auto_scrape: autoScrape }),
        signal,
      },
      handlers,
    ),
  listBackups: (gameId: number) =>
    request<{ game_id: number; items: BackupItem[] }>(`/api/library/backups/${gameId}`),
  createBackup: (gameId: number, note = '') =>
    request<BackupItem>(`/api/library/backups/${gameId}`, {
      method: 'POST',
      body: JSON.stringify({ note }),
    }),
  deleteBackup: (gameId: number, filename: string) =>
    request<{ deleted: boolean; filename: string }>(
      `/api/library/backups/${gameId}/${encodeURIComponent(filename)}`,
      { method: 'DELETE' },
    ),
  restoreBackup: (gameId: number, filename: string) =>
    request<{ restored: boolean; filename: string; restored_files: number; safety_backup: string | null }>(
      `/api/library/backups/${gameId}/${encodeURIComponent(filename)}/restore`,
      { method: 'POST' },
    ),
  browsePath: (path = '', extensions: string[] = []) =>
    request<PathBrowseResponse>('/api/library/browse-path', {
      method: 'POST',
      body: JSON.stringify({ path, extensions }),
    }),
  validatePath: (path: string) =>
    request<PathValidateResponse>('/api/library/validate-path', {
      method: 'POST',
      body: JSON.stringify({ path }),
    }),
}

export const externalImportApi = {
  detect: (source: ExternalImportSource) =>
    request<ExternalDetectResponse>(`/api/import/external/${encodeURIComponent(source)}/detect`),
  scan: (source: ExternalImportSource, path: string) =>
    request<ExternalScanResponse>(`/api/import/external/${encodeURIComponent(source)}/scan`, {
      method: 'POST',
      body: JSON.stringify({ path }),
    }),
  execute: (
    source: ExternalImportSource,
    payload: {
      path: string
      selected_ids: string[]
      duplicate_strategy: ExternalDuplicateStrategy
    },
  ) =>
    request<ExternalExecuteResponse>(`/api/import/external/${encodeURIComponent(source)}/execute`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
}

export const statsApi = {
  ledger: (days = 365) => request<TimeLedgerResponse>(`/api/stats/ledger?days=${days}`),
  collage: (params?: { year?: string; collection_id?: number | null }) => {
    const qs = new URLSearchParams()
    if (params?.year) qs.set('year', params.year)
    if (params?.collection_id != null) qs.set('collection_id', String(params.collection_id))
    const suffix = qs.toString() ? `?${qs.toString()}` : ''
    return request<JourneyCollageResponse>(`/api/stats/collage${suffix}`)
  },
}

export const collectionsApi = {
  list: () => request<CollectionItem[]>('/api/collections'),
  create: (
    nameOrPayload:
      | string
      | {
          name: string
          description?: string
          collection_type?: CollectionType
          game_ids?: number[]
          items?: CollectionItemInput[]
        },
    gameIds: number[] = [],
  ) => {
    const body =
      typeof nameOrPayload === 'string'
        ? { name: nameOrPayload, game_ids: gameIds }
        : nameOrPayload
    return request<CollectionItem>('/api/collections', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  },
  update: (
    collectionId: number,
    patch: {
      name?: string
      description?: string
      collection_type?: CollectionType
      sort_order?: number
    },
  ) =>
    request<CollectionItem>(`/api/collections/${collectionId}`, {
      method: 'PATCH',
      body: JSON.stringify(patch),
    }),
  remove: (collectionId: number) =>
    request<{ status: string; collection_id: number }>(`/api/collections/${collectionId}`, {
      method: 'DELETE',
    }),
  replaceItems: (collectionId: number, items: CollectionItemInput[]) =>
    request<CollectionItem>(`/api/collections/${collectionId}/items`, {
      method: 'PUT',
      body: JSON.stringify(items),
    }),
  addItem: (collectionId: number, payload: CollectionItemInput) =>
    request<CollectionItem>(`/api/collections/${collectionId}/items`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  removeItem: (collectionId: number, gameId: number) =>
    request<CollectionItem>(`/api/collections/${collectionId}/items/${gameId}`, {
      method: 'DELETE',
    }),
  replaceGames: (collectionId: number, gameIds: number[]) =>
    request<CollectionItem>(`/api/collections/${collectionId}/games`, {
      method: 'PUT',
      body: JSON.stringify({ game_ids: gameIds }),
    }),
  addGame: (collectionId: number, gameId: number) =>
    request<CollectionItem>(`/api/collections/${collectionId}/games/${gameId}`, {
      method: 'POST',
    }),
  removeGame: (collectionId: number, gameId: number) =>
    request<CollectionItem>(`/api/collections/${collectionId}/games/${gameId}`, {
      method: 'DELETE',
    }),
}
