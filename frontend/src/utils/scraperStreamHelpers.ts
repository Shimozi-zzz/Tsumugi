import type {
  AssetCandidate,
  ScrapedGameItem,
  ScraperEnrichDescriptionItem,
  ScraperEnrichVisualItem,
} from '../types/index.ts'

const ENRICH_ZH_PRIORITY: Record<string, number> = {
  ymgal: 0,
  kungal: 1,
  miogal: 2,
  touchgal: 3,
  bangumi: 4,
  steam: 5,
  vndb: 6,
  dlsite: 7,
  igdb: 8,
}

export function searchCardKey(
  item: Pick<ScrapedGameItem, 'source' | 'source_id' | 'external_id' | 'title'>,
): string {
  const src = (item.source || '').trim().toLowerCase()
  const sid = (item.source_id || item.external_id || item.title || '').trim().toLowerCase()
  return `${src}::${sid}`
}

export function mergeAndSortSearchResults(
  existing: ScrapedGameItem[],
  incoming: ScrapedGameItem[],
  limitCount = 18,
): ScrapedGameItem[] {
  const seen = new Set<string>()
  const combined: ScrapedGameItem[] = []
  for (const it of [...existing, ...incoming]) {
    const key = searchCardKey(it)
    if (seen.has(key)) continue
    seen.add(key)
    combined.push(it)
  }
  combined.sort((a, b) => {
    const da = a.direct_hit ? 1 : 0
    const db = b.direct_hit ? 1 : 0
    if (da !== db) return db - da
    const sa = a.match_score ?? 0
    const sb = b.match_score ?? 0
    if (sa !== sb) return sb - sa
    const ca = a.cover_url ? 1 : 0
    const cb = b.cover_url ? 1 : 0
    if (ca !== cb) return cb - ca
    const desa = a.description || a.synopsis ? 1 : 0
    const desb = b.description || b.synopsis ? 1 : 0
    return desb - desa
  })
  return combined.slice(0, limitCount)
}

export function detectDirectScraperHint(rawInput: string): { sourceLabel: string; id: string } | null {
  const raw = (rawInput || '').trim()
  if (!raw) return null
  let m = raw.match(/kungal\.(?:com|org)\/(?:[^/]+\/)?galgame\/(\d+)/i)
  if (m) return { sourceLabel: 'Kungal', id: `#${m[1]}` }
  m = raw.match(/(?:www\.)?gal\.games\/games\/(\d+)(?:[/?#]|$)/i) || raw.match(/^(?:miogal|mio|galgames)[:/#\s-]?(?:games\/)?(\d+)$/i)
  if (m) return { sourceLabel: 'MioGal', id: `#${m[1]}` }
  m = raw.match(/touchgal\.(?:io|top|us)\/(?:galgame\/|patch\/)?([a-zA-Z0-9_-]{4,})/i)
  if (m && !['search', 'login', 'register', 'about', 'api', 'home'].includes(m[1].toLowerCase())) {
    return { sourceLabel: 'TouchGal', id: m[1] }
  }
  m = raw.match(/ymgal\.games\/(GA\d+)/i) || raw.match(/^(GA\d+)$/i)
  if (m) return { sourceLabel: 'YMGal', id: m[1].toUpperCase() }
  m = raw.match(/dlsite\.com\/[^\s]*?\b((?:RJ|VJ|BJ)\d{4,10})\b/i) || raw.match(/^((?:RJ|VJ|BJ)\d{4,10})$/i)
  if (m) return { sourceLabel: 'DLsite', id: m[1].toUpperCase() }
  m = raw.match(/vndb\.org\/(v\d+)/i) || raw.match(/^(v\d+)$/i)
  if (m) return { sourceLabel: 'VNDB', id: m[1].toLowerCase() }
  m = raw.match(/(?:bgm\.tv|bangumi\.tv|chii\.in)\/subject\/(\d+)/i)
  if (m) return { sourceLabel: 'Bangumi', id: `#${m[1]}` }
  m =
    raw.match(/(?:store\.steampowered\.com|steamcommunity\.com)\/app\/(\d+)/i) ||
    raw.match(/^steam:\/\/(?:run|rungameid|store)\/(\d+)/i) ||
    raw.match(/^(\d{4,9})$/)
  if (m) return { sourceLabel: 'Steam', id: `AppID ${m[1]}` }
  return null
}

export function sortEnrichDescriptions(
  list: ScraperEnrichDescriptionItem[],
): ScraperEnrichDescriptionItem[] {
  return [...list].sort((a, b) => {
    const rankA = a.has_chinese && a.description ? 0 : a.description ? 1 : 2
    const rankB = b.has_chinese && b.description ? 0 : b.description ? 1 : 2
    if (rankA !== rankB) return rankA - rankB
    return (ENRICH_ZH_PRIORITY[a.source] ?? 99) - (ENRICH_ZH_PRIORITY[b.source] ?? 99)
  })
}

export function sortEnrichVisuals(list: ScraperEnrichVisualItem[]): ScraperEnrichVisualItem[] {
  return [...list].sort((a, b) => {
    const aSgdb = a.source === 'steamgriddb' ? 0 : 1
    const bSgdb = b.source === 'steamgriddb' ? 0 : 1
    return aSgdb - bSgdb
  })
}

export function coverOrientationRank(item: Pick<AssetCandidate, 'width' | 'height'>): number {
  if (item.width && item.height) {
    return item.width >= item.height ? 0 : 2
  }
  return 1
}

export function mergeAssetItems(
  current: AssetCandidate[],
  newItems: AssetCandidate[],
  updatedItems: AssetCandidate[],
  heroMode: boolean,
): AssetCandidate[] {
  const byId = new Map<string, AssetCandidate>()
  const order: string[] = []
  for (const it of current) {
    byId.set(it.id, it)
    order.push(it.id)
  }
  for (const upd of updatedItems || []) {
    if (byId.has(upd.id)) {
      byId.set(upd.id, upd)
    }
  }
  for (const nw of newItems || []) {
    if (!byId.has(nw.id)) {
      byId.set(nw.id, nw)
      order.push(nw.id)
    }
  }
  const combined = order.map((id) => byId.get(id)!).filter(Boolean)
  if (!heroMode) {
    return combined
  }
  const heroList = combined.filter((it) => it.asset_role === 'hero')
  const coverList = combined
    .filter((it) => it.asset_role !== 'hero')
    .sort((a, b) => coverOrientationRank(a) - coverOrientationRank(b))
  return [...heroList, ...coverList]
}

export interface PreviewFallbackStep {
  rawUrl: string
  retryNonce?: number
  delayed?: boolean
}

/**
 * 构造远程候选预览图的渐进回退链：
 * 1. 首选 thumbUrl（或 fullUrl）；
 * 2. 若 fullUrl 与 thumbUrl 不同，立即可回退至 fullUrl；
 * 3. 若均失败，则对首选 URL 追加防缓存标记做 1 次延迟重试以穿透瞬时 502/网络抖动。
 */
export function buildPreviewFallbackChain(
  thumbUrl?: string | null,
  fullUrl?: string | null,
): PreviewFallbackStep[] {
  const primary = (thumbUrl || '').trim()
  const secondary = (fullUrl || '').trim()
  const first = primary || secondary
  if (!first) return []

  const steps: PreviewFallbackStep[] = [{ rawUrl: first }]
  if (primary && secondary && primary !== secondary) {
    steps.push({ rawUrl: secondary })
  }
  steps.push({ rawUrl: first, retryNonce: 1, delayed: true })
  return steps
}

export function consumeSseBlocks(buffer: string): { blocks: string[]; rest: string } {
  const normalized = buffer.replace(/\r\n/g, '\n')
  const blocks: string[] = []
  let rest = normalized
  let sepIdx = rest.indexOf('\n\n')
  while (sepIdx >= 0) {
    const block = rest.slice(0, sepIdx)
    rest = rest.slice(sepIdx + 2)
    if (block.trim()) {
      blocks.push(block)
    }
    sepIdx = rest.indexOf('\n\n')
  }
  return { blocks, rest }
}

export function parseSseBlock(rawBlock: string): { event: string; data: unknown } | null {
  const lines = rawBlock.replace(/\r\n/g, '\n').split('\n')
  let eventName = 'message'
  const dataLines: string[] = []
  for (const line of lines) {
    if (!line || line.startsWith(':')) continue
    if (line.startsWith('event:')) {
      eventName = line.slice(6).trim()
    } else if (line.startsWith('data:')) {
      dataLines.push(line.slice(5).trimStart())
    }
  }
  if (dataLines.length === 0) return null
  try {
    return {
      event: eventName,
      data: JSON.parse(dataLines.join('\n')),
    }
  } catch {
    return null
  }
}
