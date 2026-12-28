import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import { resolve } from 'path'
import AutoImport from 'unplugin-auto-import/vite'
import tailwindcss from '@tailwindcss/vite'
import svgr from 'vite-plugin-svgr';
import { virtualMemoryBrickPlugin } from './plugins/virtualMemoryBrick'

// https://vite.dev/config/
export default defineConfig({
  server: {
    host: '0.0.0.0', // allow access via IP address
    port: 5175,
    proxy: {
      // Main API proxy, supporting /api and /api/* patterns
      '/api': {
        target: 'http://localhost:5175',
        changeOrigin: true,

        // Match all requests starting with /api, including /api/token
        configure: (proxy) => {
          // Ensure paths like /api/token are matched
          proxy.on('error', (err) => {
            console.log('代理错误:', err)
          })
        }
      },
    },
  },
  // Pre-bundle the PPTX renderer eagerly: it is a large dependency imported via a
  // lazily-loaded route, so without this Vite re-optimizes on first visit and the
  // browser receives a transient 504 (Outdated Optimize Dep) that breaks the route.
  optimizeDeps: {
    include: ['@aiden0z/pptx-renderer'],
  },
  plugins: [
    virtualMemoryBrickPlugin({ root: __dirname }),
    tailwindcss(),
    react(),
    AutoImport({
      imports: ['react', 'react-router-dom'],
      dts: 'public/auto-imports.d.ts',
    }),
    svgr({ svgrOptions: { icon: true } }),
  ],
  css: {
    modules: {
      generateScopedName: '[name]__[local]___[hash:base64:5]',
      localsConvention: 'camelCaseOnly',
    },
  },
  resolve: {
    alias: {
      '@': resolve(__dirname, 'src'),
      'x6-html-shape': resolve(__dirname, 'src/vendor/x6-html-shape/index.js'),
      'x6-html-shape/dist/react': resolve(__dirname, 'src/vendor/x6-html-shape/react.js'),
      'x6-html-shape/dist/utils.js': resolve(__dirname, 'src/vendor/x6-html-shape/utils.js'),
    },
  },
  base: './', // use a relative path so assets load correctly
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    assetsDir: 'assets', // static asset directory
    sourcemap: false, // no sourcemap in production
    rollupOptions: {
      input: {
        main: resolve(__dirname, 'index.html'),
      },
      output: {
        // chunking strategy
        manualChunks: (id) => {
          if (id.includes('node_modules')) {
            if (id.includes('react') || id.includes('react-dom')) {
              return 'react-vendor';
            }
            if (id.includes('react-router')) {
              return 'router-vendor';
            }
            if (id.includes('antd')) {
              return 'antd-vendor';
            }
            if (id.includes('echarts')) {
              return 'echarts-vendor';
            }
            // other third-party libraries
            return 'vendor';
          }
        },
        // output file naming
        chunkFileNames: 'assets/js/[name]-[hash].js',
        entryFileNames: 'assets/js/[name]-[hash].js',
        assetFileNames: 'assets/[ext]/[name]-[hash].[ext]',
      },
    },
    // minification config
    minify: 'terser',
    terserOptions: {
      compress: {
        drop_console: false, // remove console
        drop_debugger: true, // remove debugger
      },
    },
  },
})