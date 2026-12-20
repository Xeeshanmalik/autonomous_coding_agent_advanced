import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  plugins: [react()],
  server: {
    port: 3000,
    proxy: {
      // Route agent synthesis requests to local Ollama (override via VITE_AGENT_TARGET)
      '/agent': {
        target: process.env.VITE_AGENT_TARGET || 'http://127.0.0.1:11434',
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/agent/, '')
      },
      // Route evolution core requests to the AutoResearcher on port 8000
      '/autoresearch': {
        target: process.env.VITE_AUTORESEARCH_TARGET || 'http://127.0.0.1:8000',
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/autoresearch/, '')
      }
    }
  }
})