type Detail = { id: string; config_version?: number }
type Draft = { app_id: string; config_version?: number }
type Snapshot = Detail | Draft
type Issue = 'configVersionConflict' | 'configVersionInvalid' | 'configSaving' | 'configChangedDuringSave'

function validVersion(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value > 0
}

// Backend has not issued a version yet (undefined / null / 0): optimistic locking stays off.
function unsetVersion(value: unknown): boolean {
  return value === undefined || value === null || value === 0
}

// One instance per mounted editor. Only a successful local PUT can advance its version.
export function createConfigVersion(
  initial: Detail,
  read: (id: string) => Promise<Detail>,
  commit: (saved: Snapshot, version: number) => void,
  warn: (issue: Issue) => void,
) {
  const { id } = initial
  // 0 = locking not enabled yet; -1 = invalid version; positive integer = established version.
  let version: number = validVersion(initial.config_version)
    ? initial.config_version
    : unsetVersion(initial.config_version) ? 0 : -1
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
    if (owner !== id) fail('configVersionInvalid')
    // Locking not enabled: skip version checks, so the initial load / new apps never warn.
    if (version === 0) return
    if (!validVersion(snapshot.config_version) || !validVersion(version)) {
      fail('configVersionInvalid')
    }
    if (snapshot.config_version !== version) fail('configVersionConflict')
  }

  async function withVersion<T>(action: (expected: number) => Promise<T>) {
    if (blocked) fail(blocked)
    if (saving) fail('configSaving')
    if (version !== 0 && !validVersion(version)) fail('configVersionInvalid')
    saving = true
    try {
      const expected = version
      // Skip the preflight read while locking is not enabled.
      if (version !== 0) {
        check(await read(id))
        if (blocked) fail(blocked)
      }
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
      if (owner !== id) fail('configVersionInvalid')
      // Backend still returns no version: stay unlocked and treat the save as a plain success.
      if (unsetVersion(result.config_version)) {
        commit(result, version)
        return result
      }
      if (!validVersion(result.config_version) || result.config_version <= expected) {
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
