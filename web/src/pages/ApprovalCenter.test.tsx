import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import ApprovalCenter from './ApprovalCenter'
import api from '@/lib/api'

vi.mock('@/lib/api', () => ({
  default: {
    listMyApprovals: vi.fn(),
    getApprovalHistory: vi.fn(),
    approveExecution: vi.fn(),
    rejectExecution: vi.fn(),
  },
}))

function renderApprovalCenter() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  })
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <ApprovalCenter />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

describe('ApprovalCenter', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('shows clean empty states when there are no pending approvals or history', async () => {
    vi.mocked(api.listMyApprovals).mockResolvedValue({ pending_approvals: [] })
    vi.mocked(api.getApprovalHistory).mockResolvedValue({ history: [] })

    renderApprovalCenter()

    expect(await screen.findByText('No Pending Approvals')).toBeTruthy()

    fireEvent.click(
      screen.getByRole('button', { name: /Approval History \(Audit\)/i }),
    )
    expect(await screen.findByText('No Approval History Yet')).toBeTruthy()
  })

  it('does not render empty state simultaneously when pending or history query errors', async () => {
    vi.mocked(api.listMyApprovals).mockRejectedValue(new Error('500'))
    vi.mocked(api.getApprovalHistory).mockRejectedValue(new Error('500'))

    renderApprovalCenter()

    expect(
      await screen.findByText('Failed to load pending approvals. Please try again.'),
    ).toBeTruthy()
    expect(screen.queryByText('No Pending Approvals')).toBeNull()

    fireEvent.click(
      screen.getByRole('button', { name: /Approval History \(Audit\)/i }),
    )
    expect(
      await screen.findByText('Failed to load approval history. Please try again.'),
    ).toBeTruthy()
    expect(screen.queryByText('No Approval History Yet')).toBeNull()
  })
})
