import { defineConfig } from '@playwright/test'

const baseURL = 'http://127.0.0.1:4176'

export default defineConfig({
  testDir: './e2e',
  use: { baseURL, viewport: { width: 360, height: 800 } },
  webServer: {
    command: 'npm exec vite preview -- --host 127.0.0.1 --port 4176 --strictPort',
    url: baseURL,
  },
})
