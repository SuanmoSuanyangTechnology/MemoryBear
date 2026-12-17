import test from 'node:test'
import assert from 'node:assert/strict'
import { createConfigVersion } from '../src/views/ApplicationConfig/configVersion.ts'

const id = 'app'
const draft = config_version => ({ app_id: id, id: 'draft', config_version })

function editor(server, initial = { ...server }) {
  const events = []
  const lock = createConfigVersion(initial, async requested => {
    assert.equal(requested, id)
    events.push('GET')
    return { ...server }
  }, (_, version) => events.push(version), issue => events.push(issue))
  const write = async version => {
    events.push(['PUT', version])
    assert.equal(version, server.config_version)
    server.config_version += 2
    return draft(server.config_version)
  }
  return { lock, events, write }
}

test('a rename invalidates a second editor, while the first continues with server versions', async () => {
  const server = { id, config_version: 1 }
  const a = editor(server)
  const b = editor(server)
  b.lock.check(draft(1))
  await a.lock.save(async version => {
    await a.write(version)
    return { ...server }
  })
  await assert.rejects(b.lock.save(b.write), /configVersionConflict/)
  await assert.rejects(b.lock.save(b.write), /configVersionConflict/)
  assert.deepEqual(b.events, ['GET', 'configVersionConflict', 'configVersionConflict'])
  await a.lock.save(a.write)
  assert.deepEqual(a.events, ['GET', ['PUT', 1], 3, 'GET', ['PUT', 3], 5])
})

test('409 and business code 40901 stop debugging and never retry', async () => {
  for (const error of [{ response: { status: 409 } }, { code: 40901 }, { response: { data: { code: 40901 } } }]) {
    const { lock, events, write } = editor({ id, config_version: 2 })
    const run = lock.save(async () => { throw error }).then(() => events.push('debug'))
    await assert.rejects(run, /configVersionConflict/)
    await assert.rejects(lock.save(write))
    assert.deepEqual(events, ['GET', 'configVersionConflict', 'configVersionConflict'])
  }
})

test('invalid versions, different apps and inconsistent initial reads fail closed', async () => {
  for (const value of [undefined, null, '1', true, 0, -1, 1.5, Number.MAX_SAFE_INTEGER + 1]) {
    const { lock, events, write } = editor({ id, config_version: value })
    await assert.rejects(lock.save(write), /configVersionInvalid/)
    assert.deepEqual(events, ['configVersionInvalid'])
  }
  for (const bad of [draft(2), draft(undefined), { ...draft(1), app_id: 'other' }]) {
    const { lock, events, write } = editor({ id, config_version: 1 })
    assert.throws(() => lock.check(bad))
    await assert.rejects(lock.save(write))
    assert.equal(events.includes('GET'), false)
  }
})

test('in-flight edits keep the new version but stop navigation and concurrent submits', async () => {
  const { lock, events, write } = editor({ id, config_version: 3 })
  const first = lock.save(write, () => true).then(() => events.push('navigate'))
  const next = lock.save(write)
  await Promise.all([
    assert.rejects(first, /configChangedDuringSave/),
    assert.rejects(next, /configSaving/),
  ])
  await lock.save(write)
  assert.deepEqual(events, ['GET', 'configSaving', ['PUT', 3], 5, 'configChangedDuringSave', 'GET', ['PUT', 5], 7])
})

test('a failed preflight never calls PUT and the same draft can retry after a network failure', async () => {
  const server = { id, config_version: 4 }
  let online = false
  let writes = 0
  const lock = createConfigVersion(server, async () => {
    if (!online) throw new Error('offline')
    return server
  }, () => {}, () => {})
  const write = async version => {
    writes++
    assert.equal(version, 4)
    return draft(5)
  }
  await assert.rejects(lock.save(write), /offline/)
  assert.equal(writes, 0)
  online = true
  await lock.save(write)
  assert.equal(writes, 1)
})

test('a failed PUT never advances the local version and clean drafts still check before debugging', async () => {
  const server = { id, config_version: 2 }
  const { lock, events, write } = editor(server)
  await assert.rejects(lock.save(async () => { throw new Error('network') }), /network/)
  await lock.save(write)
  server.config_version++
  await assert.rejects(lock.verify(() => false), /configVersionConflict/)
  assert.deepEqual(events, ['GET', 'GET', ['PUT', 2], 4, 'GET', 'configVersionConflict'])
})

test('malformed write responses cannot silently unlock a stale draft', async () => {
  for (const bad of [null, 'invalid', draft(1), draft('2'), { id: 'other', config_version: 2 }]) {
    const { lock, events, write } = editor({ id, config_version: 1 })
    await assert.rejects(lock.save(async () => bad), /configVersionInvalid/)
    await assert.rejects(lock.save(write))
    assert.deepEqual(events, ['GET', 'configVersionInvalid', 'configVersionInvalid'])
  }
})
