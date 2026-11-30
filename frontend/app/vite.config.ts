import { defineConfig } from 'vitest/config';
import react from '@vitejs/plugin-react';
export default defineConfig({plugins:[react()],base:'/static/',server:{port:5173,proxy:{'/api':'http://127.0.0.1:8093'}},build:{outDir:'dist'},test:{environment:'jsdom',globals:true,include:['src/**/*.test.{ts,tsx}']}});
