import { create } from 'zustand'
import { getTenantSubscription } from '@/api/user'
import type { Subscription } from '@/components/SiderMenu'

interface SubscriptionState {
  subscription: Subscription | null
  fetchSubscription: () => Promise<Subscription | null>
}

export const useSubscription = create<SubscriptionState>((set) => {
  let latest: Promise<Subscription | null>

  return {
    subscription: null,
    fetchSubscription: () => {
      // Superseded callers also need the latest result when preparing a renewal.
      const request: Promise<Subscription | null> = getTenantSubscription().then(
        (res) => {
          if (latest !== request) return latest
          const subscription = res as Subscription | null
          set({ subscription })
          return subscription
        },
        (error) => {
          if (latest !== request) return latest
          throw error
        }
      )
      latest = request
      return request
    },
  }
})
