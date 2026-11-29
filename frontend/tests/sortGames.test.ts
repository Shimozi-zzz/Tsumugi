import assert from 'node:assert/strict'
import test from 'node:test'
import { getSeriesKey, normalizeSortBy, normalizeSortOrder, sortGames } from '../src/utils/sortGames.ts'
import type { CollectionItem, Game } from '../src/types/index.ts'

function makeGame(partial: Partial<Game>): Game {
  return {
    id: 1,
    title: 'Game',
    sub_title: '',
    pinyin_initials: 'G',
    developer: '',
    publisher: '',
    release_date: '',
    synopsis: '',
    tags: [],
    status: 'todo',
    edition: 'collector',
    is_nsfw: false,
    source_platform: 'PC',
    bangumi_id: '',
    series: '',
    external_ids: {},
    locked_fields: [],
    created_at: '2025-01-01T00:00:00Z',
    updated_at: '2025-01-01T00:00:00Z',
    media: null,
    play_record: {
      total_seconds: 0,
      last_played_at: null,
      launch_count: 0,
    },
    ...partial,
  }
}

test('normalizeSortBy and normalizeSortOrder fall back safely', () => {
  assert.equal(normalizeSortBy('play_time'), 'play_time')
  assert.equal(normalizeSortBy('unknown_key'), 'series_name')
  assert.equal(normalizeSortOrder('desc'), 'desc')
  assert.equal(normalizeSortOrder('invalid'), 'asc')
})

test('getSeriesKey prefers explicit series then subtitle prefix', () => {
  assert.equal(getSeriesKey({ title: 'Clannad -Side Stories-', series: 'Key Classic' }), 'Key Classic')
  assert.equal(getSeriesKey({ title: 'Summer Pockets — REFLECTION BLUE', series: '' }), 'Summer Pockets')
})

test('sortGames groups collections and orders release_date / play_time / recent_played cleanly', () => {
  const g1 = makeGame({
    id: 1,
    title: 'Part 2',
    release_date: '2022-05-01',
    play_record: { total_seconds: 3600, last_played_at: '2026-01-02T10:00:00Z', launch_count: 2 },
  })
  const g2 = makeGame({
    id: 2,
    title: 'Part 1',
    release_date: '2020-01-01',
    play_record: { total_seconds: 7200, last_played_at: null, launch_count: 1 },
  })
  const g3 = makeGame({
    id: 3,
    title: 'Standalone',
    release_date: '',
    play_record: { total_seconds: 600, last_played_at: '2026-02-01T10:00:00Z', launch_count: 1 },
  })

  const collections: CollectionItem[] = [
    {
      id: 10,
      name: 'Alpha Series',
      description: '',
      collection_type: 'series',
      sort_order: 0,
      game_ids: [2, 1],
      items: [
        { game_id: 2, position: 0, relation_label: '本篇', title: 'Part 1' },
        { game_id: 1, position: 1, relation_label: '续作', title: 'Part 2' },
      ],
    },
  ]

  assert.deepEqual(
    sortGames([g1, g2, g3], 'series_name', 'asc', collections).map((g) => g.id),
    [2, 1, 3],
  )
  assert.deepEqual(
    sortGames([g1, g2, g3], 'play_time', 'desc').map((g) => g.id),
    [2, 1, 3],
  )
  assert.deepEqual(
    sortGames([g1, g2, g3], 'recent_played', 'desc').map((g) => g.id),
    [3, 1, 2],
  )
  assert.deepEqual(
    sortGames([g1, g2, g3], 'release_date', 'asc').map((g) => g.id),
    [2, 1, 3],
  )
})
