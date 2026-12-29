export type EstopDeliveryStatus = 'not_requested' | 'pending' | 'confirmed' | 'failed'

export interface ZoneEstopStatus {
  stop_status?: EstopDeliveryStatus
  release_status?: EstopDeliveryStatus
  target_state?: 'unknown' | 'empty' | 'configured' | 'changed'
  unconfirmed_nodes?: string[]
  physical_active?: boolean
  active: boolean
  source: string | null
  since: string | null
  node_uid: string | null
  event_id: number | null
}

export type ZoneEstopAction = 'engage' | 'release'

export type ZoneEstopResult = 'engaged' | 'already_active' | 'release_requested' | 'released' | 'already_released'

export interface ZoneEstopView {
  zone_id: number
  estop: ZoneEstopStatus
}

export interface ZoneEstopApplyResult {
  zone_id: number
  action: ZoneEstopAction
  result: ZoneEstopResult
  estop: ZoneEstopStatus
}
