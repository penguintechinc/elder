import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import Backups from './Backups'
import api from '@/lib/api'

vi.mock('@/lib/api', () => ({
  default: {
    getBackupJobs: vi.fn(),
    getBackups: vi.fn(),
    runBackupJob: vi.fn(),
    deleteBackupJob: vi.fn(),
    restoreBackup: vi.fn(),
    createBackupJob: vi.fn(),
    getOrganizations: vi.fn(),
    getGeoRegions: vi.fn(),
  },
}))

vi.mock('react-hot-toast', () => ({
  default: { success: vi.fn(), error: vi.fn() },
}))

function renderBackups() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  })
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <Backups />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

describe('Backups page', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('shows clean empty states when jobs and backups are empty', async () => {
    vi.mocked(api.getBackupJobs).mockResolvedValue({ jobs: [] })
    vi.mocked(api.getBackups).mockResolvedValue({ backups: [] })

    renderBackups()

    expect(
      await screen.findByText('No backup jobs configured yet'),
    ).toBeTruthy()
    expect(await screen.findByText('No backups yet')).toBeTruthy()
  })

  it('shows non-alarming error states when backup queries fail', async () => {
    vi.mocked(api.getBackupJobs).mockRejectedValue(new Error('500'))
    vi.mocked(api.getBackups).mockRejectedValue(new Error('500'))

    renderBackups()

    expect(
      await screen.findByText('Unable to load backup jobs right now'),
    ).toBeTruthy()
    expect(
      await screen.findByText('Unable to load backups right now'),
    ).toBeTruthy()
    expect(screen.queryByText('No backup jobs configured yet')).toBeNull()
    expect(screen.queryByText('No backups yet')).toBeNull()
  })

  it('guards null size_bytes and invalid created_at date on backup items', async () => {
    vi.mocked(api.getBackupJobs).mockResolvedValue({ jobs: [] })
    vi.mocked(api.getBackups).mockResolvedValue({
      backups: [
        {
          id: 1,
          job_id: 1,
          status: 'completed',
          size_bytes: null,
          created_at: 'not-a-date',
        },
      ],
    })

    renderBackups()

    expect(await screen.findByText('Size: 0.00 MB')).toBeTruthy()
    expect(screen.queryByText(/Invalid Date/i)).toBeNull()
  })
})
