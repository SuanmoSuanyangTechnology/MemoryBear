import { create } from 'zustand'
import { getTenantSubscription } from '@/api/user'
import { useUser } from './user'
import type { Subscription } from '@/components/SiderMenu'

interface SubscriptionState {
  subscription: Subscription | null
  fetchSubscription: () => Promise<Subscription | null>
}

export const useSubscription = create<SubscriptionState>((set) => {
  let inFlight: Promise<Subscription | null> | null = null
  let owner: string | undefined

  return {
    subscription: null,
    fetchSubscription: () => {
      const userId = useUser.getState().user.id
      if (inFlight && owner === userId) return inFlight

      owner = userId
      const request = getTenantSubscription()
        .then((result) => {
          if (inFlight !== request || useUser.getState().user.id !== userId) return null
          const subscription = (result ?? null) as Subscription | null
          set({ subscription })
          return subscription
        })
        .finally(() => {
          if (inFlight === request) inFlight = null
        })
      inFlight = request
      return request
    },
  }
})
