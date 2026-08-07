import { defineConfig } from 'vite';
import basicSsl from '@vitejs/plugin-basic-ssl';

export default defineConfig({
  plugins: [basicSsl()],
  server: {
    https: true,
    proxy: {
      '/api': 'http://127.0.0.1:8000',
      '/recordings': 'http://127.0.0.1:8000'
    }
  }
});
