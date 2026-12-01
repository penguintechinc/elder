import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import CostSummaryCard from './CostSummaryCard'
import api from '@/lib/api'

vi.mock('@/lib/api', () => ({
  default: {
    getResourceCosts: vi.fn(),
  },
}))

function renderCard(resourceId = 10) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  return render(
    <QueryClientProvider client={queryClient}>
      <CostSummaryCard resourceType="service" resourceId={resourceId} />
    </QueryClientProvider>,
  )
}

describe('CostSummaryCard', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('guards null numeric fields and invalid currency without throwing or rendering $NaN', async () => {
    vi.mocked(api.getResourceCosts).mockResolvedValue({
      data: {
        cost_to_date: null,
        cost_ytd: undefined,
        cost_mtd: NaN,
        estimated_monthly_cost: null,
        currency: 'NOT_A_REAL_CURRENCY',
        cost_provider: '',
        last_synced_at: 'bad-date',
        resource_created_at: null,
        created_by_identity_id: null,
        recommendations: null,
      },
    })

    renderCard()

    expect(await screen.findByText('Cost Summary')).toBeTruthy()
    expect(screen.queryByText(/NaN/)).toBeNull()
    expect(screen.queryByText(/Invalid Date/i)).toBeNull()
    expect(screen.getAllByText('$0.00').length).toBe(3)
    expect(screen.getAllByText('N/A').length).toBeGreaterThanOrEqual(2)
  })
})
