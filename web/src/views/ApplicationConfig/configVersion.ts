type Detail = { id: string; config_version?: number }
type Draft = { app_id: string; config_version?: number }
type Snapshot = Detail | Draft
type Issue = 'configVersionConflict' | 'configVersionInvalid' | 'configSaving' | 'configChangedDuringSave'

function validVersion(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value > 0
}

// One instance per mounted editor. Only a successful local PUT can advance its version.
export function createConfigVersion(
  initial: Detail,
  read: (id: string) => Promise<Detail>,
  commit: (saved: Snapshot, version: number) => void,
  warn: (issue: Issue) => void,
) {
  const { id } = initial
  let version = initial.config_version
  let blocked: Issue | undefined
  let saving = false

  function fail(issue: Issue): never {
    if (issue === 'configVersionConflict' || issue === 'configVersionInvalid') blocked = issue
    warn(issue)
    throw new Error(issue)
  }

  function check(snapshot: Snapshot) {
    if (!snapshot || typeof snapshot !== 'object') fail('configVersionInvalid')
    const owner = 'app_id' in snapshot ? snapshot.app_id : snapshot.id
    if (owner !== id || !validVersion(snapshot.config_version) || !validVersion(version)) {
      fail('configVersionInvalid')
    }
    if (snapshot.config_version !== version) fail('configVersionConflict')
  }

  async function withVersion<T>(action: (expected: number) => Promise<T>) {
    if (blocked) fail(blocked)
    if (saving) fail('configSaving')
    if (!validVersion(version)) fail('configVersionInvalid')
    saving = true
    try {
      const expected = version
      check(await read(id))
      if (blocked) fail(blocked)
      return await action(expected)
    } catch (error) {
      const failure = error as { code?: number; response?: { status?: number; data?: { code?: number } } }
      if (failure?.response?.status === 409 || failure?.response?.data?.code === 40901 || failure?.code === 40901) {
        fail('configVersionConflict')
      }
      throw error
    } finally {
      saving = false
    }
  }

  function verify(changed: () => boolean) {
    return withVersion(async () => {
      if (changed()) fail('configChangedDuringSave')
    })
  }

  function save<T extends Snapshot>(write: (version: number) => Promise<T>, changed?: () => boolean) {
    return withVersion(async expected => {
      const result = await write(expected)
      if (!result || typeof result !== 'object') fail('configVersionInvalid')
      const owner = 'app_id' in result ? result.app_id : result.id
      if (owner !== id || !validVersion(result.config_version) || result.config_version <= expected) {
        fail('configVersionInvalid')
      }
      version = result.config_version
      commit(result, version)
      // A dependent action (navigation, debug, export) must wait for the newer edits.
      if (changed?.()) fail('configChangedDuringSave')
      return result
    })
  }

  return { check, save, verify }
}

export type ConfigVersion = ReturnType<typeof createConfigVersion>
