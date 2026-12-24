import assert from 'node:assert/strict'
import test from 'node:test'
import {
  buildPreviewFallbackChain,
  consumeSseBlocks,
  coverOrientationRank,
  detectDirectScraperHint,
  mergeAndSortSearchResults,
  mergeAssetItems,
  parseSseBlock,
  searchCardKey,
  sortEnrichDescriptions,
  sortEnrichVisuals,
} from '../src/utils/scraperStreamHelpers.ts'
import type {
  AssetCandidate,
  ScrapedGameItem,
  ScraperEnrichDescriptionItem,
  ScraperEnrichVisualItem,
} from '../src/types/index.ts'

function makeSearchItem(partial: Partial<ScrapedGameItem>): ScrapedGameItem {
  return {
    source: 'vndb',
    source_id: 'v1',
    title: 'Sample',
    original_title: '',
    aliases: [],
    developers: [],
    publishers: [],
    release_date: '',
    description: '',
    tags: [],
    cover_url: '',
    background_url: '',
    logo_url: '',
    screenshots: [],
    pv_url: '',
    external_ids: {},
    source_url: '',
    is_nsfw: false,
    match_score: 0.5,
    ...partial,
  }
}

test('searchCardKey remains stable across result re-sorting', () => {
  const card = makeSearchItem({ source: 'VNDB', source_id: 'v20424', title: 'Summer Pockets' })
  const keyBefore = searchCardKey(card)
  const sorted = mergeAndSortSearchResults(
    [makeSearchItem({ source: 'steam', source_id: '897220', match_score: 0.9 })],
    [card],
  )
  assert.equal(keyBefore, 'vndb::v20424')
  assert.equal(searchCardKey(sorted[1]), keyBefore)
})

test('mergeAndSortSearchResults deduplicates and ranks direct hits and score highest', () => {
  const a = makeSearchItem({ source: 'vndb', source_id: 'v1', title: 'Alpha', match_score: 0.7 })
  const b = makeSearchItem({ source: 'steam', source_id: '100', title: 'Beta', direct_hit: true, match_score: 0.2 })
  const dupA = makeSearchItem({ source: 'VNDB', source_id: 'v1', title: 'Alpha Dup', match_score: 0.99 })
  const c = makeSearchItem({ source: 'ymgal', source_id: 'GA1', title: 'Gamma', match_score: 0.9, cover_url: 'https://img/c.jpg' })

  const merged = mergeAndSortSearchResults([a], [c, dupA, b], 10)
  assert.equal(merged.length, 3)
  assert.equal(merged[0].title, 'Beta')
  assert.equal(merged[1].title, 'Gamma')
  assert.equal(merged[2].title, 'Alpha')
})

test('detectDirectScraperHint parses supported URLs and IDs', () => {
  assert.deepEqual(detectDirectScraperHint('https://store.steampowered.com/app/897220/Summer_Pockets/'), {
    sourceLabel: 'Steam',
    id: 'AppID 897220',
  })
  assert.deepEqual(detectDirectScraperHint('v20424'), {
    sourceLabel: 'VNDB',
    id: 'v20424',
  })
  assert.deepEqual(detectDirectScraperHint('https://bgm.tv/subject/200763'), {
    sourceLabel: 'Bangumi',
    id: '#200763',
  })
  assert.deepEqual(detectDirectScraperHint('RJ01012345'), {
    sourceLabel: 'DLsite',
    id: 'RJ01012345',
  })
  assert.deepEqual(detectDirectScraperHint('https://www.ymgal.games/GA2255'), {
    sourceLabel: 'YMGal',
    id: 'GA2255',
  })
  assert.deepEqual(detectDirectScraperHint('https://kungal.com/galgame/42'), {
    sourceLabel: 'Kungal',
    id: '#42',
  })
  assert.deepEqual(detectDirectScraperHint('https://gal.games/games/11139'), {
    sourceLabel: 'MioGal',
    id: '#11139',
  })
  assert.deepEqual(detectDirectScraperHint('miogal:12208'), {
    sourceLabel: 'MioGal',
    id: '#12208',
  })
  assert.equal(detectDirectScraperHint('Summer Pockets'), null)
})

test('sortEnrichDescriptions prioritizes Chinese descriptions and preferred sources', () => {
  const items: ScraperEnrichDescriptionItem[] = [
    {
      source: 'vndb',
      source_name: 'VNDB',
      source_id: 'v1',
      source_url: '',
      title: 'A',
      original_title: '',
      description: 'English text',
      developers: [],
      publishers: [],
      release_date: '',
      tags: [],
      has_chinese: false,
      external_ids: {},
    },
    {
      source: 'bangumi',
      source_name: 'Bangumi',
      source_id: '2',
      source_url: '',
      title: 'A',
      original_title: '',
      description: '中文简介',
      developers: [],
      publishers: [],
      release_date: '',
      tags: [],
      has_chinese: true,
      external_ids: {},
    },
    {
      source: 'ymgal',
      source_name: 'YMGal',
      source_id: 'GA1',
      source_url: '',
      title: 'A',
      original_title: '',
      description: '月幕中文简介',
      developers: [],
      publishers: [],
      release_date: '',
      tags: [],
      has_chinese: true,
      external_ids: {},
    },
  ]
  const sorted = sortEnrichDescriptions(items)
  assert.deepEqual(
    sorted.map((x) => x.source),
    ['ymgal', 'bangumi', 'vndb'],
  )
})

test('sortEnrichVisuals places SteamGridDB candidates first', () => {
  const items: ScraperEnrichVisualItem[] = [
    { id: '1', source: 'bangumi', source_name: 'Bangumi', url: 'u1', thumb_url: 'u1', title: 'B', width: null, height: null, kind: 'cover' },
    { id: '2', source: 'steamgriddb', source_name: 'SGDB', url: 'u2', thumb_url: 'u2', title: 'S', width: 600, height: 900, kind: 'cover' },
  ]
  assert.deepEqual(
    sortEnrichVisuals(items).map((x) => x.source),
    ['steamgriddb', 'bangumi'],
  )
})

test('mergeAssetItems handles Hero upgrade and landscape cover sorting', () => {
  const makeAsset = (partial: Partial<AssetCandidate>): AssetCandidate => ({
    id: 'a1',
    url: 'https://img/a1.jpg',
    thumb_url: 'https://img/a1.jpg',
    source: 'bangumi',
    title: 'Asset',
    width: null,
    height: null,
    duration: null,
    mime_hint: 'image',
    ...partial,
  })

  const portrait = makeAsset({ id: 'p1', url: 'https://img/p1.jpg', width: 600, height: 900, asset_role: 'cover', asset_roles: ['cover'] })
  const landscape = makeAsset({ id: 'l1', url: 'https://img/l1.jpg', width: 1920, height: 1080, asset_role: 'cover', asset_roles: ['cover'] })
  const upgraded = makeAsset({ id: 'p1', source: 'steamgriddb', asset_role: 'hero', asset_roles: ['hero', 'cover'], width: 1920, height: 620 })

  assert.equal(coverOrientationRank(landscape), 0)
  assert.equal(coverOrientationRank(portrait), 2)

  const merged = mergeAssetItems([portrait], [landscape], [upgraded], true)
  assert.equal(merged[0].id, 'p1')
  assert.equal(merged[0].source, 'steamgriddb')
  assert.equal(merged[0].asset_role, 'hero')
  assert.equal(merged[1].id, 'l1')
})

test('consumeSseBlocks and parseSseBlock handle chunking, CRLF, comments, and multiline data', () => {
  const streamText = ': keepalive\r\nevent: meta\r\ndata: {"total": 2}\r\n\r\nevent: chunk\r\ndata: {"phase":\r\ndata: "scraping"}\r\n\r\npartial'
  const { blocks, rest } = consumeSseBlocks(streamText)
  assert.equal(blocks.length, 2)
  assert.equal(rest, 'partial')
  assert.deepEqual(parseSseBlock(blocks[0]), { event: 'meta', data: { total: 2 } })
  assert.deepEqual(parseSseBlock(blocks[1]), { event: 'chunk', data: { phase: 'scraping' } })
  assert.equal(parseSseBlock('event: chunk\ndata: {not json'), null)
})

test('buildPreviewFallbackChain constructs alt-URL fallback and delayed retry steps cleanly', () => {
  assert.deepEqual(buildPreviewFallbackChain('', ''), [])
  assert.deepEqual(
    buildPreviewFallbackChain('https://cdn.ymgal.games/a.webp', 'https://cdn.ymgal.games/a.webp'),
    [
      { rawUrl: 'https://cdn.ymgal.games/a.webp' },
      { rawUrl: 'https://cdn.ymgal.games/a.webp', retryNonce: 1, delayed: true },
    ],
  )
  assert.deepEqual(
    buildPreviewFallbackChain('https://t.vndb.org/cv.t/1.jpg', 'https://t.vndb.org/cv/1.jpg'),
    [
      { rawUrl: 'https://t.vndb.org/cv.t/1.jpg' },
      { rawUrl: 'https://t.vndb.org/cv/1.jpg' },
      { rawUrl: 'https://t.vndb.org/cv.t/1.jpg', retryNonce: 1, delayed: true },
    ],
  )
})
