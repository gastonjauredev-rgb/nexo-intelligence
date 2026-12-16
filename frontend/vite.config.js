import {defineConfig} from 'vite'
export default defineConfig({
  base: '/ui/',
  server: {host:'127.0.0.1', proxy:{'/tasks':'http://127.0.0.1:8000','/ready':'http://127.0.0.1:8000'}}
})
