import { defineConfig } from 'vitest/config';
import react from '@vitejs/plugin-react';

// 单元测试统一用 UTC：测试进程里的本地时间不随运行器所在时区变（产品照旧显示用户本地时间）
process.env.TZ = 'UTC';

export default defineConfig({
  plugins: [react()],
  test: {
    environment: 'jsdom',
    globals: true,
    passWithNoTests: false,
    setupFiles: ['./vitest.setup.ts'],
    testTimeout: 20000,
    hookTimeout: 20000,
  },
});
