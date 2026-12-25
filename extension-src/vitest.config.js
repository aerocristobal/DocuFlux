import { defineConfig } from 'vitest/config';

export default defineConfig({
  test: {
    environment: 'jsdom',
    coverage: {
      provider: 'v8',
      reporter: ['text', 'json-summary'],
      include: ['delivery.js', 'background.js', 'content.js', 'ui.js', 'auto-capture.js'],
    },
  },
});
