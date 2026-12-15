import React, { useState } from 'react'
import EndpointList from './EndpointList'
import ModelRegistry from './ModelRegistry'
import ModelRouting from './ModelRouting'
import AutoRouting from './AutoRouting'
import RoutingUsage from './RoutingUsage'
import ChatRouter from './ChatRouter'
import RouterTuning from './RouterTuning'

export default function LlmSettings() {
  const [refreshKey, setRefreshKey] = useState(0)
  const bump = () => setRefreshKey((k) => k + 1)
  return (
    <div className='space-y-6'>
      <EndpointList onChange={bump} />
      <ModelRegistry refreshKey={refreshKey} onChange={bump} />
      <ModelRouting refreshKey={refreshKey} onSaved={bump} />
      <AutoRouting refreshKey={refreshKey} onChange={bump} />
      <ChatRouter refreshKey={refreshKey} />
      <RoutingUsage />
      <RouterTuning onApplied={bump} />
    </div>
  )
}
