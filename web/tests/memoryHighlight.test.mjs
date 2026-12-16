// Run with Node 22.6+ via node --experimental-strip-types --test tests/memoryHighlight.test.mjs
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { memoryNodeIds } from '../src/views/UserMemoryDetail/memoryHighlight.ts'

const node = (id, label, properties = {}) => ({ id, label, properties })
const statement = (id, properties) => node(id, 'Statement', properties)

test('emotional and short-term statements may overlap without selecting all statements', () => {
  const nodes = [
    statement('both', { emotion_type: '中性', is_short_term: true }),
    statement('emotion', { emotion_type: 'joy', is_short_term: false }),
    statement('memo', { is_short_term: true }),
    statement('unknown', { created_at: Date.now() }),
    node('unrelated', 'Chunk', { is_short_term: true }),
  ]
  assert.deepEqual([...memoryNodeIds(nodes, ['EMOTIONAL_MEMORY'])], ['both', 'emotion'])
  assert.deepEqual([...memoryNodeIds(nodes, ['SHORT_TERM_MEMORY'])], ['both', 'memo'])
})

test('long-term selection excludes virtual groups and unrelated entities', () => {
  const nodes = [
    node('habit', 'Preference'),
    node('group', 'PreferenceGroup'),
    node('entity', 'ExtractedEntity'),
    node('semantic', 'ExtractedEntity', { is_explicit_memory: true }),
    node('summary', 'MemorySummary', { content: 'Summary' }),
    node('chunk', 'MemorySummary', { content: 'MemorySummaryChunk' }),
  ]
  assert.deepEqual([...memoryNodeIds(nodes, ['IMPLICIT_MEMORY'])], ['habit'])
  assert.deepEqual([...memoryNodeIds(nodes, ['EXPLICIT_MEMORY'])], ['semantic', 'summary'])
  assert.deepEqual([...memoryNodeIds(nodes, ['IMPLICIT_MEMORY', 'EXPLICIT_MEMORY'])], ['habit', 'semantic', 'summary'])
})

test('empty, forgotten and episodic selections do not highlight relationship nodes', () => {
  const nodes = ['Perceptual', 'Dialogue', 'Conversation', 'Chunk'].map(label => node(label, label))
  assert.deepEqual([...memoryNodeIds(nodes, ['PERCEPTUAL_MEMORY'])], ['Perceptual'])
  assert.deepEqual([...memoryNodeIds(nodes, ['WORKING_MEMORY'])], ['Dialogue', 'Conversation'])
  for (const types of [[], ['FORGET_MEMORY'], ['EPISODIC_MEMORY']]) {
    assert.equal(memoryNodeIds(nodes, types).size, 0)
  }
})
