import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import OnCallRotationDetailModal from './OnCallRotationDetailModal'
import api from '@/lib/api'

vi.mock('@/lib/api', () => ({
  default: {
    getOnCallParticipants: vi.fn(),
    getOnCallHistory: vi.fn(),
    getEscalationPolicies: vi.fn(),
    getCurrentOnCall: vi.fn(),
    getOnCallOverrides: vi.fn(),
    getIdentities: vi.fn(),
    deleteEscalationPolicy: vi.fn(),
    createOnCallOverride: vi.fn(),
    deleteOnCallOverride: vi.fn(),
  },
}))

vi.mock('react-hot-toast', () => ({
  default: { success: vi.fn(), error: vi.fn() },
}))

const BASE_ROTATION = {
  id: 42,
  name: 'Primary Rotation',
  description: '24/7 primary on-call',
  schedule_type: 'weekly',
  scope_type: 'organization',
  is_active: true,
  organization_id: 1,
  rotation_length_days: 7,
  rotation_start_date: '2026-01-01T00:00:00Z',
}

function renderModal() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  })
  return render(
    <QueryClientProvider client={queryClient}>
      <OnCallRotationDetailModal
        rotation={BASE_ROTATION}
        onClose={vi.fn()}
        onEdit={vi.fn()}
      />
    </QueryClientProvider>,
  )
}

describe('OnCallRotationDetailModal', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(api.getOnCallParticipants).mockResolvedValue({ items: [] })
    vi.mocked(api.getOnCallHistory).mockResolvedValue({ items: [] })
    vi.mocked(api.getEscalationPolicies).mockResolvedValue({ items: [] })
    vi.mocked(api.getCurrentOnCall).mockResolvedValue({})
    vi.mocked(api.getOnCallOverrides).mockResolvedValue({ items: [] })
    vi.mocked(api.getIdentities).mockResolvedValue({ items: [] })
  })

  it('shows clean empty state in History tab when no shifts exist', async () => {
    renderModal()
    fireEvent.click(screen.getByRole('button', { name: 'History' }))
    expect(await screen.findByText('No shift history yet')).toBeTruthy()
  })

  it('shows non-alarming error state in History tab when query fails', async () => {
    vi.mocked(api.getOnCallHistory).mockRejectedValue(new Error('500'))
    renderModal()
    fireEvent.click(screen.getByRole('button', { name: 'History' }))
    expect(
      await screen.findByText('Unable to load shift history right now'),
    ).toBeTruthy()
    expect(screen.queryByText('No shift history yet')).toBeNull()
  })

  it('safely formats invalid/null shift dates without rendering Invalid Date', async () => {
    vi.mocked(api.getOnCallHistory).mockResolvedValue({
      items: [
        {
          id: 1,
          identity_name: 'Alice',
          shift_start: 'not-a-date',
          shift_end: null,
          alerts_received: 0,
          incidents_created: 0,
        },
      ],
    })
    renderModal()
    fireEvent.click(screen.getByRole('button', { name: 'History' }))
    expect(await screen.findByText('Alice')).toBeTruthy()
    expect(screen.queryByText(/Invalid Date/i)).toBeNull()
    expect(screen.getByText('— to —')).toBeTruthy()
  })

  it('shows non-alarming error state in Schedule overrides and Escalations tabs on failure', async () => {
    vi.mocked(api.getOnCallOverrides).mockRejectedValue(new Error('500'))
    vi.mocked(api.getEscalationPolicies).mockRejectedValue(new Error('500'))
    renderModal()

    fireEvent.click(screen.getByRole('button', { name: 'Schedule' }))
    expect(
      await screen.findByText('Unable to load schedule overrides right now'),
    ).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: 'Escalations' }))
    expect(
      await screen.findByText('Unable to load escalation policies right now'),
    ).toBeTruthy()
  })
})
